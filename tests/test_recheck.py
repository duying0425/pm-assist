"""读完资料再对一遍（recheck.py）：重复的、后来说法变了的、原话里看不出来的收回，别的照旧。"""
import unittest
from datetime import timedelta
from unittest.mock import patch

import absorb
import briefing
import candidates
import db
import quiet
import recheck
import settings
import sources
from test_looking import LookingCase, new, update
from test_tracking import FakeModel

OLD, LATE = "2026-12-24_计划.md", "2026-12-29_周报.md"
OTHER = "2026-12-28_纪要.md"


def answer(*verdicts):
    """按顺序：(判断, 哪一条)。"""
    return {"results": [{"i": number, "verdict": verdict, "n": cited, "why": "郑老师收到了"}
                        for number, (verdict, cited) in enumerate(verdicts, 1)]}


class RecheckCase(LookingCase):
    def reads(self, changes, *verdicts, paths=(OLD, LATE)):
        """看这几份，读出 changes，再对一遍时答 verdicts。返回 (发出的卡片, 对一遍时给模型看的)。"""
        self.start(*paths)
        cards = self.read(replies=[{"changes": changes}, *([answer(*verdicts)] if verdicts else [])])
        return cards, self.model.calls[1][1]["content"] if len(self.model.calls) > 1 else ""

    def start(self, *paths):
        import looking
        looking.start(db.get_user("pm"), "719", paths=list(paths))

    def state(self, title):
        """这条建议现在怎样，为什么。"""
        row = next(row for row in db.list_candidates(projects=["719"], status=None) if title in (
            row["payload"].get("title"), row["payload"].get("value"), row["payload"].get("entity_title")))
        return row["status"], row["error"]


