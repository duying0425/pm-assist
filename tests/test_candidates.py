"""温故知新第 1 阶段：待审队列、统一审核卡、会议行动项收集与推送（docs/项目自动化/温故知新.md 第 4 节）。"""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from intake_support import IntakeTestCase, meeting_doc
from support import db, main
import actions
import candidates
import ledger
import meetings

TEN_AM = datetime(2026, 12, 8, 2, 0, tzinfo=timezone.utc)  # 10:00 Beijing


def card_click(who, action, **value):
    """A card.action.trigger event in the official shape: the clicker is event.operator.open_id."""
    return {"operator": {"open_id": who}, "action": {"value": {"action": action, **value}}}


class LedgerTests(IntakeTestCase):
    def test_every_proposal_kind_maps_to_one_target_and_revalidates_unchanged(self):
        fact = db.add_fact("risk", "样品延期", "", project="719")
        todo = db.add_todo("发报告", project="719")
        proposals = [
            {"kind": "new_fact", "type": "risk", "title": "接口变更"},
            {"kind": "new_todo", "title": "整理纪要", "due_date": "2026/12/05", "source_fact_id": fact},
            {"kind": "update_fact", "id": fact, "field": "status", "value": "resolved"},
            {"kind": "update_todo", "id": todo, "field": "owner", "value": "张三"},
            {"kind": "new_schedule", "prompt": "看到期待办", "rule": {"type": "daily", "time": "18:00"},
             "chat_id": "chat", "open_id": "pm"},
        ]
        changes = [ledger.from_proposal(item, "719") for item in proposals]
        self.assertEqual([(c.target_type, c.op) for c in changes], [
            ("fact", "add"), ("todo", "add"), ("fact", "update"), ("todo", "update"), ("schedule", "add")])
        self.assertEqual("2026-12-05", changes[1].payload["due_date"])
        for change in changes:
            again = ledger.from_proposal(change.payload, "719")
            self.assertEqual(change.payload, again.payload)
            self.assertEqual(ledger.fingerprint(change), ledger.fingerprint(again))

    def test_errors_say_how_to_fix(self):
        other = db.add_todo("别的项目", project="other")
        for item, hint in (({"kind": "new_todo"}, "title"),
                           ({"kind": "new_fact", "title": "x", "type": "bogus"}, "type 取值"),
                           ({"kind": "update_todo", "id": other, "field": "status", "value": "done"}, "本项目不存在"),
                           ({"kind": "new_todo", "title": "x", "due_date": "下周"}, "YYYY-MM-DD"),
                           ({"kind": "delete_todo"}, "kind 只能是")):
            with self.assertRaises(ValueError) as caught:
                ledger.from_proposal(item, "719")
            self.assertIn(hint, str(caught.exception))


