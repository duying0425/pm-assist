"""服务端标记：出口、回放、摘要三处共用一份登记。"""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock

from support import reply, setup_world

import agent
import db
import marks
import workspace


class StripTests(unittest.TestCase):
    def test_footer_blocks_are_cut_and_inline_marks_dropped(self):
        text = ("〔发送时间 2026-12-17 09:12〕\n已整理好。\n\n" + marks.FILE_SOURCE + "\n02/甲.md\n\n"
                + marks.MEETING_SOURCE + "\nM3 · 2026-12-01 周会")
        answer, found = marks.strip(text)
        self.assertEqual(answer, "已整理好。")
        self.assertEqual(found, ["file_source", "sent_at"])
        self.assertTrue(marks.footer(text).startswith(marks.FILE_SOURCE))

    def test_echoed_tool_note_and_legacy_lines_are_removed(self):
        text = ("好的，加一条待办。\n会议 M12 · 2026-11-26 周会\n已记住：周五交报告（/memory 可查看和删除）\n\n"
                + agent.NOTE_MARK + "\nquery_todos() → #T3")
        self.assertEqual(marks.strip(text), ("好的，加一条待办。", ["legacy_meeting_line", "legacy_memory_line",
                                                                   "tool_note"]))

    def test_plain_text_is_untouched(self):
        text = "项目文件来源是共享盘\n会议 M12 的结论"
        self.assertEqual(marks.strip(text), (text, []))

    def test_workspace_uses_the_registered_heading(self):
        self.assertIs(workspace.FILE_SOURCE, marks.FILE_SOURCE)


class ReplayTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_replay_keeps_model_words_and_moves_traces_to_the_system_prompt(self):
        question = db.add_message("chat", "user", "帮我加个待办：周五前发报告", project="719")
        shown = ("〔发送时间 2026-12-17 09:12〕\n已生成待审建议。\n\n" + marks.FILE_SOURCE + "\n02/甲.md\n\n"
                 + marks.MEMORY + "\n已记住：周五交报告（/memory 可查看和删除）")
        db.add_message("chat", "assistant", shown, project="719", trace="propose_ledger_changes(1)",
                       after_id=question)
        history, context = agent.history_messages("chat", db.get_user("pm"), 20, "719")
        self.assertEqual(history[1]["content"], "已生成待审建议。")
        self.assertIn("propose_ledger_changes(1)", context)
        self.assertIn("02/甲.md", context)
        self.assertNotIn("〔发送时间", history[1]["content"])

    def test_compaction_input_is_stripped(self):
        for i in range(14):
            db.add_message("chat", "user", f"问题 {i}", project="719")
            db.add_message("chat", "assistant", f"答复 {i}\n\n{marks.FILE_SOURCE}\n02/{i}.md", project="719",
                           trace=f"read_document({i})")
        create = AsyncMock(return_value=reply("摘要"))
        asyncio.run(agent.compact_history("chat", 6, "719", create=create, model="m"))
        sent = json.loads(create.await_args.kwargs["messages"][1]["content"])
        self.assertTrue(all(marks.FILE_SOURCE not in m["content"] for m in sent["较早对话"]))


if __name__ == "__main__":
    unittest.main()
