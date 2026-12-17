"""个人密钥（user_keys.py）：按用途授权、只存哈希、发放/重新生成/吊销走操作层、INGEST_KEYS 导入与兼容。"""
import logging
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support import db, main, setup_world

import commands  # noqa: E402
import config  # noqa: E402
import intake  # noqa: E402
import ops  # noqa: E402
import user_keys  # noqa: E402
import web_admin  # noqa: E402
import web_app  # noqa: E402
import web_auth  # noqa: E402

READ_SCOPE = user_keys.scope("test.feed", label="测试订阅", description="只读订阅", in_url=True)


def web(who):
    return ops.Principal(db.get_user(who), "web")


class KeyOpsTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        self.enterContext(patch.object(config, "INGEST_KEYS", []))
        self.notices = self.enterContext(patch("background.spawn"))

    def make(self, who="pm", scopes=("ingest",), **extra):
        return ops.call("key.create", {"scopes": list(scopes), **extra}, web(who))

    def test_create_shows_plaintext_once_and_stores_only_hash(self):
        made = self.make(label="我的豆包", channel="doubao")
        self.assertTrue(made["key"].startswith("pk_"))
        self.assertEqual(made["key"][:11], made["prefix"])
        row = db.get_user_key_by_id(made["id"])
        self.assertEqual(user_keys.digest(made["key"]), row["key_hash"])
        self.assertNotIn(made["key"], str(row))
        listed = ops.call("key.list", {}, web("pm"))
        self.assertNotIn("key", listed["items"][0])
        self.assertNotIn(made["key"], str(listed))
        log = db.list_op_log(limit=5)
        self.assertEqual("key.create", log[0]["op"])
        self.assertNotIn(made["key"], str(log))

    def test_authenticate_checks_scope_owner_and_records_use(self):
        made = self.make(channel="doubao")
        found = user_keys.authenticate(made["key"], "ingest", source="1.2.3.4")
        self.assertEqual(("pm", "doubao"), (found.user["open_id"], found.channel))
        row = db.get_user_key_by_id(made["id"])
        self.assertEqual((1, "ingest", "1.2.3.4"), (row["use_count"], row["last_used_scope"], row["last_used_from"]))
        with self.assertRaises(user_keys.KeyRefused) as caught:
            user_keys.authenticate(made["key"], "test.feed")
        self.assertEqual(403, caught.exception.status_code)
        with self.assertRaises(user_keys.KeyRefused):
            user_keys.authenticate(made["key"] + "x", "ingest")
        db.update_user("pm", status="inactive")
        with self.assertRaises(user_keys.KeyRefused) as caught:
            user_keys.authenticate(made["key"], "ingest")
        self.assertIn("active", str(caught.exception))

    def test_scope_allow_and_url_rule(self):
        with self.assertRaises(ops.OpError) as caught:
            self.make("member", ("ingest",))
        self.assertEqual("no_permission", caught.exception.code)
        feed = self.make("member", ("test.feed",))
        self.assertEqual("member", user_keys.authenticate(feed["key"], "test.feed", in_url=True).user["open_id"])
        ingest = self.make()
        with self.assertRaises(user_keys.KeyRefused) as caught:
            user_keys.authenticate(ingest["key"], "ingest", in_url=True)
        self.assertEqual(400, caught.exception.status_code)

    def test_create_and_rotate_only_on_web_revoke_also_by_command(self):
        for via in ("command", "mcp", "agent"):
            with self.subTest(via=via), self.assertRaises(ops.OpError):
                ops.call("key.create", {"scopes": ["ingest"]}, ops.Principal(db.get_user("pm"), via))
        made = self.make()
        with self.assertRaises(ops.OpError):
            ops.call("key.rotate", {"id": made["ref"]}, ops.Principal(db.get_user("pm"), "mcp"))
        with self.assertRaises(ops.OpError):
            ops.call("key.revoke", {"id": made["ref"]}, ops.Principal(db.get_user("pm"), "mcp"))
        out = ops.call("key.revoke", {"id": made["ref"], "reason": "泄露"}, ops.Principal(db.get_user("pm"), "command"))
        self.assertTrue(out["changed"])
        with self.assertRaises(user_keys.KeyRefused) as caught:
            user_keys.authenticate(made["key"], "ingest")
        self.assertIn("吊销", str(caught.exception))

    def test_only_owner_or_admin_manage_a_key(self):
        made = self.make()
        with self.assertRaises(ops.OpError) as caught:
            ops.call("key.revoke", {"id": made["ref"]}, web("other-pm"))
        self.assertEqual("not_found", caught.exception.code)
        with self.assertRaises(ops.OpError):
            ops.call("key.list", {"owner": "pm"}, web("other-pm"))
        with self.assertRaises(ops.OpError):
            self.make("other-pm", owner="pm")
        self.assertEqual(1, len(ops.call("key.list", {"owner": "all"}, web("admin"))["items"]))
        ops.call("key.revoke", {"id": made["ref"]}, web("admin"))
        self.notices.assert_called()           # 管理员动了别人的密钥，记进对方通知
        given = self.make("admin", owner="other-pm")
        self.assertEqual("other-pm", db.get_user_key_by_id(given["id"])["owner"])

    def test_rotate_keeps_old_key_for_grace_then_it_expires(self):
        made = self.make(label="豆包", channel="doubao")
        new = ops.call("key.rotate", {"id": made["ref"]}, web("pm"))
        self.assertNotEqual(made["key"], new["key"])
        self.assertEqual(("豆包", "doubao"), (new["label"], new["channel"]))
        old = db.get_user_key_by_id(made["id"])
        self.assertEqual(new["id"], old["replaced_by"])
        self.assertEqual("expiring", user_keys.state(old))
        user_keys.authenticate(made["key"], "ingest")      # 宽限期内还能用
        later = datetime.now() + timedelta(hours=user_keys.ROTATE_GRACE.get() + 1)
        with patch.object(user_keys, "_now", return_value=later), self.assertRaises(user_keys.KeyRefused) as caught:
            user_keys.authenticate(made["key"], "ingest")
        self.assertIn("过期", str(caught.exception))

    def test_rotate_with_zero_grace_revokes_at_once(self):
        made = self.make()
        db.set_setting("user_key_rotate_grace_hours", "0")
        ops.call("key.rotate", {"id": made["ref"]}, web("pm"))
        with self.assertRaises(user_keys.KeyRefused):
            user_keys.authenticate(made["key"], "ingest")

    def test_limit_per_user(self):
        db.set_setting("user_key_max_per_user", "2")
        self.make()
        last = self.make()
        with self.assertRaises(ops.OpError) as caught:
            self.make()
        self.assertEqual("conflict", caught.exception.code)
        ops.call("key.revoke", {"id": last["ref"]}, web("pm"))
        self.make()

    def test_command_lists_and_points_to_web_for_new_keys(self):
        made = self.make(label="豆包")
        principal = ops.Principal(db.get_user("pm"), "command")
        listed = user_keys.command([], principal)
        self.assertIn(made["prefix"], listed)
        self.assertNotIn(made["key"], listed)
        self.assertIn("/app/", user_keys.command(["new"], principal))
        self.assertIn("已吊销", user_keys.command(["revoke", made["ref"]], principal))
        self.assertIsNotNone(commands.lookup("key"))

    def test_redact_hides_url_keys_in_logs(self):
        line = 'GET /feed?project=719&key=pk_abcdefgh12345678secret HTTP/1.1'
        self.assertNotIn("12345678secret", user_keys.redact(line))
        self.assertIn("pk_abcdefg", user_keys.redact(line))
        record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s "%s"', ("1.2.3.4", line), None)
        user_keys.RedactFilter().filter(record)
        self.assertNotIn("secret", record.getMessage())


class ConfigImportTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        self.entries = [{"channel": "doubao", "uploader_open_id": "pm", "key": "old-config-secret"}]
        self.enterContext(patch.object(config, "INGEST_KEYS", self.entries))

    def test_config_key_works_and_is_imported_once(self):
        self.assertEqual(1, user_keys.sync_config())
        self.assertEqual(0, user_keys.sync_config())
        credential = intake.authenticate("Bearer old-config-secret")
        self.assertEqual(("doubao", "pm"), (credential.channel, credential.uploader["open_id"]))
        row = db.get_user_key(user_keys.digest("old-config-secret"))
        self.assertEqual(("config", "ingest", 1), (row["source"], row["scopes"], row["use_count"]))
        self.assertEqual("old-conf", row["prefix"])

    def test_config_key_imported_lazily_on_first_use(self):
        intake.authenticate("Bearer old-config-secret")
        self.assertIsNotNone(db.get_user_key(user_keys.digest("old-config-secret")))

    def test_revoked_config_key_stays_revoked_and_removed_entry_is_revoked(self):
        user_keys.sync_config()
        row = db.get_user_key(user_keys.digest("old-config-secret"))
        ops.call("key.revoke", {"id": row["id"]}, web("admin"))
        user_keys.sync_config()
        with self.assertRaises(intake.IntakeError) as caught:
            intake.authenticate("Bearer old-config-secret")
        self.assertEqual(401, caught.exception.status_code)
        self.entries.append({"channel": "feishu_minutes", "uploader_open_id": "pm", "key": "second-secret"})
        user_keys.sync_config()
        self.entries.pop()
        user_keys.sync_config()
        gone = db.get_user_key(user_keys.digest("second-secret"))
        self.assertIn("INGEST_KEYS", gone["revoke_reason"])

    def test_issued_key_without_channel_uses_document_header(self):
        made = ops.call("key.create", {"scopes": ["ingest"]}, web("pm"))
        self.assertIsNone(intake.authenticate(f"Bearer {made['key']}").channel)

    def test_migration_can_be_reverted_and_reapplied(self):
        user_keys.sync_config()
        db.revert_migration("user_keys")
        self.assertNotIn("user_keys", db.applied_migrations())
        db.init_db()
        self.assertIn("user_keys", db.applied_migrations())
        user_keys.sync_config()
        self.assertEqual("pm", intake.authenticate("Bearer old-config-secret").uploader["open_id"])


class KeyWebTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        self.enterContext(patch.object(config, "INGEST_KEYS", []))
        self.enterContext(patch("background.spawn"))
        app = FastAPI()
        app.include_router(web_auth.router)
        app.include_router(web_app.router)
        app.include_router(web_admin.router)
        self.client = self.enterContext(TestClient(app, follow_redirects=False))

    def login(self, who):
        user = db.get_user(who)
        self.client.cookies.set("pm_session", web_auth.sign(
            {"open_id": who, "name": user["name"], "role": user["role"], "exp": time.time() + 60}))

    def test_member_page_creates_rotates_and_revokes(self):
        self.login("pm")
        made = self.client.post("/app/api/keys", json={"scopes": ["ingest"], "label": "豆包", "channel": "doubao"})
        self.assertEqual(200, made.status_code, made.text)
        self.assertEqual("no-store", made.headers["cache-control"])
        key = made.json()["key"]
        listed = self.client.get("/app/api/keys").json()
        self.assertEqual(["ingest"], [s["name"] for s in listed["available_scopes"] if s["name"] == "ingest"])
        self.assertNotIn(key, str(listed))
        rotated = self.client.post(f"/app/api/keys/{made.json()['id']}/rotate")
        self.assertEqual(200, rotated.status_code)
        revoked = self.client.post(f"/app/api/keys/{rotated.json()['id']}/revoke", json={"reason": ""})
        self.assertTrue(revoked.json()["changed"])

    def test_admin_lists_all_and_pm_only_own(self):
        self.login("pm")
        self.client.post("/app/api/keys", json={"scopes": ["ingest"]})
        self.login("other-pm")
        self.assertEqual([], self.client.get("/admin/api/keys").json()["items"])
        self.login("admin")
        items = self.client.get("/admin/api/keys").json()["items"]
        self.assertEqual(["pm"], [i["owner"] for i in items])
        self.assertEqual("杜莹芳", items[0]["owner_name"])
        given = self.client.post("/admin/api/keys", json={"scopes": ["ingest"], "owner": "other-pm"})
        self.assertEqual("other-pm", given.json()["owner"])

    def test_unauthenticated_requests_are_refused(self):
        self.assertIn(self.client.get("/app/api/keys").status_code, (401, 302, 303))
        self.assertEqual(401, self.client.get("/admin/api/keys").status_code)


class IngestEndpointTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        self.enterContext(patch.object(config, "INGEST_KEYS", []))
        self.enterContext(patch("background.spawn"))
        self.client = TestClient(main.app)

    def test_issued_key_posts_to_ingest_and_revoked_gets_401(self):
        made = ops.call("key.create", {"scopes": ["ingest"], "channel": "doubao"}, web("pm"))
        headers = {"Authorization": f"Bearer {made['key']}", "Content-Type": "text/markdown",
                   "X-Forwarded-For": "9.9.9.9, 10.0.0.1"}
        checked = self.client.post("/api/ingest?dry_run=1", content="---\nschema: pm-meeting/1\n---\n", headers=headers)
        self.assertNotIn(checked.status_code, (401, 403))
        self.assertEqual("9.9.9.9", db.get_user_key_by_id(made["id"])["last_used_from"])
        ops.call("key.revoke", {"id": made["ref"]}, web("pm"))
        refused = self.client.post("/api/ingest", content="x", headers=headers)
        self.assertEqual(401, refused.status_code)
        self.assertNotIn(made["key"], refused.text)
        self.assertEqual(401, self.client.post("/api/ingest", content="x").status_code)


if __name__ == "__main__":
    unittest.main()
