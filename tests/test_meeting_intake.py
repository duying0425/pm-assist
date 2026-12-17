"""v1.22.0 会议投递：跨渠道去重、各投递入口、文件回复、必填字段、改项目按钮、角色回填、AI 建议、补发分拣、迁移。"""
import asyncio
import json
from contextlib import closing
from unittest.mock import AsyncMock, patch

from support import db
from intake_support import IntakeTestCase, meeting_doc
import candidates
import feishu
import intake
import meetings
import notify
import ops
import people
import routing
from test_absorb import FakeModel


def _text(card):
    return json.dumps(card, ensure_ascii=False)


def _pending_meeting_candidates(meeting_id):
    return [c for c in db.list_candidates(projects=["719", "other"])
            if c["origin"] == meetings.ORIGIN and c.get("origin_ref") == f"M{meeting_id}"]


class DeliveryTests(IntakeTestCase):
    def test_same_content_through_two_channels_is_one_source(self):
        text = meeting_doc(token="twice")
        first = self.ingest(text, channel="doubao")
        second = self.ingest(text, channel="feishu_minutes")
        self.assertEqual(("created", "duplicate"), (first["status"], second["status"]))
        self.assertEqual(1, len(db.list_meeting_sources(int(first["meeting_id"][1:]))))

    def test_header_channel_is_used_when_the_key_names_none(self):
        report = intake.receive(meeting_doc(channel="feishu_minutes", token="hdr"), channel=None,
                                uploader=db.get_user("pm"), transport="feishu_dm")
        self.assertEqual(("feishu_minutes", "feishu_dm"),
                         (db.list_meeting_sources(1)[0]["channel"], db.list_meeting_sources(1)[0]["transport"]))
        self.assertFalse(any("channel" in w for w in report.warnings))

    def test_submit_checks_size_encoding_and_format(self):
        pm = db.get_user("pm")
        too_big = intake.submit("x" * (intake.MAX_BYTES + 1), uploader=pm, transport="mcp")
        self.assertEqual(413, too_big.status_code)
        bad = intake.submit(b"\xff\xfe\x00", uploader=pm, transport="mcp")
        self.assertEqual(422, bad.status_code)
        invalid = intake.submit("---\nschema: pm-meeting/1\n---\n", uploader=pm, transport="mcp")
        self.assertEqual(422, invalid.status_code)
        trial = intake.submit(meeting_doc(token="dry"), uploader=pm, transport="mcp", dry_run=True)
        self.assertEqual((200, "checked"), (trial.status_code, trial.report.status))
        self.assertIn("试运行通过", trial.message)
        self.assertIsNone(db.get_meeting(1))

    def test_missing_fields_follow_the_artifact(self):
        summary = self.ingest(meeting_doc(token="s", artifact="summary", include_decisions=False,
                                          include_transcript=False))
        self.assertIn("决议", summary["missing"])
        self.assertNotIn("逐字稿", summary["missing"])
        transcript = self.ingest(meeting_doc(token="t", artifact="transcript", include_summary=False,
                                             include_decisions=False, include_actions=False))
        self.assertNotIn("摘要", transcript["missing"])
        self.assertEqual([], meetings._missing_fields(
            {"artifact": "summary", "title": "x", "start": "2026-12-01", "participants": [{"name": "张三"}]},
            [{"name": "张三"}], {"摘要", "决议", "行动项"}, ["summary"]))
        self.assertEqual(["participants[0].name"], meetings._missing_fields(
            {"artifact": "summary", "title": "x", "start": "2026-12-01", "participants": [{}]},
            [{"role": "PM"}], {"摘要", "决议", "行动项"}, ["summary"]))


class FileReplyTests(IntakeTestCase):
    async def file(self, *, chat_type="p2p", name="meeting.md", body=None, user="pm"):
        reply = self.enterContext(patch.object(feishu, "send_reply", AsyncMock()))
        self.enterContext(patch.object(feishu, "download_message_resource", AsyncMock(
            return_value=(body if body is not None else meeting_doc(token=f"f-{name}")).encode())))
        message = {"chat_id": "c", "chat_type": chat_type, "message_id": "om_f",
                   "content": json.dumps({"file_key": "k", "file_name": name})}
        await intake.receive_file(message, {"file_key": "k", "file_name": name}, db.get_user(user))
        return [call.args[1] for call in reply.await_args_list]

    async def test_every_refusal_gets_a_reply(self):
        self.assertIn("私聊", (await self.file(chat_type="group"))[0])
        self.assertIn("pm-meeting/1", (await self.file(name="meeting.docx"))[0])
        self.assertIn("pm-meeting/1", (await self.file(body="随便写的笔记"))[0])
        self.assertIsNone(db.get_meeting(1))

    async def test_a_duplicate_file_is_answered(self):
        await self.file(name="a.md", body=meeting_doc(token="dup"))
        replies = await self.file(name="b.md", body=meeting_doc(token="dup"))
        self.assertIn("已登记过", replies[0])


