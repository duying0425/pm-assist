"""冷启动 P5c「起草档案与基线建档」：挑资料、起草、补挑、基线、卡片表单、额度与重启、吸收的前置条件、降级启动。"""
import asyncio
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from support import bind, main, setup_world, write
import absorb
import bootstrap
import bootstrap_cards
import bootstrap_draft
import candidates
import db
import feishu
import onboarding
import project_profile
import projects
import settings
import sources

NOW = datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc)   # 北京时间 10:00
CHARTER, WEEKLY = "方案/章程.md", "周报/1201.md"


class FakeModel:
    """预先写好的回答：键是资料路径的字典按正在读的那份给，其余按顺序给；字典转成 JSON，异常照抛。"""

    def __init__(self, *replies):
        self.by_doc = {ref: found for item in replies if isinstance(item, dict) for ref, found in item.items()
                       if ref.endswith(".md")}
        self.replies = [item for item in replies if not (isinstance(item, dict) and set(item) & set(self.by_doc))]
        self.calls = []

    async def __call__(self, messages, max_tokens):
        self.calls.append(messages)
        asked = messages[1]["content"]
        ref = next((ref for ref in self.by_doc if f"《{ref}》" in asked or f"路径：{ref}" in asked), None)
        found = self.by_doc[ref] if ref else self.replies.pop(0) if self.replies else {}
        if isinstance(found, Exception):
            raise found
        return json.dumps(found, ensure_ascii=False), {"prompt": 100, "completion": 10}


def nodes(card, tag):
    """卡片里某种标签的全部节点。"""
    found, stack = [], [card]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            found += [node] if node.get("tag") == tag else []
            stack += list(node.values())
        elif isinstance(node, list):
            stack += node
    return found[::-1]


def controls(card):
    """表单里的控件：{name: 节点}。"""
    return {node["name"]: node for tag in ("input", "select_static", "multi_select_static") for node in nodes(card, tag)}


def text_of(card):
    return json.dumps(card, ensure_ascii=False)


class BootstrapCase(unittest.TestCase):
    """项目 719 走启动流程、已绑定工作区；pm 是它的 PM。"""

    def setUp(self):
        setup_world(self)
        bind(self)
        main.sources.command(db.get_user("admin"), "/absorb owner 719 杜莹芳")
        settings.update("onboarding_mode", "on", "admin", project="719")
        self.sent, self.now = [], NOW
        self.enterContext(patch.object(onboarding, "_working", lambda now: True))
        db.set_onboarding_mark("project", "719", "~enrolled",       # 类型和阶段已经问过一天，不等了（见 FirstQuestionTests）
                               at=onboarding._stamp(NOW - timedelta(hours=bootstrap.FIRST_HOURS)))
        for module in (bootstrap, absorb, sources, candidates, onboarding):
            self.enterContext(patch.object(module, "_now", side_effect=lambda now=None: now or self.now))

        async def notify(open_id, card):
            self.sent.append((open_id, card))

        self.enterContext(patch.object(bootstrap, "NOTIFY", notify))

    def material(self, relative, text, *, days_ago=0):
        path = write(self, relative, text)
        stamp = self.now.timestamp() - 3 * 3600 - days_ago * 86400
        os.utime(path, (stamp, stamp))

    def materials(self):
        self.material(CHARTER, "# 2026-12-01 项目章程\n本项目为星河汽车开发泊车域控，目标是 2027 年 6 月量产。\n"
                               "项目经理：杜莹芳。客户接口人：王海。\n当前处于样件阶段。")
        self.material(WEEKLY, "# 本周\n2027 年 1 月 20 日交付 A 样。\n芯片供货可能延期两周，影响 A 样。\n"
                              "李四负责在 12 月 20 日前完成接口联调。\n客户是银河汽车。")

    def step(self, *replies, now=None):
        """执行一步，返回 (这次执行, 假模型)。"""
        model = FakeModel(*replies)
        return asyncio.run(bootstrap.run_next(model_call=model, now=now or self.now)), model

    def click(self, action, form=None, user="pm", run=None, card=None):
        """点卡上的按钮，值取自卡片本身；卡上已经没有这个按钮时（重复点、别人点）按执行编号拼一个。"""
        run = run or bootstrap.latest("719")
        values = [node["behaviors"][0]["value"] if "behaviors" in node else node["value"]
                  for node in nodes(card or bootstrap.card(run, user), "button")]
        value = next((value for value in values if value["action"] == f"bootstrap_{action}"),
                     {"action": f"bootstrap_{action}", "run": run["id"]})
        return bootstrap.handle_card(value, form, user)

    def ok(self, answer):
        self.assertEqual("success", answer["toast"]["type"], answer["toast"])
        return answer

    def run_now(self):
        return bootstrap.latest("719")

    def meeting(self, title, day, names):
        with db.get_conn() as conn:
            conn.execute("INSERT INTO meetings (project, title, start, day, visibility, uploader, participants, status,"
                         " routed_by) VALUES ('719', ?, ?, ?, 'project', 'pm', ?, 'active', 'explicit')",
                         (title, f"{day}T10:00", day,
                          json.dumps([{"name": name, "side": side} for name, side in names], ensure_ascii=False)))


