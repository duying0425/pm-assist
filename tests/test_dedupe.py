"""去重是各个入口都有的：后台入队（candidates.queue、收集器）、资料吸收和会议 AI 建议（absorb.read_batch）、
对话工具（propose_ledger_changes）、人手和外部接口新建（ops todo.add / fact.add）都和已有条目比，重复的可以合并（merge）。"""
import asyncio
import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from support import setup_world
from test_absorb import AbsorbCase, FakeModel, evidence
import agent
import agent_tools  # noqa: F401  注册对话工具
import candidates
import db
import ops
import reconcile
import sources

NOW = datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc)


def local(moment: datetime) -> str:
    return moment.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def pm(project="719", via="command"):
    return ops.Principal(db.get_user("pm"), via, "p2p", project)


class QueueTests(unittest.TestCase):
    """任何后台来源经 candidates.queue 入队前都过 reconcile.screen，不用调模型。"""

    def setUp(self):
        setup_world(self)
        self.open = db.add_todo("催供应商回复排期", project="719")

    def titles(self):
        return [row["payload"]["title"] for row in db.list_candidates(projects=["719"])]

    def test_repeat_of_live_todo_only_refreshes_its_check_time(self):
        ids, dropped = candidates.queue("719", "file", [{"kind": "new_todo", "title": "催供应商回复排期"},
                                                        {"kind": "new_todo", "title": "整理接口清单"}])
        self.assertEqual(["整理接口清单"], self.titles())
        self.assertEqual(1, len(ids))
        self.assertIn(f"T{self.open}", dropped[0])
        self.assertTrue(db.get_todo(self.open)["last_verified_at"])

    def test_recently_closed_blocks_a_repeat_but_older_ones_do_not(self):
        done = db.add_todo("提交周报", project="719")
        db.update_todo(done, status="done")
        _, dropped = candidates.queue("719", "file", [{"kind": "new_todo", "title": "提交周报"}])
        self.assertEqual([], self.titles())
        self.assertIn("已完成", dropped[0])
        long_ago = local(datetime.now(timezone.utc) - timedelta(days=30))
        with db.transaction(write=True) as conn:
            conn.execute("UPDATE todos SET updated_at=? WHERE id=?", (long_ago, done))
        candidates.queue("719", "file", [{"kind": "new_todo", "title": "提交周报"}])
        self.assertEqual(["提交周报"], self.titles())   # 周期性的事过了窗口可以再提

    def test_closed_days_zero_compares_only_with_live_and_suggested(self):
        done = db.add_todo("提交周报", project="719")
        db.update_todo(done, status="done")
        db.set_setting("reconcile_closed_days", "0")
        candidates.queue("719", "file", [{"kind": "new_todo", "title": "提交周报"}])
        self.assertEqual(["提交周报"], self.titles())

    def test_reworded_earlier_suggestion_is_not_queued_again_unless_revived(self):
        ids, _ = candidates.queue("719", "file", [{"kind": "new_todo", "title": "整理例行周报模板"}])
        candidates.review(ids[0], "pm", approve=False)
        _, dropped = candidates.queue("719", "file", [{"kind": "new_todo", "title": "整理例行周报模板。"}])
        self.assertIn("已忽略", dropped[0])
        with db.transaction(write=True) as conn:
            conn.execute("UPDATE candidates SET status='expired' WHERE id=?", (ids[0],))
        again, _ = candidates.queue("719", "file", [{"kind": "new_todo", "title": "整理例行周报模板。"}], revive=True)
        self.assertEqual(1, len(again))

    def test_collector_skips_what_the_ledger_already_has(self):
        def collect(project):
            return [] if project != "719" else [{"kind": "new_todo", "title": "催供应商回复排期", "origin_ref": "M1"},
                    {"kind": "new_todo", "title": "发出会议纪要", "origin_ref": "M1"}]

        with patch.dict(candidates._collectors, {"meeting": collect}, clear=True):
            self.assertEqual(1, candidates.collect())
            self.assertEqual(0, candidates.collect())   # 再收一遍也不会重复
        self.assertEqual(["发出会议纪要"], self.titles())


