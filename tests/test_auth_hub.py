"""HTTP 接口、按人授权、迁移、续期与持久化的回归检查；不使用生产凭证。"""
import asyncio
import hashlib
import importlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import urllib.parse
from fastapi.testclient import TestClient

fake_config = types.ModuleType("config")
for key, value in {
    "FEISHU_APP_ID": "test-app", "FEISHU_APP_SECRET": "test-app-secret",
    "HUB_CALLBACK_URI": "https://hub.example/hub/callback", "HUB_SECRET": "state-secret",
    "HUB_ADMIN_API_KEY": "admin-test-key", "HUB_TOKEN_DB_PATH": "unused-test-db",
    "ADMIN_OPEN_IDS": {"ou_admin1", "ou_admin2"},
}.items():
    setattr(fake_config, key, value)
fake_feishu = types.ModuleType("feishu")
with patch.dict(sys.modules, {"config": fake_config, "feishu": fake_feishu}):
    import auth_hub as hub
from hub_tokens import HubTokenStore

REAL_ASYNC_CLIENT = httpx.AsyncClient



def _query(location):
    import urllib.parse
    return urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)


class HubApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(self.temp.cleanup)
        self.store = HubTokenStore(Path(self.temp.name) / "tokens.sqlite3")
        self.clients = {
            "scopes": ["offline_access"],
            "clients": [
                {"id": "chatlogger", "secret": "client-one-secret",
                 "redirect_uri": "https://client.example/auth/callback"},
                {"id": "another", "secret": "client-two-secret",
                 "redirect_uri": "https://another.example/auth/callback"},
            ],
        }
        self.addCleanup(patch.stopall)
        self.real_load_hub_config = hub.load_hub_config
        patch.dict(sys.modules, {"auth_hub": hub, "config": fake_config}).start()
        patch.object(hub, "load_hub_config", return_value=self.clients).start()
        patch.object(hub, "_token_store", self.store).start()
        patch.object(hub, "_token_locks", {}).start()
        patch.object(hub, "_auth_codes", {}).start()
        patch.object(hub, "HUB_ADMIN_API_KEY", "admin-test-key").start()
        patch.object(hub, "ADMIN_OPEN_IDS", {"ou_admin1", "ou_admin2"}).start()
        self.events = []
        self.refresh_calls = 0
        self.refresh_error = None
        self.refresh_errors = {}
        self.profile_error = False
        self.transport = httpx.MockTransport(self.upstream)
        patch.object(hub.httpx, "AsyncClient",
                     side_effect=lambda **kw: REAL_ASYNC_CLIENT(transport=self.transport, **kw)).start()
        self.app = importlib.import_module("hub_main").app
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.headers = {"Authorization": "Bearer admin-test-key"}

    async def upstream(self, request):
        if request.url.path.endswith("/user_info"):
            if self.profile_error:
                return httpx.Response(200, json={"code": 999, "data": {}})
            return httpx.Response(200, json={"code": 0, "data": {
                "open_id": "ou_admin1", "name": "Admin One",
            }})
        data = json.loads(request.content)
        self.events.append(data)
        if data["grant_type"] == "refresh_token":
            self.refresh_calls += 1
            await asyncio.sleep(0.02)
            code = self.refresh_errors.get(data["refresh_token"], self.refresh_error)
            if code == "timeout":
                raise httpx.ReadTimeout("temporary upstream timeout", request=request)
            if code:
                return httpx.Response(400, json={"code": code, "msg": "invalid"})
        suffix = str(self.refresh_calls)
        return httpx.Response(200, json={
            "code": 0, "access_token": "user-new-" + suffix,
            "refresh_token": "refresh-new-" + suffix,
            "expires_in": 7200, "refresh_token_expires_in": 604800,
        })

    def grant(self, expires_in=3600, refresh_in=604800, open_id="ou_admin1", client_id="chatlogger"):
        saved = self.store.save_grant({
            "open_id": open_id, "name": "Admin One",
            "access_token": "user-original", "refresh_token": "refresh-original-" + open_id,
            "expires_at": time.time() + expires_in,
            "refresh_expires_at": time.time() + refresh_in,
        })
        # 是否登记过该应用由各用例自行决定（client_users 是取令牌的前提）
        return saved

    def set_last_used(self, open_id, ts):
        conn = sqlite3.connect(self.store.path)
        try:
            conn.execute("UPDATE feishu_grants SET last_used_at=? WHERE open_id=?",
                         (ts, open_id))
            conn.commit()
        finally:
            conn.close()

    def post_user_token(self, body=None):
        return self.client.post("/hub/api/user-token", json=body or {}, headers=self.headers)

    def legacy_refresh(self, refresh_token, client_id="chatlogger", secret="client-one-secret"):
        return self.client.post("/hub/api/refresh", json={
            "client_id": client_id, "client_secret": secret,
            "refresh_token": refresh_token,
        })

    def feishu_token(self, open_id="ou_admin1", client_id="chatlogger",
                     secret="client-one-secret"):
        return self.client.post("/hub/api/feishu-token", json={
            "client_id": client_id, "client_secret": secret, "open_id": open_id,
        })

    def oauth_delivery(self, client_id="chatlogger"):
        """走完整回调拿一次性 auth_code，返回其值。"""
        r = self.client.get("/hub/callback", params={
            "code": "feishu-code", "state": hub._make_state(client_id, "client-state"),
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 307)
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(r.headers["Location"]).query)
        return params["auth_code"][0]

    # ── 登录会话与免登录（单点登录）──────────────────────────

    def session_cookie_of(self, response):
        """解析响应里的 hub_session Cookie：返回 (值, 属性字典)；没有时 ("", {})。"""
        for line in response.headers.get_list("set-cookie"):
            parts = [p.strip() for p in line.split(";")]
            name, _, value = parts[0].partition("=")
            if name != hub.SESSION_COOKIE:
                continue
            attrs = {}
            for part in parts[1:]:
                key, _, raw = part.partition("=")
                attrs[key.lower()] = raw.lower() if raw else True
            return value, attrs
        return "", {}

    def login_session(self, client_id="chatlogger"):
        """经飞书回调完成登录，返回下发的会话号。"""
        r = self.client.get("/hub/callback", params={
            "code": "feishu-code", "state": hub._make_state(client_id, "")},
            follow_redirects=False)
        value, _ = self.session_cookie_of(r)
        self.assertTrue(value)
        return value

    def authorize(self, client_id, session=None, **params):
        return self.client.get("/hub/authorize", params={"client_id": client_id, **params},
                               cookies={hub.SESSION_COOKIE: session} if session else None,
                               follow_redirects=False)

    def to_feishu(self, response):
        return response.headers["location"].startswith("https://open.feishu.cn")

    def set_session_expiry(self, session, expires_at):
        row = self.store.get_session(session)
        conn = sqlite3.connect(self.store.path)
        try:
            conn.execute("UPDATE hub_sessions SET expires_at=? WHERE id_hash=?",
                         (expires_at, row["id_hash"]))
            conn.commit()
        finally:
            conn.close()

    # ── 后台管理接口 ─────────────────────────────────────────

    def test_admin_authentication_is_required_and_non_ascii_key_is_rejected(self):
        self.grant()
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            r = self.client.post("/hub/api/user-token", json={}, headers=headers)
            self.assertEqual(r.status_code, 401)
            self.assertEqual(r.headers["Cache-Control"], "no-store")
            self.assertNotIn("user-original", r.text)
        with self.assertRaises(Exception) as exc:
            hub._require_admin("Bearer 非ASCII密钥")
        self.assertEqual(exc.exception.status_code, 401)
        self.assertEqual(self.refresh_calls, 0)

    def test_valid_user_token_is_returned_without_refresh_credentials(self):
        self.grant()
        r = self.post_user_token()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["user_access_token"], "user-original")
        self.assertEqual(r.json()["open_id"], "ou_admin1")
        self.assertEqual(r.json()["token_type"], "Bearer")
        self.assertFalse(r.json()["refreshed"])
        self.assertNotIn("refresh_token", r.json())
        self.assertEqual(r.headers["Cache-Control"], "no-store")
        self.assertEqual(self.refresh_calls, 0)

    def test_expired_token_is_rotated_and_persisted(self):
        original = self.grant(expires_in=-10)
        r = self.post_user_token()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["refreshed"])
        self.assertEqual(self.events[0]["refresh_token"], original["refresh_token"])
        self.assertEqual(self.store.get_grant("ou_admin1")["refresh_token"], "refresh-new-1")
        alias = self.store.find_refresh(original["refresh_token"])
        self.assertEqual(alias["open_id"], "ou_admin1")
        self.assertEqual(self.store.get_grant(alias["open_id"])["access_token"],
                         r.json()["user_access_token"])

    def test_forced_refresh_and_old_client_reuse_current_credentials(self):
        original = self.grant()
        r = self.post_user_token({"force_refresh": True})
        old_client = self.legacy_refresh(original["refresh_token"])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(old_client.status_code, 200)
        self.assertEqual(old_client.json()["access_token"], r.json()["user_access_token"])
        self.assertEqual(old_client.json()["refresh_token"], "refresh-new-1")
        self.assertEqual(self.refresh_calls, 1)

    def test_concurrent_admin_and_legacy_refresh_use_upstream_credential_once(self):
        original = self.grant(expires_in=-10)

        async def run_requests():
            async with REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=self.app),
                                         base_url="https://hub.example") as client:
                tasks = [client.post("/hub/api/user-token", json={}, headers=self.headers)
                         for _ in range(8)]
                tasks.append(client.post("/hub/api/refresh", json={
                    "client_id": "chatlogger", "client_secret": "client-one-secret",
                    "refresh_token": original["refresh_token"],
                }))
                return await asyncio.gather(*tasks)

        results = asyncio.run(run_requests())
        self.assertTrue(all(r.status_code == 200 for r in results))
        self.assertEqual({r.json()["user_access_token"] for r in results[:-1]}, {"user-new-1"})
        self.assertEqual(results[-1].json()["access_token"], "user-new-1")
        self.assertEqual(self.refresh_calls, 1)

    def test_restart_retains_tokens_and_old_refresh_alias(self):
        original = self.grant()
        r = self.post_user_token({"force_refresh": True})
        hub._token_store = HubTokenStore(self.store.path)
        hub._token_locks.clear()
        after_restart = self.legacy_refresh(original["refresh_token"])
        self.assertEqual(after_restart.status_code, 200)
        self.assertEqual(after_restart.json()["access_token"], r.json()["user_access_token"])
        self.assertEqual(self.refresh_calls, 1)

    def test_unmanaged_legacy_refresh_is_enrolled_and_repeated_old_token_is_safe(self):
        first = self.legacy_refresh("old-unmanaged-refresh")
        second = self.legacy_refresh("old-unmanaged-refresh")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()["access_token"], second.json()["access_token"])
        self.assertEqual(self.refresh_calls, 1)
        self.assertEqual(self.post_user_token().json()["user_access_token"], first.json()["access_token"])

    def test_multiple_accounts_require_selection_and_non_admin_accounts_are_hidden(self):
        self.grant()
        self.grant(open_id="ou_admin2")
        self.grant(open_id="ou_member")
        ambiguous = self.post_user_token()
        self.assertEqual(ambiguous.status_code, 409)
        self.assertEqual(ambiguous.json()["detail"]["code"], "account_required")
        accounts = self.client.post("/hub/api/user-token/accounts", headers=self.headers).json()["accounts"]
        self.assertEqual({a["open_id"] for a in accounts}, {"ou_admin1", "ou_admin2"})
        self.assertEqual(self.post_user_token({"open_id": "ou_admin2"}).status_code, 200)
        self.assertEqual(self.post_user_token({"open_id": "ou_member"}).status_code, 403)
        self.assertNotIn("refresh_token", json.dumps(accounts))

    def test_client_revocation_takes_effect_without_restart(self):
        self.grant()
        self.assertEqual(self.post_user_token().status_code, 200)
        self.clients["clients"] = [self.clients["clients"][1]]
        # client_id 不再影响取哪份令牌：校验注册并回显
        self.assertEqual(self.post_user_token({"client_id": "chatlogger"}).status_code, 404)
        self.assertEqual(self.post_user_token().status_code, 200)
        self.assertEqual(self.legacy_refresh("refresh-original-ou_admin1").status_code, 401)

    def test_missing_or_expired_authorization_returns_login_instruction(self):
        for prepare in (lambda: None,
                        lambda: (self.store.record_client("chatlogger", "ou_admin1"),
                                 self.grant(expires_in=-10, refresh_in=-10))):
            prepare()
            r = self.post_user_token()
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"]["code"], "authorization_required")
            self.assertEqual(r.json()["detail"]["authorize_url"],
                             "https://hub.example/hub/authorize?client_id=chatlogger")
        self.assertEqual(self.refresh_calls, 0)

    def test_invalid_refresh_requires_reauthorization_and_preserves_client_error_code(self):
        original = self.grant(expires_in=-10)
        self.refresh_error = 20073
        r = self.post_user_token()
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["detail"]["code"], "authorization_required")
        client = self.legacy_refresh(original["refresh_token"])
        self.assertEqual(client.status_code, 400)
        self.assertEqual(client.json()["detail"]["code"], 20073)
        self.assertEqual(self.refresh_calls, 1)

    def test_temporary_upstream_failure_does_not_destroy_refresh_credentials(self):
        original = self.grant(expires_in=-10)
        self.refresh_error = "timeout"
        r = self.post_user_token()
        self.assertEqual(r.status_code, 502)
        current = self.store.get_grant("ou_admin1")
        self.assertEqual(current["refresh_token"], original["refresh_token"])
        self.assertEqual(current["refresh_expires_at"], original["refresh_expires_at"])

    def test_oauth_delivery_is_persisted_and_wrong_client_does_not_consume_code(self):
        code = self.oauth_delivery()
        wrong = self.client.post("/hub/api/token", json={
            "client_id": "another", "client_secret": "client-two-secret", "auth_code": code,
        })
        self.assertEqual(wrong.status_code, 400)
        body = {"client_id": "chatlogger", "client_secret": "client-one-secret", "auth_code": code}
        correct = self.client.post("/hub/api/token", json=body)
        self.assertEqual(correct.status_code, 200)
        self.assertEqual(self.post_user_token().json()["user_access_token"], correct.json()["access_token"])
        self.assertEqual(self.client.post("/hub/api/token", json=body).status_code, 400)

    def test_failed_identity_does_not_register_blank_user_and_legacy_still_receives_rotated_tokens(self):
        self.profile_error = True
        r = self.client.get("/hub/callback", params={
            "code": "feishu-code", "state": hub._make_state("chatlogger", ""),
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 502)
        legacy = self.legacy_refresh("unmanaged-refresh")
        self.assertEqual(legacy.status_code, 200)
        self.assertTrue(legacy.json()["refresh_token"])
        self.assertEqual(self.store.list_accounts(), [])

    def test_disabled_api_and_strict_force_refresh(self):
        self.grant()
        self.assertEqual(self.post_user_token({"force_refresh": "false"}).status_code, 422)
        hub.HUB_ADMIN_API_KEY = ""
        self.assertEqual(self.post_user_token().status_code, 503)
        self.assertEqual(self.refresh_calls, 0)

    def test_token_values_and_admin_key_are_not_written_to_audit_log(self):
        self.grant()
        with self.assertLogs("auth_hub", level="INFO") as captured:
            self.post_user_token({"force_refresh": True})
        text = "\n".join(captured.output)
        for value in ("user-new-1", "refresh-new-1", "admin-test-key", "test-app-secret"):
            self.assertNotIn(value, text)

    @unittest.skipUnless(os.name == "posix", "Unix file permissions are validated on the deployment host")
    def test_token_file_is_private(self):
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)

    # ── 按人一份授权 + 应用登记 ──────────────────────────────

    def test_two_clients_one_person_leaves_single_grant(self):
        """同一个人先后从两个应用登录：授权只有一行，应用登记两行。"""
        for client_id, secret in (("chatlogger", "client-one-secret"),
                                  ("another", "client-two-secret")):
            code = self.oauth_delivery(client_id)
            r = self.client.post("/hub/api/token", json={
                "client_id": client_id, "client_secret": secret, "auth_code": code})
            self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.store.list_accounts()), 1)
        self.assertEqual(self.store.list_accounts()[0]["open_id"], "ou_admin1")
        self.assertIsNotNone(self.store.get_client_user("chatlogger", "ou_admin1"))
        self.assertIsNotNone(self.store.get_client_user("another", "ou_admin1"))
        self.assertIsNone(self.store.get_client_user("another", "ou_admin2"))

    def test_hub_mode_token_delivery_omits_refresh_token(self):
        """tokens: hub 的应用换 auth_code 拿不到刷新令牌；legacy 应用字段照旧。"""
        self.clients["clients"][0]["tokens"] = "hub"
        code = self.oauth_delivery("chatlogger")
        hub_resp = self.client.post("/hub/api/token", json={
            "client_id": "chatlogger", "client_secret": "client-one-secret", "auth_code": code})
        self.assertEqual(hub_resp.status_code, 200)
        body = hub_resp.json()
        self.assertIn("access_token", body)
        self.assertIn("open_id", body)
        self.assertIn("name", body)
        self.assertNotIn("refresh_token", body)
        self.assertNotIn("refresh_token_expires_in", body)
        self.assertEqual(self.store.get_grant("ou_admin1")["access_token"], body["access_token"])

        legacy_code = self.oauth_delivery("another")
        legacy_resp = self.client.post("/hub/api/token", json={
            "client_id": "another", "client_secret": "client-two-secret",
            "auth_code": legacy_code})
        self.assertEqual(legacy_resp.status_code, 200)
        legacy = legacy_resp.json()
        for key in ("access_token", "refresh_token", "expires_in",
                    "refresh_token_expires_in", "open_id", "name"):
            self.assertIn(key, legacy)

    # ── 登录会话与免登录（单点登录）──────────────────────────

    def test_feishu_login_sets_hub_session_cookie_attributes(self):
        r = self.client.get("/hub/callback", params={
            "code": "feishu-code", "state": hub._make_state("chatlogger", "")},
            follow_redirects=False)
        self.assertEqual(r.status_code, 307)
        value, attrs = self.session_cookie_of(r)
        self.assertTrue(value)
        self.assertEqual(attrs.get("path"), "/hub")
        self.assertTrue(attrs.get("httponly"))
        self.assertTrue(attrs.get("secure"))
        self.assertEqual(attrs.get("samesite"), "lax")
        self.assertEqual(attrs.get("max-age"), str(30 * 86400))

    def test_authorize_with_session_skips_feishu_for_none_client(self):
        self.clients["clients"][0]["tokens"] = "none"
        session = self.login_session("chatlogger")
        r = self.authorize("chatlogger", session, state="client-state")
        self.assertEqual(r.status_code, 307)
        self.assertTrue(r.headers["location"].startswith("https://client.example/auth/callback"))
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(r.headers["location"]).query)
        self.assertIn("auth_code", query)
        self.assertEqual(query.get("state"), ["client-state"])

    def test_authorize_with_session_skips_feishu_when_grant_usable(self):
        self.clients["clients"][0]["tokens"] = "hub"
        session = self.login_session("another")  # 经 another 登录：授权按人一份
        self.assertIsNone(self.store.get_client_user("chatlogger", "ou_admin1"))
        r = self.authorize("chatlogger", session)
        self.assertEqual(r.status_code, 307)
        self.assertTrue(r.headers["location"].startswith("https://client.example/auth/callback"))
        self.assertIsNotNone(self.store.get_client_user("chatlogger", "ou_admin1"))  # 补记应用登记

    def test_authorize_with_session_goes_to_feishu_when_grant_dead(self):
        self.clients["clients"][0]["tokens"] = "hub"
        session = self.login_session("chatlogger")
        self.grant(expires_in=-10, refresh_in=-10)  # 授权已失效
        self.assertTrue(self.to_feishu(self.authorize("chatlogger", session)))

    def test_authorize_with_session_still_goes_to_feishu_for_legacy_client(self):
        session = self.login_session("chatlogger")
        r = self.authorize("chatlogger", session)
        self.assertTrue(self.to_feishu(r))
        self.assertIn("scope=", r.headers["location"])

    def test_authorize_prompt_login_always_goes_to_feishu(self):
        self.clients["clients"][0]["tokens"] = "none"
        session = self.login_session("chatlogger")
        self.assertTrue(self.to_feishu(self.authorize("chatlogger", session, prompt="login")))

    def test_expired_revoked_or_tampered_session_is_treated_as_missing(self):
        self.clients["clients"][0]["tokens"] = "none"
        expired = self.login_session("chatlogger")
        self.set_session_expiry(expired, time.time() - 1)
        self.assertTrue(self.to_feishu(self.authorize("chatlogger", expired)))

        revoked = self.login_session("chatlogger")
        self.store.revoke_session(self.store.get_session(revoked)["id_hash"])
        self.assertTrue(self.to_feishu(self.authorize("chatlogger", revoked)))

        self.assertTrue(self.to_feishu(self.authorize("chatlogger", "tampered-session")))

    def test_session_extends_only_when_more_than_a_day_elapsed(self):
        self.clients["clients"][0]["tokens"] = "none"
        session = self.login_session("chatlogger")
        r = self.authorize("chatlogger", session)  # 刚登录、剩余寿命还是满的：不推后
        self.assertEqual(r.headers.get_list("set-cookie"), [])

        self.set_session_expiry(session, time.time() + 25 * 86400)
        r = self.authorize("chatlogger", session)  # 只剩 25 天：顺延并重发 Cookie
        value, attrs = self.session_cookie_of(r)
        self.assertEqual(value, session)
        self.assertEqual(attrs.get("max-age"), str(30 * 86400))
        self.assertGreater(self.store.get_session(session)["expires_at"], time.time() + 29 * 86400)

    def test_none_client_login_confirms_identity_only(self):
        """tokens: none：不申请 scopes、不写 feishu_grants、换码只给身份。"""
        self.clients["clients"][0]["tokens"] = "none"
        r = self.authorize("chatlogger")
        self.assertTrue(self.to_feishu(r))
        self.assertNotIn("scope=", r.headers["location"])

        code = self.oauth_delivery("chatlogger")
        self.assertIsNone(self.store.get_grant("ou_admin1"))
        self.assertIsNotNone(self.store.get_client_user("chatlogger", "ou_admin1"))
        resp = self.client.post("/hub/api/token", json={
            "client_id": "chatlogger", "client_secret": "client-one-secret", "auth_code": code})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"open_id": "ou_admin1", "name": "Admin One"})

    # ── /hub/logout ──────────────────────────────────────────

    def test_hub_logout_revokes_session_clears_cookie_and_redirects(self):
        self.clients["clients"][0]["logout_uri"] = "https://client.example/logged-out"
        session = self.login_session("chatlogger")
        r = self.client.get("/hub/logout", params={"client_id": "chatlogger"},
                            cookies={hub.SESSION_COOKIE: session}, follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers["location"], "https://client.example/logged-out")
        value, attrs = self.session_cookie_of(r)
        self.assertEqual(value, "")
        self.assertIsNone(self.store.get_session(session))

    def test_hub_logout_without_registered_uri_shows_page(self):
        session = self.login_session("chatlogger")
        for client_id in ("chatlogger", "stranger", ""):
            r = self.client.get("/hub/logout", params={"client_id": client_id},
                                cookies={hub.SESSION_COOKIE: session})
            self.assertEqual(r.status_code, 200)
            self.assertIn("已退出", r.text)
            self.assertNotIn("location", r.headers)

    # ── /hub/api/feishu-token ────────────────────────────────

    def test_feishu_token_requires_client_registration_of_user(self):
        """没在这个应用登录过的人 403；旧方式应用调 403。"""
        self.clients["clients"][0]["tokens"] = "hub"
        self.grant()
        self.store.record_client("another", "ou_admin1")  # 只登记过 another
        self.assertEqual(self.feishu_token().status_code, 403)  # chatlogger 未登记
        # 旧方式（legacy）的应用即使登记过也不能调新接口
        self.assertEqual(self.feishu_token(client_id="another", secret="client-two-secret").status_code, 403)
        self.store.record_client("chatlogger", "ou_admin1")
        r = self.feishu_token()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["access_token"], "user-original")
        self.assertNotIn("refresh_token", r.json())

    def test_feishu_token_refreshes_near_expiry_once_under_concurrency(self):
        """访问令牌快过期时先刷新再返回；并发请求只刷新一次。"""
        self.clients["clients"][0]["tokens"] = "hub"
        self.store.record_client("chatlogger", "ou_admin1")
        original = self.grant(expires_in=60)  # 低于 300 秒余量

        async def run_requests():
            async with REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=self.app),
                                         base_url="https://hub.example") as client:
                return await asyncio.gather(*[
                    client.post("/hub/api/feishu-token", json={
                        "client_id": "chatlogger", "client_secret": "client-one-secret",
                        "open_id": "ou_admin1"}) for _ in range(2)])

        results = asyncio.run(run_requests())
        self.assertTrue(all(r.status_code == 200 for r in results))
        self.assertEqual({r.json()["access_token"] for r in results}, {"user-new-1"})
        self.assertNotIn("refresh_token", results[0].json())
        self.assertEqual(self.refresh_calls, 1)
        self.assertEqual(self.events[0]["refresh_token"], original["refresh_token"])

    def test_feishu_token_returns_409_with_authorize_url_when_refresh_dead(self):
        self.clients["clients"][0]["tokens"] = "hub"
        self.store.record_client("chatlogger", "ou_admin1")
        self.grant(expires_in=-10)
        self.refresh_error = 20073
        r = self.feishu_token()
        self.assertEqual(r.status_code, 409)
        detail = r.json()["detail"]
        self.assertEqual(detail["code"], "authorization_required")
        self.assertEqual(detail["authorize_url"],
                         "https://hub.example/hub/authorize?client_id=chatlogger")
        self.assertEqual(self.store.get_grant("ou_admin1")["refresh_expires_at"], 0)

    # ── 旧库迁移 ─────────────────────────────────────────────

    def _legacy_db(self, path):
        """造一个旧版（按 client+open_id 存）的库：两个应用、三个人、过期混合。"""
        now = time.time()
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE user_tokens (
                client_id TEXT NOT NULL, open_id TEXT NOT NULL, name TEXT NOT NULL,
                access_token TEXT NOT NULL, refresh_token TEXT NOT NULL,
                expires_at REAL NOT NULL, refresh_expires_at REAL NOT NULL,
                updated_at REAL NOT NULL, PRIMARY KEY (client_id, open_id));
            CREATE TABLE refresh_aliases (
                client_id TEXT NOT NULL, token_hash TEXT NOT NULL, open_id TEXT NOT NULL,
                expires_at REAL NOT NULL, PRIMARY KEY (client_id, token_hash));
        """)
        rows = [
            ("chatlogger", "ou_a", "A", "at-a1", "rt-a1", now - 8000, now + 100, now - 7200),
            ("another", "ou_a", "A", "at-a2", "rt-a2", now + 3600, now + 1000, now - 7000),
            ("chatlogger", "ou_b", "B", "at-b1", "rt-b1", now - 9000, now - 50, now - 8600),
            ("chatlogger", "ou_c", "C", "at-c2", "rt-c2", now - 6000, now + 300, now - 6000),
            ("another", "ou_c", "C", "at-c1", "rt-c1", now - 5000, now + 500, now - 5000),
        ]
        conn.executemany("INSERT INTO user_tokens VALUES (?,?,?,?,?,?,?,?)", rows)
        conn.execute("INSERT INTO refresh_aliases VALUES (?,?,?,?)",
                     ("chatlogger", hashlib.sha256(b"legacy-alias-token").hexdigest(),
                      "ou_a", now + 400))
        conn.commit()
        conn.close()

    def test_migration_from_legacy_store_is_complete_and_idempotent(self):
        path = Path(self.temp.name) / "legacy.sqlite3"
        self._legacy_db(path)
        store = HubTokenStore(path)

        # 每人取刷新令牌最晚过期的一行
        self.assertEqual(store.get_grant("ou_a")["refresh_token"], "rt-a2")
        self.assertEqual(store.get_grant("ou_c")["refresh_token"], "rt-c1")
        self.assertEqual(store.get_grant("ou_b")["refresh_token"], "rt-b1")
        self.assertEqual(len(store.list_accounts()), 3)
        # 每个 (client_id, open_id) 一行登记
        for client_id, open_id in (("chatlogger", "ou_a"), ("another", "ou_a"),
                                   ("chatlogger", "ou_b"), ("chatlogger", "ou_c"),
                                   ("another", "ou_c")):
            self.assertIsNotNone(store.get_client_user(client_id, open_id))
        # 别名：旧 refresh_aliases 带过来；旧 user_tokens 的当前刷新令牌也认得
        self.assertEqual(store.find_refresh("legacy-alias-token")["open_id"], "ou_a")
        for token, open_id in (("rt-a1", "ou_a"), ("rt-a2", "ou_a"),
                               ("rt-c1", "ou_c"), ("rt-c2", "ou_c")):
            self.assertEqual(store.find_refresh(token)["open_id"], open_id)
        # 过期的别名不再返回（ou_b 的刷新令牌已过期）
        self.assertIsNone(store.find_refresh("rt-b1"))
        # 旧表保留不删
        conn = sqlite3.connect(path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM user_tokens").fetchone()[0], 5)
        finally:
            conn.close()

        # 重复执行不变
        store2 = HubTokenStore(path)
        self.assertEqual(store2.get_grant("ou_a")["refresh_token"], "rt-a2")
        self.assertEqual(len(store2.list_accounts()), 3)
        self.assertEqual(store2.find_refresh("rt-a2")["open_id"], "ou_a")

    def test_legacy_client_refresh_via_migrated_alias_gets_person_token(self):
        """迁移后旧应用拿旧刷新令牌换到这个人当前的令牌；
        再拿轮换前的令牌调一次，仍返回当前令牌、不向飞书重复提交（现有语义）。"""
        path = Path(self.temp.name) / "legacy2.sqlite3"
        self._legacy_db(path)
        hub._token_store = HubTokenStore(path)
        self.addCleanup(patch.object(hub, "_token_store", self.store).start)
        hub._token_locks.clear()
        r = self.legacy_refresh("rt-a2", client_id="another", secret="client-two-secret")
        self.assertEqual(r.status_code, 200)
        current = hub._token_store.get_grant("ou_a")
        self.assertEqual(r.json()["refresh_token"], current["refresh_token"])
        self.assertEqual(r.json()["access_token"], current["access_token"])
        first_token = current["refresh_token"]

        # 轮换前的令牌再来：返回当前令牌，不再向飞书提交
        again = self.legacy_refresh("rt-a2", client_id="another", secret="client-two-secret")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["refresh_token"], first_token)
        self.assertEqual(hub._token_store.get_grant("ou_a")["refresh_token"], first_token)

    # ── 后台定时续期 ─────────────────────────────────────────

    def test_keep_alive_refreshes_only_recently_used_near_expiry(self):
        now = time.time()
        self.grant(refresh_in=7200, open_id="ou_admin1")            # 最近用过、2 小时内到期 → 续
        self.grant(refresh_in=7200, open_id="ou_admin2")            # 40 天没用过 → 不续
        self.grant(refresh_in=30 * 86400, open_id="ou_member")     # 30 天后才到期 → 不续
        self.set_last_used("ou_admin1", now - 86400)
        self.set_last_used("ou_admin2", now - 40 * 86400)
        self.set_last_used("ou_member", now - 86400)
        self.refresh_errors["refresh-original-ou_admin2"] = 20073   # 即便误续也不会到飞书

        result = asyncio.run(hub.keep_alive(now=now, cfg=self.clients))
        self.assertEqual(result, {"checked": 1, "refreshed": 1, "failed": 0})
        self.assertEqual(self.events[0]["refresh_token"], "refresh-original-ou_admin1")
        self.assertEqual(self.store.get_grant("ou_admin1")["refresh_token"], "refresh-new-1")

    def test_keep_alive_marks_grant_dead_on_20073_and_failure_is_isolated(self):
        now = time.time()
        self.grant(refresh_in=7200, open_id="ou_admin1")
        self.grant(refresh_in=7200, open_id="ou_admin2")
        self.set_last_used("ou_admin1", now - 86400)
        self.set_last_used("ou_admin2", now - 86400)
        self.refresh_errors["refresh-original-ou_admin2"] = 20073

        result = asyncio.run(hub.keep_alive(now=now, cfg=self.clients))
        self.assertEqual(result, {"checked": 2, "refreshed": 1, "failed": 1})
        self.assertEqual(self.store.get_grant("ou_admin1")["refresh_token"], "refresh-new-1")
        self.assertEqual(self.store.get_grant("ou_admin2")["refresh_expires_at"], 0)

    def test_keep_alive_accepts_injected_refresh_function(self):
        """注入假的刷新函数：不碰飞书也能跑完整轮。"""
        now = time.time()
        self.grant(refresh_in=7200, open_id="ou_admin1")
        self.set_last_used("ou_admin1", now - 86400)
        calls = []

        async def fake_refresh(open_id, force_refresh=False, **kwargs):
            calls.append(open_id)

        result = asyncio.run(hub.keep_alive(now=now, cfg=self.clients, refresh=fake_refresh))
        self.assertEqual(result, {"checked": 1, "refreshed": 1, "failed": 0})
        self.assertEqual(calls, ["ou_admin1"])
        self.assertEqual(self.refresh_calls, 0)

    # ── 配置校验 ─────────────────────────────────────────────

    def test_keepalive_settings_validation_and_defaults(self):
        self.assertEqual(hub.keepalive_settings({}),
                         {"days": 30, "margin_hours": 48, "interval_seconds": 3600})
        self.assertEqual(hub.keepalive_settings(
            {"feishu_keepalive": {"days": 7, "margin_hours": 24, "interval_seconds": 600}}),
            {"days": 7, "margin_hours": 24, "interval_seconds": 600})
        for bad in ({"days": 0}, {"margin_hours": -1}, {"interval_seconds": "x"},
                    {"days": True}):
            with self.assertRaises(ValueError):
                hub.keepalive_settings({"feishu_keepalive": bad})
        with self.assertRaises(ValueError):
            hub.keepalive_settings({"feishu_keepalive": []})

    def test_load_hub_config_rejects_bad_tokens_field(self):
        cfg_file = Path(self.temp.name) / "hub_config.json"
        for tokens in ("wrong", 1, None):
            cfg_file.write_text(json.dumps({
                "scopes": ["offline_access"],
                "clients": [{"id": "chatlogger", "secret": "s",
                             "redirect_uri": "https://x/cb", "tokens": tokens}],
            }), encoding="utf-8")
            with patch.object(hub, "_HUB_CONFIG_FILE", cfg_file):
                with self.assertRaises(Exception) as exc:
                    self.real_load_hub_config()
                self.assertEqual(exc.exception.status_code, 500)

    def test_load_hub_config_accepts_hub_none_legacy_and_sso(self):
        cfg_file = Path(self.temp.name) / "hub_config.json"
        cfg_file.write_text(json.dumps({
            "scopes": ["offline_access"],
            "clients": [
                {"id": "chatlogger", "secret": "s", "redirect_uri": "https://x/cb",
                 "tokens": "hub"},
                {"id": "pm-web", "secret": "s", "redirect_uri": "https://x/cb2",
                 "tokens": "none"},
                {"id": "another", "secret": "s", "redirect_uri": "https://y/cb"},
            ],
            "feishu_keepalive": {"days": 7, "margin_hours": 24, "interval_seconds": 600},
            "sso": {"login_days": 60},
        }), encoding="utf-8")
        with patch.object(hub, "_HUB_CONFIG_FILE", cfg_file):
            cfg = self.real_load_hub_config()
        self.assertEqual(cfg["clients"][0]["tokens"], "hub")
        self.assertEqual(cfg["clients"][1]["tokens"], "none")
        self.assertEqual(hub.keepalive_settings(cfg)["interval_seconds"], 600)
        self.assertEqual(hub.sso_settings(cfg)["login_days"], 60)

    def test_sso_settings_validation_and_defaults(self):
        self.assertEqual(hub.sso_settings({}), {"login_days": 30})
        self.assertEqual(hub.sso_settings({"sso": {"login_days": 7}}), {"login_days": 7})
        for bad in ({"login_days": 0}, {"login_days": 366}, {"login_days": "x"},
                    {"login_days": True}):
            with self.assertRaises(ValueError):
                hub.sso_settings({"sso": bad})
        with self.assertRaises(ValueError):
            hub.sso_settings({"sso": []})

    def test_load_hub_config_rejects_bad_sso_section(self):
        cfg_file = Path(self.temp.name) / "hub_config.json"
        for sso in ({"login_days": 0}, {"login_days": "x"}, []):
            cfg_file.write_text(json.dumps({
                "scopes": ["offline_access"],
                "clients": [{"id": "chatlogger", "secret": "s",
                             "redirect_uri": "https://x/cb"}],
                "sso": sso,
            }), encoding="utf-8")
            with patch.object(hub, "_HUB_CONFIG_FILE", cfg_file):
                with self.assertRaises(Exception) as exc:
                    self.real_load_hub_config()
                self.assertEqual(exc.exception.status_code, 500)

    # ── 单点登录：并发不串号、静默登录、退出（审查时补） ─────────────

    def _add_pm_web(self):
        self.clients["clients"].append({"id": "pm-web", "secret": "pm-web-secret", "tokens": "none",
                                        "redirect_uri": "https://pm.example/app/hub-callback",
                                        "logout_uri": "https://pm.example/app/login?out=1"})

    def session_for(self, open_id, name):
        sid, _ = self.store.create_session(open_id, name, 30)
        return sid

    def test_sso_concurrent_authorize_never_mixes_people(self):
        self._add_pm_web()
        """Many browsers at once, each with its own Hub session: every code belongs to its own browser."""
        people = [(f"ou_p{i}", f"P{i}") for i in range(12)]
        sids = {open_id: self.session_for(open_id, name) for open_id, name in people}

        async def one(open_id):
            async with REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=self.app),
                                         base_url="https://hub.example",
                                         cookies={"hub_session": sids[open_id]}) as c:
                r = await c.get("/hub/authorize", params={"client_id": "pm-web", "state": open_id})
                return open_id, r

        async def all_at_once():
            return await asyncio.gather(*[one(o) for o, _ in people for _ in range(3)])

        for open_id, r in asyncio.run(all_at_once()):
            self.assertEqual(r.status_code, 307, r.text)
            params = _query(r.headers["location"])
            self.assertEqual(params["state"][0], open_id)
            self.assertEqual(hub._auth_codes[params["auth_code"][0]]["open_id"], open_id)
    def test_sso_prompt_none_without_session_returns_login_required(self):
        self._add_pm_web()
        r = self.client.get("/hub/authorize", params={"client_id": "pm-web", "state": "st", "prompt": "none"},
                            follow_redirects=False)
        self.assertEqual(r.status_code, 307)
        self.assertTrue(r.headers["location"].startswith("https://pm.example/app/hub-callback?"))
        self.assertEqual(_query(r.headers["location"]), {"error": ["login_required"], "state": ["st"]})
        self.assertEqual(self.events, [])                       # never went to Feishu
    def test_sso_session_rules_by_client_kind(self):
        self._add_pm_web()
        self.client.cookies.set("hub_session", self.session_for("ou_admin1", "Admin One"), path="/hub")
        ok = self.client.get("/hub/authorize", params={"client_id": "pm-web", "prompt": "none"}, follow_redirects=False)
        self.assertIn("auth_code", _query(ok.headers["location"]))
        # identity-only app: code gives identity only
        code = _query(ok.headers["location"])["auth_code"][0]
        r = self.client.post("/hub/api/token", json={"client_id": "pm-web", "client_secret": "pm-web-secret",
                                                    "auth_code": code})
        self.assertEqual(r.json(), {"open_id": "ou_admin1", "name": "Admin One"})
        # legacy app: still to Feishu even with a session
        legacy = self.client.get("/hub/authorize", params={"client_id": "another"}, follow_redirects=False)
        self.assertIn("open.feishu.cn", legacy.headers["location"])
        # hub app without a live Feishu grant: to Feishu
        self.clients["clients"][0]["tokens"] = "hub"
        nogrant = self.client.get("/hub/authorize", params={"client_id": "chatlogger"}, follow_redirects=False)
        self.assertIn("open.feishu.cn", nogrant.headers["location"])
        # ... and with a live grant: silent
        self.grant()
        silent = self.client.get("/hub/authorize", params={"client_id": "chatlogger"}, follow_redirects=False)
        self.assertIn("auth_code", _query(silent.headers["location"]))
        self.assertIsNotNone(self.store.get_client_user("chatlogger", "ou_admin1"))
        # prompt=login always to Feishu
        forced = self.client.get("/hub/authorize", params={"client_id": "pm-web", "prompt": "login"},
                                 follow_redirects=False)
        self.assertIn("open.feishu.cn", forced.headers["location"])
    def test_sso_logout_revokes_and_does_not_open_redirect(self):
        self._add_pm_web()
        sid = self.session_for("ou_admin1", "A")
        self.client.cookies.set("hub_session", sid, path="/hub")
        out = self.client.get("/hub/logout", params={"client_id": "pm-web"}, follow_redirects=False)
        self.assertEqual(out.headers["location"], "https://pm.example/app/login?out=1")
        self.assertIsNone(self.store.get_session(sid))
        self.client.cookies.set("hub_session", sid, path="/hub")       # replaying the old cookie
        again = self.client.get("/hub/authorize", params={"client_id": "pm-web", "prompt": "none"},
                                follow_redirects=False)
        self.assertEqual(_query(again.headers["location"])["error"], ["login_required"])
        evil = self.client.get("/hub/logout", params={"client_id": "https://evil.example"}, follow_redirects=False)
        self.assertEqual(evil.status_code, 200)
    def test_sso_feishu_login_sets_cookie_with_safe_attributes(self):
        self._add_pm_web()
        r = self.client.get("/hub/callback", params={"code": "c", "state": hub._make_state("pm-web", "s")},
                            follow_redirects=False)
        cookie = r.headers["set-cookie"].lower()
        for part in ("hub_session=", "httponly", "secure", "samesite=lax", "path=/hub", "max-age=2592000"):
            self.assertIn(part, cookie)
        self.assertNotIn("domain=", cookie)
        self.assertIsNone(self.store.get_grant("ou_admin1"))          # identity-only login keeps no Feishu grant


if __name__ == "__main__":
    unittest.main()
