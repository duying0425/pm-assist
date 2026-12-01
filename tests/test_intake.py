"""HTTP and Feishu intake, storage, and offline checks."""
import hashlib
import json
import os
import subprocess
import sys
import threading
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, patch

from httpx import ASGITransport, AsyncClient

from support import db, main
from intake_support import IntakeTestCase, meeting_doc
import config
import feishu
import intake
import routing


class IntakeTests(IntakeTestCase):
    def test_dry_run_has_no_writes_files_or_model_calls(self):
        before = len(db.list_meetings_for_user(db.get_user("admin")))
        with patch.object(routing, "_call_routing_model", AsyncMock()) as model:
            report = self.ingest(
                meeting_doc(token="dry", title="无项目会议", project_hint=None), dry_run=True
            )
        self.assertEqual("checked", report["status"])
        self.assertIn("试运行不调用模型", report["routing"]["reason"])
        self.assertEqual(before, len(db.list_meetings_for_user(db.get_user("admin"))))
        self.assertFalse(self.store.exists())
        model.assert_not_called()


    def test_api_auth_size_type_success_and_dry_run(self):
        headers = {"Authorization": "Bearer secret", "Content-Type": "text/markdown"}
        self.assertEqual(401, self.client.post("/api/ingest", content=meeting_doc()).status_code)
        forbidden = self.client.post(
            "/api/ingest", content=meeting_doc(),
            headers={"Authorization": "Bearer member-key", "Content-Type": "text/markdown"},
        )
        self.assertEqual(403, forbidden.status_code)
        too_large = self.client.post(
            "/api/ingest", content=b"x", headers={**headers, "Content-Length": str(2 * 1024 * 1024 + 1)},
        )
        self.assertEqual(413, too_large.status_code)
        unsupported = self.client.post(
            "/api/ingest", content=meeting_doc().replace("pm-meeting/1", "other/1"), headers=headers,
        )
        self.assertEqual(422, unsupported.status_code)
        self.assertEqual("暂不支持的资料类型", unsupported.json()["detail"])
        created = self.client.post("/api/ingest", content=meeting_doc(token="api"), headers=headers)
        self.assertEqual(200, created.status_code)
        self.assertEqual("created", created.json()["status"])
        self.assertEqual(created.json()["meeting_id"], created.json()["item_id"])
        checked = self.client.post(
            "/api/ingest?dry_run=1", content=meeting_doc(token="api-dry"), headers=headers,
        )
        self.assertEqual(200, checked.status_code)
        self.assertEqual("checked", checked.json()["status"])

    def test_api_checks_content_type_and_json_fields(self):
        headers = {"Authorization": "Bearer secret"}
        wrong_type = self.client.post("/api/ingest", content=meeting_doc(), headers={
            **headers, "Content-Type": "text/plain",
        })
        self.assertEqual(422, wrong_type.status_code)
        self.assertEqual("只接受 text/markdown 或 application/json", wrong_type.json()["detail"])
        for payload, field in (({}, "markdown"), ({"project": 719}, "project"), ({"dry_run": 1}, "dry_run")):
            with self.subTest(field=field):
                data = {"markdown": meeting_doc(), **payload} if field != "markdown" else payload
                response = self.client.post("/api/ingest", headers=headers, json=data)
                self.assertEqual(422, response.status_code)
                self.assertIn(field, response.json()["detail"])

    def test_credential_checks_registered_uploader_and_active_status(self):
        entries = [
            {"channel": "test", "uploader_open_id": "missing", "key": "missing-key"},
            {"channel": "test", "uploader_open_id": "pending", "key": "pending-key"},
        ]
        db.upsert_user("pending", role="pm", status="pending")
        with patch.object(config, "INGEST_KEYS", entries):
            for key, message in (("missing-key", "尚未注册"), ("pending-key", "必须为 active")):
                with self.subTest(key=key), self.assertRaises(intake.IntakeError) as caught:
                    intake.authenticate(f"Bearer {key}")
                self.assertEqual(403, caught.exception.status_code)
                self.assertIn(message, str(caught.exception))


    def test_api_without_front_matter_reports_unsupported_type(self):
        headers = {"Authorization": "Bearer secret", "Content-Type": "text/markdown"}
        response = self.client.post("/api/ingest", content="## 普通笔记\n没有文件头", headers=headers)
        self.assertEqual(422, response.status_code)
        self.assertEqual("暂不支持的资料类型", response.json()["detail"])
        self.assertEqual("front_matter", response.json()["errors"][0]["field"])

        malformed = self.client.post("/api/ingest", content="---\nschema: pm-meeting/1", headers=headers)
        self.assertEqual(422, malformed.status_code)
        self.assertNotIn("detail", malformed.json())


    async def test_api_receive_runs_off_event_loop_thread(self):
        real_ingest = intake.receive
        caller_thread = threading.get_ident()
        ingest_threads = []

        def record_thread(*args, **kwargs):
            ingest_threads.append(threading.get_ident())
            return real_ingest(*args, **kwargs)

        with patch.object(intake, "receive", side_effect=record_thread):
            async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
                response = await client.post(
                    "/api/ingest", content=meeting_doc(token="thread"),
                    headers={"Authorization": "Bearer secret", "Content-Type": "text/markdown"},
                )
        self.assertEqual(200, response.status_code)
        self.assertEqual("created", response.json()["status"])
        self.assertEqual(1, len(ingest_threads))
        self.assertNotEqual(caller_thread, ingest_threads[0])


    def test_both_card_callback_routes_handle_intake_assign(self):
        first = self.ingest(meeting_doc(token="old-callback", title="未知一", project_hint=None))
        first_id = int(first["meeting_id"][1:])
        old = self.client.post("/webhook/feishu", json={
            "open_id": "pm",
            "token": main.FEISHU_VERIFICATION_TOKEN,
            "open_message_id": "om_old",
            "action": {"value": {"action": "intake_assign", "kind": "meeting", "id": first_id, "target": "719"}},
        }).json()
        self.assertEqual("raw", old["card"]["type"])
        self.assertEqual("719", db.get_meeting(first_id)["project"])

        second = self.ingest(meeting_doc(token="new-callback", title="未知二", project_hint=None))
        second_id = int(second["meeting_id"][1:])
        new = self.client.post("/webhook/feishu", json={
            "schema": "2.0",
            "header": {"token": main.FEISHU_VERIFICATION_TOKEN, "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "pm", "user_id": "user", "union_id": "union", "tenant_key": "tenant"},
                "action": {"value": {"action": "intake_assign", "kind": "meeting", "id": second_id, "target": "私人"}},
                "context": {"open_message_id": "om_new", "open_chat_id": "oc_chat"},
            },
        }).json()
        self.assertEqual("raw", new["card"]["type"])
        self.assertEqual("personal", db.get_meeting(second_id)["visibility"])

    def test_card_operator_reads_both_callback_formats_and_nested_ids(self):
        for payload in (
            {"open_id": "pm", "user_id": "legacy"},
            {"operator": {"open_id": "pm", "user_id": "legacy"}},
            {"operator_id": "pm"},
            {"operator_id": {"open_id": "pm"}},
            {"operator": {"operator_id": {"open_id": "pm"}}},
            {"operator": {"operator_id": "pm"}},
            {"user_id": "pm"},
        ):
            with self.subTest(payload=payload):
                self.assertEqual("pm", feishu.card_operator(payload))

    def test_receipt_setting_disables_receipt_but_keeps_sorting(self):
        for value in ("0", " FALSE ", "off", "no"):
            db.set_setting("intake_receipt", value)
            self.assertFalse(intake.receipt_enabled())
        headers = {"Authorization": "Bearer secret", "Content-Type": "text/markdown"}
        with patch.object(routing, "_call_routing_model", AsyncMock(return_value={"confidence": "low"})) as model:
            response = self.client.post(
                "/api/ingest", content=meeting_doc(title="待分拣", project_hint=None), headers=headers,
            )
        self.assertEqual("sorting", response.json()["status"])
        model.assert_awaited_once()
        self.receipt_send.assert_not_called()
        self.receipt_update.assert_not_called()
        self.assertTrue(self.dm_send.await_args_list)
        self.assertTrue(all(call.args[1]["header"]["title"]["content"] == "会议待分拣"
                            for call in self.dm_send.await_args_list))
        db.set_setting("intake_receipt", "1")
        self.assertTrue(intake.receipt_enabled())


    async def test_private_md_file_download_uses_manual_ingest_and_receipt_card(self):
        download = self.enterContext(patch.object(
            main.feishu, "download_message_resource", AsyncMock(return_value=meeting_doc(token="file").encode())
        ))
        reply = self.enterContext(patch.object(main.feishu, "send_reply", AsyncMock()))
        await main._handle_message({
            "sender": {"sender_id": {"open_id": "pm", "name": "杜莹芳"}},
            "message": {
                "chat_id": "private-chat", "chat_type": "p2p", "message_type": "file",
                "message_id": "om_file", "content": json.dumps({
                    "file_key": "file-key", "file_name": "meeting.md",
                }),
            },
        })
        download.assert_awaited_once()
        reply.assert_not_awaited()
        self.receipt_send.assert_awaited_once()
        self.assertEqual(("private-chat", "chat_id"), (
            self.receipt_send.await_args.args[0], self.receipt_send.await_args.kwargs["receive_id_type"],
        ))
        self.assertEqual("会议登记回执 · M1", self.receipt_send.await_args.args[1]["header"]["title"]["content"])
        self.assertEqual("manual", db.list_meeting_sources(1)[0]["channel"])


    def test_store_retry_overwrites_orphaned_original(self):
        text = meeting_doc(token="orphan")
        digest = hashlib.sha256(intake.sanitize_text(text).encode()).hexdigest()[:8]
        orphan = self.store / "meeting" / "2026-11" / f"1-{digest}.md"
        orphan.parent.mkdir(parents=True)
        orphan.write_text("崩溃残留", encoding="utf-8")
        report = self.ingest(text)
        self.assertEqual("created", report["status"])
        self.assertEqual("meeting/2026-11/" + orphan.name, db.get_meeting_source(report["source_id"])["path"])
        self.assertEqual(text, orphan.read_text(encoding="utf-8"))
        self.assertEqual("duplicate", self.ingest(text)["status"])


    def test_store_does_not_overwrite_referenced_original(self):
        first = self.ingest(meeting_doc(token="existing"))
        text = meeting_doc(token="collision")
        digest = hashlib.sha256(text.encode()).hexdigest()[:8]
        relative_path = f"meeting/2026-11/2-{digest}.md"
        original = self.store / relative_path
        original.write_text("原件仍有数据库引用", encoding="utf-8")
        for path in (relative_path, str(original)):
            with self.subTest(path=path):
                with closing(db.get_conn()) as conn, conn:
                    conn.execute("UPDATE meeting_sources SET path=? WHERE id=?", (path, first["source_id"]))
                with self.assertRaises(FileExistsError):
                    self.ingest(text)
                self.assertEqual("原件仍有数据库引用", original.read_text(encoding="utf-8"))


    def test_cli_check_runs_without_service_environment(self):
        path = self.tmp / "sample.md"
        path.write_text(meeting_doc(), encoding="utf-8")
        env = os.environ.copy()
        for name in (
            "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_VERIFICATION_TOKEN", "OPENROUTER_API_KEY"
        ):
            env.pop(name, None)
        completed = subprocess.run(
            [sys.executable, "-m", "intake", "check", str(path), "--json"],
            cwd=Path(__file__).parents[1], env=env, text=True, capture_output=True, timeout=20,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        report = json.loads(completed.stdout)
        self.assertEqual("checked", report["status"])
        self.assertIn("未连接台账", report["routing"]["reason"])

    def test_registered_note_runs_through_http_rule_sorting_card_and_click(self):
        note = NoteHandler()
        with patch.dict(intake._handlers), patch.object(routing, "_call_routing_model", AsyncMock(
            return_value={"confidence": "low", "reason": "信息不足"},
        )) as model:
            intake.register("test-note", note)
            created = self.send_note("719 试验记录")
            self.assertEqual(("created", "N1", "719", "name"), (
                created["status"], created["item_id"], created["project"], created["routing"]["routed_by"],
            ))
            self.assertNotIn("meeting_id", created)
            model.assert_not_awaited()
            pending = self.send_note("未归类的试验记录")
            self.assertEqual(("sorting", "N2"), (pending["status"], pending["item_id"]))
            model.assert_awaited_once()
            receipts = [call.args[1]["header"]["title"]["content"] for call in self.receipt_send.await_args_list]
            self.assertEqual(["试验记录登记回执 · N1", "试验记录登记回执 · N2"], receipts)
            updated = self.receipt_update.await_args.args[1]
            self.assertEqual("试验记录登记回执 · N2", updated["header"]["title"]["content"])
            self.assertIn("请在「试验记录待分拣」卡片上选择项目", json.dumps(updated, ensure_ascii=False))
            cards = [call.args[1] for call in self.dm_send.await_args_list]
            card = next(card for card in cards if card["header"]["title"]["content"] == "试验记录待分拣")
            button = next(
                child["value"]
                for row in card["body"]["elements"] for column in row.get("columns", [])
                for child in column["elements"] if child["value"]["target"] == "719"
            )
            self.assertEqual({"action": "intake_assign", "kind": "test-note", "id": 2, "target": "719"}, button)
            response = self.client.post("/webhook/feishu", json={
                "open_id": "pm", "token": main.FEISHU_VERIFICATION_TOKEN,
                "open_message_id": "om_note", "action": {"value": button},
            }).json()
            self.assertEqual("success", response["toast"]["type"])
            self.assertEqual("raw", response["card"]["type"])
            self.assertEqual(("active", "719", "manual"), (
                note.card(2)["status"], note.card(2)["project"], note.card(2)["routing"]["routed_by"],
            ))
            self.assertEqual([], db.list_meetings_for_user(db.get_user("admin")))

    def send_note(self, title):
        response = self.client.post(
            "/api/ingest", headers={"Authorization": "Bearer secret"},
            json={"markdown": f"---\nschema: test-note/1\ntitle: {title}\n---\n试验记录"},
        )
        self.assertEqual(200, response.status_code, response.text)
        return response.json()


@dataclass
class Note:
    title: str

    def to_report(self):
        return intake.IntakeReport(title=self.title)


class NoteHandler:
    kind = "test-note"
    label = "试验记录"

    def __init__(self):
        self.items = {}

    def parse(self, document):
        return Note(document.header["title"])

    def receive(self, note, *, channel, uploader, project, dry_run, origin):
        decision = routing.route(routing.RoutingInput(title=note.title, explicit_project=project), uploader)
        if dry_run:
            return intake.IntakeReport(title=note.title, project=decision.project or None, routing=decision.evidence())
        item_id = len(self.items) + 1
        self.items[item_id] = {
            "id": item_id, "item_id": f"N{item_id}", "label": self.label, "title": note.title,
            "start": "", "summary": "", "participant_orgs": [], "uploader": uploader["open_id"],
        }
        item = self.apply_route(item_id, decision=decision, actor=uploader["open_id"], only_unassigned=False)
        return intake.IntakeReport.from_card(
            item, status="created" if decision.project else "sorting", evidence=decision.evidence(),
        )

    def card(self, item_id):
        return self.items.get(item_id)

    def routing_input(self, item):
        return routing.RoutingInput(title=item["title"])

    def apply_route(self, item_id, *, decision, actor, only_unassigned):
        item = self.card(item_id)
        if only_unassigned and not routing.is_pending(item):
            return None
        updated = dict(item, project=decision.project, visibility=decision.visibility,
                       status=decision.status, routing=decision.evidence())
        self.items[item_id] = updated
        return updated

