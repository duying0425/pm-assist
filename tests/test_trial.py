"""冷启动 P5d「试用期与渐进信任」：按样本结束、自动顺延、挂起和降级不算、结论卡、信任建议卡。"""
import json
import unittest
from datetime import timedelta
from unittest.mock import patch

from support import bind
from test_handover import buttons, text_of
from test_onboarding import OnboardingCase, noon
import absorb
import bootstrap
import db
import onboarding
import routing
import settings
import trust


class TrialCase(OnboardingCase):
    """719 走启动流程、工作区已绑定，每日吸收从第 0 天中午开始。"""

    def setUp(self):
        super().setUp()
        bind(self)
        settings.update(onboarding.MODE.key, "on", "admin", project="719")
        self.push()
        self.serial = 0

    def review(self, approved=0, ignored=0, *, days=1, kind="new_todo", ref="周报/1.md", origin="file", project="719", **extra):
        """第 days 天提出并审过的建议。"""
        stamp = onboarding._stamp(noon(days))
        with db.get_conn() as conn:
            for status in ["approved"] * approved + ["ignored"] * ignored:
                self.serial += 1
                payload = {"kind": kind, "title": f"第 {self.serial} 条", "evidence": {"ref": ref}, **extra}
                conn.execute("INSERT INTO candidates(project,origin,origin_ref,op,target_type,payload,reason,fingerprint,"
                             "status,reviewer,reviewed_at,created_at) VALUES(?,?,'','add','todo',?,'',?,?,'pm',?,?)",
                             (project, origin, json.dumps(payload, ensure_ascii=False), str(self.serial), status, stamp, stamp))

    def cards(self, now, words="🎓"):
        self.push(now)
        return [(who, card) for who, title, card in self.sent if words in title]

    def mark(self, project="719"):
        return db.get_onboarding_mark("project", project, trust.TRIAL_STEP)

    def press(self, action, who="pm", now=None, project="719"):
        with patch.object(onboarding, "_now", lambda at=None: at or now or noon(8)):
            return trust.handle_trial_card({"action": f"trial_{action}", "project": project}, who)