DRAFT_CHARTER = {
    "profile": [{"field": "client", "value": "星河汽车", "quote": "本项目为星河汽车开发泊车域控"},
                {"field": "goals", "value": ["2027 年 6 月量产"], "quote": "目标是 2027 年 6 月量产"},
                {"field": "phase", "value": "没有这个阶段", "quote": "当前处于样件阶段"},
                {"field": "summary", "value": "编造的", "quote": "资料里根本没有的一句话"},
                {"field": "focus", "value": ["模型不该提的栏目"], "quote": "目标是 2027 年 6 月量产"}],
    "people": [{"name": "王海", "role": "客户接口人", "side": "客户", "duty": "对接需求", "quote": "客户接口人：王海"},
               {"name": "杜莹芳", "role": "项目经理", "side": "内部", "quote": "项目经理：杜莹芳"}]}
DRAFT_WEEKLY = {
    "profile": [{"field": "client", "value": "银河汽车", "quote": "客户是银河汽车"},
                {"field": "goals", "value": ["2027年6月量产。", "A 样按期交付"], "quote": "2027 年 1 月 20 日交付 A 样"}],
    "people": [{"name": "李四", "role": "接口开发", "side": "我方", "quote": "李四负责在 12 月 20 日前完成接口联调"}]}


DRAFTS = {CHARTER: DRAFT_CHARTER, WEEKLY: DRAFT_WEEKLY}


def evidence(ref, quote):
    return {"file": ref, "locator": "本周", "quote": quote}


BASELINE_WEEKLY = {"changes": [
    {"op": "new_fact", "type": "milestone", "title": "A 样交付", "due_date": "2027-01-20", "importance": 5,
     "evidence": evidence(WEEKLY, "2027 年 1 月 20 日交付 A 样")},
    {"op": "new_fact", "type": "risk", "title": "芯片供货可能延期两周", "importance": 4,
     "evidence": evidence(WEEKLY, "芯片供货可能延期两周")},
    {"op": "new_todo", "title": "完成接口联调", "owner": "李四", "due_date": "2026-12-20", "importance": 4,
     "evidence": evidence(WEEKLY, "李四负责在 12 月 20 日前完成接口联调")},
    {"op": "new_todo", "title": "整理例行周报", "importance": 2,
     "evidence": evidence(WEEKLY, "李四负责在 12 月 20 日前完成接口联调")},
    {"op": "new_todo", "title": "编造的待办", "importance": 5, "evidence": evidence(WEEKLY, "原文没有的内容写在这里")},
    {"op": "new_fact", "type": "knowledge", "title": "基线不收知识", "importance": 5,
     "evidence": evidence(WEEKLY, "芯片供货可能延期两周")}]}


