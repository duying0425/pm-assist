"""OAuth 2.1 授权服务器：经 hub_main 的真实应用走完整流程，外部请求全部用假服务代替。"""
import asyncio
import base64
import hashlib
import json
import logging
import re
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import jwt
from fastapi.testclient import TestClient

fake_config = types.ModuleType("config")
for key, value in {
    "FEISHU_APP_ID": "test-app", "FEISHU_APP_SECRET": "test-app-secret",
    "HUB_CALLBACK_URI": "https://hub.example/hub/callback",
    "HUB_SECRET": "state-secret",
    "HUB_TOKEN_DB_PATH": "", "ADMIN_OPEN_IDS": {"ou_admin1"},
    "HUB_OAUTH_KEY_DIR": "", "HUB_OAUTH_DB_PATH": "",
}.items():
    setattr(fake_config, key, value)
with patch.dict(sys.modules, {"config": fake_config, "feishu": types.ModuleType("feishu")}):
    import auth_hub
    import hub_oauth
    import hub_oauth_clients as clients
    import hub_oauth_keys
    import hub_oauth_settings
    import hub_oauth_store
    with patch.object(auth_hub, "load_hub_config"), patch.object(auth_hub, "token_store"):
        import hub_main

REAL_ASYNC_CLIENT = httpx.AsyncClient
ISSUER = "https://hub.example/hub"
RESOURCE = "https://chatlog.example.com/mcp"
VERIFIER = "v" * 43
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()

# 2026-12-15 从这两个地址取到的原文（只留用得到的字段）
CLAUDE = "https://claude.ai/oauth/mcp-oauth-client-metadata"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
CLAUDE_CODE = "https://claude.ai/oauth/claude-code-client-metadata"
DOCUMENTS = {
    CLAUDE: {"client_id": CLAUDE, "client_name": "Claude", "redirect_uris": [CLAUDE_CALLBACK],
             "token_endpoint_auth_method": "none"},
    CLAUDE_CODE: {"client_id": CLAUDE_CODE, "client_name": "Claude Code",
                  "redirect_uris": ["http://localhost/callback", "http://127.0.0.1/callback"],
                  "token_endpoint_auth_method": "none"},
}


def resource(url=RESOURCE, scopes=("chatlog:read",), allowed=()):
    return {"resource": url, "name": f"资源 {url}", "scopes": {s: f"说明 {s}" for s in scopes},
            "allowed_open_ids": list(allowed)}


def oauth_section(**overrides):
    return {"issuer": ISSUER, "resources": [resource()], **overrides}


def query_of(response):
    return {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}


class HubOAuthTestCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "oauth.sqlite3"
        patch.object(fake_config, "HUB_OAUTH_DB_PATH", str(self.db)).start()
        patch.object(fake_config, "HUB_OAUTH_KEY_DIR", str(Path(temp.name) / "keys")).start()
        hub_oauth.store.cache_clear()
        self.addCleanup(hub_oauth.store.cache_clear)
        clients._documents.clear()
        patch.object(hub_oauth, "_dcr_per_ip", clients.RateLimiter(20)).start()
        patch.object(hub_oauth, "_dcr_total", clients.RateLimiter(200)).start()

        self.config = {"scopes": ["im:message"], "oauth": oauth_section(), "clients": [
            {"id": "chatlogger", "secret": "s1", "redirect_uri": "https://sibling.example/cb"}]}
        patch.object(auth_hub, "load_hub_config", lambda: self.config).start()
        # 兄弟应用的飞书回调会把授权写入 Hub 的令牌库；本套件只测 OAuth 流程，
        # 用假 store 隔开（HUB_TOKEN_DB_PATH 为空，真实现会去写当前目录）。
        patch.object(auth_hub, "_token_store", types.SimpleNamespace(
            get_grant=lambda open_id: None,
            save_grant=lambda grant, previous_refresh_token="": grant,
            record_client=lambda client_id, open_id: None,
            create_session=lambda open_id, name, days: ("session-id", {
                "id_hash": "hash", "open_id": open_id, "name": name,
                "created_at": 0, "last_seen_at": 0, "expires_at": days * 86400, "revoked_at": None}),
        )).start()

        self.user = {"open_id": "ou_admin1", "name": "张三"}
        self.documents = {url: httpx.Response(200, json=doc) for url, doc in DOCUMENTS.items()}
        self.fetched = []
        # 假 DNS：没写的主机都解析到公网地址；值为异常时解析失败
        self.dns = {"localhost": ["127.0.0.1", "::1"]}

        async def resolve(host):
            found = self.dns.get(host, ["93.184.216.34"])
            if isinstance(found, Exception):
                raise found
            return found
        patch.object(clients, "_addresses", resolve).start()
        patch.object(httpx, "AsyncClient", lambda **kw: REAL_ASYNC_CLIENT(
            **{**kw, "transport": httpx.MockTransport(self.upstream)})).start()

        self.forbid_blocking_the_event_loop()
        self.http = TestClient(hub_main.app, base_url="https://hub.example", follow_redirects=False)
        self.addCleanup(self.http.close)

    def forbid_blocking_the_event_loop(self):
        """任何用例里，只要在事件循环线程读写数据库就失败。"""
        connect = hub_oauth_store.HubOAuthStore._connect

        def checked(store):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return connect(store)
            raise AssertionError("在事件循环里访问了数据库")
        patch.object(hub_oauth_store.HubOAuthStore, "_connect", checked).start()

    async def upstream(self, request):
        url = str(request.url)
        if request.url.host == "open.feishu.cn":
            if url.endswith("/user_info"):
                return httpx.Response(200, json={"code": 0, "data": self.user})
            return httpx.Response(200, json={
                "code": 0, "access_token": "feishu-access", "refresh_token": "feishu-refresh",
                "expires_in": 7200, "refresh_token_expires_in": 604800})
        self.fetched.append(url)
        result = self.documents.get(url, httpx.Response(404))
        if isinstance(result, Exception):
            raise result
        return result

    # ── 流程的各步 ──

    def authorize(self, **overrides):
        """值为 None 的参数不发送。"""
        params = {"response_type": "code", "client_id": CLAUDE, "redirect_uri": CLAUDE_CALLBACK,
                  "code_challenge": CHALLENGE, "code_challenge_method": "S256",
                  "state": "client-state", "resource": RESOURCE, **overrides}
        return self.http.get("/hub/oauth/authorize",
                             params={k: v for k, v in params.items() if v is not None})

    def login(self, started=None, **callback):
        """从飞书登录回来；started 是 authorize 的响应。"""
        started = started or self.authorize()
        self.assertEqual(started.status_code, 303, started.text)
        state = query_of(started)["state"]
        return self.http.get("/hub/callback", params={"code": "feishu-code", "state": state, **callback})

    @staticmethod
    def form_of(page):
        return dict(re.findall(r'name="(request_id|csrf)" value="([^"]+)"', page.text))

    def decide(self, page, action="approve", **overrides):
        return self.http.post("/hub/oauth/consent",
                              data={**self.form_of(page), "action": action, **overrides})

    def code(self, **authorize):
        done = self.decide(self.login(self.authorize(**authorize)))
        self.assertEqual(done.status_code, 303, done.text)
        return query_of(done)["code"]

    def exchange(self, code, headers=None, **overrides):
        data = {"grant_type": "authorization_code", "code": code, "client_id": CLAUDE,
                "redirect_uri": CLAUDE_CALLBACK, "code_verifier": VERIFIER, **overrides}
        return self.http.post("/hub/oauth/token", headers=headers,
                              data={k: v for k, v in data.items() if v is not None})

    def refresh(self, token, **overrides):
        return self.http.post("/hub/oauth/token", data={
            "grant_type": "refresh_token", "refresh_token": token, "client_id": CLAUDE, **overrides})

    def register(self, **overrides):
        return self.http.post("/hub/oauth/register", json={
            "client_name": "测试客户端", "redirect_uris": [CLAUDE_CALLBACK], **overrides})

    def claims(self, access_token):
        header = jwt.get_unverified_header(access_token)
        self.assertEqual((header["alg"], header["typ"]), ("ES256", "at+jwt"))
        keys = {k["kid"]: k for k in self.http.get("/hub/oauth/jwks").json()["keys"]}
        return jwt.decode(access_token, jwt.PyJWK.from_dict(keys[header["kid"]]).key,
                          algorithms=["ES256"], audience=RESOURCE, issuer=ISSUER)

    def assertRejected(self, response, error, status=400):
        self.assertEqual((response.status_code, response.json().get("error")), (status, error),
                         response.text)
        self.assertTrue(response.json()["error_description"].isascii())

    def assertPage(self, response, status=400):
        """显示页面，没有跳转。"""
        self.assertEqual(response.status_code, status, response.text)
        self.assertNotIn("location", response.headers)
        self.assertIn("text/html", response.headers["content-type"])

    def assertDenied(self, response):
        self.assertEqual(response.status_code, 303)
        query = query_of(response)
        self.assertNotIn("code", query)
        self.assertEqual((query["error"], query["state"], query["iss"]),
                         ("access_denied", "client-state", ISSUER))


