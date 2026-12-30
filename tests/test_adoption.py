"""冷启动 P5e「已有项目接入」：评估和分类、从台账起草、接入卡、台账体检、开关、按批次撤回、后台和命令。"""
import asyncio
import io
import time
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support import main, web_admin
from support import bind
from test_bootstrap import BASELINE_WEEKLY, CHARTER, DRAFTS, WEEKLY, BootstrapCase, controls, nodes, text_of
import absorb
import adoption
import adoption_cards
import bootstrap
import candidates
import db
import onboarding
import project_profile
import settings
import sources
import trust

TODAY = date(2026, 12, 9)


def day(offset):
    return (TODAY + timedelta(days=offset)).isoformat()


def title_of(card):
    return card["header"]["title"]["content"]


class AdoptionCase(BootstrapCase):
    """719 是一直在用的项目：工作区已绑定，没走启动流程，接入开关默认关着。"""

    def setUp(self):
        super().setUp()
        settings.reset(onboarding.MODE.key, "admin", project="719")
        db.delete_onboarding_mark("project", "719", "~enrolled")
        self.enterContext(patch.object(adoption, "_now", side_effect=lambda: self.now))
        for module in (adoption, onboarding):
            self.enterContext(patch.object(module, "NOTIFY", self.notify))

    async def notify(self, open_id, card):
        self.sent.append((open_id, card))

    def mode(self, value, project="719"):
        settings.update(adoption.MODE.key, value, "admin", project=project)

    def todos(self, count, *, due="", touched=0, owner="", title="待办"):
        """count 条未完成待办，touched 天前更新过。"""
        ids = [db.add_todo(f"{title}{n}", project="719", due_date=due, owner=owner) for n in range(count)]
        self.touch("todos", ids, touched)
        return ids

    def touch(self, table, ids, days_ago):
        with db.get_conn() as conn:
            conn.executemany(f"UPDATE {table} SET created_at=?, updated_at=? WHERE id=?",
                             [(f"{day(-days_ago)} 09:00:00",) * 2 + (number,) for number in ids])

    def documents(self, count):
        for number in range(count):
            self.material(f"资料/{number}.md", f"# 第 {number} 份\n本周讨论了第 {number} 项接口的联调安排和负责人。")
        sources.scan("719")

    def deliver(self, days=0):
        self.sent.clear()
        return asyncio.run(adoption.deliver("719", self.now + timedelta(days=days)))

    def push(self, **later):
        """到时候启动清单会发的卡片标题。"""
        self.sent.clear()
        asyncio.run(onboarding.push(self.now + timedelta(**later)))
        return [title_of(card) for _, card in self.sent]

    def offered(self):
        """打开开关并收到接入卡，返回 (这次接入, 卡片)。"""
        self.mode("on")
        self.assertEqual(1, self.deliver())
        return adoption.waiting("719"), self.sent[0][1]

    def press(self, action, form=None, card=None, user="pm"):
        values = [node["behaviors"][0]["value"] if "behaviors" in node else node["value"]
                  for node in nodes(card, "button")] if card else []
        value = next((value for value in values if value["action"] == f"adopt_{action}"), None)
        return adoption.handle_card(value or {"action": f"adopt_{action}", "run": adoption._runs("719")[0]["id"]}, form, user)

    def card_of(self, answer):
        return self.ok(answer)["card"]["data"]

    def refused(self, answer):
        self.assertEqual("error", answer["toast"]["type"], answer["toast"])
        return answer["toast"]["content"]

    def ledger(self):
        with db.get_conn() as conn:
            return [tuple(row) for table in ("facts", "todos") for row in conn.execute(f"SELECT * FROM {table}")]


