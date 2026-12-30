"""冷启动 P5d「交接」：谁能交、改了什么、简报内容和权限、资料作者、定时任务、新 PM 激活。"""
import asyncio
import json
import unittest
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

from support import bind, main, setup_world, write
from test_onboarding import OnboardingCase, noon
import absorb
import access
import candidates
import db
import handover
import ops
import onboarding
import project_profile
import sources
import stakeholders


def buttons(card) -> list[dict]:
    """卡片里所有按钮的 value。"""
    found = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("tag") == "button":
                found.append(node["value"])
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)
    walk(card)
    return found


def text_of(card) -> str:
    return card if isinstance(card, str) else json.dumps(card, ensure_ascii=False).replace("\\n", "\n")


class HandoverCase(OnboardingCase):
    """管理员把 719 从杜莹芳（pm）交给佟海鹏（tong，other 项目的 PM）。"""

    def setUp(self):
        super().setUp()
        db.upsert_user("tong", name="佟海鹏", role="pm", project="other", status="active")

    def command(self, text, who="admin"):
        return handover.command(db.get_user(who), f"/handover {text}".strip())

    def click(self, card, *, keep=True, who="admin"):
        value = next(v for v in buttons(card) if v["action"] == "handover_go" and v["keep"] is keep)
        return handover.handle_card(value, who)

    def hand_over(self, *, keep=True, who="admin", to="佟海鹏"):
        result = self.click(self.command(f"719 {to}", who), keep=keep, who=who)
        self.assertEqual("success", result["toast"]["type"], text_of(result))
        return result

    def schedule(self, prompt="周五汇总风险", project="719", who="pm"):
        with db.get_conn() as conn:
            return conn.execute(
                "INSERT INTO agent_schedules(chat_id, open_id, project, prompt, rule, next_run)"
                " VALUES('chat-pm',?,?,?,'{}','2027-01-01 09:00')", (who, project, prompt)).lastrowid


class TransferTests(HandoverCase):
    def test_everything_that_moves_moves_and_nothing_before_the_click(self):
        bind(self)
        mine, elsewhere = self.schedule(), self.schedule("别的项目", project="other")
        db.record_user_chat("tong", "group", "group")
        db.record_user_chat("tong", "chat-tong", "p2p")
        card = self.command("719 佟海鹏")
        shown = text_of(card)
        for words in ("杜莹芳 → 佟海鹏", "佟海鹏 加入「719」", "资料作者改为 佟海鹏", "1 个定时任务"):
            self.assertIn(words, shown)
        self.assertNotIn("周五汇总风险", shown)          # 任务内容是原 PM 私聊里定的，不给别人看
        self.assertEqual(["other"], access.projects_of(db.get_user("tong")))

        self.click(card, keep=True)
        self.assertEqual(["other", "719"], access.projects_of(db.get_user("tong")))
        self.assertEqual({"pm", "tong"}, {user["open_id"] for user in access.project_reviewers("719")})
        self.assertEqual("tong", sources.project_owner("719"))
        with db.get_conn() as conn:
            rows = {row["id"]: (row["open_id"], row["chat_id"]) for row in conn.execute("SELECT * FROM agent_schedules")}
        self.assertEqual(("tong", "chat-tong"), rows[mine])
        self.assertEqual(("pm", "chat-pm"), rows[elsewhere])

    def test_original_pm_can_be_moved_out_and_keeps_the_account(self):
        db.add_user_project("pm", "other")
        self.hand_over(keep=False)
        user = db.get_user("pm")
        self.assertEqual((["other"], "pm", "active"), (access.projects_of(user), user["role"], user["status"]))
        self.assertEqual(["tong"], [row["open_id"] for row in access.project_staff("719")])

    def test_second_click_does_nothing(self):
        card = self.command("719 佟海鹏")
        self.assertEqual("success", self.click(card, keep=False)["toast"]["type"])
        again = self.click(card, keep=True)
        self.assertEqual("error", again["toast"]["type"])
        self.assertIn("已经完成", again["toast"]["content"])
        self.assertEqual("", db.get_user("pm")["project"])

    def test_card_expires_and_notices_a_changed_lineup(self):
        value = next(v for v in buttons(self.command("719 佟海鹏")) if v["action"] == "handover_go")
        old = {**value, "at": onboarding._stamp(noon(-2))}
        self.assertIn("过期", handover.handle_card(old, "admin")["toast"]["content"])
        db.update_user("pm", project="")                      # 出卡后原 PM 离开了项目
        self.assertEqual("error", handover.handle_card(value, "admin")["toast"]["type"])
        self.assertEqual(["other"], access.projects_of(db.get_user("tong")))

    def test_failure_rolls_everything_back(self):
        bind(self)
        self.schedule()
        card = self.command("719 佟海鹏")
        with patch.object(db, "move_schedules", side_effect=RuntimeError("boom")), self.assertRaises(RuntimeError):
            self.click(card)
        self.assertEqual(["other"], access.projects_of(db.get_user("tong")))
        self.assertEqual("pm", sources.project_owner("719"))
        self.assertIsNone(handover._record("tong", "719"))


