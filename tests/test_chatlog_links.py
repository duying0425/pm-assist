"""chatlog_links.py：飞书群归入项目——迁移、同步接口、上报语义、开放规则、权限、后台往返。

chatlog-mcp 每分钟 POST /api/chatlog/sync 上报群目录；PM 助理答「登记到启用项目的群 → 项目 →
是否随项目开放」。登记、移除、单独关闭只给本项目的 PM 和管理员（model=False，MCP 不出现）。
"""
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support import db, setup_world

import access  # noqa: E402
import config  # noqa: E402
import key_check  # noqa: E402
import ops  # noqa: E402
import web_admin  # noqa: E402
import chatlog_links  # noqa: E402

SECRET = "svc-chatlog-secret-0123456789abcdef"
CLIENTS = [{"service": "chatlog-mcp", "secret": SECRET},
           {"service": "other-service", "secret": "svc-other-0123456789abcdef"}]

ADMIN, PM, OTHER_PM, MEMBER = "admin", "pm", "other-pm", "member"     # support 建的账号（编号即飞书 open_id）


def web(who):
    return ops.Principal(db.get_user(who), "web")


def thread(chat_id, **extra):
    return {"channel": "feishu", "chat_id": chat_id, "name": "群" + chat_id[-2:], "status": "normal",
            "owners": [PM], "last_ts": 1766000000000, "message_count": 10, "local": "", **extra}


def report(client, *threads, headers=None):
    return client.post("/api/chatlog/sync", json={"threads": list(threads)},
                       headers=headers or {"Authorization": f"Bearer {SECRET}"})


class SyncAuthTests(unittest.TestCase):
    """同步接口：只认 KEY_CHECK_CLIENTS 里允许调 chatlog.sync 的服务。"""

    def setUp(self):
        setup_world(self)
        self.enterContext(patch.object(config, "KEY_CHECK_CLIENTS", CLIENTS))
        app = FastAPI()
        app.include_router(chatlog_links.router)
        self.client = self.enterContext(TestClient(app))

    def test_service_secret(self):
        self.assertEqual(401, report(self.client, headers={"Authorization": "Bearer wrong"}).status_code)
        self.assertEqual(401, self.client.post("/api/chatlog/sync", json={"threads": []}).status_code)
        self.assertEqual(403, report(self.client, headers={"Authorization": f"Bearer {CLIENTS[1]['secret']}"}).status_code)
        self.assertEqual(200, report(self.client).status_code)
        self.assertEqual(400, self.client.post("/api/chatlog/sync", content=b"not json",
                                               headers={"Authorization": f"Bearer {SECRET}"}).status_code)

    def test_bad_thread_fields(self):
        cases = [
            ({"threads": "x"}, "threads 必须是数组"),
            ({"threads": [{"channel": "wecom", "chat_id": "oc_1"}]}, None),   # 不认识的渠道跳过，不拒收整批
            ({"threads": [dict(thread("oc_1"), name="x" * 201)]}, None),   # name 超长截断，照收
            ({"threads": [dict(thread("oc_1"), owners="pm")]}, "owners"),
            ({"threads": [dict(thread("oc_1"), local="maybe")]}, "local"),
            ({"threads": [dict(thread("oc_1"), status="gone")]}, "status"),
            ({"threads": [dict(thread("oc_1"), last_ts="2026")], }, "last_ts"),
            ({"threads": [dict(thread("oc_1"), message_count=-1)]}, "message_count"),
            ({"threads": [{"channel": "feishu", "chat_id": ""}]}, "chat_id"),
        ]
        for body, want in cases:
            with self.subTest(body=str(body)[:60]):
                response = self.client.post("/api/chatlog/sync", json=body,
                                            headers={"Authorization": f"Bearer {SECRET}"})
                if want is None:
                    self.assertEqual(200, response.status_code, response.text)
                else:
                    self.assertEqual(400, response.status_code)
                    self.assertIn(want, response.json()["detail"])
        self.assertEqual(400, self.client.post(
            "/api/chatlog/sync", json={"threads": [thread(f"oc_{i}") for i in range(5001)]},
            headers={"Authorization": f"Bearer {SECRET}"}).status_code)
        self.assertIn("第 2 条", self.client.post(
            "/api/chatlog/sync", json={"threads": [thread("oc_1"), dict(thread("oc_2"), message_count="x")]},
            headers={"Authorization": f"Bearer {SECRET}"}).json()["detail"])
        mixed = self.client.post("/api/chatlog/sync", headers={"Authorization": f"Bearer {SECRET}"},
                                 json={"threads": [thread("oc_7"), dict(thread("oc_8"), channel="wechat")]})
        self.assertEqual(200, mixed.status_code)          # 别的渠道跳过，飞书群照常登记
        self.assertIsNotNone(db.get_chatlog_group("feishu", "oc_7"))
        self.assertIsNone(db.get_chatlog_group("wechat", "oc_8"))