class ClassifyTests(AdoptionCase):
    def kind(self, **changes):
        base = adoption.Signals(today=day(0), created=day(-300), facts=10, milestones=0, undated=0, todos=20, overdue=0,
                                stale=0, outdated=0, last_update=day(-1), meetings=3, recent_meetings=1,
                                first_meeting=day(-90), last_meeting=day(-5), docs=10, absorbed=0, workspace="",
                                described=True, background=0, missing=(), phase="", members=2, owners=0, unmatched=())
        return adoption.classify(replace(base, **changes))[0].key

    def test_types_and_their_boundaries(self):
        for expected, changes in (
                ("C", {}),
                ("D", {"facts": 9, "todos": 10}), ("C", {"facts": 0, "todos": 20}),           # 待办也算台账厚度
                ("D", {"facts": 0, "todos": 0, "docs": 50}), ("A", {"facts": 0, "todos": 0, "docs": 51}),
                ("C", {"outdated": 10}), ("B", {"outdated": 11}),                             # 正好一半不算过半
                ("C", {"milestones": 4, "undated": 2}), ("B", {"milestones": 4, "undated": 3}),
                ("D", {"facts": 0, "todos": 5, "outdated": 5}),                               # 台账薄的先补资料，不体检
                ("C", {"last_update": day(-60), "last_meeting": day(-90)}),
                ("E", {"last_update": day(-61), "last_meeting": day(-90)}),
                ("C", {"last_update": day(-61), "last_meeting": day(-60)}),
                ("D", {"facts": 0, "todos": 0, "created": day(-3), "last_update": "", "last_meeting": ""}),
                ("E", {"phase": "收尾"})):
            with self.subTest(changes=changes):
                self.assertEqual(expected, self.kind(**changes))

    def test_thresholds_are_settings(self):
        settings.update("existing_thin_items", 31, "admin")
        self.assertEqual("D", self.kind())
        settings.update("existing_many_docs", 9, "admin")
        self.assertEqual("A", self.kind())
        settings.update("existing_thin_items", 5, "admin")
        settings.update("existing_stale_percent", 20, "admin")
        self.assertEqual("B", self.kind(outdated=5))

    def test_signals_come_from_the_database(self):
        self.todos(2, due=day(-1), owner="李四、软件组")
        old = self.todos(3, touched=31, title="旧")
        db.mark_verified("todos", old[:1], f"{day(-2)} 01:00:00")            # 被资料印证过的不算旧
        db.update_todo(self.todos(1, title="做完的")[0], status="done")
        db.add_fact("milestone", "样件", "", project="719")
        db.add_fact("risk", "别的项目", "", project="other")
        self.meeting("周会", day(-3), [("李四", "我方")])
        self.meeting("启动", day(-100), [("李四", "我方")])
        self.documents(2)
        found = adoption.signals("719", TODAY)
        self.assertEqual((1, 1, 1), (found.facts, found.milestones, found.undated))
        self.assertEqual((5, 2, 2, 4), (found.todos, found.overdue, found.stale, found.outdated))
        self.assertEqual((2, 1, day(-100), day(-3)),
                         (found.meetings, found.recent_meetings, found.first_meeting, found.last_meeting))
        self.assertEqual((2, 0, 2, 2, ("软件组",)), (found.docs, found.absorbed, found.members, found.owners,
                                                  found.unmatched))
        self.assertIn("1 个和组织结构对不上", "\n".join(adoption.signal_lines(found)))

    def test_phase_is_guessed_from_what_is_due(self):
        self.assertEqual(("", ""), adoption.guess_phase("719", TODAY))
        db.add_fact("milestone", "量产 SOP", "", project="719", due_date=day(400))       # 太远，说明不了现在
        db.add_fact("milestone", "需求冻结", "", project="719", due_date=day(-30))
        self.assertEqual("需求", adoption.guess_phase("719", TODAY)[0])
        db.add_fact("milestone", "整车联调", "", project="719", due_date=day(20))
        phase, reason = adoption.guess_phase("719", TODAY)
        self.assertEqual("联调测试", phase)
        self.assertIn("整车联调", reason)
        self.assertTrue(set(adoption.PHASE_CLUES) <= set(project_profile.lookup("phase").options()))


class OfferTests(AdoptionCase):
    def test_off_and_shadow_never_reach_the_pm(self):
        self.todos(5)
        before = self.ledger()
        self.assertEqual(0, self.deliver())                          # 默认关
        self.mode("shadow")
        self.assertEqual(0, self.deliver())
        row = next(row for row in adoption.evaluations(self.now) if row["project"] == "719")
        self.assertEqual(("shadow", "D", "还没发接入卡"), (row["mode"], row["kind"], row["state"]))
        self.assertFalse(db.list_bootstrap_runs(project="719"))
        self.assertFalse(project_profile.get("719"))
        self.assertFalse(onboarding.enrolled("719"))
        self.assertEqual(before, self.ledger())

    def test_one_card_per_pm(self):
        db.upsert_user("second", name="赵六", role="pm", project="719", status="active")
        self.mode("on")
        self.assertEqual(2, self.deliver())
        self.assertEqual({"pm", "second"}, {who for who, _ in self.sent})
        self.assertEqual(0, self.deliver(days=1))
        db.upsert_user("third", name="孙七", role="pm", project="719", status="active")
        self.assertEqual(1, self.deliver(days=2))
        self.assertEqual(1, len(db.list_bootstrap_runs(project="719")))

    def test_waits_for_the_inbox_to_shrink(self):
        ids, _ = candidates.queue("719", "file", [{"kind": "new_todo", "title": f"建议 {n}"} for n in range(21)])
        self.mode("on")
        self.assertEqual(0, self.deliver())
        self.assertFalse(db.list_bootstrap_runs(project="719"))      # 没人能收，先不起草
        candidates.review(ids[0], "pm", approve=False)
        self.assertEqual(1, self.deliver())

    def test_projects_already_starting_are_left_alone(self):
        settings.update(onboarding.MODE.key, "on", "admin", project="719")
        self.mode("on")
        self.assertEqual(0, self.deliver())
        self.assertNotIn("719", [row["project"] for row in adoption.evaluations(self.now)])
        main.projects.create("新项目", created_by="admin")
        settings.reset(onboarding.MODE.key, "admin", project="新项目")
        self.assertFalse(adoption.is_existing("新项目"))              # 走过新建流程的，关掉清单也不算已有项目

    def test_inactive_project_is_only_marked_closed(self):
        with db.get_conn() as conn:
            conn.execute("UPDATE projects SET created_at=? WHERE name='719'", (f"{day(-200)} 09:00:00",))
        self.mode("on")
        self.assertEqual(0, self.deliver())
        self.assertEqual({"phase": "收尾"}, project_profile.get("719"))
        self.assertFalse(db.list_bootstrap_runs(project="719"))
        project_profile.clear("719", "phase", actor="pm")
        self.deliver(days=1)
        self.assertFalse(project_profile.get("719"))                 # PM 清掉以后不再写回去
        card = adoption.command(db.get_user("pm"), "719")            # PM 要求时照样能接入
        self.assertIn("接入启动清单", title_of(card))
        self.assertEqual("D", adoption.waiting("719")["results"]["assessment"]["kind"])

    def test_closed_by_us_reopens_when_there_is_activity(self):
        project_profile.save("719", "phase", "收尾", source=adoption.SOURCE)
        self.todos(3)
        self.offered()
        self.assertNotIn("phase", project_profile.get("719"))
        project_profile.save("719", "phase", "收尾", actor="pm")
        self.assertEqual("E", adoption.assess("719", self.now).kind)     # 人写的收尾算数

    def morning(self):
        with (patch.object(main.reports, "run_review", AsyncMock(return_value=None)),
              patch.object(main.reports, "run_status", AsyncMock(return_value=None)),
              patch.object(main.feishu, "send_reply_to_user", AsyncMock()) as report):
            asyncio.run(main._morning_review_and_report())
        return report.await_count

    def test_morning_report_brings_the_card_and_survives_its_failure(self):
        self.mode("on")
        with patch.object(adoption, "ledger_draft", side_effect=RuntimeError("x")), self.assertLogs(adoption.log, "ERROR"):
            usual = self.morning()
        self.assertTrue(usual)
        self.assertFalse(self.sent)
        self.assertFalse(db.list_bootstrap_runs(project="719"))      # 没留下半成品，第二天重来
        self.assertEqual(usual, self.morning())
        self.assertEqual(["pm"], [who for who, _ in self.sent])