class TrialTests(TrialCase):
    def test_starts_only_when_absorption_really_runs(self):
        self.assertEqual("on", self.mark()["state"])
        self.create()                                              # 没绑工作区、档案也没做完
        self.push()
        self.assertIsNone(self.mark("甲"))
        self.assertIsNone(self.mark("other"))                      # 没走启动流程

    def test_quiet_support_gets_no_summary_card(self):
        self.review(approved=12, ignored=8)
        settings.update("quiet_support", "1", "admin", project="719")
        self.assertEqual([], self.cards(noon(20)))
        self.assertEqual("on", self.mark()["state"])               # 没记成问过，关掉以后照常出小结
        settings.update("quiet_support", "0", "admin", project="719")
        self.assertEqual(1, len(self.cards(noon(20))))

    def test_ends_by_samples_not_by_calendar(self):
        self.review(approved=12, ignored=7)
        self.assertEqual([], self.cards(noon(20)))                 # 天数早够了，还差一条
        self.assertEqual("已审 19/20 条，还差 1 条", trust._trial_detail("719", noon(20)))
        self.review(approved=1, days=2)
        self.assertEqual([], self.cards(noon(6)))                  # 条数够了，还不满 7 天
        self.assertIn("还差 1 天", trust._trial_detail("719", noon(6)))
        sent = self.cards(noon(7))
        self.assertEqual(["pm"], [who for who, _ in sent])
        self.assertIn("采纳率 65%", sent[0][1])
        self.assertIn("自动提取", sent[0][1])
        self.assertEqual([], self.cards(noon(8)))                  # 每轮只发一次

    def test_only_absorbed_suggestions_count(self):
        self.review(approved=30, origin="chat")
        self.review(approved=30, project="other")
        self.assertEqual([], self.cards(noon(10)))

    def test_suspended_time_does_not_count(self):
        self.review(approved=20)
        onboarding.suspend("719", (noon(6) + timedelta(hours=8)).date(), "pm", now=noon(1))
        self.assertEqual([], self.cards(noon(5)))
        self.push(noon(7))                                         # 第 6 天结束时挂起到期
        self.assertEqual(1, len(onboarding.spans("719", onboarding.PAUSED)))
        self.assertLess(trust.trial_state("719", noon(8)).days, 3)
        self.assertEqual([], self.cards(noon(11)))
        self.assertEqual(1, len(self.cards(noon(13))))

    def test_degraded_samples_are_left_out(self):
        onboarding.open_span("719", bootstrap.DEGRADED, noon(1, 10), "pm")
        self.review(ignored=20, days=2)
        self.assertEqual([], self.cards(noon(8)))                  # 降级期间不出结论
        onboarding.close_span("719", bootstrap.DEGRADED, noon(3, 10))
        self.review(approved=20, days=4)
        current = trust.trial_state("719", noon(8))
        self.assertEqual((20, 100, 6), (current.tally.reviewed, current.tally.percent, current.days))

    def test_too_few_samples_after_the_longest_period_asks_what_to_do(self):
        self.review(approved=3, ignored=1)
        self.assertEqual([], self.cards(noon(55)))
        [(_, card)] = self.cards(noon(56))
        self.assertIn("只审过 4 条", card)
        self.assertEqual(["trial_keep", "trial_now"], [v["action"] for v in buttons(json.loads(card))])
        shown = self.press("now", now=noon(56))["card"]["data"]
        self.assertIn("采纳率 75%", text_of(shown))
        self.assertIn("trial_auto", [v["action"] for v in buttons(shown)])

    def test_low_rate_names_what_was_ignored_and_can_restart(self):
        self.review(approved=4, ignored=9, ref="会议纪要/周会.md")
        self.review(ignored=7, kind="new_fact", type="risk", ref="周报/1.md")
        [(_, card)] = self.cards(noon(8))
        for words in ("采纳率 20%", "新增待办 9 条、风险问题 / 依赖 7 条", "会议纪要 9 条、周报 7 条", "/absorb skip 719", "再试一轮"):
            self.assertIn(words, card)
        self.press("again")
        self.assertEqual(("on", 2), (self.mark()["state"], self.mark()["count"]))
        self.assertEqual(0, trust.trial_state("719", noon(9)).tally.reviewed)

    def test_choices_take_effect_once_and_only_for_those_in_charge(self):
        self.review(approved=20)
        self.cards(noon(8))
        for who in ("member", "other-pm", ""):
            self.assertEqual("error", self.press("auto", who)["toast"]["type"])
        self.assertEqual("confirm", absorb.MODE.get(project="719"))
        self.press("auto")
        self.assertEqual(("auto", "confirm"), (absorb.MODE.get(project="719"), absorb.MODE.get()))   # 只改本项目
        self.assertEqual("done", self.mark()["state"])
        self.assertIn("已经结束", self.press("keep")["toast"]["content"])
        self.assertIn("已经结束", trust.trial_command("719"))

    def test_stage_and_confirm_card_say_how_far_it_is(self):
        onboarding.mark("719", "bootstrap", "na", "pm")
        onboarding.mark("719", "profile_core", "na", "pm")
        self.review(approved=3, ignored=1, days=0)
        with patch.object(onboarding, "_now", lambda at=None: at or noon(1)):
            view = onboarding.overview("719")
            self.assertEqual("试用期", view["stage"])
            self.assertIn("已审", view["stage_detail"])
            self.assertIn("已审", text_of(onboarding.command(db.get_user("pm"), "/onboarding 719")))
            self.assertIn("近 7 天审了", trust._confirm_note("719"))
            self.assertIn("还没到下结论的时候", text_of(onboarding.command(db.get_user("pm"), "/onboarding trial 719")))
        self.press("keep")
        self.assertEqual("", trust._confirm_note("719"))
        self.assertNotEqual("试用期", onboarding.overview("719")["stage"])


