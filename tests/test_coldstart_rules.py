"""冷启动 P5c 用到的通用规则：项目模板、短文本相似度、送审门槛、对账、审核时改内容、干系人参与分拣、会议标题归并。"""
import asyncio
import json
import unittest
from datetime import date, datetime, timedelta, timezone

from support import setup_world
import absorb
import bootstrap_draft
import candidates
import db
import gates
import onboarding
import people
import project_profile
import reconcile
import roster
import routing
import settings
import similarity
import stakeholders
import templates

NOW = datetime.now(timezone.utc)


class RuleTests(unittest.TestCase):
    def test_similarity_orders_by_closeness(self):
        index = similarity.Index([(1, "完成接口联调"), (2, "供应商芯片可能延期两周"), (3, "")])
        hits = index.nearest("芯片供货可能延期两周")
        self.assertEqual(2, hits[0].key)
        self.assertEqual(1.0, round(similarity.ratio("A 样交付", "Ａ样交付。"), 3))
        self.assertEqual(0.0, similarity.ratio("接口", "预算"))
        self.assertFalse(index.nearest("预算"))
        self.assertFalse(similarity.Index([]).nearest("什么都没有"))

    def test_gates_check_importance_then_the_quote(self):
        text = {"a.md": "芯片供货可能延期两周，\n影响 A 样交付。"}
        good = {"importance": 4, "evidence": {"ref": "a.md", "quote": "芯片供货可能延期两周 影响A样"}}
        context = gates.Context(text, 4)
        self.assertEqual("", gates.run(good, context))
        self.assertIn("重要性", gates.run({**good, "importance": "3"}, context))
        self.assertIn("重要性", gates.run({**good, "importance": None}, context))
        for quote in ("原文里没有这句话", "芯片", ""):
            self.assertIn("找不到", gates.run({**good, "evidence": {"ref": "a.md", "quote": quote}}, context), quote)
        self.assertEqual("", gates.run({**good, "evidence": {"ref": "a.md", "quote": "芯片供货可能……影响 A 样交付"}}, context))
        self.assertIn("出处", gates.run({"importance": 5}, context))
        self.assertEqual("", gates.run({"importance": 5}, context, names=("importance",)))
        self.assertEqual("", gates.run(good, gates.Context(text)))      # 没设下限时不看重要性

    def test_meeting_titles_group_into_series(self):
        for title, expected in (("12-08 719 周例会（第 3 次）", "周例会"), ("2026年11月26日 客户周会", "客户周会"),
                                ("719项目周会1126", "项目周会"), ("第十二次项目例会", "项目例会"), ("2026-12-08", "")):
            self.assertEqual(expected, bootstrap_draft.series_name(title), title)
        days = [date(2026, 12, 1) + timedelta(days=gap) for gap in (0, 7, 14, 28)]
        self.assertEqual("每周", bootstrap_draft._frequency(days))
        self.assertEqual("", bootstrap_draft._frequency([date(2026, 1, 1), date(2026, 3, 1)]))

    def test_baseline_keeps_only_what_is_still_running(self):
        today = date(2026, 12, 25)
        rows = [{"type": "milestone", "title": "已到期", "due_date": "2026-12-24"},
                {"type": "milestone", "title": "没到期", "due_date": "2027-01-20"}, {"type": "risk", "title": "风险"},
                {"kind": "new_todo", "title": "待办"}]

        def kept(day):
            return [row["title"] for row in bootstrap_draft.current_only(rows, {"date": day}, today, 30)]

        self.assertEqual(["没到期", "风险", "待办"], kept("2026-12-01"))          # 写的时候还没到期，现在说不准
        self.assertEqual(["已到期", "没到期", "风险", "待办"], kept("2026-12-25"))  # 到期后写的资料仍列着：真拖着
        self.assertEqual(["没到期"], kept("2026-10-01"))
        self.assertEqual(["没到期", "风险", "待办"], kept(""))

    def test_long_listings_keep_recent_and_shallow_materials(self):
        items = [{"ref": f"深/很深/{n}.md", "source_date": f"2026-{n // 28 + 1:02d}-{n % 28 + 1:02d}"} for n in range(60)]
        items.append({"ref": "章程.md", "source_date": "2020-01-01"})
        shown = [item["ref"] for item in bootstrap_draft.listed(items, 10)]
        self.assertEqual(10, len(shown))
        self.assertIn("章程.md", shown)
        self.assertEqual("深/很深/59.md", shown[0])


class TemplateTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_shipped_templates_load_and_bad_files_are_refused(self):
        self.assertIn("客户量产交付", templates.names())
        self.assertEqual(len(templates.names()), len(list(templates.DIRECTORY.glob("*.yaml"))))
        for text, message in (("name: x\nroles: [没有的角色]", "角色"), ("name: x\n乱写: 1", "不认识的键"),
                              ("order: 1", "name"), ("name: x\nprofile: {phase: {options: [没有]}}", "选项"),
                              ("name: x\nprofile: {没有的栏目: {ask: 1}}", "栏目"), ("name: [", "YAML"),
                              ("name: x\nmilestones: [{title: a, week: 一}]", "week")):
            with self.assertRaisesRegex(templates.TemplateError, message):
                templates.parse(text)

    def choose(self, name, project="719"):
        project_profile.save(project, templates.FIELD, name, actor="pm")

    def test_choosing_a_template_sets_the_projects_defaults(self):
        self.assertIsNone(templates.of("719"))
        self.assertEqual("", templates.prompt("719"))
        before = absorb.EXTRACT_INCLUDE.get(project="719")
        self.choose("客户量产交付")
        item = templates.of("719")
        self.assertEqual(item.lines["roles"], onboarding.CORE_ROLES.get(project="719"))
        self.assertEqual((*before, *item.lines["extract_include"]), absorb.EXTRACT_INCLUDE.get(project="719"))
        self.assertIn("合同", templates.prompt("719"))
        other = next(name for name in templates.names() if name != "客户量产交付")
        self.choose(other)                                         # 换模板：替换上一个模板写的
        self.assertNotIn(item.lines["extract_include"][0], absorb.EXTRACT_INCLUDE.get(project="719"))
        settings.update("onboarding_core_roles", "发起人", "pm", project="719")
        self.choose("客户量产交付")                                   # 人改过的不动
        self.assertEqual(("发起人",), onboarding.CORE_ROLES.get(project="719"))
        project_profile.clear("719", templates.FIELD, actor="pm")
        self.assertEqual(before, absorb.EXTRACT_INCLUDE.get(project="719"))
        self.assertEqual(before, absorb.EXTRACT_INCLUDE.get())       # 全局值从头到尾没变

    def test_milestones_count_from_the_start_date(self):
        self.assertFalse(templates.milestones_from("719", date(2027, 1, 4)))
        self.choose("客户量产交付")
        rows = templates.milestones_from("719", date(2027, 1, 4))
        self.assertEqual(("项目启动会", "2027-01-11"), (rows[0]["title"], rows[0]["due_date"]))

    def test_copying_a_project_brings_no_people(self):
        project_profile.save("other", "client", "星河汽车", actor="other-pm")
        project_profile.save("other", "regular_meetings", "周例会 | 每周一 | 张三", actor="other-pm")
        project_profile.save("other", "goals", "别的项目的目标", actor="other-pm")
        rows = {row["field"]: row["value"] for row in templates.copy_from("719", "other")}
        self.assertEqual({"client", "regular_meetings"}, set(rows))
        self.assertNotIn("张三", json.dumps(rows, ensure_ascii=False))
        with self.assertRaises(templates.TemplateError):
            templates.copy_from("other", "719")


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        self.calls = []

    def check(self, *proposals, answer=None, calls_left=5):
        async def model(messages, max_tokens):
            self.calls.append(messages[1]["content"])
            if isinstance(answer, Exception):
                raise answer
            return json.dumps({"results": answer or []}, ensure_ascii=False), {"prompt": 1}

        self.used = []
        return asyncio.run(reconcile.run("719", list(proposals), model_call=model, calls_left=calls_left,
                                         record_call=self.used.append, now=NOW))

    def todo(self, title, **extra):
        return {"kind": "new_todo", "title": title, **extra}

    def test_the_same_progress_from_two_documents_is_kept_once(self):
        def note(number, value, day):
            return {"kind": "update_fact", "id": number, "field": "note", "value": value, "evidence": {"date": day}}

        result = self.check(note(3, "先到货六成，其余 12-20 前答复", "2026-12-12"), note(3, "先到货六成，其余12-20前答复。", "2026-12-14"),
                            note(3, "备选供应商已送样", "2026-12-14"), note(4, "先到货六成，其余 12-20 前答复", "2026-12-12"))
        self.assertEqual([(3, "2026-12-14"), (3, "2026-12-14"), (4, "2026-12-12")],
                         [(row["id"], row["evidence"]["date"]) for row in result.proposals])

    def test_same_item_is_confirmed_instead_of_added(self):
        number = db.add_todo("完成接口联调", project="719")
        result = self.check(self.todo("完成接口联调。"), self.todo("准备客户评审材料"))
        self.assertEqual([number], result.verified["todos"])
        self.assertEqual(["准备客户评审材料"], [row["title"] for row in result.proposals])
        self.assertFalse(self.calls)

    def test_different_batch_owner_or_project_is_not_the_same(self):
        db.add_todo("交付 A 样", project="719")
        db.add_todo("完成接口联调", project="719", owner="张三")
        db.add_todo("只在别的项目里有", project="other")
        result = self.check(self.todo("交付 B 样"), self.todo("完成接口联调", owner="李四"), self.todo("只在别的项目里有"),
                            calls_left=0)
        self.assertEqual(3, len(result.proposals))              # 没有额度时按新的提，不丢
        self.assertFalse(self.calls)

    def test_model_settles_the_similar_ones(self):
        number = db.add_todo("完成接口联调", project="719", owner="张三", due_date="2026-12-10")
        item = self.todo("完成接口联调", owner="张三", due_date="2026-12-20", evidence={"ref": "a.md"})
        merged = self.check(item, answer=[{"i": 1, "decision": "merge", "n": f"T{number}", "note": "推迟十天"}])
        self.assertEqual([("update_todo", "due_date", "2026-12-20"), ("update_todo", "note", "推迟十天")],
                         [(row["kind"], row["field"], row["value"]) for row in merged.proposals])
        self.assertTrue(all(row["evidence"] for row in merged.proposals))
        self.assertEqual(1, len(self.used))
        self.assertEqual([number], self.check(item, answer=[{"i": 1, "decision": "noop"}]).verified["todos"])
        for answer in ([], [{"i": 1, "decision": "merge", "n": "T999"}], absorb.AbsorbModelError("坏了")):
            self.assertEqual([item], self.check(item, answer=answer).proposals)     # 判断不了就按新的提

    def test_ignored_suggestions_are_not_proposed_again(self):
        ids, _ = candidates.queue("719", "file", [self.todo("整理例行周报")])
        candidates.review(ids[0], "pm", approve=False)
        result = self.check(self.todo("整理例行周报"))
        self.assertFalse(result.proposals)
        self.assertIn("已忽略", result.dropped[0])

    def test_one_batch_keeps_the_newest_and_fills_gaps(self):
        result = self.check(
            self.todo("完成接口联调", owner="张三", evidence={"ref": "旧.md", "date": "2026-11-01"}),
            self.todo("完成接口联调", due_date="2026-12-20", evidence={"ref": "新.md", "date": "2026-12-01"}),
            {"kind": "update_todo", "id": 1, "field": "owner", "value": "王五"})
        self.assertEqual(2, len(result.proposals))
        kept = next(row for row in result.proposals if row["kind"] == "new_todo")
        self.assertEqual(("新.md", "张三", "2026-12-20"), (kept["evidence"]["ref"], kept["owner"], kept["due_date"]))