class DraftTests(AdoptionCase):
    def setUp(self):
        super().setUp()
        with db.get_conn() as conn:
            conn.execute("UPDATE projects SET description='泊车域控开发' WHERE name='719'")
        db.add_fact("knowledge", "客户单位", "星河汽车", project="719")
        db.add_fact("milestone", "整车联调", "", project="719", due_date=day(20))
        db.add_fact("knowledge", "项目目标", "- 2027 年 6 月量产\n- 误触发率达标", project="719")
        db.set_profile_value("719", "background", ["范围外：不做高速场景"])
        self.todos(2, owner="李四")
        self.todos(1, owner="软件组", title="没对上")

    def drafts(self):
        run, card = self.offered()
        return run, card, {row["payload"].get("field") or row["payload"]["person_name"]: row
                           for row in bootstrap.proposed(run)}

    def asked(self, run):
        return [db.get_question(number) for number in run["results"]["questions"]]

    def test_draft_comes_from_the_ledger_and_nothing_is_written_before_consent(self):
        before = self.ledger()
        run, card, rows = self.drafts()
        self.assertEqual({"summary": "泊车域控开发", "client": "星河汽车", "phase": "联调测试",
                          "goals": ["2027 年 6 月量产", "误触发率达标"], "scope_out": ["不做高速场景"]},
                         {key: row["payload"]["value"] for key, row in rows.items() if key != "李四"})
        self.assertIn("李四", rows)
        self.assertNotIn("软件组", text_of(card))                       # 对不上组织结构的不建成人
        self.assertEqual(["background"], list(project_profile.get("719")))   # 只有原来就有的项目背景
        self.assertEqual(before, self.ledger())
        self.assertIn("现有台账不会被直接改动", text_of(card))
        self.assertFalse({"profile:client", "profile:phase"} & {row["key"] for row in self.asked(run)})

    def test_at_most_three_questions_besides_the_project_type(self):
        run, card, _ = self.drafts()
        asked = self.asked(run)
        self.assertEqual("profile:template", asked[0]["key"])
        self.assertLessEqual(len(asked), 1 + adoption.QUESTIONS)
        self.assertEqual({"asked"}, {row["status"] for row in self.asked(run)})
        self.assertTrue({f"q{row['id']}" for row in asked} <= set(controls(card)))

    def test_accepting_writes_the_draft_and_the_answers(self):
        run, card, rows = self.drafts()
        kind = self.asked(run)[0]
        answer = self.press("go", {f"c{rows['client']['id']}": "星河汽车股份", f"c{rows['李四']['id']}": "none",
                                   f"c{rows['scope_out']['id']}": "-", f"q{kind['id']}": kind["options"][0]}, card)
        self.assertIn("已接入", title_of(self.card_of(answer)))
        values = project_profile.get("719")
        self.assertEqual(("星河汽车股份", "联调测试", kind["options"][0]),
                         (values["client"], values["phase"], values["template"]))
        self.assertNotIn("scope_out", values)
        self.assertFalse(db.list_project_people("719"))
        self.assertTrue(onboarding.enrolled("719"))
        self.assertIn("已经处理过了", self.ok(self.press("go", {}))["toast"]["content"])

    def test_one_bad_value_writes_nothing(self):
        run, card, rows = self.drafts()
        kind = self.asked(run)[0]
        picked = {f"q{kind['id']}": kind["options"][0]}
        refused = self.press("go", {**picked, f"c{rows['client']['id']}": "长" * 999}, card)
        self.refused(refused)
        self.assertNotIn("card", refused)                              # 填的内容留在卡上
        self.assertEqual(["background"], list(project_profile.get("719")))
        bad = next(row for row in self.asked(run) if row["kind"] != "choice")
        real = onboarding.answer
        with patch.object(onboarding, "answer", side_effect=lambda number, value, actor: (
                {"ok": False, "text": "写得不对"} if number == bad["id"] else real(number, value, actor))):
            words = self.refused(self.press("go", {**picked, f"q{bad['id']}": "乱写"}, card))
        self.assertIn("写得不对", words)
        self.assertEqual(["background"], list(project_profile.get("719")))                 # 前面已经记下的回答一起撤回
        self.assertTrue(adoption.waiting("719"))
        self.ok(self.press("go", picked, card))
        self.assertEqual(kind["options"][0], project_profile.get("719")["template"])

    def test_declining_takes_everything_back_until_asked_again(self):
        _, card, _ = self.drafts()
        self.assertIn("/onboarding adopt 719", text_of(self.card_of(self.press("decline", {}, card))))
        self.assertFalse(candidates.reviewable(db.get_user("pm")))
        self.assertFalse(db.list_questions("project", "719", statuses=onboarding.OPEN))
        self.assertFalse(onboarding.enrolled("719"))
        self.assertEqual(0, self.deliver(days=1))
        bootstrap.tick(self.now)
        self.assertEqual("declined", bootstrap.latest("719")["status"])
        card = adoption.command(db.get_user("pm"), "719")
        self.assertIn("星河汽车", text_of(card))                        # 重新起草，内容一样也能再提
        self.ok(self.press("go", {}, card))
        self.assertEqual("星河汽车", project_profile.get("719")["client"])


