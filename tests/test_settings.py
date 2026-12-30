"""运行参数注册表：声明、类型与范围校验、坏值回落、修改记录、后台接口，以及「读设置必须先声明」的守护扫描。"""
import ast
import logging
from pathlib import Path
import time
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support import ai_client, setup_world, web_admin  # noqa: F401  (imports every module that declares settings)
import absorb  # noqa: F401
import chatlog_links  # noqa: F401
import project_profile  # noqa: F401
import stakeholders  # noqa: F401
import agent
import candidates
import db
import intake
import settings
import sources
import workspace

ROOT = Path(settings.__file__).resolve().parent  # 代码所在目录：发布检查把测试单独拷到 /tmp/tests，代码在 /app
EXPECTED = {
    "ai_model", "chat_max_tokens", "chat_timeout", "max_history",
    "agent_max_rounds", "agent_calls_per_round", "agent_seconds", "agent_result_chars", "model_context_tokens",
    "agent_context", "agent_trace_days",
    "nightly_review_mode", "review_input_chars", "review_max_changes", "report_keep_days",
    "review_max_tokens", "review_timeout", "session_idle_hours", "todo_open_limit", "todo_done_limit",
    "todo_done_days", "pending_ttl",
    "memory_five_kinds", "candidate_push_gap_hours", "candidate_quiet_hours", "candidate_ttl_days", "candidate_chat_direct",
    "due_reminder", "due_reminder_hour", "due_reminder_late_days",
    "quiet_support", "quiet_afternoon_hour", "quiet_items_building", "quiet_items_filling", "quiet_items_steady",
    "track_minutes", "track_daily_calls", "track_read_gap_hours", "memory_auto_update",
    "intake_receipt", "meeting_suggest", "people_honorifics", "routing_people_mode", "routing_people_min_score",
    "routing_people_margin", "routing_people_min_people", "routing_people_lookback_days",
    "workspace_model_read_default", "file_change_keep_days", "source_scan_seconds", "source_scan_entries",
    "absorb_mode", "absorb_settle_hours", "absorb_batch_chars", "absorb_daily_calls", "absorb_daily_chars",
    "absorb_memory_chars", "absorb_max_tokens", "absorb_timeout", "absorb_recent_days",
    "absorb_extract_include", "absorb_extract_exclude", "absorb_max_changes",
    "profile_prompt_chars", "profile_inject", "project_person_roles",
    "onboarding_mode", "onboarding_ready_percent", "onboarding_card_questions", "onboarding_questions_per_day",
    "onboarding_stall_days", "question_expire_days", "profile_review_days", "onboarding_core_roles",
    "onboarding_summary_weeks", "onboarding_ask_hour", "onboarding_auto_suspend_days",
    "absorb_min_importance", "reconcile_same", "reconcile_near", "reconcile_closed_days", "absorb_requires_profile", "bootstrap_max_docs",
    "bootstrap_doc_chars", "bootstrap_daily_calls", "bootstrap_min_importance", "bootstrap_refresh_days",
    "trial_min_samples", "trial_min_days", "trial_max_weeks", "trust_up_percent", "trust_down_percent",
    "trust_rest_days", "trust_routing_samples",
    "onboarding_existing_mode", "existing_thin_items", "existing_many_docs", "existing_stale_days",
    "existing_stale_percent", "existing_undated_percent", "existing_quiet_days", "existing_backlog_limit",
    "user_key_max_per_user", "user_key_rotate_grace_hours", "user_key_expire_days",
    "chatlog_ai_open",
    "web_session_days",
}


