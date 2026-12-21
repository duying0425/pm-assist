"""中性账号：编号和登录方式分开，飞书改为绑定；网页可用登录名 + 口令登录。"""
import asyncio
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import support

import accounts  # noqa: E402
import db  # noqa: E402
import intake  # noqa: E402
import notify  # noqa: E402
import ops  # noqa: E402
import web_admin  # noqa: E402
import web_app  # noqa: E402
import web_auth  # noqa: E402

PASSWORD = "correct horse battery"


def principal(who, via="web"):
    return ops.Principal(db.get_user(who), via, "p2p", None, "")



def _query(location):
    import urllib.parse
    return urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)


class AccountTests(unittest.TestCase):
    def setUp(self):
        support.setup_world(self)
        accounts._failures.clear()
        self.addCleanup(accounts._failures.clear)

    def neutral(self, name="赵六", role="member", project="719"):
        return ops.call("account.create", {"name": name, "role": role, "project": project},
                        principal("admin"))["open_id"]

    def with_password(self, key, login="zhao6"):
        token = accounts.invite(key, "admin")
        accounts.accept_invite(token, login, PASSWORD)
        return login

    # ── 编号 ↔ 飞书 ──
    def test_old_accounts_are_their_own_feishu_id(self):
        self.assertEqual("pm", accounts.from_feishu("pm"))
        self.assertEqual("pm", accounts.feishu_id("pm"))
        self.assertEqual("ou_new", accounts.from_feishu("ou_new"))      # 还没注册的人也原样返回
        self.assertEqual({"feishu": True, "login": ""}, accounts.logins("pm"))

    def test_neutral_account_binds_feishu_once(self):
        key = self.neutral()
        self.assertTrue(key.startswith("u_"))
        self.assertIsNone(accounts.feishu_id(key))
        accounts.bind_feishu(key, "ou_zhao")
        self.assertEqual(key, accounts.from_feishu("ou_zhao"))
        self.assertEqual("ou_zhao", accounts.feishu_id(key))
        with self.assertRaises(accounts.AccountError):
            accounts.bind_feishu(key, "ou_other")                       # 已经绑过
        other = self.neutral("钱七")
        with self.assertRaises(accounts.AccountError):
            accounts.bind_feishu(other, "ou_zhao")                      # 这个飞书账号已经被绑了
        with self.assertRaises(accounts.AccountError):
            accounts.bind_feishu(other, "member")                       # 已经是系统里的飞书账号
        with self.assertRaises(accounts.AccountError):
            accounts.bind_feishu("pm", "ou_x")                          # 老账号本来就是飞书账号

    # ── 建账号和链接只给后台管理员 ──
    def test_create_and_invite_are_admin_web_only(self):
        for who, via in (("pm", "web"), ("member", "web"), ("admin", "mcp"), ("admin", "command")):
            with self.assertRaises(ops.OpError, msg=f"{who}/{via}"):
                ops.call("account.create", {"name": "x", "project": "719"}, principal(who, via))
            with self.assertRaises(ops.OpError, msg=f"{who}/{via}"):
                ops.call("account.invite", {"open_id": "member"}, principal(who, via))
        with self.assertRaises(ops.OpError):
            self.neutral(project="没有这个项目")
        key = self.neutral(role="pm")
        user = db.get_user(key)
        self.assertEqual(("赵六", "pm", "719", "active"), (user["name"], user["role"], user["project"], user["status"]))
        link = ops.call("account.invite", {"open_id": key}, principal("admin"))["link"]
        self.assertIn("/app/password?token=", link)

    # ── 一次性链接 ──
    def test_invite_sets_login_once_and_later_resets_password(self):
        key = self.neutral()
        first = accounts.invite(key, "admin")
        second = accounts.invite(key, "admin")
        self.assertIsNone(accounts.invite_target(first))                # 新链接让旧链接作废
        with self.assertRaises(accounts.AccountError):
            accounts.accept_invite(second, "zhao6", "short")            # 口令太短
        with self.assertRaises(accounts.AccountError):
            accounts.accept_invite(second, "Bad Name", PASSWORD)        # 登录名不合规
        self.assertEqual(key, accounts.accept_invite(second, "Zhao6", PASSWORD))
        self.assertEqual({"feishu": False, "login": "zhao6"}, accounts.logins(key))
        with self.assertRaises(accounts.AccountError):
            accounts.accept_invite(second, "zhao6", PASSWORD)           # 只能用一次
        self.assertEqual(key, accounts.verify("ZHAO6", PASSWORD))
        # 重设口令：登录名不变
        reset = accounts.invite(key, "admin")
        accounts.accept_invite(reset, "ignored", "another long secret")
        self.assertIsNone(accounts.verify("zhao6", PASSWORD))
        self.assertEqual(key, accounts.verify("zhao6", "another long secret"))
        # 登录名不能重复
        other = self.neutral("钱七")
        with self.assertRaises(accounts.AccountError):
            accounts.accept_invite(accounts.invite(other), "zhao6", PASSWORD)

    def test_invite_expires(self):
        key = self.neutral()
        token = accounts.invite(key, now=datetime.now() - timedelta(hours=accounts.INVITE_HOURS + 1))
        self.assertIsNone(accounts.invite_target(token))
        with self.assertRaises(accounts.AccountError):
            accounts.accept_invite(token, "zhao6", PASSWORD)

    def test_inactive_account_cannot_log_in(self):
        key = self.neutral()
        self.with_password(key)
        db.update_user(key, status="inactive")
        self.assertIsNone(accounts.verify("zhao6", PASSWORD))
        self.assertIsNone(accounts.invite_target(accounts.invite(key)))

    def test_lockout_after_repeated_failures(self):
        key = self.neutral()
        self.with_password(key)
        clock = [1000.0]
        for _ in range(accounts.LOCK_AFTER):
            self.assertIsNone(accounts.verify("zhao6", "wrong password", clock=lambda: clock[0]))
        self.assertTrue(accounts.locked("zhao6", clock=lambda: clock[0]))
        self.assertIsNone(accounts.verify("zhao6", PASSWORD, clock=lambda: clock[0]))   # 锁定时对的也不行
        clock[0] += accounts.LOCK_SECONDS + 1
        self.assertFalse(accounts.locked("zhao6", clock=lambda: clock[0]))
        self.assertEqual(key, accounts.verify("zhao6", PASSWORD, clock=lambda: clock[0]))

    # ── 推送渠道 ──
    def test_notices_follow_the_feishu_binding(self):
        key = self.neutral()
        sent = AsyncMock(return_value="om_1")
        self.enterContext(patch.dict(notify.CHANNELS, {"feishu": sent}))
        asyncio.run(notify.push(key, "只在网页上", kind="report"))
        sent.assert_not_called()
        row = db.list_outbox(key)[0]
        self.assertEqual(("web", "sent"), (row["channel"], row["status"]))
        accounts.bind_feishu(key, "ou_zhao")
        asyncio.run(notify.push(key, "也发飞书", kind="report"))
        self.assertEqual("feishu", db.list_outbox(key)[0]["channel"])
        sent.assert_awaited_once()

    def test_feishu_channel_sends_to_the_bound_feishu_id(self):
        key = self.neutral()
        accounts.bind_feishu(key, "ou_zhao")
        with patch("feishu.send_reply_to_user", AsyncMock(return_value="om_1")) as send:
            asyncio.run(notify.CHANNELS["feishu"](key, "hi"))
        self.assertEqual("ou_zhao", send.await_args.args[0])

    def test_migration_reverts(self):
        key = self.neutral()
        self.with_password(key)
        db.revert_migration("user_identities")
        with db.get_conn() as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("user_identities", tables)
        self.assertNotIn("account_invites", tables)
        db.init_db()                                                   # 再升级回来
        self.assertEqual({"feishu": False, "login": ""}, accounts.logins(key))