class FlowTests(HubOAuthTestCase):
    def test_full_flow_issues_verifiable_token(self):
        started = self.authorize()
        feishu = query_of(started)
        self.assertTrue(started.headers["location"].startswith("https://open.feishu.cn/"))
        self.assertNotIn("scope", feishu)       # 只确认身份，不向飞书要权限
        done = self.decide(self.login(started))
        # 303：浏览器改用 GET 回客户端；307 会把含 csrf 的表单再 POST 过去
        self.assertEqual(done.status_code, 303)
        self.assertTrue(done.headers["location"].startswith(CLAUDE_CALLBACK + "?"))
        query = query_of(done)
        self.assertEqual((query["state"], query["iss"]), ("client-state", ISSUER))
        response = self.exchange(query["code"], resource=RESOURCE)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body["token_type"], body["expires_in"], body["scope"]),
                         ("Bearer", 3600, "chatlog:read"))
        claims = self.claims(body["access_token"])
        self.assertEqual(set(claims), {"iss", "sub", "aud", "scope", "client_id", "iat", "exp", "jti"})
        self.assertEqual((claims["sub"], claims["client_id"], claims["scope"]),
                         ("ou_admin1", CLAUDE, "chatlog:read"))

    def test_claude_code_uses_any_loopback_port(self):
        callback = "http://localhost:53211/callback"
        code = self.code(client_id=CLAUDE_CODE, redirect_uri=callback)
        response = self.exchange(code, client_id=CLAUDE_CODE, redirect_uri=callback)
        self.assertEqual(response.status_code, 200, response.text)

    def test_consent_page_shows_destination_and_escapes(self):
        self.user["name"] = "<img src=x>"
        self.documents[CLAUDE] = httpx.Response(
            200, json={**DOCUMENTS[CLAUDE], "client_name": '"><script>alert(1)</script>'})
        page = self.login()
        for text in ("claude.ai", "说明 chatlog:read", "&lt;script&gt;", "&lt;img",
                     "由 claude.ai 发布描述的客户端", "完整地址：" + CLAUDE_CALLBACK, "不是 Hub 预先登记的"):
            self.assertIn(text, page.text)
        self.assertNotIn("<script", page.text)
        self.assertNotIn("<img", page.text)
        self.assertEqual(page.headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", page.headers["Content-Security-Policy"])
        self.assertEqual(page.headers["Cache-Control"], "no-store")

    def test_only_explicit_approval_grants(self):
        for action in ("deny", "", "Approve"):
            self.assertDenied(self.decide(self.login(), action))

    def test_feishu_cancel_returns_access_denied(self):
        self.assertDenied(self.login(code="", error="access_denied"))

    def test_feishu_identity_failure_shows_page(self):
        self.user = {}
        self.assertPage(self.login(), 502)

    def test_login_must_finish_in_the_browser_that_started(self):
        started = self.authorize()
        self.http.cookies.clear()
        self.assertPage(self.login(started))            # 别人点开登录链接
        self.authorize()
        self.assertPage(self.login(started))            # 带着另一次授权的 cookie
        page = self.login()
        cookies = dict(self.http.cookies)
        self.http.cookies.clear()
        self.assertPage(self.decide(page))
        self.http.cookies.update(cookies)
        self.assertEqual(self.decide(page).status_code, 303)

    def test_session_cookie_attributes(self):
        cookie = self.authorize().headers["set-cookie"].lower()
        for part in ("__host-hub_oauth=", "httponly", "secure", "samesite=lax", "path=/"):
            self.assertIn(part, cookie)

    def test_consent_needs_csrf_and_works_once(self):
        page = self.login()
        self.assertPage(self.decide(page, csrf="forged"))
        self.assertEqual(self.decide(page).status_code, 303)
        self.assertPage(self.decide(page))

    def test_forged_or_garbage_state_rejected(self):
        for state in ("@oauth:1:aa:req:sig", "@oauth", "@oauth:x:y:z:签名", ""):
            response = self.http.get("/hub/callback", params={"code": "c", "state": state})
            self.assertEqual(response.status_code, 400, state)

    def test_allowed_open_ids_checked_at_every_step(self):
        others = {"resources": [resource(allowed=["ou_other"])]}
        self.config["oauth"] = oauth_section(**others)
        self.assertDenied(self.login())
        self.config["oauth"] = oauth_section()
        page = self.login()
        self.config["oauth"] = oauth_section(**others)
        self.assertDenied(self.decide(page))
        self.config["oauth"] = oauth_section()
        code = self.code()
        self.config["oauth"] = oauth_section(**others)
        self.assertRejected(self.exchange(code), "invalid_grant")

    def test_sibling_login_still_works_and_cannot_take_reserved_name(self):
        started = self.http.get("/hub/authorize", params={"client_id": "chatlogger", "state": "s:1"})
        self.assertEqual(query_of(started)["scope"], "im:message")
        done = self.http.get("/hub/callback", params={
            "code": "feishu-code", "state": query_of(started)["state"]})
        self.assertTrue(done.headers["location"].startswith("https://sibling.example/cb?auth_code="))
        self.assertEqual(query_of(done)["state"], "s:1")
        self.config["clients"][0]["id"] = "@oauth"
        self.assertEqual(self.http.get("/hub/authorize", params={"client_id": "@oauth"}).status_code, 500)


class RequestValidationTests(HubOAuthTestCase):
    def test_nothing_redirects_before_the_callback_is_verified(self):
        for overrides in (
                {"client_id": None}, {"client_id": "nobody"}, {"client_id": "dcr_missing"},
                {"client_id": "https://evil.example/client"}, {"redirect_uri": None},
                {"redirect_uri": "https://evil.example/cb"},
                {"redirect_uri": CLAUDE_CALLBACK + "/../x"},
                {"redirect_uri": CLAUDE_CALLBACK + "?x=1"}):
            with self.subTest(overrides):
                self.assertPage(self.authorize(**overrides))

    def test_confusable_loopback_callbacks_rejected(self):
        # 浏览器会把 "\" 当 "/"，最后去的是 evil.example
        for uri in ("http://evil.example\\@localhost/callback", "http://user@localhost/callback",
                    "http://localhost:1\\@evil.example/callback", "http://localhost.evil.example/callback",
                    "http://localhost/callback#x", "http://localhost/callback?next=1",
                    "https://localhost/callback", "http://localhost:99999/callback",
                    "http://localhost/\tcallback", "http://localhost/other", "http://[::1]/callback"):
            with self.subTest(uri):
                self.assertPage(self.authorize(client_id=CLAUDE_CODE, redirect_uri=uri))

    def test_later_errors_go_back_with_state_and_issuer(self):
        self.config["oauth"] = oauth_section(
            resources=[resource(), resource("https://other.example/mcp", ["other:read"])])
        for error, overrides in (
                ("invalid_request", {"code_challenge": None}),
                ("invalid_request", {"code_challenge": "x" * 42}),
                ("invalid_request", {"code_challenge": "~" * 43}),
                ("invalid_request", {"code_challenge_method": "plain"}),
                ("invalid_request", {"code_challenge_method": None}),
                ("unsupported_response_type", {"response_type": "token"}),
                ("invalid_target", {"resource": None}),
                ("invalid_target", {"resource": RESOURCE + "/"}),
                ("invalid_scope", {"scope": "other:read"}),
                ("invalid_scope", {"scope": "chatlog:read chatlog:write"})):
            with self.subTest(overrides):
                response = self.authorize(**overrides)
                self.assertTrue(response.headers["location"].startswith(CLAUDE_CALLBACK + "?"))
                query = query_of(response)
                self.assertEqual((query["error"], query["state"], query["iss"]),
                                 (error, "client-state", ISSUER))

    def test_single_resource_and_scope_default(self):
        code = self.code(resource=None, scope=None)
        self.assertEqual(self.exchange(code).json()["scope"], "chatlog:read")

    def test_malformed_bodies(self):
        token = "/hub/oauth/token"
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        self.assertRejected(self.http.post(token, json={"grant_type": "x"}), "invalid_request")
        self.assertRejected(self.http.post(token, headers=form, content="client_id=a&client_id=b"),
                            "invalid_request")
        self.assertRejected(self.http.post(token, headers=form, content=b"\xff=1"), "invalid_request")
        self.assertRejected(self.http.post(token, headers=form, content="a=" + "x" * 70000),
                            "invalid_request", 413)
        self.assertRejected(self.exchange("x", grant_type="password"), "unsupported_grant_type")


class TokenTests(HubOAuthTestCase):
    def test_wrong_verifier_burns_the_code(self):
        for verifier in ("w" * 43, "v" * 42, "v" * 129, "é" * 43):
            code = self.code()
            self.assertRejected(self.exchange(code, code_verifier=verifier), "invalid_grant")
            self.assertRejected(self.exchange(code), "invalid_grant")

    def test_code_is_bound_to_client_callback_and_resource(self):
        other = self.register().json()["client_id"]
        for error, overrides in (("invalid_grant", {"client_id": other}),
                                 ("invalid_grant", {"redirect_uri": CLAUDE_CALLBACK + "x"}),
                                 ("invalid_target", {"resource": "https://other.example/mcp"}),
                                 ("invalid_request", {"redirect_uri": None}),
                                 ("invalid_request", {"code_verifier": None})):
            with self.subTest(overrides):
                self.assertRejected(self.exchange(self.code(), **overrides), error)

    def test_expired_code(self):
        code = hub_oauth.store().issue_authorization_code(
            CLAUDE, CLAUDE_CALLBACK, CHALLENGE, RESOURCE, "chatlog:read", "ou_admin1", ttl_seconds=-1)
        self.assertRejected(self.exchange(code), "invalid_grant")

    def test_reused_code_revokes_issued_tokens(self):
        code = self.code()
        token = self.exchange(code).json()["refresh_token"]
        self.assertRejected(self.exchange(code), "invalid_grant")
        self.assertRejected(self.refresh(token), "invalid_grant")

    def live_refresh_tokens(self):
        with hub_oauth.store()._connect() as conn:
            return conn.execute("SELECT count(*) FROM refresh_tokens WHERE used=0").fetchone()[0]

    def test_rotation_leaves_one_live_token_and_reuse_revokes_family(self):
        first = self.exchange(self.code()).json()["refresh_token"]
        self.assertTrue(first.startswith("hrt_"))
        self.assertEqual(self.live_refresh_tokens(), 1)
        response = self.refresh(first)
        second = response.json()["refresh_token"]
        self.claims(response.json()["access_token"])
        self.assertNotEqual(first, second)
        self.assertEqual(self.live_refresh_tokens(), 1)
        self.assertRejected(self.refresh(first), "invalid_grant")
        self.assertRejected(self.refresh(second), "invalid_grant")

    def test_refresh_scope_narrows_but_never_grows(self):
        self.config["oauth"] = oauth_section(resources=[resource(scopes=("a", "b"))])
        token = self.exchange(self.code()).json()["refresh_token"]
        self.assertRejected(self.refresh(token, scope="a c"), "invalid_scope")
        narrowed = self.refresh(token, scope="a").json()
        self.assertEqual((narrowed["scope"], self.claims(narrowed["access_token"])["scope"]), ("a", "a"))
        self.assertRejected(self.refresh(narrowed["refresh_token"], scope="a b"), "invalid_scope")
        self.assertEqual(self.refresh(narrowed["refresh_token"], scope=" ").json()["scope"], "a")

    def test_refresh_resource_must_match(self):
        token = self.exchange(self.code()).json()["refresh_token"]
        self.assertRejected(self.refresh(token, resource="https://other.example/mcp"), "invalid_target")
        self.assertEqual(self.refresh(token, resource=RESOURCE).status_code, 200)

    def test_refresh_follows_current_configuration(self):
        for resources in ([resource(allowed=["ou_other"])], [resource("https://other.example/mcp")],
                          [resource(scopes=("renamed",))]):
            with self.subTest(resources):
                self.config["oauth"] = oauth_section()
                token = self.exchange(self.code()).json()["refresh_token"]
                self.config["oauth"] = oauth_section(resources=resources)
                self.assertRejected(self.refresh(token), "invalid_grant")
                self.config["oauth"] = oauth_section()
                self.assertRejected(self.refresh(token), "invalid_grant")   # 整族已吊销

    def test_another_client_can_neither_use_nor_revoke_a_token(self):
        token = self.exchange(self.code()).json()["refresh_token"]
        other = self.register().json()["client_id"]
        self.assertRejected(self.refresh(token, client_id=other), "invalid_grant")
        revoke = {"token": token, "client_id": other}
        self.assertEqual(self.http.post("/hub/oauth/revoke", data=revoke).status_code, 200)
        self.assertEqual(self.refresh(token).status_code, 200)

    def test_revoke_kills_the_family_and_tolerates_unknown_tokens(self):
        token = self.exchange(self.code()).json()["refresh_token"]
        for value in ("hrt_unknown", "", token):
            response = self.http.post("/hub/oauth/revoke", data={"token": value, "client_id": CLAUDE})
            self.assertEqual(response.status_code, 200)
        self.assertRejected(self.refresh(token), "invalid_grant")

    def test_key_rotation_keeps_old_tokens_valid(self):
        old = self.exchange(self.code()).json()["access_token"]
        kid = hub_oauth_keys.rotate()
        new = self.exchange(self.code()).json()["access_token"]
        self.assertEqual(jwt.get_unverified_header(new)["kid"], kid)
        self.claims(old)
        self.claims(new)
        for key in self.http.get("/hub/oauth/jwks").json()["keys"]:
            self.assertNotIn("d", key)

    def test_secrets_stay_out_of_logs_and_database(self):
        logger, records = logging.getLogger(), []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record.getMessage())
        for name in ("hub_oauth", "auth_hub"):
            logging.getLogger(name).addHandler(handler)
            self.addCleanup(logging.getLogger(name).removeHandler, handler)
        client = self.register(token_endpoint_auth_method="client_secret_post").json()
        page = self.login(self.authorize(client_id=client["client_id"]))
        code = query_of(self.decide(page))["code"]
        auth = {"client_id": client["client_id"], "client_secret": client["client_secret"]}
        first = self.exchange(code, **auth).json()
        second = self.refresh(first["refresh_token"], **auth).json()
        self.refresh(first["refresh_token"], **auth)
        self.exchange("bad-code", **auth)
        hidden = [client["client_secret"], code, VERIFIER, self.form_of(page)["csrf"],
                  "feishu-code", "feishu-access", "feishu-refresh",
                  *(body[k] for body in (first, second) for k in ("access_token", "refresh_token"))]
        logged = "\n".join(records)
        stored = b"".join(p.read_bytes() for p in self.db.parent.glob("oauth.sqlite3*"))
        self.assertIn("token issued", logged)
        self.assertNotIn("client-state", logged)
        for value in hidden:
            self.assertNotIn(value, logged)
            self.assertNotIn(value.encode(), stored)


