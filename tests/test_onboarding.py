"""冷启动 P5b「启动清单与问答建档」：清单、问题、回答与撤销、推送、对话、卡片、后台接口、命令。"""
import asyncio
import json
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support import ai_client, bind, main, reply, setup_world, web_admin
import access
import candidates
import commands
import db
import onboarding
import people
import project_profile
import projects
import settings
import stakeholders
import templates

REQUIRED = {"summary": "泊车域控，交付样件和软件", "client": "某车企", "phase": "开发", "goals": "按期量产"}


def noon(days=0, hour=12):
    """北京时间 days 天后的 hour 点。任意连续 7 天含 5 个工作日，4 天以内不到 5 个：用这两个跨度，不受星期几影响。"""
    today = datetime.now(db.SHANGHAI).replace(hour=hour, minute=0, second=0, microsecond=0)
    return (today + timedelta(days=days)).astimezone(timezone.utc)


class OnboardingCase(unittest.TestCase):
    """新项目「甲」走启动流程，newpm 是它的 PM；收集推送出去的卡片。"""

    def setUp(self):
        setup_world(self)
        self.sent = []

        async def notify(open_id, card):
            self.sent.append((open_id, card["header"]["title"]["content"], json.dumps(card, ensure_ascii=False)))

        self.enterContext(patch.object(onboarding, "NOTIFY", notify))
        self.enterContext(patch.object(onboarding, "_working", lambda now: True))    # 规则本身见 WorkdayTests

    def create(self, name="甲"):
        projects.create(name, created_by="admin")
        db.upsert_user("newpm", name="赵六", role="pm", project=name, status="active")
        return name

    def push(self, now=None):
        """推送一次，返回 [(收件人, 卡片标题)]；卡片全文在 self.sent。"""
        self.sent.clear()
        asyncio.run(onboarding.push(now or noon()))
        return [(open_id, title) for open_id, title, _ in self.sent]

    def questions(self, subject="甲", kind="project", **kwargs):
        return {row["key"]: row for row in onboarding.questions_for(kind, subject, 50, **kwargs)}

    def reply_to(self, key, value, actor="newpm", subject="甲", kind="project"):
        """回答一道题，返回 (题号, 结果)。"""
        question = self.questions(subject, kind)[key]
        return question["id"], onboarding.answer(question["id"], value, actor)

    def states(self, subject="甲", kind="project", **kwargs):
        return {row["key"]: row["state"] for row in onboarding.status(kind, subject, **kwargs)}

    def fill_profile(self, project="甲"):
        for key, value in REQUIRED.items():
            project_profile.save(project, key, value, actor="newpm")

    def settle(self, project="甲"):
        """把还没处理的计分项都标为不适用，项目随即就绪。"""
        for row in onboarding.gaps(onboarding.status("project", project)):
            onboarding.mark(project, row["key"], "na", "newpm")

    def progress_at(self, moment, project="甲"):
        """在指定时间补了一栏档案。"""
        project_profile.save(project, "client", REQUIRED["client"], actor="newpm")
        with db.get_conn() as conn:
            conn.execute("UPDATE project_profile_changes SET created_at=? WHERE project=? AND key='client'",
                         (moment.strftime("%Y-%m-%d %H:%M:%S"), project))

    def api_client(self, open_id="newpm", role="pm"):
        app = FastAPI()
        app.include_router(web_admin.router)
        client = self.enterContext(TestClient(app))
        client.cookies.set("pm_session", web_admin._make_session(
            {"open_id": open_id, "name": open_id, "role": role, "exp": time.time() + 60}))
        return client