class WithdrawTests(RecheckCase):
    def test_an_old_plan_already_carried_out_is_not_kept(self):
        self.file(OLD, "# 计划\n周五给郑老师送检温控样件")
        self.file(LATE, "# 周报\n温控样件周五已经送检，郑老师收到了")
        (card,), shown = self.reads([new("温控样件送检", OLD, "周五给郑老师送检温控样件")], ("stale", "B1"))
        self.assertIn("B1（2026-12-29，2026-12-29_周报.md）", shown)
        self.assertNotIn("A1", shown)
        self.assertEqual("看完了，没有要更新的", card["title"])
        status, why = self.state("温控样件送检")
        self.assertEqual("expired", status)
        self.assertIn("后来的说法不同：郑老师收到了（2026-12-29_周报.md）", why)
        run = db.list_absorb_runs(project="719")[0]
        self.assertEqual((2, 0, 1), (run["calls"], run["proposed"], run["dropped"]))

    def test_a_later_file_read_before_counts_too(self):
        """更晚的那份是以前读过的，这次没有一起读。"""
        self.file(LATE, "# 周报\n温控样件周五已经送检，郑老师收到了")
        self.reads([], paths=[LATE])
        self.file(OLD, "# 计划\n周五给郑老师送检温控样件")
        _, shown = self.reads([new("温控样件送检", OLD, "周五给郑老师送检温控样件")], ("stale", "B1"), paths=[OLD])
        self.assertIn("2026-12-29_周报.md", shown)
        self.assertEqual("expired", self.state("温控样件送检")[0])

    def test_said_again_in_other_words(self):
        live = self.todo("请郑老师安排温控样件送到实验室检测")
        refused, _ = candidates.queue("719", "file", [new("显示屏支架开模", OLD, "支架要开模") | {"kind": "new_todo", "evidence": {
            "ref": OLD, "date": "2026-12-24", "quote": "支架要开模"}}])
        candidates.review(refused[0], "pm", approve=False)
        self.file(LATE, "# 周报\n温控样件要送检。支架开模的事也要定。电源线束另外找人画")
        _, shown = self.reads([new("温控样件下周送检", LATE, "温控样件要送检"), new("支架开模时间和模具厂定下来", LATE, "支架开模的事也要定"),
                              new("电源线束图纸", LATE, "电源线束另外找人画")], ("repeat", "A1"), ("repeat", "A1"), paths=[LATE])
        self.assertIn("A1 （在用）请郑老师安排温控样件送到实验室检测", shown)
        self.assertIn("A1 （已忽略）显示屏支架开模 · 说明：支架要开模", shown)
        self.assertNotIn("待办：电源线束", shown)                                 # 没有像的，不用对
        self.assertEqual(["expired", "expired", "pending"], [self.state(title)[0] for title in ("温控样件下周送检", "支架开模时间和模具厂定下来", "电源线束图纸")])
        self.assertTrue(db.get_todo(live)["last_verified_at"])

    def test_two_files_on_one_matter_keep_the_later(self):
        """一批里两份资料用不同的话说同一件事：留晚的那条，早的那次算又提到一次。"""
        self.file(OLD, "# 计划\n温控样件送检要排上")
        self.file(OTHER, "# 纪要\n和郑老师约时间把温控样件送过去")
        _, shown = self.reads([new("温控样件送检要排上", OLD, "温控样件送检要排上"), new("和郑老师约时间把温控样件送过去", OTHER, "和郑老师约时间把温控样件送过去")],
                             ("repeat", "A1"), paths=[OLD, OTHER])
        self.assertTrue(shown.startswith("1. 待办：温控样件送检要排上"), shown)       # 晚的那条没有更晚的可对，不送
        self.assertIn("A1 （待审）和郑老师约时间把温控样件送过去", shown)
        self.assertEqual(["expired", "pending"], [self.state(title)[0] for title in ("温控样件送检要排上", "和郑老师约时间把温控样件送过去")])
        kept = next(row for row in db.list_candidates(projects=["719"]) if row["status"] == "pending")
        self.assertEqual([{"ref": OLD, "date": "2026-12-24"}], kept["payload"]["again"])

    def test_not_in_the_quote(self):
        self.todo("温控样件的图纸要重新画一版")
        self.file(LATE, "# 周报\n例：温控样件外协加工")
        self.reads([new("温控样件外协加工", LATE, "例：温控样件外协加工")], ("none", ""), paths=[LATE])
        self.assertIn("原话里看不出这件事", self.state("温控样件外协加工")[1])


    def test_refused_before_is_found_by_what_it_said(self):
        """忽略过的事换了标题再提：标题对不上，当时的说明和原话对得上。"""
        refused, _ = candidates.queue("719", "file", [{"kind": "new_fact", "type": "risk", "title": "台架还没有定下来", "body": "实机与台架要分开写结论",
                                                       "evidence": {"ref": OLD, "date": "2026-12-24", "quote": "实机、台架的结论分开写"}}])
        candidates.review(refused[0], "pm", approve=False)
        self.file(LATE, "# 周报\n报告里实机与台架分开写")
        _, shown = self.reads([new("区分两类测试的结论", LATE, "报告里实机与台架分开写")], ("repeat", "A1"), paths=[LATE])
        self.assertIn("A1 （已忽略）台架还没有定下来 · 说明：实机与台架要分开写结论；实机、台架的结论分开写", shown)
        self.assertEqual("expired", self.state("区分两类测试的结论")[0])


