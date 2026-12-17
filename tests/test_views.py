"""视图模型：业务模块描述卡片内容，飞书和网页各自画；发件箱存视图。"""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import support

import absorb  # noqa: E402
import accounts  # noqa: E402
import candidates  # noqa: E402
import db  # noqa: E402
import feishu  # noqa: E402
import main  # noqa: E402
import notify  # noqa: E402
import ops  # noqa: E402
import views  # noqa: E402


class ViewTests(unittest.TestCase):
    def test_card_tidies_dividers_and_empty_blocks(self):
        view = views.card("标题", [views.divider(), views.text(""), views.heading("组"), views.divider(),
                                   views.divider(), views.item("一行"), None, views.actions([]), views.divider()])
        self.assertEqual(["heading", "divider", "item"], [b["type"] for b in view["blocks"]])
        with self.assertRaises(ValueError):
            views.card("x", [], tone="pink")
        with self.assertRaises(ValueError):
            views.button("x", {}, "link")

    def test_plain_and_buttons(self):
        ok = views.button("入库", {"action": "candidate_approve", "id": 1}, "primary")
        view = views.card("💡 待审建议", [views.item("**标题**\n说明", [ok]), views.text("点「入库」后才写进台账。")])
        self.assertEqual("💡 待审建议\n标题\n说明\n点「入库」后才写进台账。", views.plain(view))
        self.assertEqual([ok], views.buttons_of(view))
        self.assertEqual(json.loads(json.dumps(view)), view)        # 能原样存进库、交给网页端

    def test_feishu_render(self):
        view = views.card("标题", [views.heading("组"), views.item("行", [views.button("好", {"action": "a"})]),
                                   views.divider(), views.text("说明"),
                                   views.actions([views.button("全部", {"action": "b"}, "danger")])],
                          tone="green", share=True)
        card = feishu.render(view)
        self.assertEqual({"title": {"tag": "plain_text", "content": "标题"}, "template": "green"}, card["header"])
        self.assertTrue(card["config"]["enable_forward"])
        tags = [e["tag"] for e in card["body"]["elements"]]
        self.assertEqual(["markdown", "column_set", "hr", "markdown", "column_set"], tags)
        row = card["body"]["elements"][1]["columns"]
        self.assertEqual("行", row[0]["elements"][0]["text"]["content"])
        self.assertEqual({"action": "a"}, row[1]["elements"][0]["value"])
        self.assertEqual("danger", card["body"]["elements"][4]["columns"][0]["elements"][0]["type"])
        # 飞书出口直接认视图
        self.assertEqual(("interactive", feishu._dumps(card)), feishu._message(view))
        self.assertIn("说明", feishu.card_text(view))


class CandidateViewTests(unittest.TestCase):
    def setUp(self):
        support.setup_world(self)

    def queue(self, *titles):
        ids, _ = candidates.queue("719", "meeting", [
            {"kind": "new_fact", "type": "risk", "title": t, "priority": "high", "reason": "周会"} for t in titles])
        return db.get_candidates(ids)

    def test_candidates_view(self):
        items = self.queue("供应商延期", "测试环境不稳")
        view = candidates.view(items, remaining=3)
        self.assertEqual(("💡 待审建议 · 719（2 项待确认）", "blue"), (view["title"], view["tone"]))
        values = [b["value"] for b in views.buttons_of(view)]
        self.assertEqual(["candidate_approve", "candidate_ignore"] * 2
                         + ["candidate_approve_all", "candidate_ignore_all", "candidate_more"],
                         [v["action"] for v in values])
        self.assertTrue(all(v["ids"] == [c["id"] for c in items] and v["inbox"] == 1 for v in values))
        self.assertIn("收件箱里还有 3 条", views.plain(view))
        # 处理完：变绿，行尾没有按钮
        for c in items:
            candidates.review(c["id"], "pm", approve=False)
        done = candidates.view(db.get_candidates([c["id"] for c in items]))
        self.assertEqual(("✅ 待审建议 · 719（已处理 2 项）", "green"), (done["title"], done["tone"]))
        self.assertEqual([], views.buttons_of(done))

    def test_card_callback_answers_feishu_with_a_card(self):
        items = self.queue("供应商延期")
        result = asyncio.run(main._handle_card_trigger({
            "operator": {"open_id": "pm"}, "context": {"open_message_id": "om_1"},
            "action": {"value": {"action": "candidate_ignore", "id": items[0]["id"], "ids": [items[0]["id"]]}}}))
        card = result["card"]["data"]
        self.assertEqual("raw", result["card"]["type"])
        self.assertIn("header", card)
        self.assertFalse(views.is_view(card))

    def test_outbox_keeps_the_view_and_each_channel_draws_it(self):
        items = self.queue("供应商延期")
        sent = AsyncMock(return_value="om_1")
        with patch("feishu.send_reply_to_user", sent):
            asyncio.run(candidates.send_to("pm", [items[0]["id"]]))
        row = db.list_outbox("pm")[0]
        self.assertTrue(views.is_view(row["content"]["view"]))
        notice = ops.call("notice.list", {}, ops.Principal(db.get_user("pm"), "web"))["items"][0]
        self.assertEqual("candidates", notice["kind"])
        self.assertTrue(views.is_view(notice["view"]))             # 网页端拿视图自己画
        self.assertIn("供应商延期", row["preview"])
        self.assertTrue(views.is_view(sent.await_args.args[1]))     # 飞书出口自己画（_message 认视图）
        # 没绑飞书的账号：只记在网页端
        key = ops.call("account.create", {"name": "赵六", "role": "pm", "project": "719"},
                       ops.Principal(db.get_user("admin"), "web"))["open_id"]
        asyncio.run(notify.push(key, candidates.view(items), kind="candidates"))
        web = db.list_outbox(key)[0]
        self.assertEqual("web", web["channel"])
        self.assertIsNone(accounts.feishu_id(key))

    def test_absorb_card_is_a_view(self):
        run_id = db.add_absorb_run("719", planned_files=2, planned_chars=12000)
        view = absorb.card(db.get_absorb_run(run_id))
        self.assertTrue(views.is_view(view))
        self.assertEqual(["absorb_start", "absorb_decline"], [b["value"]["action"] for b in views.buttons_of(view)])


if __name__ == "__main__":
    unittest.main()
