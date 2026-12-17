"""斜杠命令注册表：像命令的消息不进 AI，打错的命令和子命令给建议，/help 由命令表生成。"""

import json
import re
import unittest
from unittest.mock import AsyncMock, patch

from support import db, main, setup_world

import commands

ROLES = ("super_admin", "pm", "member", "unknown")


class ParseTests(unittest.TestCase):
    def test_command_shapes(self):
        cases = {
            "/hepl": ("hepl", ""),
            "／Help": ("help", ""),
            "/todo买菜": ("todo", "买菜"),
            "/help。": ("help", ""),
            "/Todo list all": ("todo", "list all"),
            "/admin org alias 李四 李工,小李，老李": ("admin", "org alias 李四 李工,小李，老李"),
        }
        for text, (name, rest) in cases.items():
            with self.subTest(text=text):
                parsed = commands.parse(text)
                self.assertEqual((name, rest), (parsed.name, parsed.rest))
        self.assertEqual("/todo 买菜", commands.parse("/todo买菜").text)
        self.assertEqual(("", "帮助"), (commands.parse("/帮助 一下").name, commands.parse("/帮助 一下").token))
        self.assertEqual("", commands.parse("/").token)

    def test_paths_and_plain_text_are_not_commands(self):
        for text in ("/volume2/homes/a.md 讲了啥", "/api/ingest 为啥401", "/a.md", "/ 你好", "你好 /help", ""):
            with self.subTest(text=text):
                self.assertIsNone(commands.parse(text))


class SuggestTests(unittest.TestCase):
    def test_distance_counts_adjacent_swap_as_one(self):
        self.assertEqual(1, commands.distance("hepl", "help"))
        self.assertEqual(2, commands.distance("abc", "cab"))

    def test_suggest_nearest_commands(self):
        names = [cmd.name for cmd in commands.all_commands()]
        cases = {"hepl": "help", "schedul": "schedule", "todos": "todo", "notes": "note",
                 "statusx": "status", "sched": "schedule", "inbx": "inbox", "clean": "clear"}
        for word, expected in cases.items():
            with self.subTest(word=word):
                self.assertEqual(expected, commands.suggest(word, names)[0])
        self.assertEqual([], commands.suggest("xyz", names))
        self.assertEqual([], commands.suggest("qq", names))

    def test_suggestions_only_cover_commands_the_user_can_use(self):
        member = {"role": "member", "status": "active"}
        self.assertNotIn("/inbox", commands.unknown_reply("inbx", member))
        self.assertIn("`/inbox`", commands.unknown_reply("inbx", {"role": "pm", "status": "active"}))
        self.assertIn("`/help`", commands.unknown_reply("hepl", {"role": "unknown", "status": "unknown"}))