class WebLoginTests(unittest.TestCase):
    def setUp(self):
        support.setup_world(self)
        accounts._failures.clear()
        self.addCleanup(accounts._failures.clear)
        app = FastAPI()
        app.include_router(web_admin.router)
        app.include_router(web_auth.router)
        app.include_router(web_app.router)
        web_auth.install(app)
        self.client = self.enterContext(TestClient(app, follow_redirects=False))
        # 默认按「配了 Hub」测：凭据都是占位，不指向真实服务
        self.enterContext(patch.object(web_auth.config, "HUB_URL", "https://hub.test"))
        self.enterContext(patch.object(web_auth.config, "HUB_PUBLIC_URL", "https://hub.test"))
        self.enterContext(patch.object(web_auth.config, "HUB_CLIENT_ID", "pm-web"))
        self.enterContext(patch.object(web_auth.config, "HUB_CLIENT_SECRET", "pm-web-secret"))

    def hub_identity(self, open_id, name):
        """把向 Hub 换身份的网络调用换成假的。"""
        return patch.object(web_auth, "_hub_identity", AsyncMock(return_value=(open_id, name)))

    def start_hub_login(self, target="/app/", bind=""):
        """模拟浏览器点「用飞书登录」：拿到跳 Hub 的 Location 和 state 随机数 Cookie。"""
        page = self.client.get("/app/feishu", params={"next": target})
        location = page.headers["location"]
        from urllib.parse import parse_qs, urlsplit
        state = parse_qs(urlsplit(location).query)["state"][0]
        self.assertIn("https://hub.test/hub/authorize", location)
        nonce = self.client.cookies[web_auth.STATE_COOKIE]
        return web_auth.unsign(state), nonce

    def admin(self):
        self.client.cookies.set("pm_session", web_admin._make_session(
            {"open_id": "admin", "name": "管理员", "role": "super_admin", "exp": time.time() + 60}))

    def test_admin_creates_account_and_member_logs_in(self):
        self.admin()
        made = self.client.post("/admin/api/accounts", json={"name": "赵六", "role": "member", "project": "719"})
        self.assertEqual(200, made.status_code, made.text)
        key = made.json()["open_id"]
        link = self.client.post(f"/admin/api/accounts/{key}/invite").json()["link"]
        token = link.split("token=", 1)[1]
        listed = {u["open_id"]: u for u in self.client.get("/admin/api/users").json()}
        self.assertEqual({"feishu": False, "login": ""}, listed[key]["logins"])
        self.client.cookies.clear()

        self.assertEqual(200, self.client.get("/app/password", params={"token": token}).status_code)
        bad = self.client.post("/app/password", data={"token": token, "login": "zhao6",
                                                     "password": PASSWORD, "again": "different one"})
        self.assertEqual(400, bad.status_code)
        done = self.client.post("/app/password", data={"token": token, "login": "zhao6",
                                                      "password": PASSWORD, "again": PASSWORD})
        self.assertEqual((302, "/app/"), (done.status_code, done.headers["location"]))
        self.assertEqual("赵六", self.client.get("/app/api/me").json()["name"])
        self.assertEqual(400, self.client.get("/app/password", params={"token": token}).status_code)

        self.client.cookies.clear()
        self.assertEqual(401, self.client.get("/app/api/me").status_code)
        wrong = self.client.post("/app/login", data={"login": "zhao6", "password": "nope nope nope"})
        self.assertEqual(401, wrong.status_code)
        ok = self.client.post("/app/login", data={"login": "zhao6", "password": PASSWORD, "next": "/app/"})
        self.assertEqual((302, "/app/"), (ok.status_code, ok.headers["location"]))
        me = self.client.get("/app/api/me").json()
        self.assertEqual(("zhao6", False), (me["login"], me["feishu_bound"]))
        # 成员不能进后台
        self.client.cookies.clear()
        blocked = self.client.post("/app/login", data={"login": "zhao6", "password": PASSWORD, "next": "/admin/"})
        self.assertEqual(403, blocked.status_code)

    def test_non_admin_cannot_create_accounts(self):
        self.client.cookies.set("pm_session", web_admin._make_session(
            {"open_id": "pm", "name": "pm", "role": "pm", "exp": time.time() + 60}))
        self.assertEqual(403, self.client.post("/admin/api/accounts",
                                               json={"name": "x", "project": "719"}).status_code)

    def test_login_target_cannot_leave_the_site(self):
        page = self.client.get("/app/login", params={"next": "https://evil.example/", "out": "1"})
        self.assertIn("value='/app/'", page.text)
        self.assertEqual("/app/", web_auth._target("//evil.example/app/"))
        self.assertEqual("/app/", web_auth._target("/app//evil.example"))

    def test_feishu_callback_logs_in_and_binds(self):
        key = ops.call("account.create", {"name": "赵六", "project": "719"}, principal("admin"))["open_id"]
        # 还没绑定：飞书登录进不来
        wanted, _ = self.start_hub_login("/app/")
        with self.hub_identity("ou_zhao", "赵六"):
            self.assertEqual(403, self.client.get("/app/hub-callback",
                                                  params={"auth_code": "c", "state": web_auth.sign(wanted)}).status_code)
        # 登录后绑定（跳 Hub 时带 prompt=login）
        self.client.cookies.set("pm_session", web_auth.sign(
            {"open_id": key, "name": "赵六", "role": "member", "exp": time.time() + 60}))
        bind_page = self.client.get("/app/bind-feishu")
        self.assertIn("prompt=login", bind_page.headers["location"])
        wanted_bind, _ = self.start_hub_login("/app/")
        wanted_bind["bind"] = key
        with self.hub_identity("ou_zhao", "赵六"):
            bound = self.client.get("/app/hub-callback",
                                    params={"auth_code": "c", "state": web_auth.sign(wanted_bind)})
        self.assertEqual((302, "/app/"), (bound.status_code, bound.headers["location"]))
        self.assertEqual("ou_zhao", accounts.feishu_id(key))
        # 之后飞书登录就是这个账号
        self.client.cookies.clear()
        wanted2, _ = self.start_hub_login("/app/")
        with self.hub_identity("ou_zhao", "赵六"):
            again = self.client.get("/app/hub-callback",
                                    params={"auth_code": "c", "state": web_auth.sign(wanted2)})
        self.assertEqual(302, again.status_code)
        self.assertEqual(key, web_auth.unsign(again.cookies["pm_session"])["open_id"])

    def test_bind_state_must_match_the_session(self):
        key = ops.call("account.create", {"name": "赵六", "project": "719"}, principal("admin"))["open_id"]
        wanted, _ = self.start_hub_login("/app/")
        wanted["bind"] = key
        with self.hub_identity("ou_zhao", "赵六"):
            self.assertEqual(400, self.client.get("/app/hub-callback",
                                                  params={"code": "c", "state": web_auth.sign(wanted)}).status_code)
        self.assertIsNone(accounts.feishu_id(key))

    def test_hub_callback_state_nonce_must_match_cookie(self):
        """state 里的随机数和 Cookie 不一致（登录伪造）时拒绝。"""
        wanted, _ = self.start_hub_login("/app/")
        self.client.cookies.set(web_auth.STATE_COOKIE, "forged")
        with self.hub_identity("ou_zhao", "赵六"):
            self.assertEqual(400, self.client.get("/app/hub-callback",
                                                 params={"auth_code": "c",
                                                         "state": web_auth.sign(wanted)}).status_code)
        # state 不是本服务签发的同样拒绝
        self.assertEqual(400, self.client.get("/app/hub-callback",
                                               params={"auth_code": "c", "state": "garbage"}).status_code)

    def test_old_admin_callback_redirects_to_login(self):
        """旧地址（飞书后台登记过的）保留为兼容入口：跳登录页。"""
        response = self.client.get("/admin/oauth/callback")
        self.assertEqual((302, "/app/login"), (response.status_code, response.headers["location"]))

    def test_old_admin_callback_without_state_goes_to_admin(self):
        with self.hub_identity("pm", "杜莹芳"):
            response = self.client.get("/admin/oauth/callback", params={"code": "c"})
            self.assertEqual((302, "/app/login"), (response.status_code, response.headers["location"]))
        self.assertEqual("/app/login?next=/admin/", self.client.get("/admin/login").headers["location"])

    # ── 会话保持：web_session_days、顺延、旧 8 小时 Cookie 换新 ──

    def _login_by_password(self, target="/app/"):
        self.client.post("/app/login", data={"login": "zhao6", "password": PASSWORD, "next": target})
        token = self.client.cookies[web_auth.SESSION_COOKIE]
        return web_auth.unsign(token)

    def _make_user_with_password(self, name="赵六"):
        key = ops.call("account.create", {"name": name, "project": "719"}, principal("admin"))["open_id"]
        invite = accounts.invite(key, "admin")
        accounts.accept_invite(invite, "zhao6", PASSWORD)
        return key

    def test_session_cookie_last_web_session_days(self):
        self._make_user_with_password()
        found = self._login_by_password()
        left = found["exp"] - time.time()
        self.assertGreater(left, 29 * 86400)
        self.assertLess(left, 31 * 86400)
        header = self._session_cookie_header(self.client.post(
            "/app/login", data={"login": "zhao6", "password": PASSWORD, "next": "/app/"}))
        self.assertIn("samesite=lax", header)
        self.assertIn("httponly", header)

    def _session_cookie_header(self, response):
        headers = response.headers.get_list("set-cookie")
        return next(h for h in headers if h.startswith(web_auth.SESSION_COOKIE)).lower()

    def test_web_session_days_setting_shortens_new_cookies(self):
        self._make_user_with_password()
        db.set_setting("web_session_days", "2")
        found = self._login_by_password()
        left = found["exp"] - time.time()
        self.assertGreater(left, 1.9 * 86400)
        self.assertLess(left, 2.1 * 86400)

    def test_old_8_hour_cookie_is_renewed_on_visit(self):
        key = self._make_user_with_password()
        old = web_auth.sign({"open_id": key, "name": "赵六", "role": "member",
                             "iat": time.time() - 7 * 3600, "exp": time.time() + 3600})
        response = self.client.request("GET", "/app/", cookies={web_auth.SESSION_COOKIE: old})
        self.assertEqual(200, response.status_code)
        header = response.headers.get("set-cookie", "")
        self.assertTrue(header.startswith(web_auth.SESSION_COOKIE))    # 换发的新 Cookie
        renewed = web_auth.unsign(header.split(";", 1)[0].split("=", 1)[1])
        self.assertGreater(renewed["exp"] - time.time(), 29 * 86400)   # 已换成新期限
        self.assertGreater(renewed["iat"], time.time() - 60)

    def test_recently_issued_cookie_is_not_renewed(self):
        key = self._make_user_with_password()
        fresh = web_auth.sign({"open_id": key, "name": "赵六", "role": "member",
                               "iat": time.time() - 600, "exp": time.time() + 30 * 86400})
        self.client.cookies.set(web_auth.SESSION_COOKIE, fresh)
        response = self.client.get("/app/")
        self.assertEqual(200, response.status_code)
        self.assertEqual("", response.headers.get("set-cookie", ""))   # 距签发不到 1 天，不重发

    def test_disabled_account_keeps_cookie_but_gets_401(self):
        key = self._make_user_with_password()
        token = web_auth.sign({"open_id": key, "name": "赵六", "role": "member",
                               "iat": time.time() - 7 * 3600, "exp": time.time() + 3600})
        self.client.cookies.set(web_auth.SESSION_COOKIE, token)
        db.update_user(key, status="inactive")
        self.assertEqual(401, self.client.get("/app/api/me").status_code)
        self.assertEqual(302, self.client.get("/app/").status_code)    # 页面跳登录页（不再顺延）

    # ── 未登录跳 Hub / ?out=1 / 退出 ──

    def test_unlogged_page_redirects_to_login_which_redirects_to_hub(self):
        page = self.client.get("/app/")
        self.assertEqual((302, "/app/login"), (page.status_code, page.headers["location"]))
        hub = self.client.get("/app/login")
        self.assertEqual(307, hub.status_code)
        self.assertIn("https://hub.test/hub/authorize", hub.headers["location"])
        # 接口仍返回 401
        self.assertEqual(401, self.client.get("/app/api/me").status_code)

    def test_out_flag_shows_login_page_without_autoredirect(self):
        page = self.client.get("/app/login", params={"out": "1"})
        self.assertEqual(200, page.status_code)
        self.assertIn("用飞书登录", page.text)

    def test_logout_goes_through_hub(self):
        self._make_user_with_password()
        self._login_by_password()
        out = self.client.get("/app/logout")
        self.assertEqual(302, out.status_code)
        self.assertIn("https://hub.test/hub/logout?client_id=pm-web", out.headers["location"])

    def test_without_hub_secret_only_password_login(self):
        with patch.object(web_auth.config, "HUB_CLIENT_SECRET", ""):
            page = self.client.get("/app/login")
            self.assertEqual(200, page.status_code)
            self.assertNotIn("用飞书登录", page.text)          # 没有飞书按钮
            self.assertIn("登录名", page.text)
            feishu = self.client.get("/app/feishu")
            self.assertEqual((302, "/app/login"), (feishu.status_code, feishu.headers["location"]))
            out = self.client.get("/app/logout")
            self.assertEqual((302, "/app/login?out=1"), (out.status_code, out.headers["location"]))

    # ── 单点登录（审查时补） ─────────────

    def test_sso_login_page_tries_hub_silently_then_shows_both_ways(self):
        page = self.client.get("/app/login", params={"next": "/admin/"})
        self.assertEqual(page.status_code, 307)
        params = _query(page.headers["location"])
        self.assertEqual(params["prompt"], ["none"])
        state = params["state"][0]
        back = self.client.get("/app/hub-callback", params={"error": "login_required", "state": state})
        self.assertEqual(back.status_code, 200)
        self.assertIn("用飞书登录", back.text)
        self.assertIn("name='password'", back.text)
        self.assertIn("value='/admin/'", back.text)
    def test_sso_login_without_nonce_cookie_is_refused(self):
        wanted, nonce = self.start_hub_login()
        state = web_auth.sign(wanted)
        self.client.cookies.delete(web_auth.STATE_COOKIE, path="/app")
        self.client.cookies.clear()
        with self.hub_identity("pm", "杜莹芳"):
            r = self.client.get("/app/hub-callback", params={"auth_code": "x", "state": state})
        self.assertEqual(r.status_code, 400)
    def test_sso_old_short_cookie_is_renewed_on_pages_only(self):
        wa = web_auth
        old = wa.sign({"open_id": "pm", "name": "杜莹芳", "role": "pm", "exp": time.time() + 3600})
        self.client.cookies.set("pm_session", old)
        r = self.client.get("/app/api/me")
        new = [v for k, v in r.headers.multi_items() if k == "set-cookie" and v.startswith("pm_session=")]
        self.assertEqual(len(new), 1, r.headers)
        self.assertIn("Max-Age=2592000", new[0])
        token = new[0].split(";", 1)[0].split("=", 1)[1]
        self.assertGreater(wa.unsign(token)["exp"], time.time() + 29 * 86400)
        # fresh cookie: nothing re-sent
        self.client.cookies.set("pm_session", token)
        again = self.client.get("/app/api/me")
        self.assertFalse([v for k, v in again.headers.multi_items() if k == "set-cookie"])
        # a deactivated account is not renewed
        self.client.cookies.set("pm_session", old)
        db.upsert_user("pm", status="inactive")
        self.assertFalse([v for k, v in self.client.get("/app/api/me").headers.multi_items() if k == "set-cookie"])
    def test_sso_logout_clears_and_goes_through_hub(self):
        wa = web_auth
        self.client.cookies.set("pm_session", wa.sign({"open_id": "pm", "exp": time.time() + 3600}))
        r = self.client.get("/app/logout")
        self.assertTrue(r.headers["location"].startswith("https://hub.test/hub/logout?client_id=pm-web"))
        cookies = [v for k, v in r.headers.multi_items() if k == "set-cookie"]
        self.assertEqual(len(cookies), 1, cookies)                    # the delete only, no renewal added


if __name__ == "__main__":
    unittest.main()