class PathTests(AdoptionCase):
    """四类各走各的路；现有台账一条都不直接改。"""

    def test_thick_ledger_becomes_the_baseline(self):
        self.todos(25)
        self.documents(2)
        before = self.ledger()
        run, card = self.offered()
        self.assertEqual("C", run["results"]["assessment"]["kind"])
        self.ok(self.press("go", {"fill": adoption_cards.AS_IS}, card))
        run = bootstrap.latest("719")
        self.assertEqual(("adopt", "done"), (run["phase"], run["status"]))
        self.assertEqual(onboarding._stamp(self.now), run["baseline_at"])
        self.assertEqual(before, self.ledger())
        self.assertFalse(absorb.pending_items("719", now=self.now + timedelta(days=1)))   # 以前的资料不补读
        self.assertEqual("done", {row["key"]: row["state"] for row in onboarding.status("project", "719")}["bootstrap"])
        self.assertFalse(bootstrap.absorb_gate("719"))                 # 已经在跑的吸收不停
        self.now += timedelta(days=2)
        self.material("资料/new.md", "# 新\n新到的一份资料，写了芯片样品的到货时间。")
        sources.scan("719")
        self.assertEqual(["资料/new.md"], [item["ref"] for item in absorb.pending_items("719", now=self.now)])

    def test_a_fresh_ledger_is_still_checked_for_gaps(self):
        """新不代表全：台账多而新的项目默认也读几份资料，只补台账里没有的。"""
        self.todos(25)
        db.add_todo("完成接口联调", project="719", owner="李四", due_date="2026-12-20")
        self.materials()
        sources.scan("719")
        before = [row[:-1] for row in self.ledger()]                   # 最后一列是印证时间，资料里又提到的会更新
        run, card = self.offered()
        self.assertEqual("C", run["results"]["assessment"]["kind"])
        self.assertIn("台账里没有今天以后的里程碑、在跟的风险问题或依赖、做过的决定", text_of(card))
        self.assertIn("2 份没读过", text_of(card))
        self.assertEqual(adoption_cards.FILL, controls(card)["fill"]["initial_option"])
        answer = self.card_of(self.press("go", {}, card))
        self.assertIn("接着读资料查漏", text_of(answer))
        self.assertFalse(bootstrap.absorb_gate("719"))                 # 查漏期间每天的吸收照常
        settings.update("bootstrap_max_docs", 1, "admin")              # 超过份数，要模型挑
        run, model = self.step({"docs": [{"n": 1, "reason": "最新周报"}]})
        hint = model.calls[0][1]["content"]
        self.assertIn("这次是查漏", hint)
        self.assertIn("台账里没有今天以后的里程碑", hint)
        self.assertIn("台账查漏", text_of(bootstrap.card(run, "pm")))
        settings.update("bootstrap_max_docs", 2, "admin")
        self.ok(self.click("pick", {"paths": CHARTER}))
        run, _ = self.step(DRAFTS)
        self.ok(self.click("draft"))
        todo = db.list_todos(project="719")[0]["id"]
        note = {"op": "note", "id": f"T{todo}", "value": "联调环境已就绪", "importance": 4,
                "evidence": BASELINE_WEEKLY["changes"][2]["evidence"]}
        with db.get_conn() as conn:
            conn.execute("UPDATE todos SET updated_at='2026-11-20 09:00:00' WHERE id=?", (todo,))
        before = [row[:-1] for row in self.ledger()]
        run, model = self.step({CHARTER: {"changes": []}, WEEKLY: {"changes": [*BASELINE_WEEKLY["changes"], note]}})
        system = model.calls[-1][0]["content"]
        self.assertIn("只提台账里没有的", system)
        self.assertIn('{"op":"note","id":"T12 或 F3","value"}', system)
        self.assertIn("完成接口联调", model.calls[-1][1]["content"])     # 现有台账跟着一起给模型
        card = bootstrap.card(run, "pm")
        self.assertIn("查漏结果", title_of(card))
        self.assertIn("对照现有台账", text_of(card))
        self.assertIn("另有 1 条已有条目的新进展", text_of(card))
        self.assertIn("追加进展：联调环境已就绪", text_of(card))         # 要写进去什么，点入库前看得见
        self.assertIn("skip_update", controls(card))
        self.assertEqual(before, [row[:-1] for row in self.ledger()])  # 点入库前台账一条没动
        self.ok(self.click("baseline"))
        self.assertIn("A 样交付", [row["title"] for row in db.list_facts(project="719")])
        self.assertEqual(1, sum(row["title"] == "完成接口联调" for row in db.list_todos(project="719")))
        self.assertIn("联调环境已就绪", db.get_todo(todo)["body"])

    def test_no_welcome_or_start_card_after_adoption(self):
        _, card = self.offered()
        self.ok(self.press("go", {}, card))
        self.assertEqual([], self.push(hours=0) + self.push(hours=3))   # 接入当天不再发别的
        self.assertEqual([], self.push(days=1))                        # 资料还没读：先不问资料里可能有的
        for _ in range(3):
            self.step()                                                # 没有资料也没有会议，很快就做完
        self.assertEqual("done", bootstrap.latest("719")["status"])
        titles = self.push(days=1)
        self.assertEqual(1, len(titles), titles)                       # 之后按每日上限追问
        self.assertFalse([title for title in titles if "欢迎" in title or "启动清单" in title], titles)

    def test_many_documents_are_read_after_consent_and_absorption_can_wait(self):
        settings.update("existing_many_docs", 2, "admin")
        settings.update("bootstrap_max_docs", 2, "admin")
        self.documents(5)
        run, card = self.offered()
        self.assertEqual("A", run["results"]["assessment"]["kind"])
        self.assertEqual("pause", controls(card)["absorb"]["initial_option"])
        self.ok(self.press("go", {}, card))
        self.assertTrue(bootstrap.REQUIRES_PROFILE.get(project="719"))
        self.assertTrue(bootstrap.absorb_gate("719"))
        run, model = self.step({"docs": [{"item": 1, "reason": "当前方案"}]})
        self.assertIn("近 4 周的纪要", model.calls[0][1]["content"])
        self.assertIn("assessment", run["results"])

    def test_absorption_keeps_running_when_the_pm_says_so(self):
        settings.update("existing_many_docs", 1, "admin")
        self.documents(3)
        _, card = self.offered()
        self.ok(self.press("go", {"absorb": "continue"}, card))
        self.assertFalse(bootstrap.REQUIRES_PROFILE.get(project="719"))
        self.assertFalse(bootstrap.absorb_gate("719"))

    def test_thin_project_reads_everything_to_the_end(self):
        self.materials()
        sources.scan("719")
        run, card = self.offered()
        self.assertEqual("D", run["results"]["assessment"]["kind"])
        self.assertNotIn("absorb", controls(card))
        self.ok(self.press("go", {}, card))
        run, model = self.step()
        self.assertEqual(("pick", "waiting", 0, 2), (run["phase"], run["status"], len(model.calls), len(run["docs"])))
        self.ok(self.click("pick"))
        run, _ = self.step({CHARTER: ValueError("坏了"), WEEKLY: ValueError("坏了")})
        self.assertEqual("failed", run["status"])
        self.ok(self.click("retry"))                                   # 重试不丢接入时的评估
        run, _ = self.step(DRAFTS)
        self.assertEqual(("draft", "waiting"), (run["phase"], run["status"]))
        self.assertEqual("D", adoption.kind_of(run).key)
        self.assertIsNotNone(adoption.started("719"))

    def test_unbound_workspace_is_mentioned_and_does_not_block(self):
        main.workspace.command("admin", "/workspace unbind 719")
        _, card = self.offered()
        self.assertIn("onboarding_help", text_of(card))                # PM 绑不了，点一下转告管理员
        self.assertIn("尚未绑定 NAS 工作区。接好以后我自动接着做", text_of(self.card_of(self.press("go", {}, card))))
        self.sent.clear()
        bootstrap.tick(self.now)
        self.step()
        self.assertFalse(self.sent)
        bind(self)                                                     # 管理员接好以后自动接着做，不用再点
        self.material("资料/plan.md", "# 计划\n本周讨论了接口联调安排和负责人。")
        bootstrap.tick(self.now)
        run, _ = self.step()
        self.assertEqual(("pick", "waiting"), (run["phase"], run["status"]))
        self.assertEqual(["资料/plan.md"], [doc["ref"] for doc in run["docs"]])

    def test_history_counts_towards_the_trial(self):
        self.todos(25)
        ids, _ = candidates.queue("719", "file", [{"kind": "new_fact", "type": "risk", "title": f"风险 {n}"}
                                                  for n in range(20)])
        for number in ids:
            candidates.review(number, "pm", approve=number != ids[0])
        _, card = self.offered()
        self.ok(self.press("go", {}, card))
        mark = db.get_onboarding_mark("project", "719", trust.TRIAL_STEP)
        self.assertEqual(("on", db.get_candidate(ids[0])["created_at"]), (mark["state"], mark["note"]))
        self.assertEqual(95, trust.trial_state("719", self.now + timedelta(days=30)).tally.percent)