class RegistryTests(unittest.TestCase):
    def test_every_command_has_summary_and_help(self):
        for cmd in commands.all_commands():
            with self.subTest(cmd=cmd.name):
                self.assertTrue(cmd.summary)
                self.assertTrue(any(cmd.help_block(role) for role in ROLES))

    def test_subcommands_match_help(self):
        """帮助里写的 `/命令 子命令` 都要登记，登记的子命令至少有一种角色能在帮助里看到。"""
        for cmd in commands.all_commands():
            if not cmd.subcommands:
                continue
            with self.subTest(cmd=cmd.name):
                mentioned = set().union(*(commands.mentioned_subcommands(cmd, role) for role in ROLES))
                self.assertLessEqual(mentioned - {"help"}, set(cmd.subcommands))
                self.assertLessEqual(set(cmd.subcommands), mentioned)

    def test_duplicate_registration_is_rejected(self):
        with self.assertRaises(ValueError):
            commands.command("todo", level=commands.STAFF, summary="x", help="x")(AsyncMock())

    def test_project_commands_need_a_bound_project(self):
        bound = {cmd.name for cmd in commands.all_commands() if cmd.needs_bound_project}
        self.assertEqual({"schedule", "risk", "review", "status", "note", "todo"}, bound)


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        setup_world(self)
        self.reply = self.enterContext(patch.object(main.feishu, "send_reply", AsyncMock()))
        self.ai = self.enterContext(patch.object(main, "_agent_turn", AsyncMock()))

    async def send(self, text, who="pm", chat_type="p2p"):
        self.reply.reset_mock()
        self.ai.reset_mock()
        message = {"chat_id": "chat", "chat_type": chat_type, "message_type": "text",
                   "content": json.dumps({"text": text})}
        if chat_type == "group":
            message["mentions"] = [{"key": "@_user_1", "id": {"open_id": main.BOT_OPEN_ID or "bot"}}]
        await main.handle_message({"sender": {"sender_id": {"open_id": who}}, "message": message})
        return "\n\n".join(str(call.args[1]) for call in self.reply.await_args_list)

    async def assert_no_ai(self, text, who="pm", chat_type="p2p"):
        reply = await self.send(text, who, chat_type)
        self.ai.assert_not_awaited()
        self.assertTrue(reply, text)
        return reply

    async def test_unknown_commands_get_suggestions_instead_of_ai(self):
        self.assertIn("`/help`", await self.assert_no_ai("/hepl"))
        self.assertIn("`/schedule`", await self.assert_no_ai("/schedul"))
        self.assertIn("`/note`", await self.assert_no_ai("/notes 记一下"))
        self.assertIn("去掉开头的 /", await self.assert_no_ai("/xyz"))
        self.assertEqual([], db.list_facts(type_="knowledge", project="719"))

    async def test_prefix_no_longer_runs_another_command(self):
        reply = await self.assert_no_ai("/todos")
        self.assertIn("`/todo`", reply)
        self.assertIn("`/status`", await self.assert_no_ai("/statusx"))
        self.assertEqual([], db.list_todos(status=None, project="719"))

    async def test_todo_typos_are_caught_but_free_text_still_creates(self):
        for text, sub in (("/todo lsit", "list"), ("/todo dome 3", "done")):
            with self.subTest(text=text):
                self.assertIn(f"/todo {sub} 打错了", await self.assert_no_ai(text))
        self.assertEqual([], db.list_todos(status=None, project="719"))
        for text in ("/todo 买菜", "/todo买菜", "/todo fix login bug"):
            await self.assert_no_ai(text)
        self.assertEqual({"买菜", "fix login bug"}, {t["title"] for t in db.list_todos(status=None, project="719")})

    async def test_note_without_content_shows_usage(self):
        self.assertIn("/note [内容]", await self.assert_no_ai("/note"))
        self.assertEqual([], db.list_facts(type_="knowledge", project="719"))
        self.assertIn("已记录", await self.assert_no_ai("/note 记一下"))

    async def test_commands_without_arguments_do_not_run_with_extra_words(self):
        db.add_message("chat", "user", "旧消息", project="719")
        self.assertIn("后面不用带参数", await self.assert_no_ai("/clear all"))
        self.assertTrue(db.get_history_rows("chat", 10))
        self.assertIn("后面不用带参数", await self.assert_no_ai("/version 1"))
        self.assertIn("当前会话已结束", await self.assert_no_ai("/clear"))
        self.assertEqual([], db.get_history_rows("chat", 10))

    async def test_wrong_subcommands_show_usage(self):
        reply = await self.assert_no_ai("/risk lsit")
        self.assertIn("/risk list", reply)
        self.assertIn("**风险和问题**", reply)
        reply = await self.assert_no_ai("/admin usr list", who="admin")
        self.assertIn("/admin user", reply)
        self.assertIn("/admin help", reply)
        self.assertNotIn("**项目台账**", reply)

    async def test_help_variants(self):
        full = await self.assert_no_ai("/Help")
        self.assertEqual(full, await self.assert_no_ai("／help"))
        self.assertIn("**待办事项**", full)
        todo = await self.assert_no_ai("/help todo")
        self.assertTrue(todo.startswith("**待办事项**"))
        self.assertNotIn("**风险和问题**", todo)
        self.assertEqual(todo, await self.assert_no_ai("/todo help"))
        self.assertIn("`/help`", await self.assert_no_ai("/help hepl"))
        self.assertEqual(full, await self.assert_no_ai("/help zz"))
        self.assertIn("仅限管理员", await self.assert_no_ai("/help admin", who="member"))

    async def test_help_subcommand_never_reaches_handlers(self):
        with patch.object(main, "_send_to_admins", AsyncMock()) as admins:
            reply = await self.assert_no_ai("/join help", who="unknown")
        admins.assert_not_awaited()
        self.assertIn("/join 项目名", reply)

    async def test_permissions_and_registration(self):
        self.assertIn("仅限项目经理PM和管理员", await self.assert_no_ai("/todo list", who="member"))
        self.assertIn("`/help`", await self.assert_no_ai("/hepl", who="unknown"))
        self.assertIn("你尚未注册", await self.assert_no_ai("/todo", who="unknown"))
        self.assertIn("你尚未注册", await self.assert_no_ai("随便聊聊", who="unknown"))

    async def test_paths_still_go_to_ai(self):
        await self.send("/volume2/homes/a.md 讲了啥")
        self.ai.assert_awaited_once()

    async def test_group_chat(self):
        self.assertIn("`/help`", await self.assert_no_ai("/hepl", chat_type="group"))
        self.assertIn("请在私聊中使用 /meeting", await self.assert_no_ai("/meeting", chat_type="group"))

    async def test_unbound_member_project_commands(self):
        db.update_user("member", project="")
        self.assertEqual(main._UNBOUND_REPLY, await self.assert_no_ai("/schedule", who="member"))


class HelpTextTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_sections_keep_their_order_and_merge(self):
        text = main._help_text("super_admin", "active")
        titles = re.findall(r"^\*\*(.+?)\*\*$", text, re.M)
        expected = ["pm-assist 命令帮助", "账号和帮助", "会话", "里程碑", "风险和问题", "待办事项", "AI 洗盘",
                    "项目状态汇报", "会议索引（仅私聊）", "笔记和定时任务", "收件箱（待审建议）",
                    "资料吸收（温故知新）", "项目工作区（私聊）", "工作区配置（管理员，私聊）", "管理员命令"]
        self.assertEqual(expected, [t for t in titles if t in expected])
        self.assertEqual(1, titles.count("笔记和定时任务"))
        self.assertIn("- `/note [内容]` 快速记录笔记到知识库\n- `/remind` 或 `/remind list`", text)

    def test_role_specific_lines(self):
        admin = main._help_text("super_admin", "active")
        pm = main._help_text("pm", "active")
        self.assertIn("管理员直接加入", admin)
        self.assertNotIn("`/leave`", admin)
        self.assertIn("`/leave`", pm)
        self.assertNotIn("管理员直接加入", pm)
        self.assertIn("`/help [命令]`", pm)
        self.assertTrue(main._help_text("pm", "pending").endswith(commands.INACTIVE_FOOTER))


if __name__ == "__main__":
    unittest.main()
