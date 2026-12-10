"""后台按项目收权限：PM 只看、只改自己负责的项目；角色和状态每次按库里的账号判断。"""
import time
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support import setup_world, web_admin
import db


class AdminScopeTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)  # 项目 719 / other；admin、pm(719)、other-pm(other)、member(719)
        app = FastAPI()
        app.include_router(web_admin.router)
        self.client = self.enterContext(TestClient(app))
        self.mine = db.add_fact("risk", "719 的风险", "", project="719")
        self.theirs = db.add_fact("risk", "other 的风险", "", project="other")
        self.my_todo = db.add_todo("719 的待办", project="719")
        self.their_todo = db.add_todo("other 的待办", project="other")

    def login(self, oid="pm", role="pm"):
        self.client.cookies.set("pm_session", web_admin._make_session(
            {"open_id": oid, "name": oid, "role": role, "exp": time.time() + 60}))

    def call(self, method, path, status=200, **kwargs):
        response = self.client.request(method, "/admin/api" + path, **kwargs)
        self.assertEqual(status, response.status_code, response.text)
        return response.json()

    def test_pm_lists_only_own_projects(self):
        self.login()
        self.assertEqual(["719"], [p["name"] for p in self.call("GET", "/projects")])
        self.assertEqual({"719"}, {f["project"] for f in self.call("GET", "/facts")})
        self.assertEqual({"719"}, {t["project"] for t in self.call("GET", "/todos")})
        self.call("GET", "/facts?project=other", 403)
        self.call("GET", "/todos?project=other", 403)
        me = self.call("GET", "/me")
        self.assertEqual(("pm", ["719"]), (me["role"], me["projects"]))
        # 另外加入的项目也算自己的
        db.add_user_project("pm", "other")
        self.assertEqual({"719", "other"}, {f["project"] for f in self.call("GET", "/facts")})
        self.assertEqual(["719", "other"], self.call("GET", "/me")["projects"])

    def test_admin_sees_everything(self):
        self.login("admin", "super_admin")
        self.assertEqual({"719", "other"}, {f["project"] for f in self.call("GET", "/facts")})
        self.assertEqual({"719", "other"}, {t["project"] for t in self.call("GET", "/todos")})
        self.assertEqual(2, len([u for u in self.call("GET", "/users") if u["role"] == "pm"]))
        self.call("POST", "/facts", json={"type": "risk", "title": "x", "project": "other"})

    def test_pm_cannot_write_other_projects(self):
        self.login()
        self.call("PATCH", f"/facts/{self.theirs}", 403, json={"title": "改掉"})
        self.call("DELETE", f"/facts/{self.theirs}", 403)
        self.call("PATCH", f"/todos/{self.their_todo}", 403, json={"status": "done"})
        self.call("POST", "/facts", 403, json={"type": "risk", "title": "x", "project": "other"})
        self.call("POST", "/todos", 403, json={"title": "x", "project": "other"})
        self.assertEqual(("other 的风险", "active"), tuple(db.get_fact(self.theirs)[k] for k in ("title", "status")))
        self.assertEqual("open", db.get_todo(self.their_todo)["status"])
        self.assertEqual(2, len(db.list_todos(status=None)))

    def test_pm_writes_own_project_and_project_is_required(self):
        self.login()
        fid = self.call("POST", "/facts", json={"type": "milestone", "title": "样车", "project": "719"})["id"]
        self.assertEqual("719", db.get_fact(fid)["project"])
        self.call("PATCH", f"/facts/{fid}", json={"title": "样车交付", "owner": "张三"})
        self.assertEqual(("样车交付", "张三"), (db.get_fact(fid)["title"], db.get_fact(fid)["owner"]))
        self.call("DELETE", f"/facts/{fid}")
        self.assertEqual("archived", db.get_fact(fid)["status"])
        tid = self.call("POST", "/todos", json={"title": "联调", "project": "719"})["id"]
        self.call("PATCH", f"/todos/{tid}", json={"status": "done"})
        self.assertEqual("done", db.get_todo(tid)["status"])
        # 项目必填，不再默认写进已关闭的「默认」；条目不能悄悄换项目；类型和标题要对
        self.assertEqual("请选择项目。", self.call("POST", "/todos", 400, json={"title": "x"})["detail"])
        self.assertIn("不存在或已关闭", self.call("POST", "/facts", 400,
                                              json={"type": "risk", "title": "x", "project": "默认"})["detail"])
        self.call("PATCH", f"/todos/{tid}", 400, json={"project": "other"})
        self.call("POST", "/facts", 400, json={"type": "report", "title": "x", "project": "719"})
        self.call("POST", "/facts", 400, json={"type": "risk", "title": " ", "project": "719"})
        self.call("PATCH", f"/facts/{self.mine}", json={"project": "719", "priority": "high"})  # 同一个项目照常改
        self.assertEqual("high", db.get_fact(self.mine)["priority"])

    def test_users_assumptions_stats_and_logs(self):
        db.add_user_project("other-pm", "719")
        self.login()
        users = {u["open_id"]: u for u in self.call("GET", "/users")}
        self.assertEqual({"pm", "member", "other-pm"}, set(users))  # 另外加入 719 的人也在
        self.assertEqual(["other", "719"], users["other-pm"]["projects"])
        self.call("PATCH", "/users/member", 403, json={"role": "pm"})
        self.call("GET", "/logs", 403)

        db.add_assumption("部门铁律", "", scope="dept")
        db.add_assumption("719 约定", "", scope="project", scope_ref="719")
        db.add_assumption("other 约定", "", scope="project", scope_ref="other")
        rows = {a["title"]: a["id"] for a in self.call("GET", "/assumptions")}
        self.assertEqual({"部门铁律", "719 约定"}, set(rows))
        self.call("POST", "/assumptions", 403, json={"title": "x", "scope": "dept"})
        self.call("POST", "/assumptions", 403, json={"title": "x", "scope": "project", "scope_ref": "other"})
        self.call("PATCH", f"/assumptions/{rows['部门铁律']}", 403, json={"title": "改"})
        self.call("PATCH", f"/assumptions/{rows['719 约定']}", 403, json={"scope": "global"})
        self.call("POST", "/assumptions", json={"title": "交付节奏", "scope": "project", "scope_ref": "719"})
        self.call("PATCH", f"/assumptions/{rows['719 约定']}", json={"title": "719 新约定"})
        self.call("DELETE", f"/assumptions/{rows['719 约定']}")
        self.assertEqual(0, db.get_assumption(rows["719 约定"])["active"])
        self.assertEqual("部门铁律", db.get_assumption(rows["部门铁律"])["title"])

        stats = self.call("GET", "/stats")
        self.assertEqual((1, None), (stats["project_count"], stats["conv_chat_count"]))
        self.assertEqual([{"type": "risk", "cnt": 1}], stats["facts"])
        self.assertEqual([{"status": "open", "cnt": 1}], stats["todos"])
        self.login("admin", "super_admin")
        stats = self.call("GET", "/stats")
        self.assertEqual((len(db.list_projects()), 2), (stats["project_count"], stats["facts"][0]["cnt"]))
        self.assertIsNotNone(stats["conv_chat_count"])

    def test_admin_edits_users_with_checks(self):
        self.login("admin", "super_admin")
        self.call("PATCH", "/users/member", json={"role": "pm", "project": "719"})
        self.assertEqual("pm", db.get_user("member")["role"])
        self.call("PATCH", "/users/member", 400, json={"role": "boss"})
        self.call("PATCH", "/users/member", 400, json={"project": "默认"})
        self.call("PATCH", "/users/nobody", 404, json={"role": "pm"})
        self.call("PATCH", "/users/admin", 400, json={"role": "pm"})  # 不能自己把自己降级
        self.call("PATCH", "/users/admin", json={"name": "管理员", "role": "super_admin", "status": "active"})
        self.assertEqual("super_admin", db.get_user("admin")["role"])

    def test_session_role_is_rechecked_against_the_database(self):
        self.login()
        db.update_user("pm", status="inactive")
        self.call("GET", "/facts", 403)
        self.call("GET", "/me", 403)
        db.update_user("pm", status="active", role="member")
        self.call("GET", "/todos", 403)
        # 会话里写着 PM、库里已升为管理员：按库里的算
        db.update_user("pm", role="super_admin")
        self.assertEqual({"719", "other"}, {f["project"] for f in self.call("GET", "/facts")})
        self.call("GET", "/logs")
        self.assertEqual(401, self.client.get("/admin/api/facts", cookies={"pm_session": "x"}).status_code)


if __name__ == "__main__":
    unittest.main()