class CheckupTests(AdoptionCase):
    def setUp(self):
        super().setUp()
        self.overdue = self.todos(16, due=day(-10), owner="李四")
        self.fresh = self.todos(6, title="新")
        self.milestone = db.add_fact("milestone", "没日期的节点", "", project="719")
        self.mode("on")
        self.deliver()
        self.offer, self.checkup = (card for _, card in self.sent)

    def rows(self, card):
        return [name[2:] for name in controls(card) if name.startswith("s_")]

    def test_changes_only_what_is_picked(self):
        self.assertEqual(adoption_cards.CHECKUP_ROWS, len(self.rows(self.checkup)))
        picked = [int(name.removeprefix("todos_")) for name in self.rows(self.checkup)[:4]]
        done, moved, dropped, kept = picked
        card = self.card_of(self.press("check", {
            f"s_todos_{done}": "done", f"s_todos_{moved}": "date", f"d_todos_{moved}": "2027-01-15",
            f"s_todos_{dropped}": "drop", f"s_todos_{kept}": "keep"}, self.checkup))
        self.assertEqual(["done", "open", "cancelled", "open"], [db.get_todo(number)["status"] for number in picked])
        self.assertEqual("2027-01-15", db.get_todo(moved)["due_date"])
        self.assertTrue(db.get_todo(kept)["last_verified_at"])
        rest = self.rows(card)                                         # 接着看剩下的，看过的不再出现
        self.assertFalse({f"todos_{number}" for number in picked} & set(rest))
        self.assertIn(f"facts_{self.milestone}", rest)
        self.assertIn("75% 确实要改", text_of(card))
        card = self.card_of(self.press("check", {f"d_facts_{self.milestone}": "2027-03-01"}, card))
        self.assertEqual("2027-03-01", db.get_fact(self.milestone)["due_date"])
        self.assertEqual({"open"}, {db.get_todo(number)["status"] for number in self.fresh})
        self.assertIn("看了 5 条", text_of(self.card_of(self.press("check_stop", {}, card))))
        self.assertEqual(4, len(adoption.batches("719")[0]["entries"]))

    def test_bad_input_changes_nothing(self):
        first, second = self.overdue[:2]
        for form, words in (({}, "一条都没有选"), ({f"s_todos_{first}": "date"}, "新日期"),
                            ({f"d_todos_{first}": "下周五"}, "待办0"),
                            ({f"s_todos_{first}": "done", f"d_todos_{second}": "2027-02-30"}, "待办1")):
            with self.subTest(form=form):
                self.assertIn(words, self.refused(self.press("check", form, self.checkup)))
        self.assertEqual("open", db.get_todo(first)["status"])

    def test_the_rest_of_the_page_in_one_choice(self):
        keys = self.rows(self.checkup)
        first, second, others = keys[0], keys[1], keys[2:]
        card = self.card_of(self.press("check", {"rest": "done", f"s_{first}": "drop", f"d_{second}": "2027-01-15"},
                                       self.checkup))
        status = {key: (db.get_todo(int(key.rsplit("_", 1)[1])) or {}).get("status") for key in keys}
        self.assertEqual("cancelled", status[first])                   # 单独选的、填了日期的按各自的
        self.assertEqual("open", status[second])
        self.assertEqual({"done"}, {status[key] for key in others if key.startswith("todos_")})
        self.assertTrue(self.rows(card))                               # 没列出来的不受影响，接着看
        self.assertFalse(set(keys) & set(self.rows(card)))
        self.assertEqual({"open"}, {db.get_todo(number)["status"] for number in self.fresh})

    def test_only_listed_rows_are_touched(self):
        hidden = self.overdue[-1]
        self.assertNotIn(f"todos_{hidden}", self.rows(self.checkup))
        self.refused(self.press("check", {f"s_todos_{hidden}": "done"}, self.checkup))
        self.assertEqual("open", db.get_todo(hidden)["status"])

    def test_checkup_can_be_reopened_after_adoption(self):
        accepted = self.card_of(self.press("go", {}, self.offer))
        self.assertEqual(adoption_cards.CHECKUP_ROWS, len(self.rows(self.card_of(self.press("checkup", None, accepted)))))
        self.assertIn("台账体检", title_of(adoption.command(db.get_user("pm"), "719")))

    def test_undo_restores_one_entry_unless_it_changed_since(self):
        first, second = self.overdue[:2]
        self.ok(self.press("check", {f"s_todos_{first}": "done", f"s_todos_{second}": "drop"}, self.checkup))
        rows = {db.get_candidate(row["id"])["target_id"]: row["id"] for row in adoption.batches("719")[0]["entries"]}
        self.assertEqual({first, second}, set(rows))
        self.assertIn("已撤回", adoption.undo("719", rows[first], "pm"))
        self.assertEqual("open", db.get_todo(first)["status"])
        with self.assertRaisesRegex(ValueError, "没有可撤回的"):
            adoption.undo("719", rows[first], "pm")
        db.update_todo(second, status="done")
        with self.assertRaisesRegex(ValueError, "又改过"):
            adoption.undo("719", rows[second], "pm")
        self.assertEqual("done", db.get_todo(second)["status"])


