"""个人记忆和「我的档案」（memory.py）：只有本人写、按项目注入、群聊不带背景、命令和工具都走操作层。"""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from support import reply, setup_world
import agent_tools  # noqa: F401  registers the tools
import ai_client
import db
import main
import memory
import ops


def as_(who, project="719", chat_type="p2p", via="agent"):
    return ops.Principal(db.get_user(who), via, chat_type, project, "chat")


def remember(who, content, type_="preference", **extra):
    return ops.call("memory.remember", {"content": content, "type": type_, **extra}, as_(who))


class OpsTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_remember_replace_and_forget(self):
        first = remember("pm", "周报先写进度")
        newer = remember("pm", "周报先写风险再写进度", replaces=first["id"])
        self.assertEqual(f"R{first['id']}", newer["replaced"])
        listed = ops.call("memory.list", {}, as_("pm"))["items"]
        self.assertEqual(["周报先写风险再写进度"], [i["content"] for i in listed])
        self.assertEqual("superseded", db.get_memory(first["id"], "pm")["status"])
        gone = ops.call("memory.forget", {"id": f"R{newer['id']}"}, as_("pm"))
        self.assertEqual("周报先写风险再写进度", gone["content"])
        self.assertEqual([], ops.call("memory.list", {}, as_("pm"))["items"])
        with self.assertRaises(ops.OpError) as caught:
            ops.call("memory.forget", {"id": newer["id"]}, as_("pm"))
        self.assertEqual("not_found", caught.exception.code)

    def test_memories_belong_to_one_person(self):
        mine = remember("pm", "叫我莹芳", "correction")
        self.assertEqual([], ops.call("memory.list", {}, as_("member"))["items"])
        with self.assertRaises(ops.OpError):
            ops.call("memory.forget", {"id": mine["id"]}, as_("member"))
        with self.assertRaises(ops.OpError) as caught:
            remember("pm", "只在 other 用", project="other")
        self.assertEqual("no_permission", caught.exception.code)
        with self.assertRaises(ops.OpError):
            remember("pm", "x" * (memory.CONTENT_LIMIT + 1))
        db.update_user("member", status="pending")
        with self.assertRaises(ops.OpError) as caught:
            remember("member", "未启用")
        self.assertEqual("no_permission", caught.exception.code)

    def test_writes_are_audited(self):
        remember("pm", "会议纪要用表格")
        with db.get_conn() as conn:
            row = conn.execute("SELECT op, via, actor FROM op_log ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(("memory.remember", "agent", "pm"), tuple(row))


class InjectionTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        db.add_user_project("pm", "other")

    def test_project_memories_stay_in_their_project_and_context_stays_out_of_groups(self):
        remember("pm", "回答尽量简短")
        remember("pm", "719 的报告用日文", project="719")
        remember("pm", "other 用英文", project="other")
        remember("pm", "下周起兼管 other", "context")
        p2p = memory.prompt_section(db.get_user("pm"), "719", "p2p")
        self.assertIn("回答尽量简短", p2p)
        self.assertIn("719 的报告用日文", p2p)
        self.assertIn("下周起兼管", p2p)
        self.assertNotIn("other 用英文", p2p)
        group = memory.prompt_section(db.get_user("pm"), "719", "group")
        self.assertIn("回答尽量简短", group)
        self.assertNotIn("下周起兼管", group)
        unbound = memory.prompt_section(db.get_user("pm"), None, "p2p")
        self.assertNotIn("719 的报告用日文", unbound)
        self.assertEqual("", memory.prompt_section(db.get_user("member"), "719", "p2p"))

    def test_injection_is_capped_and_marks_use(self):
        for i in range(memory.INJECT_ITEMS + 5):
            remember("pm", f"偏好 {i}")
        text = memory.prompt_section(db.get_user("pm"), "719", "p2p")
        self.assertEqual(memory.INJECT_ITEMS, text.count("\n- R"))
        self.assertIn("另有 5 条", text)
        used = [m for m in db.list_memories("pm") if m["use_count"]]
        self.assertEqual(memory.INJECT_ITEMS, len(used))

    def test_profile_in_a_group_names_only_this_project(self):
        remember("pm", "回答尽量简短")
        full = memory.profile(db.get_user("pm"), "719", "p2p")
        self.assertEqual({"719", "other"}, {p["name"] for p in full["projects"]})
        self.assertEqual(["回答尽量简短"], full["preferences"])
        group = memory.profile(db.get_user("pm"), "719", "group")
        self.assertEqual(["719"], [p["name"] for p in group["projects"]])
        self.assertNotIn("preferences", group)
        self.assertNotIn("other", memory.sender_line(db.get_user("pm"), "719", "group"))


class ToolTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def converse(self, script, *, question_id, text="记住：周报先写风险"):
        user = db.get_user("pm")
        api = AsyncMock(side_effect=script)
        with patch.object(ai_client._client.chat.completions, "create", api):
            result = asyncio.run(ai_client.converse(
                history=[{"role": "user", "content": text}], user=user, role=user["role"], chat_id="chat",
                chat_type="p2p", project="719", sender_info="", question_id=question_id, ai_text=text))
        return result, api

    @staticmethod
    def offered(api):
        return {t["function"]["name"] for t in api.await_args_list[0].kwargs.get("tools", [])}

    def test_the_model_can_remember_when_the_user_says_so(self):
        question = db.add_message("chat", "user", "记住：周报先写风险", project="719")
        result, api = self.converse([
            reply(calls=[("remember", {"content": "周报先写风险再写进度", "type": "preference"})]),
            reply("好的，记住了。")], question_id=question)
        self.assertIn("remember", self.offered(api))
        saved = db.list_memories("pm")
        self.assertEqual(["周报先写风险再写进度"], [m["content"] for m in saved])
        self.assertEqual(f"S{db.current_session('chat')}#{question}", saved[0]["source"])
        self.assertTrue(any("已记住" in note and "/memory" in note for note in result.memory_notes))

    def test_no_memory_tools_without_the_user_in_the_turn(self):
        _, api = self.converse([reply("好")], question_id=None)
        self.assertFalse({"remember", "forget"} & self.offered(api))
        question = db.add_message("chat", "user", "〔定时任务 #1〕记住这个", project="719")
        _, api = self.converse([reply("好")], question_id=question, text="〔定时任务 #1〕记住这个")
        self.assertFalse({"remember", "forget"} & self.offered(api))

    def test_memories_reach_the_system_prompt(self):
        remember("pm", "回答尽量简短")
        question = db.add_message("chat", "user", "进度？", project="719")
        _, api = self.converse([reply("正常")], question_id=question, text="进度？")
        system = api.await_args_list[0].kwargs["messages"][0]["content"]
        self.assertIn("回答尽量简短", system)


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        setup_world(self)
        self.reply = self.enterContext(patch.object(main.feishu, "send_reply", AsyncMock()))
        self.enterContext(patch.object(main, "_agent_turn", AsyncMock()))

    async def send(self, text, who="pm"):
        self.reply.reset_mock()
        message = {"chat_id": "chat", "chat_type": "p2p", "message_type": "text",
                   "content": json.dumps({"text": text})}
        await main.handle_message({"sender": {"sender_id": {"open_id": who}}, "message": message})
        return "\n\n".join(str(call.args[1]) for call in self.reply.await_args_list)

    async def test_memory_command_lists_and_deletes(self):
        self.assertIn("还没有个人记忆", await self.send("/memory"))
        kept = remember("pm", "回答尽量简短")
        remember("pm", "表格优先")
        listed = await self.send("/memory")
        self.assertIn(f"R{kept['id']}", listed)
        self.assertIn("表格优先", listed)
        self.assertIn("回答尽量简短", await self.send(f"/memory delete R{kept['id']}"))
        self.assertIn("确定的话", await self.send("/memory delete all"))
        self.assertEqual(1, len(db.list_memories("pm")))
        self.assertIn("已删除 1 条", await self.send("/memory delete all 确认"))
        self.assertEqual([], db.list_memories("pm"))

    async def test_me_shows_the_profile(self):
        remember("pm", "回答尽量简短")
        text = await self.send("/me")
        self.assertIn("杜莹芳", text)
        self.assertIn("回答尽量简短", text)


if __name__ == "__main__":
    unittest.main()
