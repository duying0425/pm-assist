"""v1.8.1 patch: originals backup, clicker checks on older cards, Beijing-time routing history."""
import shutil
from unittest.mock import patch

from support import db, main
from intake_support import IntakeTestCase, meeting_doc
import intake
import meetings


class OriginalsBackupTests(IntakeTestCase):
    def test_mirror_restores_store_and_reindex_matches(self):
        first = self.ingest(meeting_doc(token="b1"))
        self.ingest(meeting_doc(token="b1", summary="新版摘要"))
        self.ingest(meeting_doc(token="b2", title="另一场 719 会"))
        mirror = self.tmp / "backups" / "intake"
        self.assertEqual(3, intake.backup_originals(mirror))
        self.assertEqual(0, intake.backup_originals(mirror))  # nothing new to copy
        before = db.get_meeting_details(int(first["meeting_id"][1:]))

        shutil.rmtree(self.store)
        shutil.copytree(mirror, self.store)
        result = meetings.reindex()
        self.assertEqual(0, result["counts"]["skipped"])
        after = db.get_meeting_details(int(first["meeting_id"][1:]))
        self.assertEqual((before["title"], before["summary"], before["counts"]),
                         (after["title"], after["summary"], after["counts"]))

    def test_missing_store_copies_nothing(self):
        self.assertEqual(0, intake.backup_originals(self.tmp / "mirror"))


class CardGateTests(IntakeTestCase):
    async def test_approval_needs_an_active_admin(self):
        db.upsert_user("applicant", name="申请人", role="member", project="719", status="pending")
        for actor in ("pm", "member", "stranger"):
            with self.subTest(actor=actor):
                response = await main._handle_card_trigger(
                    {"operator": {"open_id": actor},
                     "action": {"value": {"action": "approve_user", "open_id": "applicant", "role": "member"}}})
                self.assertEqual({"toast"}, set(response))
                self.assertEqual("pending", db.get_user("applicant")["status"])

    async def test_ledger_buttons_need_staff_and_the_bound_project(self):
        cases = (
            ("member", "dm-chat", "只有项目经理或管理员"),
            ("other-pm", "group-719", "不能操作项目「719」"),
        )
        db.set_chat_binding("group-719", "719")
        for actor, chat_id, text in cases:
            for route in ("trigger", "callback"):
                with self.subTest(actor=actor, route=route):
                    value = {"action": "suggestion_save_all", "chat_id": chat_id}
                    if route == "trigger":
                        response = await main._handle_card_trigger({"operator": {"open_id": actor}, "action": {"value": value}})
                    else:
                        response = await main._handle_card_callback({"open_id": actor, "action": {"value": value}})
                    self.assertEqual({"toast"}, set(response))
                    self.assertIn(text, response["toast"]["content"])

    async def test_allowed_clicks_reach_the_original_handler(self):
        db.set_chat_binding("group-719", "719")
        with patch.object(main, "_card_suggestion_save_all", return_value={"toast": {"type": "success", "content": "ok"}}) as save:
            for actor in ("pm", "admin"):
                response = await main._handle_card_trigger(
                    {"operator": {"open_id": actor},
                     "action": {"value": {"action": "suggestion_save_all", "chat_id": "group-719"}}})
                self.assertEqual("ok", response["toast"]["content"])
        self.assertEqual(2, save.call_count)


class RoutingHistoryTimeTests(IntakeTestCase):
    def test_history_entries_use_beijing_time(self):
        report = self.ingest(meeting_doc(token="tz", title="无项目会议", project_hint=None))
        meeting_id = int(report["meeting_id"][1:])
        db.set_meeting_route(meeting_id, project="719", status="active", routed_by="manual", reason="test")
        history = db.get_meeting(meeting_id)["routing_history"]
        self.assertTrue(history)
        self.assertTrue(all(entry["at"].endswith("+08:00") for entry in history), history)