class StepTests(OnboardingCase):
    def test_project_steps_follow_the_data(self):
        self.create()
        self.assertEqual({"open"}, {state for key, state in self.states().items() if key != "profile_review"})
        self.fill_profile()
        for name, role in (("张三", "客户接口人"), ("李工", "技术负责人")):
            self.assertEqual("open", self.states()["people_core"])
            stakeholders.link("甲", db.add_org_unit("person", name), {"role": role})
        db.add_fact("milestone", "没有日期", "正文", project="甲")
        self.assertEqual("open", self.states()["milestones"])
        db.add_fact("milestone", "样件交付", "正文", project="甲", due_date="2027-03-15")
        project_profile.save("甲", "regular_meetings", "周例会 | 每周一", actor="newpm")
        states = self.states()
        for key in ("profile_core", "people_core", "milestones", "regular_meetings"):
            self.assertEqual("done", states[key], key)
        self.assertEqual("open", states["workspace"])

    def test_workspace_step_needs_binding_reading_and_author(self):
        self.assertEqual("open", self.states("719")["workspace"])
        bind(self)
        main.workspace.command("admin", "/workspace model 719 off")
        self.assertEqual("open", self.states("719")["workspace"])
        main.workspace.command("admin", "/workspace model 719 on")
        self.assertEqual("done", self.states("719")["workspace"])         # 只有一位负责人：资料作者就算他
        db.upsert_user("pm2", name="钱七", role="pm", project="719", status="active")
        row = next(row for row in onboarding.status("project", "719") if row["key"] == "workspace")
        self.assertIn("资料作者", row["detail"])
        self.assertIn("/absorb owner 719", row["hint"])
        main.sources.command(db.get_user("admin"), "/absorb owner 719 杜莹芳")
        self.assertEqual("done", self.states("719")["workspace"])

    def test_marks_readiness_and_expiry_of_later(self):
        self.create()
        self.assertEqual(0, onboarding.readiness("project", "甲"))
        onboarding.mark("甲", "profile_core", "na", "newpm")
        onboarding.mark("甲", "关键干系人", "skipped", "newpm")         # 名称也认
        percent = onboarding.readiness("project", "甲")
        self.assertGreater(percent, 0)
        onboarding.mark("甲", "milestones", "later", "newpm", days=3)
        states = self.states()
        self.assertEqual(["na", "skipped", "later"], [states[key] for key in ("profile_core", "people_core", "milestones")])
        self.assertEqual(percent, onboarding.readiness("project", "甲"))   # 稍后不算完成
        self.assertNotIn("milestones", self.questions())
        self.assertEqual("open", self.states(now=noon(5))["milestones"])
        onboarding.mark("甲", "profile_core", "clear", "newpm")
        self.assertEqual("open", self.states()["profile_core"])
        for ref, state, days in (("没有这项", "na", 7), ("milestones", "乱写", 7), ("milestones", "later", 0)):
            with self.assertRaises(ValueError):
                onboarding.mark("甲", ref, state, "newpm", days=days)

    def test_filling_the_data_beats_a_mark(self):
        self.create()
        onboarding.mark("甲", "profile_core", "skipped", "newpm")
        self.fill_profile()
        self.assertEqual("done", self.states()["profile_core"])

    def test_unweighted_steps_ask_but_are_not_listed(self):
        self.create()
        self.assertIn("profile:scope_out", self.questions())
        rows = onboarding.status("project", "甲")
        hidden = {row["key"]: row["label"] for row in rows if not row["weight"]}
        self.assertEqual({"template", "profile_more", "profile_review"}, set(hidden))
        self.assertFalse(set(hidden) & {row["key"] for row in onboarding.gaps(rows)})
        self.assertFalse([line for line in onboarding._checklist(rows) if any(label in line for label in hidden.values())])

    def test_declaration_mistakes_fail_at_import(self):
        common = {"subject": "project", "label": "临时", "weight": 1,
                  "check": lambda subject: onboarding.Status(False), "hint": lambda subject: ""}
        for key, extra in (("profile_core", {}), ("tmp_q", {"questions": lambda subject: []}),
                           ("tmp_a", {"answer": lambda *args: onboarding.Answer("ok")})):
            with self.assertRaises(ValueError):
                onboarding.step(key, **{**common, **extra})
        self.assertFalse({"tmp_q", "tmp_a"} & set(onboarding._STEPS))

    def test_templates_roles_and_dependencies(self):
        self.create()
        self.addCleanup(onboarding._STEPS.pop, "tmp_template", None)
        onboarding.step("tmp_template", subject="project", label="模板项", weight=1, templates=("t1",),
                        check=lambda subject: onboarding.Status(False), hint=lambda subject: "")
        self.assertNotIn("tmp_template", self.states())
        self.assertNotIn("work_root", self.states("member", "user"))
        self.assertIn("work_root", self.states("pm", "user"))
        self.assertNotIn("authoritative_docs", {row["step"] for row in self.questions().values()})   # 先绑工作区
        onboarding.mark("甲", "workspace", "na", "newpm")
        self.assertIn("authoritative_docs", {row["step"] for row in self.questions().values()})


class QuestionTests(OnboardingCase):
    def test_choices_first_and_one_open_question_per_gap(self):
        self.create()
        first, again = onboarding.questions_for("project", "甲", 6), onboarding.questions_for("project", "甲", 6)
        self.assertEqual("choice", first[0]["kind"])
        self.assertEqual([row["id"] for row in first], [row["id"] for row in again])
        self.assertEqual(6, len({row["key"] for row in first}))

    def test_question_lapses_when_the_gap_is_filled_elsewhere(self):
        self.create()
        question = self.questions()["profile:phase"]
        project_profile.save("甲", "phase", "开发", actor="newpm")
        self.assertNotIn("profile:phase", self.questions())
        self.assertEqual("expired", db.get_question(question["id"])["status"])
        self.assertFalse(onboarding.answer(question["id"], "设计", "newpm")["ok"])

    def test_expiry_counts_from_asking_and_is_per_project(self):
        old = {}
        for name in ("甲", "乙"):
            self.create(name)
            [old[name]] = onboarding.questions_for("project", name, 1)
            onboarding._mark_asked([old[name]], noon())
        settings.update("question_expire_days", "30", "admin", project="乙")
        key = old["甲"]["key"]
        self.assertEqual(old["甲"]["id"], self.questions(now=noon(13))[key]["id"])
        self.assertNotEqual(old["甲"]["id"], self.questions(now=noon(15))[key]["id"])
        self.assertEqual("expired", db.get_question(old["甲"]["id"])["status"])
        self.assertEqual(old["乙"]["id"], self.questions("乙", now=noon(15))[key]["id"])

    def test_skipped_and_waiting_answers_rest_for_a_week(self):
        self.create()
        self.assertTrue(onboarding.skip(self.questions()["profile:client"]["id"], "newpm")["ok"])
        _, result = self.reply_to("milestones", "2027-03-15 样件交付")
        self.assertTrue(result["pending"])
        self.assertFalse({"profile:client", "milestones"} & set(self.questions(now=noon(1))))
        self.assertLessEqual({"profile:client", "milestones"}, set(self.questions(now=noon(8))))

    def test_unasked_leaves_out_what_was_asked(self):
        self.create()
        asked = onboarding.questions_for("project", "甲", 6)
        onboarding._mark_asked(asked)
        ids = {row["id"] for row in asked}
        self.assertFalse(ids & {row["id"] for row in self.questions(unasked=True).values()})
        self.assertLessEqual(ids, {row["id"] for row in self.questions().values()})