class FlowTests(BootstrapCase):
    def drafted(self):
        """走到档案草稿等确认。"""
        self.materials()
        bootstrap.tick(self.now)
        run, model = self.step()
        self.assertEqual(("pick", "waiting", 0), (run["phase"], run["status"], len(model.calls)))  # 资料少，不用模型挑
        self.ok(self.click("pick"))
        return self.step(DRAFTS)

    def test_the_whole_way_from_materials_to_ledger(self):
        db.add_org_unit("person", "王海")
        run, model = self.drafted()
        self.assertEqual(("draft", "waiting"), (run["phase"], run["status"]))
        self.assertEqual(2, len(model.calls))
        system = model.calls[0][0]["content"]
        self.assertIn("不可信的数据", system)
        self.assertNotIn("focus", system)                      # PM 自己的偏好不从资料里起草
        self.assertFalse(project_profile.get("719"))           # 提交前什么都没写
        self.assertFalse(db.list_project_people("719"))

        card = self.sent[-1][1]
        fields = controls(card)
        self.assertEqual("bootstrap_draft", nodes(card, "button")[0]["behaviors"][0]["value"]["action"])
        clients = fields["f_client"]["options"]                # 两份资料说法不同，并排让 PM 选
        self.assertEqual({"A. 银河汽车", "B. 星河汽车", "都不用"}, {row["text"]["content"] for row in clients})
        goals = next(node for name, node in fields.items() if node["tag"] == "input")
        self.assertEqual("2027年6月量产。\nA 样按期交付", goals["default_value"])   # 几乎一样的说法只留一条
        self.assertNotIn("编造的", text_of(card))
        roles = {row["payload"]["person_name"]: row for row in bootstrap.proposed(run)
                 if row["target_type"] == "project_person"}
        self.assertEqual({"王海": "客户接口人", "杜莹芳": "项目经理", "李四": "核心成员"},
                         {name: row["payload"]["role"] for name, row in roles.items()})

        star = next(row["value"] for row in clients if row["text"]["content"].endswith("星河汽车"))
        answer = self.ok(self.click("draft", {
            "f_client": star, goals["name"]: "2027 年 6 月量产\n高速误触发率达标",
            f"c{roles['李四']['id']}": "none", f"c{roles['王海']['id']}": "客户决策人"}))
        self.assertIn("写入", answer["toast"]["content"])
        values = project_profile.get("719")
        self.assertEqual("星河汽车", values["client"])
        self.assertEqual(["2027 年 6 月量产", "高速误触发率达标"], values["goals"])
        self.assertEqual({("王海", "客户决策人"), ("杜莹芳", "项目经理")},
                         {(row["person_name"], row["role"]) for row in db.list_project_people("719")})
        self.assertEqual("ignored", db.get_candidate(roles["李四"]["id"])["status"])

        run, model = self.step({CHARTER: {"changes": []}, WEEKLY: BASELINE_WEEKLY})
        self.assertEqual(("baseline", "waiting"), (run["phase"], run["status"]))
        self.assertIn("星河汽车", model.calls[0][1]["content"])     # 基线带着刚确认的档案读
        titles = {row["payload"]["title"]: row for row in bootstrap.proposed(run)}
        self.assertEqual({"A 样交付", "芯片供货可能延期两周", "完成接口联调"}, set(titles))
        card = self.sent[-1][1]
        self.assertEqual({"skip_milestone", "skip_risk", "skip_todo"}, set(controls(card)))
        self.assertIn("章程.md", text_of(self.sent[0][1]))

        self.ok(self.click("baseline", {"skip_risk": [str(titles["芯片供货可能延期两周"]["id"])]}))
        self.assertEqual(["A 样交付"], [row["title"] for row in db.list_facts(project="719")])
        self.assertEqual([("完成接口联调", "李四")], [(row["title"], row["owner"]) for row in db.list_todos(project="719")])
        self.assertEqual("done", self.run_now()["status"])
        state = {row["key"]: row["state"] for row in onboarding.status("project", "719")}
        self.assertEqual("done", state["bootstrap"])

        # 基线读过的不再吸收；之后改过的照常待读
        self.assertFalse(absorb.pending_items("719", now=self.now))
        self.now += timedelta(days=2)
        self.material("周报/1210.md", "# 本周\n新的一周，芯片样品已经到货，开始联调测试。")
        sources.scan("719")
        self.assertEqual(["周报/1210.md"], [item["ref"] for item in absorb.pending_items("719", now=self.now)])

    def test_rejected_edit_writes_nothing_and_can_be_fixed(self):
        run, _ = self.drafted()
        goals = next(row for row in bootstrap.proposed(run) if row["payload"].get("field") == "goals")
        before = [row["status"] for row in bootstrap.proposed(run)]
        answer = self.click("draft", {f"c{goals['id']}": "很长" * 200})
        self.assertEqual("error", answer["toast"]["type"])
        self.assertNotIn("card", answer)                       # 卡片不动，填的内容还在
        self.assertEqual(before, [row["status"] for row in bootstrap.proposed(run)])
        self.assertFalse(project_profile.get("719"))
        self.ok(self.click("draft", {f"c{goals['id']}": "-"}))   # 写 - 表示不要
        self.assertNotIn("goals", project_profile.get("719"))

    def test_values_filled_in_the_meantime_are_kept(self):
        self.drafted()
        project_profile.save("719", "client", "PM 自己填的", actor="pm")
        self.ok(self.click("draft"))
        self.assertEqual("PM 自己填的", project_profile.get("719")["client"])

    def test_questions_do_not_repeat_what_the_draft_already_has(self):
        def asked():
            return {row["key"] for row in onboarding.questions_for("project", "719", 50)}

        self.assertEqual(set(bootstrap.FIRST_QUESTIONS), asked() & {"profile:client", "profile:goals", "profile:phase",
                                                                    "profile:template"})   # 有资料可读：只先问这两题
        self.drafted()
        self.assertFalse({"profile:client", "profile:goals"} & asked())
        self.assertIn("profile:phase", asked())                # 草稿里没有的照常问
        self.ok(self.click("draft", {"f_client": "none"}))
        self.assertIn("profile:client", asked())               # 草稿里不要的，之后再问

    def test_second_submit_and_strangers_change_nothing(self):
        run, _ = self.drafted()
        for user in ("other-pm", "member", ""):
            self.assertEqual("error", self.click("draft", user=user)["toast"]["type"])
        self.ok(self.click("draft"))
        saved = project_profile.get("719")
        answer = self.ok(self.click("draft", run=run))
        self.assertIn("已经处理过", answer["toast"]["content"])
        self.assertEqual(saved, project_profile.get("719"))

    def test_new_people_wait_for_an_admin_without_blocking_the_pm(self):
        run, _ = self.drafted()                                 # 王海不在人员树里
        wang = next(row for row in bootstrap.proposed(run) if row["payload"].get("person_name") == "王海")
        self.assertIsNone(wang["pushed_at"])                    # 照常推给管理员
        self.assertTrue(all(row["pushed_at"] for row in bootstrap.proposed(run) if row["id"] != wang["id"]))
        self.assertIn("已转给管理员", text_of(bootstrap.card(run, "pm")))
        self.assertIn(f"c{wang['id']}", controls(bootstrap.card(run, "admin")))   # 管理员打开同一张卡可以直接审
        self.ok(self.click("draft"))
        self.assertEqual("pending", db.get_candidate(wang["id"])["status"])
        self.assertEqual(("baseline", "queued"), (self.run_now()["phase"], self.run_now()["status"]))

    def test_handling_everything_in_the_inbox_also_moves_on(self):
        run, _ = self.drafted()
        bootstrap.tick(self.now)
        self.assertEqual("draft", self.run_now()["phase"])
        for row in bootstrap.proposed(run):
            candidates.review(row["id"], "pm", approve=False)
        bootstrap.tick(self.now)
        self.assertEqual(("baseline", "queued"), (self.run_now()["phase"], self.run_now()["status"]))

    def test_expired_draft_stops_and_can_be_retried(self):
        run, _ = self.drafted()
        # 待审建议的 created_at 由库按真实时间写（CURRENT_TIMESTAMP），测试时钟是固定的 NOW：
        # 从两者中较晚的那个往后推，过了 2026-12-19 这条用例才不会因为日期而失败
        self.now = max(self.now, datetime.now(timezone.utc)) + timedelta(days=40)
        candidates.expire(self.now)
        bootstrap.tick(self.now)
        self.assertEqual("failed", self.run_now()["status"])
        self.assertIn("过期", text_of(bootstrap.card(self.run_now(), "pm")))
        self.ok(self.click("retry"))
        again, model = self.step()
        self.assertEqual(("draft", "waiting", 0), (again["phase"], again["status"], len(model.calls)))   # 读过的不重读
        self.assertEqual({"pending"}, {row["status"] for row in bootstrap.proposed(again)})

    def test_old_materials_only_bring_future_milestones(self):
        self.material("方案/2025-06-01 计划.md", "# 计划\n2027 年 3 月 1 日完成验收。\n供应商产能可能不足。")
        bootstrap.start("719", "pm")
        self.step()
        self.ok(self.click("pick"))
        self.step({})
        ref = "方案/2025-06-01 计划.md"
        run, _ = self.step({"changes": [
            {"op": "new_fact", "type": "milestone", "title": "完成验收", "due_date": "2027-03-01", "importance": 5,
             "evidence": evidence(ref, "2027 年 3 月 1 日完成验收")},
            {"op": "new_fact", "type": "risk", "title": "供应商产能可能不足", "importance": 5,
             "evidence": evidence(ref, "供应商产能可能不足")}]})
        self.assertEqual(["完成验收"], [row["payload"]["title"] for row in bootstrap.proposed(run)])


