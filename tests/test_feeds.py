"""只读订阅（feeds.py）：日程订阅和只读看板，个人密钥放在链接里，数据经操作层、按本人视角。"""
import unittest
from datetime import date
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support import db, setup_world

import config  # noqa: E402
import feeds  # noqa: E402
import ops  # noqa: E402
import user_keys  # noqa: E402

TODAY = date(2027, 3, 10)


class FeedTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        self.enterContext(patch.object(config, "INGEST_KEYS", []))
        self.enterContext(patch("background.spawn"))
        self.enterContext(patch.object(feeds, "_today", return_value=TODAY))
        db.add_todo("交付接口文档", owner="杜莹芳", due_date="2027-03-05", project="719")       # 逾期
        db.add_todo("联调", body="和 A 组一起", owner="张三", due_date="2027-03-15", project="719")  # 快到期
        db.add_todo("远期任务", due_date="2027-06-01", project="719")
        db.add_todo("别的项目的待办", due_date="2027-03-12", project="other")
        db.add_fact("milestone", "第一阶段验收", "验收标准见文档", due_date="2027-04-01", project="719")
        db.add_fact("risk", "供应商延期", "可能推迟两周", priority="high", project="719")
        db.add_fact("risk", "小风险", "", priority="low", project="719")
        decision = db.add_fact("decision", "改用方案 B", "", project="719")
        old = db.add_fact("decision", "很早的决策", "", project="719")
        with db.get_conn() as conn:
            conn.execute("UPDATE facts SET updated_at='2027-03-08 10:00:00' WHERE id=?", (decision,))
            conn.execute("UPDATE facts SET updated_at='2027-01-02 10:00:00' WHERE id=?", (old,))
        app = FastAPI()
        app.include_router(feeds.router)
        self.client = TestClient(app)

    def key(self, *scopes, who="pm"):
        return ops.call("key.create", {"scopes": list(scopes)}, ops.Principal(db.get_user(who), "web"))

    def test_create_returns_ready_links(self):
        made = self.key("calendar", "board")
        urls = {link["scope"]: link["url"] for link in made["links"]}
        self.assertEqual(f"{config.WEB_PUBLIC_URL}/feed/calendar.ics?key={made['key']}", urls["calendar"])
        self.assertTrue(urls["board"].startswith(f"{config.WEB_PUBLIC_URL}/feed/board?key=pk_"))
        self.assertEqual([], self.key("ingest")["links"])

    def test_calendar_lists_milestones_and_todos_of_own_projects(self):
        made = self.key("calendar")
        response = self.client.get(f"/feed/calendar.ics?key={made['key']}")
        self.assertEqual(200, response.status_code, response.text)
        self.assertTrue(response.headers["content-type"].startswith("text/calendar"))
        self.assertEqual("no-referrer", response.headers["referrer-policy"])
        self.assertIn("no-store", response.headers["cache-control"])
        body = response.text
        self.assertTrue(body.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertIn("DTSTART;VALUE=DATE:20270401", body)
        self.assertIn("里程碑", body)
        self.assertIn("交付接口文档", body)
        self.assertIn("远期任务", body)
        self.assertNotIn("别的项目", body)
        self.assertNotIn(made["key"], body)
        self.assertTrue(all(len(line.encode()) <= 75 for line in body.split("\r\n")))
        row = db.get_user_key_by_id(made["id"])
        self.assertEqual("calendar", row["last_used_scope"])

    def test_member_calendar_has_milestones_only(self):
        body = self.client.get(f"/feed/calendar.ics?key={self.key('calendar', who='member')['key']}").text
        self.assertIn("第一阶段验收", body)
        self.assertNotIn("交付接口文档", body)

    def test_board_page_for_pm_and_member(self):
        response = self.client.get(f"/feed/board?key={self.key('board')['key']}")
        self.assertEqual(200, response.status_code, response.text)
        self.assertIn("default-src 'none'", response.headers["content-security-policy"])
        page = response.text
        self.assertIn("逾期待办（1）", page)
        self.assertIn("交付接口文档", page)
        self.assertIn("快到期的待办（1）", page)
        self.assertIn("供应商延期", page)
        self.assertNotIn("小风险", page)
        self.assertIn("改用方案 B", page)
        self.assertNotIn("很早的决策", page)
        self.assertIn("高", page)
        self.assertNotIn("远期任务", page)
        self.assertNotIn("别的项目", page)
        member = self.client.get(f"/feed/board?key={self.key('board', who='member')['key']}").text
        self.assertIn("第一阶段验收", member)
        self.assertNotIn("供应商延期", member)
        self.assertNotIn("交付接口文档", member)

    def test_board_escapes_ledger_text(self):
        db.add_todo("<script>alert(1)</script>", due_date="2027-03-11", project="719")
        page = self.client.get(f"/feed/board?key={self.key('board')['key']}").text
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;", page)

    def test_project_filter_and_refusals(self):
        made = self.key("calendar", "board")
        self.assertEqual(200, self.client.get(f"/feed/board?key={made['key']}&project=719").status_code)
        self.assertEqual(403, self.client.get(f"/feed/board?key={made['key']}&project=other").status_code)
        self.assertEqual(401, self.client.get("/feed/board").status_code)
        self.assertEqual(401, self.client.get("/feed/calendar.ics?key=pk_" + "x" * 43).status_code)
        ingest = self.key("ingest")["key"]
        self.assertEqual(403, self.client.get(f"/feed/calendar.ics?key={ingest}").status_code)
        board_only = self.key("board")["key"]
        self.assertEqual(403, self.client.get(f"/feed/calendar.ics?key={board_only}").status_code)
        ops.call("key.revoke", {"id": made["ref"]}, ops.Principal(db.get_user("pm"), "web"))
        self.assertEqual(401, self.client.get(f"/feed/board?key={made['key']}").status_code)

    def test_bearer_header_also_works(self):
        made = self.key("calendar")
        response = self.client.get("/feed/calendar.ics", headers={"Authorization": f"Bearer {made['key']}"})
        self.assertEqual(200, response.status_code)

    def test_feed_ops_only_for_links_and_web(self):
        for via in ("mcp", "agent", "command"):
            with self.subTest(via=via), self.assertRaises(ops.OpError):
                ops.call("feed.board", {}, ops.Principal(db.get_user("pm"), via))

    def test_ics_escapes_and_folds(self):
        text = feeds.to_ics({"name": "杜莹芳", "events": [{
            "uid": "todo-1", "date": "2027-03-10", "project": "719", "kind": "待办", "ref": "T1",
            "title": "a,b;c\\d" + "很长" * 50, "owner": "", "body": "第一行\n第二行", "done": False}]})
        self.assertIn("a\\,b\\;c\\\\d", text)
        self.assertIn("第一行\\n第二行", text)
        self.assertTrue(all(len(line.encode()) <= 75 for line in text.split("\r\n")))


if __name__ == "__main__":
    unittest.main()
