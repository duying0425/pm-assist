"""冷启动回放工具：用假模型跑通两种节奏，评分能分出好坏。真实模型的结果要在有密钥的机器上跑。"""
import asyncio
import json
import re
import unittest

import support  # noqa: F401  (stubs the scheduler and the environment)
from evals import coldstart

TASK, PLAN, WEEKLY = "立项/项目任务书.md", "计划/总体计划.md", "周报/1214.md"
MEETING, SUPPLIER, LATE = "会议纪要/1210 客户周会.md", "沟通/1212 供应商沟通.md", "周报/1221.md"
OLD = "历史/2025-03-18 远山项目预研总结.md"


def person(name, role, side, quote):
    return {"name": name, "role": role, "side": side, "quote": quote}


DRAFTS = {
    TASK: {"profile": [
        {"field": "summary", "value": "为星河汽车 H7 车型开发自动泊车域控软件并量产", "quote": "开发 H7 车型的自动泊车域控软件"},
        {"field": "client", "value": "星河汽车", "quote": "受星河汽车委托"},
        {"field": "phase", "value": "设计", "quote": "当前处于设计阶段"},
        {"field": "goals", "value": ["2027 年 9 月 30 日量产", "泊车成功率不低于 95%", "量产前严重缺陷清零"],
         "quote": "泊车成功率不低于 95%"}],
        "people": [person("赵敏", "项目经理", "我方", "项目经理：赵敏"), person("陈立", "技术负责人", "我方", "软件负责人：陈立"),
                   person("王海", "客户接口人", "客户", "客户接口人：王海"), person("孙哲", "客户决策人", "客户", "客户决策人：孙哲")]},
    SUPPLIER: {"people": [person("吴倩", "供应商接口", "供应商", "华芯科技对接人吴倩")]}}


def milestone(ref, title, due, quote):
    return {"op": "new_fact", "type": "milestone", "title": title, "due_date": due, "importance": 5,
            "evidence": {"file": ref, "quote": quote}}


def todo(ref, title, owner, due, quote):
    return {"op": "new_todo", "title": title, "owner": owner, "due_date": due, "importance": 4,
            "evidence": {"file": ref, "quote": quote}}


CHANGES = {
    PLAN: [milestone(PLAN, "设计评审", "2026-12-24", "设计评审 | 2026-12-24"), milestone(PLAN, "A 样交付", "2027-01-20", "A 样交付 | 2027-01-20"),
           milestone(PLAN, "B 样交付", "2027-04-15", "B 样交付 | 2027-04-15"), milestone(PLAN, "DV 试验完成", "2027-06-30", "DV 试验完成 | 2027-06-30"),
           milestone(PLAN, "量产（SOP）", "2027-09-30", "量产（SOP） | 2027-09-30")],
    WEEKLY: [{"op": "new_fact", "type": "risk", "title": "域控芯片供货不足可能影响 A 样", "importance": 5,
              "evidence": {"file": WEEKLY, "quote": "域控芯片供货风险未解除"}},
             todo(WEEKLY, "把设计评审材料发给客户", "陈立", "2026-12-21", "12 月 21 日前把设计评审材料发给客户"),
             todo(WEEKLY, "确认 1 月测试场地", "周岚", "2026-12-18", "12 月 18 日前确认 1 月测试场地")],
    MEETING: [todo(MEETING, "提供 CAN 通信矩阵", "王海", "2026-12-16", "王海 12 月 16 日前提供 H7 车型的 CAN 通信矩阵")],
    LATE: [milestone(LATE, "A 样客户验收评审", "2027-02-10", "2027 年 2 月 10 日 A 样客户验收评审")]}


class Model:
    """看提示属于哪一步、读的是哪份资料，给出写好的回答。"""

    def __init__(self, picks, drafts=DRAFTS, changes=CHANGES):
        self.picks, self.drafts, self.changes, self.steps, self.systems = picks, drafts, changes, [], {}

    async def __call__(self, messages, max_tokens):
        system, user = messages[0]["content"], messages[1]["content"]
        if "资料目录（共" in user:
            self.steps.append("pick")
            rows = dict((ref, int(number)) for number, ref in re.findall(r"^(\d+) \| (.+?) \| ", user, re.M))
            answer = {"docs": [{"n": rows[ref], "reason": "说明项目情况"} for ref in self.picks if ref in rows]}
        else:
            ref = next((ref for ref in (*self.picks, LATE) if f"《{ref}》" in user or f"路径：{ref} " in user), "")
            step = "draft" if "起草项目档案" in system else "baseline"
            self.steps.append(step)
            self.systems.setdefault(step, system)
            answer = self.drafts.get(ref, {}) if step == "draft" else {"changes": self.changes.get(ref, [])}
        return json.dumps(answer, ensure_ascii=False), {"prompt": 100, "completion": 10}