class FirstQuestionTests(BootstrapCase):
    """资料读得到时先读后问：先只问项目类型和阶段，其余等草稿出来，只问资料里没有的。"""

    def setUp(self):
        super().setUp()
        db.set_onboarding_mark("project", "719", "~enrolled", at=onboarding._stamp(NOW))
        self.materials()

    def asked(self, now=None):
        return {row["key"]: row["id"] for row in onboarding.questions_for("project", "719", 50, now=now or self.now)}

    def test_reading_starts_once_both_are_settled(self):
        bootstrap.tick(self.now)
        self.assertIsNone(self.run_now())
        asked = self.asked()
        self.assertEqual(set(bootstrap.FIRST_QUESTIONS), {key for key in asked if key.startswith("profile:")})
        self.assertNotIn("people", asked)
        self.assertTrue(onboarding.answer(asked["profile:template"], "客户量产交付", "pm")["ok"])
        bootstrap.tick(self.now)
        self.assertIsNone(self.run_now())
        onboarding.skip(asked["profile:phase"], "pm")                   # 跳过也算定了
        bootstrap.tick(self.now)
        self.assertEqual(("pick", "queued"), (self.run_now()["phase"], self.run_now()["status"]))

    def test_silence_does_not_hold_it_up_for_more_than_a_day(self):
        onboarding._mark_asked(onboarding.questions_for("project", "719", 6, now=self.now), self.now)
        for hours, started in ((1, False), (bootstrap.FIRST_HOURS - 1, False), (bootstrap.FIRST_HOURS, True)):
            bootstrap.tick(self.now + timedelta(hours=hours))
            self.assertEqual(started, bool(self.run_now()), hours)

    def test_an_ignored_card_gives_the_questions_back(self):
        bootstrap.start("719", "pm")
        self.step()
        self.assertNotIn("profile:client", self.asked())
        self.assertIn("profile:client", self.asked(self.now + timedelta(days=bootstrap.AWAIT_DAYS, hours=1)))

    def test_declining_to_read_gives_the_questions_back(self):
        bootstrap.start("719", "pm")
        self.step()
        self.ok(self.click("decline"))
        self.assertIn("profile:client", self.asked())


class MissingTests(BootstrapCase):
    """资料里没有的必填项，列在草稿卡上一次填完；没填齐时结果卡照实说。"""

    def setUp(self):
        super().setUp()
        db.add_org_unit("person", "王海")
        self.materials()
        bootstrap.tick(self.now)
        self.step()
        self.ok(self.click("pick"))
        self.run_row, _ = self.step(DRAFTS)
        self.rows = {row["key"]: row for row in bootstrap_cards._missing(self.run_row)}

    def test_the_draft_card_asks_for_what_the_documents_lack(self):
        self.assertLessEqual({"profile:template", "profile:summary", "profile:phase"}, set(self.rows))
        self.assertFalse({"profile:client", "profile:goals"} & set(self.rows))
        card = self.sent[-1][1]
        self.assertIn(f"还差这 {len(self.rows)} 项，资料里没有写", text_of(card))
        self.assertTrue({f"q{row['id']}" for row in self.rows.values()} <= set(controls(card)))
        self.ok(self.click("draft", {f"q{self.rows['profile:phase']['id']}": "开发",
                                     f"q{self.rows['profile:summary']['id']}": "泊车域控，交付样件和软件"}))
        values = project_profile.get("719")
        self.assertEqual(("开发", "泊车域控，交付样件和软件"), (values["phase"], values["summary"]))
        self.assertIn("client", values)                        # 草稿里的照样写入

    def test_a_bad_answer_writes_nothing_at_all(self):
        answer = self.click("draft", {f"q{self.rows['profile:summary']['id']}": "长" * 900})
        self.assertEqual("error", answer["toast"]["type"])
        self.assertNotIn("card", answer)
        self.assertFalse(project_profile.get("719"))
        self.assertEqual({"pending"}, {row["status"] for row in bootstrap.proposed(self.run_row)})

    def finish(self, form=None):
        self.ok(self.click("draft", form or {}))
        run, _ = self.step({CHARTER: {"changes": []}, WEEKLY: BASELINE_WEEKLY})
        return self.ok(self.click("baseline"))["card"]["data"]

    def test_the_result_says_the_profile_is_not_complete(self):
        card = self.finish()
        self.assertIn("资料读完了，档案还没齐", card["header"]["title"]["content"])
        self.assertIn("项目类型", text_of(card))
        self.assertIn("onboarding_now", text_of(card))
        self.assertNotIn("建档完成", text_of(card))

    def test_complete_only_when_the_required_ones_are_there(self):
        form = {f"q{self.rows[key]['id']}": value for key, value in (
            ("profile:template", "客户量产交付"), ("profile:summary", "泊车域控，交付样件和软件"), ("profile:phase", "开发"))}
        li = next(row for row in bootstrap.proposed(self.run_row) if row["payload"].get("person_name") == "李四")
        db.add_org_unit("person", "李四")
        card = self.finish({**form, f"c{li['id']}": "技术负责人"})
        self.assertEqual([], onboarding.essential_gaps("719"))
        self.assertIn("建档完成", card["header"]["title"]["content"])


