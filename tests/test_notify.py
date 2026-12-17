"""发件箱：主动推送先记一条再发，失败按退避重试；网页端按它列通知、标已读。"""
import asyncio
import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import support

import candidates  # noqa: E402
import db  # noqa: E402
import feishu  # noqa: E402
import notify  # noqa: E402
import ops  # noqa: E402

T0 = datetime(2026, 12, 17, 10, 0, 0)


def principal(who, via="web"):
    return ops.Principal(db.get_user(who), via, "p2p", None, "")


class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now


class OutboxTests(unittest.TestCase):
    def setUp(self):
        support.setup_world(self)
        self.clock = Clock(T0)
        self.enterContext(patch.object(notify, "_now", self.clock))
        self.sent = AsyncMock(return_value="om_1")
        self.enterContext(patch.dict(notify.CHANNELS, {"feishu": self.sent}))

    def push(self, *args, **kwargs):
        return asyncio.run(notify.push(*args, **kwargs))

    def test_push_records_then_sends(self):
        outbox_id = self.push("pm", "早报来了", kind="report", project="719")
        row = db.get_outbox(outbox_id)
        self.assertEqual(("sent", 1, "om_1", "719", "早报来了"),
                         (row["status"], row["attempts"], row["ref"], row["project"], row["preview"]))
        self.sent.assert_awaited_once_with("pm", "早报来了")

    def test_cards_keep_their_structure_and_get_a_text_preview(self):
        card = feishu.build_md_card("**风险** 交付延期", title="洗盘报告")
        outbox_id = self.push("pm", card, kind="report")
        row = db.get_outbox(outbox_id)
        self.assertEqual(card, row["content"]["card"])
        self.assertEqual("洗盘报告\n**风险** 交付延期", row["preview"])
        self.assertEqual(card, self.sent.await_args.args[1])

    def test_failure_is_retried_with_backoff_then_given_up(self):
        self.sent.side_effect = RuntimeError("code=230002")
        outbox_id = self.push("pm", "提醒", kind="schedule")
        row = db.get_outbox(outbox_id)
        self.assertEqual(("retry", 1, "2026-12-17 10:01:00"), (row["status"], row["attempts"], row["next_at"]))
        self.assertEqual(0, asyncio.run(notify.retry_due()))           # 还没到时间
        self.assertEqual(1, self.sent.await_count)
        for minutes, status in ((1, "retry"), (6, "retry"), (36, "failed")):
            self.clock.now = T0 + timedelta(minutes=minutes)
            asyncio.run(notify.retry_due())
            self.assertEqual(status, db.get_outbox(outbox_id)["status"])
        self.assertEqual((4, "code=230002"), tuple(db.get_outbox(outbox_id)[k] for k in ("attempts", "error")))

    def test_retry_succeeds_later(self):
        self.sent.side_effect = [RuntimeError("网络"), "om_2"]
        outbox_id = self.push("pm", "提醒", kind="schedule")
        self.clock.now = T0 + timedelta(minutes=2)
        self.assertEqual(1, asyncio.run(notify.retry_due()))
        row = db.get_outbox(outbox_id)
        self.assertEqual(("sent", "om_2", ""), (row["status"], row["ref"], row["error"]))

    def test_old_messages_are_not_sent_late(self):
        self.sent.side_effect = RuntimeError("down")
        with patch.object(notify, "RETRY_WITHIN", timedelta(minutes=3)):
            outbox_id = self.push("pm", "过时的提醒", kind="schedule")
            self.clock.now = T0 + timedelta(minutes=1)
            asyncio.run(notify.retry_due())       # 下一次在 6 分钟后，超过 3 分钟：放弃
        self.assertEqual("failed", db.get_outbox(outbox_id)["status"])

    def test_push_many_dedupes_and_skips_empty(self):
        ids = asyncio.run(notify.push_many(["pm", "", "pm", "member"], "通知", kind="service"))
        self.assertEqual(2, len(ids))
        self.assertCountEqual(["pm", "member"], [c.args[0] for c in self.sent.await_args_list])

    def test_unknown_kind_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            self.push("pm", "x", kind="随便")

    def test_notices_are_per_person(self):
        first = self.push("pm", "一", kind="report", project="719")
        self.push("pm", "二", kind="candidates")
        other = self.push("member", "三", kind="account")
        listed = ops.call("notice.list", {}, principal("pm"))
        self.assertEqual((["二", "一"], 2), ([n["preview"] for n in listed["items"]], listed["unread"]))
        self.assertEqual("洗盘与状态汇报", listed["items"][1]["kind_name"])
        # 别人的通知编号标不了
        self.assertEqual(1, ops.call("notice.read", {"ids": [first, other]}, principal("pm"))["marked"])
        self.assertEqual(1, ops.call("notice.list", {"unread": True}, principal("pm"))["unread"])
        self.assertEqual(1, ops.call("notice.read", {}, principal("pm"))["marked"])
        self.assertEqual(1, ops.call("notice.list", {}, principal("member"))["unread"])
        page = ops.call("notice.list", {"before_id": other, "limit": 1}, principal("pm"))
        self.assertEqual(["二"], [n["preview"] for n in page["items"]])

    def test_inactive_accounts_have_no_notices(self):
        db.update_user("member", status="disabled")
        with self.assertRaises(ops.OpError):
            ops.call("notice.list", {}, principal("member"))

    def test_candidate_cards_count_as_delivered_once_in_the_outbox(self):
        """发件箱负责补发：卡片发送失败也记为已推送，下一轮推送不会再发一张重复的。"""
        self.sent.side_effect = RuntimeError("down")
        fact = db.add_fact("risk", "交付延期", "", project="719")
        ids = candidates.queue("719", "review", [{"kind": "update_fact", "id": fact, "field": "priority",
                                                  "value": "high", "title": "交付延期"}])[0]
        asyncio.run(candidates.deliver(ids))
        rows = db.list_outbox("pm")
        self.assertEqual([("candidates", "retry", "719")], [(r["kind"], r["status"], r["project"]) for r in rows])
        self.assertTrue(all(c["pushed_at"] for c in db.get_candidates(ids)))

    def test_migration_can_be_reverted(self):
        self.push("pm", "x", kind="report")
        db.revert_migration("outbox")
        with db.get_conn() as conn:
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='outbox'").fetchone())
        db.init_db()
        self.assertEqual([], db.list_outbox("pm"))


class CardTextTests(unittest.TestCase):
    def test_reads_markdown_and_plain_text_but_not_button_values(self):
        card = {"header": {"title": {"tag": "plain_text", "content": "标题"}},
                "body": {"elements": [{"tag": "markdown", "content": "正文"},
                                      {"tag": "button", "text": {"tag": "plain_text", "content": "批准"},
                                       "value": {"action": "approve", "note": {"tag": "plain_text",
                                                                               "content": "不该出现"}}}]}}
        self.assertEqual("标题\n正文\n批准", feishu.card_text(card))
        self.assertEqual("标题\n正…", feishu.card_text(card, limit=5))


if __name__ == "__main__":
    unittest.main()