class WhoMayTests(HandoverCase):
    def test_a_pm_hands_over_only_to_a_pm_already_in_the_project(self):
        self.assertIn("/join 719 pm", self.command("719 佟海鹏", "pm"))
        self.assertIn("/join 719 pm", self.command("719 李四", "pm"))       # 成员也不能由原 PM 直接升成 PM
        db.add_user_project("tong", "719")
        self.hand_over(who="pm", keep=False)
        self.assertEqual(["tong"], [row["open_id"] for row in access.project_staff("719")])

    def test_a_pm_cannot_touch_other_projects_or_other_peoples_duties(self):
        self.assertIn("PM 和管理员", self.command("other 佟海鹏", "pm"))
        db.add_user_project("tong", "719")
        db.add_user_project("other-pm", "719")
        self.assertIn("只能交接自己负责的", self.command("719 佟海鹏 王五", "pm"))
        card = self.command("719 佟海鹏")                                   # 有两位时按资料作者；没有就要求写明
        self.assertIn("请写明从谁那里交接", card)
        value = next(v for v in buttons(self.command("719 佟海鹏 杜莹芳")) if v["action"] == "handover_go")
        self.assertIn("只有原 PM 和管理员", handover.handle_card(value, "other-pm")["toast"]["content"])

    def test_admin_promotes_a_member_and_sees_it_first(self):
        self.assertIn("从成员改为 PM", text_of(self.command("719 李四")))
        self.hand_over(to="李四")
        self.assertEqual("pm", db.get_user("member")["role"])

    def test_refusals(self):
        db.upsert_user("new", name="钱七", role="pending", status="pending")
        for text, words in (("719 钱七", "/start"), ("没有 佟海鹏", "没有在用的项目"), ("719 没这人", "找不到用户"),
                            ("719 杜莹芳", "不用交接"), ("", "项目交接")):
            self.assertIn(words, self.command(text), text)

    def test_a_project_without_a_pm_can_be_given_to_someone(self):
        db.add_project("空")
        card = self.command("空 佟海鹏")
        self.assertIn("现在没有 PM", text_of(card))
        self.assertEqual(1, len([v for v in buttons(card) if v["action"] == "handover_go"]))
        self.click(card)
        self.assertEqual(["tong"], [row["open_id"] for row in access.project_staff("空")])


class AuthorTests(HandoverCase):
    def test_old_material_stays_with_its_author(self):
        bind(self)
        write(self, "周报/旧.md", "# 旧\n我负责联调。")
        sources.scan("719")
        self.hand_over()
        write(self, "周报/新.md", "# 新\n我来跟进样件。")
        sources.scan("719")
        self.assertEqual({"周报/旧.md": "pm", "周报/新.md": "tong"},
                         {row["ref"]: row["author"] for row in db.list_source_items("719")})
        memory = absorb.memory_context("719", "", today=date.today())
        memory.author = "佟海鹏"
        pieces = [absorb.Piece(row["ref"], "", "", "正文", "x", 2, row["author"]) for row in db.list_source_items("719")]
        prompt = absorb.extract_messages("719", memory, pieces, date.today())[1]["content"]
        self.assertIn("资料作者：佟海鹏", prompt)
        old, new = (next(line for line in prompt.splitlines() if line.startswith("<<<资料") and ref in line)
                    for ref in ("周报/旧.md", "周报/新.md"))
        self.assertIn("作者：杜莹芳", old)
        self.assertNotIn("作者：", new)

    def test_correcting_the_author_changes_registered_material_too(self):
        bind(self)
        write(self, "周报/旧.md", "# 旧\n我负责联调。")
        sources.scan("719")
        sources.command(db.get_user("admin"), "/absorb owner 719 王五")
        self.assertEqual(["other-pm"], [row["author"] for row in db.list_source_items("719")])


