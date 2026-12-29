"""到期提醒（due_reminder.py）：该提哪些、什么时候发、发给谁，以及卡上的完成、改期、作废、撤回。"""
import asyncio
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import support

import access
import actions
import db
import due_reminder
import feishu
import notify
import settings
import views

TUESDAY = datetime(2026, 12, 29, 9, 2, tzinfo=db.SHANGHAI)
FRIDAY = datetime(2026, 12, 25, 9, 2, tzinfo=db.SHANGHAI)


class ReminderCase(unittest.TestCase):
    def setUp(self):
        support.setup_world(self)
        self.sent = AsyncMock(return_value="om_1")
        self.enterContext(patch.dict(notify.CHANNELS, {"feishu": self.sent}))
        self.turn_on("719")

    def turn_on(self, project, value="1"):
        settings.update("due_reminder", value, "admin", project=project)

    def todo(self, title, due, owner="杜莹芳", project="719", **extra):
        return db.add_todo(title, owner=owner, due_date=due, project=project, **extra)

    def push(self, now=TUESDAY):
        return asyncio.run(due_reminder.push(now))

    def cards(self, who="pm"):
        return [call.args[1] for call in self.sent.await_args_list if call.args[0] == who]

    def items(self, card):
        return [block["text"] for block in card["blocks"] if block["type"] == "item"]

    def labels(self, card):
        return [button["label"] for button in views.buttons_of(card)]

    def press(self, label, todo_id=None, *, card=None, who="pm"):
        """点卡上真有的按钮：按钮不在卡上就是测试失败。"""
        found = [b for b in views.buttons_of(card or self.shown)
                 if b["label"].startswith(label) and (todo_id is None or b["value"].get("id") == todo_id)]
        self.assertTrue(found, f"卡上没有「{label}」：{self.labels(card or self.shown)}")
        result = due_reminder.handle_card(found[0]["value"], who)
        if "card" in result:
            self.shown = result["card"]["data"]
        return result.get("toast", {})


class PlanTests(ReminderCase):
    def test_lists_late_today_and_tomorrow_and_nothing_else(self):
        self.todo("后天的", "2026-12-31")
        self.todo("没写日期的", "")
        self.todo("写成文字的", "月底")
        done = self.todo("做完的", "2026-12-24")
        db.update_todo(done, status="done")
        self.todo("明天的", "2026-12-30")
        self.todo("今天的", "2026-12-29")
        self.todo("逾期中的", "2026-12-25", priority="medium")
        self.todo("逾期高的", "2026-12-25", priority="high")
        self.todo("逾期最久的", "2026-12-24")
        self.assertEqual(1, self.push())
        card = self.cards()[0]
        self.assertEqual(["逾期最久的", "逾期高的", "逾期中的", "今天的", "明天的"],
                         [text.split("**")[1].split(" ", 1)[1] for text in self.items(card)])
        self.assertIn("逾期 5 天（12-24 到期）", self.items(card)[0])
        self.assertEqual("⏰ 到期提醒 · 719 · 12-29 周二", card["title"])
        self.assertEqual("你名下：逾期 3 条，今天到期 1 条，明天到期 1 条。", card["blocks"][0]["text"])

    def test_friday_looks_past_the_weekend(self):
        self.todo("周日的", "2026-12-27")
        self.todo("周一的", "2026-12-28")
        self.todo("周二的", "2026-12-29")
        self.push(FRIDAY)
        card = self.cards()[0]
        self.assertEqual(2, len(self.items(card)))
        self.assertIn({"type": "heading", "text": "📅 周末和周一到期"}, card["blocks"])
        self.assertIn("周一（12-28）到期", self.items(card)[1])

    def test_own_todos_first_by_name_or_alias_then_the_others(self):
        db.add_org_unit("person", "杜莹芳", attributes={"aliases": ["阿杜"]})
        self.todo("别人的", "2026-12-14", owner="张三")
        self.todo("用别名写的", "2026-12-29", owner="阿杜、张三")
        self.todo("没人负责的", "2026-12-29", owner="")
        self.push()
        card = self.cards()[0]
        self.assertEqual(["用别名写的", "没人负责的", "别人的"],
                         [text.split("**")[1].split(" ", 1)[1] for text in self.items(card)])
        self.assertIn("没有负责人", self.items(card)[1])
        self.assertIn("负责人：张三", self.items(card)[2])
        self.assertIn("别人负责的 1 条", card["blocks"][0]["text"])

    def test_long_overdue_are_counted_not_listed(self):
        self.todo("陈年的", "2026-11-01")
        self.assertEqual(0, self.push())          # 只有陈年的，不为它发卡
        self.todo("今天的", "2026-12-30")
        self.assertEqual(1, self.push(TUESDAY + timedelta(days=1)))
        card = self.cards()[0]
        self.assertEqual(1, len(self.items(card)))
        self.assertIn("另有 1 条逾期超过 30 天", card["blocks"][0]["text"])

    def test_text_from_meetings_cannot_mention_people(self):
        self.todo("<at id=all></at> 看一下", "2026-12-29")
        self.push()
        self.assertNotIn("<at", str(self.cards()[0]))


