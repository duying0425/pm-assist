"""「项目记忆」页和五类事项（fact_kinds.py）：待办和事项合在一页，底下仍分开存；旧类型由迁移 five_kinds 清洗。"""
import json
import re
import sys
import time
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path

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

    def test_each_type_is_its_own_kind_in_every_status(self):
        self.assertEqual(["risk", "dependency", "milestone", "decision", "knowledge"], ledger.FACT_TYPES)
        made = {name: db.add_fact(name, name, "", project="719") for name in ledger.FACT_TYPES}
        db.update_fact(made["risk"], status="resolved")
        items = self.items()
        self.assertEqual({name: name for name in made}, {name: items[f"F{number}"]["kind"] for name, number in made.items()})
        self.assertEqual("resolved", items[f"F{made['risk']}"]["status"])       # 各状态都给，页面自己筛

    def test_archiving_does_not_close_or_unlink_todos(self):
        fact = db.add_fact("risk", "样机晚到", "", project="719")
        todo = db.add_todo("问发货日期", project="719", source_fact_id=fact)
        for status in ("archived", "active", "resolved"):
            self.call("PATCH", f"/facts/{fact}", json={"status": status})
            items = self.items("?project=719")
            self.assertEqual(status, items[f"F{fact}"]["status"])
            self.assertEqual([f"T{todo}"], items[f"F{fact}"]["todos"])
            self.assertEqual("open", items[f"T{todo}"]["status"])

    def memory_page(self):
        """可选浏览器回归。所有请求都交给本用例的 TestClient，使用临时库。"""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("浏览器回归需要 Playwright")
        chromium = self.enterContext(sync_playwright()).chromium
        if Path(chromium.executable_path).is_file():
            browser = chromium.launch()
        elif sys.platform == "win32":
            browser = chromium.launch(channel="msedge")
        else:
            self.skipTest("浏览器回归需要 Chromium")
        self.addCleanup(browser.close)
        page = browser.new_page()
        page.set_default_timeout(5000)

        def serve(route):
            req = route.request
            res = self.client.request(req.method, req.url, content=req.post_data_buffer,
                                      headers={"content-type": req.headers.get("content-type", "")})
            route.fulfill(status=res.status_code, content_type=res.headers["content-type"], body=res.content)

        page.route("**/*", serve)
        page.goto("http://testserver/admin/?tab=memory")
        page.locator("#memory-tbody tr").first.wait_for()
        return page

    def test_list_and_detail_offer_the_same_actions(self):
        db.add_todo("问发货日期", project="719")
        for kind in fact_kinds.KINDS:
            db.add_fact(kind.name, kind.name, "", project="719")
        page = self.memory_page()
        for title in ("问发货日期", *fact_kinds.TYPES):
            row = page.get_by_role("row").filter(has=page.get_by_text(title, exact=True))
            buttons = row.locator(".actions button").all_text_contents()
            row.get_by_text(title, exact=True).click()
            detail = page.locator("#modal-actions button").all_text_contents()
            page.keyboard.press("Escape")
            with self.subTest(title=title):
                self.assertEqual(["编辑", "完成", "取消待办"] if title == "问发货日期" else ["编辑", "解决", "归档"], buttons)
                self.assertEqual(buttons, detail)

        page.set_viewport_size({"width": 390, "height": 780})
        self.assertTrue(page.locator(".mem-wrap").evaluate("el => el.scrollWidth <= el.clientWidth"))
        page.get_by_text("问发货日期", exact=True).click()
        actions = page.locator("#modal-actions")
        page.once("dialog", lambda dialog: dialog.dismiss())
        actions.get_by_text("取消待办").click()
        self.assertIn("进行中", page.locator("#modal-body").inner_text())
        page.once("dialog", lambda dialog: dialog.accept())
        actions.get_by_text("取消待办").click()
        actions.get_by_text("重新打开").wait_for()
        self.assertIn("已取消", page.locator("#modal-body").inner_text())
        page.keyboard.press("Escape")
        page.get_by_role("button", name="查看已取消").click()
        self.assertEqual(["问发货日期"], page.locator("#memory-tbody .mem-link").all_text_contents())

    def test_archive_feedback_filter_and_reopen(self):
        fact = db.add_fact("risk", "样机晚到", "", project="719")
        db.update_fact(db.add_fact("risk", "已修复", "", project="719"), status="resolved")
        db.add_todo("问发货日期", project="719", source_fact_id=fact)
        page = self.memory_page()
        page.once("dialog", lambda dialog: dialog.accept())
        page.get_by_role("button", name="归档", exact=True).click()
        page.get_by_role("button", name="查看已归档").wait_for()
        body = page.locator("#memory-tbody")
        body.get_by_text("问发货日期", exact=True).click()
        self.assertIn("已归档", page.locator("#modal-body .mem-list").inner_text())
        page.keyboard.press("Escape")
        page.get_by_role("button", name="查看已归档").click()
        self.assertEqual(1, body.get_by_role("row").count())
        self.assertIn("样机晚到", body.inner_text())
        self.assertIn("已归档", body.inner_text())
        body.get_by_text("重新打开").click()
        body.get_by_text("没有符合条件的内容").wait_for()
        page.locator("#memory-status").select_option("open")
        self.assertIn("样机晚到", body.inner_text())
        self.assertIn("问发货日期", body.inner_text())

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
        for type_ in ("risk", "risk", "knowledge"):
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
    """新记的只有五类；新待办说到了哪条事项就挂到哪条下面。"""

    def setUp(self):
        setup_world(self)

    def new(self, project="719", **item):
        return ledger.from_proposal({"title": "新的", **item}, project)

    def test_only_the_five_types_are_accepted(self):
        for type_ in ("issue", "blocker", "process", "team", "client", "org", "report"):
            with self.assertRaisesRegex(ValueError, "type 取值"):
                self.new(kind="new_fact", type=type_)
        pm = ops.Principal(db.get_user("pm"), "command", project="719")
        with self.assertRaises(ops.OpError):
            ops.call("fact.add", {"type": "issue", "title": "连不上"}, pm)
        self.assertEqual("risk", ops.call("fact.add", {"type": "risk", "title": "连不上"}, pm)["item"]["type"])

    def test_risk_lists_include_dependencies(self):
        pm = ops.Principal(db.get_user("pm"), "command", project="719")
        made = [db.add_fact(type_, type_, "", project="719") for type_ in ("risk", "dependency", "decision")]
        listed = ops.call("fact.query", {"kind": "risk"}, pm)["items"]
        self.assertEqual(set(made[:2]), {row["id"] for row in listed})
        member = ops.Principal(db.get_user("member"), "command", project="719")
        with self.assertRaisesRegex(ops.OpError, "只能查询里程碑和项目知识"):
            ops.call("fact.query", {"kind": "risk"}, member)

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
        self.assertNotIn("source_fact_id", self.new("other", kind="new_todo", body=f"跟进F{risk}").payload)
        with self.assertRaisesRegex(ValueError, "不是事项编号"):
            self.new(kind="new_todo", source_fact_id="样机")

    def test_absorbed_todo_says_what_it_is_for(self):
        proof = {"file": "周报.md", "locator": "", "quote": "找两家问"}
        risk = db.add_fact("risk", "样机晚到", "", project="719")
        memory = absorb.memory_context("719", "", today=date(2026, 12, 30))
        judged = absorb.judge("719", [{"op": "new_todo", "title": "借备用样机", "for": f"F{risk}", "evidence": proof},
                                      {"op": "new_todo", "title": "写周报", "for": "F999", "evidence": proof}],
                              memory, {"周报.md": "2026-12-30"}, date(2026, 12, 30))
        self.assertEqual([risk, None], [item.get("source_fact_id") for item in judged.proposals])

    def test_the_model_is_told_the_same_five_everywhere(self):
        self.assertIn(fact_kinds.TYPES_FOR_MODEL, absorb.extract_system("719"))
        self.assertIn('"for":"F12"', absorb.extract_system("719"))
        ctx = agent.Ctx(db.get_user("pm"), "pm", project="719")
        self.assertIn(fact_kinds.CHAT_RULE, agent.build_system(ctx, role_text="", sender_info="", assumptions={}, overview="",
                                                               projects=["719"]))