class MoveButtonTests(IntakeTestCase):
    def test_move_lists_projects_then_moves_and_withdraws_other_projects_suggestions(self):
        report = self.ingest(meeting_doc(token="mv"))
        meeting_id = int(report["meeting_id"][1:])
        candidates.queue("719", meetings.ORIGIN, [{"kind": "new_fact", "type": "risk", "title": "芯片延期",
                                                   "importance": 3, "evidence": {"ref": f"M{meeting_id}"}}],
                         origin_ref=f"M{meeting_id}")
        self.assertEqual(1, len(_pending_meeting_candidates(meeting_id)))
        listed = routing.handle_move({"kind": "meeting", "id": meeting_id}, "admin")
        targets = [b["value"]["target"] for b in _buttons(self.shown(listed["card"]["data"]))]
        self.assertNotIn("719", targets)
        self.assertEqual("", targets[-1])                       # 取消
        moved = routing.handle_move({"kind": "meeting", "id": meeting_id, "target": "other"}, "admin")
        self.assertEqual("success", moved["toast"]["type"])
        self.assertEqual("other", db.get_meeting(meeting_id)["project"])
        self.assertEqual([], _pending_meeting_candidates(meeting_id))
        self.assertEqual("", db.get_meeting(meeting_id)["suggested_at"])   # 新项目再跑一次建议
        refused = routing.handle_move({"kind": "meeting", "id": meeting_id, "target": "719"}, "member")
        self.assertEqual("error", refused["toast"]["type"])

    def test_cancel_restores_the_receipt(self):
        report = self.ingest(meeting_doc(token="cancel"))
        meeting_id = int(report["meeting_id"][1:])
        restored = routing.handle_move({"kind": "meeting", "id": meeting_id, "target": ""}, "pm")
        self.assertIn("改到其他项目", _text(restored["card"]))
        self.assertEqual("719", db.get_meeting(meeting_id)["project"])


def _buttons(card):
    found = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "button" or node.get("tag") == "button":
                found.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    walk(card)
    return found


class RoleTests(IntakeTestCase):
    def test_missing_role_is_backfilled_from_people_only_in_compact_cards(self):
        person = db.add_org_unit("person", "王小明", attributes={"role": "测试经理"})
        doc = meeting_doc(token="role").replace("    role: PM\n", "")
        doc = doc.replace("  - name: 张三\n", "  - name: 王小明\n")
        report = self.ingest(doc)
        meeting_id = int(report["meeting_id"][1:])
        book = people.RoleBook()
        compact = meetings.card(meeting_id, compact=True, roles=book)
        self.assertIn("王小明（我方·测试经理）", compact["participants"])
        db.link_project_person("719", person, "联调负责人")
        compact = meetings.card(meeting_id, compact=True, roles=people.RoleBook())
        self.assertIn("王小明（我方·联调负责人）", compact["participants"])
        self.assertNotIn("role", meetings.card(meeting_id)["participants"][0])   # 原文不改


class SuggestionTests(IntakeTestCase):
    def test_project_meeting_gets_suggestions_once_and_new_todos_are_left_to_actions(self):
        report = self.ingest(meeting_doc(token="sug", summary="供应商芯片可能延期两周。"))
        meeting_id = int(report["meeting_id"][1:])
        model = FakeModel({"changes": [
            {"op": "new_fact", "type": "risk", "title": "供应商芯片可能延期两周",
             "evidence": {"file": f"M{meeting_id}", "locator": "摘要", "quote": "芯片可能延期"}},
            {"op": "new_todo", "title": "提交报告",
             "evidence": {"file": f"M{meeting_id}", "locator": "行动项", "quote": "提交报告"}},
        ]})
        self.assertEqual(1, asyncio.run(meetings.suggest_pending(model_call=model)))
        self.assertEqual(0, asyncio.run(meetings.suggest_pending(model_call=model)))   # 只跑一次
        [queued] = _pending_meeting_candidates(meeting_id)
        self.assertEqual("new_fact", queued["payload"]["kind"])
        self.assertIn("## 决议", model.calls[0][1]["content"])
        self.assertNotIn("今天确认交付", model.calls[0][1]["content"])    # 逐字稿不送
        [run] = db.list_absorb_runs(project="719")
        self.assertEqual(("done", f"meeting:M{meeting_id}"), (run["status"], run["requested_by"]))

    def test_switch_and_quota_hold_suggestions(self):
        report = self.ingest(meeting_doc(token="quota-off"))
        meeting_id = int(report["meeting_id"][1:])
        db.set_setting("meeting_suggest", "0")
        self.assertEqual(0, asyncio.run(meetings.suggest_pending(model_call=FakeModel())))
        db.set_setting("meeting_suggest", "1")
        with patch("absorb.usage_left", return_value={"calls": 0, "chars": 0}):
            self.assertEqual(0, asyncio.run(meetings.suggest_pending(model_call=FakeModel())))
        self.assertEqual("", db.get_meeting(meeting_id)["suggested_at"])    # 额度用完的留到下次

    def test_transcript_only_and_personal_meetings_are_skipped(self):
        transcript = self.ingest(meeting_doc(token="tr", artifact="transcript", include_summary=False,
                                             include_decisions=False, include_actions=False))
        result = asyncio.run(meetings.suggest(int(transcript["meeting_id"][1:]), model_call=FakeModel()))
        self.assertEqual("skipped", result["status"])
        personal = self.ingest(meeting_doc(token="me", visibility="personal"))
        result = asyncio.run(meetings.suggest(int(personal["meeting_id"][1:]), model_call=FakeModel()))
        self.assertEqual("skipped", result["status"])