class ChatQueueTests(IntakeTestCase):
    def setUp(self):
        super().setUp()
        self.sent = self.enterContext(patch.object(main.feishu, "send_reply", AsyncMock()))

    def submit(self, *titles, chat="chat"):
        return candidates.submit(chat, "719", "pm", [{"kind": "new_todo", "title": t} for t in titles])

    def test_card_still_works_days_later_and_a_double_click_writes_once(self):
        card = self.submit("整理纪要", "发报告", "约评审")
        queued = candidates.chat_batch("chat")
        self.assertEqual(3, len(queued))
        self.assertEqual(0, db.query_todos("719")["total"])
        self.assertIn("'id': %d" % queued[0]["id"], str(card))
        self.assertNotIn("C%d" % queued[0]["id"], str(card))  # no internal numbers on the card
        self.assertNotIn("项目：", str(card))  # one project: named in the header only
        with db.get_conn() as conn:  # two days pass; the old 30-minute pending store would have expired
            conn.execute("UPDATE candidates SET created_at=datetime('now','-2 days')")
        first = queued[0]["id"]
        for _ in range(2):
            out = candidates.handle_card({"action": "candidate_approve", "id": first, "ids": [first]}, "pm")
        self.assertEqual(1, db.query_todos("719")["total"])
        self.assertIn("已入库", out["toast"]["content"])
        self.assertEqual("approved", db.get_candidate(first)["status"])
        self.assertIn("#T", str(out["card"]))

    async def test_typed_save_acts_on_the_newest_card_of_this_chat_only(self):
        self.submit("旧卡待办")
        self.submit("新卡待办一", "新卡待办二")
        self.submit("别处的待办", chat="other-chat")
        self.assertTrue(await main._handle_text_confirmation("chat", "保存", "pm"))
        titles = {t["title"] for t in db.query_todos("719")["items"]}
        self.assertEqual({"新卡待办一", "新卡待办二"}, titles)
        self.assertTrue(await main._handle_text_confirmation("chat", "跳过", "pm"))
        self.assertTrue(await main._handle_text_confirmation("chat", "跳过", "pm"))
        self.assertIn("没有待确认项", str(self.sent.await_args_list[-1]))

    def test_same_change_twice_is_one_pending_row_but_can_be_asked_again_after_ignore(self):
        self.submit("整理纪要")
        self.submit("整理纪要")
        self.assertEqual(1, len(db.list_candidates(projects=["719"], status=None)))
        first = candidates.chat_batch("chat")
        candidates.handle_card({"action": "candidate_ignore", "id": first[0]["id"]}, "pm")
        self.submit("整理纪要")  # the person asks again in chat: a new card, a new row
        self.assertEqual(2, len(db.list_candidates(projects=["719"], status=None)))

    def test_rights_are_checked_at_click_time(self):
        self.submit("整理纪要")
        queued = candidates.chat_batch("chat")[0]["id"]
        refused = candidates.handle_card({"action": "candidate_approve", "id": queued}, "other-pm")
        self.assertEqual("error", refused["toast"]["type"])
        db.update_user("pm", project="other")  # the PM moved to another project after the card was sent
        refused = candidates.handle_card({"action": "candidate_approve", "id": queued}, "pm")
        self.assertEqual("error", refused["toast"]["type"])
        self.assertEqual("pending", db.get_candidate(queued)["status"])
        self.assertEqual(0, db.query_todos("719")["total"])

    def test_a_change_that_no_longer_fits_fails_alone(self):
        todo = db.add_todo("发报告", project="719")
        candidates.submit("chat", "719", "pm", [
            {"kind": "update_todo", "id": todo, "field": "status", "value": "done"},
            {"kind": "new_todo", "title": "整理纪要"}])
        with db.get_conn() as conn:
            conn.execute("DELETE FROM todos WHERE id=?", (todo,))
        ids = [c["id"] for c in candidates.chat_batch("chat")]
        out = candidates.handle_card({"action": "candidate_approve_all", "ids": ids}, "pm")
        self.assertEqual("error", out["toast"]["type"])
        statuses = [db.get_candidate(i)["status"] for i in ids]
        self.assertEqual(["failed", "approved"], statuses)
        self.assertIn("本项目不存在", db.get_candidate(ids[0])["error"])
        self.assertIn("未入库", str(out["card"]))

    def test_bulk_click_says_what_it_did_and_a_repeat_click_says_nothing_is_left(self):
        self.submit("整理纪要", "发报告", "约评审")
        ids = [c["id"] for c in candidates.chat_batch("chat")]
        candidates.handle_card({"action": "candidate_ignore", "id": ids[0], "ids": ids}, "pm")
        out = candidates.handle_card({"action": "candidate_ignore_all", "ids": ids}, "pm")
        self.assertEqual("已忽略 2 项，另外 1 项之前已处理", out["toast"]["content"])
        # the card had not refreshed yet and the button is pressed again: say so, not 「已忽略 0 项」
        again = candidates.handle_card({"action": "candidate_ignore_all", "ids": ids}, "pm")
        self.assertEqual("info", again["toast"]["type"])
        self.assertEqual("这一页的 3 项都处理过了，没有要忽略的", again["toast"]["content"])
        self.assertEqual({"ignored"}, {db.get_candidate(i)["status"] for i in ids})

    def test_inbox_card_keeps_the_next_batch_after_a_click_and_chat_cards_do_not_count_the_inbox(self):
        queued, _ = candidates.queue("719", "file", [{"kind": "new_todo", "title": f"资料里的事{n}"}
                                                     for n in range(candidates.PAGE + 3)])
        card = candidates.inbox_card(db.get_user("pm"))
        self.assertIn("还有 3 条", str(card))
        self.assertIn("'inbox': 1", str(card))
        page = queued[:candidates.PAGE]
        out = candidates.handle_card({"action": "candidate_ignore_all", "ids": page, "inbox": 1}, "pm")
        self.assertEqual("已忽略 10 项", out["toast"]["content"])
        self.assertIn("还有 3 条", str(out["card"]))
        self.assertIn("candidate_more", str(out["card"]))
        self.submit("整理纪要")
        chat = [c["id"] for c in candidates.chat_batch("chat")]
        self.assertNotIn("'inbox'", str(candidates.handle_card({"action": "candidate_ignore", "id": chat[0],
                                                                  "ids": chat}, "pm")["card"]))
        self.assertNotIn("收件箱里还有", str(candidates.handle_card({"action": "candidate_ignore", "id": chat[0],
                                                                       "ids": chat}, "pm")["card"]))

    def test_expired_changes_are_not_written_and_not_proposed_again(self):
        self.submit("整理纪要")
        queued = candidates.chat_batch("chat")[0]["id"]
        with db.get_conn() as conn:
            conn.execute("UPDATE candidates SET created_at=datetime('now','-31 days')")
        out = candidates.handle_card({"action": "candidate_approve", "id": queued}, "pm")
        self.assertIn("过期", out["toast"]["content"])
        self.assertEqual("expired", db.get_candidate(queued)["status"])
        self.assertEqual(0, db.query_todos("719")["total"])