class BriefTests(HandoverCase):
    def fill(self):
        today = date.today()
        project_profile.save("719", "summary", "泊车域控", actor="pm")
        stakeholders.link("719", db.add_org_unit("person", "张三"), {"role": "客户接口人"})
        db.add_fact("risk", "样件延期", "正文", project="719", priority="high", owner="杜莹芳")
        db.add_fact("milestone", "B 样交付", "正文", project="719", due_date=(today + timedelta(days=10)).isoformat())
        db.add_fact("milestone", "明年量产", "正文", project="719", due_date=(today + timedelta(days=200)).isoformat())
        db.add_fact("decision", "改用双供应商", "正文", project="719")
        db.add_todo("催客户回图纸", project="719", owner="杜莹芳", due_date=(today - timedelta(days=3)).isoformat())
        db.add_todo("排联调计划", project="719", owner="佟海鹏")
        db.add_todo("别的项目的事", project="other", owner="佟海鹏")
        candidates.queue("719", "file", [{"kind": "new_todo", "title": "待审的一条"}])

    def test_brief_matches_the_ledger(self):
        self.fill()
        self.hand_over()
        text = text_of(handover.brief_card("719", db.get_user("tong")))
        for words in ("杜莹芳 把「719」交接给你了", "泊车域控", "张三", "样件延期", "B 样交付", "改用双供应商",
                      "**你名下的待办**（1 条）", "排联调计划", "**杜莹芳 名下的待办**（1 条）", "**已过期的待办**（1 条）",
                      "催客户回图纸", "1 条待审建议"):
            self.assertIn(words, text)
        for words in ("明年量产", "别的项目的事"):
            self.assertNotIn(words, text)
        total = len(db.list_facts("risk", project="719")) + len(db.list_facts("dependency", project="719"))
        self.assertIn(f"**在用的风险问题和依赖**（{total} 条）", text)

    def test_only_meetings_the_new_pm_may_see(self):
        today = date.today().isoformat()
        with db.get_conn() as conn:
            for title, project, visibility, uploader in (("719 周会", "719", "project", "pm"),
                                                         ("杜莹芳的私人会议", "", "personal", "pm"),
                                                         ("别的项目周会", "other", "project", "other-pm")):
                conn.execute("INSERT INTO meetings(project,title,start,day,visibility,uploader,status)"
                             " VALUES(?,?,?,?,?,?,'active')", (project, title, today + "T10:00:00+08:00", today, visibility, uploader))
        self.hand_over()
        text = text_of(handover.brief_card("719", db.get_user("tong")))
        self.assertIn("719 周会", text)
        self.assertNotIn("私人会议", text)
        self.assertNotIn("别的项目周会", text)

    def test_card_is_sent_once_then_read(self):
        self.schedule()
        self.hand_over()
        onboarding.on_user_activated("tong")
        self.assertIn("handover_read", self.states("tong", "user"))
        sent = self.push()
        self.assertIn(("tong", "🔄 交接简报 · 719"), sent)
        self.assertIn(("pm", "🔄 项目已交接 · 719"), sent)               # 管理员发起的，告诉原 PM
        brief = next(text for who, title, text in self.sent if title.startswith("🔄 交接简报"))
        self.assertIn("周五汇总风险", brief)
        self.assertFalse([title for _, title in self.push(noon(1)) if "交接" in title])
        self.assertEqual("open", self.states("tong", "user")["handover_read"])
        result = handover.handle_card({"action": "handover_read", "project": "719"}, "tong")
        self.assertFalse(buttons(result["card"]["data"]))
        self.assertEqual("done", self.states("tong", "user")["handover_read"])
        self.assertEqual("error", handover.handle_card({"action": "handover_read", "project": "719"}, "pm")["toast"]["type"])

    def test_brief_waits_for_the_morning_and_is_dropped_when_they_left(self):
        self.hand_over()
        self.assertEqual([], self.push(noon(0, 23)))
        db.remove_user_project("tong", "719")
        self.assertFalse([title for _, title in self.push(noon(1)) if "交接简报" in title])
        self.assertIsNone(handover._record("tong", "719"))

    def test_anyone_in_charge_can_open_it_others_cannot(self):
        self.assertIn("交接简报", text_of(self.command("719", "pm")))
        self.assertIn("不是它的 PM", self.command("719", "tong"))


