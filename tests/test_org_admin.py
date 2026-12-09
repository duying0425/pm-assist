"""后台组织结构页：接口只给已启用的管理员，规则和 /admin org 命令共用 people.py 的同一套判断。"""
import time
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support import main, setup_world, web_admin
import db
import people


class OrgAdminApiTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        app = FastAPI()
        app.include_router(web_admin.router)
        self.client = self.enterContext(TestClient(app))

    def login(self, oid="admin", role="super_admin"):
        self.client.cookies.set("pm_session", web_admin._make_session(
            {"open_id": oid, "name": oid, "role": role, "exp": time.time() + 60}))

    def add(self, type_, name, parent=None, status=200):
        response = self.client.post("/admin/api/org", json={"type": type_, "name": name, "parent_id": parent})
        self.assertEqual(status, response.status_code, response.text)
        return response.json()

    def patch(self, node_id, status=200, **change):
        response = self.client.patch(f"/admin/api/org/{node_id}", json=change)
        self.assertEqual(status, response.status_code, response.text)
        return response.json()

    def ids(self):
        return {row["name"]: row["id"] for row in db.list_org_units()}

    def tree(self):
        data = self.client.get("/admin/api/org").json()
        return data, {row["name"]: row for row in data["nodes"]}

    def build(self):
        self.login()
        self.add("单位", "本田")
        honda = self.ids()["本田"]
        self.add("dept", "采购部", honda)
        self.add("部门", "采购一科", self.ids()["采购部"])
        self.add("人员", "张三", self.ids()["采购一科"])
        self.add("company", "我方公司")
        self.add("person", "赵工", self.ids()["我方公司"])
        db.upsert_person("ou_wang", "王五")  # cached from a Feishu mention, not placed yet
        return self.ids()

    def test_tree_lists_levels_unplaced_and_reporting_lines(self):
        ids = self.build()
        self.patch(ids["张三"], manager_id=ids["赵工"], title="采购专员", aliases="小张，张工")
        data, nodes = self.tree()
        self.assertEqual(["本田", "我方公司"], [nodes_name(data, branch["id"]) for branch in data["tree"]])
        honda = data["tree"][0]
        self.assertEqual("采购部", nodes_name(data, honda["children"][0]["id"]))
        self.assertEqual("张三", nodes_name(data, honda["children"][0]["children"][0]["children"][0]["id"]))
        self.assertEqual([ids["王五"]], data["loose"])
        zhang = nodes["张三"]
        self.assertEqual(("本田 / 采购部 / 采购一科", "采购专员", "赵工", ["小张", "张工"]),
                         (zhang["path"], zhang["title"], zhang["manager"], zhang["aliases"]))
        self.assertEqual(["张三"], nodes["赵工"]["reports"])
        self.assertTrue(nodes["王五"]["linked"])
        self.assertEqual({"单位", "部门", "团队", "岗位", "人员"}, {t["label"] for t in data["types"]})
        # the Feishu command reads the same data
        self.assertIn("张三 #{}　采购专员 · 上级 赵工".format(ids["张三"]), main._handle_admin("/admin org list"))
        self.assertEqual({"张三", "小张", "张工"}, people.names_for("小张"))

    def test_move_rename_and_rules_shared_with_the_command(self):
        ids = self.build()
        moved = self.patch(ids["王五"], parent_id=ids["采购部"])["messages"]
        self.assertEqual([f"✓ 「王五」#{ids['王五']} 已移到 本田 / 采购部"], moved)
        detail = self.patch(ids["采购部"], status=400, parent_id=ids["采购一科"])["detail"]
        self.assertIn("不能把它挂到自己的下级", detail)
        self.assertIn("不能挂在人员下面", self.patch(ids["采购一科"], status=400, parent_id=ids["张三"])["detail"])
        self.assertIn("不能挂在自己下面", self.patch(ids["采购部"], status=400, parent_id=ids["采购部"])["detail"])
        self.assertIn("只有人员有上级", self.patch(ids["采购部"], status=400, manager_id=ids["张三"])["detail"])
        self.patch(ids["张三"], manager_id=ids["王五"])
        self.assertIn("不能再设为其上级", self.patch(ids["王五"], status=400, manager_id=ids["张三"])["detail"])
        self.assertIn("不能把自己设为上级", self.patch(ids["张三"], status=400, manager_id=ids["张三"])["detail"])
        self.assertIn("没有编号 #9999", self.patch(ids["张三"], status=400, manager_id=9999)["detail"])
        # a rejected request changes nothing, even the fields that were fine on their own
        self.patch(ids["采购一科"], status=400, name="采购二科", parent_id=ids["张三"])
        self.assertIn("采购一科", self.ids())
        self.assertEqual(["✓ 「采购一科」#{} 已改名为「采购二科」".format(ids["采购一科"])],
                         self.patch(ids["采购一科"], name="  采购二科 ")["messages"])
        self.add("部门", "采购二科", ids["本田"])
        clash = self.patch(ids["采购一科"], status=400, parent_id=ids["本田"])
        self.assertIn("下已有部门「采购二科」", clash["detail"])
        self.assertIn("名称不能为空", self.patch(ids["采购一科"], status=400, name=" ")["detail"])
        self.assertIn("名称不能为空", self.patch(ids["采购一科"], status=400, name=None)["detail"])
        self.assertEqual([], self.patch(ids["采购一科"], name="采购二科")["messages"])
        # names of people linked to Feishu follow Feishu; aliases are the way to add other names
        self.assertIn("请加别名", self.patch(ids["王五"], status=400, name="王老五")["detail"])
        self.assertEqual(["✓ 已清空 张三 的上级"], self.patch(ids["张三"], manager_id=None)["messages"])
        self.assertIn("职务设为「采购专员」", self.patch(ids["张三"], title="采购专员")["messages"][0])
        self.assertEqual(["✓ 已清空 张三 的职务"], self.patch(ids["张三"], title="")["messages"])
        # moving a person to the top level puts them back among the unplaced
        self.assertIn("已移到 未归属", self.patch(ids["王五"], parent_id=None)["messages"][0])
        self.assertIn(ids["王五"], self.tree()[0]["loose"])

    def test_add_places_an_unplaced_person_and_remove_needs_an_empty_node(self):
        ids = self.build()
        self.assertIn("没有新建", self.add("人员", "王五", ids["采购部"])["message"])
        self.assertEqual(1, sum(row["name"] == "王五" for row in db.list_org_units()))
        self.assertIn("下已有部门「采购一科」", self.add("部门", "采购一科", ids["采购部"], status=400)["detail"])
        self.assertIn("没有「科室」这种类型", self.add("科室", "质量科", ids["本田"], status=400)["detail"])
        self.assertIn("不能挂在人员下面", self.add("人员", "新人", ids["张三"], status=400)["detail"])
        self.assertIn("没有编号 #9999", self.add("部门", "新部门", 9999, status=400)["detail"])
        self.patch(ids["张三"], manager_id=ids["王五"])
        response = self.client.delete(f"/admin/api/org/{ids['采购一科']}")
        self.assertEqual(400, response.status_code)
        self.assertIn("下面还有 1 个节点", response.json()["detail"])
        response = self.client.delete(f"/admin/api/org/{ids['王五']}")
        self.assertEqual(200, response.status_code)
        self.assertIn("张三 的上级已清空", response.json()["message"])
        self.assertNotIn("王五", self.tree()[1])
        self.assertEqual(400, self.client.delete(f"/admin/api/org/{ids['王五']}").status_code)

    def test_only_active_admins(self):
        self.assertEqual(401, self.client.get("/admin/api/org").status_code)
        self.login("pm", role="pm")
        self.assertEqual(403, self.client.get("/admin/api/org").status_code)
        self.assertEqual(403, self.client.post("/admin/api/org", json={"type": "单位", "name": "x"}).status_code)
        db.update_user("admin", role="pm")
        self.login("admin")  # 会话里还写着管理员
        self.assertEqual(403, self.client.post("/admin/api/org", json={"type": "单位", "name": "x"}).status_code)
        self.assertEqual(403, self.client.patch("/admin/api/org/1", json={"name": "x"}).status_code)
        self.assertEqual(403, self.client.delete("/admin/api/org/1").status_code)
        self.assertEqual([], db.list_org_units())


def nodes_name(data, node_id):
    return next(row["name"] for row in data["nodes"] if row["id"] == node_id)


if __name__ == "__main__":
    unittest.main()