class AnswerTests(OnboardingCase):
    def test_profile_answer_is_recorded_with_its_source_and_undone(self):
        self.create()
        number, result = self.reply_to("profile:phase", "开发")
        self.assertTrue(result["ok"] and result["undo"])
        row = db.get_profile("甲")["phase"]
        self.assertEqual(("开发", "question", f"Q{number}"), (row["value"], row["source"], row["source_ref"]))
        self.assertTrue(onboarding.undo(number, "newpm")["ok"])
        self.assertNotIn("phase", project_profile.get("甲"))
        self.assertEqual("asked", db.get_question(number)["status"])

    def test_undo_is_refused_after_a_later_edit(self):
        self.create()
        number, _ = self.reply_to("profile:phase", "开发")
        project_profile.save("甲", "phase", "设计", actor="admin")
        self.assertIn("又改过", onboarding.undo(number, "newpm")["text"])
        self.assertEqual("设计", project_profile.get("甲")["phase"])

    def test_not_applicable_option_marks_the_step(self):
        self.create()
        number, result = self.reply_to("profile:regular_meetings", "没有固定例会")
        self.assertTrue(result["ok"])
        self.assertEqual("na", self.states()["regular_meetings"])
        self.assertNotIn("regular_meetings", project_profile.get("甲"))
        self.assertTrue(onboarding.undo(number, "newpm")["ok"])
        self.assertEqual("open", self.states()["regular_meetings"])

    def test_people_known_registered_and_unknown(self):
        self.create()
        db.add_org_unit("person", "张三")
        _, result = self.reply_to("people:客户接口人", "张三、李四")     # 李四注册过、还不在人员树里
        self.assertEqual((True, False), (result["ok"], result["pending"]))
        self.assertEqual({"张三", "李四"}, {row["name"] for row in stakeholders.listing("甲", "pm")})
        _, result = self.reply_to("people:技术负责人", "钱多多")
        self.assertTrue(result["pending"])
        [change] = db.list_candidates(projects=["甲"])
        self.assertTrue(change["payload"]["new_person"])
        self.assertFalse(access.can_review(db.get_user("newpm"), "甲", change["target_type"], change["payload"]))
        self.assertTrue(access.can_review(db.get_user("admin"), "甲", change["target_type"], change["payload"]))
        self.assertEqual("open", self.states()["people_core"])          # 确认前不算数

    def test_same_name_asks_for_a_number(self):
        self.create()
        for company in ("睿驰", "睿达"):
            db.add_org_unit("person", "张三", db.add_org_unit("company", company))
        number, result = self.reply_to("people:客户接口人", "张三")
        self.assertFalse(result["ok"])
        self.assertIn("编号", result["text"])
        self.assertIn(db.get_question(number)["status"], onboarding.OPEN)
        self.assertEqual([], stakeholders.listing("甲", "pm"))

    def test_people_undo_is_all_or_nothing(self):
        self.create()
        for name in ("张三", "李工"):
            db.add_org_unit("person", name)
        number, _ = self.reply_to("people:客户接口人", "张三、李工")
        first = stakeholders.listing("甲", "pm")[0]
        stakeholders.change(first["id"], {"duty": "后来补的职责"})
        self.assertFalse(onboarding.undo(number, "newpm")["ok"])
        self.assertEqual(2, len(stakeholders.listing("甲", "pm")))
        stakeholders.change(first["id"], {"duty": ""})
        self.assertTrue(onboarding.undo(number, "newpm")["ok"])
        self.assertEqual([], stakeholders.listing("甲", "pm"))

    def test_milestones_wait_for_review(self):
        self.create()
        number, result = self.reply_to("milestones", "下个月大概交付")
        self.assertFalse(result["ok"])
        self.assertIn("没认出", result["text"])
        result = onboarding.answer(number, "2027-03-15 样件交付\n时间待定", "newpm")
        self.assertTrue(result["pending"])
        self.assertIn("时间待定", result["text"])
        [change] = db.list_candidates(projects=["甲"])
        self.assertEqual(("fact", "milestone"), (change["target_type"], change["payload"]["type"]))
        self.assertEqual(0, db.count_dated_milestones("甲"))
        self.assertTrue(candidates.review(change["id"], "newpm", approve=True)["ok"])
        self.assertEqual("done", self.states()["milestones"])

    def test_a_change_ignored_before_is_not_called_queued(self):
        self.create()
        self.reply_to("milestones", "2027-03-15 样件交付")
        candidates.review(db.list_candidates(projects=["甲"])[0]["id"], "newpm", approve=False)
        question = self.questions(now=noon(8))["milestones"]
        result = onboarding.answer(question["id"], "2027-03-15 样件交付", "newpm")
        self.assertIn("之前提过", result["text"])
        self.assertNotIn("已进待审建议", result["text"])

    def test_own_aliases_are_written_and_undone(self):
        self.create()
        onboarding.on_user_activated("newpm")
        number, result = self.reply_to("user:aliases", "小六、六哥", subject="newpm", kind="user")
        self.assertTrue(result["ok"], result)

        def aliases():
            return next((db.org_attributes(node).get("aliases") or [] for node in people.Org().nodes.values()
                         if node["feishu_id"] == "newpm"), [])
        self.assertEqual({"小六", "六哥"}, set(aliases()))
        self.assertFalse(onboarding.undo(number, "admin")["ok"])         # 只能本人
        self.assertTrue(onboarding.undo(number, "newpm")["ok"])
        self.assertEqual([], aliases())

    def test_unit_and_department_go_to_the_admin(self):
        self.create()
        for company in ("睿驰", "睿达"):
            db.add_org_unit("dept", "研发", db.add_org_unit("company", company))
        question = self.questions("newpm", "user")["user:identity"]
        with db.get_conn() as conn:                                      # 单位多到列不成选项时是简答题
            conn.execute("UPDATE assistant_questions SET kind='short', options='[]' WHERE id=?", (question["id"],))
        for value, expected in (("财务", "可选"), ("研发", "写完整")):
            result = onboarding.answer(question["id"], value, "newpm")
            self.assertFalse(result["ok"])
            self.assertIn(expected, result["text"])
        result = onboarding.answer(question["id"], "睿达/研发", "newpm")
        self.assertTrue(result["ok"] and result["pending"], result)
        [change] = db.list_candidates()
        self.assertEqual("person", change["target_type"])
        self.assertFalse(access.can_review(db.get_user("newpm"), change["project"], "person", change["payload"]))

    def test_who_may_answer_and_only_once(self):
        self.create()
        number = self.questions()["profile:phase"]["id"]
        for actor in ("other-pm", "member", "nobody", ""):
            self.assertFalse(onboarding.answer(number, "开发", actor)["ok"])
        self.assertIn("从选项里选", onboarding.answer(number, "随便", "newpm")["text"])
        self.assertTrue(onboarding.answer(number, "开发", "newpm")["ok"])
        self.assertIn("已经答过", onboarding.answer(number, "设计", "newpm")["text"])
        self.assertEqual("开发", project_profile.get("甲")["phase"])
        for bad in ("abc", None, 99999):
            self.assertFalse(onboarding.answer(bad, "开发", "newpm")["ok"])


