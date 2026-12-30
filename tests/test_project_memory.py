"""「项目记忆」页和五类事项（fact_kinds.py）：待办和事项合在一页，底下仍分开存；新记的归五类只对打开了的项目生效。"""
import re
import time
import unittest
from datetime import date

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support import ai_client, setup_world, web_admin  # noqa: F401
import absorb
import agent
import db
import fact_kinds
import feishu
import ledger
import ops
import settings


class PageTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        app = FastAPI()
        app.include_router(web_admin.router)
        self.client = self.enterContext(TestClient(app))
        self.login()

    def login(self, oid="pm", role="pm"):
        self.client.cookies.set("pm_session", web_admin._make_session(
            {"open_id": oid, "name": oid, "role": role, "exp": time.time() + 60}))

    def call(self, method, path, status=200, **kwargs):
        response = self.client.request(method, "/admin/api" + path, **kwargs)
        self.assertEqual(status, response.status_code, response.text)
        return response.json()

    def items(self, query=""):
        return {row["ref"]: row for row in self.call("GET", "/memory" + query)["items"]}

    def test_every_type_has_a_kind_and_old_entries_stay_visible(self):
        self.assertEqual(set(ledger.FACT_TYPES), {name for kind in fact_kinds.KINDS for name in kind.types})
        made = {name: db.add_fact(name, name, "", project="719") for name in ledger.FACT_TYPES}
        db.update_fact(made["issue"], status="resolved")
        items = self.items()
        self.assertEqual({"risk": "risk", "issue": "risk", "blocker": "risk", "dependency": "dependency", "milestone": "milestone",
                          "decision": "decision", "process": "knowledge", "knowledge": "knowledge", "team": "knowledge",
                          "client": "knowledge", "org": "knowledge"},
                         {name: items[f"F{number}"]["kind"] for name, number in made.items()})
        self.assertEqual("resolved", items[f"F{made['issue']}"]["status"])      # 各状态都给，页面自己筛
        self.assertEqual("issue", db.get_fact(made["issue"])["type"])           # 看一眼不改数据

    def test_todos_sit_under_what_they_are_for(self):
        risk = db.add_fact("risk", "样机晚到", "", project="719")
        wait = db.add_fact("dependency", "等接口文件", "", project="719")
        node = db.add_fact("milestone", "联调完成", "", project="719")
        theirs = db.add_fact("risk", "别处的", "", project="other")
        filled = db.add_todo("问发货日期", f"顺带看 F{wait}", project="719", source_fact_id=risk)     # 填了的按填的算
        planned = db.add_todo("排人", project="719", plan_id=node)
        named = db.add_todo("催文件", f"落实F{wait}/F{risk}，和 F{theirs}、T{filled} 无关", project="719")
        db.update_todo(named, status="done")
        plain = db.add_todo("改计划表", f"PDF{risk}、F{risk}A 不是编号", project="719")
        items = self.items()
        self.assertEqual([[f"F{risk}"], [f"F{node}"], [f"F{wait}", f"F{risk}"], []],
                         [items[f"T{number}"]["facts"] for number in (filled, planned, named, plain)])
        self.assertEqual([False, False, True, False],
                         [items[f"T{number}"]["by_text"] for number in (filled, planned, named, plain)])
        self.assertEqual([[f"T{filled}", f"T{named}"], [f"T{named}"], [f"T{planned}"]],
                         [sorted(items[f"F{number}"]["todos"]) for number in (risk, wait, node)])
        self.assertIsNone(db.get_todo(named)["source_fact_id"])                 # 认出来的只在页面上，不写回去

    def test_pm_sees_and_links_only_inside_their_project(self):
        mine = db.add_fact("decision", "只做中文", "", project="719")
        theirs = db.add_fact("risk", "别处的", "", project="other")
        db.add_todo("别处的待办", project="other")
        self.assertEqual({"719"}, {row["project"] for row in self.items().values()})
        self.call("GET", "/memory?project=other", 403)
        todo = self.call("POST", "/todos", json={"title": "改文案", "project": "719"})["id"]
        self.call("PATCH", f"/todos/{todo}", json={"source_fact_id": mine, "plan_id": 0})
        self.assertEqual((mine, None), tuple(db.get_todo(todo)[key] for key in ("source_fact_id", "plan_id")))
        self.call("PATCH", f"/todos/{todo}", 404, json={"source_fact_id": theirs})
        self.call("PATCH", f"/todos/{todo}", json={"title": "改中文文案"})        # 没提关联的不动它
        self.assertEqual(mine, db.get_todo(todo)["source_fact_id"])
        self.call("PATCH", f"/todos/{todo}", json={"source_fact_id": 0})
        self.assertIsNone(db.get_todo(todo)["source_fact_id"])
        db.update_user("pm", role="member")
        self.call("GET", "/memory", 403)

    def test_overview_counts_by_kind(self):
        for type_ in ("risk", "blocker", "team"):
            db.add_fact(type_, type_, "", project="719")
        db.update_todo(db.add_todo("做完的", project="719"), status="done")
        db.add_todo("没做的", project="719")
        self.assertEqual({"待办": 1, "风险问题": 2, "依赖": 0, "里程碑": 0, "决策": 0, "项目知识": 1},
                         {kind["label"]: kind["cnt"] for kind in self.call("GET", "/stats")["kinds"]})

    def test_page_has_one_tab_and_a_colour_for_each_kind(self):
        page = web_admin._HTML.read_text(encoding="utf-8")
        self.assertIn('data-tab="memory"', page)
        self.assertNotRegex(page, r'data-tab="(facts|todos)"')
        colours = re.search(r"const KIND_S = \{(.*)\};", page)[1]
        self.assertEqual({kind["name"] for kind in fact_kinds.described()}, set(re.findall(r"(\w+):\[", colours)))
        # 飞书卡片里的旧链接（?tab=facts&edit=12、?tab=todos&edit=31）还要能打开
        self.assertIn("{facts:'F',todos:'T'}", page)