class MeetingActionTests(IntakeTestCase):
    def setUp(self):
        super().setUp()
        self.sent = self.enterContext(patch.object(main.feishu, "send_reply", AsyncMock()))

    def meeting(self, actions="- [ ] 张三 | 2026-12-05 | 提交报告", **kwargs):
        return int(self.ingest(meeting_doc(actions=actions, **kwargs))["meeting_id"][1:])

    def pending(self):
        return db.list_candidates(projects=["719"])

    async def push(self, now=TEN_AM):
        self.dm_send.reset_mock()
        sent = await candidates.push(now)
        return sent, [call.args[0] for call in self.dm_send.await_args_list]

    async def test_unlinked_actions_reach_reviewers_and_approval_links_the_todo(self):
        meeting_id = self.meeting()
        self.assertEqual(1, candidates.collect())
        self.assertEqual(0, candidates.collect())
        sent, recipients = await self.push()
        self.assertEqual(1, sent)
        self.assertEqual(["pm"], recipients)  # the PM of 719; the unbound admin is not pushed to
        card = str(self.dm_send.await_args.args[1])
        self.assertIn(f"M{meeting_id}", card)
        queued = self.pending()[0]["id"]
        click = await main._handle_card_trigger(card_click("pm", "candidate_approve", id=queued, ids=[queued]))
        self.assertEqual("success", click["toast"]["type"])
        action = next(i for i in meetings.card(meeting_id)["items"] if i["kind"] == "action")
        self.assertIsNotNone(action["todo_id"])
        self.assertEqual("张三", db.get_todo(action["todo_id"])["owner"])
        meetings.reindex()  # item ids are rebuilt, the link and the queue stay
        self.assertEqual(0, candidates.collect())

    async def test_reindexed_meeting_is_still_approved_by_its_action_text(self):
        meeting_id = self.meeting()
        candidates.collect()
        meetings.reindex()
        queued = self.pending()[0]["id"]
        self.assertEqual("approved", candidates.review(queued, "pm", approve=True)["status"])
        action = next(i for i in meetings.card(meeting_id)["items"] if i["kind"] == "action")
        self.assertIsNotNone(action["todo_id"])

    async def test_ignored_stays_ignored_until_the_action_itself_changes(self):
        self.meeting()
        candidates.collect()
        candidates.review(self.pending()[0]["id"], "pm", approve=False)
        meetings.reindex()
        self.assertEqual(0, candidates.collect())
        self.meeting(actions="- [ ] 张三 | 2026-12-09 | 提交报告（改期）", summary="改期了。")
        self.assertEqual(1, candidates.collect())

    async def test_private_unsorted_and_done_actions_are_left_out(self):
        self.meeting(visibility="personal", token="private")
        self.meeting(project_hint=None, token="unsorted", title="无归属会议")
        self.meeting(actions="- [x] 张三 | 2026-12-05 | 已完成的事", token="done")
        self.assertEqual(0, candidates.collect())

    async def test_one_push_per_gap_and_none_at_night(self):
        self.meeting()
        candidates.collect()
        self.assertEqual((1, ["pm"]), await self.push())
        self.meeting(actions="- [ ] 李四 | | 约评审", token="tok-2", title="第二场")
        candidates.collect()
        self.assertEqual(0, (await self.push(TEN_AM + timedelta(hours=1)))[0])
        self.assertEqual(0, (await self.push(TEN_AM + timedelta(hours=13)))[0])  # 23:00 Beijing
        sent, _ = await self.push(TEN_AM + timedelta(hours=22))  # next day 08:00
        self.assertEqual(1, sent)
        card = str(self.dm_send.await_args.args[1])
        self.assertIn("约评审", card)
        self.assertNotIn("提交报告", card)  # already pushed once; /inbox still lists it
        inbox = candidates.command(db.get_user("pm"), "/inbox")
        self.assertIn("提交报告", str(inbox))
        self.assertIn("约评审", str(inbox))

    async def test_admin_bound_to_the_project_is_a_reviewer_and_inbox_follows_rights(self):
        db.update_user("admin", project="719")
        self.meeting()
        candidates.collect()
        self.assertEqual(["admin", "pm"], sorted((await self.push())[1]))
        self.assertEqual("没有待审建议。", candidates.command(db.get_user("other-pm"), "/inbox"))
        self.assertIn("仅限", candidates.command(db.get_user("member"), "/inbox"))
        queued = self.pending()[0]["id"]
        candidates.review(queued, "pm", approve=True)
        self.assertIn("提交报告：已入库", candidates.command(db.get_user("pm"), "/inbox all"))

    async def test_chat_proposal_for_an_already_queued_action_reuses_the_row(self):
        meeting_id = self.meeting()
        candidates.collect()
        item_id = next(i for i in meetings.card(meeting_id)["items"] if i["kind"] == "action")["id"]
        card = candidates.submit("chat", "719", "pm", [{"kind": "new_todo", "title": "提交报告",
                                                        "meeting_item_id": item_id}])
        self.assertEqual(1, len(self.pending()))
        self.assertIn(f"'id': {self.pending()[0]['id']}", str(card))
        self.assertIn(f"会议行动项，来自 M{meeting_id}《719 项目周会》", str(card))

    def test_expire_marks_old_rows(self):
        self.meeting()
        candidates.collect()
        self.assertEqual(0, candidates.expire())
        self.assertEqual(1, candidates.expire(datetime.now(timezone.utc) + timedelta(days=31)))
        self.assertEqual("expired", db.list_candidates(projects=["719"], status=None)[0]["status"])
        meetings.reindex()
        self.assertEqual(0, candidates.collect())


