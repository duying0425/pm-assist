"""网页端对话（/app/api/*）：和飞书同一套一轮对话（chat.py）和按钮处理（actions.py）。"""
import time
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support import ai_client, bind, reply, setup_world, write

import db  # noqa: E402
import notify  # noqa: E402
import web_app  # noqa: E402
import web_auth  # noqa: E402


class WebChatTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        bind(self)
        app = FastAPI()
        app.include_router(web_auth.router)
        app.include_router(web_app.router)
        self.client = self.enterContext(TestClient(app, follow_redirects=False))
        self.model = self.enterContext(patch.object(ai_client._client.chat.completions, "create",
                                                    new_callable=AsyncMock))
        self.enterContext(patch.object(ai_client, "compact_history", AsyncMock()))
        self.login("pm")

    def login(self, who):
        user = db.get_user(who)
        self.client.cookies.set("pm_session", web_auth.sign(
            {"open_id": who, "name": user["name"], "role": user["role"], "exp": time.time() + 60}))

    def say(self, text, *script):
        self.model.side_effect = list(script)
        return self.client.post("/app/api/chat", json={"text": text})

    def test_reply_is_saved_in_web_chat_or_the_feishu_private_chat(self):
        answer = self.say("现在什么阶段", reply("联调测试阶段。"))
        self.assertEqual(200, answer.status_code, answer.text)
        self.assertEqual("联调测试阶段。", answer.json()["reply"])
        rows = db.get_history_rows("web:pm", 10)
        self.assertEqual([("user", "现在什么阶段"), ("assistant", "联调测试阶段。")],
                         [(r["role"], r["content"]) for r in rows])
        # 在飞书私聊过的人：网页端接着那个会话
        db.record_user_chat("pm", "oc_pm", "p2p")
        self.say("下一步呢", reply("准备验收。"))
        self.assertEqual(["下一步呢", "准备验收。"], [r["content"] for r in db.get_history_rows("oc_pm", 10)])

    def test_private_flag_and_project_files(self):
        write(self, "纪要.md", "杜莹芳负责发报告。")
        answer = self.say("纪要里我要做什么", reply(calls=[("read_document", {"path": "纪要.md"})]),
                          reply("你负责发报告。")).json()
        self.assertTrue(answer["private"])

    def test_suggestion_card_is_a_view_and_its_buttons_work_on_the_web(self):
        answer = self.say("记一下要整理纪要",
                          reply(calls=[("propose_ledger_changes", {"items": [{"kind": "new_todo", "title": "整理纪要"}]})]),
                          reply("建议加一条待办。")).json()
        view, = answer["followups"]
        self.assertEqual(1, view["view"])
        approve = next(b for blk in view["blocks"] for b in blk.get("actions", [])
                       if b["value"]["action"] == "candidate_approve")
        pressed = self.client.post("/app/api/action", json={"value": approve["value"]})
        self.assertEqual(200, pressed.status_code, pressed.text)
        self.assertEqual(1, pressed.json()["card"]["view"])
        self.assertIn("整理纪要", [t["title"] for t in db.list_todos(project="719")])

    def test_member_gets_no_suggestion_card_and_cannot_press_pm_buttons(self):
        self.login("member")
        answer = self.say("记一下要整理纪要",
                          reply(calls=[("propose_ledger_changes", {"items": [{"kind": "new_todo", "title": "x"}]})]),
                          reply("好的。")).json()
        self.assertEqual([], answer["followups"])

    def test_clarify_option_continues_the_conversation(self):
        answer = self.say("帮我安排", reply(calls=[("ask_user", {"question": "哪周？", "options": ["本周", "下周"]})]),
                          reply("请先确认时间。")).json()
        clarify, = answer["followups"]
        option = clarify["blocks"][2]["actions"][1]["value"]
        self.assertEqual(("clarify_option", "下周", "web:pm"), (option["action"], option["text"], option["chat_id"]))
        self.model.side_effect = [reply("下周三下午可以。")]
        pressed = self.client.post("/app/api/action", json={"value": option}).json()
        self.assertEqual("下周三下午可以。", pressed["turn"]["reply"])
        self.assertIn("关于之前的问题：帮我安排", db.get_history_rows("web:pm", 10)[-2]["content"])
        # 别人的选项点不了
        self.assertEqual(400, self.client.post("/app/api/action",
                                               json={"value": {**option, "sender_open_id": "other-pm"}}).status_code)

    def test_continuation_from_the_web(self):
        write(self, "纪要.md", "第一份材料的核对标记。")
        db.set_setting("agent_max_rounds", "1")
        answer = self.say("核对纪要", reply(calls=[("read_document", {"path": "纪要.md"})]),
                          reply("已核对纪要。\n**未覆盖范围：**台账交付里程碑。")).json()
        card, = answer["followups"]
        self.assertEqual("是否继续查询", card["title"])
        go = card["blocks"][-2]["actions"][0]["value"]
        self.model.side_effect = [reply("交付里程碑也核对了。")]
        db.set_setting("agent_max_rounds", "2")
        pressed = self.client.post("/app/api/action", json={"value": go}).json()
        self.assertEqual("已开始继续查询。", pressed["toast"])
        self.assertTrue(pressed["turn"]["reply"].startswith("交付里程碑也核对了。"))
        again = self.client.post("/app/api/action", json={"value": go}).json()
        self.assertNotIn("turn", again)

    def test_refusals(self):
        self.assertEqual(400, self.client.post("/app/api/chat", json={"text": "/todo"}).status_code)
        self.assertEqual(400, self.client.post("/app/api/chat", json={"text": "  "}).status_code)
        self.assertEqual(400, self.client.post("/app/api/action",
                                               json={"value": {"action": "onboarding_now"}}).status_code)
        self.client.cookies.clear()
        self.assertEqual(401, self.client.post("/app/api/chat", json={"text": "你好"}).status_code)
        self.assertEqual(302, self.client.get("/app/").status_code)

    def test_new_conversation_ends_the_session(self):
        self.say("现在什么阶段", reply("联调测试阶段。"))
        self.assertTrue(self.client.post("/app/api/new").json()["ended"])
        self.model.side_effect = [reply("还是联调测试阶段。")]
        self.client.post("/app/api/chat", json={"text": "现在什么阶段"})
        sent = self.model.await_args_list[-1].kwargs["messages"]
        self.assertNotIn("联调测试阶段。", [m.get("content") for m in sent])

    def test_notices(self):
        import asyncio
        with patch("feishu.send_reply_to_user", AsyncMock(return_value="om")):
            asyncio.run(notify.push("pm", "审批通过了", kind="account"))
        listed = self.client.get("/app/api/notices").json()
        self.assertGreaterEqual(listed["unread"], 1)
        first = listed["items"][0]
        self.assertIn("审批通过了", first["preview"])
        self.client.post("/app/api/notices/read", json={"ids": [first["id"]]})
        self.assertEqual(listed["unread"] - 1, self.client.get("/app/api/notices").json()["unread"])
        self.assertIn("PM 助理", self.client.get("/app/").text)


if __name__ == "__main__":
    unittest.main()