class SwitchTests(AdoptionCase):
    def test_turning_it_off_stops_cards_questions_and_gates(self):
        self.documents(2)
        _, card = self.offered()
        self.ok(self.press("go", {}, card))
        settings.update(bootstrap.REQUIRES_PROFILE.key, True, "admin", project="719")
        self.assertTrue(onboarding.enrolled("719"))
        self.assertTrue(bootstrap.absorb_gate("719"))
        self.mode("off")
        self.assertFalse(onboarding.enrolled("719"))
        self.assertFalse(bootstrap.absorb_gate("719"))
        self.sent.clear()
        run, model = self.step()                                       # 排着队的也停在原地
        self.assertEqual((None, 0, []), (run, len(model.calls), self.sent))
        self.assertEqual([], self.push(days=3))
        self.mode("on")
        self.assertTrue(self.push(days=3))
        run, _ = self.step()                                           # 打开以后接着做
        self.assertEqual("waiting", run["status"])

    def test_buttons_stop_working_when_it_is_off(self):
        _, card = self.offered()
        self.mode("shadow")
        self.assertIn("已经关掉", self.refused(self.press("go", {}, card)))
        self.assertFalse(onboarding.enrolled("719"))
        self.assertEqual(0, self.deliver(days=1))

    def test_only_the_projects_own_pm_and_admins(self):
        _, card = self.offered()
        for who in ("other-pm", "member", "nobody"):
            self.refused(self.press("go", {}, card, user=who))
        self.assertTrue(adoption.waiting("719"))
        self.ok(self.press("go", {}, card, user="admin"))