class ReportSemanticsTests(unittest.TestCase):
    """上报语义：整批 upsert、不动 ai_off、消失的群 present=0、链接保留、应答按规则算 open。"""

    def setUp(self):
        setup_world(self)
        self.enterContext(patch.object(config, "KEY_CHECK_CLIENTS", CLIENTS))
        app = FastAPI()
        app.include_router(chatlog_links.router)
        self.client = self.enterContext(TestClient(app))

    def test_upsert_keeps_ai_off_and_marks_missing(self):
        self.assertEqual(200, report(self.client, thread("oc_1"), thread("oc_2")).status_code)
        ops.call("chatlog.link", {"project": "719", "chat_id": "oc_2"}, web(PM))
        ops.call("chatlog.close", {"project": "719", "chat_id": "oc_2", "closed": True}, web(PM))
        # 第二次上报少一个群，改了名，带上 local；threads 只列登记到启用项目的群（oc_1 没登记）
        body = report(self.client, thread("oc_1", name="新名字", local="on")).json()
        self.assertEqual([("oc_2", False)], [(t["chat_id"], t["open"]) for t in body["threads"]])
        self.assertIn("719", body["projects"])
        self.assertEqual(600, body["ttl"])
        oc1 = db.get_chatlog_group("feishu", "oc_1")
        oc2 = db.get_chatlog_group("feishu", "oc_2")
        self.assertEqual(("新名字", True, "on"), (oc1["name"], bool(oc1["present"]), oc1["local"]))
        self.assertEqual((0, 1, PM), (oc2["present"], oc2["ai_off"], oc2["ai_off_by"]))
        self.assertTrue(db.chatlog_link_exists("feishu", "oc_2", "719"))      # 链接保留
        self.assertTrue(db.chatlog_reported_at())

    def test_answer_open_and_projects(self):
        """open 按规则 3：登记到启用项目、项目开关开、没单独关闭。"""
        self.assertEqual(200, report(self.client, thread("oc_1"), thread("oc_2")).status_code)
        ops.call("chatlog.link", {"project": "719", "chat_id": "oc_1"}, web(PM))
        ops.call("chatlog.link", {"project": "other", "chat_id": "oc_2"}, web(ADMIN))   # 管理员登记任何群
        body = report(self.client, thread("oc_1"), thread("oc_2")).json()
        self.assertEqual(["719", "other", "雅迪"], body["projects"])   # 雅迪是种子里的启用项目
        self.assertEqual({"oc_1": False, "oc_2": False}, {t["chat_id"]: t["open"] for t in body["threads"]})
        db.set_setting("chatlog_ai_open", "0")
        db.set_project_setting("719", "chatlog_ai_open", "1", actor=ADMIN)
        body = report(self.client, thread("oc_1"), thread("oc_2")).json()
        self.assertEqual({"oc_1": True, "oc_2": False}, {t["chat_id"]: t["open"] for t in body["threads"]})
        self.assertEqual(["719"], body["threads"][0]["projects"])
        # 单独关闭 → 不开放；链接不在目录里也照样列出（chatlog-mcp 自己忽略）
        ops.call("chatlog.close", {"project": "719", "chat_id": "oc_1", "closed": True}, web(PM))
        db.add_chatlog_link("feishu", "oc_gone", "719", PM)
        body = report(self.client, thread("oc_1"), thread("oc_2")).json()
        by_id = {t["chat_id"]: t for t in body["threads"]}
        self.assertFalse(by_id["oc_1"]["open"])
        self.assertEqual(["719"], by_id["oc_gone"]["projects"])
        self.assertTrue(by_id["oc_gone"]["open"])   # 按规则 3：登记在开着开关的启用项目下、没单独关闭
        # 本地开关不参与 open
        self.assertEqual(200, report(self.client, thread("oc_1", local="off")).status_code)
        body = report(self.client, thread("oc_1", local="on")).json()
        self.assertFalse(next(t for t in body["threads"] if t["chat_id"] == "oc_1")["open"])

    def test_closed_or_default_projects_do_not_open(self):
        self.assertEqual(200, report(self.client, thread("oc_1"), thread("oc_2"), thread("oc_3")).status_code)
        ops.call("chatlog.link", {"project": "719", "chat_id": "oc_1"}, web(PM))
        db.set_project_setting("719", "chatlog_ai_open", "1", actor=ADMIN)
        # 项目停用：不出现在 projects，群不开放
        with db.get_conn() as conn:
            conn.execute("UPDATE projects SET active=0 WHERE name='719'")
        body = report(self.client, thread("oc_1")).json()
        self.assertNotIn("719", body["projects"])
        self.assertEqual([], body["threads"])
        with db.get_conn() as conn:
            conn.execute("UPDATE projects SET active=1 WHERE name='719'")
        # 同一群两个项目，只有一个开 → 开
        db.add_user_project(PM, "other")
        ops.call("chatlog.link", {"project": "other", "chat_id": "oc_1"}, web(PM))
        body = report(self.client, thread("oc_1")).json()
        self.assertEqual((True, ["719", "other"]), (body["threads"][0]["open"], body["threads"][0]["projects"]))


