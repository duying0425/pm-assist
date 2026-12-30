"""定时消息（briefing.py）和无感支持（quiet.py）：谁收到、一天几条几件、问哪几件、按钮，以及原来的推送不再发。"""
import asyncio
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import support
from intake_support import IntakeTestCase, meeting_doc

import actions
import agent
import agent_tools
import briefing
import candidates
import db
import due_reminder
import intake
import main
import notify
import onboarding
import quiet
import reports
import routing
import settings
import views

TUESDAY = datetime(2026, 12, 29, 9, 2, tzinfo=db.SHANGHAI)
AFTERNOON = TUESDAY.replace(hour=15)


class BriefingCase(unittest.TestCase):
    percent = 60

    def setUp(self):
        support.setup_world(self)
        self.sent = AsyncMock(return_value="om_1")
        self.enterContext(patch.dict(notify.CHANNELS, {"feishu": self.sent}))
        self.ready = {}
        real = onboarding.overview
        self.enterContext(patch.object(onboarding, "overview", lambda name, **kw: {
            **real(name, **kw), "readiness": self.ready.get(name, self.percent)}))
        clock = self.enterContext(patch.object(due_reminder, "datetime", wraps=datetime))
        clock.now.return_value = TUESDAY
        clock = self.enterContext(patch.object(briefing, "datetime", wraps=datetime))
        clock.now.return_value = TUESDAY
        self.questions(0)
        self.turn_on("719")

    def turn_on(self, project, value="1"):
        settings.update("quiet_support", value, "admin", project=project)

    def questions(self, count):
        """建档问题换成固定的几道，免得测试跟着清单内容变。"""
        rows = [db.get_question(db.add_question("project", "719", "profile", f"t:{n}", f"问题{n}？", kind="choice",
                                                options=["是", "否"])["id"]) for n in range(count)]
        self.enterContext(patch.object(onboarding, "worth_asking", lambda project, limit, **kw: rows[:limit]
                                       if project == "719" else []))
        return rows

    def todo(self, title, due="2026-12-29", owner="杜莹芳", project="719", **extra):
        return db.add_todo(title, owner=owner, due_date=due, project=project, **extra)

    def heard(self, title="寄样品", due="2027-01-04", project="719", origin="absorb", **extra):
        """会议或资料里读到、还没确认的一件事。"""
        ids, dropped = candidates.queue(project, origin, [{"kind": "new_todo", "title": title, "owner": "张三",
                                                          "due_date": due, **extra}])
        self.assertEqual([], dropped)
        db_stamp = "2026-12-28 02:00:00"
        with db.get_conn() as conn:
            conn.execute(f"UPDATE candidates SET created_at=? WHERE id IN ({','.join('?' * len(ids))})", (db_stamp, *ids))
        return ids[0]

    def push(self, now=TUESDAY):
        with patch.object(candidates, "_now", return_value=now.astimezone(timezone.utc)):
            return asyncio.run(briefing.push(now))

    def cards(self, who="pm"):
        return [call.args[1] for call in self.sent.await_args_list if call.args[0] == who]

    def lines(self, card):
        return [block["text"] for block in card["blocks"] if block["type"] == "text"]

    def titles(self, card):
        return [text.split("**")[1] for text in self.lines(card) if "**" in text]

    def press(self, label, index=None, *, card=None, who="pm"):
        """点卡上真有的按钮：按钮不在卡上就是测试失败。"""
        found = [b for b in views.buttons_of(card or self.shown)
                 if b["label"] == label and (index is None or b["value"]["i"] == index)]
        self.assertTrue(found, f"卡上没有「{label}」：{[b['label'] for b in views.buttons_of(card or self.shown)]}")
        self.assertIsNotNone(actions.handler(found[0]["value"]["action"]))
        result = briefing.handle_card(found[0]["value"], who)
        if "card" in result:
            self.shown = result["card"]["data"]
        return result.get("toast", {})


