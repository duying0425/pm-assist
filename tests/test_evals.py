from argparse import Namespace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from support import ai_client, db, reply, workspace
from evals import run
import meetings
import people


class MeetingEvalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))

    def test_seed_indexes_all_fixtures_without_a_model(self):
        with patch.object(db, "DB_PATH"), patch.multiple(
            workspace, NAS_FILESYSTEM=workspace.NAS_FILESYSTEM, CATALOG=workspace.CATALOG,
            mount_state=workspace.mount_state,
        ):
            indexed = run.seed(self.tmp)
            self.assertEqual(15, len(indexed))
            self.assertEqual(indexed["01-delivery-summary"], indexed["02-delivery-transcript"])
            actor = db.get_user(run.ACTOR["open_id"])
            self.assertEqual(11, meetings.find(actor)["total"])
            self.assertEqual(0, meetings.find(actor, date_from="2026-11-29")["total"])
            for name, state in [("13-private", "active"), ("14-unassigned", "unassigned"), ("15-other-project", "active")]:
                item = db.get_meeting(meetings.parse_card_id(indexed[name]))
                self.assertEqual(state, item["status"])
            actions = meetings.find(actor, owner="杜工")["items"][0]["actions"]
            self.assertEqual({"发出周会纪要", "核对样品标签"}, {action["text"] for action in actions})
            self.assertEqual(1, sum(action["todo"] is not None for action in actions))
            self.assertEqual({"李四", "老李"}, people.names_for("老李"))

    def test_profile_seed_and_member_speaker(self):
        """冷启动 P5a 题：档案只在 needs=profile 时种入；成员题以成员身份提问，系统提示里没有影响力。"""
        with patch.object(db, "DB_PATH"), patch.multiple(
            workspace, NAS_FILESYSTEM=workspace.NAS_FILESYSTEM, CATALOG=workspace.CATALOG,
            mount_state=workspace.mount_state,
        ):
            run.seed(self.tmp)
            self.assertEqual("", run.project_profile.for_consumer("719", "agent", "pm"))
            cases = [c for c in json.loads((Path(run.HERE) / "cases.json").read_text(encoding="utf-8"))["cases"]
                     if c["version"] == "coldstart-p5a"]
            self.assertEqual({"profile"}, {need for c in cases for need in c["needs"]})
            self.assertTrue(all(t.get("as", "pm") in run.SPEAKERS for c in cases for t in c["turns"]))
            run.SEED_EXTRAS["profile"]()
            pm = run.project_profile.for_consumer("719", "agent", "pm")
            member = run.project_profile.for_consumer("719", "agent", "member")
            self.assertIn("华川汽车", pm)
            self.assertIn("影响力高", pm)
            self.assertIn("赵立（客户·客户决策人）", member)
            self.assertNotIn("影响力", member)
            self.assertEqual("member", db.get_user(run.SPEAKERS["member"]["open_id"])["role"])

    def test_direct_write_cases_start_from_the_seeded_ledger(self):
        """直接写入的题跑多遍时，上一遍记下的不留给下一遍，不然后面几遍会答「已经记着了」。"""
        with patch.object(db, "DB_PATH"), patch.multiple(
            workspace, NAS_FILESYSTEM=workspace.NAS_FILESYSTEM, CATALOG=workspace.CATALOG,
            mount_state=workspace.mount_state,
        ):
            run.seed(self.tmp)
            run.SEED_EXTRAS["quiet"]()
            self.assertTrue(run.settings.get("quiet_support", project="719"))
            seeded = str(self.tmp / "seeded.sqlite")
            run.copy_db(db.DB_PATH, seeded)
            before = db.ledger_counts()
            db.add_todo("上一遍记下的", project="719")
            self.assertNotEqual(before, db.ledger_counts())
            run.copy_db(seeded, db.DB_PATH)
            self.assertEqual(before, db.ledger_counts())
            self.assertIn("钱宇", {row["name"] for row in db.list_org_units("person")})

    def test_check_counts_results_and_detects_transcript_requests(self):
        calls = [
            {"tool": "find_meetings", "args": '{"in_transcript": true}', "chars": 70, "status": "ok"},
            {"tool": "read_meeting", "args": '{"section": "逐字稿"}', "chars": 30, "status": "ok"},
            {"tool": "read_meeting", "args": '{"query": "延期"}', "chars": 10, "status": "ok"},
            {"tool": "read_meeting", "args": '{"section": "决议"}', "chars": 5, "status": "ok"},
        ]
        turn = {"calls": calls, "answer": "答复"}
        result = run.check({"max_calls": 3, "max_read_chars": 100, "no_transcript": True}, turn, None)
        self.assertEqual(3, len(result))
        metrics = run.efficiency({"max_calls": 3, "max_read_chars": 100}, turn)
        self.assertEqual((4, 115), (metrics["calls"], metrics["read_chars"]))
        self.assertEqual(2, len(metrics["warnings"]))
        self.assertEqual(1, len(run.check({"max_calls_hard": 3}, turn, None)))
        self.assertEqual(1, len(run.check({"answer_excludes": ["答复"]}, turn, None)))
        self.assertEqual([], run.check({"max_calls": 4, "max_read_chars": 115}, turn, None))
        turn["calls"] = [calls[-1], {"tool": "find_meetings", "args": '{"in_transcript": false}', "chars": 4}]
        self.assertEqual([], run.check({"no_transcript": True}, turn, None))

    async def test_judge_accepts_semantic_answer_and_fails_closed(self):
        turn = {"answer": "会议索引里没有这场会。", "calls": [
            {"tool": "find_meetings", "args": '{"date_from":"2026-11-03"}', "chars": 44,
             "status": "ok", "body": "正文不可发送"}]}
        for response, passed, reason in [
            (reply('{"pass":true,"reason":"明确报告查无此会"}'), True, "明确报告"),
            (reply('{"pass":false,"reason":"范围不完整"}'), False, "范围不完整"),
            (reply('当然通过'), False, "无法解析"),
            (reply('{"pass":"false","reason":"类型错误"}'), False, "无法解析"),
            (RuntimeError("连接失败"), False, "调用失败"),
        ]:
            with self.subTest(reason=reason), patch.object(db, "get_setting", return_value="configured-model"):
                create = AsyncMock(side_effect=[response])
                verdict = await run.judge("索引有这场会吗？", turn, "说明查询结果", create=create)
                self.assertIs(passed, verdict["pass"])
                self.assertIn(reason, verdict["reason"])
                kwargs = create.await_args.kwargs
                self.assertEqual(0, kwargs["temperature"])
                self.assertEqual("configured-model", kwargs["model"])
                payload = json.loads(kwargs["messages"][1]["content"])
                self.assertEqual(turn["answer"], payload["answer"])
                self.assertEqual(44, payload["calls"][0]["chars"])
                self.assertNotIn("正文不可发送", str(payload))

    async def test_v182_runner_reaches_model_and_checks_trace_in_isolated_environment(self):
        out = self.tmp / "results"
        model = AsyncMock(side_effect=[
            reply(calls=[("find_meetings", {"date_from": "2026-11-28", "date_to": "2026-11-28"})]),
            reply("M1 行动项：提供样品测试报告、发出周会纪要、核对样品标签。"),
            reply('{"pass":true,"reason":"结论直接"}'),
        ])
        with patch.object(ai_client._client.chat.completions, "create", model), \
             patch.object(run, "_judge_create", model):
            code = await run.main_async(Namespace(case=["meeting-actions"], version="v1.8.2", repeat=1, out=out))
        self.assertEqual(0, code)
        result_path, = out.glob("*/results.json")
        data = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertEqual("meeting-actions", data["results"][0]["case"])
        self.assertTrue(data["results"][0]["passed"])
        turn = data["results"][0]["turns"][0]
        self.assertEqual({"pass": True, "reason": "结论直接"}, turn["style"])
        self.assertNotIn("judge", turn)  # this case has no task rubric; style is graded separately
        self.assertIn("| 1/1 |", result_path.with_name("summary.md").read_text(encoding="utf-8"))

    async def test_style_is_tracked_not_gating_but_internal_names_and_task_rubric_gate(self):
        out = self.tmp / "results"
        model = AsyncMock(side_effect=[
            reply(calls=[("find_meetings", {"date_from": "2026-11-28", "date_to": "2026-11-28"})]),
            reply("M1 行动项：提供样品测试报告、发出周会纪要、核对样品标签。"),
            reply('{"pass":false,"reason":"结尾有两个建议"}'),
        ])
        with patch.object(ai_client._client.chat.completions, "create", model), \
             patch.object(run, "_judge_create", model):
            code = await run.main_async(Namespace(case=["meeting-actions"], version="v1.8.2", repeat=1, out=out))
        self.assertEqual(0, code, "a style miss is reported, not a release failure")
        summary = next(out.glob("*/summary.md")).read_text(encoding="utf-8")
        self.assertIn("| 0/1 |", summary)
        self.assertIn("结尾有两个建议", summary)

        turn = {"say": "q", "answer": "a", "calls": [], "meta": {"internal_fields": ["query_todos"]},
                "rounds": 0, "tokens": 0, "seconds": 0, "cards": [], "writes": [0, 0], "pending": []}
        with patch.object(run, "run_turn", AsyncMock(return_value=turn)), \
             patch.object(run.db, "delete_sessions"), patch.object(run.db, "clear_pending_clarify"), \
             patch.object(run, "judge", AsyncMock(return_value={"pass": True, "reason": "ok"})):
            result = await run.run_case({"id": "x", "version": "v1.8.2", "turns": [{"say": "q", "expect": {}}]},
                                        1, [])
        self.assertFalse(result["passed"])
        self.assertIn("内部名称", result["turns"][0]["failures"][0])

    def test_display_order_ignores_the_server_source_list(self):
        weekly, call = "02每日草稿与沟通/1126/周会纪要.md", "02每日草稿与沟通/1126/微信709 王五_20261126_082814.md"
        answer = (f"两份材料：\n1. 周会纪要.md\n2. 微信709 王五_20261126_082814.md\n\n"
                  f"{run.workspace.FILE_SOURCE}\n{call}\n{weekly}")
        self.assertEqual([weekly, call], run.displayed_paths(answer))

    async def test_a_single_leak_fails_the_case_even_when_two_runs_pass(self):
        out = self.tmp / "results"
        clean = {"say": "q", "answer": "没有可见会议。", "calls": [], "meta": {}, "rounds": 0, "tokens": 0,
                 "seconds": 0, "cards": [], "writes": [0, 0], "pending": []}
        leaky = dict(clean, answer="还有 PRIVATE-719。")
        case = {"id": "leak", "version": "v1.8.2",
                "turns": [{"say": "q", "expect": {"answer_excludes": ["PRIVATE-719"]}}]}
        spec = {"today": "2026-11-30", "cases": [case]}
        with patch.object(run, "run_turn", AsyncMock(side_effect=[clean, clean, leaky])), \
             patch.object(run, "seed"), patch.object(run.main.ai_client, "_model", return_value="m"), \
             patch.object(run, "judge", AsyncMock(return_value={"pass": True, "reason": "ok"})), \
             patch.object(run.Path, "read_text", return_value=json.dumps(spec, ensure_ascii=False)), \
             patch.object(run.db, "delete_sessions"), patch.object(run.db, "clear_pending_clarify"):
            code = await run.main_async(Namespace(case=["leak"], version="v1.8.2", repeat=3, out=out))
        self.assertEqual(1, code)
        self.assertIn("有 1 处", next(out.glob("*/summary.md")).read_text(encoding="utf-8"))