class RegistryTests(unittest.TestCase):
    """迁移 chatlog_links 在 MIGRATIONS 末尾：down 后两表不在，再 up 建回且无 schema 漂移。"""

    def test_migration_round_trip(self):
        self.assertEqual("chatlog_links", db.MIGRATIONS[-1][0])
        db.revert_migration("chatlog_links")
        with closing(sqlite3.connect(db.DB_PATH)) as conn:
            left = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'chatlog%'")]
        self.assertEqual([], left)
        db.init_db()
        problems, _ = db.check_schema(db.get_conn())
        self.assertEqual([], problems)

    def test_fresh_database_has_no_drift(self):
        problems, _ = db.check_schema(db.get_conn())
        self.assertEqual([], problems)

    def setUp(self):
        setup_world(self)


class RuleTests(unittest.TestCase):
    """规则模块：能登记哪些群、effective 的原因；只写一处，供 op 和后台共用。"""

    def setUp(self):
        setup_world(self)
        self.enterContext(patch.object(config, "KEY_CHECK_CLIENTS", CLIENTS))
        app = FastAPI()
        app.include_router(chatlog_links.router)
        self.client = self.enterContext(TestClient(app))

    def test_who_can_register(self):
        self.assertEqual(200, report(self.client, thread("oc_mine"), thread("oc_admin", owners=[ADMIN]),
                                    thread("oc_none", owners=["ou_other"])).status_code)
        mine = db.get_chatlog_group("feishu", "oc_mine")
        admin = db.get_chatlog_group("feishu", "oc_admin")
        none = db.get_chatlog_group("feishu", "oc_none")
        self.assertTrue(chatlog_links.can_register(db.get_user(PM), mine))
        self.assertFalse(chatlog_links.can_register(db.get_user(PM), admin))
        self.assertTrue(chatlog_links.can_register(db.get_user(ADMIN), admin))     # 管理员不限
        self.assertFalse(chatlog_links.can_register(db.get_user(MEMBER), none))
        self.assertFalse(chatlog_links.can_register(db.get_user(MEMBER), mine))    # 成员虽在 owners 里……
        # ^ owners 是飞书 open_id；member 的编号就是 open_id，但成员不是 PM/管理员，能不能登记按 op 判断

    def test_effective_reasons(self):
        self.assertEqual(200, report(self.client, thread("oc_1", local="on"), thread("oc_2", local="off"),
                                    thread("oc_3"), thread("oc_4")).status_code)
        db.add_chatlog_link("feishu", "oc_1", "719", PM)
        db.add_chatlog_link("feishu", "oc_2", "719", PM)
        db.add_chatlog_link("feishu", "oc_3", "719", PM)
        groups = {g["chat_id"]: g for g in db.list_chatlog_groups()}
        self.assertEqual((True, "服务器上单独开放"),
                         chatlog_links.effective(groups["oc_1"], ["719"]))
        self.assertEqual((False, "服务器上单独关闭"),
                         chatlog_links.effective(groups["oc_2"], ["719"]))
        self.assertEqual((False, "所在项目没有打开「对 AI 开放聊天记录」或已关闭"),
                         chatlog_links.effective(groups["oc_3"], ["719"]))
        self.assertEqual((False, "没有归入项目"),
                         chatlog_links.effective(groups["oc_4"], []))
        db.set_project_setting("719", "chatlog_ai_open", "1", actor=ADMIN)
        db.set_chatlog_ai_off("feishu", "oc_3", True, PM)
        groups = {g["chat_id"]: g for g in db.list_chatlog_groups()}
        self.assertEqual((False, "已单独关闭"), chatlog_links.effective(groups["oc_3"], ["719"]))