class CardDeadlineTests(IntakeTestCase):
    """Feishu wants a card callback answered within 3 s; a slow write answers first and updates the card later."""

    async def test_slow_review_answers_with_a_toast_and_updates_the_card_after(self):
        card = candidates.submit("chat", "719", "pm", [{"kind": "new_todo", "title": "整理纪要"}])
        queued = candidates.chat_batch("chat")[0]["id"]
        real = candidates.handle_card

        def slow(value, actor):
            import time
            time.sleep(0.3)  # e.g. waiting for the database write lock
            return real(value, actor)

        event = {"operator": {"open_id": "pm"}, "context": {"open_message_id": "om_card"},
                 "action": {"value": {"action": "candidate_approve", "id": queued, "ids": [queued]}}}
        with patch.object(actions, "ANSWER_SECONDS", 0.05), patch.object(candidates, "handle_card", slow):
            answer = await main._handle_card_trigger(event)
            self.assertIn("正在处理", answer["toast"]["content"])
            for _ in range(50):
                if self.receipt_update.await_count:
                    break
                await asyncio.sleep(0.02)
        message_id, updated = self.receipt_update.await_args.args[:2]
        self.assertEqual("om_card", message_id)
        self.assertIn("已入库", str(updated))
        self.assertEqual(1, db.query_todos("719")["total"])
        self.assertIsNotNone(card)

    async def test_fast_review_answers_directly(self):
        candidates.submit("chat", "719", "pm", [{"kind": "new_todo", "title": "整理纪要"}])
        queued = candidates.chat_batch("chat")[0]["id"]
        answer = await main._handle_card_trigger(card_click("pm", "candidate_approve", id=queued, ids=[queued]))
        self.assertEqual("success", answer["toast"]["type"])
        self.receipt_update.assert_not_awaited()

    def test_event_ids_are_claimed_once(self):
        self.assertTrue(db.claim_event("ev-1"))
        self.assertFalse(db.claim_event("ev-1"))