class CleaningTests(unittest.TestCase):
    """迁移 five_kinds：旧类型换成五类，去掉旧字段和旧表；撤回能回到原样。"""

    def setUp(self):
        setup_world(self)
        db.revert_migration("five_kinds")                      # 回到 v1.40.0 的库
        with closing(db.get_conn()) as conn, conn:
            conn.execute("CREATE TABLE risks (id INTEGER PRIMARY KEY, title TEXT)")
            conn.execute("INSERT INTO risks(title) VALUES('很早的风险')")
            for number, (type_, priority) in enumerate((("issue", "low"), ("blocker", ""), ("blocker", "low"), ("process", ""),
                                                        ("team", ""), ("client", ""), ("org", ""), ("decision", "")), 1):
                conn.execute("INSERT INTO facts(id, type, dimension, title, body, priority, project, updated_at)"
                             " VALUES(?,?,?,?,'',?,'719','2026-06-01 09:00:00')",
                             (number, type_, db._OLD_DIMENSIONS[type_], f"{type_}{number}", priority))
            conn.execute("INSERT INTO project_settings(project, key, value) VALUES('719', 'memory_five_kinds', '1')")
            for type_, status in (("issue", "ignored"), ("risk", "pending"), ("client", "pending")):
                conn.execute("INSERT INTO candidates(project, origin, op, target_type, payload, fingerprint, status)"
                             " VALUES('719', 'chat', 'add', 'fact', ?, ?, ?)",
                             (json.dumps({"kind": "new_fact", "type": type_, "title": "接口对不上"}, ensure_ascii=False),
                              f"fact:add:{type_}:{ledger.digest('接口对不上')}", status))
            conn.execute("INSERT INTO todos(title, status, project) VALUES('旧状态', 'resolved', '719')")
        self.before = self.dump()

    def dump(self):
        with closing(db.get_conn()) as conn:
            return {table: [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2")]
                    for table in ("facts", "candidates", "todos", "project_settings")}

    def test_cleaning_keeps_everything_but_the_label(self):
        db.init_db()
        facts = {row["id"]: row for row in self.dump()["facts"]}
        self.assertEqual(["risk", "risk", "risk", "knowledge", "knowledge", "knowledge", "knowledge", "decision"],
                         [facts[number]["type"] for number in range(1, 9)])
        self.assertEqual(["low", "high", "low"], [facts[number]["priority"] for number in (1, 2, 3)])   # 阻塞没写优先级的算高
        self.assertEqual({"2026-06-01 09:00:00"}, {row["updated_at"] for row in facts.values()})
        self.assertNotIn("dimension", facts[1])
        queue = self.dump()["candidates"]
        self.assertEqual(["risk", "risk", "knowledge"], [json.loads(row["payload"])["type"] for row in queue])
        self.assertEqual(3, len({row["fingerprint"] for row in queue}))         # 两种类型各提过一次的不撞
        self.assertEqual(["ignored", "pending", "pending"], [row["status"] for row in queue])
        self.assertEqual("done", self.dump()["todos"][0]["status"])
        self.assertFalse(self.dump()["project_settings"])
        with closing(db.get_conn()) as conn:
            self.assertEqual(([], []), db.check_schema(conn))                   # 旧表、旧列都没了
        ignored = {"kind": "new_fact", "type": "knowledge", "title": "接口对不上"}
        self.assertEqual(queue[2]["fingerprint"], ledger.fingerprint(ledger.from_proposal(ignored, "719")))     # 换类型后仍认得出是同一条

    def test_undoing_brings_the_old_data_back(self):
        db.init_db()
        db.update_fact(8, title="改过的决策")
        db.update_fact(5, type="decision")                                       # 清洗后人又改过归类的，不动
        db.revert_migration("five_kinds")
        after = self.dump()
        self.assertEqual({key: self.before[key] for key in ("candidates", "todos")}, {key: after[key] for key in ("candidates", "todos")})
        self.assertEqual([("719", "memory_five_kinds", "1")],
                         [(row["project"], row["key"], row["value"]) for row in after["project_settings"]])
        for old, new in zip(self.before["facts"], after["facts"]):
            if old["id"] not in (5, 8):
                self.assertEqual(old, new)
        self.assertEqual(("decision", "decision"), (after["facts"][4]["type"], after["facts"][4]["dimension"]))
        with closing(db.get_conn()) as conn:
            self.assertEqual("很早的风险", conn.execute("SELECT title FROM risks").fetchone()[0])
        db.init_db()                                                             # 再升级一次结果一样
        self.assertEqual("risk", db.get_fact(1)["type"])


class FeishuTests(unittest.TestCase):
    def test_todo_cards_name_what_the_todo_is_for(self):
        setup_world(self)
        risk, choice = (db.add_fact(type_, "标题", "", project="719") for type_ in ("risk", "decision"))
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