class HalfTests(RecheckCase):
    """留下来，但不照原样记的。"""

    def setUp(self):
        super().setUp()
        self.file(OLD, "# 计划\n温控样件周五送检")
        self.file(LATE, "# 周报\n温控样件送检改到下周一。其他照旧")

    def test_what_a_later_file_says_is_told_when_asking(self):
        (card,), _ = self.reads([new("温控样件送检", OLD, "温控样件周五送检")], ("differ", "B1"))
        self.assertEqual("pending", self.state("温控样件送检")[0])
        self.assertIn("不过《2026-12-29_周报》（12-29）里说「温控样件送检改到下周一」。要记成待办吗？", self.words(card))
        row = next(row for row in db.list_candidates(projects=["719"]) if row["payload"].get("title") == "温控样件送检")
        self.assertIn("改到下周一", briefing.unconfirmed(row)["later_material"])
        self.assertTrue(quiet.plain(briefing._new_text(row)[0]))

    def test_the_part_that_differs_is_quoted(self):
        """后来的一行里前半和原话一样，要告诉人的是不一样的后半；抄出来的话那一段里没有的，不用。"""
        said = {"title": "技术要求删去振动指标", "evidence": {"quote": "振动指标全文删去"}}
        item = recheck.Item({"payload": said}, recheck._said(said))
        row = recheck.Passage(LATE, "2026-12-29", "| 振动指标全文删去 | 部分落实：总体方案里还留着 |")
        self.assertEqual("部分落实：总体方案里还留着", recheck._saying(row, item, "部分落实：总体方案里还留着。"))
        self.assertEqual("振动指标全文删去", recheck._saying(row, item, "总体方案已经改好"))

    def test_what_was_said_later_is_written_with_it(self):
        """点了记下来，后来的说法一起写进去；撤回时一起去掉。"""
        number = self.todo("温控样件送检", created="2026-12-20 08:00:00")
        evidence = {"ref": OLD, "date": "2026-12-24", "quote": "温控样件周五送检"}
        later = {"later": {"ref": LATE, "date": "2026-12-29", "quote": "送检改到下周"}}
        ids, _ = candidates.queue("719", "file", [new("显示屏支架开模", OLD, "支架要开模") | {"kind": "new_todo", "body": "找模具厂", "evidence": evidence},
                                                 {"kind": "update_todo", "id": number, "field": "note", "value": "周五送检", "evidence": evidence}])
        with db.transaction(write=True) as conn:
            for row in db.get_candidates(ids):
                db.amend_candidate(conn, row["id"], {**row["payload"], **later})
        done = [candidates.review(number, "pm", approve=True) for number in ids]
        self.assertEqual("找模具厂\n后来《2026-12-29_周报》12-29里说「送检改到下周」", db.get_todo(done[0]["target_id"])["body"])
        self.assertIn("周五送检（《2026-12-24_计划》12-24）；后来《2026-12-29_周报》12-29里说「送检改到下周」", db.get_todo(number)["body"])
        self.assertTrue(candidates.undo(ids[1], "pm")["ok"])
        self.assertNotIn("送检改到下周", db.get_todo(number)["body"])

    def test_only_what_the_quote_says_is_kept(self):
        self.start(OLD, LATE)
        self.read(replies=[{"changes": [new("温控样件周五送检，通知客户到场", OLD, "温控样件周五送检") | {"body": "先电话确认"}]},
                           {"results": [{"i": 1, "basis": "周五送检", "verdict": "half", "fix": "周五把温控样件送检", "why": "没说客户"}]}])
        self.assertEqual(("pending", ""), self.state("温控样件周五送检"))             # 留的是原来的半句，不用它新写的
        self.assertEqual("先电话确认", next(iter(db.list_candidates(projects=["719"])))["payload"]["body"])

    def test_what_was_made_up_leaves_the_note_too(self):
        self.start(OLD, LATE)
        self.read(replies=[{"changes": [new("温控样件送检，通知客户到场", OLD, "温控样件周五送检") | {"body": "先电话确认。通知客户到场要提前两天"}]},
                           {"results": [{"i": 1, "verdict": "half", "fix": "温控样件送检", "why": "没说客户"}]}])
        self.assertEqual("先电话确认。", next(iter(db.list_candidates(projects=["719"])))["payload"]["body"])

    def test_what_the_same_file_says_elsewhere_stays(self):
        """给模型看的只有原话前后一小段，它说没提到的，在同一份资料的别处写着：标题不动。"""
        self.file(OLD, "# 计划\n温控样件周五送检\n" + "别的安排照旧，按原来的分工做\n" * 30 + "送检时通知客户到场")
        self.start(OLD, LATE)
        self.read(replies=[{"changes": [new("温控样件送检，通知客户到场", OLD, "温控样件周五送检")]},
                           {"results": [{"i": 1, "verdict": "half", "fix": "温控样件送检", "why": "没说客户"}]}])
        self.assertNotIn("客户到场", self.model.calls[1][1]["content"].partition("前后的文字")[2])
        self.assertEqual("pending", self.state("温控样件送检，通知客户到场")[0])

    def test_said_elsewhere_in_the_same_file_is_not_baseless(self):
        for title, state in (("通知客户到场", "pending"), ("预约实验室排期", "expired")):
            with self.subTest(title):
                payload = {"kind": "new_todo", "title": title, "evidence": {"ref": OLD, "date": "2026-12-24", "quote": "温控样件周五送检"}}
                ids, _ = candidates.queue("719", "file", [payload])
                item = recheck.Item(db.get_candidate(ids[0]), recheck._said(payload), around="温控样件周五送检，按原来的分工做",
                                    whole=[absorb.Piece(OLD, "2026-12-24", "计划 · L1-9", "送检时通知客户到场", "", 0)])
                recheck._settle("719", [item], {1: {"verdict": "none", "why": "没说"}}, recheck.Checked(), self.now)
                self.assertEqual(state, db.get_candidate(ids[0])["status"])