class PushTests(ReminderCase):
    def setUp(self):
        super().setUp()
        self.todo("今天的", "2026-12-29")

    def test_once_a_day_and_again_the_next_day(self):
        self.assertEqual([1, 0], [self.push(), self.push(TUESDAY + timedelta(hours=2))])
        self.assertEqual(1, self.push(TUESDAY + timedelta(days=1)))

    def test_not_before_the_hour_nor_at_night_nor_on_weekends(self):
        for now in (TUESDAY.replace(hour=8, minute=59), TUESDAY.replace(hour=21), datetime(2027, 1, 2, 10, tzinfo=db.SHANGHAI)):
            self.assertEqual(0, self.push(now), now)
        self.assertEqual(1, self.push(TUESDAY.replace(hour=15)))      # 服务下午才起来，照样补发

    def test_nothing_due_sends_nothing_and_closes_the_day(self):
        db.update_todo(1, status="done")
        self.assertEqual(0, self.push())
        self.todo("刚加的，今天到期", "2026-12-29")
        self.assertEqual(0, self.push(TUESDAY + timedelta(hours=1)))

    def test_only_projects_turned_on_and_only_their_staff(self):
        self.todo("别的项目的", "2026-12-29", project="other", owner="王五")
        self.assertEqual(1, self.push())
        self.assertEqual([], self.cards("other-pm") + self.cards("member") + self.cards("admin"))
        self.turn_on("719", "0")
        self.assertEqual(0, self.push(TUESDAY + timedelta(days=1)))

    def test_off_unless_turned_on(self):
        settings.reset("due_reminder", "admin", project="719")
        self.assertEqual(0, self.push())

    def test_several_projects_share_one_card(self):
        self.turn_on("other")
        db.add_user_project("pm", "other")
        self.todo("另一个项目的", "2026-12-29", project="other")
        self.assertEqual(2, self.push())                             # 杜莹芳一张，other 的 PM 一张
        card, = self.cards()
        self.assertEqual("⏰ 到期提醒 · 12-29 周二", card["title"])
        self.assertEqual(["项目：719", "项目：other"], [text.rsplit(" · ", 1)[1] for text in self.items(card)])

    def test_recorded_in_the_outbox_and_retried_when_it_was_not(self):
        with patch.object(notify, "push", AsyncMock(side_effect=RuntimeError("库被锁住"))):
            self.assertEqual(0, self.push())
        self.assertEqual(1, self.push())
        self.assertEqual([("due", "sent")], [(row["kind"], row["status"]) for row in db.list_outbox("pm")])