class OpPermissionTests(unittest.TestCase):
    """登记、移除、单独关闭：本项目的 PM 和管理员；PM 只能登记自己的群；成员不能；「默认」不能。"""

    def setUp(self):
        setup_world(self)
        self.enterContext(patch.object(config, "KEY_CHECK_CLIENTS", CLIENTS))
        app = FastAPI()
        app.include_router(chatlog_links.router)
        self.client = self.enterContext(TestClient(app))
        self.assertEqual(200, report(self.client, thread("oc_mine"), thread("oc_theirs", owners=[OTHER_PM]),
                                    thread("oc_admins", owners=[ADMIN]),
                                    thread("oc_new", last_ts=1766003000000),
                                    thread("oc_old", last_ts=1766001000000),
                                    thread("oc_dead", last_ts=1766002000000, status="dissolved")).status_code)

    def test_link_permissions(self):
        made = ops.call("chatlog.link", {"project": "719", "chat_id": "oc_mine"}, web(PM))
        self.assertEqual({"project": "719", "ref": "feishu:oc_mine", "name": "群ne", "already": False}, made)
        self.assertEqual({"already": True}, {k: v for k, v in ops.call(
            "chatlog.link", {"project": "719", "chat_id": "oc_mine"}, web(PM)).items() if k == "already"})
        ops.call("chatlog.link", {"project": "719", "chat_id": "oc_admins"}, web(ADMIN))     # 管理员登记任何群
        with self.assertRaises(ops.OpError) as caught:
            ops.call("chatlog.link", {"project": "719", "chat_id": "oc_theirs"}, web(PM))
        self.assertEqual("no_permission", caught.exception.code)
        with self.assertRaises(ops.OpError) as caught:
            ops.call("chatlog.link", {"project": "other", "chat_id": "oc_mine"}, web(PM))    # 别人的项目
        self.assertEqual("no_permission", caught.exception.code)
        with self.assertRaises(ops.OpError) as caught:
            ops.call("chatlog.link", {"project": "719", "chat_id": "oc_mine"}, web(MEMBER))  # 成员
        self.assertEqual("no_permission", caught.exception.code)
        with self.assertRaises(ops.OpError) as caught:
            ops.call("chatlog.link", {"project": "默认", "chat_id": "oc_mine"}, web(ADMIN))
        self.assertEqual("not_found", caught.exception.code)
        with self.assertRaises(ops.OpError) as caught:
            ops.call("chatlog.link", {"project": "719", "chat_id": "oc_nobody"}, web(PM))    # 不在目录里
        self.assertEqual("not_found", caught.exception.code)

    def test_close_requires_link_in_that_project(self):
        ops.call("chatlog.link", {"project": "719", "chat_id": "oc_mine"}, web(PM))
        with self.assertRaises(ops.OpError) as caught:
            ops.call("chatlog.close", {"project": "other", "chat_id": "oc_mine", "closed": True}, web(OTHER_PM))
        self.assertEqual("not_found", caught.exception.code)     # 群没登记在 other 下
        closed = ops.call("chatlog.close", {"project": "719", "chat_id": "oc_mine", "closed": True}, web(PM))
        self.assertEqual({"project": "719", "ref": "feishu:oc_mine", "closed": True}, closed)
        self.assertTrue(db.get_chatlog_group("feishu", "oc_mine")["ai_off"])
        ops.call("chatlog.close", {"project": "719", "chat_id": "oc_mine", "closed": False}, web(PM))
        self.assertEqual(0, db.get_chatlog_group("feishu", "oc_mine")["ai_off"])
        ops.call("chatlog.unlink", {"project": "719", "chat_id": "oc_mine"}, web(PM))
        self.assertFalse(db.chatlog_link_exists("feishu", "oc_mine", "719"))
        with self.assertRaises(ops.OpError) as caught:
            ops.call("chatlog.unlink", {"project": "719", "chat_id": "oc_mine"}, web(PM))
        self.assertEqual("not_found", caught.exception.code)

    def test_groups_view(self):
        ops.call("chatlog.link", {"project": "719", "chat_id": "oc_mine"}, web(PM))
        ops.call("chatlog.link", {"project": "other", "chat_id": "oc_theirs"}, web(OTHER_PM))
        view = ops.call("chatlog.groups", {"project": "719"}, web(PM))
        self.assertEqual("719", view["project"])
        self.assertFalse(view["open"])
        self.assertIsNotNone(view["synced_at"])
        self.assertEqual(["oc_mine"], [g["chat_id"] for g in view["groups"]])
        self.assertIn("projects", view["groups"][0])
        self.assertIn("reason", view["groups"][0])
        # 候选：本人能登记、还没登记到本项目的群，按最后消息时间倒序，已解散的排后面
        self.assertEqual(["oc_new", "oc_old", "oc_dead"], [g["chat_id"] for g in view["candidates"]])
        self.assertNotIn("projects", view["candidates"][0])
        empty = ops.call("chatlog.groups", {"project": "other"}, web(OTHER_PM))
        self.assertEqual(["oc_theirs"], [g["chat_id"] for g in empty["groups"]])
        self.assertEqual([], empty["candidates"])   # 本项目已登记 oc_theirs，其余不是本人名下的群


