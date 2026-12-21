"""key_check.py：给别的服务核对个人密钥（服务凭证、用途授权、飞书身份、来源记录）。"""
import sqlite3
import time
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support import db, setup_world

import accounts  # noqa: E402
import config  # noqa: E402
import key_check  # noqa: E402
import ops  # noqa: E402
import user_keys  # noqa: E402
import web_auth  # noqa: E402

SECRET = "svc-chatlog-secret-0123456789abcdef"
CLIENTS = [{"service": "chatlog-mcp", "secret": SECRET}]
NEUTRAL = "u_0123456789abcdef"
BOUND_OPEN_ID = "ou_bound001"


def web(who):
    return ops.Principal(db.get_user(who), "web")


class KeyCheckTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        self.enterContext(patch.object(config, "INGEST_KEYS", []))
        self.enterContext(patch("background.spawn"))
        self.enterContext(patch.object(config, "KEY_CHECK_CLIENTS", CLIENTS))
        app = FastAPI()
        app.include_router(key_check.router)
        self.client = self.enterContext(TestClient(app))
        self.headers = {"Authorization": f"Bearer {SECRET}"}

    def post(self, body, headers=None):
        return self.client.post("/api/keys/check", json=body, headers=headers or self.headers)

    def make(self, who="pm", scopes=("chatlog.read",), **extra):
        return ops.call("key.create", {"scopes": list(scopes), **extra}, web(who))

    def test_bad_service_secret_gets_401_and_wrong_scope_403(self):
        self.assertEqual(401, self.post({"key": "pk_x", "scope": "chatlog.read"},
                                         headers={"Authorization": "Bearer wrong"}).status_code)
        self.assertEqual(401, self.client.post("/api/keys/check", json={"key": "pk_x"}).status_code)
        self.assertEqual(403, self.post({"key": "pk_x", "scope": "ingest"}).status_code)
        self.assertEqual(403, self.post({"key": "pk_x", "scope": "mcp.read"}).status_code)
        self.assertEqual(400, self.client.post("/api/keys/check", content=b"not json", headers=self.headers).status_code)

    def test_ok_returns_feishu_identity_prefix_and_records_use(self):
        made = self.make()
        row = db.get_user_key_by_id(made["id"])
        self.assertEqual(0, row["use_count"])
        with patch.object(user_keys, "_now") as now:
            from datetime import datetime
            now.return_value = datetime(2026, 12, 21, 12, 0, 0)
            response = self.post({"key": made["key"], "scope": "chatlog.read", "source": "198.51.100.7"})
        self.assertEqual(200, response.status_code)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual("pm", body["open_id"])          # 老账号的编号就是飞书 open_id
        self.assertEqual("pm", body["account"])
        self.assertEqual("杜莹芳", body["name"])
        self.assertEqual(made["prefix"] + "…", body["key"])
        self.assertEqual(["chatlog.read"], body["scopes"])
        self.assertNotIn(made["key"], response.text)
        row = db.get_user_key_by_id(made["id"])
        self.assertEqual(1, row["use_count"])
        self.assertEqual("chatlog.read", row["last_used_scope"])
        self.assertEqual("198.51.100.7", row["last_used_from"])

    def test_revoked_expired_and_wrong_scope_refuse_with_reason(self):
        from datetime import datetime, timedelta
        revoked = self.make(label="被吊销")
        ops.call("key.revoke", {"id": revoked["ref"]}, web("pm"))
        body = self.post({"key": revoked["key"], "scope": "chatlog.read"}).json()
        self.assertFalse(body["ok"])
        self.assertIn("吊销", body["reason"])

        only_ingest = self.make(scopes=("ingest",), label="投递")
        body = self.post({"key": only_ingest["key"], "scope": "chatlog.read"}).json()
        self.assertFalse(body["ok"])
        self.assertIn("没有开通", body["reason"])

        db.set_setting("user_key_expire_days", "1")
        expired = self.make(label="过期")
        with patch.object(user_keys, "_now", return_value=datetime.now() + timedelta(days=2)):
            body = self.post({"key": expired["key"], "scope": "chatlog.read"}).json()
        self.assertFalse(body["ok"])
        self.assertIn("过期", body["reason"])

        wrong = self.make(label="别的")
        body = self.post({"key": wrong["key"] + "x", "scope": "chatlog.read"}).json()
        self.assertFalse(body["ok"])
        self.assertIn("无效", body["reason"])

        db.update_user("pm", status="inactive")
        body = self.post({"key": wrong["key"], "scope": "chatlog.read"}).json()
        self.assertFalse(body["ok"])
        self.assertIn("active", body["reason"])

    def test_unbound_account_refused_and_neutral_bound_returns_open_id(self):
        """中性账号绑定了飞书：返回的是飞书 open_id，不是 u_…。解绑后核对拒绝。"""
        db.upsert_user(NEUTRAL, name="中性账号", role="member", project="719", status="active")
        db.add_identity(accounts.FEISHU, BOUND_OPEN_ID, NEUTRAL)
        made = self.make(NEUTRAL)
        body = self.post({"key": made["key"], "scope": "chatlog.read"}).json()
        self.assertTrue(body["ok"])
        self.assertEqual(BOUND_OPEN_ID, body["open_id"])
        self.assertEqual(NEUTRAL, body["account"])

        raw = sqlite3.connect(db.DB_PATH)
        raw.execute("DELETE FROM user_identities WHERE open_id=?", (NEUTRAL,))
        raw.commit()
        raw.close()
        body = self.post({"key": made["key"], "scope": "chatlog.read"}).json()
        self.assertFalse(body["ok"], "解绑飞书后应拒绝：" + str(body))
        self.assertIn("飞书", body["reason"])

    def test_wrong_service_scope_shape_is_403(self):
        made = self.make()
        response = self.post({"key": made["key"], "scope": "mcp.read"})
        self.assertEqual(403, response.status_code)

    def test_sending_to_web_scopes_without_clients(self):
        with patch.object(config, "KEY_CHECK_CLIENTS", []):
            listed = user_keys.scopes_for(db.get_user("pm"))
            self.assertNotIn("chatlog.read", [s.name for s in listed])
        listed = user_keys.scopes_for(db.get_user("pm"))
        self.assertIn("chatlog.read", [s.name for s in listed])