class PickTests(BriefingCase):
    def test_one_message_with_the_urgent_things_first(self):
        self.todo("明天的", "2026-12-30")
        self.todo("别人今天的", owner="张三")
        self.todo("别人明天的", "2026-12-30", owner="张三")
        self.todo("今天的")
        self.todo("逾期的", "2026-12-25")
        self.assertEqual(1, self.push())
        card, = self.cards()
        self.assertEqual("早上好，719 有 4 件事", card["title"])
        self.assertEqual(["逾期的", "今天的", "明天的", "别人今天的"], self.titles(card))
        self.assertIn("张三 负责，要不要催一下", self.lines(card)[3])
        self.assertEqual(["briefing"], [row["kind"] for row in db.list_outbox("pm")])

    def test_no_internal_words_or_numbers(self):
        self.questions(3)
        self.todo("今天的")
        self.heard(evidence={"ref": "会议/沟通记录.md", "date": "2026-12-28", "quote": "一月四号寄样品"})
        self.push()
        text = views.plain(self.cards()[0], 5000) + "".join(b["label"] for b in views.buttons_of(self.cards()[0]))
        self.assertTrue(quiet.plain(text), text)
        self.assertNotIn("#", text)
        self.assertIn("《沟通记录》（12-28）里提到，张三 负责，01-04 到期。要记成待办吗？", text)

    def test_new_things_are_kept_quiet_until_they_matter(self):
        self.heard("一个月后的", "2027-01-29")
        self.heard("没日期的", "")
        self.heard("早就过期的", "2026-12-01")
        self.assertEqual(0, self.push())
        self.heard("下周一的", "2027-01-04")
        self.assertEqual(1, self.push(TUESDAY + timedelta(days=1)))
        self.assertEqual(["下周一的"], self.titles(self.cards()[0]))

    def test_dates_guessed_by_the_review_are_never_asked(self):
        number = self.todo("没日期的", "")
        candidates.queue("719", "review", [
            {"kind": "update_todo", "id": number, "field": "due_date", "value": "2026-12-31", "reason": "推断"}])
        self.assertEqual(0, self.push())
        candidates.queue("719", "absorb", [
            {"kind": "update_todo", "id": number, "field": "due_date", "value": "2027-01-05", "reason": "邮件里改了"}])
        self.assertEqual(1, self.push(TUESDAY + timedelta(days=1)))
        self.assertIn("截止：— → 2027-01-05，邮件里改了。要改吗？", self.lines(self.cards()[0])[0])

    def test_how_many_depends_on_how_complete_the_project_is(self):
        self.questions(10)
        for number in range(10):
            self.todo(f"待办{number}")
        for percent, morning, afternoon, questions in ((30, 6, 2, 3), (60, 4, 2, 1), (85, 4, 0, 0)):
            with self.subTest(percent):
                self.ready["719"] = percent
                with db.get_conn() as conn:
                    conn.execute("DELETE FROM briefings")
                self.push()
                self.push(AFTERNOON)
                rows = {row["slot"]: row["items"] for row in db.list_briefings("pm", "2026-12-29")}
                self.assertEqual((morning, afternoon), (len(rows["am"]), len(rows.get("pm", []))))
                self.assertEqual(questions, sum(entry["kind"] == "ask" for entry in rows["am"]))
                keys = [entry["key"] for items in rows.values() for entry in items]
                self.assertEqual(len(keys), len(set(keys)))         # 下午不重复早上问过的

    def test_what_is_left_out_says_when_it_is_due(self):
        for number in range(7):
            self.todo(f"待办{number}")
        late, ahead = self.todo("早该办的", "2026-12-24"), [self.todo(f"明天的{number}", "2026-12-30") for number in range(2)]
        self.push()
        text = self.lines(self.cards()[0])[-1]
        self.assertIn("另外 4 件今天到期：\n· 待办", text)
        self.assertIn("另外还有 2 件明天到期。", text)
        self.assertNotIn("明天的0", text)
        self.assertNotIn("逾期", text)               # 逾期的已经单独列出来了
        for number in ahead:
            db.update_todo(number, status="done")
        row = db.list_briefings("pm", "2026-12-29")[0]
        self.assertNotIn("明天到期", str(briefing.card(row)))
        db.update_todo(late, status="done")

    def test_only_what_is_due_tomorrow_is_not_called_late(self):
        for number in range(8):
            self.todo(f"明天的{number}", "2026-12-30")
        self.push()
        text = self.lines(self.cards()[0])[-1]
        self.assertEqual("另外还有 4 件明天到期。\n哪件做完了、要改到哪天，直接跟我说就行。", text)

    def test_unanswered_twice_then_once_a_week(self):
        self.todo("一直没动的", "2026-12-24")
        days = [TUESDAY + timedelta(days=n) for n in range(0, 16) if (TUESDAY + timedelta(days=n)).weekday() < 5]
        asked = [day.date().isoformat() for day in days if self.push(day)]
        self.assertEqual(["2026-12-29", "2026-12-30", "2027-01-06", "2027-01-13"], asked)

    def test_one_broken_source_does_not_silence_the_rest(self):
        self.todo("今天的")
        broken = briefing.Kind(lambda reader: 1 / 0, None, None)
        with patch.dict(briefing._KINDS, {"new": broken}), self.assertLogs(briefing.log, "ERROR"):
            self.assertEqual(1, self.push())