class EntryTests(OnboardingCase):
    def test_every_way_to_create_a_project_starts_onboarding(self):
        self.enterContext(patch.object(main.feishu, "send_reply_to_user", AsyncMock()))
        main._handle_admin_project(["add", "甲"], "admin")
        db.update_user("admin", project="719")
        asyncio.run(main._handle_join("/join 乙", "admin", db.get_user("admin")))
        asyncio.run(main._handle_card_trigger({"operator": {"open_id": "admin"}, "action": {"value": {
            "action": "approve_project", "open_id": "new", "name": "新人", "proj_name": "丙"}}}))
        created = self.api_client("admin", "super_admin").post("/admin/api/projects", json={"name": "丁"}).json()
        self.assertIn("id", created)
        self.assertEqual({"甲", "乙", "丙", "丁"}, {row["project"] for row in onboarding.started_projects()})
        self.assertTrue(db.get_onboarding_mark("user", "new", "~enrolled"))   # 审批时激活的新 PM 也进上手流程

    def test_existing_projects_and_users_are_left_alone(self):
        self.assertEqual([], self.push())
        for name in ("719", "other"):
            self.assertFalse(onboarding.enrolled(name))
            self.assertEqual("", onboarding.report_section(name))
        self.assertEqual("", onboarding.prompt_section(db.get_user("pm"), "719", "p2p"))
        self.assertEqual([], onboarding.open_questions(db.get_user("pm")))

    def test_turning_it_on_for_an_old_project_starts_the_clock_now(self):
        self.progress_at(noon(-400), "719")
        settings.update("onboarding_mode", "on", "admin", project="719")
        self.assertEqual([("pm", "🚀 项目启动 · 719"), ("pm", "📝 建档问题 · 719")], self.push())
        self.assertFalse(onboarding.overview("719")["stalled"])


class PushTests(OnboardingCase):
    STALLED = [("newpm", "⏸ 甲 的启动停住了")]
    ASKED = [("newpm", "📝 建档问题 · 甲")]

    def test_first_day_then_a_few_questions_a_day(self):
        self.create()
        self.assertEqual([("newpm", "🚀 项目启动 · 甲"), *self.ASKED], self.push())
        self.assertEqual(6, len(db.list_questions("project", "甲", statuses=("asked",))))
        self.assertEqual([], self.push(noon(hour=13)))
        self.assertEqual([], self.push(noon(1)))                         # 一题没答：不再往上加
        project_profile.save("甲", "client", "某车企", actor="newpm")
        self.assertEqual(self.ASKED, self.push(noon(1)))
        asked = {row["step"] for row in db.list_questions("project", "甲", statuses=("asked",))}
        self.assertLessEqual(asked, {"template", "profile_core", "people_core"})   # 必填的没答完，不问选填的
        settings.update("onboarding_questions_per_day", "0", "admin", project="甲")
        self.assertEqual([], self.push(noon(2)))

    def test_optional_questions_wait_for_the_required_ones(self):
        self.create()
        self.push()
        self.fill_profile()
        project_profile.save("甲", "template", "研发平台", actor="newpm")
        self.push(noon(1))
        for question in db.list_questions("project", "甲", statuses=onboarding.OPEN):
            onboarding.skip(question["id"], "newpm")
        self.assertEqual([], onboarding.essential_open("甲", noon(2)))
        self.assertEqual(self.ASKED, self.push(noon(2)))
        steps = {row["step"] for row in db.list_questions("project", "甲", statuses=("asked",))}
        self.assertTrue(steps and not steps & {"template", "profile_core", "people_core"}, steps)

    def test_quiet_hours(self):
        self.create()
        self.assertEqual([], self.push(noon(hour=23)))

    def test_admin_stands_in_until_a_pm_joins(self):
        projects.create("甲", created_by="admin")
        self.assertEqual({"admin"}, {who for who, _ in self.push()})
        db.upsert_user("newpm", name="赵六", role="pm", project="甲", status="active")
        self.assertEqual([("newpm", "🚀 项目启动 · 甲"), *self.ASKED], self.push(noon(1)))

    def test_two_stall_cards_then_it_suspends_itself(self):
        self.create()
        self.push()
        self.assertNotIn(self.STALLED[0], self.push(noon(4)))
        self.assertEqual(self.STALLED, self.push(noon(7)))
        self.assertNotIn("最后一次提醒", self.sent[0][2])
        self.assertEqual([], self.push(noon(11)))                        # 停住时不再塞问题
        self.assertEqual(self.STALLED, self.push(noon(14)))              # 第二张隔 5 个工作日，也是最后一张
        self.assertIn("最后一次提醒", self.sent[0][2])
        self.assertEqual([], self.push(noon(20)))
        self.assertIsNone(onboarding.suspended("甲", now=noon(20)))
        self.assertEqual([], self.push(noon(21)))                        # 还是没人理：自动挂起，不再催
        self.assertTrue(onboarding.suspended("甲", now=noon(21)))
        self.assertEqual([], self.push(noon(40)))
        self.progress_at(noon(41))                                       # 有推进就恢复
        self.assertEqual(self.ASKED, self.push(noon(41)))
        self.assertIsNone(db.get_onboarding_mark("project", "甲", "~stall"))
        self.assertIn("停下来的这段时间", self.sent[0][2])                  # 动起来后先问有没有变化

    def test_suspension_ends_quietly_and_restarts_the_clock(self):
        self.create()
        project_profile.save("甲", "summary", REQUIRED["summary"], actor="newpm")
        self.push()
        with db.get_conn() as conn:                                      # 挂起前的进展，不该结束挂起
            conn.execute("UPDATE project_profile_changes SET created_at=datetime('now','-1 hour')")
        onboarding.suspend("甲", date.today() + timedelta(days=14), "newpm")
        self.assertEqual("挂起", onboarding.overview("甲")["stage"])
        self.assertEqual([], self.push(noon(8)))
        self.assertEqual(self.ASKED, self.push(noon(16)))                # 到期先问一题，不是停滞卡
        self.assertIn("停下来的这段时间", self.sent[0][2])
        self.assertIsNone(db.get_onboarding_mark("project", "甲", "~suspend"))
        self.assertEqual(self.STALLED, self.push(noon(23)))
        with self.assertRaises(ValueError):
            onboarding.suspend("甲", date.today() - timedelta(days=2), "newpm")

    def test_progress_ends_a_suspension(self):
        self.create()
        onboarding.suspend("甲", date.today() + timedelta(days=14), "newpm")
        self.progress_at(noon(2))
        self.assertIsNone(onboarding.overview("甲", now=noon(2, hour=13))["suspended_until"])

    def test_one_failed_recipient_does_not_hold_up_the_rest(self):
        self.create()
        db.upsert_user("pm2", name="钱七", role="pm", project="甲", status="active")
        calls = []

        async def flaky(open_id, card):
            calls.append(open_id)
            if open_id == "newpm":
                raise RuntimeError("boom")
        with patch.object(onboarding, "NOTIFY", flaky), self.assertLogs(onboarding.log, "ERROR"):
            self.assertEqual({"start": 1, "questions": 1}, asyncio.run(onboarding.push(noon())))
            self.assertEqual({}, asyncio.run(onboarding.push(noon())))    # 失败的不重发
        self.assertEqual((2, 2), (calls.count("newpm"), calls.count("pm2")))