class DeclarationTests(unittest.TestCase):
    def test_every_runtime_setting_is_declared_once_in_page_order(self):
        keys = [s.key for s in settings.all_settings()]
        self.assertEqual(EXPECTED, set(keys))
        self.assertEqual(len(keys), len(set(keys)))
        groups = list(dict.fromkeys(s.group for s in settings.all_settings()))
        self.assertEqual(list(settings.GROUP_ORDER), groups)

    def test_bad_declarations_fail_at_import(self):
        with self.assertRaises(ValueError):
            settings.define("x_kind", label="x", group="g", description="", kind="list", default=1)
        with self.assertRaises(ValueError):
            settings.define("x_range", label="x", group="g", description="", kind="int", default=0, minimum=1)
        with self.assertRaises(ValueError):
            settings.define("x_choice", label="x", group="g", description="", kind="choice", default="a")
        with self.assertRaises(ValueError):
            settings.define("agent_max_rounds", label="另一个", group="g", description="", kind="int", default=3)
        self.assertNotIn("x_kind", {s.key for s in settings.all_settings()})

    def test_parse_by_kind(self):
        rounds, gap, receipt, mode, quiet = (settings.lookup(k) for k in (
            "agent_max_rounds", "candidate_push_gap_hours", "intake_receipt", "nightly_review_mode",
            "candidate_quiet_hours"))
        self.assertEqual(12, rounds.parse(" 12 "))
        for bad, message in (("1.5", "整数"), ("abc", "整数"), ("0", "范围是 1–100 轮"), ("101", "范围")):
            with self.subTest(bad=bad), self.assertRaisesRegex(settings.SettingError, message):
                rounds.parse(bad)
        self.assertEqual(1.5, gap.parse("1.5"))
        self.assertEqual("1.5", gap.text(1.5))
        self.assertEqual("4", gap.text(4.0))
        for bad in ("nan", "inf", "0.1"):
            with self.subTest(bad=bad), self.assertRaises(settings.SettingError):
                gap.parse(bad)
        self.assertIs(True, receipt.parse(" On "))
        self.assertIs(False, receipt.parse("关"))
        with self.assertRaises(settings.SettingError):
            receipt.parse("maybe")
        with self.assertRaisesRegex(settings.SettingError, "仅报告（推荐）"):
            mode.parse("report")
        self.assertEqual("21-8", quiet.parse("21-8"))
        for bad in ("21", "21-24", "a-b", ""):
            with self.subTest(bad=bad), self.assertRaises(settings.SettingError):
                quiet.parse(bad)
        with self.assertRaises(settings.SettingError):
            settings.lookup("ai_model").parse("deepseek chat")

    def test_lines_are_one_item_per_line(self):
        scope = settings.lookup("absorb_extract_exclude")
        self.assertEqual(("会议  寒暄".replace("  ", " "), "目录"), scope.parse(" 会议   寒暄 \r\n\n 目录 \n"))
        self.assertEqual("a\nb", scope.text(("a", "b")))
        self.assertEqual("a\nb", scope.label_of(scope.parse("a\nb")))
        for bad, message in (("", "至少写一行"), (" \n \n", "至少写一行"),
                             ("\n".join(str(n) for n in range(settings.LINES_MAX + 1)), "最多"),
                             ("长" * (settings.LINE_CHARS + 1), "每行不超过")):
            with self.subTest(bad=bad[:10]), self.assertRaisesRegex(settings.SettingError, message):
                scope.parse(bad)
        self.assertIsInstance(scope.default, tuple)


class StoredValueTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_get_uses_default_stored_value_and_falls_back_on_bad_type(self):
        self.assertEqual(30, agent.MAX_ROUNDS.get())
        db.set_setting("agent_max_rounds", "5")
        self.assertEqual(5, agent.MAX_ROUNDS.get())
        self.assertEqual(5, agent.Budget.from_settings().rounds)
        # 直接写进库的越界值照用（测试和排障会这样写），只有类型不对才回落
        db.set_setting("agent_max_rounds", "500")
        self.assertEqual(500, agent.MAX_ROUNDS.get())
        settings._WARNED.clear()
        db.set_setting("agent_max_rounds", "三十")
        with self.assertLogs("settings", logging.WARNING) as logs:
            self.assertEqual(30, agent.MAX_ROUNDS.get())
            self.assertEqual(30, agent.MAX_ROUNDS.get())
        self.assertEqual(1, len(logs.output), "each bad value is logged once")

    def test_readers_follow_the_registry(self):
        db.set_setting("intake_receipt", "off")
        self.assertFalse(intake.receipt_enabled())
        db.set_setting("candidate_quiet_hours", "9-18")
        self.assertTrue(candidates._quiet(10))
        self.assertFalse(candidates._quiet(20))
        db.set_setting("candidate_quiet_hours", "21-8")
        self.assertTrue(candidates._quiet(23) and candidates._quiet(3))
        db.set_setting("candidate_ttl_days", "2")
        self.assertEqual(2 * 86400, candidates._ttl().total_seconds())
        db.set_setting("workspace_model_read_default", "0")
        self.assertIs(False, workspace.MODEL_READ_DEFAULT.get())
        db.set_setting("source_scan_entries", "1234")
        self.assertEqual(1234, sources.SCAN_ENTRIES.get())
        db.set_setting("ai_model", "deepseek/deepseek-chat")
        self.assertEqual("deepseek/deepseek-chat", ai_client._model())

    def test_update_reset_and_history(self):
        item = settings.update("candidate_push_gap_hours", "2.50", actor="admin")
        self.assertEqual(("2.5", "2.5 小时", True), (item["value"], item["value_label"], item["overridden"]))
        self.assertEqual("2.5", db.get_setting("candidate_push_gap_hours"))
        self.assertEqual("管理员", item["changed_by"])
        settings.update("candidate_push_gap_hours", "2.5", actor="admin")  # 值没变，不记录
        with self.assertRaises(settings.SettingError):
            settings.update("candidate_push_gap_hours", "0", actor="admin")
        with self.assertRaises(KeyError):
            settings.update("no_such_setting", "1", actor="admin")
        db.set_setting("candidate_push_gap_hours", "6")  # 命令或系统写入也有记录
        item = settings.reset("candidate_push_gap_hours", actor="admin")
        self.assertEqual(("4", False), (item["value"], item["overridden"]))
        self.assertIsNone(db.get_setting("candidate_push_gap_hours", None))
        settings.reset("candidate_push_gap_hours", actor="admin")  # 已是默认，不记录
        changes = settings.history("candidate_push_gap_hours")
        self.assertEqual([("6 小时", "默认值 4 小时", "管理员"), ("2.5 小时", "6 小时", "命令或系统"),
                          ("默认值 4 小时", "2.5 小时", "管理员")],
                         [(c["old"], c["new"], c["actor"]) for c in changes])
        self.assertRegex(changes[0]["at"], r"^\d{4}-\d\d-\d\d \d\d:\d\d$")

    def test_lines_round_trip_through_the_page(self):
        item = settings.update("absorb_extract_include", "里程碑\n\n风险  和问题\n", actor="admin")
        self.assertEqual(("lines", "里程碑\n风险 和问题", True), (item["kind"], item["value"], item["overridden"]))
        self.assertEqual(("里程碑", "风险 和问题"), settings.get("absorb_extract_include"))
        self.assertEqual("里程碑\n风险 和问题", db.get_setting("absorb_extract_include"))
        self.assertIn("里程碑\n风险 和问题", settings.history("absorb_extract_include")[0]["new"])

    def test_describe_flags_invalid_and_out_of_range_values(self):
        db.set_setting("chat_timeout", "abc")
        db.set_setting("agent_seconds", "1")
        rows = {row["key"]: row for row in settings.describe()}
        self.assertEqual((True, "90"), (rows["chat_timeout"]["invalid"], rows["chat_timeout"]["value"]))
        self.assertEqual("命令或系统", rows["chat_timeout"]["changed_by"])
        self.assertEqual("", rows["ai_model"]["changed_by"])
        self.assertEqual((False, True, "1"), (rows["agent_seconds"]["invalid"], rows["agent_seconds"]["out_of_range"],
                                              rows["agent_seconds"]["value"]))
        self.assertEqual(("开", "1"), (rows["intake_receipt"]["value_label"], rows["intake_receipt"]["value"]))
        self.assertEqual("仅报告（推荐）", rows["nightly_review_mode"]["value_label"])
        self.assertEqual("1–365 天", rows["candidate_ttl_days"]["range"])


class SettingsApiTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        app = FastAPI()
        app.include_router(web_admin.router)
        self.client = self.enterContext(TestClient(app))

    def login(self, oid="admin", role="super_admin"):
        self.client.cookies.set("pm_session", web_admin._make_session(
            {"open_id": oid, "name": oid, "role": role, "exp": time.time() + 60}))

    def test_admin_reads_edits_resets_and_sees_history(self):
        self.assertEqual(401, self.client.get("/admin/api/settings").status_code)
        self.login()
        listed = self.client.get("/admin/api/settings").json()
        self.assertEqual(EXPECTED, {row["key"] for row in listed})
        response = self.client.patch("/admin/api/settings/agent_result_chars", json={"value": "450001"})
        self.assertEqual((200, "450001"), (response.status_code, response.json()["value"]))
        response = self.client.patch("/admin/api/settings/intake_receipt", json={"value": False})
        self.assertEqual((200, "0"), (response.status_code, db.get_setting("intake_receipt")))
        response = self.client.patch("/admin/api/settings/agent_seconds", json={"value": "5"})
        self.assertEqual(400, response.status_code)
        self.assertIn("范围是 30–1800 秒", response.json()["detail"])
        self.assertEqual(404, self.client.patch("/admin/api/settings/nope", json={"value": "1"}).status_code)
        self.assertEqual(200, self.client.delete("/admin/api/settings/agent_result_chars").status_code)
        self.assertIsNone(db.get_setting("agent_result_chars", None))
        history = self.client.get("/admin/api/settings/history").json()
        self.assertEqual(["工具结果总字符上限", "登记回执", "工具结果总字符上限"], [h["label"] for h in history])
        self.assertEqual({"管理员"}, {h["actor"] for h in history})

    def test_pm_and_demoted_admin_cannot_read_or_change(self):
        self.login("pm", role="pm")
        self.assertEqual(403, self.client.get("/admin/api/settings").status_code)
        self.assertEqual(403, self.client.patch("/admin/api/settings/ai_model", json={"value": "x"}).status_code)
        db.update_user("admin", role="pm")
        self.login("admin")  # 会话里还写着管理员
        self.assertEqual(403, self.client.patch("/admin/api/settings/ai_model", json={"value": "x"}).status_code)
        self.assertEqual(403, self.client.delete("/admin/api/settings/ai_model").status_code)
        self.assertIsNone(db.get_setting("ai_model", None))


class GuardTests(unittest.TestCase):
    """新代码直接用 db.get_setting / set_setting 读写设置时，键必须已声明，字面默认值必须和声明一致。"""

    def test_direct_setting_reads_use_declared_keys_and_defaults(self):
        declared = {s.key: s for s in settings.all_settings()}
        problems, seen = [], set()
        for path in sorted(ROOT.glob("*.py")) + sorted(ROOT.glob("evals/*.py")):
            if path.name in ("settings.py",):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            constants = {node.targets[0].id: node.value.value for node in tree.body
                         if isinstance(node, ast.Assign) and len(node.targets) == 1
                         and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Constant)
                         and isinstance(node.value.value, str)}
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and node.args and getattr(node.func, "attr", getattr(
                        node.func, "id", "")) in ("get_setting", "set_setting", "delete_setting")):
                    continue
                key_node = node.args[0]
                key = key_node.value if isinstance(key_node, ast.Constant) else constants.get(getattr(key_node, "id", ""))
                where = f"{path.name}:{node.lineno}"
                if not isinstance(key, str):
                    continue  # db.py 里转手的 key 参数、web 接口的 key 变量
                seen.add(key)
                if key not in declared:
                    problems.append(f"{where} reads undeclared setting {key!r}")
                    continue
                if getattr(node.func, "attr", getattr(node.func, "id", "")) != "get_setting" or len(node.args) < 2:
                    continue
                default = node.args[1]
                literal = default.value if isinstance(default, ast.Constant) else constants.get(getattr(default, "id", ""))
                if isinstance(literal, str):
                    setting = declared[key]
                    if setting.text(setting.parse(literal, check_range=False)) != setting.text(setting.default):
                        problems.append(f"{where} default {literal!r} differs from declared {setting.default!r}")
        self.assertEqual([], problems)
        # 守护扫描本身要扫到东西：/admin review mode 直接写库、db 统计直接读库
        self.assertIn("nightly_review_mode", seen)


if __name__ == "__main__":
    unittest.main()
