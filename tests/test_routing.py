"""Rule routing, model routing, and manual assignment regressions."""
import asyncio
from unittest.mock import AsyncMock, patch

from support import db, main
from intake_support import IntakeTestCase, meeting_doc
import intake
import routing


class RoutingTests(IntakeTestCase):
    def test_routing_explicit_linked_name_alias_and_ambiguous(self):
        explicit = self.ingest(meeting_doc(token="explicit", title="普通会议", project_hint=None), project="719")
        self.assertEqual("explicit", explicit["routing"]["routed_by"])

        linked = self.ingest(
            meeting_doc(channel="feishu_minutes", token="explicit", title="无项目名", project_hint=None),
            channel="feishu_minutes",
        )
        self.assertEqual("linked", linked["routing"]["routed_by"])
        self.assertEqual("719", linked["project"])

        named = self.ingest(meeting_doc(token="named", title="other 例会", project_hint=None))
        self.assertEqual("name", named["routing"]["routed_by"])
        self.assertEqual("other", named["project"])

        db.update_project(self.pid, aliases="Alpha")
        alias = self.ingest(meeting_doc(token="alias", title="Alpha 例会", project_hint=None))
        self.assertEqual("719", alias["project"])

        ambiguous = self.ingest(meeting_doc(token="ambiguous", title="719 other 联席会", project_hint=None))
        self.assertEqual("sorting", ambiguous["status"])
        self.assertIn("多个项目", ambiguous["routing"]["reason"])


    def test_explicit_project_requires_uploader_permission_even_in_dry_run(self):
        text = meeting_doc(token="explicit-forbidden")
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                report = self.ingest(text, project="other", dry_run=dry_run)
                self.assertEqual("719", report["project"])
                self.assertEqual("name", report["routing"]["routed_by"])
                self.assertIn("上传人无权指定项目「other」，已继续内部分拣", report["warnings"])
        admin_report = self.ingest(meeting_doc(token="explicit-admin"), project="other", uploader_open_id="admin")
        self.assertEqual("other", admin_report["project"])
        self.assertEqual("explicit", admin_report["routing"]["routed_by"])
        db.update_project(self.other_pid, active=0)
        disabled = self.ingest(meeting_doc(token="explicit-disabled"), project="other", uploader_open_id="admin")
        self.assertEqual("719", disabled["project"])
        self.assertIn("指定项目「other」不存在或未启用，已继续内部分拣", disabled["warnings"])


    def test_merged_unassigned_meeting_still_schedules_model_without_extra_report_field(self):
        first = self.ingest(meeting_doc(token="pending-link", title="未知会议", project_hint=None))
        report = self.receive(
            meeting_doc(
                channel="feishu_minutes", token="pending-link", title="仍未知",
                project_hint=None, artifact="transcript", include_summary=False,
                include_decisions=False, include_actions=False,
            ),
            channel="feishu_minutes",
        )
        merged = report.to_dict()
        self.assertEqual("sorting", first["status"])
        self.assertEqual("merged", merged["status"])
        self.assertNotIn("needs_sorting", merged["routing"])
        self.assertTrue(intake.needs_sorting(report))


    async def test_model_high_assigns_and_low_sends_sorting_card(self):
        high = self.ingest(meeting_doc(token="high", title="无项目会议", project_hint=None))
        result = await routing.sort_with_model("meeting", 
            int(high["meeting_id"][1:]),
            model_call=AsyncMock(return_value={
                "project": "719", "reason": "摘要与项目描述一致", "confidence": "high",
            }),
        )
        self.assertEqual("assigned", result["status"])
        self.assertEqual("model", db.get_meeting(int(high["meeting_id"][1:]))["routed_by"])

        low = self.ingest(meeting_doc(token="low", title="另一场无项目会议", project_hint=None))
        send = self.enterContext(patch.object(main.feishu, "send_reply_to_user", AsyncMock()))
        self.enterContext(patch.object(
            routing, "_call_routing_model",
            AsyncMock(return_value={"project": "719", "reason": "信息不足", "confidence": "low"}),
        ))
        result = await intake.finish_sorting("meeting", int(low["meeting_id"][1:]))
        self.assertEqual("unassigned", result["status"])
        self.assertEqual("manual", db.get_meeting(int(low["meeting_id"][1:]))["routed_by"])
        self.assertGreaterEqual(send.await_count, 2)
        sent_card = send.await_args_list[0].args[1]
        self.assertEqual("会议待分拣", sent_card["header"]["title"]["content"])


    async def test_model_timeout_falls_back_to_manual_sorting(self):
        async def hang(**kwargs):
            await asyncio.Event().wait()

        report = self.ingest(meeting_doc(token="timed-out", title="未知会议", project_hint=None))
        meeting_id = int(report["meeting_id"][1:])
        with patch("openai.AsyncOpenAI") as client, patch.object(routing, "MODEL_ROUTING_TIMEOUT", 0.05):
            create = AsyncMock(side_effect=hang)
            client.return_value.__aenter__.return_value.chat.completions.create = create
            result = await asyncio.wait_for(intake.finish_sorting("meeting", meeting_id), timeout=2)
        create.assert_awaited_once()
        self.assertEqual(0.05, client.call_args.kwargs["timeout"])
        self.assertEqual(0, client.call_args.kwargs["max_retries"])
        self.assertEqual("unassigned", result["status"])
        self.assertIn("TimeoutError", result["routing"]["reason"])
        self.assertEqual("manual", db.get_meeting(meeting_id)["routed_by"])
        self.assertEqual("会议待分拣", self.receipt_send.await_args.args[1]["header"]["title"]["content"])


    async def test_running_model_cannot_overwrite_assignment_from_new_source(self):
        report = self.ingest(meeting_doc(token="model-and-link", title="待分拣", project_hint=None))
        meeting_id = int(report["meeting_id"][1:])

        async def model(payload):
            self.ingest(meeting_doc(channel="feishu_minutes", token="model-and-link"), channel="feishu_minutes")
            return {"project": "other", "reason": "过期的分拣结果", "confidence": "high"}

        result = await routing.sort_with_model("meeting", meeting_id, model_call=model)
        self.assertEqual(("assigned", "719", "name"), (
            result["status"], result["project"], db.get_meeting(meeting_id)["routed_by"],
        ))


    def test_intake_assign_permissions_and_idempotence(self):
        report = self.ingest(meeting_doc(token="assign", title="无项目", project_hint=None))
        meeting_id = int(report["meeting_id"][1:])
        denied = routing.handle_assign(
            {"kind": "meeting", "id": meeting_id, "target": "719"}, "other-pm"
        )
        self.assertEqual("error", denied["toast"]["type"])
        assigned = routing.handle_assign(
            {"kind": "meeting", "id": meeting_id, "target": "719"}, "pm"
        )
        self.assertEqual("success", assigned["toast"]["type"])
        self.assertEqual("raw", assigned["card"]["type"])
        history_len = len(db.get_meeting(meeting_id)["routing_history"])
        repeated = routing.handle_assign(
            {"kind": "meeting", "id": meeting_id, "target": "719"}, "pm"
        )
        self.assertEqual("info", repeated["toast"]["type"])
        self.assertEqual("raw", repeated["card"]["type"])
        self.assertEqual(history_len, len(db.get_meeting(meeting_id)["routing_history"]))


    def test_rejected_sorting_click_only_returns_toast(self):
        report = self.ingest(meeting_doc(token="bad-click", title="未分类", project_hint=None))
        meeting_id = int(report["meeting_id"][1:])
        before = db.get_meeting(meeting_id)
        cases = (
            (meeting_id, "719", "other-pm", "无权限"),
            (meeting_id, "other", "pm", "目标项目"),
            (meeting_id, "missing", "admin", "目标项目"),
            ("no-id", "719", "pm", "编号无效"),
            (999, "719", "admin", "不存在"),
        )
        for value, target, actor, error_text in cases:
            with self.subTest(value=value, target=target, actor=actor):
                response = routing.handle_assign({"kind": "meeting", "id": value, "target": target}, actor)
                self.assertEqual({"toast"}, set(response))
                self.assertEqual("error", response["toast"]["type"])
                self.assertIn(error_text, response["toast"]["content"])
        self.assertEqual(before, db.get_meeting(meeting_id))
        self.assertIn("card", routing.handle_assign({"kind": "meeting", "id": meeting_id, "target": "719"}, "pm"))

