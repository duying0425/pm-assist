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

    def test_intake_receipt_goes_to_the_bound_feishu_id(self):
        key = self.neutral()
        with patch("feishu.send_card_return_id", AsyncMock(return_value="om_1")) as send:
            self.assertEqual("", asyncio.run(intake._send_receipt(intake.Receipt(key, "open_id"), {})))
            send.assert_not_called()
            accounts.bind_feishu(key, "ou_zhao")
            self.assertEqual("om_1", asyncio.run(intake._send_receipt(intake.Receipt(key, "open_id"), {})))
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
        self.client = self.enterContext(TestClient(app, follow_redirects=False))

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
        page = self.client.get("/app/login", params={"next": "https://evil.example/"})
        self.assertIn("value='/app/'", page.text)
        self.assertEqual("/app/", web_auth._target("//evil.example/app/"))
        self.assertEqual("/app/", web_auth._target("/app//evil.example"))

    def test_feishu_callback_logs_in_and_binds(self):
        key = ops.call("account.create", {"name": "赵六", "project": "719"}, principal("admin"))["open_id"]
        identity = AsyncMock(return_value=("ou_zhao", "赵六"))
        self.enterContext(patch.object(web_auth, "_feishu_identity", identity))
        # 还没绑定：飞书登录进不来
        state = web_auth.sign({"next": "/app/", "bind": "", "exp": time.time() + 60})
        self.assertEqual(403, self.client.get("/admin/oauth/callback",
                                              params={"code": "c", "state": state}).status_code)
        # 登录后绑定
        self.client.cookies.set("pm_session", web_auth.sign(
            {"open_id": key, "name": "赵六", "role": "member", "exp": time.time() + 60}))
        bind = web_auth.sign({"next": "/app/", "bind": key, "exp": time.time() + 60})
        bound = self.client.get("/admin/oauth/callback", params={"code": "c", "state": bind})
        self.assertEqual((302, "/app/"), (bound.status_code, bound.headers["location"]))
        self.assertEqual("ou_zhao", accounts.feishu_id(key))
        # 之后飞书登录就是这个账号
        self.client.cookies.clear()
        again = self.client.get("/admin/oauth/callback", params={"code": "c", "state": state})
        self.assertEqual(302, again.status_code)
        self.assertEqual(key, web_auth.unsign(again.cookies["pm_session"])["open_id"])

    def test_bind_state_must_match_the_session(self):
        key = ops.call("account.create", {"name": "赵六", "project": "719"}, principal("admin"))["open_id"]
        self.enterContext(patch.object(web_auth, "_feishu_identity", AsyncMock(return_value=("ou_zhao", "赵六"))))
        bind = web_auth.sign({"next": "/app/", "bind": key, "exp": time.time() + 60})
        self.assertEqual(400, self.client.get("/admin/oauth/callback",
                                              params={"code": "c", "state": bind}).status_code)
        self.assertIsNone(accounts.feishu_id(key))

    def test_old_admin_callback_without_state_goes_to_admin(self):
        self.enterContext(patch.object(web_auth, "_feishu_identity", AsyncMock(return_value=("pm", "杜莹芳"))))
        response = self.client.get("/admin/oauth/callback", params={"code": "c"})
        self.assertEqual((302, "/admin/"), (response.status_code, response.headers["location"]))
        self.assertEqual("/app/login?next=/admin/", self.client.get("/admin/login").headers["location"])


if __name__ == "__main__":
    unittest.main()