class ScopeVisibilityTests(unittest.TestCase):
    """KEY_CHECK_CLIENTS 没配时网页上没有「聊天记录只读」用途；配了才有。"""

    def setUp(self):
        setup_world(self)

    def login_client(self):
        app = FastAPI()
        app.include_router(web_auth.router)
        import web_app
        app.include_router(web_app.router)
        return TestClient(app)

    def login(self, client, who):
        user = db.get_user(who)
        client.cookies.set("pm_session", web_auth.sign(
            {"open_id": who, "name": user["name"], "role": user["role"], "exp": time.time() + 60}))

    def test_scope_shown_only_when_service_registered(self):
        client = self.login_client()
        self.login(client, "pm")
        with patch.object(config, "KEY_CHECK_CLIENTS", []):
            self.enterContext(patch.object(config, "INGEST_KEYS", []))
            listed = client.get("/app/api/keys").json()
            names = [s["name"] for s in listed["available_scopes"]]
            self.assertNotIn("chatlog.read", names)
        with patch.object(config, "KEY_CHECK_CLIENTS", CLIENTS), patch.object(config, "INGEST_KEYS", []):
            created = client.post("/app/api/keys", json={"scopes": ["chatlog.read"], "label": "Codex"})
            self.assertEqual(200, created.status_code, created.text)
            self.assertIn("chatlog.read", [s["name"] for s in client.get("/app/api/keys").json()["available_scopes"]])


if __name__ == "__main__":
    unittest.main()