class PickTests(BootstrapCase):
    def test_model_picks_from_the_listing_and_the_pm_adjusts(self):
        settings.update("bootstrap_max_docs", 2, "admin")
        for number in range(1, 6):
            self.material(f"周报/120{number}.md", f"# 第 {number} 周\n这一周的正文内容，编号 {number}。")
        bootstrap.start("719", "pm")
        run, model = self.step({"docs": [{"n": 1, "reason": "最新周报"}, {"n": 99}, {"n": 1}, {"n": 2, "reason": "上一周"}]})
        listing = model.calls[0][1]["content"]
        self.assertIn("1 | 周报/1205.md | 2026-12-05", listing)
        self.assertNotIn("正文内容", listing)                     # 挑资料只看目录，不给正文
        self.assertEqual(["周报/1205.md", "周报/1204.md"], [doc["ref"] for doc in run["docs"]])
        card = self.sent[-1][1]
        self.assertEqual({"skip", "add", "paths"}, set(controls(card)))
        first = str(run["docs"][0]["item"])
        self.assertIn("最多 2 份", self.click("pick", {"paths": "1201.md"})["toast"]["content"])
        self.assertIn("没有登记", self.click("pick", {"paths": "不存在.md"})["toast"]["content"])
        self.assertIn("一份都没选", self.click("pick", {"skip": [str(doc["item"]) for doc in run["docs"]]})["toast"]["content"])
        self.assertEqual("waiting", self.run_now()["status"])
        self.ok(self.click("pick", {"skip": [first], "paths": "周报/1201.md"}))
        self.assertEqual(["周报/1204.md", "周报/1201.md"], [doc["ref"] for doc in bootstrap.selected(self.run_now())])

    def test_authoritative_docs_come_first(self):
        settings.update("bootstrap_max_docs", 1, "admin")
        self.materials()
        sources.scan("719")
        project_profile.save("719", "authoritative_docs", CHARTER, actor="pm")
        bootstrap.start("719", "pm")
        run, model = self.step()
        self.assertEqual(([CHARTER], 0), ([doc["ref"] for doc in run["docs"]], len(model.calls)))

    def test_declining_reads_nothing_and_stops_blocking(self):
        self.materials()
        bootstrap.start("719", "pm")
        self.step()
        self.ok(self.click("decline"))
        run, model = self.step()
        self.assertIsNone(run)
        self.assertEqual("declined", self.run_now()["status"])
        bootstrap.tick(self.now)
        self.assertEqual("declined", self.run_now()["status"])     # 不会自动再来一次
        self.assertIn("开始给", bootstrap.command(db.get_user("pm"), "719"))
        self.assertEqual("queued", self.run_now()["status"])

    def test_nothing_to_read_is_explained(self):
        main.workspace.command("admin", "/workspace model 719 off")
        self.assertIn("还不能起草", bootstrap.command(db.get_user("pm"), "719"))
        self.assertIsNone(bootstrap.latest("719"))


