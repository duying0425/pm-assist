"""答复规则：耗时工具单列、检索没扫完时服务端说明覆盖范围、问题个数和「他/她」可数。"""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from support import ai_client, bind, reply, setup_world, write
import agent
import chat as chat_mod
import db
import marks
import workspace
from evals import run as evals_run


class ReplyRuleTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        bind(self)

    def ask(self, script, text="问题"):
        user = db.get_user("pm")
        api = AsyncMock(side_effect=script)
        with patch.object(ai_client._client.chat.completions, "create", api):
            result = asyncio.run(ai_client.converse(
                history=[{"role": "user", "content": text}], user=user, role=user["role"], chat_id="chat",
                chat_type="p2p", project="719", sender_info=chat_mod.sender_info(user)))
        return result, api

    def test_costly_tools_are_listed_with_when_not_to_use(self):
        _, api = self.ask([reply("好的")])
        system = api.await_args_list[0].kwargs["messages"][0]["content"]
        self.assertIn("耗时的工具", system)
        self.assertIn("- search_text：不该用时：用户只是让你记一条", system)
        tools = {t["function"]["name"]: t["function"]["description"] for t in api.await_args_list[0].kwargs["tools"]}
        self.assertIn("不该用时", tools["query_people"])
        self.assertIn("一条答复最多一个问题", system)

    def test_incomplete_search_gets_a_coverage_footer(self):
        write(self, "a.md", "样品")
        scan = {"project": "719", "pattern": "样品", "hits": [], "files_with_hits": 0, "scanned_files": 3,
                "complete": False, "stopped": "时间用完"}
        with patch.object(workspace, "grep", return_value=scan):
            result, _ = self.ask([reply(calls=[("search_text", {"pattern": "样品"})]), reply("没找到。")])
        self.assertIn(marks.COVERAGE + "\n检索正文「样品」没有扫完（时间用完），没找到不代表没有。", result.text)
        self.assertEqual(marks.strip(result.text)[0], "没找到。")

    def test_complete_search_adds_nothing(self):
        write(self, "a.md", "样品")
        result, _ = self.ask([reply(calls=[("search_text", {"pattern": "样品"})]), reply("找到了。")])
        self.assertNotIn(marks.COVERAGE, result.text)

    def test_reply_style_counts_questions_and_pronouns(self):
        self.assertEqual(agent.reply_style("王磊确认了吗？他们说他周三有空?"), {"questions": 2, "pronouns": 1})

    def test_eval_check_flags_forbidden_tools_questions_and_pronouns(self):
        turn = {"calls": [{"tool": "query_people", "args": "{}", "status": "ok"}],
                "answer": "要我设截止日期吗？负责人是谁？他会做吗？", "meta": {}, "pending": [1], "writes": []}
        failures = evals_run.check({"tools_none": ["query_people"], "max_questions": 1, "no_pronoun": True},
                                   turn, None)
        self.assertEqual(len(failures), 3)


if __name__ == "__main__":
    unittest.main()