class NewcomerTests(HandoverCase):
    def test_new_pm_on_a_project_with_content_gets_a_brief(self):
        db.add_fact("risk", "样件延期", "正文", project="719")
        db.upsert_user("new", name="钱七", role="pm", project="719", status="active")
        onboarding.on_user_activated("new")
        self.assertIn(("new", "🔄 交接简报 · 719"), self.push())

    def test_no_brief_for_members_empty_projects_or_the_creator(self):
        db.add_fact("risk", "样件延期", "正文", project="719")
        self.create()                                                     # newpm 的「甲」是空的
        for who in ("member", "newpm"):
            onboarding.on_user_activated(who)
            self.assertIsNone(next(iter(handover._records(who)), None), who)
            self.assertNotIn("handover_read", self.states(who, "user"))


class ScheduleTests(HandoverCase):
    def run_due(self):
        with db.get_conn() as conn:
            conn.execute("UPDATE agent_schedules SET next_run='2020-01-01 09:00', rule=?",
                         (json.dumps({"type": "daily", "time": "09:00"}),))
        turn, notify = AsyncMock(), AsyncMock()
        with patch.object(main, "_agent_turn", turn), patch.object(main.feishu, "send_reply_to_user", notify):
            asyncio.run(main._run_due_schedules())
        return turn, notify

    def test_transferred_task_runs_for_its_own_project(self):
        self.schedule()
        db.record_user_chat("tong", "chat-tong", "p2p")
        self.hand_over(keep=False)
        turn, notify = self.run_due()
        chat, chat_type, user, project = turn.await_args.args[:4]
        self.assertEqual(("chat-tong", "p2p", "tong", "719"), (chat, chat_type, user["open_id"], project))   # TA 的当前项目是 other
        notify.assert_not_awaited()

    def test_without_a_known_chat_the_person_is_reminded_then_answered(self):
        self.schedule()
        self.hand_over(keep=False)
        turn, notify = self.run_due()
        turn.assert_not_awaited()
        self.assertEqual("tong", notify.await_args.args[0])
        self.assertIn("周五汇总风险", notify.await_args.args[1])
        db.record_user_chat("tong", "chat-tong")                          # 旧记录没有会话类型，收到下一条消息时补上
        db.record_user_chat("tong", "chat-tong", "p2p")
        turn, notify = self.run_due()
        self.assertEqual("chat-tong", turn.await_args.args[0])


if __name__ == "__main__":
    unittest.main()


class OperationTests(HandoverCase):
    """交接是三个操作：命令和卡片走它们，以后 MCP、Web 也只调它们。"""

    def test_plan_then_execute_is_audited_and_only_runs_once(self):
        admin = ops.Principal(db.get_user("admin"), "web")
        todo = ops.call("handover.plan", {"project": "719", "to": "佟海鹏"}, admin)
        self.assertEqual(("tong", "pm"), (todo["to"], todo["from"]))
        self.assertFalse(db.list_op_log(project="719"), "plan 什么都不改")
        done = ops.call("handover.execute", {**{k: todo[k] for k in ("project", "to", "from", "issued")}, "keep": False},
                        admin)
        self.assertEqual("佟海鹏", done["to_name"])
        self.assertEqual(["handover.execute"], [row["op"] for row in db.list_op_log(project="719")])
        with self.assertRaises(ops.OpError) as again:
            ops.call("handover.execute", {**{k: todo[k] for k in ("project", "to", "from", "issued")}}, admin)
        self.assertIn("已经完成", again.exception.message)

    def test_only_the_outgoing_pm_or_an_admin_may_execute(self):
        todo = ops.call("handover.plan", {"project": "719", "to": "佟海鹏"}, ops.Principal(db.get_user("admin"), "web"))
        with self.assertRaises(ops.OpError) as refused:
            ops.call("handover.execute", {k: todo[k] for k in ("project", "to", "from", "issued")},
                     ops.Principal(db.get_user("tong"), "web"))
        self.assertEqual("no_permission", refused.exception.code)
        self.assertEqual(["pm"], [u["open_id"] for u in access.project_staff("719")])