class EntryTests(AdoptionCase):
    """命令、后台接口和评估脚本。"""

    def login(self, oid, role):
        app = FastAPI()
        app.include_router(web_admin.router)
        self.client = self.enterContext(TestClient(app))
        self.client.cookies.set("pm_session", web_admin._make_session(
            {"open_id": oid, "name": oid, "role": role, "exp": time.time() + 60}))

    def call(self, method, path, status=200, **kwargs):
        response = self.client.request(method, "/admin/api" + path, **kwargs)
        self.assertEqual(status, response.status_code, response.text)
        return response.json()

    def evaluated(self):
        return next(row for row in self.call("GET", "/adoption/projects")["projects"] if row["project"] == "719")

    def ask(self, text, who="pm"):
        return onboarding.command(db.get_user(who), text)

    def test_command(self):
        self.assertIn("还没有打开", self.ask("/onboarding adopt 719"))
        self.mode("on")
        self.assertIn("只有「719」", self.ask("/onboarding adopt 719", "other-pm"))
        card = self.ask("/onboarding adopt 719")
        self.assertIn("接入启动清单", title_of(card))
        self.assertEqual(0, self.deliver())                            # 自己要过的，早上不再发一遍
        self.ok(self.press("go", {}, card))
        self.assertIn("已经接入了", self.ask("/onboarding adopt 719"))

    def test_admin_page_shows_and_corrects_types(self):
        self.todos(5)
        self.login("admin", "super_admin")
        self.assertEqual("off", self.evaluated()["mode"])
        self.assertNotIn("kind", self.evaluated())                     # 关着的不评估
        self.call("PATCH", "/projects/719/settings/onboarding_existing_mode", json={"value": "shadow"})
        self.call("PUT", "/projects/719/adoption", 400, json={"kind": "Z"})
        self.call("PUT", "/projects/719/adoption", json={"kind": "C"})
        row = self.evaluated()
        self.assertEqual(("C", "D"), (row["kind"], row["automatic"]))
        self.assertIn("管理员改过", row["reason"])
        self.mode("on")
        self.deliver()
        self.assertEqual("C", adoption.waiting("719")["results"]["assessment"]["kind"])
        self.call("PUT", "/projects/719/adoption", json={"kind": ""})   # 卡还没确认，一起换回来
        self.assertEqual("D", adoption.waiting("719")["results"]["assessment"]["kind"])
        self.call("PUT", "/projects/719/adoption", json={"kind": "E"})
        self.assertIsNone(adoption.waiting("719"))
        self.assertEqual("先不接入（管理员 2026-12-09）", self.evaluated()["state"])

    def test_batches_are_scoped_to_the_project(self):
        db.add_fact("knowledge", "客户单位", "星河汽车", project="719")
        _, card = self.offered()
        self.ok(self.press("go", {}, card))
        self.login("other-pm", "pm")
        self.call("GET", "/adoption/projects", 403)
        self.call("GET", "/projects/719/batches", 403)
        self.login("pm", "pm")
        self.call("PUT", "/projects/719/adoption", 403, json={"kind": "C"})
        batch = self.call("GET", "/projects/719/batches")["batches"][0]
        entry = next(row for row in batch["entries"] if "星河汽车" in row["text"])
        self.assertEqual((True, "杜莹芳"), (entry["undoable"], entry["reviewer"]))
        self.assertTrue(candidates.decide("719", "chat", {"kind": "new_todo", "title": "对话里的"}, "pm")["ok"])
        chat = next(row for row in db.list_candidates(status=None) if row["payload"].get("title") == "对话里的")
        self.call("POST", "/projects/719/batches/undo", 400, json={"id": chat["id"]})      # 只管接入和建档的批次
        answer = self.call("POST", "/projects/719/batches/undo", json={"id": entry["id"]})
        self.assertIn("已撤回", answer["text"])
        self.assertNotIn("client", project_profile.get("719"))

    def test_evaluation_script_reports_without_touching_the_backup(self):
        from evals import adoption as report

        self.todos(5)
        backup, output = Path(self.tmp / "backup.sqlite"), io.StringIO()
        with db.get_conn() as conn:
            conn.execute("VACUUM INTO ?", (str(backup),))
        before = backup.read_bytes()
        with (patch("sys.argv", ["adoption", str(backup), "--today", TODAY.isoformat()]),
              patch.object(db, "DB_PATH", db.DB_PATH), redirect_stdout(output)):
            report.main()
        self.assertIn("## 719：D", output.getvalue())
        self.assertEqual(before, backup.read_bytes())