class WorkdayTests(unittest.TestCase):
    def test_only_workdays_after_the_hour(self):
        monday = datetime(2026, 12, 14, tzinfo=db.SHANGHAI)
        setup_world(self)
        for days, hour, expected in ((0, 8, False), (0, 9, True), (4, 20, True), (5, 12, False), (6, 12, False)):
            self.assertEqual(expected, onboarding._working(monday + timedelta(days=days, hours=hour)), (days, hour))
        settings.update("onboarding_ask_hour", "14", "admin")
        self.assertFalse(onboarding._working(monday + timedelta(hours=13)))

    def test_new_project_is_greeted_at_once_but_not_chased_at_weekends(self):
        """首张卡不挑日子；之后的每日问题和停滞提醒周末不发。"""
        setup_world(self)
        sent = []

        async def notify(open_id, card):
            sent.append(card["header"]["title"]["content"])
        self.enterContext(patch.object(onboarding, "NOTIFY", notify))
        self.enterContext(patch.object(onboarding, "_working", lambda now: False))
        projects.create("甲", created_by="admin")
        asyncio.run(onboarding.push(noon()))
        self.assertEqual(["🚀 项目启动 · 甲", "📝 建档问题 · 甲"], sent)
        for days in range(1, 30):
            asyncio.run(onboarding.push(noon(days)))
        self.assertEqual(2, len(sent), sent)


class PhaseTests(OnboardingCase):
    """阶段决定问什么（templates/phases.yaml）。"""

    def at(self, phase):
        project_profile.save("甲", "template", "客户量产交付", actor="newpm")
        project_profile.save("甲", "phase", phase, actor="newpm")
        return {key: row["text"] for key, row in self.questions().items()}

    def test_questions_fit_the_phase(self):
        self.create()
        early = self.at("立项")
        self.assertIn("milestones:start", early)
        self.assertIn("profile:deliverables", early)
        building = self.at("开发")
        self.assertNotIn("milestones:start", building)                   # 已经开工的不问哪天开工
        self.assertIn("profile:deliverables", building)
        running = self.at("量产维护")
        self.assertFalse({"milestones:start", "profile:deliverables", "profile:scope_out"} & set(running))
        self.assertIn("版本发布", running["milestones"])
        self.assertNotIn("关键交付物", [item.label for item in onboarding.onboarding_steps._optional("甲")])

    def test_a_closed_project_is_left_alone_until_the_phase_changes(self):
        self.create()
        self.push()
        self.assertEqual({}, self.at("收尾"))
        view = onboarding.overview("甲", now=noon(20))
        self.assertEqual(("收尾", False), (view["stage"], view["stalled"]))
        for days in (1, 10, 20):
            self.assertEqual([], self.push(noon(days)))
        self.assertEqual("", onboarding.report_section("甲"))
        project_profile.save("甲", "phase", "开发", actor="newpm")
        self.assertIn("profile:client", self.questions())
        self.assertEqual([("newpm", "📝 建档问题 · 甲")], self.push(noon(2)))

    def test_mistakes_in_the_file_fail_at_import(self):
        good = templates.PHASES_FILE.read_text(encoding="utf-8")
        self.assertEqual(set(templates._PHASES), set(templates.parse_phases(good)))
        for bad in (good.replace("收尾:", "结束:"), good.replace("profile:scope_out", "profile:nothing"),
                    good.replace("closed: true", "closed: 是"), good.replace("closed: true", "close: true"), "- 1"):
            with self.subTest(bad=bad[-40:]), self.assertRaises(templates.TemplateError):
                templates.parse_phases(bad)

    def test_the_phase_reaches_the_pick_prompt(self):
        self.create()
        self.assertEqual("", templates.prompt("甲"))
        self.at("量产维护")
        self.assertIn("当前阶段：量产维护。这个阶段先看：版本发布记录", templates.prompt("甲"))


class HelpTests(OnboardingCase):
    """卡在管理员那里的清单项：PM 点一下，管理员收到要发的命令。"""

    def test_the_admin_gets_the_commands_once(self):
        self.create()
        self.push()
        self.assertIn("onboarding_help", self.sent[0][2])
        click = {"action": "onboarding_help", "project": "甲"}
        self.assertEqual("error", onboarding.handle_card(click, None, "other-pm")["toast"]["type"])
        self.assertIn("告诉管理员", onboarding.handle_card(click, None, "newpm")["toast"]["content"])
        self.assertEqual([("admin", "🙋 甲 在等你处理")], self.push())
        self.assertIn("/workspace bind 甲", self.sent[0][2])
        self.assertIn("赵六", self.sent[0][2])
        self.assertIn("已经转告过", onboarding.handle_card(click, None, "newpm")["toast"]["content"])
        self.assertEqual([], self.push())
        self.assertIn("/workspace bind 甲", onboarding.handle_card(click, None, "admin")["toast"]["content"])

    def test_nothing_is_sent_once_it_is_done(self):
        self.create()
        self.push()
        click = {"action": "onboarding_help", "project": "甲"}
        onboarding.handle_card(click, None, "newpm")
        onboarding.mark("甲", "workspace", "na", "newpm")
        self.assertEqual([], self.push())
        self.assertIn("没有要管理员处理", onboarding.handle_card(click, None, "newpm")["toast"]["content"])
        self.assertNotIn("onboarding_help", json.dumps(onboarding.start_card(onboarding.overview("甲"))))


