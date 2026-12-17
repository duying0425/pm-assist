"""会话存档（sessions.py、db.chat_sessions）：会话边界、按项目通道回放、存档检索和删除、迁移的撤回。"""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock

from support import reply, setup_world
import agent
import agent_tools  # noqa: F401  registers the tools
import db
import main
import ops
import sessions


def age(session_id, hours):
    """把一个会话的时间往前拨，模拟空闲。"""
    with db.get_conn() as conn:
        conn.execute("UPDATE chat_sessions SET last_at=datetime('now', ?), started_at=datetime('now', ?)"
                     " WHERE id=?", (f"-{hours} hours", f"-{hours + 1} hours", session_id))


def agent_of(who, project="719", chat_type="p2p", chat="chat"):
    return ops.Principal(db.get_user(who), "agent", chat_type, project, chat)


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_messages_share_a_session_until_it_goes_idle(self):
        db.add_message("chat", "user", "第一问", project="719")
        first = db.current_session("chat")
        db.add_message("chat", "assistant", "第一答", project="719")
        self.assertEqual(first, db.current_session("chat"))
        age(first, 13)
        self.assertIsNone(db.current_session("chat"))
        db.add_message("chat", "user", "隔天再问", project="719")
        second = db.current_session("chat")
        self.assertNotEqual(first, second)
        ended = db.get_session(first)
        self.assertEqual(("ended", "idle"), (ended["status"], ended["end_reason"]))
        # 新会话只回放自己的消息
        history, summary = agent.history_messages("chat", db.get_user("pm"), 20, "719")
        self.assertEqual(1, len(history))
        self.assertEqual("", summary)   # 旧会话还没有摘要

    def test_previous_summary_is_carried_after_idle_but_not_after_clear(self):
        db.add_message("chat", "user", "样品交付怎么样", project="719")
        first = db.current_session("chat")
        age(first, 13)
        db.add_message("chat", "user", "继续", project="719")
        fake = AsyncMock(return_value=reply(json.dumps({"title": "样品交付", "summary": "约定周五交样品。"})))
        self.assertEqual(1, asyncio.run(sessions.summarize_ended(create=fake, model="m")))
        _, summary = agent.history_messages("chat", db.get_user("pm"), 20, "719")
        self.assertIn("约定周五交样品", summary)
        self.assertIn(f"S{first}", summary)
        # 换到别的项目通道，或已无权访问时不带
        self.assertEqual("", agent.history_messages("chat", db.get_user("pm"), 20, "other")[1])
        db.end_session("chat")
        asyncio.run(sessions.summarize_ended(create=fake, model="m"))
        db.add_message("chat", "user", "重新开始", project="719")
        self.assertEqual("", agent.history_messages("chat", db.get_user("pm"), 20, "719")[1])

    def test_failed_summaries_stop_after_three_tries(self):
        db.add_message("chat", "user", "问题", project="719")
        db.end_session("chat")
        broken = AsyncMock(return_value=reply("不是 JSON"))
        for _ in range(4):
            asyncio.run(sessions.summarize_ended(create=broken, model="m"))
        self.assertEqual(3, broken.await_count)
        self.assertEqual("failed", db.list_sessions("chat")[0]["status"])

    def test_clear_keeps_the_archive_and_blocks_late_writes(self):
        question = db.add_message("chat", "user", "问题", project="719")
        ended = db.end_session("chat")
        self.assertEqual([], db.get_history_rows("chat", 10))
        self.assertIsNone(db.add_message("chat", "assistant", "迟到的答复", after_id=question))
        self.assertEqual(["问题"], [r["content"] for r in db.session_rows(ended)])
        self.assertEqual("clear", db.get_session(ended)["end_reason"])


class LaneTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        db.add_user_project("pm", "other")

    def test_turns_of_another_project_are_not_replayed(self):
        db.add_message("chat", "user", "719 进度？", project="719")
        db.add_message("chat", "assistant", "719 正常", project="719")
        db.add_message("chat", "user", "other 进度？", project="other")
        db.add_message("chat", "assistant", "other 延期", project="other")
        db.add_message("chat", "user", "今天几号", project="")
        db.add_message("chat", "assistant", "12 月 17 日", project="")
        history, _ = agent.history_messages("chat", db.get_user("pm"), 20, "719")
        text = str(history)
        self.assertIn("719 正常", text)
        self.assertIn("今天几号", text)
        self.assertNotIn("other", text)
        self.assertIn("other 延期", str(agent.history_messages("chat", db.get_user("pm"), 20, "other")[0]))
        # 没有当前项目（未绑定）时不分通道
        self.assertEqual(6, len(sessions.in_lane(db.get_history_rows("chat", 20), sessions.lane_of(None))))

    def test_window_summaries_are_kept_per_lane(self):
        for i in range(8):
            for project in ("719", "other"):
                db.add_message("chat", "user", f"{project} 问{i}", project=project)
                db.add_message("chat", "assistant", f"{project} 答{i}", project=project)
        api = AsyncMock(return_value=reply("719 早先讨论了样品。"))
        asyncio.run(agent.compact_history("chat", 8, "719", create=api, model="m"))
        sent = api.await_args.kwargs["messages"][1]["content"]
        self.assertIn("719 问0", sent)
        self.assertNotIn("other", sent)
        self.assertIn("719 早先讨论了样品。", agent.history_messages("chat", db.get_user("pm"), 8, "719")[1])
        self.assertNotIn("样品", agent.history_messages("chat", db.get_user("pm"), 8, "other")[1])


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        db.add_message("chat", "user", "样品交付延期怎么办", project="719")
        db.add_message("chat", "assistant", "建议和供应商确认新日期", project="719")
        self.old = db.end_session("chat")
        db.add_message("chat", "user", "other 的样品", project="other")
        db.add_message("chat", "assistant", "other 样品已到", project="other")
        self.hidden = db.end_session("chat")
        db.add_message("chat", "user", "现在的问题", project="719")

    def test_search_and_read_respect_current_access(self):
        found = ops.call("conversation.search", {"keyword": "样品"}, agent_of("pm"))
        self.assertEqual([f"S{self.old}"], [i["ref"] for i in found["items"]])
        self.assertIn("样品交付", found["items"][0]["hits"][0]["text"])
        read = ops.call("conversation.read", {"id": f"S{self.old}"}, agent_of("pm"))
        self.assertEqual(2, read["total_messages"])
        hidden = ops.call("conversation.read", {"id": self.hidden}, agent_of("pm"))
        self.assertEqual((0, 2), (hidden["total_messages"], hidden["hidden"]))
        with self.assertRaises(ops.OpError):
            ops.call("conversation.read", {"id": self.old}, agent_of("pm", chat="another"))
        listed = ops.call("conversation.list", {}, agent_of("pm"))
        self.assertEqual("进行中", listed["items"][0]["status"])

    def test_the_model_can_search_the_archive(self):
        ctx = agent.Ctx(user=db.get_user("pm"), role="pm", chat_id="chat", project="719")
        tools = {t.name for t in agent.offered_tools(ctx)}
        self.assertLessEqual({"search_conversations", "read_conversation"}, tools)
        background = agent.Ctx(user=db.get_user("pm"), role="pm", chat_id="chat", project="719", depth=1)
        self.assertNotIn("search_conversations", {t.name for t in agent.offered_tools(background)})

    def test_history_command_lists_searches_shows_and_deletes(self):
        principal = ops.Principal(db.get_user("pm"), "command", "p2p", "719", "chat")
        self.assertIn(f"S{self.old}", main._handle_history([], principal))
        self.assertIn("建议和供应商确认新日期", main._handle_history(["show", f"S{self.old}"], principal))
        self.assertIn(f"S{self.old}", main._handle_history(["search", "样品"], principal))
        self.assertIn("不能恢复", main._handle_history(["delete", "all"], principal))
        self.assertIn(f"已删除会话 S{self.old}", main._handle_history(["delete", f"S{self.old}"], principal))
        self.assertIsNone(db.get_session(self.old))
        self.assertIn("已删除 2 个会话", main._handle_history(["delete", "all", "确认"], principal))
        self.assertEqual([], db.get_history_rows("chat", 10))
        self.assertEqual("conversation.delete", db.list_op_log(limit=1)[0]["op"])

    def test_only_project_staff_delete_a_group_archive(self):
        db.add_message("group", "user", "群里的问题", project="719")
        member = ops.Principal(db.get_user("member"), "command", "group", "719", "group")
        with self.assertRaises(ops.OpError) as caught:
            ops.call("conversation.delete", {"id": "all"}, member)
        self.assertEqual("no_permission", caught.exception.code)
        pm = ops.Principal(db.get_user("pm"), "command", "group", "719", "group")
        self.assertEqual(1, ops.call("conversation.delete", {"id": "all"}, pm)["deleted"])


class RebindTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_rebinding_a_group_ends_its_session_without_deleting_it(self):
        db.add_message("group", "user", "旧项目问题", project="719")
        session = db.current_session("group")
        self.assertIn("已绑定", main._handle_admin_project(["bind", "other"], "admin", "group"))
        self.assertIsNone(db.current_session("group"))
        self.assertEqual(("rebind", 1), (db.get_session(session)["end_reason"], db.get_session(session)["messages"]))


class MigrationTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_legacy_messages_become_sessions_and_roll_back(self):
        with db.get_conn() as conn:
            conn.executemany("INSERT INTO conversations(chat_id, role, content, project, created_at)"
                             " VALUES(?,?,?,?,?)", [
                                 ("old", "user", "很早的问题", "719", "2026-01-01 08:00:00"),
                                 ("old", "assistant", "很早的答复", "719", "2026-01-01 08:01:00"),
                                 ("fresh", "user", "刚才的问题", "719", "2099-01-01 00:00:00")])
            last = conn.execute("SELECT MAX(id) FROM conversations WHERE chat_id='old'").fetchone()[0]
        db.revert_migration("chat_sessions")
        with db.get_conn() as conn:
            self.assertEqual(0, conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name='chat_sessions'").fetchone()[0])
            conn.execute("INSERT INTO conversation_summaries(chat_id, summary, upto_id, projects)"
                         " VALUES('old', '旧摘要', ?, '[\"719\"]')", (last,))
        db.init_db()   # 再次升级：旧消息归档成会话
        old = db.list_sessions("old")[0]
        self.assertEqual(("ended", "legacy", 2), (old["status"], old["end_reason"], old["messages"]))
        self.assertEqual("旧摘要", db.get_window_summary(old["id"], "719")["summary"])
        self.assertIsNotNone(db.current_session("fresh"))
        db.add_message("fresh", "user", "再问", project="719")
        db.end_session("fresh")
        db.add_message("old", "user", "新会话", project="719")
        db.revert_migration("chat_sessions")
        with db.get_conn() as conn:
            left = {r[0] for r in conn.execute("SELECT content FROM conversations")}
        # 用 /clear 结束的会话按旧版语义删掉；其余消息留着
        self.assertEqual({"很早的问题", "很早的答复", "新会话"}, left)
        db.init_db()


if __name__ == "__main__":
    unittest.main()