class FiveKindsTests(unittest.TestCase):
    """项目打开 memory_five_kinds 以后新记的；没打开的（other）一切照旧。"""

    def setUp(self):
        setup_world(self)
        settings.update("memory_five_kinds", "1", "admin", project="719")

    def new(self, project="719", **item):
        return ledger.from_proposal({"title": "新的", **item}, project)

    def test_new_facts_fall_into_the_five_kinds(self):
        kinds = {name: self.new(kind="new_fact", type=name).payload["type"] for name in ledger.FACT_TYPES}
        self.assertEqual({"risk": "risk", "issue": "risk", "blocker": "risk", "dependency": "dependency", "milestone": "milestone",
                          "decision": "decision", "process": "process", "knowledge": "knowledge", "team": "knowledge",
                          "client": "knowledge", "org": "knowledge"}, kinds)
        # 归类不会让原来看不到的人看到：成员和群聊能不能查，和原来的类型一样
        import access
        open_ = set(access.fact_dimensions(db.get_user("member"), "p2p"))
        for before, after in kinds.items():
            self.assertEqual(db.TYPE_TO_DIMENSION[before] in open_, db.TYPE_TO_DIMENSION[after] in open_, before)
        with self.assertRaisesRegex(ValueError, "type 取值"):
            self.new(kind="new_fact", type="report")
        self.assertEqual("blocker", self.new("other", kind="new_fact", type="blocker").payload["type"])
        pm = ops.Principal(db.get_user("pm"), "command", project="719")
        self.assertEqual("risk", ops.call("fact.add", {"type": "issue", "title": "连不上"}, pm)["item"]["type"])
        there = ops.Principal(db.get_user("other-pm"), "command", project="other")
        self.assertEqual("issue", ops.call("fact.add", {"type": "issue", "title": "连不上"}, there)["item"]["type"])

    def test_similar_entries_are_compared_across_the_kind(self):
        for project in ("719", "other"):
            db.add_fact("issue", "测试环境经常断网", "", project=project)
        change = {"kind": "new_fact", "type": "blocker", "title": "测试环境经常断网"}
        self.assertIsNotNone(ledger.similar(self.new(**change), "719"))
        self.assertIsNone(ledger.similar(self.new("other", **change), "other"))

    def test_new_todos_are_linked_when_they_name_one_entry(self):
        risk = db.add_fact("risk", "样机晚到", "", project="719")
        node = db.add_fact("milestone", "联调完成", "", project="719")
        theirs = db.add_fact("risk", "别处的", "", project="other")
        cases = [({"body": f"跟进F{risk}"}, {"source_fact_id": risk}),
                 ({"title": f"为 F{node} 排人"}, {"plan_id": node}),
                 ({"reason": f"F{risk} 没人跟"}, {"source_fact_id": risk}),
                 ({"body": f"落实F{risk}/F{node}", "reason": f"F{risk}"}, {}),            # 写了几条的不替人选
                 ({"body": f"参考 F{theirs}、F999"}, {}),
                 ({"body": f"跟进F{risk}", "plan_id": f"F{node}"}, {"plan_id": node})]    # 说清楚了的按说的
        for item, expected in cases:
            with self.subTest(item=item):
                change = self.new(kind="new_todo", **item)
                self.assertEqual(expected, {key: change.payload[key] for key in ("source_fact_id", "plan_id") if key in change.payload})
                self.assertEqual(change.payload, ledger.from_proposal(change.payload, "719").payload)   # 入库前再查一遍不变
        self.assertNotIn("source_fact_id", self.new("other", kind="new_todo", body=f"跟进F{theirs}").payload)
        with self.assertRaisesRegex(ValueError, "不是事项编号"):
            self.new(kind="new_todo", source_fact_id="样机")

    def test_absorbed_todo_says_what_it_is_for(self):
        proof = {"file": "周报.md", "locator": "", "quote": "找两家问"}
        for project, linked in (("719", True), ("other", False)):
            risk = db.add_fact("risk", "样机晚到", "", project=project)
            memory = absorb.memory_context(project, "", today=date(2026, 12, 30))
            judged = absorb.judge(project, [{"op": "new_todo", "title": "借备用样机", "for": f"F{risk}", "evidence": proof},
                                            {"op": "new_todo", "title": "写周报", "for": "F999", "evidence": proof}],
                                  memory, {"周报.md": "2026-12-30"}, date(2026, 12, 30))
            self.assertEqual([risk if linked else None, None], [item.get("source_fact_id") for item in judged.proposals])

    def test_only_projects_that_opened_it_get_the_new_instructions(self):
        self.assertNotIn("blocker（阻塞）", absorb.extract_system("719"))
        self.assertIn('"for":"F12"', absorb.extract_system("719"))
        self.assertEqual(absorb.extract_system(), absorb.extract_system("other"))
        self.assertIn("issue（问题）、blocker（阻塞）", absorb.extract_system("other"))

        def told(project, oid):
            ctx = agent.Ctx(db.get_user(oid), "pm", project=project)
            return agent.build_system(ctx, role_text="", sender_info="", assumptions={}, overview="", projects=[project])
        self.assertIn(fact_kinds.CHAT_RULE, told("719", "pm"))
        self.assertNotIn("## 事项归哪一类", told("other", "other-pm"))


class FeishuTests(unittest.TestCase):
    def test_todo_cards_name_what_the_todo_is_for(self):
        setup_world(self)
        risk, choice = (db.add_fact(type_, "标题", "", project="719") for type_ in ("blocker", "decision"))
        db.add_todo("一", project="719", source_fact_id=risk)
        db.add_todo("二", project="719", source_fact_id=choice)
        text = str(feishu.build_todo_list_card(db.query_todos("719")["items"]))
        self.assertIn(f"← risk#{risk}", text)
        self.assertIn(f"← #{choice}", text)
        for fact, label in ((risk, "关联风险"), (choice, "关联事项")):
            todo = db.get_todo(db.add_todo("三", project="719", source_fact_id=fact))
            self.assertIn(f"**{label}**", str(feishu.build_todo_show_card(todo, db.get_fact(fact), None)))


if __name__ == "__main__":
    unittest.main()