class ReviewTests(unittest.TestCase):
    """审核时改内容、没人处理过的建议重新提出。"""

    def setUp(self):
        setup_world(self)

    def queue(self, **kwargs):
        return candidates.queue("719", "draft", [{"kind": "update_profile", "field": "client", "value": "星河汽车",
                                                  "origin_ref": "B1"}], **kwargs)[0]

    def test_amended_value_is_checked_and_recorded(self):
        number = self.queue()[0]
        result = candidates.review(number, "pm", approve=True, amend={"value": "星河汽车研究院"})
        self.assertEqual("approved", result["status"])
        self.assertEqual("星河汽车研究院", project_profile.get("719")["client"])
        row = db.get_candidate(number)
        self.assertEqual("星河汽车研究院", row["payload"]["value"])
        self.assertIn("星河汽车研究院", row["payload"]["detail"])

    def test_bad_amendment_is_not_written(self):
        result = candidates.review(self.queue()[0], "pm", approve=True, amend={"value": ""})
        self.assertEqual("failed", result["status"])
        self.assertFalse(project_profile.get("719"))

    def test_only_undecided_suggestions_come_back(self):
        number = self.queue()[0]
        self.assertFalse(self.queue(revive=True))               # 还在等审，不重复
        with db.transaction(write=True) as conn:
            db.finish_candidate(conn, number, "expired", reviewer="")
        self.assertFalse(self.queue())                          # 日常来源不重提
        self.assertEqual([number], self.queue(revive=True))
        self.assertEqual(("pending", None), tuple(db.get_candidate(number)[key] for key in ("status", "pushed_at")))
        candidates.review(number, "pm", approve=False)
        self.assertFalse(self.queue(revive=True))               # 人忽略过的不再提


class RoutingTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_registered_stakeholders_count_for_their_project(self):
        node = db.add_org_unit("person", "王海")
        link = stakeholders.link("719", node, {"role": "客户接口人", "side": "客户"})
        score = roster.build(["719", "other"]).score([people.PersonMention("王海", "attendee", "", "")])
        self.assertEqual([("719", roster.STAKEHOLDER)], score.ranked())
        self.assertEqual("项目干系人", score.evidence["719"][0].signal.text(180))
        stakeholders.change(link, {"active": False})
        self.assertFalse(roster.build(["719", "other"]).score([people.PersonMention("王海", "attendee", "", "")]).ranked())

    def test_summary_helps_the_routing_model(self):
        record = db.get_project_by_name("719")
        self.assertEqual(record.get("description") or "", routing._description(record))
        project_profile.save("719", "summary", "泊车域控量产开发", actor="pm")
        self.assertIn("泊车域控量产开发", routing._description(record))


if __name__ == "__main__":
    unittest.main()