class WebRoundTripTests(unittest.TestCase):
    """后台四个接口的往返 + op_log；PM 只能管自己的项目（别的项目 403）。"""

    def setUp(self):
        setup_world(self)
        self.enterContext(patch.object(config, "KEY_CHECK_CLIENTS", CLIENTS))
        self.enterContext(patch("background.spawn"))
        app = FastAPI()
        app.include_router(web_admin.router)
        app.include_router(chatlog_links.router)
        self.client = self.enterContext(TestClient(app))

    def login(self, who):
        import time
        import web_auth
        user = db.get_user(who)
        self.client.cookies.set("pm_session", web_auth.sign(
            {"open_id": who, "name": user["name"], "role": user["role"], "exp": time.time() + 60}))

    def call(self, method, path, status=200, **kwargs):
        response = self.client.request(method, "/admin/api" + path, **kwargs)
        self.assertEqual(status, response.status_code, response.text)
        return response.json()

    def test_round_trip_and_audit(self):
        self.assertEqual(200, report(self.client, thread("oc_1"), thread("oc_admins", owners=[ADMIN])).status_code)
        self.login(PM)
        view = self.call("GET", "/projects/719/chatlog")
        self.assertEqual([], view["groups"])
        self.assertEqual(["oc_1"], [g["chat_id"] for g in view["candidates"]])   # oc_admins 不是 PM 名下的群
        self.call("POST", "/projects/719/chatlog", json={"chat_id": "oc_1"})
        view = self.call("GET", "/projects/719/chatlog")
        self.assertEqual(["oc_1"], [g["chat_id"] for g in view["groups"]])
        self.call("PATCH", "/projects/719/chatlog/oc_1", json={"closed": True})
        self.assertTrue(self.call("GET", "/projects/719/chatlog")["groups"][0]["ai_off"])
        self.call("PATCH", "/projects/719/chatlog/oc_1", json={"closed": False})
        self.call("DELETE", "/projects/719/chatlog/oc_1")
        self.assertEqual([], self.call("GET", "/projects/719/chatlog")["groups"])
        # PM 不能登记别人名下的群，也不能管别的项目
        self.call("POST", "/projects/719/chatlog", 403, json={"chat_id": "oc_admins"})
        self.call("GET", "/projects/other/chatlog", 403)
        # 写操作各有一行 op_log：via=web、project、target 正确
        with db.get_conn() as conn:
            rows = conn.execute("SELECT op, via, actor, project, target FROM op_log ORDER BY id").fetchall()
        self.assertEqual([("chatlog.link", "web", PM, "719", "feishu:oc_1"),
                          ("chatlog.close", "web", PM, "719", "feishu:oc_1"),
                          ("chatlog.close", "web", PM, "719", "feishu:oc_1"),
                          ("chatlog.unlink", "web", PM, "719", "feishu:oc_1")],
                         [tuple(r) for r in rows])

    def test_admin_registers_any_group(self):
        self.assertEqual(200, report(self.client, thread("oc_admins", owners=[ADMIN])).status_code)
        self.login(ADMIN)
        self.call("POST", "/projects/719/chatlog", json={"chat_id": "oc_admins"})
        self.assertEqual(["oc_admins"], [g["chat_id"] for g in self.call("GET", "/projects/719/chatlog")["groups"]])

    def test_member_is_refused(self):
        db.upsert_user("member", role="member", status="active")
        self.login(MEMBER)
        self.call("GET", "/projects/719/chatlog", 403)     # staff_user 就拦了成员

    def test_never_synced_note(self):
        self.login(PM)
        view = self.call("GET", "/projects/719/chatlog")
        self.assertIsNone(view["synced_at"])
        self.assertIn("chatlog-mcp", view["note"])


if __name__ == "__main__":
    unittest.main()