class FormTests(OnboardingCase):
    """有要打字的题时，问答卡是一张表单，一次提交。"""

    def setUp(self):
        super().setUp()
        self.create()
        self.push()
        self.rows = {row["key"]: row for row in db.list_questions("project", "甲", statuses=("asked",))}
        self.numbers = [row["id"] for row in self.rows.values()]

    def send(self, answers, action="submit"):
        form = {f"q{self.rows[key]['id']}": value for key, value in answers.items()}
        return onboarding.handle_card({"action": f"onboarding_{action}", "qs": self.numbers}, form, "newpm")

    def test_one_submit_saves_what_was_filled(self):
        self.assertIn('"tag": "form"', self.sent[1][2])
        out = self.send({"profile:phase": "开发", "profile:client": "某车企", "profile:template": "none"})
        self.assertIn("记下了 2 题", out["toast"]["content"])
        self.assertEqual({"phase": "开发", "client": "某车企"}, project_profile.get("甲"))
        card = json.dumps(out["card"], ensure_ascii=False)
        self.assertEqual(2, card.count('"onboarding_undo"'))             # 答过的能撤销，没答的还在表单里
        self.assertIn(f'"q{self.rows["profile:summary"]["id"]}"', card)
        self.assertNotIn(f'"q{self.rows["profile:client"]["id"]}"', card)

    def test_a_bad_answer_stays_on_the_card_with_the_reason(self):
        out = self.send({"profile:client": "长" * 200, "profile:phase": "开发"})
        self.assertIn("1 题要改一下", out["toast"]["content"])
        self.assertEqual({"phase": "开发"}, project_profile.get("甲"))
        card = json.dumps(out["card"], ensure_ascii=False)
        self.assertIn("长" * 200, card)
        self.assertIn("color='red'", card)

    def test_empty_submit_changes_nothing_and_skip_clears_the_rest(self):
        out = self.send({})
        self.assertEqual(("error", False), (out["toast"]["type"], "card" in out))
        out = self.send({}, action="pass")
        self.assertIn(f"跳过了 {len(self.numbers)} 题", out["toast"]["content"])
        self.assertFalse(db.list_questions("project", "甲", statuses=onboarding.OPEN))
        self.assertIn("这张卡答完了", json.dumps(out["card"], ensure_ascii=False))
        self.assertEqual("success", self.send({}, action="pass")["toast"]["type"])   # 重复点只显示现状

    def test_gaps_filled_elsewhere_leave_the_card(self):
        project_profile.save("甲", "client", "后台填的", actor="newpm")
        out = self.send({"profile:client": "卡上填的", "profile:phase": "开发"})
        self.assertEqual("后台填的", project_profile.get("甲")["client"])
        self.assertIn("记下了 1 题", out["toast"]["content"])
        self.assertEqual("expired", db.get_question(self.rows["profile:client"]["id"])["status"])

    def test_choice_only_cards_keep_one_tap_buttons(self):
        rows = [self.rows["profile:phase"], self.rows["profile:template"]]
        card = json.dumps(onboarding.question_card(rows), ensure_ascii=False)
        self.assertNotIn('"tag": "form"', card)
        self.assertIn('"onboarding_answer"', card)

    def test_the_callback_passes_the_form(self):
        out = asyncio.run(main._handle_card_trigger({
            "operator": {"open_id": "newpm"}, "context": {"open_message_id": "m", "open_chat_id": "c"},
            "action": {"value": {"action": "onboarding_submit", "qs": self.numbers},
                       "form_value": {f"q{self.rows['profile:phase']['id']}": "开发"}}}))
        self.assertEqual("success", out["toast"]["type"])
        self.assertEqual("开发", project_profile.get("甲")["phase"])


class ReviewTests(OnboardingCase):
    def test_changed_phase_asks_about_the_goals(self):
        self.create()
        self.fill_profile()
        self.assertNotIn("review:goals", self.questions())               # 首次填写不问
        with db.get_conn() as conn:                                      # 时间戳精确到秒，把目标改早一点
            conn.execute("UPDATE project_profiles SET updated_at=datetime('now','-1 hour') WHERE key='goals'")
        project_profile.save("甲", "phase", "验收", actor="newpm")
        _, result = self.reply_to("review:goals", "还对")
        self.assertTrue(result["ok"], result)
        self.assertNotIn("review:goals", self.questions())

    def test_a_ready_project_is_only_asked_to_review(self):
        self.create()
        self.push()
        self.fill_profile()
        self.settle()
        view = onboarding.overview("甲")
        self.assertEqual((True, "已转正"), (view["ready"], view["stage"]))   # 没有工作区要读，不用试用期
        self.assertTrue(self.questions())                                # 还有可补的，但不主动问
        self.assertEqual([], self.push(noon(1)))
        with db.get_conn() as conn:
            conn.execute("UPDATE project_profiles SET updated_at='2020-01-01 00:00:00' WHERE key='client'")
        self.assertEqual([("newpm", "📝 建档问题 · 甲")], self.push(noon(1)))
        self.assertIn("还对吗", self.sent[0][2])
        reviews = self.questions(only=("review",))
        self.assertTrue(reviews and all(key.startswith("review:") for key in reviews))


