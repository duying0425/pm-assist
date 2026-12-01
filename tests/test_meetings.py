"""Meeting parsing, merge, reindex, commands, and visibility regressions."""
from contextlib import closing

from support import db, main
from intake_support import IntakeTestCase, meeting_doc
import config
import meetings
import routing
from unittest.mock import patch


class MeetingsTests(IntakeTestCase):
    def test_complete_template_parses_all_sections_and_other_section(self):
        parsed = meetings.parse(meeting_doc())
        self.assertEqual([], parsed.errors)
        self.assertEqual({"decisions": 1, "actions": 1, "transcript_lines": 1}, parsed.counts)
        self.assertTrue(parsed.actions[0]["done"] is False)
        self.assertEqual(12, parsed.transcript[0]["ts"])
        self.assertEqual("张三", parsed.transcript[0]["name"])
        self.assertEqual("S1", parsed.transcript[0]["speaker"])
        self.assertEqual("原始材料路径不变。", parsed.sections["附件"]["raw"])


    def test_null_values_are_missing_but_accepted(self):
        text = meeting_doc(token=None, start="null", project_hint=None, participants=False)
        parsed = meetings.parse(text)
        self.assertEqual([], parsed.errors)
        self.assertIn("start", parsed.missing)
        self.assertIn("start", parsed.inferred)
        self.assertIn("participants", parsed.missing)
        self.assertEqual("from-url", parsed.header["source"]["minute_token"])


    def test_missing_and_empty_sections_are_distinct(self):
        missing = meetings.parse(meeting_doc(include_decisions=False))
        empty = meetings.parse(meeting_doc(decisions=""))
        self.assertIn("决议", missing.missing)
        self.assertNotIn("决议", empty.missing)
        self.assertEqual([], empty.decisions)


    def test_four_rejection_classes_have_field_and_fix(self):
        cases = [
            "not front matter\n## 摘要\n有内容",
            meeting_doc().replace("schema: pm-meeting/1", "schema: another/1"),
            meeting_doc().replace("start: 2026-11-28T14:00:00+08:00", "start: 下周三"),
            meeting_doc(summary="", decisions="", actions="", transcript=""),
        ]
        expected_fields = ["front_matter", "schema", "start", "content"]
        for text, expected in zip(cases, expected_fields):
            with self.subTest(expected=expected):
                errors = meetings.parse(text).errors
                error = next(item for item in errors if item["field"] == expected)
                self.assertTrue(error["message"])
                self.assertTrue(error["fix"])


    def test_numeric_text_fields_are_normalized_and_project_hint_routes(self):
        text = meeting_doc(token="123", title="45.5", project_hint=719)
        replacements = {
            "channel: doubao": "channel: 7",
            "producer: test/v1": "producer: 1.5",
            "minute_url: https://example.feishu.cn/minutes/123": "minute_url: 93.5",
            "audio_sha256: null": "audio_sha256: 0",
            "name: 张三": "name: 12",
            "side: 我方": "side: 13",
            "org: 东软睿驰": "org: 14.5",
            "role: PM": "role: 15",
            "speaker: S1": "speaker: 16.5",
        }
        for before, after in replacements.items():
            text = text.replace(before, after)
        parsed = meetings.parse(text)
        self.assertEqual([], parsed.errors)
        header = parsed.header
        self.assertEqual(("45.5", "719"), (header["title"], header["project_hint"]))
        self.assertEqual({
            "channel": "7", "producer": "1.5", "minute_url": "93.5",
            "minute_token": "123", "audio_sha256": "0",
        }, header["source"])
        self.assertEqual({
            "name": "12", "side": "13", "org": "14.5", "role": "15", "speaker": "16.5",
            "mapping": "source",
        }, header["participants"][0])
        report = self.ingest(text)
        self.assertEqual(("created", "719", "name"), (
            report["status"], report["project"], report["routing"]["routed_by"],
        ))


    def test_text_fields_still_reject_boolean_list_and_object(self):
        for before, field in (("title: 719 项目周会", "title"), ("producer: test/v1", "source.producer"),
                              ("side: 我方", "participants[0].side")):
            for value in ("true", "[1]", "{number: 1}"):
                with self.subTest(field=field, value=value):
                    text = meeting_doc().replace(before, f"{before.split(':')[0]}: {value}")
                    errors = meetings.parse(text).errors
                    self.assertTrue(any(error["field"] == field for error in errors))


    def test_unlisted_values_warn_instead_of_rejecting_except_visibility(self):
        text = (meeting_doc()
                .replace("category: 周会", "category: 项目例会")
                .replace("artifact: full", "artifact: minutes")
                .replace("    side: 我方\n", "    side: 甲方\n    mapping: guessed\n"))
        parsed = meetings.parse(text)
        self.assertEqual([], parsed.errors)
        self.assertEqual(("项目例会", ""), (parsed.header["category"], parsed.header["artifact"]))
        self.assertEqual(("甲方", "inferred"), (
            parsed.header["participants"][0]["side"], parsed.header["participants"][0]["mapping"],
        ))
        self.assertEqual(4, sum("不在" in warning for warning in parsed.warnings))
        self.assertEqual("created", self.ingest(text)["status"])
        hidden = meetings.parse(meeting_doc().replace("visibility: project", "visibility: private"))
        self.assertEqual(["visibility"], [error["field"] for error in hidden.errors])


    def test_bad_body_lines_warn_and_are_conservatively_recorded(self):
        text = meeting_doc(
            actions="- [ ] 少竖线",
            transcript="张三：没有时间戳",
            decisions="这行没有横线",
        )
        parsed = meetings.parse(text)
        self.assertEqual([], parsed.errors)
        self.assertGreaterEqual(len(parsed.warnings), 3)
        self.assertEqual("", parsed.actions[0]["owner"])
        self.assertEqual("- [ ] 少竖线", parsed.actions[0]["text"])
        self.assertIsNone(parsed.transcript[0]["ts"])
        self.assertTrue(all("文件第" in warning for warning in parsed.warnings))


    def test_datetime_without_timezone_warns_and_adds_shanghai_offset(self):
        parsed = meetings.parse(meeting_doc(start="2026-11-28T14:00:00"))
        self.assertTrue(any("未写时区" in item for item in parsed.warnings))
        self.assertTrue(parsed.header["start"].endswith("+08:00"))


    def test_duplicate_and_same_token_new_version(self):
        first = self.ingest()
        duplicate = self.ingest()
        changed = self.ingest(meeting_doc(summary="新版摘要"))
        self.assertEqual("created", first["status"])
        self.assertEqual("duplicate", duplicate["status"])
        self.assertEqual(first["meeting_id"], duplicate["meeting_id"])
        self.assertEqual("merged", changed["status"])
        sources = db.list_meeting_sources(int(first["meeting_id"][1:]))
        self.assertEqual(2, len(sources))
        self.assertEqual(sources[1]["id"], sources[0]["superseded_by"])
        self.assertEqual([1, 2], [source["version"] for source in sources])
        self.assertTrue(all((self.store / source["path"]).is_file() for source in sources))


    def test_doubao_summary_and_minutes_transcript_merge_with_priority(self):
        summary = self.ingest(meeting_doc(
            channel="doubao", artifact="summary", title="豆包标题", start="2026-11-28",
            include_transcript=False,
        ))
        transcript = self.ingest(meeting_doc(
            channel="feishu_minutes", artifact="transcript", title="妙记正式标题",
            start="2026-11-28T13:58:00+08:00", summary="", decisions="", actions="",
            include_summary=False, include_decisions=False, include_actions=False,
        ), channel="feishu_minutes")
        self.assertEqual("merged", transcript["status"])
        self.assertEqual("linked", transcript["routing"]["routed_by"])
        detail = db.get_meeting_details(int(summary["meeting_id"][1:]))
        self.assertEqual("妙记正式标题", detail["title"])
        self.assertEqual("确认按计划推进。", detail["summary"])
        self.assertEqual(1, detail["counts"]["actions"])
        self.assertEqual(1, detail["counts"]["transcript_lines"])


    def test_sources_cannot_change_assigned_route(self):
        original = meeting_doc(token="assigned-project")
        first = self.ingest(original, project="719")
        meeting_id = int(first["meeting_id"][1:])
        before = db.get_meeting(meeting_id)
        warning = f"已关联会议 {first['meeting_id']} 属于项目 719，指定项目 other 未生效；如需调整请用 /meeting move"
        replay = self.ingest(original, uploader_open_id="other-pm", project="other")
        self.assertEqual(("duplicate", "719"), (replay["status"], replay["project"]))
        self.assertIn(warning, replay["warnings"])

        other_source = meeting_doc(channel="feishu_minutes", token="assigned-project", project_hint="other")
        merge = self.ingest(other_source, channel="feishu_minutes", uploader_open_id="other-pm", project="other")
        self.assertEqual(("merged", first["meeting_id"], "719"), (
            merge["status"], merge["meeting_id"], merge["project"],
        ))
        self.assertIn(warning, merge["warnings"])
        meetings.reindex()
        after = db.get_meeting(meeting_id)
        self.assertIn(warning, after["warnings"])
        for key in ("project", "visibility", "status", "routed_by", "routing_history"):
            self.assertEqual(before[key], after[key])


    def test_unassigned_can_be_routed_by_new_source(self):
        for token, visibility, explicit, target in (("assign-later", "project", "719", "719"),
                                                    ("personal-later", "personal", None, "私人")):
            with self.subTest(visibility=visibility):
                first = self.ingest(meeting_doc(token=token, title="未分类", project_hint=None))
                merge = self.ingest(
                    meeting_doc(channel="feishu_minutes", token=token, title="待补录", project_hint=None,
                                visibility=visibility), channel="feishu_minutes", project=explicit,
                )
                self.assertEqual("sorting", first["status"])
                self.assertEqual(("merged", first["meeting_id"], target), (
                    merge["status"], merge["meeting_id"], merge["project"],
                ))
                self.assertEqual("active", db.get_meeting(int(first["meeting_id"][1:]))["status"])


    def test_foreign_personal_meeting_is_never_merged_or_deduplicated(self):
        text = meeting_doc(token="private-link", visibility="personal")
        first = self.ingest(text)
        foreign_duplicate = self.ingest(text, uploader_open_id="admin")
        self.assertEqual("created", foreign_duplicate["status"])
        self.assertNotEqual(first["meeting_id"], foreign_duplicate["meeting_id"])
        self.assertEqual(foreign_duplicate["meeting_id"], self.ingest(text, uploader_open_id="admin")["meeting_id"])
        self.assertIn("他人私人会议", "\n".join(foreign_duplicate["warnings"]))

        owner_merge = self.ingest(
            meeting_doc(channel="feishu_minutes", token="private-link"), channel="feishu_minutes", project="719",
        )
        self.assertEqual(("merged", first["meeting_id"], "私人"), (
            owner_merge["status"], owner_merge["meeting_id"], owner_merge["project"],
        ))
        self.assertIn("指定项目 719 未生效", "\n".join(owner_merge["warnings"]))
        other_channel = self.ingest(
            meeting_doc(channel="minute_export", token="private-link", title="other 周会", project_hint="other"),
            channel="minute_export", uploader_open_id="other-pm",
        )
        self.assertEqual(("created", "other"), (other_channel["status"], other_channel["project"]))
        self.assertIn("他人私人会议", "\n".join(other_channel["warnings"]))
        self.assertEqual(2, len(db.list_meeting_sources(int(first["meeting_id"][1:]))))


    def test_personal_source_does_not_join_existing_project_or_foreign_pending(self):
        for token, hint in (("private-vs-project", "719"), ("private-vs-pending", None)):
            existing = self.ingest(meeting_doc(token=token, title="未分类", project_hint=hint))
            private = self.ingest(
                meeting_doc(token=token, title="私人资料", visibility="personal", project_hint=None),
                uploader_open_id="other-pm",
            )
            self.assertEqual(("created", "私人"), (private["status"], private["project"]))
            self.assertNotEqual(existing["meeting_id"], private["meeting_id"])
            self.assertEqual(1, len(db.list_meeting_sources(int(existing["meeting_id"][1:]))))


    def test_personal_not_sorted_and_not_visible_to_other_pm(self):
        report = self.ingest(meeting_doc(token="personal", visibility="personal", project_hint=None))
        meeting_id = int(report["meeting_id"][1:])
        self.assertEqual("created", report["status"])
        self.assertEqual("私人", report["project"])
        self.assertTrue(db.can_view_meeting(db.get_user("pm"), meeting_id))
        self.assertFalse(db.can_view_meeting(db.get_user("other-pm"), meeting_id))


    def test_pm_meeting_list_scope(self):
        own = self.ingest(meeting_doc(token="own", title="719 周会"))
        other = self.ingest(
            meeting_doc(token="other-one", title="other 周会", project_hint="other"),
            uploader_open_id="other-pm",
        )
        personal = self.ingest(meeting_doc(token="mine", title="私人", visibility="personal", project_hint=None))
        pending = self.ingest(meeting_doc(token="pending", title="未知会议", project_hint=None))
        text = meetings.command(db.get_user("pm"), "/meeting list")
        self.assertIn(own["meeting_id"], text)
        self.assertIn(personal["meeting_id"], text)
        self.assertIn(pending["meeting_id"], text)
        self.assertNotIn(other["meeting_id"], text)


    def test_admin_list_show_and_move_respect_personal_ownership(self):
        personal = self.ingest(meeting_doc(token="pm-secret", title="PM 私人标题", visibility="personal"))
        own = self.ingest(meeting_doc(token="admin-secret", title="管理员私人标题", visibility="personal"),
                          uploader_open_id="admin")
        project = self.ingest(meeting_doc(token="project-visible"))
        pending = self.ingest(meeting_doc(token="pending-visible", title="待分类", project_hint=None))
        user = db.get_user("admin")
        listing = meetings.command(user, "/meeting list")
        for report in (own, project, pending):
            self.assertIn(report["meeting_id"], listing)
        self.assertNotIn(personal["meeting_id"], listing)
        self.assertIn("找不到可访问", meetings.command(user, f"/meeting show {personal['meeting_id']}"))
        self.assertIn("管理员私人标题", meetings.command(user, f"/meeting show {own['meeting_id']}"))

        personal_id = int(personal["meeting_id"][1:])
        before = db.get_meeting(personal_id)
        denied = meetings.command(user, f"/meeting move {personal['meeting_id']} 719")
        self.assertIn("无权限", denied)
        self.assertEqual(before, db.get_meeting(personal_id))
        stale_card = routing.handle_assign({"kind": "meeting", "id": personal_id, "target": "719"}, "admin")
        self.assertEqual({"toast"}, set(stale_card))
        self.assertEqual("error", stale_card["toast"]["type"])
        self.assertIn("已移动", meetings.command(user, f"/meeting move {own['meeting_id']} other"))


    def test_reindex_preserves_routing_and_counts(self):
        report = self.ingest(meeting_doc(token="reindex"))
        meeting_id = int(report["meeting_id"][1:])
        db.set_meeting_route(
            meeting_id, project="719", visibility="project", status="active",
            routed_by="/meeting move", reason="人工修正", actor="admin",
        )
        before = db.get_meeting_details(meeting_id)
        result = meetings.reindex()
        after = db.get_meeting_details(meeting_id)
        self.assertEqual("reindexed", result["status"])
        self.assertEqual(before["counts"], after["counts"])
        self.assertEqual("/meeting move", after["routed_by"])
        self.assertEqual("人工修正", after["routing_reason"])


    def test_reindex_resolves_relative_paths_after_move_and_legacy_absolute_paths(self):
        managed = self.ingest(meeting_doc(token="managed-path"))
        legacy = self.ingest(meeting_doc(token="legacy-path"))
        managed_source = db.get_meeting_source(managed["source_id"])
        legacy_source = db.get_meeting_source(legacy["source_id"])
        self.assertRegex(managed_source["path"], r"^meeting/2026-11/\d+-[0-9a-f]{8}\.md$")
        absolute_path = self.tmp / "legacy.md"
        (self.store / legacy_source["path"]).rename(absolute_path)
        with closing(db.get_conn()) as conn, conn:
            conn.execute("UPDATE meeting_sources SET path=? WHERE id=?", (str(absolute_path), legacy["source_id"]))
        new_store = self.store.rename(self.tmp / "migrated")
        with patch.object(config, "INTAKE_STORE_DIR", str(new_store)):
            result = meetings.reindex()
        self.assertEqual([], result["errors"])
        self.assertEqual(2, result["counts"]["meetings"])
        self.assertEqual(2, result["counts"]["transcript_lines"])


    def test_reindex_skips_missing_active_sources_and_preserves_index(self):
        first = self.ingest(meeting_doc(token="incomplete"))
        merge = self.ingest(meeting_doc(channel="feishu_minutes", token="incomplete"), channel="feishu_minutes")
        healthy = self.ingest(meeting_doc(token="healthy"))
        meeting_id = int(first["meeting_id"][1:])
        before = db.get_meeting_details(meeting_id)
        (self.store / db.get_meeting_source(merge["source_id"])["path"]).unlink()
        for report, title in ((first, "跳过后不应出现"), (healthy, "健康会议重建后可见")):
            path = self.store / db.get_meeting_source(report["source_id"])["path"]
            path.write_text(path.read_text(encoding="utf-8").replace("719 项目周会", title), encoding="utf-8")
        with self.assertLogs("meetings", level="ERROR"):
            result = meetings.reindex()
            message = main._handle_admin("/admin meeting reindex", sender_open_id="admin")
        self.assertEqual(before, db.get_meeting_details(meeting_id))
        self.assertEqual("健康会议重建后可见", db.get_meeting(int(healthy["meeting_id"][1:]))["title"])
        self.assertEqual((1, 1), (result["counts"]["meetings"], result["counts"]["skipped"]))
        self.assertEqual(1, len(result["errors"]))
        issue = result["errors"][0]
        self.assertEqual((first["meeting_id"], merge["source_id"]), (issue["meeting_id"], issue["source_id"]))
        self.assertIn("无法读取原件", issue["message"])
        self.assertIn("跳过 1 场", message)


    def test_reindex_does_not_skip_missing_superseded_source(self):
        first = self.ingest(meeting_doc(token="superseded-original"))
        merge = self.ingest(meeting_doc(token="superseded-original", title="新版标题"))
        old_source = db.get_meeting_source(first["source_id"])
        (self.store / old_source["path"]).unlink()
        result = meetings.reindex()
        self.assertEqual(0, result["counts"]["skipped"])
        self.assertEqual(1, result["counts"]["meetings"])
        self.assertEqual(old_source, db.get_meeting_source(first["source_id"]))
        self.assertEqual("新版标题", db.get_meeting(int(merge["meeting_id"][1:]))["title"])


    def test_api_merge_rolls_back_when_existing_original_is_missing(self):
        for channel, key in (("feishu_minutes", "minutes-secret"), ("doubao", "secret")):
            with self.subTest(channel=channel):
                token = f"missing-merge-{channel}"
                first = self.ingest(meeting_doc(token=token, title="未归属", project_hint=None))
                meeting_id = int(first["meeting_id"][1:])
                before = db.get_meeting_details(meeting_id)
                (self.store / before["sources"][0]["path"]).unlink()
                files_before = list(self.store.rglob("*.md"))
                with self.assertLogs("meetings", level="ERROR") as logs:
                    response = self.client.post(
                        "/api/ingest", headers={"Authorization": f"Bearer {key}"},
                        json={"markdown": meeting_doc(channel=channel, token=token), "project": "719"},
                    )
                self.assertEqual(500, response.status_code)
                self.assertEqual("已有原件缺失，请管理员检查 INTAKE_STORE_DIR", response.json()["detail"])
                self.assertEqual(before, db.get_meeting_details(meeting_id))
                self.assertEqual(files_before, list(self.store.rglob("*.md")))
                self.assertIn(first["meeting_id"], logs.output[0])
                self.assertIn(f"'source_id': {first['source_id']}", logs.output[0])
        self.receipt_send.assert_not_called()
        self.dm_send.assert_not_called()


    def test_rebuild_keeps_todo_ids_only_for_matching_items(self):
        text = meeting_doc(token="linked-todo", actions=(
            "- [ ] 张三 | 2026-12-05 | 提交报告\n"
            "- [ ] 张三 | 2026-12-05 | 提交报告\n"
            "- [ ] 王五 | 2026-12-06 | 提交报告"
        ))
        report = self.ingest(text)
        meeting_id = int(report["meeting_id"][1:])
        with closing(db.get_conn()) as conn, conn:
            rows = conn.execute(
                "SELECT id FROM meeting_items WHERE meeting_id=? AND kind='action' ORDER BY id", (meeting_id,)
            ).fetchall()
            conn.executemany("UPDATE meeting_items SET todo_id=? WHERE id=?", [
                (todo_id, row["id"]) for todo_id, row in zip((41, 42, 43), rows)
            ])
        merge = self.ingest(text.replace("王五 | 2026-12-06", "王五 | 2026-12-07").replace("- [ ]", "- [x]", 1))
        self.assertEqual("merged", merge["status"])
        for rebuild in (False, True):
            if rebuild:
                meetings.reindex()
            actions = [item for item in db.list_meeting_items(meeting_id) if item["kind"] == "action"]
            self.assertEqual([41, 42, None], [item["todo_id"] for item in actions])
            self.assertEqual(1, actions[0]["done"])