class TrustTests(TrialCase):
    def end_trial(self, action="keep", day=1):
        self.press(action, now=noon(day))
        self.assertEqual("done", self.mark()["state"])
        with db.get_conn() as conn:                                # 设置的修改时间取的是真实时间，这里用模拟的日子
            conn.execute("UPDATE setting_changes SET created_at=?", (onboarding._stamp(noon(day)),))

    def answer(self, card, action, who="pm", now=None):
        value = next(v for v in buttons(json.loads(card)) if v["action"] == f"trust_{action}")
        with patch.object(onboarding, "_now", lambda at=None: at or now or noon(40)):
            return trust.handle_card(value, who)

    def test_good_rate_later_suggests_auto_after_a_rest(self):
        self.end_trial()
        self.review(approved=20, days=5)
        self.assertEqual([], self.cards(noon(20), "🎚"))            # 决定过，歇 30 天
        [(who, card)] = self.cards(noon(32), "🎚")
        self.assertEqual("pm", who)
        self.assertIn("可以放手一档", card)
        self.assertEqual([], self.cards(noon(33), "🎚"))
        self.assertEqual("error", self.answer(card, "accept", "member")["toast"]["type"])
        self.answer(card, "accept")
        self.assertEqual("auto", absorb.MODE.get(project="719"))
        self.assertIn("已经改过", self.answer(card, "accept")["toast"]["content"])

    def test_bad_rate_while_automatic_suggests_confirming_again(self):
        self.end_trial("auto")
        self.review(approved=5, ignored=20, days=5)
        [(_, card)] = self.cards(noon(32), "🎚")
        self.assertIn("建议收回一档", card)
        self.assertIn("忽略最多的目录：周报 20 条", card)
        self.answer(card, "keep")
        self.assertEqual("auto", absorb.MODE.get(project="719"))
        self.assertEqual([], self.cards(noon(60), "🎚"))

    def test_middling_or_few_samples_stay_quiet(self):
        self.end_trial()
        self.review(approved=10, ignored=9, days=5)
        self.assertEqual([], self.cards(noon(32), "🎚"))
        self.review(ignored=1, days=5)                             # 50%
        self.assertEqual([], self.cards(noon(32), "🎚"))

    def meeting(self, guess, project, *, routed_by="name", days=1, **extra):
        history = [{"project": project, "routed_by": routed_by, "at": noon(days).astimezone(db.SHANGHAI).isoformat(),
                    "detail": {"people": {"mode": "shadow", "choice": guess}}}]
        with db.get_conn() as conn:
            conn.execute("INSERT INTO meetings(project,title,start,day,uploader,status,visibility,routed_by,routing_history)"
                         " VALUES(?,'周会','2026-12-01T10:00:00+08:00','2026-12-01','pm',?,?,?,?)",
                         (project, extra.get("status", "active"), extra.get("visibility", "project"), routed_by,
                          json.dumps(history, ensure_ascii=False)))

    def test_routing_moves_up_only_with_enough_clean_comparisons(self):
        for _ in range(19):
            self.meeting("719", "719")
        self.meeting("719", "other", routed_by="model")             # 归属本身靠不住，不拿来对照
        self.meeting(None, "719")
        self.meeting("719", "", status="unassigned", routed_by="manual")
        self.assertEqual([], self.cards(noon(5), "🎚"))
        self.meeting("719", "719", routed_by="/meeting move")
        [(who, card)] = self.cards(noon(5), "🎚")
        self.assertEqual("admin", who)                             # 全局设置，只问管理员
        self.assertIn("20 场会议", card)
        self.assertIn("只有管理员", self.answer(card, "accept", "pm")["toast"]["content"])
        self.answer(card, "accept", "admin", noon(5))
        self.assertEqual("hint", routing.PEOPLE_MODE.get())

    def test_one_misfile_stops_the_promotion(self):
        for _ in range(25):
            self.meeting("719", "719")
        self.meeting("719", "other")
        self.assertEqual([], self.cards(noon(5), "🎚"))

    def test_misfiles_while_filing_directly_suggest_stepping_back(self):
        db.set_setting(routing.PEOPLE_MODE.key, "on")
        with db.get_conn() as conn:
            conn.execute("UPDATE setting_changes SET created_at=?", (onboarding._stamp(noon(-1)),))
        self.meeting("719", "other", routed_by="/meeting move")
        self.assertEqual([], self.cards(noon(5), "🎚"))
        self.meeting("719", "other", routed_by="manual")
        [(_, card)] = self.cards(noon(5), "🎚")
        self.assertIn("建议收回一档", card)
        self.assertIn("最后归到「other」", card)

    def test_nothing_is_sent_when_no_project_is_onboarding(self):
        for _ in range(25):
            self.meeting("719", "719")
        settings.reset(onboarding.MODE.key, "admin", project="719")
        self.assertEqual([], self.push(noon(5)))


class SpanTests(unittest.TestCase):
    def test_time_outside_overlapping_periods(self):
        start, hour = noon(), timedelta(hours=1)
        periods = [(start + hour, start + 3 * hour), (start + 2 * hour, start + 4 * hour), (start + 8 * hour, None)]
        self.assertEqual(5 * hour, onboarding.time_outside(start, start + 10 * hour, periods))
        self.assertEqual(10 * hour, onboarding.time_outside(start, start + 10 * hour, []))
        self.assertEqual(hour, onboarding.time_outside(start + 2 * hour, start + 5 * hour, periods))


if __name__ == "__main__":
    unittest.main()
