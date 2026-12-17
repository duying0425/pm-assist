"""按编号改台账只在本项目内生效；群聊按群绑定和成员视角答复（第一步止血）。"""

import json
import unittest
from unittest.mock import AsyncMock, patch

from support import db, main, setup_world

import access
import agent_tools
import ledger


def _report(merges=(), actions=()) -> str:
    return ("报告正文\n===MERGE_CANDIDATES_JSON===\n"
            + json.dumps({"merge_candidates": list(merges)}, ensure_ascii=False)
            + "\n===END_MERGE_CANDIDATES_JSON===\n===ACTION_CANDIDATES_JSON===\n"
            + json.dumps({"action_candidates": list(actions)}, ensure_ascii=False)
            + "\n===END_ACTION_CANDIDATES_JSON===")


class ScopedLookupTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        self.mine = db.add_fact("risk", "本项目风险", "", project="719")
        self.theirs = db.add_fact("risk", "他项目风险", "", project="other")

    def test_in_project_and_scoped(self):
        self.assertTrue(access.in_project({"project": "719"}, "719"))
        self.assertFalse(access.in_project({"project": "other"}, "719"))
        self.assertTrue(access.in_project({"project": "other"}, None))  # 未绑定项目的管理员不限
        self.assertFalse(access.in_project(None, None))
        self.assertEqual("本项目风险", ledger.scoped("fact", self.mine, "719")["title"])
        self.assertIsNone(ledger.scoped("fact", self.theirs, "719"))
        self.assertIsNone(ledger.scoped("fact", 9999, None))
        self.assertEqual("他项目风险", ledger.scoped("fact", self.theirs, None)["title"])


class CommandScopeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        setup_world(self)
        self.reply = self.enterContext(patch.object(main.feishu, "send_reply", AsyncMock()))
        self.enterContext(patch.object(main, "_agent_turn", AsyncMock()))
        self.todo = db.add_todo("他项目待办", project="other")
        self.risk = db.add_fact("risk", "他项目风险", "", project="other")
        self.milestone = db.add_fact("milestone", "他项目里程碑", "", project="other", due_date="2099-01-01")

    async def send(self, text, who="pm"):
        self.reply.reset_mock()
        message = {"chat_id": "chat", "chat_type": "p2p", "message_type": "text",
                   "content": json.dumps({"text": text})}
        await main.handle_message({"sender": {"sender_id": {"open_id": who}}, "message": message})
        return "\n\n".join(str(call.args[1]) for call in self.reply.await_args_list)

    async def test_todo_by_id_stays_in_project(self):
        for sub in ("done", "cancel", "show", "update {} owner 张三"):
            text = f"/todo {sub.format(self.todo)}" if "{}" in sub else f"/todo {sub} {self.todo}"
            with self.subTest(text=text):
                self.assertIn(f"找不到待办 #T{self.todo}", await self.send(text))
        todo = db.get_todo(self.todo)
        self.assertEqual(("open", ""), (todo["status"], todo["owner"] or ""))
        mine = db.add_todo("本项目待办", project="719")
        self.assertIn("已完成", await self.send(f"/todo done {mine}"))
        self.assertEqual("done", db.get_todo(mine)["status"])

    async def test_new_todo_cannot_link_another_projects_fact(self):
        self.assertIn(f"找不到风险 #{self.risk}", await self.send(f"/todo 跟进 risk {self.risk}"))
        self.assertIn(f"找不到里程碑 #{self.milestone}", await self.send(f"/todo 跟进 plan {self.milestone}"))
        self.assertEqual([], db.list_todos(status=None, project="719"))
        mine = db.add_fact("risk", "本项目风险", "", project="719")
        self.assertIn(f"关联 risk#{mine}", await self.send(f"/todo 跟进 risk {mine}"))

    async def test_risk_and_schedule_by_id_stay_in_project(self):
        for sub in ("show", "close", "reopen", "owner"):
            text = f"/risk {sub} {self.risk}" + (" 张三" if sub == "owner" else "")
            with self.subTest(text=text):
                self.assertIn(f"找不到风险 #{self.risk}", await self.send(text))
        fact = db.get_fact(self.risk)
        self.assertEqual(("active", ""), (fact["status"], fact["owner"] or ""))
        self.assertIn(f"找不到里程碑 #{self.milestone}", await self.send(f"/schedule show {self.milestone}"))
        milestone = db.add_fact("milestone", "本项目里程碑", "", project="719", due_date="2099-01-01")
        self.assertIn(f"找不到风险 #{milestone}", await self.send(f"/risk close {milestone}"))  # 不是风险
        self.assertEqual("active", db.get_fact(milestone)["status"])
        self.assertIn(f"已关闭 #{self.risk}", await self.send(f"/risk close {self.risk}", who="admin"))


class ReviewScopeTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        self.keep = db.add_fact("risk", "本项目风险", "", project="719")
        self.dup = db.add_fact("risk", "本项目重复风险", "", project="719")
        self.theirs = db.add_fact("risk", "他项目风险", "", project="other")
        self.todo = db.add_todo("本项目待办", project="719")

    def test_candidates_only_cover_this_projects_facts(self):
        report = _report(
            merges=[{"keep_id": self.keep, "merge_ids": [self.dup, self.theirs]},
                    {"keep_id": self.theirs, "merge_ids": [self.dup]}],
            actions=[{"kind": "risk", "id": self.theirs, "action": "close"},
                     {"kind": "fact", "id": self.dup, "action": "archive"},
                     {"kind": "todo", "id": self.todo, "action": "done"},
                     {"kind": "new_todo", "action": "add", "title": "跟进"}])
        merges = main._extract_merge_candidates(report, "719")
        self.assertEqual([(self.keep, [self.dup])], [(m["keep_id"], m["merge_ids"]) for m in merges])
        actions = main._extract_action_candidates(report, "719")
        self.assertEqual([("fact", self.dup), ("new_todo", None)], [(a["kind"], a["id"]) for a in actions])

    def test_direct_cleanup_never_touches_other_projects_or_todos(self):
        report = _report(
            merges=[{"keep_id": self.keep, "merge_ids": [self.theirs]}],
            actions=[{"kind": "risk", "id": self.theirs, "action": "close"},
                     {"kind": "todo", "id": self.todo, "action": "cancel"},
                     {"kind": "risk", "id": self.dup, "action": "close"}])
        results = main._apply_review_commands(report, "719")
        self.assertEqual([f"已关闭风险 #{self.dup}：本项目重复风险"], results)
        self.assertEqual("active", db.get_fact(self.theirs)["status"])
        self.assertEqual("open", db.get_todo(self.todo)["status"])
        self.assertEqual("resolved", db.get_fact(self.dup)["status"])

    def test_card_click_checks_project_again(self):
        with self.assertRaises(ValueError):
            main._apply_review_action({"kind": "risk", "action": "close", "id": self.theirs, "project": "719"})
        with self.assertRaises(ValueError):
            main._apply_merge_item({"keep_id": self.keep, "merge_ids": [self.theirs], "project": "719"})
        self.assertEqual("active", db.get_fact(self.theirs)["status"])
        main._apply_merge_item({"keep_id": self.keep, "merge_ids": [self.dup], "project": "719"})
        self.assertEqual("archived", db.get_fact(self.dup)["status"])


class GroupChatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        setup_world(self)
        self.reply = self.enterContext(patch.object(main.feishu, "send_reply", AsyncMock()))
        self.ai = self.enterContext(patch.object(main, "_agent_turn", AsyncMock()))

    async def send(self, text, who):
        self.reply.reset_mock()
        message = {"chat_id": "group", "chat_type": "group", "message_type": "text",
                   "content": json.dumps({"text": text}),
                   "mentions": [{"key": "@_user_1", "id": {"open_id": main.BOT_OPEN_ID or "bot"}}]}
        await main.handle_message({"sender": {"sender_id": {"open_id": who}}, "message": message})
        return "\n\n".join(str(call.args[1]) for call in self.reply.await_args_list)

    async def test_unbound_group_does_not_answer_from_the_members_project(self):
        self.assertTrue(access.is_unbound(main._resolve_project("group", db.get_user("member"), "group")))
        self.assertEqual(main._UNBOUND_GROUP_REPLY, await self.send("/schedule", "member"))
        await self.send("项目进展怎么样", "member")
        self.assertTrue(access.is_unbound(self.ai.await_args.args[3]))
        self.assertIsNone(db.get_chat_binding("group"))
        await self.send("项目进展怎么样", "pm")  # PM 发言时照旧自动绑定到其当前项目
        self.assertEqual("719", db.get_chat_binding("group"))
        self.assertEqual("719", main._resolve_project("group", db.get_user("member"), "group"))

    def test_group_ledger_view_is_the_member_view_for_everyone(self):
        for who in ("pm", "admin", "member", "other-pm"):
            with self.subTest(who=who):
                user = db.get_user(who)
                self.assertEqual("member", access.ledger_viewer(user, "group"))
                self.assertEqual(access.MEMBER_DIMENSIONS, access.fact_dimensions(user, "group"))
        self.assertIsNone(access.fact_dimensions(db.get_user("pm"), "p2p"))
        self.assertEqual(access.MEMBER_DIMENSIONS, access.fact_dimensions(db.get_user("member"), "p2p"))

    def test_query_facts_in_group_refuses_risks_even_for_the_pm(self):
        db.set_chat_binding("group", "719")
        db.add_fact("risk", "群里不该看到的风险", "", project="719")
        ctx = main.agent.Ctx(user=db.get_user("pm"), role="pm", chat_id="group", chat_type="group", project="719")
        with self.assertRaises(agent_tools.ToolError) as raised:
            agent_tools.query_facts({"type": "risk"}, ctx)
        self.assertEqual("no_permission", raised.exception.code)
        self.assertNotIn("query_todos", {t.name for t in main.agent.offered_tools(ctx)})
        private = main.agent.Ctx(user=db.get_user("pm"), role="pm", chat_id="chat", chat_type="p2p", project="719")
        self.assertIn("query_todos", {t.name for t in main.agent.offered_tools(private)})


class UserInfoCardTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_user_info_card_builds(self):
        # 菜单「我的信息」：feishu 没有导入 access 时这里会 NameError，菜单静默无回复
        card = main.feishu.build_user_info_card(db.get_user("pm"))
        self.assertIn("719", json.dumps(card, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