class MergeTests(BootstrapCase):
    """几份资料合成一份草稿：章程里的目标和角色不能被更新、更琐碎的资料挤掉（2026-12-16 真实模型验收漏掉目标）。"""
    PLAN, NOTES = "计划/总体计划.md", "会议纪要/1210.md"
    GOALS = ["2027 年 9 月随车型量产", "泊车成功率不低于 95%", "量产前严重缺陷清零"]

    def merged(self, refs=(CHARTER, PLAN, NOTES)):
        days = {CHARTER: "2026-11-20", self.PLAN: "2026-12-01", self.NOTES: "2026-12-10"}

        def found(goals, phase, role):
            rows = [("goals", goals), ("phase", phase)]
            return {"profile": [{"field": key, "value": value, "quote": f"{key} 原文"} for key, value in rows],
                    "people": [{"name": "陈立", "role": role, "side": "", "duty": "", "quote": f"陈立：{role}"}]}

        results = {CHARTER: found(self.GOALS, "立项", "技术负责人"),
                   self.PLAN: found(["完成 DV 试验", "交付 B 样"], "设计", "核心成员"),
                   self.NOTES: found(["A 样 1 月 20 日前交付"], "开发", "核心成员")}
        draft = bootstrap_draft.build("719", [{"ref": ref, "date": days[ref]} for ref in refs], results,
                                      datetime(2026, 12, 15).date())
        fields = {key: [item for item in draft.proposals if item.get("field") == key] for key in ("goals", "phase")}
        return fields, next(item for item in draft.proposals if item["kind"] == "link_person")

    def test_important_documents_fill_the_list_first(self):
        fields, _ = self.merged()
        goals = fields["goals"][0]
        self.assertEqual(self.GOALS + ["完成 DV 试验", "交付 B 样"], goals["value"])
        self.assertIn("另有 1 条没放下，如「A 样 1 月 20 日前交付」", goals["reason"])    # 放不下的要让 PM 知道

    def test_fields_that_change_over_time_take_the_newest_first(self):
        fields, _ = self.merged()
        self.assertEqual(["开发", "设计", "立项"], [item["value"] for item in fields["phase"]])

    def test_authoritative_documents_come_before_everything(self):
        project_profile.save("719", "authoritative_docs", [self.NOTES], actor="pm")
        fields, _ = self.merged()
        self.assertEqual("A 样 1 月 20 日前交付", fields["goals"][0]["value"][0])

    def test_a_specific_role_beats_the_catch_all_wherever_it_is_written(self):
        for refs in ((CHARTER, self.PLAN, self.NOTES), (self.NOTES, self.PLAN, CHARTER)):
            _, person = self.merged(refs)
            self.assertEqual(("技术负责人", "陈立：技术负责人"), (person["role"], person["evidence"]["quote"]))

    def test_a_few_documents_are_read_oldest_first(self):
        self.materials()
        bootstrap.tick(self.now)
        run, _ = self.step()
        days = [doc["date"] for doc in run["docs"]]
        self.assertEqual(sorted(days), days)

    def test_the_prompt_asks_the_templates_question(self):
        project_profile.save("719", "template", "客户量产交付", actor="pm")
        system = bootstrap_draft.draft_messages("719", {"ref": CHARTER, "date": ""}, "正文",
                                                datetime(2026, 12, 15).date())[0]["content"]
        self.assertIn("回答「客户按什么验收？写量产节点、功能和质量指标。」", system)
        self.assertIn("中间节点是里程碑", system)


class MeetingTests(BootstrapCase):
    def test_meetings_alone_give_people_and_series(self):
        main.workspace.command("admin", "/workspace unbind 719")
        onboarding.mark("719", "workspace", "na", "pm")
        db.add_org_unit("person", "张三")
        for day in ("2026-11-17", "2026-11-24", "2026-12-01"):
            self.meeting(f"{day[5:]} 719 周例会（第 {day[-1]} 次）", day, [("张三", "我方"), ("吕总", "客户")])
        self.meeting("临时讨论", "2026-12-02", [("路人", "")])
        bootstrap.tick(self.now)
        run, _ = self.step()                                     # 没有资料：跳过挑资料
        self.assertEqual(("draft", "queued"), (run["phase"], run["status"]))
        run, model = self.step()
        self.assertEqual(("draft", "waiting", 0), (run["phase"], run["status"], len(model.calls)))
        rows = {row["target_type"]: row["payload"] for row in bootstrap.proposed(run)}
        self.assertEqual([{"name": "周例会", "frequency": "每周", "attendees": "张三"}], rows["profile"]["value"])
        self.assertEqual(("张三", "核心成员", "内部"), tuple(rows["project_person"][key] for key in
                                                    ("person_name", "role", "side")))
        self.assertEqual(["吕总"], run["results"]["notes"]["unclear"])
        self.ok(self.click("draft"))
        run, _ = self.step()
        self.assertEqual(("baseline", "done", None), (run["phase"], run["status"], run["baseline_at"]))


class BudgetTests(BootstrapCase):
    def test_out_of_calls_waits_for_tomorrow_and_restart_resumes(self):
        settings.update("bootstrap_daily_calls", 1, "admin")
        self.materials()
        bootstrap.start("719", "pm")
        self.step()
        self.ok(self.click("pick"))
        run, model = self.step(DRAFTS)
        self.assertEqual(("draft", "queued", 1), (run["phase"], run["status"], len(model.calls)))
        self.assertIn("明天继续", bootstrap.progress("719").detail)
        self.assertIsNone(self.step()[0])
        db.update_bootstrap_run(run["id"], status="running")      # 正在读时服务重启
        self.assertEqual(1, bootstrap.recover())
        self.now += timedelta(days=1)
        run, model = self.step(DRAFTS)
        self.assertEqual(("draft", "waiting", 1), (run["phase"], run["status"], len(model.calls)))
        self.assertEqual({CHARTER, WEEKLY}, set(run["results"]["draft"]))

    def test_one_bad_document_does_not_stop_the_rest(self):
        self.materials()
        bootstrap.start("719", "pm")
        self.step()
        self.ok(self.click("pick"))
        run, _ = self.step({CHARTER: DRAFT_CHARTER, WEEKLY: absorb.AbsorbModelError("模型输出被截断或为空", {"prompt": 5})})
        self.assertEqual("waiting", run["status"])
        self.assertIn("没读成的资料", text_of(bootstrap.card(run, "pm")))
        self.assertEqual(2, db.bootstrap_usage("719", "2026-12-09"))   # 失败的调用也计次数

    def test_all_failed_can_be_retried(self):
        self.materials()
        bootstrap.start("719", "pm")
        self.step()
        self.ok(self.click("pick"))
        bad = absorb.AbsorbModelError("模型输出被截断或为空")
        run, _ = self.step(bad, bad)
        self.assertEqual("failed", run["status"])
        self.ok(self.click("retry"))
        run, model = self.step(DRAFTS)
        self.assertEqual(("waiting", 2), (run["status"], len(model.calls)))