class KeepTests(RecheckCase):
    def setUp(self):
        super().setUp()
        self.file(OLD, "# 计划\n周五给郑老师送检温控样件")
        self.file(LATE, "# 周报\n温控样件送检的费用由郑老师出")
        self.changes = [new("温控样件送检", OLD, "周五给郑老师送检温控样件")]

    def test_what_cannot_be_pointed_at_is_kept(self):
        for verdict, cited in (("keep", ""), ("stale", ""), ("stale", "B9"), ("stale", "甲"), ("repeat", "B1"), ("不知道", "B1")):
            with self.subTest(verdict=verdict, cited=cited):
                out, row = recheck.Checked(), {"id": 7, "payload": {"kind": "new_todo"}}
                item = recheck.Item(row, [], [], [recheck.Passage(LATE, "2026-12-29", "费用由郑老师出")])
                recheck._settle("719", [item], {1: {"verdict": verdict, "n": cited}}, out, self.now)
                self.assertEqual(({}, set()), (out.withdrawn, out.ask))

    def test_a_record_about_something_else_is_not_a_repeat(self):
        """它说「已经记过了」，可指的那一条写的是别的事：新的照旧记着，要改的先问。"""
        for kind in ("new_todo", "update_todo"):
            for record, kept in (("编制对模型设计的要求", True), ("温控样件周五送检", False), ("NovaOS 界面改版", True)):
                with self.subTest(kind=kind, record=record):
                    payload = {"kind": kind, "title": "温控样件送检", "evidence": {"quote": "周五给郑老师送检温控样件"}}
                    item = recheck.Item({"id": 7, "payload": payload}, recheck._said(payload), [recheck.Record("meeting", 0, record, record)],
                                        usual=recheck._pairs("NovaOS"))          # 到处都有的产品名对上了不算
                    item.own = item.records[0] if kind == "update_todo" else None
                    out = recheck.Checked()
                    with patch.object(db, "get_candidate", return_value={"status": "done"}):
                        recheck._settle("719", [item], {1: {"verdict": "repeat", "n": "A1", "basis": "NovaOS 送检温控样件"}}, out, self.now)
                    self.assertEqual((set() if kept else {7}, {7} if kept else set()), (set(out.withdrawn), out.ask))
                    if kind == "update_todo" and not kept:              # 别的记录里写着，不等于要改的这条已经写着
                        item.own, out = None, recheck.Checked()
                        recheck._settle("719", [item], {1: {"verdict": "repeat", "n": "A1", "basis": "送检温控样件"}}, out, self.now)
                        self.assertEqual((set(), {7}), (set(out.withdrawn), out.ask))

    def test_out_of_date_for_a_reason_not_in_what_it_cites_is_kept(self):
        payload = {"kind": "new_todo", "title": "温控样件送检", "evidence": {"quote": "周五给郑老师送检温控样件"}}
        item = recheck.Item({"id": 7, "payload": payload}, recheck._said(payload), passages=[recheck.Passage(LATE, "2026-12-29", "温控样件周五已经送检")])
        for why, gone in (("周五已经送检", True), ("改走水路运输", False)):
            with self.subTest(why), patch.object(db, "get_candidate", return_value={"status": "done"}):
                out = recheck.Checked()
                recheck._settle("719", [item], {1: {"verdict": "stale", "n": "B1", "why": why}}, out, self.now)
                self.assertEqual(({7}, set()) if gone else (set(), {7}), (set(out.withdrawn), out.ask))

    def test_what_was_not_answered_is_asked_once_more(self):
        self.start(OLD, LATE)
        self.read(replies=[{"changes": self.changes}, {"results": []}, answer(("stale", "B1"))])
        self.assertEqual((3, "expired"), (len(self.model.calls), self.state("温控样件送检")[0]))

    def test_a_failed_check_keeps_everything(self):
        self.start(OLD, LATE)
        card, = self.read(replies=[{"changes": self.changes}, RuntimeError("网络断了")])
        self.assertEqual("看完了，719 有 1 处要跟你对一下", card["title"])
        self.assertEqual(("pending", ""), self.state("温控样件送检"))

    def test_answers_before_a_cut_still_count(self):
        self.start(OLD, LATE)
        cut = absorb.AbsorbModelError("输出被截断", {}, '{"results":[{"i":1,"verdict":"stale","n":"B1","why":"费用由郑老师出"},{"i":2,"ver')
        self.read(replies=[{"changes": self.changes}, cut])
        self.assertEqual("expired", self.state("温控样件送检")[0])

    def test_nothing_alike_and_nothing_later_needs_no_call(self):
        self.reads([new("电源线束图纸", LATE, "电源线束")], paths=[LATE])
        self.assertEqual(1, len(self.model.calls))

    def test_the_last_call_of_the_day_is_kept_for_it(self):
        with patch.object(absorb, "usage_left", return_value={"calls": 1, "chars": 100000}):        # 只剩一次：先读，不对了
            self.reads(self.changes, ("stale", "B1"))
        self.assertEqual((1, "pending"), (len(self.model.calls), self.state("温控样件送检")[0]))
        packed = []
        with patch.object(absorb, "usage_left", return_value={"calls": 3, "chars": 100000}), patch.object(
                absorb, "_pack", side_effect=lambda materials, **limits: packed.append(limits["calls_left"]) or ([], 0)):
            self.file(OTHER, "# 纪要\n别的事")
            self.reads([], paths=[OTHER])
        self.assertEqual([2], packed)

    def test_other_projects_read_as_before(self):
        settings.update("quiet_support", "0", "admin", project="719")
        sources.scan("719")
        run = absorb.request("719", requested_by="pm", include_history=True, settle=False, queued=True)
        self.assertTrue(run)
        self.read(replies=[{"changes": self.changes}])
        self.assertEqual(1, len(self.model.calls))
        self.assertEqual("pending", self.state("温控样件送检")[0])