class PushTests(BriefingCase):
    def test_nothing_worth_saying_sends_nothing(self):
        self.assertEqual([0, 0, 0], [self.push(), self.push(TUESDAY + timedelta(hours=1)), self.push(AFTERNOON)])
        self.assertEqual([], self.cards())

    def test_once_per_slot(self):
        self.todo("今天的")
        self.assertEqual([1, 0], [self.push(), self.push(TUESDAY + timedelta(minutes=5))])
        self.todo("刚加的")
        self.assertEqual([1, 0], [self.push(AFTERNOON), self.push(AFTERNOON + timedelta(minutes=5))])
        self.assertEqual(["刚加的"], self.titles(self.cards()[1]))
        self.assertTrue(self.cards()[1]["title"].startswith("下午好"))

    def test_late_start_sends_one_message_not_two(self):
        self.todo("今天的")
        self.assertEqual([1, 0], [self.push(AFTERNOON), self.push(AFTERNOON + timedelta(minutes=5))])

    def test_not_early_nor_at_night_nor_on_weekends(self):
        self.todo("今天的")
        for now in (TUESDAY.replace(hour=8, minute=59), TUESDAY.replace(hour=21), datetime(2027, 1, 2, 10, tzinfo=db.SHANGHAI)):
            self.assertEqual(0, self.push(now), now)

    def test_only_people_of_projects_turned_on(self):
        self.todo("今天的")
        self.todo("别的项目的", project="other")
        self.push()
        self.assertEqual([], self.cards("other-pm") + self.cards("member") + self.cards("admin"))
        self.assertEqual(["今天的"], self.titles(self.cards()[0]))

    def test_other_projects_reminders_join_the_same_message(self):
        db.add_user_project("pm", "other")
        settings.update("due_reminder", "1", "admin", project="other")
        self.todo("719 的")
        self.todo("另一个项目的", project="other")
        self.push()
        card, = self.cards()
        self.assertEqual("早上好，有 2 件事", card["title"])
        self.assertIn("**另一个项目的**（other）", self.lines(card)[1])
        self.assertEqual(1, asyncio.run(due_reminder.push(TUESDAY)))         # other 的 PM 照旧收到期提醒
        self.assertEqual((1, 1), (len(self.cards()), len(self.cards("other-pm"))))

    def test_a_failed_push_is_tried_again(self):
        self.todo("今天的")
        with patch.object(notify, "push", AsyncMock(side_effect=RuntimeError("库被锁住"))), \
                self.assertLogs(briefing.log, "ERROR"):
            self.assertEqual(0, self.push())
        self.assertEqual(1, self.push())


