"""卡片按钮（actions.respond）：时限从收到回调算起、同样的点击只处理一次、超时的结果经发件箱改卡片并重试。"""
import sqlite3
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx

import support

import actions  # noqa: E402
import db  # noqa: E402
import feishu  # noqa: E402
import notify  # noqa: E402
import ops  # noqa: E402
import views  # noqa: E402

main = support.main


def done_card(text="✅ 好了"):
    return {"toast": {"type": "success", "content": "好了"}, "card": {"type": "raw", "data": views.card("结果", [views.text(text)])}}


class CardActionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        support.setup_world(self)
        self.calls = []
        self.update = AsyncMock(return_value=True)
        self.enterContext(patch.object(feishu, "update_message_card", self.update))
        self.enterContext(patch.dict(notify.CHANNELS, {"feishu": AsyncMock(return_value="om_new")}))
        saved = list(actions._ACTIONS)
        self.addCleanup(lambda: actions._ACTIONS.__setitem__(slice(None), saved))

    def register(self, prefix, *, delay=0.0, slow=False, result=None, fail=False):
        def run(value, actor, message_id, form):
            self.calls.append((value, actor, message_id, form))
            if delay:
                time.sleep(delay)
            if fail:
                raise RuntimeError("boom")
            return result if result is not None else done_card()
        actions.register(prefix, run, slow=slow)

    def click(self, action="test_do", message_id="om_1", event_id="", form=None, **value):
        return actions.Click(value={"action": action, **value}, actor="pm", message_id=message_id,
                             form=form, event_id=event_id)

    async def test_fast_click_answers_with_the_result(self):
        self.register("test_")
        answer = await actions.respond(self.click(id=1))
        self.assertEqual("success", answer["toast"]["type"])
        self.assertEqual([({"action": "test_do", "id": 1}, "pm", "om_1", None)], self.calls)
        self.update.assert_not_awaited()

    async def test_unknown_action_is_left_to_the_caller(self):
        self.assertIsNone(await actions.respond(self.click(action="nobody_knows")))

    async def test_longest_prefix_wins(self):
        self.register("test_")
        self.register("test_do", result={"toast": {"type": "info", "content": "具体的"}})
        self.assertEqual("具体的", (await actions.respond(self.click()))["toast"]["content"])

    async def test_deadline_counts_from_receipt_including_the_event_claim(self):
        """去重写库慢（等锁）也算在时限里：过了时限先回「正在处理」，处理完改卡片。"""
        self.register("test_")
        real_claim = db.claim_event

        def slow_claim(event_id):
            time.sleep(0.3)
            return real_claim(event_id)

        with patch.object(actions, "ANSWER_SECONDS", 0.1), patch.object(db, "claim_event", slow_claim):
            answer = await actions.respond(self.click(event_id="ev-1"), started=time.monotonic())
            self.assertIn("正在处理", answer["toast"]["content"])
            self.assertNotIn("card", answer)                     # 不知道结果会不会重画卡片：原卡片不动
            await actions.drain()
        message_id, card = self.update.await_args.args[:2]
        self.assertEqual("om_1", message_id)
        self.assertIn("好了", views.plain(card) if views.is_view(card) else str(card))
        self.assertEqual(1, len(self.calls))

    async def test_time_already_spent_before_dispatch_counts(self):
        self.register("test_", delay=0.2)
        answer = await actions.respond(self.click(), started=time.monotonic() - actions.ANSWER_SECONDS)
        self.assertIn("正在处理", answer["toast"]["content"])
        await actions.drain()
        self.update.assert_awaited_once()

    async def test_redelivered_event_is_handled_once(self):
        self.register("test_")
        await actions.respond(self.click(event_id="ev-2", message_id=""))
        again = await actions.respond(self.click(event_id="ev-2", message_id=""))
        self.assertEqual({}, again)
        self.assertEqual(1, len(self.calls))

    async def test_same_click_twice_is_handled_once(self):
        self.register("test_")
        first = await actions.respond(self.click(id=7))
        second = await actions.respond(self.click(id=7))
        self.assertEqual(first, second)
        self.assertEqual(1, len(self.calls))
        await actions.respond(self.click(id=8))                         # 另一个按钮
        await actions.respond(self.click(id=7, form={"note": "改了"}))   # 同一按钮、不同表单
        await actions.respond(self.click(id=7, message_id="om_2"))      # 另一张卡片
        self.assertEqual(4, len(self.calls))

    async def test_same_click_after_the_repeat_window_runs_again(self):
        self.register("test_")
        with patch.object(actions, "REPEAT_SECONDS", 0):
            await actions.respond(self.click(id=7))
            await actions.respond(self.click(id=7))
        self.assertEqual(2, len(self.calls))

    async def test_click_while_the_first_is_still_running_waits_for_it(self):
        gate = threading.Event()

        def run(value, actor, message_id, form):
            self.calls.append(value)
            gate.wait(2)
            return done_card()
        actions.register("test_", run)
        with patch.object(actions, "ANSWER_SECONDS", 0.1):
            first = await actions.respond(self.click(id=3))
            second = await actions.respond(self.click(id=3))
            gate.set()
            await actions.drain()
        self.assertIn("正在处理", first["toast"]["content"])
        self.assertIn("上一次点击还在处理", second["toast"]["content"])
        self.assertEqual(1, len(self.calls))
        self.update.assert_awaited_once()

    async def test_failed_handler_answers_an_error_and_can_be_clicked_again(self):
        self.register("test_", fail=True)
        answer = await actions.respond(self.click(id=4))
        self.assertEqual("error", answer["toast"]["type"])
        await actions.respond(self.click(id=4))
        self.assertEqual(2, len(self.calls))

    async def test_slow_action_removes_the_buttons_at_once(self):
        self.register("test_", slow=True)
        answer = await actions.respond(self.click())
        card = answer["card"]["data"]
        self.assertEqual([], views.buttons_of(card))
        self.assertIn("正在处理", views.plain(card))
        await actions.drain()
        self.update.assert_awaited_once()

    async def test_late_toast_only_result_is_sent_as_a_message(self):
        self.register("test_", delay=0.2, result={"toast": {"type": "error", "content": "无权限"}})
        with patch.object(actions, "ANSWER_SECONDS", 0.05):
            await actions.respond(self.click())
            await actions.drain()
        self.update.assert_not_awaited()
        self.assertIn("无权限", db.list_outbox("pm")[0]["preview"])

    async def test_web_clicks_wait_for_the_result(self):
        self.register("test_", delay=0.2)
        with patch.object(actions, "ANSWER_SECONDS", 0.05):
            answer = await actions.respond(actions.Click(value={"action": "test_do"}, actor="pm", channel="web"),
                                           deadline=0)
        self.assertEqual("success", answer["toast"]["type"])


class LateUpdateRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        support.setup_world(self)

    async def test_failed_card_update_is_retried_and_kept_out_of_notices(self):
        update = AsyncMock(side_effect=[False, True])
        with patch.object(feishu, "update_message_card", update):
            outbox_id = await notify.replace("pm", "om_9", done_card()["card"]["data"])
            row = db.get_outbox(outbox_id)
            self.assertEqual(("retry", "card_update"), (row["status"], row["kind"]))
            db.update_outbox(outbox_id, next_at="2000-01-01 00:00:00")
            self.assertEqual(1, await notify.retry_due())
        self.assertEqual("sent", db.get_outbox(outbox_id)["status"])
        self.assertEqual(["om_9", "om_9"], [c.args[0] for c in update.await_args_list])
        listed = ops.call("notice.list", {}, ops.Principal(db.get_user("pm"), "web"))
        self.assertEqual(([], 0), (listed["items"], listed["unread"]))


class FeishuUpdateTests(unittest.IsolatedAsyncioTestCase):
    async def patch_answer(self, handler):
        real = httpx.AsyncClient
        with patch.object(feishu, "get_tenant_token", AsyncMock(return_value="t")), \
                patch.object(feishu.httpx, "AsyncClient",
                             lambda *a, **k: real(transport=httpx.MockTransport(handler))):
            return await feishu.update_message_card("om_1", {"schema": "2.0", "body": {"elements": []}}, "a", "b")

    async def test_feishu_error_code_with_http_200_is_a_failure(self):
        self.assertFalse(await self.patch_answer(lambda r: httpx.Response(200, json={"code": 230001, "msg": "x"})))
        self.assertTrue(await self.patch_answer(lambda r: httpx.Response(200, json={"code": 0})))

    async def test_network_error_is_a_failure(self):
        def broken(request):
            raise httpx.ConnectError("down")
        self.assertFalse(await self.patch_answer(broken))


class FeishuCardRouteTests(unittest.IsolatedAsyncioTestCase):
    """飞书回调：事件去重移进 actions，和处理一起计时；审批、详情、老按钮也走同一套。"""

    def setUp(self):
        support.setup_world(self)
        self.enterContext(patch.dict(notify.CHANNELS, {"feishu": AsyncMock(return_value="om_new")}))

    async def test_admin_approval_still_refuses_others(self):
        event = {"operator": {"open_id": "pm"}, "context": {"open_message_id": "om_a"},
                 "action": {"value": {"action": "approve_user", "open_id": "x", "name": "某人"}}}
        answer = await main._handle_card_trigger(event, event_id="ev-a")
        self.assertIn("只有管理员", answer["toast"]["content"])
        self.assertEqual({}, await main._handle_card_trigger(event, event_id="ev-a"))   # 重发的同一事件

    async def test_unknown_button_is_skipped(self):
        answer = await main._handle_card_trigger({"operator": {"open_id": "pm"},
                                                  "action": {"value": {"action": "no_such_button"}}})
        self.assertEqual(feishu.card_skipped_response(), answer)


class JournalModeTests(unittest.TestCase):
    def setUp(self):
        support.setup_world(self)

    def test_database_uses_wal(self):
        with db.get_conn() as conn:
            self.assertEqual("wal", conn.execute("PRAGMA journal_mode").fetchone()[0])
        self.assertEqual(db.BUSY_SECONDS, 10)

    def test_card_clicks_table_is_in_the_schema(self):
        with db.get_conn() as conn:
            conn.execute("SELECT key, message_id, status, result, updated_at FROM card_clicks")
        self.assertIsInstance(conn, sqlite3.Connection)


if __name__ == "__main__":
    unittest.main()