class UpdateTests(RecheckCase):
    """中档会直接改的进展：过时的不写，一半过时的先问。"""

    def progress(self, *verdicts):
        settings.update("memory_auto_update", "medium", "admin", project="719")
        number = self.todo("温控样件送检", created="2026-12-20 08:00:00")
        self.file(OLD, "# 计划\n温控样件送检约在周五，等郑老师回复")
        self.file(LATE, "# 周报\n温控样件送检改到下周一，郑老师已经同意")
        self.reads([update(number, "note", "约在周五，等郑老师回复", OLD, "温控样件送检约在周五，等郑老师回复")], *verdicts)
        return db.get_todo(number)["body"], [row["status"] for row in db.list_candidates(projects=["719"], status=None)]

    def test_still_true_is_written(self):
        body, states = self.progress(("keep", ""))
        self.assertIn("约在周五", body)
        self.assertEqual(["approved"], states)

    def test_out_of_date_is_dropped(self):
        self.assertEqual(("", ["expired"]), self.progress(("stale", "B1")))

    def test_not_checked_is_asked(self):
        """该对的没对上（调用失败、漏答、次数用完）：不直接改。"""
        self.assertEqual(("", ["pending"]), self.progress())
        with patch.object(absorb, "usage_left", return_value={"calls": 1, "chars": 100000}):
            self.assertEqual("", self.progress()[0])

    def test_a_change_hung_on_the_wrong_matter_is_asked(self):
        """原话说的是给三家发材料，挂到了「节点表」上：模型说没问题也先问。"""
        settings.update("memory_auto_update", "medium", "admin", project="719")
        number = self.todo("五家时间节点表")
        self.file(OLD, "# 计划\n试验大纲今天就发给他们")
        self.reads([update(number, "note", "今天发出", OLD, "试验大纲今天就发给他们")], ("keep", ""), paths=[OLD])
        self.assertEqual("", db.get_todo(number)["body"])

    def test_what_another_record_says_counts(self):
        """后来的说法记在别的事项里：改动也看得到，可以算过时，不能算「已经写着」。"""
        other = self.todo("温控样件送检改到下周一，郑老师已经同意")
        self.assertEqual(("", ["expired"]), self.progress(("stale", "A2")))
        shown = self.model.calls[1][1]["content"]
        self.assertIn("A1 （在用）温控样件送检 ", shown)
        self.assertIn("A2 （在用）温控样件送检改到下周一", shown)
        self.assertEqual("open", db.get_todo(other)["status"])

    def test_half_out_of_date_or_contradicted_is_asked(self):
        for verdict in ("part", "differ", "none"):
            with self.subTest(verdict):
                self.assertEqual("", self.progress((verdict, "B1"))[0])
        self.assertEqual({"pending"}, {row["status"] for row in db.list_candidates(projects=["719"], status=None)})

    def test_half_said_is_cut_down_and_asked(self):
        out, evidence = recheck.Checked(), {"ref": OLD, "date": "2026-12-24", "quote": "约在周五"}
        number = self.todo("温控样件送检", created="2026-12-20 08:00:00")
        ids, _ = candidates.queue("719", "file", [{"kind": "update_todo", "id": number, "field": "note", "value": "约在周五，客户也来", "evidence": evidence}], hold=True)
        recheck._settle("719", [recheck.Item(db.get_candidate(ids[0]), [])], {1: {"verdict": "half", "fix": "给「温控样件送检」记上进展：约在周五。"}}, out, self.now)
        self.assertEqual({ids[0]}, out.ask)
        self.assertEqual("约在周五（《2026-12-24_计划》12-24）", db.get_candidate(ids[0])["payload"]["value"])

    def test_words_it_cannot_show_are_asked(self):
        out = recheck.Checked()
        item = recheck.Item({"id": 7, "payload": {"kind": "update_todo", "field": "note", "evidence": {"quote": "约在周五"}}}, [], around="送检约在周五")
        for basis, asked in (("约在周五", set()), ("", set()), ("客户已同意", {7})):
            with self.subTest(basis):
                recheck._settle("719", [item], {1: {"verdict": "keep", "basis": basis}}, out, self.now)
                self.assertEqual(asked, out.ask)