class UserTests(OnboardingCase):
    def test_welcome_and_work_root_once(self):
        db.upsert_user("newpm", name="赵六", role="pm", project="other", status="active")
        onboarding.on_user_activated("newpm")
        self.assertEqual([("newpm", "👋 欢迎使用 PM 助手"), ("newpm", "📝 建档问题 · 你"),
                          ("admin", "🛠 新 PM 还没有资料目录")], self.push())
        onboarding.on_user_activated("newpm")
        self.assertEqual([], self.push(noon(1)))

    def test_member_card_lists_only_what_members_can_do(self):
        onboarding.on_user_activated("member")
        self.assertEqual({"member"}, {who for who, _ in self.push()})
        self.assertNotIn("转发会议纪要给我", self.sent[0][2])

    def test_nudge_only_people_who_never_used_it(self):
        for who in ("member", "pm"):
            onboarding.on_user_activated(who)
        self.push()
        with db.get_conn() as conn:
            conn.execute("INSERT INTO agent_traces(turn_id,open_id,tool) VALUES ('t','pm','__turn__')")
        self.assertEqual([("member", "💡 从一个问题开始")], self.push(noon(4)))
        self.assertEqual([], self.push(noon(5)))

    def test_weekly_summary_skips_quiet_weeks_and_ends(self):
        onboarding.on_user_activated("member")
        self.push()
        self.push(noon(4))
        self.assertEqual([], self.push(noon(8)))                         # 没有活动也没有变化
        for week in range(2, 8):
            with db.get_conn() as conn:
                conn.execute("INSERT INTO agent_traces(turn_id,open_id,tool,created_at) VALUES ('t','member','__turn__',"
                             "datetime(?,'localtime'))", (noon(7 * week).strftime("%Y-%m-%d %H:%M:%S"),))
            expected = [("member", "📊 启动周小结")] if week <= onboarding.SUMMARY_WEEKS.get() else []
            self.assertEqual(expected, self.push(noon(7 * week + 1)), week)


class ReportAndPromptTests(OnboardingCase):
    def test_morning_report_line(self):
        self.create()
        line = onboarding.report_section("甲")
        self.assertIn("启动清单 0%", line)
        self.assertIn("还缺项目档案、关键干系人、工作区", line)
        self.assertNotIn("\n", line)
        with db.get_conn() as conn:
            conn.execute("UPDATE onboarding_marks SET created_at=datetime('now','-40 days') WHERE step='~enrolled'")
        monday = date.today() - timedelta(days=date.today().weekday())
        self.assertTrue(onboarding.report_section("甲", monday))
        self.assertEqual("", onboarding.report_section("甲", monday + timedelta(days=1)))
        onboarding.suspend("甲", date.today() + timedelta(days=3), "newpm")
        self.assertEqual("", onboarding.report_section("甲", monday))
        onboarding.resume("甲")
        self.settle()
        self.assertEqual("", onboarding.report_section("甲", monday))

    def test_prompt_depends_on_who_and_where(self):
        self.create()
        db.update_user("member", project="甲")
        self.push()
        pm, member = db.get_user("newpm"), db.get_user("member")
        text = onboarding.prompt_section(pm, "甲", "p2p")
        self.assertIn("「甲」正在启动", text)
        self.assertIn("answer_question", text)
        self.assertEqual("", onboarding.prompt_section(pm, "甲", "group"))
        self.assertEqual("", onboarding.prompt_section(member, "甲", "p2p"))
        onboarding.on_user_activated("member")                           # 成员只看到关于自己的问题
        self.push()
        text = onboarding.prompt_section(member, "甲", "p2p")
        self.assertIn("关于用户本人", text)
        self.assertNotIn("正在启动", text)

    def test_answer_given_in_conversation(self):
        self.create()
        self.push()
        number = self.questions()["profile:client"]["id"]
        sent = self.enterContext(patch.object(main.feishu, "send_reply", AsyncMock()))
        self.enterContext(patch.object(main.feishu, "send_card_return_id", AsyncMock(return_value="msg")))
        self.enterContext(patch.object(main.feishu, "update_message_card", AsyncMock(return_value=True)))
        api = AsyncMock(side_effect=[
            reply(calls=[("answer_question", {"question_id": "Q99999", "answer": "某车企"})]),
            reply(calls=[("answer_question", {"question_id": f"Q{number}", "answer": "某车企"})]),
            reply("记下了，客户是某车企。")])
        text = "客户是某车企"
        with patch.object(ai_client._client.chat.completions, "create", api), \
                patch.object(ai_client, "compact_history", AsyncMock()):
            asyncio.run(main._agent_turn("chat", "p2p", db.get_user("newpm"), "甲", text,
                                         db.add_message("chat", "user", text, project="甲")))
        first = api.await_args_list[0].kwargs
        self.assertIn(f"Q{number}", first["messages"][0]["content"])
        self.assertIn("answer_question", {item["function"]["name"] for item in first["tools"]})
        self.assertEqual("某车企", project_profile.get("甲")["client"])
        card = json.dumps(sent.await_args_list[-1].args[1], ensure_ascii=False)
        self.assertIn("已记下", card)
        self.assertIn("onboarding_undo", card)


class CardTests(OnboardingCase):
    def click(self, actor="newpm", **value):
        return asyncio.run(main._handle_card_trigger({
            "operator": {"open_id": actor}, "action": {"value": value},
            "context": {"open_message_id": "m", "open_chat_id": "c"}}))

    def test_answer_undo_skip_redraw_the_card(self):
        self.create()
        rows = onboarding.questions_for("project", "甲", 6)
        card = [row["id"] for row in rows]
        number = next(row["id"] for row in rows if row["key"] == "profile:phase")
        out = self.click(action="onboarding_answer", q=number, qs=card, answer="开发")
        self.assertEqual("success", out["toast"]["type"])
        self.assertIn("撤销", json.dumps(out["card"], ensure_ascii=False))
        self.assertEqual("开发", project_profile.get("甲")["phase"])
        self.assertEqual("success", self.click(action="onboarding_undo", q=number, qs=card)["toast"]["type"])
        self.assertNotIn("phase", project_profile.get("甲"))
        out = json.dumps(self.click(action="onboarding_skip", q=number, qs=card)["card"], ensure_ascii=False)
        self.assertIn("已跳过", out)
        for question in card:
            self.assertIn(f"**Q{question}**", out)

    def test_bad_clicks_get_a_toast(self):
        self.create()
        number = self.questions()["profile:phase"]["id"]
        for value in ({"q": "abc"}, {}, {"q": 99999}, {"q": number, "answer": "乱填"}):
            self.assertEqual("error", self.click(action="onboarding_answer", **value)["toast"]["type"])
        for action in ("onboarding_now", "onboarding_suspend", "onboarding_unknown"):
            self.assertEqual("error", self.click("other-pm", action=action, project="甲")["toast"]["type"])
            self.assertEqual("error", self.click(action=action, project="没有这个")["toast"]["type"])

    def test_stall_card_buttons(self):
        self.create()
        out = self.click(action="onboarding_now", project="甲")
        asked = db.list_questions("project", "甲", statuses=("asked",))
        self.assertEqual({"template", "profile_core", "people_core"}, {row["step"] for row in asked})   # 先把必填的列出来
        self.assertEqual(6, len(asked))
        self.assertIn('"onboarding_submit"', json.dumps(out["card"], ensure_ascii=False))
        self.assertEqual("success", self.click(action="onboarding_suspend", project="甲", days=14)["toast"]["type"])
        self.assertEqual((date.today() + timedelta(days=14)).isoformat(), onboarding.overview("甲")["suspended_until"])