class ResumeTests(IntakeTestCase):
    async def test_restart_sends_the_sorting_card_that_was_missed(self):
        report = self.ingest(meeting_doc(token="resume", title="无项目会议", project_hint=None))
        meeting_id = int(report["meeting_id"][1:])
        self.assertEqual("", db.get_meeting(meeting_id)["sorting_notified_at"])
        with patch.object(routing, "_call_routing_model", AsyncMock(return_value={"confidence": "low"})):
            await intake.resume_sorting()
        self.assertEqual(1, len(self.sorting_cards()))
        self.assertTrue(db.get_meeting(meeting_id)["sorting_notified_at"])
        self.assertEqual(1, len(self.receipts()))       # 回执丢了也补一张
        self.dm_send.reset_mock()
        await intake.resume_sorting()
        self.dm_send.assert_not_called()


class NotifyUpdateTests(IntakeTestCase):
    async def test_unsent_row_is_rewritten_and_web_rows_update_in_place(self):
        with patch.object(notify, "channel_for", return_value="web"):
            web = await notify.push("pm", "第一版", kind="intake")
        self.assertEqual(web, await notify.update(web, "第二版"))
        self.assertEqual("第二版", db.get_outbox(web)["preview"])
        self.dm_send.side_effect = RuntimeError("down")
        failed = await notify.push("pm", "第一版", kind="intake")
        self.assertEqual(failed, await notify.update(failed, "第二版"))
        self.assertEqual(("retry", "第二版"), (db.get_outbox(failed)["status"], db.get_outbox(failed)["preview"]))
        self.assertIsNone(await notify.update(None, "x"))


class OpsTests(IntakeTestCase):
    def principal(self, who="pm", via="mcp"):
        return ops.Principal(db.get_user(who), via=via)

    def test_submit_status_and_move_through_ops(self):
        result = ops.call("meeting.submit", {"content": meeting_doc(token="op")}, self.principal())
        self.assertEqual(("created", "M1", "719"), (result["status"], result["id"], result["project"]))
        self.assertEqual("mcp", db.list_meeting_sources(1)[0]["transport"])
        status = ops.call("meeting.status", {"id": "m1"}, self.principal())
        self.assertEqual(("active", "719"), (status["status"], status["project"]))
        with self.assertRaises(ops.OpError) as refused:
            ops.call("meeting.submit", {"content": meeting_doc(token="op2")}, self.principal("member"))
        self.assertEqual("no_permission", refused.exception.code)
        with self.assertRaises(ops.OpError) as bad:
            ops.call("meeting.submit", {"content": "不是会议"}, self.principal())
        self.assertEqual("invalid_argument", bad.exception.code)
        with self.assertRaises(ops.OpError) as missing:
            ops.call("meeting.status", {"id": "M99"}, self.principal())
        self.assertEqual("not_found", missing.exception.code)
        moved = ops.call("meeting.move", {"id": "M1", "target": "私人"}, self.principal())
        self.assertTrue(moved["changed"])
        self.assertEqual("personal", db.get_meeting(1)["visibility"])

    def test_command_entry_cannot_submit(self):
        with self.assertRaises(ops.OpError):
            ops.call("meeting.submit", {"content": meeting_doc(token="cmd")}, self.principal(via="command"))


class MigrationTests(IntakeTestCase):
    def test_migration_reverts_and_reapplies(self):
        self.ingest(meeting_doc(token="mig"))
        db.revert_migration("meeting_intake")
        with closing(db.get_conn()) as conn:
            row = dict(conn.execute("SELECT transport FROM meeting_sources").fetchone())
        self.assertEqual("", row["transport"])
        db.init_db()
        with closing(db.get_conn()) as conn:
            source = dict(conn.execute("SELECT channel, transport FROM meeting_sources").fetchone())
            meeting = dict(conn.execute("SELECT sorting_notified_at, suggested_at FROM meetings").fetchone())
        self.assertEqual("api", source["transport"])
        self.assertTrue(meeting["sorting_notified_at"] and meeting["suggested_at"])   # 老会议不补发、不补跑