class ClientTests(HubOAuthTestCase):
    @staticmethod
    def basic(user, password):
        return {"Authorization": "Basic " + base64.b64encode(
            f"{quote(user, safe='')}:{quote(password, safe='')}".encode()).decode()}

    def assertConfidential(self, client_id, secret):
        """secret 放表单或 Basic 头都行，缺了或错了都不行。"""
        def attempt(headers=None, **form):
            return self.exchange(self.code(client_id=client_id), headers=headers, **form)
        self.assertEqual(attempt(client_id=client_id, client_secret=secret).status_code, 200)
        self.assertEqual(attempt(self.basic(client_id, secret), client_id=None).status_code, 200)
        self.assertRejected(attempt(client_id=client_id), "invalid_client", 401)
        self.assertRejected(attempt(client_id=client_id, client_secret="错"), "invalid_client", 401)
        wrong = attempt(self.basic(client_id, "bad"), client_id=None)
        self.assertRejected(wrong, "invalid_client", 401)
        self.assertIn("Basic", wrong.headers["WWW-Authenticate"])
        self.assertRejected(attempt(self.basic(client_id, secret), client_id="other"), "invalid_request")

    def test_registered_public_client(self):
        response = self.register()
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertTrue(body["client_id"].startswith("dcr_"))
        self.assertNotIn("client_secret", body)
        code = self.code(client_id=body["client_id"])
        self.assertEqual(self.exchange(code, client_id=body["client_id"]).status_code, 200)

    def test_registered_confidential_client(self):
        for method in ("client_secret_post", "client_secret_basic"):
            body = self.register(token_endpoint_auth_method=method).json()
            self.assertConfidential(body["client_id"], body["client_secret"])

    def test_configured_clients(self):
        secret = "p%ss:word+值"
        self.config["oauth"] = oauth_section(clients=[
            {"client_id": "team-tool", "redirect_uris": [CLAUDE_CALLBACK], "secret": secret},
            {"client_id": "cli", "client_name": "本地工具", "redirect_uris": ["http://127.0.0.1/cb"]}])
        self.assertConfidential("team-tool", secret)
        page = self.login(self.authorize(client_id="cli", redirect_uri="http://127.0.0.1:8123/cb"))
        self.assertIn("本机程序（127.0.0.1）", page.text)

    def test_public_client_must_not_send_a_secret(self):
        self.assertRejected(self.exchange(self.code(), client_secret="x"), "invalid_client", 401)
        self.assertRejected(self.exchange("x", headers={"Authorization": "Basic ***"}),
                            "invalid_client", 401)

    def test_registration_rejects_unsafe_callbacks(self):
        for uris in (["http://claude.ai/cb"], [], "https://claude.ai/cb", None,
                     [CLAUDE_CALLBACK] * 21, [1], ["javascript://localhost/%0aalert(1)"],
                     ["https://evil.example\\@claude.ai/cb"], ["https://user@claude.ai/cb"],
                     ["https://claude.ai/cb#x"], ["cursor://anysphere/cb"], ["http://10.0.0.8/cb"],
                     ["ftp://127.0.0.1/cb"], ["https://claude.ai/" + "a" * 2048]):
            with self.subTest(str(uris)[:60]):
                self.assertRejected(self.register(redirect_uris=uris), "invalid_redirect_uri")

    def test_registration_accepts_any_https_host(self):
        """回调不按主机白名单限制；是不是本人发起的，由用户看同意页决定。"""
        callback = "https://tool.example/oauth/callback"
        body = self.register(client_name="某工具", redirect_uris=[callback]).json()
        page = self.login(self.authorize(client_id=body["client_id"], redirect_uri=callback))
        for text in ("某工具", "自己注册的客户端", "tool.example", "不是 Hub 预先登记的"):
            self.assertIn(text, page.text)
        done = self.decide(page)
        self.assertTrue(done.headers["location"].startswith(callback + "?code="))
        token = self.exchange(query_of(done)["code"], client_id=body["client_id"], redirect_uri=callback)
        self.assertEqual(token.status_code, 200, token.text)
        # 登记过的地址仍逐字核对
        self.assertPage(self.authorize(client_id=body["client_id"], redirect_uri="https://tool.example/other"))

    def test_gemini_registration(self):
        """Gemini 的注册请求原样（6 个回调、client_secret_post、不带 scope），注册、授权、换令牌、续期都要通。"""
        tail = "user_bound_custom-mcp-1234567890-pm"
        uris = [f"https://oauth-redirect{env}.googleusercontent.com/{kind}/{tail}"
                for kind in ("r", "a") for env in ("-sandbox", "-test", "")]
        response = self.http.post("/hub/oauth/register", json={
            "client_name": "Google", "redirect_uris": uris, "response_types": ["code"],
            "grant_types": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_method": "client_secret_post"})
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertEqual((body["redirect_uris"], body["token_endpoint_auth_method"], body["client_secret_expires_at"]),
                         (uris, "client_secret_post", 0))
        client_id, secret = body["client_id"], body["client_secret"]
        callback = f"https://oauth-redirect.googleusercontent.com/r/{tail}"
        page = self.login(self.authorize(client_id=client_id, redirect_uri=callback, scope=None))
        for text in ("Google", "自己注册的客户端", "oauth-redirect.googleusercontent.com"):
            self.assertIn(text, page.text)
        done = self.decide(page)
        self.assertTrue(done.headers["location"].startswith(callback + "?code="), done.headers["location"])
        token = self.exchange(query_of(done)["code"], client_id=client_id, client_secret=secret, redirect_uri=callback)
        self.assertEqual(token.status_code, 200, token.text)
        self.assertEqual(self.claims(token.json()["access_token"])["scope"], "chatlog:read")
        renewed = self.refresh(token.json()["refresh_token"], client_id=client_id, client_secret=secret)
        self.assertEqual(renewed.status_code, 200, renewed.text)
        self.assertRejected(self.refresh(renewed.json()["refresh_token"], client_id=client_id),
                            "invalid_client", 401)
        # 登记过的另外 5 个也能用，没登记的仍不行
        other = f"https://oauth-redirect-test.googleusercontent.com/a/{tail}"
        self.assertEqual(self.authorize(client_id=client_id, redirect_uri=other).status_code, 303)
        self.assertPage(self.authorize(client_id=client_id,
                                       redirect_uri=f"https://oauth-redirect.googleusercontent.com/r/other"))

    def test_registration_metadata(self):
        self.assertEqual(self.register(client_name=None).status_code, 201)
        for overrides in ({"client_name": "x" * 101}, {"client_name": ["x"]},
                          {"token_endpoint_auth_method": "private_key_jwt"}):
            self.assertRejected(self.register(**overrides), "invalid_client_metadata")
        for body in (b"[]", b"{", b'{"client_name":"\\ud800"}'):
            self.assertRejected(self.http.post("/hub/oauth/register", content=body, headers={
                "Content-Type": "application/json"}), "invalid_client_metadata")

    def test_registration_limits(self):
        hub_oauth._dcr_per_ip._limit = 2
        self.assertEqual([self.register().status_code for _ in range(3)], [201, 201, 429])
        with patch.object(hub_oauth, "_dcr_per_ip", clients.RateLimiter(99)), \
                patch.object(hub_oauth, "_dcr_total", clients.RateLimiter(1)):
            self.assertEqual([self.register().status_code for _ in range(2)], [201, 429])

    def test_rate_limiter_window_and_memory(self):
        now = [0.0]
        limiter = clients.RateLimiter(1, window=10, clock=lambda: now[0])
        self.assertEqual([limiter.allow("a"), limiter.allow("a"), limiter.allow("b")], [True, False, True])
        now[0] = 10
        self.assertTrue(limiter.allow("a"))
        self.assertEqual(set(limiter._counts), {"a"})

    def test_document_is_cached_only_when_valid(self):
        self.documents[CLAUDE] = httpx.Response(503)
        self.assertPage(self.authorize(), 503)
        self.assertRejected(self.exchange("x"), "temporarily_unavailable", 503)
        self.documents[CLAUDE] = httpx.Response(200, json=DOCUMENTS[CLAUDE])
        self.exchange(self.code())
        self.assertEqual(self.fetched.count(CLAUDE), 3)

    def test_documents_only_from_public_https(self):
        """文档从任何公网 https 主机取；内网、回环、云元数据地址一律不访问。"""
        self.dns.update({"internal.example": ["10.1.2.3"], "mixed.example": ["93.184.216.34", "127.0.0.1"],
                         "v6.example": ["fd00::1"], "meta.example": ["169.254.169.254"]})
        for client_id in ("https://claude.ai", "https://claude.ai/",
                          "http://claude.ai/client", "https://claude.ai:8443/client",
                          "https://evil.example\\@claude.ai/client", "https://u@claude.ai/client",
                          "https://127.0.0.1/client", "https://10.0.0.8/client", "https://[::1]/client",
                          "https://169.254.169.254/latest/meta-data", "https://localhost/client",
                          "https://internal.example/client", "https://mixed.example/client",
                          "https://v6.example/client", "https://meta.example/client"):
            with self.subTest(client_id):
                self.assertPage(self.authorize(client_id=client_id))
        self.assertEqual(self.fetched, [])

    def test_document_dns_failure_is_temporary(self):
        self.dns["down.example"] = OSError("no such host")
        self.assertPage(self.authorize(client_id="https://down.example/client"), 503)
        self.assertEqual(self.fetched, [])

    def test_document_from_any_public_host(self):
        client_id = "https://tool.example/oauth/client"
        self.documents[client_id] = httpx.Response(200, json={
            "client_id": client_id, "client_name": "Tool", "token_endpoint_auth_method": "none",
            "redirect_uris": ["https://tool.example/cb", "https://elsewhere.example/cb"]})
        page = self.login(self.authorize(client_id=client_id, redirect_uri="https://tool.example/cb"))
        for text in ("Tool", "由 tool.example 发布描述的客户端", "不是 Hub 预先登记的"):
            self.assertIn(text, page.text)
        # 文档里写的别家主机的回调不收
        self.assertPage(self.authorize(client_id=client_id, redirect_uri="https://elsewhere.example/cb"))

    def test_bad_documents(self):
        document = DOCUMENTS[CLAUDE]
        for status, result in (
                (400, httpx.Response(404)),
                (400, httpx.Response(302, headers={"Location": CLAUDE_CODE})),
                (400, httpx.Response(200, content=b"x" * 10241)),
                (400, httpx.Response(200, content=b"not json")),
                (400, httpx.Response(200, json=[])),
                (400, httpx.Response(200, json={**document, "client_id": CLAUDE_CODE})),
                (400, httpx.Response(200, json={**document, "redirect_uris": None})),
                (400, httpx.Response(200, json={**document, "redirect_uris": ["https://evil.example/cb"]})),
                (400, httpx.Response(200, json={**document, "token_endpoint_auth_method": "client_secret_post"})),
                (503, httpx.Response(500)), (503, httpx.ReadTimeout("slow")),
                (503, httpx.ConnectError("down"))):
            with self.subTest(str(result)):
                self.documents[CLAUDE] = result
                self.assertPage(self.authorize(), status)
        self.assertNotIn(CLAUDE_CODE, self.fetched)     # 不跟随重定向

    def test_document_total_time_is_limited(self):
        async def slow(request):
            await asyncio.sleep(5)
        patch.object(clients, "_DOCUMENT_SECONDS", 0.05).start()
        patch.object(self, "upstream", slow).start()
        self.assertPage(self.authorize(), 503)


class ConfigurationTests(HubOAuthTestCase):
    def test_metadata_at_both_addresses(self):
        documents = [self.http.get(path).json() for path in (
            "/.well-known/oauth-authorization-server/hub", "/hub/.well-known/oauth-authorization-server")]
        self.assertEqual(documents[0], documents[1])
        document = documents[0]
        self.assertEqual(document["issuer"], ISSUER)
        for name, path in (("authorization_endpoint", "authorize"), ("token_endpoint", "token"),
                           ("registration_endpoint", "register"), ("revocation_endpoint", "revoke"),
                           ("jwks_uri", "jwks")):
            self.assertEqual(document[name], f"{ISSUER}/oauth/{path}")
        self.assertEqual(document["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(document["scopes_supported"], ["chatlog:read"])
        self.assertTrue(document["client_id_metadata_document_supported"])

    def test_registration_can_be_turned_off(self):
        self.config["oauth"] = oauth_section(dcr=False)
        self.assertEqual(self.register().status_code, 404)
        self.assertNotIn("registration_endpoint", self.http.get(
            "/hub/.well-known/oauth-authorization-server").json())

    def test_everything_is_404_without_the_section(self):
        started = self.authorize()
        del self.config["oauth"]
        self.assertEqual(self.login(started).status_code, 404)
        for method, path in (("GET", "authorize"), ("GET", "jwks"), ("POST", "token"), ("POST", "consent"),
                             ("POST", "register"), ("POST", "revoke")):
            self.assertEqual(self.http.request(method, f"/hub/oauth/{path}").status_code, 404, path)
        self.assertEqual(self.http.get("/.well-known/oauth-authorization-server/hub").status_code, 404)

    def test_responses_are_not_cached(self):
        for response in (self.exchange("x"), self.register(), self.authorize(), self.exchange(self.code())):
            self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_bad_configuration_names_the_field(self):
        good = resource()
        for expected, overrides in (
                ("oauth.issuer", {"issuer": ISSUER + "/"}), ("oauth.issuer", {"issuer": "http://hub.example/hub"}),
                ("oauth.resources", {"resources": []}), ("有重复", {"resources": [good, good]}),
                ("allowed_open_id", {"resources": [{**good, "allowed_open_id": ["ou_x"]}]}),
                ("allowed_open_ids", {"resources": [{**good, "allowed_open_ids": "ou_x"}]}),
                ("oauth.resources[0].scopes", {"resources": [{**good, "scopes": ["chatlog:read"]}]}),
                ("oauth.resources[0].resource", {"resources": [{**good, "resource": "chatlog"}]}),
                ("oauth.dcr", {"dcr": "false"}), ("oauth.access_token_ttl", {"access_token_ttl": "3600"}),
                ("oauth.refresh_token_ttl_days", {"refresh_token_ttl_days": 0}),
                ("oauth.clients[0].redirect_uris", {"clients": [{"client_id": "a", "redirect_uris": []}]}),
                ("oauth.clients[0].secret", {"clients": [
                    {"client_id": "a", "redirect_uris": [CLAUDE_CALLBACK], "secret": ""}]}),
                ("oauth 有不认识的字段", {"allowed_hosts": []})):
            with self.subTest(expected), self.assertRaises(ValueError) as caught:
                hub_oauth_settings.parse(oauth_section(**overrides))
            self.assertIn(expected, str(caught.exception))
        self.config["oauth"] = oauth_section(issuer="bad")
        with self.assertLogs("hub_oauth", "ERROR"):
            self.assertEqual(self.http.get("/hub/oauth/jwks").status_code, 500)

    def test_obsolete_whitelist_fields_are_accepted_and_ignored(self):
        hub_oauth_settings._warned.clear()
        with self.assertLogs("hub_oauth", "WARNING") as logs:
            settings = hub_oauth_settings.parse(oauth_section(
                redirect_hosts=["claude.ai"], trusted_client_hosts=[]))
            hub_oauth_settings.parse(oauth_section(redirect_hosts=["claude.ai"]))
        self.assertEqual(len(logs.output), 2)      # 每个字段只记一次
        self.assertFalse(hasattr(settings, "redirect_hosts"))

    def test_example_configuration_is_valid(self):
        example = json.loads((Path(__file__).parents[1] / "hub_config.json.example").read_text("utf-8"))
        settings = hub_oauth_settings.parse(example["oauth"])
        self.assertEqual(settings.issuer, "https://pm.tmhcorps.cn/hub")


if __name__ == "__main__":
    unittest.main()