class AbsorbDedupeTests(AbsorbCase):
    """资料吸收（会议 AI 建议走同一个 read_batch）：新增的先对账，像的由模型判断并入已有。"""

    def setUp(self):
        super().setUp()
        self.todo = db.add_todo("完成接口联调", project="719", owner="张三")
        self.material("周报/1201.md", "# 本周\n接口联调由张三负责，联调已完成一半。")
        sources.scan("719")

    def test_near_new_todo_is_judged_and_becomes_a_note_on_the_existing_one(self):
        model = FakeModel(
            {"changes": [{"op": "new_todo", "title": "完成接口联调工作", "owner": "张三", "evidence": evidence()}]},
            {"results": [{"i": 1, "decision": "merge", "n": f"T{self.todo}", "note": "联调已完成一半"}]})
        run, _ = self.run_all(model)
        self.assertEqual(2, len(model.calls))
        self.assertIn(f"T{self.todo}", model.calls[1][1]["content"])
        self.assertEqual(2, run["calls"])   # 对账那次也记进当天用量
        [row] = self.queued()
        self.assertEqual(("update_todo", self.todo, "note"),
                         (row["payload"]["kind"], row["payload"]["id"], row["payload"]["field"]))

    def test_exact_repeat_needs_no_extra_call(self):
        model = FakeModel({"changes": [{"op": "new_todo", "title": "完成接口联调", "evidence": evidence()}]})
        run, _ = self.run_all(model)
        self.assertEqual(1, len(model.calls))
        self.assertEqual([], self.queued())
        self.assertEqual(1, run["confirmed"])


class ChatToolTests(unittest.TestCase):
    """对话里用户亲自在场：重复的当场退回并指明是哪条，像的照收但告诉模型，合并也能在对话里提。"""

    def setUp(self):
        setup_world(self)
        self.open = db.add_todo("催供应商回复排期", project="719")
        self.dup = db.add_todo("催供应商回复排期时间", project="719")

    def call(self, **args):
        user = db.get_user("pm")
        ctx = agent.Ctx(user=user, role=user["role"], chat_id="chat", chat_type="p2p", project="719",
                        deadline=time.monotonic() + 60)
        result = asyncio.run(agent._execute(agent.Call("t", "propose_ledger_changes", json.dumps(args)), ctx))
        return json.loads(result["content"]), ctx

    def test_repeat_is_sent_back_with_the_existing_entry(self):
        out, ctx = self.call(items=[{"kind": "new_todo", "title": "催供应商回复排期"},
                                    {"kind": "new_todo", "title": "准备客户评审材料"}])
        self.assertEqual(1, out.get("accepted"), out)
        self.assertEqual(f"#T{self.open}", out["rejected"][0]["existing"])
        self.assertIn("update_todo", out["rejected"][0]["reason"])
        self.assertNotIn("next", out)
        self.assertEqual(["准备客户评审材料"], [item["title"] for item in ctx.proposals])

    def test_near_one_is_accepted_with_a_hint(self):
        out, _ = self.call(items=[{"kind": "new_todo", "title": "催供应商回复交样排期"}])
        self.assertEqual(1, out.get("accepted"), out)
        self.assertTrue(out["similar"][0]["similar_to"])
        self.assertIn("merge", out["similar_note"])

    def test_merge_can_be_proposed_in_chat(self):
        out, ctx = self.call(items=[{"kind": "merge_todo", "keep_id": self.open, "merge_ids": [self.dup]}])
        self.assertEqual(1, out.get("accepted"), out)
        self.assertEqual([self.dup], ctx.proposals[0]["merge_ids"])


class OpsTests(unittest.TestCase):
    """人手（命令、后台）和外部 AI（MCP）直接建条目时照建，但提示像的；合并走同一套 ledger 校验并记审计。"""

    def setUp(self):
        setup_world(self)
        self.keep = db.add_todo("催供应商回复排期", project="719")
        self.elsewhere = db.add_todo("催供应商回复排期", project="other")

    def test_add_reports_a_similar_live_entry(self):
        made = ops.call("todo.add", {"title": "催供应商回复排期"}, pm())
        self.assertEqual(f"#T{self.keep}", made["similar"]["ref"])
        plain = ops.call("todo.add", {"title": "准备客户评审材料"}, pm())
        self.assertNotIn("similar", plain)
        risk = ops.call("fact.add", {"type": "risk", "title": "芯片延期"}, pm())
        again = ops.call("fact.add", {"type": "risk", "title": "芯片延期"}, pm())
        self.assertNotIn("similar", risk)
        self.assertEqual(f"#{risk['id']}", again["similar"]["ref"])

    def test_merge_retires_the_repeats_and_is_audited(self):
        dup = ops.call("todo.add", {"title": "催供应商回复排期时间"}, pm())["id"]
        merged = ops.call("todo.merge", {"keep_id": self.keep, "merge_ids": [dup], "append_text": "两条是一件事"},
                          pm())
        self.assertEqual([f"#T{dup}"], merged["merged"])
        self.assertEqual("cancelled", db.get_todo(dup)["status"])
        self.assertIn("两条是一件事", db.get_todo(self.keep)["body"])
        self.assertEqual("todo.merge", db.list_op_log("719")[0]["op"])
        with self.assertRaises(ops.OpError):   # 别的项目的不能并进来
            ops.call("todo.merge", {"keep_id": self.keep, "merge_ids": [self.elsewhere]}, pm())


if __name__ == "__main__":
    unittest.main()