class ButtonTests(BriefingCase):
    def show(self):
        self.assertEqual(1, self.push())
        self.shown = self.cards()[0]

    def test_done_and_undo(self):
        number = self.todo("今天的")
        self.show()
        self.assertEqual("success", self.press("做完了")["type"])
        self.assertEqual("done", db.get_todo(number)["status"])
        self.assertEqual("✅ 719 今早说的事都处理好了", self.shown["title"])
        self.press("撤回")
        self.assertEqual("open", db.get_todo(number)["status"])
        self.assertEqual("早上好，719 有 1 件事", self.shown["title"])

    def test_another_day_and_no_longer_needed(self):
        first, second = self.todo("第一件"), self.todo("第二件")
        self.show()
        self.press("换个日子", 0)
        self.press("明天", 0)
        self.assertEqual("2026-12-30", db.get_todo(first)["due_date"])
        self.press("换个日子", 1)
        self.press("不用做了", 1)
        self.assertEqual("cancelled", db.get_todo(second)["status"])
        self.assertIn("已改到 2026-12-30", self.lines(self.shown)[0])

    def test_changed_elsewhere_is_not_overwritten(self):
        number = self.todo("今天的")
        self.show()
        before = self.shown
        db.update_todo(number, status="cancelled")
        self.assertEqual("error", self.press("做完了", card=before)["type"])
        self.assertEqual("cancelled", db.get_todo(number)["status"])

    def test_new_thing_becomes_a_todo_or_stays_out(self):
        first, second = self.heard("寄样品"), self.heard("订会议室")
        with patch.object(candidates, "_now", return_value=TUESDAY.astimezone(timezone.utc)):
            self.show()
            self.press("记下来", self.titles(self.shown).index("寄样品"))
            self.press("不用", self.titles(self.shown).index("订会议室"))
        self.assertEqual(["approved", "ignored"], [row["status"] for row in db.get_candidates([first, second])])
        self.assertEqual(["寄样品"], [todo["title"] for todo in db.query_todos(["719"])["items"]])
        self.press("撤回")
        self.assertEqual([], db.query_todos(["719"])["items"])

    def test_closing_is_asked_never_done_by_itself(self):
        number = self.todo("画三张图", "2027-01-20")
        candidates.queue("719", "absorb", [{"kind": "update_todo", "id": number, "field": "status", "value": "done",
                                            "reason": "图已发出"}])
        self.show()
        self.assertIn("看起来做完了，图已发出。可以关掉吗？", self.lines(self.shown)[0])
        self.assertEqual("open", db.get_todo(number)["status"])
        self.press("关掉")
        self.assertEqual("done", db.get_todo(number)["status"])

    def test_question_answer(self):
        row, = self.questions(1)
        self.show()
        self.assertEqual("asked", db.get_question(row["id"])["status"])
        with patch.object(onboarding, "answer", return_value={"ok": True, "text": "", "undo": False}) as answer:
            self.press("是")
        answer.assert_called_once_with(row["id"], "是", "pm")
        self.press("先不答")
        self.assertEqual("skipped", db.get_question(row["id"])["status"])

    def test_only_the_recipient_and_only_real_items(self):
        self.todo("今天的")
        self.show()
        self.assertEqual("error", self.press("做完了", who="other-pm")["type"])
        self.assertEqual("open", db.get_todo(1)["status"])
        for value in ({}, {"b": 1, "i": 9, "action": "brief_done"}, {"b": "1", "i": 0, "action": "brief_done"},
                      {"b": 1, "i": -1, "action": "brief_done"}):
            self.assertEqual("info", briefing.handle_card(value, "pm")["toast"]["type"])

    def test_left_the_project(self):
        number = self.todo("今天的")
        self.show()
        db.update_user("pm", project="other")
        self.assertIn("已经不用你管了", self.lines(briefing.card(db.get_briefing(1)))[0])
        self.assertEqual("error", self.press("做完了")["type"])
        self.assertEqual("open", db.get_todo(number)["status"])