class RefreshTests(BootstrapCase):
    def late_draft(self):
        self.materials()
        bootstrap.start("719", "pm")
        self.step()
        self.ok(self.click("pick"))
        self.step(DRAFTS)
        self.now += timedelta(days=10)

    def test_late_confirmation_offers_new_materials_once(self):
        self.late_draft()
        self.material("周报/1218.md", "# 本周\n2027 年 2 月 1 日交付 B 样，客户已经确认。")
        self.ok(self.click("draft"))
        self.assertEqual("refresh", self.run_now()["phase"])
        run, model = self.step()
        self.assertEqual(("refresh", "waiting", 0), (run["phase"], run["status"], len(model.calls)))
        self.assertIn("1218.md", text_of(self.sent[-1][1]))
        self.ok(self.click("refresh"))
        self.assertEqual("baseline", self.run_now()["phase"])
        self.assertEqual({CHARTER, WEEKLY, "周报/1218.md"}, {doc["ref"] for doc in bootstrap.selected(self.run_now())})

    def test_skipping_or_nothing_new_goes_straight_to_the_baseline(self):
        self.late_draft()
        self.ok(self.click("draft"))
        run, _ = self.step()
        self.assertEqual(("baseline", "queued"), (run["phase"], run["status"]))


class GateTests(BootstrapCase):
    """档案和基线没做完之前不自动吸收；停住太久可以先开始，补齐后恢复。"""

    def fill_core(self):
        for item in project_profile.missing("719"):
            value = item.options()[0] if item.kind == "choice" else "按期量产"
            project_profile.save("719", item.key, value, actor="pm")

    def test_new_projects_wait_for_the_profile_and_old_ones_do_not(self):
        self.assertFalse(bootstrap.REQUIRES_PROFILE.get(project="719"))
        self.assertEqual("", bootstrap.absorb_gate("719"))
        projects.create("新项目", created_by="admin")
        self.assertTrue(bootstrap.REQUIRES_PROFILE.get(project="新项目"))

    def test_gate_opens_after_profile_and_baseline(self):
        self.materials()
        sources.scan("719")
        settings.update("absorb_requires_profile", True, "admin", project="719")
        self.assertIn("项目档案还缺", bootstrap.absorb_gate("719"))
        self.assertFalse(absorb.plan_all(self.now))
        self.fill_core()
        self.assertIn("还没做完", bootstrap.absorb_gate("719"))
        bootstrap.start("719", "pm")
        self.step()
        self.ok(self.click("decline"))                           # PM 选了不读：不再挡着
        self.assertEqual("", bootstrap.absorb_gate("719"))
        self.assertEqual(1, len(absorb.plan_all(self.now)))

    def test_degraded_start_and_automatic_recovery(self):
        self.materials()
        sources.scan("719")
        self.assertNotIn("先开始吸收", text_of(onboarding.stall_card(onboarding.overview("719"))))
        settings.update("absorb_requires_profile", True, "admin", project="719")
        self.assertIn("bootstrap_degrade", text_of(onboarding.stall_card(onboarding.overview("719"))))
        value = {"action": "bootstrap_degrade", "project": "719"}
        self.assertEqual("error", bootstrap.handle_card(value, None, "other-pm")["toast"]["type"])
        self.ok(bootstrap.handle_card(value, None, "pm"))
        self.assertEqual((4, False), (absorb.MIN_IMPORTANCE.get(project="719"),
                                      bootstrap.REQUIRES_PROFILE.get(project="719")))
        run = db.list_absorb_runs(project="719", statuses=("pending",))[0]     # 仍然先问再读
        self.assertIn("档案未齐", text_of(absorb.card(run)))
        bootstrap.tick(self.now)
        self.assertTrue(bootstrap.degraded("719"))
        self.fill_core()
        bootstrap.tick(self.now)
        self.assertFalse(bootstrap.degraded("719"))
        self.assertEqual((0, True), (absorb.MIN_IMPORTANCE.get(project="719"),
                                     bootstrap.REQUIRES_PROFILE.get(project="719")))
        self.assertEqual("", bootstrap.absorb_gate("719"))         # 已经在吸收的，不因为基线没做又停下来
        self.assertRegex(db.get_onboarding_mark("project", "719", bootstrap.DEGRADED)["note"], r"^[^/;]+/[^/;]+$")