class UndoTests(AdoptionCase):
    """待审建议的撤回：每种目标恢复到入库之前。"""

    def decide(self, item):
        result = candidates.decide("719", "chat", item, "pm")
        self.assertEqual("approved", result["status"], result)
        return max(row["id"] for row in db.list_candidates(status=None))

    def test_every_kind_of_change(self):
        number = self.decide({"kind": "new_todo", "title": "新的"})
        todo = db.get_candidate(number)["target_id"]
        self.assertTrue(candidates.undo(number, "pm")["ok"])
        self.assertEqual("cancelled", db.get_todo(todo)["status"])
        self.assertIn("已撤回", candidates.review(number, "pm", approve=True)["message"])

        fact = db.add_fact("risk", "缺料", "", project="719", owner="李四")
        number = self.decide({"kind": "update_fact", "id": fact, "field": "owner", "value": "杜莹芳"})
        self.assertTrue(candidates.undo(number, "pm")["ok"])
        self.assertEqual("李四", db.get_fact(fact)["owner"])

        first = self.decide({"kind": "update_profile", "field": "client", "value": "甲公司"})
        second = self.decide({"kind": "update_profile", "field": "client", "value": "乙公司"})
        self.assertFalse(candidates.undo(first, "pm")["ok"])            # 后来又改过
        self.assertTrue(candidates.undo(second, "pm")["ok"])
        self.assertEqual("甲公司", project_profile.get("719")["client"])

        db.add_org_unit("person", "王海")
        number = self.decide({"kind": "link_person", "person": "王海", "role": "客户接口人"})
        self.assertTrue(candidates.undo(number, "pm")["ok"])
        self.assertFalse(db.list_project_people("719"))

    def test_a_note_takes_back_only_its_own_line(self):
        todo = db.add_todo("有进展的", "原来的说明", project="719")
        first = self.decide({"kind": "update_todo", "id": todo, "field": "note", "value": "到货了"})
        self.decide({"kind": "update_todo", "id": todo, "field": "note", "value": "到货了一半"})
        self.assertTrue(candidates.undo(first, "pm")["ok"])
        body = db.get_todo(todo)["body"]
        self.assertTrue(body.startswith("原来的说明\n["))
        self.assertTrue(body.endswith("进展] 到货了一半"))
        gone = self.decide({"kind": "update_todo", "id": todo, "field": "note", "value": "又到了"})
        db.update_todo(todo, body="重写过")
        self.assertIn("又改过", candidates.undo(gone, "pm")["message"])

    def test_strangers_are_refused(self):
        todo = db.add_todo("有进展的", project="719")
        number = self.decide({"kind": "update_todo", "id": todo, "field": "status", "value": "done"})
        self.assertIn("无权限", candidates.undo(number, "other-pm")["message"])
        self.assertEqual("done", db.get_todo(todo)["status"])


if __name__ == "__main__":
    unittest.main()