class SilenceTests(BriefingCase):
    """打开以后，原来各发各的都不再推给这个人；没打开的项目照旧。"""

    def test_suggestions_wait_instead_of_being_pushed(self):
        self.heard()
        self.heard(project="other")
        with patch.object(candidates, "_now", return_value=TUESDAY.astimezone(timezone.utc)):
            self.assertEqual(1, asyncio.run(candidates.push(TUESDAY)))
        self.assertEqual((0, 1), (len(self.cards()), len(self.cards("other-pm"))))
        ids = [row["id"] for row in db.list_candidates(projects=["719"])]
        self.assertEqual(0, asyncio.run(candidates.deliver(ids)))

    def test_no_morning_report_only_a_weekly_tidy(self):
        with patch.object(reports, "run_status", AsyncMock()) as status, \
                patch.object(reports, "run_review", AsyncMock(return_value=None)) as review:
            with patch.object(db, "list_projects", return_value=[{"name": "719", "id": 1}]):
                asyncio.run(main._morning_review_and_report())
        status.assert_not_awaited()
        self.assertEqual("report_only", review.await_args.kwargs["run_mode"])
        self.assertEqual([], self.cards())

    def test_empty_reports_of_other_projects_are_dropped_too(self):
        db.add_user_project("pm", "other")
        with patch.object(main, "_run_reports", AsyncMock(return_value=(None, None))), \
                patch.object(db, "list_projects", return_value=[{"name": "other", "id": 2}]):
            asyncio.run(main._morning_review_and_report())
        self.assertEqual((0, 1), (len(self.cards()), len(self.cards("other-pm"))))
        with patch.object(main, "_run_reports", AsyncMock(return_value=("有进展", None))), \
                patch.object(db, "list_projects", return_value=[{"name": "other", "id": 2}]):
            asyncio.run(main._morning_review_and_report())
        self.assertEqual((1, 2), (len(self.cards()), len(self.cards("other-pm"))))

    def test_service_notices_go_to_admins_only(self):
        """管理员在飞书收到，自己用无感支持也一样；其他人不管用不用，只在网页通知里看到。"""
        db.add_user_project("admin", "719")
        self.assertTrue(quiet.person("admin"))
        db.upsert_user("old-admin", name="离职的", role="super_admin", status="inactive")
        with patch.object(main.feishu, "get_tenant_token", AsyncMock()):
            asyncio.run(main._notify_service_status("PM Assist 服务已上线。"))
        self.assertEqual([("admin", "PM Assist 服务已上线。")], [call.args for call in self.sent.await_args_list])
        self.assertEqual({"admin": ["feishu"], "pm": ["web"], "other-pm": ["web"], "member": ["web"], "old-admin": []},
                         {who: [row["channel"] for row in db.list_outbox(who)]
                          for who in ("admin", "pm", "other-pm", "member", "old-admin")})

    def test_setup_questions_and_digests_go_through_the_one_message(self):
        settings.update("onboarding_mode", "on", "admin", project="719")
        self.assertEqual([], onboarding._plan_project("719", TUESDAY.astimezone(timezone.utc)))
        self.turn_on("719", "0")
        self.assertTrue(onboarding._plan_project("719", TUESDAY.astimezone(timezone.utc)))


class MeetingTests(IntakeTestCase):
    """还没归到项目的会议：不发登记回执和待分拣卡，在定时消息里问一句。"""

    def setUp(self):
        super().setUp()
        settings.update("quiet_support", "1", "admin", project="719")
        clock = self.enterContext(patch.object(briefing, "datetime", wraps=datetime))
        clock.now.return_value = TUESDAY
        self.enterContext(patch.object(onboarding, "worth_asking", lambda *a, **kw: []))
        self.pushed = self.enterContext(patch.object(notify, "push", AsyncMock(return_value=1)))
        self.enterContext(patch.object(candidates, "quiet_now", return_value=False))

    async def test_asked_in_the_message_and_sorted_there(self):
        report = self.receive(meeting_doc(token="quiet", title="接口碰头会", project_hint=None))
        with patch.object(routing, "_call_routing_model", AsyncMock(return_value={
                "project": "", "reason": "信息不足", "confidence": "low"})):
            await intake.after_receive(report)
        self.pushed.assert_not_awaited()
        with db.get_conn() as conn:
            conn.execute("UPDATE meetings SET created_at='2026-12-28 18:00:00'")
        self.assertEqual(1, await briefing.push(TUESDAY))
        card = self.pushed.await_args.args[1]
        text = views.plain(card, 2000)
        self.assertIn("会议《接口碰头会》", text)
        self.assertIn("是哪个项目的？", text)
        value = next(b["value"] for b in views.buttons_of(card) if b["label"] == "719")
        after = briefing.handle_card(value, "pm")
        self.assertEqual("归到 719 了", after["toast"]["content"])
        self.assertEqual("719", db.get_meeting(report.card["id"])["project"])
        self.assertTrue(quiet.plain(text + views.plain(after["card"]["data"], 2000)))