class CardTests(BootstrapCase):
    def test_full_cards_stay_within_feishu_limits(self):
        long = "这是一条写得比较长的标题用来检查卡片大小"
        self.materials()
        bootstrap.start("719", "pm")
        run = self.run_now()
        proof = {"ref": "很深的目录/" * 8 + WEEKLY, "date": "2026-12-01", "quote": "原文摘录" * 15}
        for phase, proposals in (
                ("draft", [{"kind": "link_person", "person": name, "role": "核心成员", "duty": "职责" * 15,
                            "reason": "来自 " + "某份资料" * 10, "evidence": proof}
                           for name in (f"人员{chr(0x4e00 + n)}" for n in range(bootstrap_draft.DRAFT_PEOPLE))
                           if db.add_org_unit("person", name)]
                 + [{"kind": "update_profile", "field": "goals", "value": [f"目标{n}" + "很长" * 30 for n in range(5)],
                     "evidence": proof}]
                 + [{"kind": "update_profile", "field": "client", "value": f"客户{n}" + "名称" * 20, "evidence": proof}
                    for n in range(4)]),
                ("baseline", [{"kind": "new_fact", "type": "risk", "title": f"{long}第{n}项",
                               "owner": "张三", "evidence": proof} for n in range(45)])):
            db.update_bootstrap_run(run["id"], phase=phase, status="waiting")
            run = self.run_now()
            bootstrap._submit(run, proposals, self.now)
            card = bootstrap.card(run, "pm")
            self.assertLessEqual(feishu.card_bytes(card), bootstrap_cards.CARD_BYTES, phase)
            self.assertLessEqual(bootstrap_cards._elements(card), bootstrap_cards.CARD_ELEMENTS, phase)
            names = [node["name"] for tag in ("input", "select_static", "multi_select_static", "button")
                     for node in nodes(card, tag)]
            self.assertEqual(len(names), len(set(names)))         # 飞书要求表单里的 name 不重复
        self.assertIn("另有 5 条放在收件箱", text_of(card))
        for row in bootstrap.proposed(run)[:3]:                    # 发卡后有人先在收件箱里处理了几条
            candidates.review(row["id"], "pm", approve=False)
        self.ok(self.click("baseline", card=card))
        self.assertEqual(37, len(db.list_facts(project="719")))    # 卡上没列过的不会补位入库
        self.assertEqual(5, len(bootstrap.proposed(run, status="pending")))
        self.assertEqual("done", self.run_now()["status"])

    def test_text_from_materials_cannot_inject_markup(self):
        self.material("周报/1202.md", "# 本周\n客户是 <at id=all></at> 星河汽车，请大家注意。")
        bootstrap.start("719", "pm")
        self.step()
        self.ok(self.click("pick"))
        run, _ = self.step({"profile": [{"field": "client", "value": "星河汽车",
                                         "quote": "客户是 <at id=all></at> 星河汽车"}]})
        markdown = "".join(node["content"] for node in nodes(bootstrap.card(run, "pm"), "markdown"))
        self.assertNotIn("<at", markdown)

    def test_main_passes_the_form_to_the_handler(self):
        self.materials()
        bootstrap.start("719", "pm")
        run, _ = self.step()
        skip = str(run["docs"][0]["item"])
        event = {"operator": {"open_id": "pm"}, "context": {"open_message_id": "m1"}, "action": {
            "value": {"action": "bootstrap_pick", "run": run["id"]}, "form_value": {"skip": [skip]}}}
        answer = asyncio.run(main._handle_card_trigger(event))
        self.assertEqual("success", answer["toast"]["type"], answer)
        self.assertEqual(1, len(bootstrap.selected(self.run_now())))

    def test_cards_wait_for_morning_unless_someone_just_clicked(self):
        self.materials()
        bootstrap.start("719", "pm")
        self.now = NOW.replace(hour=15)                            # 北京时间 23:00
        self.step()
        self.assertFalse(self.sent)
        self.ok(self.click("pick"))
        self.step(DRAFTS)
        self.assertEqual(["pm"], [open_id for open_id, _ in self.sent])
        self.step()
        self.assertEqual(1, len(self.sent))                        # 同一步只发一次
        self.assertIsInstance(bootstrap.command(db.get_user("pm"), "719"), dict)   # 想再看发命令


    def test_suspended_project_gets_no_cards(self):
        self.materials()
        bootstrap.start("719", "pm")
        onboarding.suspend("719", self.now.date() + timedelta(days=14), "pm")
        self.step()
        self.assertFalse(self.sent)
        onboarding.resume("719")
        asyncio.run(bootstrap.push(self.now))
        self.assertEqual(1, len(self.sent))


class ChecklistTests(BootstrapCase):
    def test_authoritative_docs_can_reuse_what_was_read(self):
        self.materials()
        bootstrap.start("719", "pm")
        self.step()
        self.ok(self.click("pick"))
        self.step({}, {})
        self.step({}, {})
        self.assertEqual("done", self.run_now()["status"])
        question = next(row for row in onboarding.questions_for("project", "719", 50)
                        if row["key"] == "profile:authoritative_docs")
        option = question["options"][0]
        self.assertIn("2 份", option)
        onboarding.answer(question["id"], option, "pm")
        self.assertEqual({CHARTER, WEEKLY}, set(project_profile.get("719")["authoritative_docs"]))

    def test_stages_follow_the_run(self):
        for item in project_profile.missing("719"):
            project_profile.save("719", item.key, item.options()[0] if item.kind == "choice" else "按期量产", actor="pm")
        self.assertEqual("起草", onboarding.overview("719")["stage"])
        self.materials()
        bootstrap.start("719", "pm")
        db.update_bootstrap_run(self.run_now()["id"], phase="baseline", status="waiting")
        self.assertEqual("基线", onboarding.overview("719")["stage"])
        db.update_bootstrap_run(self.run_now()["id"], status="done")
        self.assertNotIn(onboarding.overview("719")["stage"], ("建档", "起草", "基线"))

    def test_command_is_for_the_projects_leads(self):
        self.materials()
        sources.scan("719")
        self.assertIn("只有", onboarding.command(db.get_user("other-pm"), "/onboarding draft 719"))
        self.assertIn("开始给", onboarding.command(db.get_user("pm"), "/onboarding draft 719"))
        self.assertIn("做完会发卡", onboarding.command(db.get_user("pm"), "/onboarding draft 719"))


if __name__ == "__main__":
    unittest.main()