class ColdstartEvalTests(unittest.TestCase):
    def replay(self, *args, slow=False, fill=False, **kwargs):
        self.model = Model(*args, **kwargs)
        return asyncio.run(coldstart.replay(model_call=self.model, slow=slow, fill=fill))

    def test_a_good_model_passes(self):
        report = self.replay([TASK, PLAN, WEEKLY, MEETING, SUPPLIER])
        self.assertEqual([], report.failures(), report)
        self.assertEqual({TASK, PLAN, WEEKLY, MEETING, SUPPLIER}, set(report.docs))
        self.assertEqual((1.0, 1.0), (report.metrics["profile_recall"], report.metrics["milestone_recall"]))
        self.assertEqual(11, report.calls)
        self.assertEqual(["干系人·周岚", "风险或待办·应对方案"], report.missed)
        self.assertIn("结论：通过", coldstart.show(report, "测试"))

    def test_slow_confirmation_reads_the_new_materials(self):
        report = self.replay([TASK, PLAN, WEEKLY, MEETING, SUPPLIER], slow=True)
        self.assertEqual([], report.failures(), report)
        self.assertIn(LATE, report.docs)
        self.assertFalse([row for row in report.missed if "验收" in row])
        self.assertFalse([row for row in report.extra if "设计评审" in row])      # 已经过去的节点不进基线

    def test_filling_only_counts_what_the_ledger_lacks(self):
        known = ("设计评审", "B 样交付", "域控芯片供货不足可能影响 A 样", "确认 1 月测试场地")
        good = {ref: [row for row in rows if row["title"] not in known] for ref, rows in CHANGES.items()}
        docs = [TASK, PLAN, WEEKLY, MEETING, SUPPLIER]
        report = self.replay(docs, changes=good, fill=True)
        self.assertEqual([], report.failures(), report)
        self.assertEqual((1.0, 1.0), (report.metrics["milestone_recall"], report.metrics["milestone_precision"]))
        self.assertIn("查漏补缺", self.model.systems["baseline"])
        note = {"op": "note", "id": "F3", "value": "华芯科技先确认六成，其余 12 月 20 日前答复", "importance": 5,
                "evidence": next(row for row in CHANGES[WEEKLY] if "芯片" in row["title"])["evidence"]}
        noted = self.replay(docs, changes={**good, WEEKLY: [*good[WEEKLY], note]}, fill=True)
        self.assertEqual([], noted.failures(), noted)                   # 已有条目的进展不算重复
        self.assertEqual(["芯片供货不足，可能影响 A 样：华芯科技先确认六成，其余 12 月 20 日前答复"], noted.updates)
        report = self.replay(docs, fill=True)                           # 已有的又提一遍：算没通过
        self.assertIn("客户设计评审（提成「设计评审」）", report.repeated)
        self.assertIn("台账里已有的又提了一遍", "".join(report.failures()))

    def test_pending_profile_suggestions_are_readable_for_the_model(self):
        seen = []
        model = Model([TASK, PLAN])

        async def call(messages, max_tokens):
            seen.append(messages[1]["content"])
            return await model(messages, max_tokens)

        asyncio.run(coldstart.replay(model_call=call))
        self.assertIn("待审 新增人员并登记为项目干系人 · 陈立：陈立（内部·技术负责人）", seen[-1])
        self.assertNotIn("None", seen[-1])

    def test_an_empty_or_careless_model_fails(self):
        report = self.replay([TASK, PLAN], drafts={}, changes={})
        self.assertEqual(4, len(report.failures()))
        careless = {**DRAFTS, OLD: {"people": [person("钱峰", "客户接口人", "客户", "当时的客户接口人是钱峰")]}}
        report = self.replay([TASK, PLAN, WEEKLY, OLD], drafts=careless)
        self.assertEqual(["钱峰"], report.leaked)
        self.assertIn("未通过", coldstart.show(report, "测试"))

    def test_a_stuck_run_is_reported(self):
        report = self.replay([])
        self.assertIn("没有挑出", report.error)
        self.assertEqual([report.error], report.failures())


if __name__ == "__main__":
    unittest.main()
