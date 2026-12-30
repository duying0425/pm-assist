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
    return {"results": [{"i": number, "verdict": verdict, "n": cited, "why": "后来说过"}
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
        self.assertIn("后来的说法不同：后来说过（2026-12-29_周报.md）", why)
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
        self.assertIn("A1 （已忽略）显示屏支架开模", shown)
        self.assertNotIn("电源线束", shown)                                       # 没有像的，不用对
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


class KeepTests(RecheckCase):
    def setUp(self):
        super().setUp()
        self.file(OLD, "# 计划\n周五给郑老师送检温控样件")
        self.file(LATE, "# 周报\n温控样件送检的费用由郑老师出")
        self.changes = [new("温控样件送检", OLD, "周五给郑老师送检温控样件")]

    def test_what_cannot_be_pointed_at_is_kept(self):
        for verdict, cited in (("keep", ""), ("stale", ""), ("stale", "B9"), ("stale", "甲"), ("repeat", "B1"), ("part", "B1"), ("不知道", "B1")):
            with self.subTest(verdict=verdict, cited=cited):
                out, row = recheck.Checked(), {"id": 7, "payload": {"kind": "new_todo"}}
                item = recheck.Item(row, [], [], [recheck.Passage(LATE, "2026-12-29", "费用由郑老师出")])
                recheck._settle("719", [item], {1: {"verdict": verdict, "n": cited}}, out, self.now)
                self.assertEqual(({}, set()), (out.withdrawn, out.ask))

    def test_a_failed_check_keeps_everything(self):
        self.start(OLD, LATE)
        card, = self.read(replies=[{"changes": self.changes}, RuntimeError("网络断了")])
        self.assertEqual("看完了，719 有 1 处要跟你对一下", card["title"])
        self.assertEqual(("pending", ""), self.state("温控样件送检"))

    def test_answers_before_a_cut_still_count(self):
        self.start(OLD, LATE)
        cut = absorb.AbsorbModelError("输出被截断", {}, '{"results":[{"i":1,"verdict":"stale","n":"B1","why":"送过了"},{"i":2,"ver')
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

    def test_half_out_of_date_is_asked(self):
        self.assertEqual(("", ["pending"]), self.progress(("part", "B1")))


class ShownTests(RecheckCase):
    def test_long_text_is_cut_by_lines(self):
        parts = list(recheck._windows("第一行\n\n" + "长" * 500 + "\n最后一行"))
        self.assertTrue(all(len(part) <= recheck.WINDOW for part in parts), parts)
        self.assertEqual("第一行" + "长" * 500 + "最后一行", "".join(parts).replace(" ", ""))

    def test_words_found_everywhere_do_not_make_two_things_alike(self):
        pool = recheck._Pool(recheck._pairs("温控样件送检"))
        for text in ("样件图纸", "样件报价", "样件支架", "样件温控板", "温控样件送检排期"):
            pool.add(text, text)
        self.assertEqual(["温控样件送检排期", "样件温控板"], pool.best([recheck._pairs("温控样件送检")], 5, lambda item: True))


if __name__ == "__main__":
    unittest.main()
