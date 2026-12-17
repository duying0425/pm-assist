"""Rule routing, model routing, and manual assignment regressions."""
import asyncio
from unittest.mock import AsyncMock, patch

from support import db, main
from intake_support import IntakeTestCase, meeting_doc
import intake
import routing


def _buttons(card):
    found = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("tag") == "button":
                found.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    walk(card)
    return found


def _text(card):
    return "\n".join(element.get("content", "") for element in card["body"]["elements"])


class _Response:
    def __init__(self, content, finish_reason):
        message = type("Message", (), {"content": content})()
        self.choices = [type("Choice", (), {"message": message, "finish_reason": finish_reason})()]
        self.usage = type("Usage", (), {"completion_tokens": 1500})()


class _FakeClient:
    def __init__(self, response):
        async def create(**kwargs):
            _FakeClient.calls.append(kwargs)
            return response
        self.chat = type("Chat", (), {"completions": type("Completions", (), {"create": staticmethod(create)})()})()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class RoutingTests(IntakeTestCase):
    def test_sorting_scope_is_own_project_only(self):
        pm, admin = db.get_user("pm"), db.get_user("admin")
        self.assertEqual(["719"], routing.access.intake_projects(pm))
        self.assertEqual({p["name"] for p in db.list_projects()}, set(routing.access.intake_projects(admin)))
        self.assertNotIn("默认", routing.access.intake_projects(admin))  # the reserved unbound project is closed
        db.update_user("admin", project="719")
        self.assertEqual(["719"], routing.access.intake_projects(db.get_user("admin")))
        self.assertEqual([], routing.access.intake_projects(db.get_user("member")))

    async def test_model_only_sees_uploaders_projects_and_skips_without_them(self):
        report = self.ingest(meeting_doc(token="scope", title="无项目会议", project_hint=None))
        model = AsyncMock(return_value={"project": "other", "reason": "像 other", "confidence": "high"})
        result = await routing.sort_with_model("meeting", int(report["meeting_id"][1:]), model_call=model)
        payload = model.await_args.args[0]
        self.assertEqual(["719"], [p["name"] for p in payload["projects"]])
        self.assertEqual("unassigned", result["status"])

    async def test_empty_or_cut_off_model_answer_has_a_clear_reason(self):
        for content, finish in (("", "stop"), ('{"project": "719"', "length")):
            with self.subTest(finish=finish):
                _FakeClient.calls = []
                with patch("openai.AsyncOpenAI", lambda **kwargs: _FakeClient(_Response(content, finish))):
                    route = await routing.classify_with_model(routing.RoutingInput(title="x"), db.list_projects())
                self.assertEqual("manual", route.routed_by)
                self.assertIn("模型未给出结果", route.reason)
                self.assertEqual(routing.MODEL_ROUTING_MAX_TOKENS, _FakeClient.calls[0]["max_tokens"])

    async def test_unrelated_material_goes_to_manual_sorting_with_model_reason(self):
        _FakeClient.calls = []
        answer = '{"project": "", "reason": "与工作无关的推销电话", "confidence": "high"}'
        with patch("openai.AsyncOpenAI", lambda **kwargs: _FakeClient(_Response(answer, "stop"))):
            route = await routing.classify_with_model(routing.RoutingInput(title="营销来电"), db.list_projects())
        self.assertEqual(("", "manual", "与工作无关的推销电话"), (route.project, route.routed_by, route.reason))
        self.assertEqual("unassigned", route.status)
        system = _FakeClient.calls[0]["messages"][0]["content"]
        self.assertIn("资料不属于给出的任何项目时不要硬选", system)
        self.assertIn("与工作无关的资料", system)
        self.assertNotIn("默认", system)

    def test_private_is_no_longer_a_sorting_choice(self):
        report = self.ingest(meeting_doc(token="no-private", title="无项目会议", project_hint=None))
        meeting_id = int(report["meeting_id"][1:])
        refused = routing.handle_assign({"kind": "meeting", "id": meeting_id, "target": "私人"}, "pm")
        self.assertEqual({"toast"}, set(refused))
        self.assertIn("不能归入「私人」", refused["toast"]["content"])
        self.assertEqual(("unassigned", "project"), (
            db.get_meeting(meeting_id)["status"], db.get_meeting(meeting_id)["visibility"],
        ))

    async def test_admins_decide_only_when_uploader_cannot(self):
        report = self.ingest(meeting_doc(token="fallback", title="无项目会议", project_hint=None))
        meeting_id = int(report["meeting_id"][1:])
        refused = routing.handle_assign({"kind": "meeting", "id": meeting_id, "target": "719"}, "admin")
        self.assertEqual({"toast"}, set(refused))
        db.update_user("pm", status="inactive")
        projects, deciders = routing.sorting_scope(routing.intake.handler_for("meeting").card(meeting_id))
        self.assertEqual({p["name"] for p in db.list_projects()}, {p["name"] for p in projects})
        self.assertEqual({"admin"}, deciders)
        self.assertIn("card", routing.handle_assign({"kind": "meeting", "id": meeting_id, "target": "other"}, "admin"))
        self.assertEqual("other", db.get_meeting(meeting_id)["project"])

    def test_routing_explicit_linked_name_alias_and_ambiguous(self):
        explicit = self.ingest(meeting_doc(token="explicit", title="普通会议", project_hint=None), project="719")
        self.assertEqual("explicit", explicit["routing"]["routed_by"])

        linked = self.ingest(
            meeting_doc(channel="feishu_minutes", token="explicit", title="无项目名", project_hint=None),
            channel="feishu_minutes",
        )
        self.assertEqual("linked", linked["routing"]["routed_by"])
        self.assertEqual("719", linked["project"])

        # A PM's upload never lands in another PM's project by name; an unbound admin's may.
        foreign = self.ingest(meeting_doc(token="named", title="other 例会", project_hint=None))
        self.assertEqual(("sorting", None), (foreign["status"], foreign["project"]))
        named = self.ingest(meeting_doc(token="named-admin", title="other 例会", project_hint=None),
                            uploader_open_id="admin")
        self.assertEqual(("name", "other"), (named["routing"]["routed_by"], named["project"]))

        db.update_project(self.pid, aliases="Alpha")
        alias = self.ingest(meeting_doc(token="alias", title="Alpha 例会", project_hint=None))
        self.assertEqual("719", alias["project"])

        own_only = self.ingest(meeting_doc(token="own-only", title="719 other 联席会", project_hint=None))
        self.assertEqual(("name", "719"), (own_only["routing"]["routed_by"], own_only["project"]))
        ambiguous = self.ingest(meeting_doc(token="ambiguous", title="719 other 联席会", project_hint=None),
                                uploader_open_id="admin")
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
        # Only the uploader decides, and only their own project and 忽略 are offered.
        self.assertEqual(["pm"], [call.args[0] for call in send.await_args_list])
        sent_card = self.shown(send.await_args_list[0].args[1])
        self.assertEqual("会议待分拣", sent_card["header"]["title"]["content"])
        targets = [button["value"]["target"] for button in _buttons(sent_card)]
        self.assertEqual(["719", "忽略"], targets)
        refused = routing.handle_assign({"kind": "meeting", "id": int(low["meeting_id"][1:]), "target": "默认"}, "pm")
        self.assertIn("只能选择你自己的项目或忽略", refused["toast"]["content"])


    async def test_receipt_is_updated_in_place_with_model_result(self):
        report = self.receive(meeting_doc(token="receipt-high", title="无项目会议", project_hint=None))
        meeting_id = report.card["id"]
        with patch.object(routing, "_call_routing_model", AsyncMock(return_value={
            "project": "719", "reason": "摘要与项目描述一致", "confidence": "high",
        })):
            await intake.after_receive(report)
        [(who, first)] = self.sent("登记回执")
        self.assertEqual("pm", who)
        self.assertEqual("yellow", first["header"]["template"])
        self.assertIn(intake.SORTING_IN_PROGRESS, _text(first))
        self.receipt_update.assert_awaited_once()
        message_id, updated = self.updated()
        self.assertEqual("om_receipt", message_id)
        self.assertEqual((f"会议登记回执 · M{meeting_id}", "green"), (
            updated["header"]["title"]["content"], updated["header"]["template"],
        ))
        text = _text(updated)
        for expected in ("**项目**  719", "模型高把握分拣：摘要与项目描述一致"):
            self.assertIn(expected, text)
        self.assertIn({"action": "intake_move", "kind": "meeting", "id": meeting_id}, [b["value"] for b in _buttons(updated)])
        self.assertNotIn(intake.SORTING_IN_PROGRESS, text)
        self.assertEqual([], self.sorting_cards())
        outbox = db.list_outbox("pm")
        self.assertEqual(["intake"], [row["kind"] for row in outbox])     # one receipt row, rewritten in place
        self.assertIn("719", outbox[0]["preview"])

    async def test_receipt_shows_manual_sorting_and_falls_back_to_new_message(self):
        report = self.receive(meeting_doc(token="receipt-low", title="无项目会议", project_hint=None))
        self.receipt_update.return_value = False
        with patch.object(routing, "_call_routing_model", AsyncMock(return_value={
            "project": "", "reason": "信息不足", "confidence": "low",
        })):
            await intake.after_receive(report)
        self.assertEqual(1, len(self.sorting_cards()))
        self.receipt_update.assert_awaited_once()
        # The in-place update failed, so the outcome arrives as a second receipt.
        receipts = self.receipts()
        self.assertEqual(2, len(receipts))
        final = receipts[-1]
        self.assertEqual("yellow", final["header"]["template"])
        text = _text(final)
        for expected in ("**项目**  待分拣", "人工分拣：信息不足", "请在「会议待分拣」卡片上选择项目"):
            self.assertIn(expected, text)

    async def test_failed_receipt_does_not_block_sorting(self):
        report = self.receive(meeting_doc(token="receipt-error", title="无项目会议", project_hint=None))
        sent = []

        async def flaky(open_id, content, *args):
            if "登记回执" in self.title(self.shown(content)):
                raise RuntimeError("feishu down")
            sent.append(self.shown(content))
            return "om_sorting"

        self.dm_send.side_effect = flaky
        with patch.object(routing, "_call_routing_model", AsyncMock(return_value={"confidence": "low"})):
            await intake.after_receive(report)
        self.assertEqual(["会议待分拣"], [self.title(card) for card in sent])
        self.receipt_update.assert_not_called()
        # The receipt waits in the outbox for a retry, already showing the sorting outcome.
        [receipt] = [row for row in db.list_outbox("pm") if row["status"] != "sent"]
        self.assertEqual(("intake", "retry"), (receipt["kind"], receipt["status"]))
        self.assertIn("待分拣", receipt["preview"])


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
        self.assertEqual(1, len(self.sorting_cards()))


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
            (meeting_id, "other", "pm", "不能归入「other」"),
            (meeting_id, "719", "admin", "无权限"),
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