class ShownTests(RecheckCase):
    def test_an_entry_in_a_register_counts_by_its_own_date(self):
        """今天又存过的决议台账里，旧决议还是旧的；写着以后日期的不算。"""
        def day(text, title="决议台账", chat=False):
            return next(recheck._passages([absorb.Piece("a.md", "2026-12-30", f"{title} · L1-2", text, "", 0, chat=chat)])).date
        self.assertEqual("2026-12-08", day("| 2026-12-08-A | 温控样件送检改由外协做 |"))
        self.assertEqual("2026-12-30", day("温控样件送检改到 2027-01-08"))
        self.assertEqual("2026-12-08", day("温控样件送检改由外协做", "决议台账 / 2026-12-08 评审 / 决议"))       # 日期在上面的小标题里
        self.assertEqual("2026-12-30", day("温控样件送检改由外协做", "2026-06-01 立项的项目 / 现行方案"))         # 大标题管整份资料，不看
        self.assertEqual("2026-12-30", day("2026-12-08 说的送检还做吗", chat=True))
        self.file(OLD, "# 计划\n周五给郑老师送检温控样件")
        self.file("2026-12-29_决议台账.md", "| 2026-12-08 | 温控样件送检先不做 |")
        self.reads([new("温控样件送检", OLD, "周五给郑老师送检温控样件")], paths=[OLD, "2026-12-29_决议台账.md"])
        self.assertEqual(1, len(self.model.calls))

    def test_a_date_years_away_says_which_year(self):
        self.assertEqual(["2028-12-31", "01-06", "12-20"], [briefing._due(day) for day in ("2028-12-31", "2027-01-06", "2026-12-20")])

    def test_a_product_name_counts_once(self):
        self.assertEqual({"novaos", "novaos的", "的告", "告警"}, recheck._pairs("NovaOS 的告警"))
        self.assertEqual({"10", "10微", "微秒"}, recheck._pairs("10 微秒"))

    def test_long_text_is_cut_by_lines(self):
        parts = list(recheck._windows("第一行\n\n" + "长" * 500 + "\n最后一行"))
        self.assertTrue(all(len(part) <= recheck.WINDOW for part in parts), parts)
        self.assertEqual("第一行" + "长" * 500 + "最后一行", "".join(parts).replace("\n", ""))

    def test_words_found_everywhere_do_not_make_two_things_alike(self):
        pool = recheck._Pool(recheck._pairs("温控样件送检"))
        for text in ("样件图纸", "样件报价", "样件支架", "样件温控板", "温控样件送检排期"):
            pool.add(text, text)
        found = pool.ranked([recheck._pairs("温控样件送检")], lambda item: True)
        self.assertEqual(["温控样件送检排期", "样件温控板"], [text for _, text, _ in found])

    def test_passages_that_only_repeat_the_words_do_not_crowd_out_what_changed(self):
        """同一句话又存了几份的不占地方，说到改了的排前面，一份资料最多两段。"""
        quote, pool = "温控样件约在周五送检", recheck._Pool(recheck._pairs("温控样件送检约在周五"))
        for ref, text in (("成稿1.md", f"前言。{quote}，后文"), ("成稿2.md", "温控样件送检的说明"), ("成稿3.md", "温控样件送检的说明"),
                          ("说明.md", "温控样件送检改为下周一"), ("长.md", "温控样件送检一"), ("长.md", "约在周五的温控样件"), ("长.md", "周五温控样件送")):
            pool.add(recheck.Passage(ref, "2026-12-29", text), text)
        chosen = recheck._pick(pool.ranked([recheck._pairs("温控样件送检")], lambda item: True), quote)
        self.assertEqual("说明.md", chosen[0].ref)
        self.assertNotIn("成稿1.md", [passage.ref for passage in chosen])
        self.assertEqual(1, sum(passage.ref.startswith("成稿") for passage in chosen))
        self.assertLessEqual(sum(passage.ref == "长.md" for passage in chosen), 2)


if __name__ == "__main__":
    unittest.main()
