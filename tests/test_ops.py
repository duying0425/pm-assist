"""操作层（ops.py、ops_ledger.py）：检索范围、权限、审计，以及命令、卡片按钮都走同一套操作。"""
import asyncio
import unittest

from support import setup_world
import db
import ledger_cards
import main
import ops


def command(who, project, chat_type="p2p"):
    return ops.Principal(db.get_user(who), "command", chat_type, project)


class ScopeTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)  # 项目 719 / other；admin、pm(719)、other-pm(other)、member(719)
        db.add_user_project("pm", "other")
        self.mine = db.add_todo("719 待办", project="719")
        self.there = db.add_todo("other 待办", project="other")

    def query(self, principal, **args):
        return ops.call("todo.query", args, principal)

    def test_current_project_names_what_was_not_searched(self):
        found = self.query(ops.Principal(db.get_user("pm"), "agent", "p2p", "719"))
        self.assertEqual((["719"], ["other"]), (found["projects"], found["not_searched"]))
        self.assertEqual([self.mine], [t["id"] for t in found["items"]])

    def test_all_my_projects_and_a_named_project(self):
        pm = ops.Principal(db.get_user("pm"), "agent", "p2p", "719")
        everything = self.query(pm, scope="all")
        self.assertEqual({self.mine, self.there}, {t["id"] for t in everything["items"]})
        self.assertNotIn("not_searched", everything)
        self.assertEqual([self.there], [t["id"] for t in self.query(pm, project="other")["items"]])
        with self.assertRaises(ops.OpError) as caught:
            self.query(ops.Principal(db.get_user("other-pm"), "agent", "p2p", "other"), project="719")
        self.assertEqual("no_permission", caught.exception.code)

    def test_a_group_only_sees_its_bound_project(self):
        group = ops.Principal(db.get_user("pm"), "command", "group", "719")
        self.assertEqual(["719"], ops.call("fact.query", {"scope": "all"}, group)["projects"])
        with self.assertRaises(ops.OpError) as caught:
            ops.call("fact.query", {"project": "other"}, group)
        self.assertEqual("no_permission", caught.exception.code)
        # 对话在群里按成员视角：待办和风险都不给
        with self.assertRaises(ops.OpError):
            self.query(ops.Principal(db.get_user("pm"), "agent", "group", "719"))

    def test_unbound_users_are_told_to_bind(self):
        db.update_user("member", project="")
        with self.assertRaises(ops.OpError) as caught:
            ops.call("fact.query", {}, ops.Principal(db.get_user("member"), "agent", "p2p", "__unbound__"))
        self.assertEqual("not_bound", caught.exception.code)

    def test_ids_are_accepted_with_their_prefix(self):
        found = self.query(ops.Principal(db.get_user("pm"), "agent", "p2p", "719"), id=f"#T{self.mine}")
        self.assertEqual("719 待办", found["items"][0]["title"])


class WriteTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        self.risk = db.add_fact("risk", "供应风险", "", project="719")
        self.elsewhere = db.add_fact("risk", "别处风险", "", project="other")

    def test_writes_are_audited_with_who_and_where(self):
        made = ops.call("todo.add", {"title": "跟进", "source_fact_id": self.risk}, command("pm", "719"))
        ops.call("todo.update", {"id": made["id"], "status": "done"}, command("pm", "719"))
        log = db.list_op_log("719")
        self.assertEqual(["todo.update", "todo.add"], [row["op"] for row in log])
        self.assertEqual(("command", "pm", f"#T{made['id']}"), (log[0]["via"], log[0]["actor"], log[0]["target"]))

    def test_links_and_items_stay_inside_the_project(self):
        with self.assertRaises(ops.OpError) as caught:
            ops.call("todo.add", {"title": "x", "source_fact_id": self.elsewhere}, command("pm", "719"))
        self.assertEqual(f"找不到风险 #{self.elsewhere}", caught.exception.message)
        with self.assertRaises(ops.OpError):
            ops.call("fact.update", {"id": self.elsewhere, "owner": "张三"}, command("pm", "719"))
        with self.assertRaises(ops.OpError) as caught:
            ops.call("fact.update", {"id": self.risk, "project": "other"}, command("pm", "719"))
        self.assertEqual("invalid_argument", caught.exception.code)
        self.assertEqual("", db.get_fact(self.elsewhere)["owner"])

    def test_field_checks_name_the_problem(self):
        with self.assertRaises(ops.OpError) as caught:
            ops.call("todo.add", {"title": " "}, command("pm", "719"))
        self.assertIn("标题", caught.exception.message)
        with self.assertRaises(ops.OpError):
            ops.call("fact.add", {"type": "report", "title": "x"}, command("pm", "719"))

    def test_only_admins_delete(self):
        with self.assertRaises(ops.OpError) as caught:
            ops.call("fact.delete", {"id": self.risk}, command("pm", "719"))
        self.assertEqual("no_permission", caught.exception.code)
        ops.call("fact.delete", {"id": self.risk}, command("admin", None))
        self.assertIsNone(db.get_fact(self.risk))


class SurfaceTests(unittest.TestCase):
    """命令、旧的 /admin 条目命令和卡片按钮都落到同样的操作上。"""

    def setUp(self):
        setup_world(self)
        self.risk = db.add_fact("risk", "供应风险", "", project="719")
        self.todo = db.add_todo("跟进供应", project="719", source_fact_id=self.risk)

    def test_risk_commands(self):
        pm = command("pm", "719")
        self.assertIn(f"已关闭 #{self.risk}", main._handle_admin_risk(["close", str(self.risk)], pm))
        self.assertEqual("resolved", db.get_fact(self.risk)["status"])
        self.assertIn("已新增", main._handle_admin_risk(["add", "dependency", "high", "接口", "延期", "|", "等对方"], pm))
        added = db.list_facts("dependency", project="719")[0]
        self.assertEqual(("接口 延期", "等对方", "high"), (added["title"], added["body"], added["priority"]))
        main._handle_admin_risk(["add", "issue", "high", "连不上"], pm)                # 不认得的类型记成风险问题
        self.assertEqual("连不上", db.list_facts("risk", project="719")[-1]["title"])

    def test_legacy_admin_entry_commands_are_fact_commands(self):
        db.update_user("admin", project="719")
        self.assertIn("已归档", main._handle_admin(f"/admin disable {self.risk}", "admin", "719"))
        self.assertEqual("archived", db.get_fact(self.risk)["status"])
        self.assertIn("（719）", main._handle_admin("/admin add note 笔记 供货慢", "admin", "719"))
        note = db.list_facts("knowledge", project="719")[0]
        self.assertEqual(("笔记", "供货慢"), (note["title"], note["body"]))

    def test_detail_buttons_show_the_card_to_whoever_got_it(self):
        risk = ledger_cards.detail({"action": "view_risk_detail", "id": self.risk}, "member", "", None)
        self.assertIn(f"#T{self.todo}", str(risk["card"]))
        missing = ledger_cards.detail({"action": "view_milestone_detail", "id": self.risk}, "member", "", None)  # 不是里程碑
        self.assertEqual("error", missing["toast"]["type"])
        todo = ledger_cards.detail({"action": "view_todo_detail", "id": self.todo}, "member", "", None)
        self.assertIn("供应风险", str(todo["card"]))

    def test_todo_command_round_trip(self):
        pm = command("pm", "719")
        self.assertIn("已新增待办", main._handle_todo(f"/todo 联调 risk {self.risk}", pm))
        self.assertIn("priority", main._handle_todo(f"/todo update {self.todo} priority 紧急", pm))
        self.assertIn("已完成", main._handle_todo(f"/todo done {self.todo}", pm))
        self.assertIn(f"找不到待办 #T{self.todo}", main._handle_todo(f"/todo show {self.todo}", command("other-pm", "other")))


if __name__ == "__main__":
    unittest.main()