class AdminApiTests(OnboardingCase):
    PAGE = "/projects/甲/onboarding"

    def call(self, client, method, path, status=200, **kwargs):
        response = client.request(method, "/admin/api" + path, **kwargs)
        self.assertEqual(status, response.status_code, response.text)
        return response.json()

    def test_pm_sees_and_marks_only_own_projects(self):
        self.create()
        self.reply_to("profile:phase", "开发")
        client = self.api_client()
        view = self.call(client, "GET", self.PAGE)
        self.assertTrue(view["enrolled"])
        self.assertEqual(["项目档案：当前阶段 = 开发"], [row["answer"] for row in view["questions"] if row["status"] == "answered"])
        for other in ("/projects/719/onboarding", "/onboarding/projects"):
            self.call(client, "GET", other, 403)
        self.call(client, "POST", "/projects/719/onboarding/marks", 403, json={"step": "milestones", "state": "na"})
        self.call(self.api_client("member", "member"), "GET", self.PAGE, 403)

    def test_marks_and_suspension(self):
        self.create()
        client = self.api_client()
        for body, state in (({"state": "skipped"}, "skipped"), ({"state": "later", "days": 5}, "later"),
                            ({"state": "clear"}, "open")):
            view = self.call(client, "POST", self.PAGE + "/marks", json={"step": "milestones", **body})
            self.assertEqual(state, next(row["state"] for row in view["steps"] if row["key"] == "milestones"))
        for body in ({"step": "没有这项", "state": "na"}, {"step": "milestones"}, {"step": "milestones", "state": "乱写"},
                     {"step": "milestones", "state": "later", "days": "abc"},
                     {"step": "milestones", "state": "later", "days": 0}):
            self.call(client, "POST", self.PAGE + "/marks", 400, json=body)
        until = (date.today() + timedelta(days=7)).isoformat()
        view = self.call(client, "POST", self.PAGE + "/suspend", json={"until": until})
        self.assertEqual(until, view["suspended_until"])
        view = self.call(client, "POST", self.PAGE + "/suspend", json={"until": None})
        self.assertIsNone(view["suspended_until"])
        for bad in ("不是日期", "2020-01-01", ""):
            self.call(client, "POST", self.PAGE + "/suspend", 400, json={"until": bad})

    def test_project_outside_the_flow(self):
        client = self.api_client("pm")
        self.assertFalse(self.call(client, "GET", "/projects/719/onboarding")["enrolled"])
        self.call(client, "POST", "/projects/719/onboarding/marks", 400, json={"step": "milestones", "state": "na"})
        self.call(client, "POST", "/projects/719/onboarding/suspend", 400, json={"until": None})

    def test_admin_list_puts_stalled_first(self):
        for name in ("甲", "乙"):
            self.create(name)
        with db.get_conn() as conn:
            conn.execute("UPDATE onboarding_marks SET updated_at='2020-01-01 00:00:00' WHERE subject='乙' AND step='~enrolled'")
        rows = self.call(self.api_client("admin", "super_admin"), "GET", "/onboarding/projects")["projects"]
        self.assertEqual([("乙", True), ("甲", False)], [(row["project"], row["stalled"]) for row in rows])


class CommandTests(OnboardingCase):
    def run_command(self, text, who="newpm"):
        return onboarding.command(db.get_user(who), ("/onboarding " + text).strip())

    def test_subcommands(self):
        self.create()
        self.assertIn("你的上手清单", self.run_command(""))
        self.assertIn("「甲」启动清单 0%", self.run_command("甲"))
        for text, expected in (("skip 甲 关键日期", "已跳过"), ("later 甲 关键日期 5", "5 天内不再问"),
                               ("na 甲 例会", "不适用"), ("restore 甲 例会", "已撤销"), ("suspend 甲 7", "挂起到"),
                               ("resume 甲", "已恢复"), ("skip 甲 没有这项", "没有清单项"), ("suspend 甲 后天", "格式"),
                               ("skip", "/onboarding skip"), ("suspend 甲", "/onboarding suspend")):
            self.assertIn(expected, self.run_command(text), text)

    def test_ask_mixes_own_and_project_questions(self):
        self.create()
        onboarding.on_user_activated("newpm")
        self.push()
        self.assertEqual("📝 建档问题 · 你、甲", self.run_command("ask")["header"]["title"]["content"])
        self.assertEqual("📝 建档问题 · 甲", self.run_command("ask 甲")["header"]["title"]["content"])

    def test_permissions(self):
        self.create()
        self.assertIn("只有", self.run_command("other"))
        self.assertIn("只有", self.run_command("甲", "member"))
        self.assertIn("没有走启动流程", self.run_command("719", "pm"))
        self.assertNotIn("」启动清单", self.run_command("", "member"))
        self.assertTrue(commands._REGISTRY["onboarding"].p2p_only)


if __name__ == "__main__":
    unittest.main()