class TidyTests(BriefingCase):
    def test_weekly_and_only_merges_and_closings(self):
        first, second = self.todo("旧的", "2026-10-01"), self.todo("没日期的", "")
        parsed = {"report": "整理", "summary": "", "changes": [
            {"kind": "update_todo", "id": f"T{first}", "field": "status", "value": "cancelled", "reason": "早已过期"},
            {"kind": "update_todo", "id": f"T{second}", "field": "due_date", "value": "2026-12-31", "reason": "猜的"},
            {"kind": "new_todo", "title": "新想出来的事", "reason": "猜的"}]}
        with patch.object(reports.ai_client, "review_project", AsyncMock(return_value=(parsed, {}))) as model:
            asyncio.run(reports.tidy("719"))
            self.assertIsNone(asyncio.run(reports.tidy("719")))              # 一周内不再跑
            self.assertEqual(1, model.await_count)
            asyncio.run(reports.tidy("719", now=datetime.now(timezone.utc) + timedelta(days=7)))
        self.assertEqual(2, model.await_count)
        self.assertEqual(["status"], [row["payload"].get("field") for row in db.list_candidates(projects=["719"])])

    def test_a_failed_run_is_tried_again_next_day(self):
        self.todo("今天的")
        with patch.object(reports.ai_client, "review_project", AsyncMock(side_effect=RuntimeError("空"))) as model, \
                self.assertLogs(reports.log, "ERROR"):
            asyncio.run(reports.tidy("719"))
            asyncio.run(reports.tidy("719"))
        self.assertEqual(2, model.await_count)


class ChatTests(BriefingCase):
    def ctx(self, who="pm", **kwargs):
        user = db.get_user(who)
        return agent.Ctx(user=user, role=user["role"], chat_id="c", chat_type=kwargs.get("chat_type", "p2p"),
                         project=user["project"], budget=agent.Budget.from_settings(), deadline=1e12)

    def test_unconfirmed_things_can_be_looked_up_with_their_source(self):
        self.heard("寄样品", evidence={"ref": "会议/沟通记录.md", "date": "2026-12-28", "quote": "一月四号寄"})
        self.heard("别的事")
        result = agent_tools.query_unconfirmed({"keyword": "样品"}, self.ctx())
        self.assertEqual(1, result["total"])
        self.assertEqual(("新待办", "寄样品", "《沟通记录》（12-28）"),
                         tuple(result["items"][0][key] for key in ("what", "title", "source")))

    def test_only_offered_where_it_is_turned_on(self):
        names = lambda ctx: {tool.name for tool in agent.offered_tools(ctx)}
        self.assertIn("query_unconfirmed", names(self.ctx()))
        self.assertNotIn("query_unconfirmed", names(self.ctx("other-pm")))
        self.assertNotIn("query_unconfirmed", names(self.ctx(chat_type="group")))
        with self.assertRaises(agent.ToolError):
            agent_tools.query_unconfirmed({"project": "other"}, self.ctx())

    def test_the_model_knows_what_was_said_this_morning(self):
        number = self.todo("今天的")
        self.push()
        text = briefing.prompt_section(db.get_user("pm"), "p2p")
        self.assertIn(f"1. 待办 #T{number} 今天的", text)
        self.assertEqual("", briefing.prompt_section(db.get_user("pm"), "group"))
        self.assertEqual("", briefing.prompt_section(db.get_user("other-pm"), "p2p"))

    def test_menu_shows_the_last_message(self):
        self.assertIsNone(briefing.latest_card("pm"))
        self.todo("今天的")
        self.push()
        self.assertEqual("早上好，719 有 1 件事", briefing.latest_card("pm")["title"])


if __name__ == "__main__":
    unittest.main()