class ButtonTests(ReminderCase):
    def setUp(self):
        super().setUp()
        self.late = self.todo("逾期的", "2026-12-24")
        self.today = self.todo("今天的", "2026-12-29")
        self.push()
        self.shown = self.cards()[0]
        clock = self.enterContext(patch.object(due_reminder, "datetime", wraps=datetime))
        clock.now.side_effect = lambda tz=None: TUESDAY.astimezone(tz)

    def field(self, todo_id, name):
        return db.get_todo(todo_id)[name]

    def test_done_then_undo(self):
        self.assertEqual("「逾期的」已完成", self.press("完成", self.late)["content"])
        self.assertEqual("done", self.field(self.late, "status"))
        self.assertIn("✅ 已完成", self.items(self.shown)[0])
        self.press("撤回", self.late)
        self.assertEqual("open", self.field(self.late, "status"))
        self.assertIn("逾期 5 天", self.items(self.shown)[0])
        self.assertEqual(["todo.update", "todo.update"], [row["op"] for row in self.log()])
        self.assertEqual({("card", "pm", "719")}, {(row["via"], row["actor"], row["project"]) for row in self.log()})

    def log(self):
        with db.get_conn() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM op_log")]

    def test_move_offers_near_workdays(self):
        self.press("改期", self.late)
        self.assertEqual("2026-12-24", self.field(self.late, "due_date"))          # 只是展开，还没改
        self.assertEqual(["明天", "周五 01-01", "周一 01-04", "周五 01-08", "作废", "收起"],
                         self.labels(self.shown)[2:8])
        self.press("周一", self.late)
        self.assertEqual("2027-01-04", self.field(self.late, "due_date"))
        self.assertIn("📅 已改到 2027-01-04", self.items(self.shown)[0])
        self.press("撤回", self.late)
        self.assertEqual("2026-12-24", self.field(self.late, "due_date"))

    def test_drop_and_everything_handled(self):
        self.press("改期", self.late)
        self.press("作废", self.late)
        self.assertEqual("cancelled", self.field(self.late, "status"))
        self.press("完成", self.today)
        self.assertEqual(("✅ 到期提醒 · 719 · 12-29 周二（都处理了）", "green"), (self.shown["title"], self.shown["tone"]))

    def test_undo_stops_when_changed_elsewhere(self):
        self.press("完成", self.late)
        old_card = self.shown
        db.update_todo(self.late, status="open")
        db.update_todo(self.late, status="cancelled")
        toast = self.press("撤回", self.late, card=old_card)
        self.assertEqual("error", toast["type"])
        self.assertEqual("cancelled", self.field(self.late, "status"))
        self.assertNotIn("撤回", self.labels(self.shown))

    def test_already_handled_elsewhere_is_left_alone(self):
        db.update_todo(self.late, due_date="2027-01-08")
        toast = self.press("完成", self.late)
        self.assertEqual(("error", "「逾期的」已改到 2027-01-08"), (toast["type"], toast["content"]))
        self.assertEqual("open", self.field(self.late, "status"))

    def test_an_old_card_does_not_move_to_a_past_day(self):
        self.press("改期", self.late)
        with patch.object(due_reminder, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda tz=None: TUESDAY + timedelta(days=9)
            toast = self.press("明天", self.late)
        self.assertEqual("error", toast["type"])
        self.assertEqual("2026-12-24", self.field(self.late, "due_date"))

    def test_only_the_recipient_with_the_project_can_act(self):
        self.assertEqual("error", self.press("完成", self.late, who="admin")["type"])
        self.assertEqual("open", self.field(self.late, "status"))
        db.upsert_user("pm", name="杜莹芳", role="pm", project="other", status="active")
        self.assertFalse(access.can_use_project(db.get_user("pm"), "719"))
        self.assertEqual("error", self.press("完成", self.late)["type"])
        self.assertEqual("open", self.field(self.late, "status"))
        self.assertNotIn("逾期的", str(self.shown))                               # 退出项目后标题也不再显示

    def test_forged_values_are_refused(self):
        other = self.todo("不在卡上的", "2027-02-01")
        reminder = self.shown["blocks"][-1] and views.buttons_of(self.shown)[0]["value"]["r"]
        for value in ({"action": "due_done", "r": reminder, "id": other}, {"action": "due_done", "r": 999, "id": self.late},
                      {"action": "due_done", "r": "x", "id": "x"}, {"action": "due_move", "r": reminder, "id": self.late, "day": "x"}):
            due_reminder.handle_card(value, "pm")
        self.assertEqual(["open", "open"], [self.field(i, "status") for i in (other, self.late)])
        self.assertEqual("2026-12-24", self.field(self.late, "due_date"))

    def test_registered_for_feishu_and_web(self):
        self.assertTrue(actions.on_web("due_done"))
        value = next(b["value"] for b in views.buttons_of(self.shown) if b["label"] == "完成")
        result = asyncio.run(actions.respond(actions.Click(value, "pm", "om_1"), deadline=0))
        self.assertEqual("success", result["toast"]["type"])
        feishu.render(result["card"]["data"])


class PageTests(ReminderCase):
    def test_a_long_list_is_paged_and_fits_a_feishu_card(self):
        for number in range(23):
            self.todo(f"第 {number:02d} 条" + "很长的标题" * 20, "2026-12-30")
        self.push()
        self.shown = self.cards()[0]
        self.assertEqual(10, len(self.items(self.shown)))
        first = views.buttons_of(self.shown)[0]["value"]["id"]
        self.press("改期", first)
        self.assertLess(feishu.card_bytes(feishu.render(self.shown)), 27_000)
        self.press("下一页")
        self.press("下一页")
        self.assertEqual(3, len(self.items(self.shown)))
        self.assertIn("上一页", self.labels(self.shown))
        self.assertNotIn("下一页", "".join(self.labels(self.shown)))
        self.press("完成")
        self.assertEqual(3, len(self.items(self.shown)))                          # 处理完还在这一页


class DayTests(unittest.TestCase):
    def test_move_days(self):
        def days(text):
            return [f"{d:%m-%d}" for d in due_reminder.move_days(date.fromisoformat(text))]
        self.assertEqual(["12-29", "01-01", "01-04", "01-08"], days("2026-12-28"))   # 周一
        self.assertEqual(["01-01", "01-04", "01-08"], days("2026-12-31"))            # 周四
        self.assertEqual(["01-04", "01-08"], days("2027-01-01"))                     # 周五


if __name__ == "__main__":
    unittest.main()
