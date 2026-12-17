"""Exercise the actual turn and Feishu callback paths with an isolated database."""
import asyncio
from contextlib import closing
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import BackgroundTasks

from support import ai_client, agent, bind, db, main, reply, setup_world, tool_messages, write


class ContinuationTests(unittest.IsolatedAsyncioTestCase):
    chat = "oc_test"
    question = "核对纪要和台账。"

    def setUp(self):
        setup_world(self)
        bind(self)
        write(self, "纪要.md", "第一份材料的核对标记。")
        db.set_setting("agent_max_rounds", "1")
        db.add_fact("milestone", "交付", "交付日期待确认", project="719")
        db.add_todo("核对纪要", project="719")
        self.user = db.get_user("pm")
        self.model = self.enterContext(patch.object(ai_client._client.chat.completions, "create", new_callable=AsyncMock))
        self.messages = []

        async def send(chat, card, *_):
            self.messages.append(("send", main.feishu.render(card) if main.views.is_view(card) else card))

        async def update(message_id, card, *_):
            self.messages.append(("update", card))
            return True

        self.enterContext(patch.object(main.feishu, "send_card_return_id", AsyncMock(return_value="om_thinking")))
        self.enterContext(patch.object(main.feishu, "send_reply", send))
        self.enterContext(patch.object(main.feishu, "update_message_card", update))
        self.enterContext(patch.object(ai_client, "compact_history", AsyncMock()))

    def cards(self):
        return [c for kind, c in self.messages if kind == "send" and
                c.get("header", {}).get("title", {}).get("content") == "是否继续查询"]

    def rows(self):
        with closing(db.get_conn()) as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM agent_continuations ORDER BY attempt")]

    async def first_turn(self):
        question_id = db.add_message(self.chat, "user", self.question, project="719")
        await main._agent_turn(self.chat, "p2p", self.user, "719", self.question, question_id)

    async def click(self, index=0, *, actor="pm", event_id="evt_click", chat=None):
        row = self.cards()[-1]["body"]["elements"][-2]
        button = row["columns"][index]["elements"][0]
        value = button["value"]
        body = {"schema": "2.0", "header": {"event_type": "card.action.trigger", "event_id": event_id,
                  "token": main.FEISHU_VERIFICATION_TOKEN}, "event": {
                      "operator": {"open_id": actor}, "action": {"tag": "button", "value": value},
                      "context": {"open_message_id": "om_card", "open_chat_id": chat or self.chat}}}
        tasks = BackgroundTasks()
        response = await main.feishu_webhook(Mock(json=AsyncMock(return_value=body)), tasks)
        return response, tasks

    def script_partial(self):
        self.model.side_effect = [
            reply(calls=[("read_document", {"path": "纪要.md"})]),
            reply("已核对纪要。\n**未覆盖范围：**台账交付里程碑。"),
        ]

    async def test_claim_once_and_resume_using_tools_and_sources_from_prior_budget(self):
        self.model.side_effect = [reply(calls=[("read_document", {"path": "纪要.md"}), ("query_todos", {})]),
                                  reply("已核对纪要和待办。\n**未覆盖范围：**台账交付里程碑。")]
        await self.first_turn()
        row, = self.rows()
        self.assertEqual(("pending", 1, "pm", "719"), (row["status"], row["attempt"], row["open_id"], row["project"]))
        self.assertIn("第一份材料的核对标记", row["messages"])
        self.assertIn("纪要.md", row["context"])
        card, = self.cards()
        self.assertFalse(card["config"]["enable_forward"])
        self.assertIn("工具调用 2 次、1 轮", str(card))
        self.assertIn("未覆盖范围：台账交付里程碑", str(card))
        self.assertIn("已核对纪要", str(self.messages[-2][1]))

        refused, tasks = await self.click(actor="other-pm")
        self.assertEqual({"toast"}, set(refused))
        self.assertEqual([], tasks.tasks)
        refused, tasks = await self.click(chat="oc_other")
        self.assertEqual("error", refused["toast"]["type"])
        self.assertEqual([], tasks.tasks)
        callbacks = await asyncio.gather(self.click(), self.click())
        (accepted, jobs), (duplicate, tasks) = sorted(callbacks, key=lambda result: not result[1].tasks)
        self.assertEqual("success", accepted["toast"]["type"])
        self.assertEqual("running", self.rows()[0]["status"])
        self.assertEqual(2, self.model.await_count)  # The callback returns before starting the model.
        self.assertEqual({"toast"}, set(duplicate))
        self.assertIn("已处理", duplicate["toast"]["content"])
        self.assertEqual([], tasks.tasks)

        self.model.side_effect = [
            reply(calls=[("query_facts", {"types": ["milestone"]})]),
            reply("已核对纪要.md、待办 #T1 和交付里程碑。"),
        ]
        db.set_setting("agent_max_rounds", "2")
        await jobs()
        self.assertEqual("done", self.rows()[0]["status"])
        self.assertEqual("[]", self.rows()[0]["messages"])
        prompt = self.model.await_args_list[2].kwargs["messages"]
        self.assertEqual({"role": "system", "content": agent.CONTINUE_PROMPT}, prompt[-1])
        self.assertIn(self.question, str(prompt))
        self.assertIn("第一份材料的核对标记", str(prompt))
        self.assertIn("已核对纪要", str(prompt))
        resumed, first = db.recent_agent_turns(2)
        self.assertNotEqual(resumed["turn_id"], first["turn_id"])
        self.assertEqual(["query_facts", "__turn__"], [r["tool"] for r in db.get_agent_traces(resumed["turn_id"])])
        self.assertEqual([], json.loads(resumed["args"])["fabricated"])
        history = db.get_history_rows(self.chat, 10)
        self.assertEqual("继续查", history[-2]["content"])
        self.assertIn("纪要.md", history[-1]["content"])
        self.assertIn("read_document(纪要.md)", history[-1]["trace"])

    async def test_expired_and_daily_pruning(self):
        self.script_partial()
        await self.first_turn()
        with closing(db.get_conn()) as conn, conn:
            conn.execute("UPDATE agent_continuations SET created_at=datetime('now','-31 minutes')")
        expired, tasks = await self.click()
        self.assertIn("过期", expired["toast"]["content"])
        self.assertEqual([], tasks.tasks)
        self.assertEqual("expired", self.rows()[0]["status"])
        with patch.object(main, "_do_db_backup"), patch.object(main.intake, "backup_originals", return_value=0):
            await main._backup_db()
        self.assertEqual([], self.rows())

    async def test_decline_updates_card_and_never_starts_loop(self):
        self.script_partial()
        await self.first_turn()
        result, tasks = await self.click(index=1)
        self.assertIn("已结束", str(result["card"]))
        self.assertEqual("declined", self.rows()[0]["status"])
        self.assertEqual([], tasks.tasks)
        rejected, tasks = await self.click()
        self.assertEqual({"toast"}, set(rejected))
        self.assertEqual([], tasks.tasks)
        self.assertEqual(2, self.model.await_count)

    async def test_cancelled_account_cannot_resume(self):
        self.script_partial()
        await self.first_turn()
        db.update_user("pm", status="inactive")
        refused, tasks = await self.click()
        self.assertEqual("error", refused["toast"]["type"])
        self.assertEqual([], tasks.tasks)
        self.assertEqual(2, self.model.await_count)

    async def test_checks_scope_again_after_claim(self):
        self.script_partial()
        await self.first_turn()
        _, jobs = await self.click()
        db.update_user("pm", project="other")
        await jobs()
        self.assertEqual(2, self.model.await_count)
        self.assertIn("权限或资料范围已变化", str(self.messages[-1][1]))

    async def test_admin_resumes_with_pm_permissions(self):
        db.update_user("admin", project="719")
        self.user = db.get_user("admin")
        self.script_partial()
        await self.first_turn()
        saved, = self.rows()
        permissions = json.loads(saved["context"])["permissions"]
        self.assertEqual(("pm", "719"), (permissions["role"], permissions["project"]))
        _, jobs = await self.click(actor="admin")
        self.model.side_effect = [reply(calls=[("query_todos", {"project": "other"}), ("query_todos", {})]),
                                  reply("只核对了 719 待办。")]
        await jobs()
        tools = tool_messages(self.model.await_args_list[-1].kwargs["messages"])
        denied, own = tools["call-0-query_todos"], tools["call-1-query_todos"]
        self.assertEqual("no_permission", denied["error"])
        self.assertEqual(("719", 1), (own["project"], own["total"]))

    async def test_clear_after_claim_prevents_replaying_old_messages(self):
        self.script_partial()
        await self.first_turn()
        _, jobs = await self.click()
        db.end_session(self.chat)
        await jobs()
        self.assertEqual("expired", self.rows()[0]["status"])
        self.assertEqual(2, self.model.await_count)
        self.assertEqual([], db.get_history_rows(self.chat, 10))

    async def test_context_stop_does_not_offer_continuation(self):
        db.set_setting("model_context_tokens", "100")
        self.model.return_value = reply("请把查询范围缩小到一个月。")
        await self.first_turn()
        self.assertEqual([], self.rows())
        self.assertEqual([], self.cards())
        self.assertIn("上下文接近模型窗口上限", self.model.await_args.kwargs["messages"][-1]["content"])

    async def test_result_and_time_limits_offer_continuation(self):
        db.set_setting("agent_max_rounds", "3")
        db.set_setting("agent_result_chars", "10")
        self.script_partial()
        await self.first_turn()
        self.assertIn("累计工具结果达到上限", self.model.await_args.kwargs["messages"][-1]["content"])
        db.set_setting("agent_seconds", "1")
        self.model.side_effect = None
        self.model.return_value = reply("未覆盖范围：纪要和台账。")
        await self.first_turn()
        self.assertIn("时间预算即将用完", self.model.await_args.kwargs["messages"][-1]["content"])
        self.assertEqual(2, len(self.cards()))

    async def test_progress_heartbeat_refreshes_before_the_model_returns(self):
        progress = asyncio.Event()

        async def update(message_id, card, *_):
            self.messages.append(("update", card))
            progress.set()
            return True

        async def model(**options):
            await asyncio.wait_for(progress.wait(), 1)
            return reply("已核对。")

        self.model.side_effect = model
        with patch.object(main, "_THINKING_HEARTBEAT_SECONDS", 0.01), patch.object(main.feishu, "update_message_card", update):
            await self.first_turn()
        self.assertIn("已用", str(self.messages[0][1]))
        self.assertIn("已核对。", str(self.messages[-1][1]))

    async def test_at_most_three_resumes(self):
        def script(number):
            return [reply(calls=[("query_facts", {"id": number})]), reply(f"已核对 {number} 份。\n未覆盖范围：其余记录。")]

        self.model.side_effect = [response for n in range(1, 5) for response in script(n)]
        await self.first_turn()
        for n in range(agent.MAX_CONTINUATIONS):
            _, jobs = await self.click(event_id=f"evt_{n}")
            await jobs()
        self.assertEqual(8, self.model.await_count)
        self.assertEqual([1, 2, 3], [r["attempt"] for r in self.rows()])
        self.assertEqual(3, len(self.cards()))
        self.assertEqual({"done"}, {r["status"] for r in self.rows()})

    async def test_style_findings_are_visible_in_trace_and_keep_answer(self):
        answer = "| #3 | 会议检查 |\n- #4. 用中文说明 owner_is 和 meeting_item_id。\n交付是 #1，另有 #999。"
        self.model.side_effect = [reply(calls=[("query_facts", {})]), reply(answer)]
        db.set_setting("agent_max_rounds", "3")
        await self.first_turn()
        turn, = db.recent_agent_turns(1)
        meta = json.loads(turn["args"])
        self.assertEqual(["meeting_item_id", "owner_is"], meta["internal_fields"])
        self.assertEqual(["#3", "#4"], meta["hash_list_numbers"])
        self.assertEqual(["#999"], meta["fabricated"])
        self.assertEqual(answer, self.messages[-1][1]["body"]["elements"][0]["content"])
        self.assertIn("疑似用 # 编号：#3、#4", main._handle_admin_trace([]))
