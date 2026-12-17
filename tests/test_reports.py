"""洗盘和状态汇报（reports.py）：报告记在 project_reports，改动建议进待审建议，输入有上限且带待办。"""
import asyncio
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import AsyncMock, patch

from support import db, main, setup_world

import candidates
import ledger
import project_profile
import reports


def _review(report="## 一、建议归档或关闭\n无", summary="良", changes=()):
    return AsyncMock(return_value=({"summary": summary, "report": report, "changes": list(changes)},
                                   {"prompt_tokens": 10, "completion_tokens": 5}))


class MigrationTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_old_report_facts_move_to_the_log_and_back(self):
        with closing(db.get_conn()) as conn, conn:
            db.revert_migration("project_reports", conn)
            self.assertNotIn("project_reports", db.applied_migrations(conn))
            conn.execute("INSERT INTO facts(type,dimension,title,body,status,project,source,created_at)"
                         " VALUES('report','system','AI数据洗盘 2026-12-01','旧报告','active','719','ai',"
                         "'2026-12-01 09:00:00')")
            conn.execute("INSERT INTO facts(type,dimension,title,body,status,project,source)"
                         " VALUES('morning_status','system','AI早报状态','旧状态','active','719','ai')")
            kept = db.add_fact("risk", "真正的风险", "", project="719", conn=conn)
            legacy_id = conn.execute("SELECT id FROM facts WHERE type='report'").fetchone()[0]
            self.assertEqual([m[0] for m in db.MIGRATIONS], db.apply_migrations(conn))   # 撤回会连带后面的迁移
        self.assertEqual([kept], [f["id"] for f in db.list_facts(status=None, project="719")])
        review = reports.latest("719", reports.REVIEW)
        self.assertEqual(("旧报告", "legacy", "2026-12-01", legacy_id),
                         (review["body"], review["trigger"], review["day"], review["input"]["legacy_fact_id"]))
        self.assertEqual("旧状态", reports.latest("719", reports.STATUS)["body"])
        self.assertEqual([], db.apply_migrations(sqlite3.connect(db.DB_PATH)))        # 只做一次

        db.add_report(project="719", kind="review", day="2026-12-17", body="新报告")
        db.revert_migration("project_reports")
        with closing(db.get_conn()) as conn:
            rows = conn.execute("SELECT id, type, body FROM facts WHERE type IN ('report','morning_status')"
                                " ORDER BY id").fetchall()
            self.assertFalse(conn.execute("SELECT 1 FROM sqlite_master WHERE name='project_reports'").fetchone())
        self.assertEqual(legacy_id, rows[0]["id"])                    # 迁来的回到原编号
        self.assertEqual(["旧报告", "旧状态", "新报告"], [r["body"] for r in rows])
        db.init_db()                                                   # 再升级又搬回来
        self.assertEqual("新报告", reports.latest("719", reports.REVIEW)["body"])

    def test_unknown_migration_is_refused(self):
        with self.assertRaises(ValueError):
            db.revert_migration("nope")


class InputTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_facts_and_todos_with_numbers_and_a_cap(self):
        self.assertIsNone(reports.build_input("719"))
        risk = db.add_fact("risk", "供应商延期", "正文" * 10, priority="high", owner="张三", project="719")
        for i in range(30):
            db.add_fact("knowledge", f"背景资料{i}", "长" * 300, project="719")
        todo = db.add_todo("催供应商", project="719", source_fact_id=risk)
        db.add_fact("risk", "别的项目", "", project="other")
        inp = reports.build_input("719", budget=3000)
        self.assertTrue(inp.text.index(f"F{risk} [风险]") < inp.text.index("背景资料"))   # 高优先级在前
        self.assertIn(f"T{todo} [待办]", inp.text)
        self.assertIn(f"来源:F{risk}", inp.text)
        self.assertNotIn("别的项目", inp.text)
        self.assertLessEqual(len(inp.text), 3100)
        self.assertTrue(inp.meta["truncated"])
        self.assertEqual((31, 1, 1), (inp.meta["facts"], inp.meta["todos"], inp.meta["shown_todos"]))
        self.assertIn("只列出其中", inp.counts)

    def test_profile_fields_meant_for_reports_are_included(self):
        db.add_fact("risk", "风险", "", project="719")
        project_profile.save("719", "phase", "开发", actor="pm")
        inp = reports.build_input("719")
        self.assertIn("【项目档案】", inp.text)
        self.assertTrue(inp.meta["profile"])


class RunTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        setup_world(self)
        self.keep = db.add_fact("risk", "本项目风险", "", project="719")
        self.dup = db.add_fact("risk", "本项目重复风险", "", project="719")
        self.old = db.add_fact("knowledge", "过期信息", "", project="719")
        self.theirs = db.add_fact("risk", "他项目风险", "", project="other")
        self.todo = db.add_todo("本项目待办", project="719")
        self.changes = [
            {"kind": "merge_fact", "keep_id": f"F{self.keep}", "merge_ids": [f"F{self.dup}"],
             "append_text": "补充", "reason": "同一件事"},
            {"kind": "merge_fact", "keep_id": f"F{self.keep}", "merge_ids": [f"F{self.theirs}"]},  # 跨项目
            {"kind": "update_fact", "id": f"F{self.theirs}", "field": "status", "value": "resolved"},  # 别的项目
            {"kind": "update_fact", "id": f"F{self.old}", "field": "status", "value": "archived", "reason": "过期"},
            {"kind": "update_todo", "id": f"T{self.todo}", "field": "status", "value": "done", "reason": "已完成"},
            {"kind": "update_todo", "id": f"F{self.keep}", "field": "status", "value": "done"},       # 编号前缀不对
            {"kind": "new_todo", "title": "跟进供应商", "priority": "high"},
            {"kind": "new_fact", "type": "risk", "title": "新风险", "body": "依据 F1"},
            {"kind": "new_fact", "type": "knowledge", "title": "不该由洗盘加的"},
            {"kind": "new_person", "name": "某人"},
        ]

    async def test_report_only_queues_changes_for_review(self):
        with patch.object(reports.ai_client, "review_project", _review(changes=self.changes)):
            result = await reports.run_review("719", run_mode=reports.MODE_REPORT)
        self.assertEqual("ok", result.status)
        queued = db.get_candidates(result.queued)
        self.assertEqual(["merge_fact", "update_fact", "update_todo", "new_todo", "new_fact"],
                         [c["payload"]["kind"] for c in queued])
        self.assertEqual({"review"}, {c["origin"] for c in queued})
        self.assertEqual([self.dup], queued[0]["payload"]["merge_ids"])
        self.assertEqual(3, len(result.dropped))                      # 跨项目合并、别的项目的事项、编号前缀不对
        self.assertEqual(("active", "open"), (db.get_fact(self.dup)["status"], db.get_todo(self.todo)["status"]))
        report = reports.latest("719", reports.REVIEW)
        self.assertEqual(("ok", "良", reports.MODE_REPORT), (report["status"], report["summary"], report["mode"]))
        self.assertIn("本次提出 5 条台账改动：待审 5", reports.text(report))

        sent = AsyncMock()
        with patch.object(main.feishu, "send_reply_to_user", sent):
            self.assertEqual(1, await reports.deliver([result]))
        self.assertIn("pm", {call.args[0] for call in sent.await_args_list})
        self.assertFalse(db.list_candidates(projects=["719"], background=True, unpushed=True))

    async def test_direct_cleanup_applies_and_can_be_undone(self):
        with patch.object(reports.ai_client, "review_project", _review(changes=self.changes)):
            result = await reports.run_review("719", run_mode=reports.MODE_DIRECT)
        self.assertEqual((5, []), (result.applied, result.failed))
        self.assertEqual("archived", db.get_fact(self.dup)["status"])
        self.assertIn(f"合并自 #{self.dup}", db.get_fact(self.keep)["body"])
        self.assertEqual("archived", db.get_fact(self.old)["status"])
        self.assertEqual("done", db.get_todo(self.todo)["status"])
        self.assertEqual("active", db.get_fact(self.theirs)["status"])
        merge = db.get_candidates(result.queued)[0]
        self.assertEqual(("approved", reports.SYSTEM_ACTOR), (merge["status"], merge["reviewer"]))
        self.assertIn("已自动入库", reports.text(reports.latest("719", reports.REVIEW)))
        self.assertEqual(0, await reports.deliver([result]))          # 已入库的不再发审核卡

        self.assertTrue(candidates.undo(merge["id"], "pm")["ok"])
        self.assertEqual("active", db.get_fact(self.dup)["status"])

    async def test_failure_is_recorded(self):
        db.add_fact("risk", "x", "", project="other")
        with patch.object(reports.ai_client, "review_project", AsyncMock(side_effect=RuntimeError("超时"))):
            result = await reports.run_review("719")
        self.assertEqual("failed", result.status)
        self.assertIsNone(reports.latest("719", reports.REVIEW))
        self.assertEqual(("failed", "超时"), (reports.history("719")[0]["status"], reports.history("719")[0]["error"]))
        self.assertIsNone(await reports.run_review("没有条目的项目"))

    async def test_status_report_and_morning_card(self):
        with patch.object(reports.ai_client, "project_status", AsyncMock(return_value=("一切正常", {}))), \
                patch.object(reports.ai_client, "review_project", _review(report="洗盘正文")), \
                patch.object(main, "ADMIN_OPEN_IDS", set()), patch("config.NOTIFY_OPEN_IDS", set()), \
                patch.object(main.feishu, "send_reply_to_user", AsyncMock()) as sent:
            await main._morning_review_and_report()
        cards = {call.args[0]: str(call.args[1]) for call in sent.await_args_list}
        self.assertIn("一切正常", cards["pm"])
        self.assertIn("洗盘正文", cards["pm"])
        self.assertEqual("一切正常", reports.latest("719", reports.STATUS)["body"])

    async def test_manual_run_sends_report_and_summarises(self):
        with patch.object(reports.ai_client, "review_project", _review(report="正文", changes=self.changes[3:5])), \
                patch.object(main, "ADMIN_OPEN_IDS", {"admin"}), \
                patch.object(main.feishu, "send_reply_to_user", AsyncMock()) as sent:
            reply = await main._handle_review_run("/review run", project="719", user_role="pm", requested_by="pm")
        self.assertIn("另提出 2 条台账改动", reply)
        texts = [call.args[1] for call in sent.await_args_list if isinstance(call.args[1], str)]
        self.assertTrue(any("「719」AI 洗盘报告" in t and "正文" in t for t in texts))
        run = db.list_reports("719", status=None)[0]
        self.assertEqual(("manual", "pm"), (run["trigger"], run["requested_by"]))
        self.assertIn("模式只能是", await main._handle_review_run("/review run 乱写", project="719"))


class LedgerMergeTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        self.keep = db.add_fact("risk", "保留", "", project="719")
        self.dup = db.add_fact("risk", "重复", "", project="719")
        self.theirs = db.add_fact("risk", "他项目", "", project="other")

    def test_merge_only_within_project_and_undo_checks_state(self):
        with self.assertRaises(ValueError):
            ledger.from_proposal({"kind": "merge_fact", "keep_id": self.keep, "merge_ids": [self.theirs]}, "719")
        change = ledger.from_proposal({"kind": "merge_fact", "keep_id": self.keep, "merge_ids": [self.dup]}, "719")
        with db.transaction(write=True) as conn:
            ledger.apply(change, project="719", actor="pm", conn=conn)
        self.assertEqual("archived", db.get_fact(self.dup)["status"])
        db.update_fact(self.dup, status="active")                     # 有人手工恢复过
        with self.assertRaises(ValueError), db.transaction(write=True) as conn:
            ledger.undo(change, project="719", target_id=self.keep, actor="pm", conn=conn)

    def test_id_prefix_must_match_the_table(self):
        todo = db.add_todo("待办", project="719")
        with self.assertRaisesRegex(ValueError, "事项编号"):
            ledger.from_proposal({"kind": "update_todo", "id": f"F{todo}", "field": "status", "value": "done"}, "719")
        with self.assertRaisesRegex(ValueError, "待办编号"):
            ledger.from_proposal({"kind": "update_fact", "id": f"T{self.keep}", "field": "priority",
                                  "value": "high"}, "719")
        self.assertEqual(todo, ledger.from_proposal(
            {"kind": "update_todo", "id": f"T{todo}", "field": "status", "value": "done"}, "719").payload["id"])


class RetiredCardTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_old_suggestion_buttons_point_to_the_inbox(self):
        answer = asyncio.run(main._handle_card_callback(
            {"operator": {"open_id": "pm"}, "action": {"value": {"action": "suggestion_save_all", "chat_id": "pm"}}}))
        self.assertIn("收件箱", answer["toast"]["content"])


if __name__ == "__main__":
    unittest.main()
