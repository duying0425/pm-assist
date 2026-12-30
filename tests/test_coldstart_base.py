"""冷启动 P5a 平台底座：项目级设置、项目档案、项目干系人、projects.create 收口、档案注入和后台项目页。"""
import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support import ai_client, main, reply, setup_world, web_admin
import absorb
import access
import agent
import candidates
import wording
import db
import ledger
import people
import project_profile
import projects
import settings
import stakeholders


class ProjectSettingTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_project_value_overrides_global_and_falls_back(self):
        mode = settings.lookup("absorb_mode")
        self.assertTrue(mode.per_project)
        self.assertEqual("confirm", mode.get(project="719"))
        settings.update("absorb_mode", "off", actor="admin")
        settings.update("absorb_mode", "auto", actor="pm", project="719")
        self.assertEqual(("auto", "off", "off"), (mode.get(project="719"), mode.get(project="other"), mode.get()))
        # A broken project value falls back to the global value, not the default.
        db.set_project_setting("other", "absorb_mode", "什么")
        self.assertEqual("off", mode.get(project="other"))
        settings.reset("absorb_mode", actor="pm", project="719")
        self.assertEqual("off", mode.get(project="719"))

    def test_only_per_project_settings_take_a_project(self):
        with self.assertRaises(settings.SettingError):
            settings.update("ai_model", "x", actor="pm", project="719")
        with self.assertRaises(settings.SettingError):
            settings.update("absorb_mode", "bad", actor="pm", project="719")
        settings.update("ai_model", "global-model", actor="admin")
        db.set_project_setting("719", "ai_model", "ignored")  # a stray row never overrides a global-only setting
        self.assertEqual("global-model", settings.lookup("ai_model").get(project="719"))
        listed = settings.describe(project="719")
        self.assertTrue(listed and all(item["per_project"] for item in listed))
        self.assertIn("absorb_mode", {item["key"] for item in listed})

    def test_describe_and_history_by_project(self):
        settings.update("absorb_mode", "auto", actor="pm", project="719")
        item = settings.describe("absorb_mode", project="719")
        self.assertEqual((True, "auto", "confirm"), (item["overridden"], item["value"], item["inherited"]))
        self.assertEqual("杜莹芳", item["changed_by"])
        overall = settings.describe("absorb_mode")
        self.assertFalse(overall["overridden"])  # the global value is untouched
        self.assertEqual([{"project": "719", "value_label": "每天自动提取"}], overall["project_overrides"])
        history = settings.history(project="719")
        self.assertEqual([("719", "沿用全局", "每天自动提取")], [(r["project"], r["old"], r["new"]) for r in history])
        self.assertEqual([], settings.history(project=""))
        self.assertEqual(1, len(settings.history()))

    def test_absorb_plan_reads_each_projects_mode(self):
        settings.update("absorb_mode", "off", actor="admin")
        settings.update("absorb_mode", "confirm", actor="pm", project="719")
        with patch.object(absorb.workspace, "bindings", return_value={self.pid: {}, self.other_pid: {}}), \
                patch.object(absorb, "unreadable", return_value=None), \
                patch.object(absorb, "request", return_value={"id": 1}) as request:
            absorb.plan_all()
        self.assertEqual(["719"], [call.args[0] for call in request.call_args_list])
        self.assertIn("每天发确认卡", "\n".join(absorb.status_lines("719")))


class ProfileTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_fields_parse_by_kind(self):
        phase = project_profile.lookup("阶段")
        self.assertEqual("phase", phase.key)
        with self.assertRaises(project_profile.ProfileError):
            phase.parse("差不多完了")
        goals = project_profile.lookup("goals")
        self.assertEqual(["按期交付", "零重大缺陷"], goals.parse("按期交付；零重大缺陷\n按期交付"))
        with self.assertRaises(project_profile.ProfileError):
            goals.parse("1；2；3；4；5；6")
        with self.assertRaises(project_profile.ProfileError):
            project_profile.lookup("glossary").parse("ADAS")
        meetings = project_profile.lookup("例会")
        self.assertEqual([{"name": "周例会", "frequency": "每周一", "attendees": "张三、李四"},
                          {"name": "客户双周会", "frequency": "", "attendees": ""}],
                         meetings.parse("周例会 | 每周一 | 张三、李四\n客户双周会"))
        with self.assertRaises(project_profile.ProfileError):
            project_profile.lookup("权威资料").parse("../secret.md")
        with self.assertRaises(project_profile.ProfileError):
            project_profile.lookup("summary").parse("长" * 121)
        with self.assertRaises(project_profile.ProfileError):
            project_profile.lookup("不存在的栏目")
        with self.assertRaises(ValueError):
            project_profile.define("bad", label="坏", kind="lines", limit=0)

    def test_save_update_clear_and_history(self):
        self.assertTrue(project_profile.save("719", "phase", "开发", actor="pm"))
        self.assertFalse(project_profile.save("719", "阶段", "开发", actor="pm"))
        changed = project_profile.update("719", {"phase": "联调测试", "client": "某车企", "goals": ""}, actor="admin")
        self.assertEqual(["当前阶段", "客户或甲方"], changed)
        self.assertEqual({"phase": "联调测试", "client": "某车企"}, project_profile.get("719"))
        with self.assertRaises(project_profile.ProfileError):  # nothing is written when one field fails
            project_profile.update("719", {"client": "另一家", "phase": "坏"}, actor="admin")
        self.assertEqual("某车企", project_profile.get("719")["client"])
        self.assertTrue(project_profile.clear("719", "client", actor="admin"))
        history = project_profile.history("719")
        self.assertEqual(["客户或甲方", "客户或甲方", "当前阶段", "当前阶段"], [r["label"] for r in history])
        self.assertEqual(("某车企", "—", "管理员"), (history[0]["old"], history[0]["new"], history[0]["actor"]))
        self.assertEqual(["summary", "client", "goals"], [f.key for f in project_profile.missing("719")])
        self.assertEqual({}, project_profile.get("other"))

    def test_for_consumer_filters_by_viewer_and_stays_empty_without_a_profile(self):
        self.assertEqual("", project_profile.for_consumer("719", "agent", "pm"))  # existing projects: no change
        project_profile.save("719", "phase", "开发")
        project_profile.save("719", "focus", "接口变更；交付节奏")
        pm = project_profile.for_consumer("719", "agent", "pm")
        member = project_profile.for_consumer("719", "agent", "member")
        self.assertIn("当前阶段：开发", pm)
        self.assertIn("PM 关注点", pm)
        self.assertIn("未填：一句话定位与交付、客户或甲方、目标与验收标准", pm)
        self.assertNotIn("PM 关注点", member)
        self.assertNotIn("未填", member)
        self.assertEqual("", project_profile.for_consumer("719", "agent", None))
        settings.update("profile_inject", "0", actor="pm", project="719")
        self.assertEqual("", project_profile.for_consumer("719", "agent", "pm"))

    def test_long_profile_is_clipped_to_the_budget(self):
        settings.update("profile_prompt_chars", "300", actor="admin")
        project_profile.save("719", "layout", "目录说明" * 70)
        project_profile.save("719", "summary", "定位" * 50)
        text = project_profile.for_consumer("719", "absorb", "pm")
        self.assertLessEqual(len(text), 300 + 40)
        self.assertIn("节选", text)

    def test_viewer_is_decided_in_access(self):
        users = {key: db.get_user(key) for key in ("admin", "pm", "other-pm", "member")}
        self.assertEqual("pm", access.profile_viewer(users["pm"], "719"))
        self.assertEqual("member", access.profile_viewer(users["pm"], "719", "group"))
        self.assertEqual("member", access.profile_viewer(users["member"], "719"))
        self.assertIsNone(access.profile_viewer(users["other-pm"], "719"))
        self.assertEqual("pm", access.profile_viewer(users["admin"], "719"))
        self.assertIsNone(access.profile_viewer(users["pm"], access.UNBOUND_PROJECT))
        self.assertTrue(access.can_manage_project(users["pm"], "719"))
        self.assertFalse(access.can_manage_project(users["member"], "719"))
        self.assertFalse(access.can_manage_project(users["admin"], access.UNBOUND_PROJECT))

    def test_profile_command(self):
        pm, member, other = db.get_user("pm"), db.get_user("member"), db.get_user("other-pm")
        self.assertIn("已更新「719」档案的「当前阶段」：开发", project_profile.command(pm, "/profile set 719 阶段 开发"))
        self.assertIn("目标与验收标准」：按期交付；零缺陷",
                      project_profile.command(pm, "/profile set 719 目标 按期交付；零缺陷"))
        self.assertIn("可选", project_profile.command(pm, "/profile set 719 阶段 快完了"))
        self.assertIn("只有「719」的 PM", project_profile.command(member, "/profile set 719 阶段 验收"))
        self.assertIn("只有「719」的 PM", project_profile.command(other, "/profile set 719 阶段 验收"))
        self.assertIn("私聊", project_profile.command(pm, "/profile set 719 阶段 验收", "group"))
        shown = project_profile.command(pm, "/profile")
        self.assertIn("**当前阶段**：开发", shown)
        self.assertIn("必填未填：一句话定位与交付、客户或甲方", shown)
        self.assertIn("当前阶段", project_profile.command(member, "/profile"))
        self.assertIn("没有这个项目的权限", project_profile.command(other, "/profile 719"))
        self.assertIn("已清空", project_profile.command(pm, "/profile clear 719 阶段"))


class LedgerTargetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        setup_world(self)
        self.zhang = db.add_org_unit("person", "张三", attributes={"aliases": ["老张"]})

    def test_update_profile_proposal_queues_and_applies(self):
        change = ledger.from_proposal({"kind": "update_profile", "field": "阶段", "value": "开发"}, "719")
        self.assertEqual(("profile", "set"), (change.target_type, change.op))
        self.assertEqual("项目档案 · 当前阶段", change.payload["headline"])
        card = candidates.submit("chat", "719", "pm", [
            {"kind": "update_profile", "field": "goals", "value": ["按期交付", "零缺陷"]},
            {"kind": "update_profile", "field": "phase", "value": "开发"}])
        self.assertIn("🗂 项目档案与干系人", str(card))
        pending = db.list_candidates(projects=["719"])
        results = [candidates.review(c["id"], "pm", approve=True) for c in pending]
        self.assertTrue(all(r["ok"] for r in results), results)
        self.assertEqual({"phase": "开发", "goals": ["按期交付", "零缺陷"]}, project_profile.get("719"))
        with self.assertRaises(ValueError) as same:
            ledger.from_proposal({"kind": "update_profile", "field": "phase", "value": "开发"}, "719")
        self.assertIn("已是这个值", str(same.exception))
        approved = db.get_candidate(pending[0]["id"])
        self.assertIn("已入库：项目档案「", wording.candidate_row_text(approved))

    def test_link_person_by_name_alias_or_number(self):
        for ref in ("张三", "老张", f"P{self.zhang}"):
            payload = ledger.from_proposal({"kind": "link_person", "person": ref, "role": "客户接口人",
                                            "side": "客户", "duty": "需求确认"}, "719").payload
            self.assertEqual((self.zhang, "张三"), (payload["person_id"], payload["person_name"]))
            self.assertFalse(access.needs_admin("project_person", payload))
        with self.assertRaises(ValueError) as role:
            ledger.from_proposal({"kind": "link_person", "person": "张三", "role": "大老板"}, "719")
        self.assertIn("role 可选", str(role.exception))
        self.assertIn("没有「大老板」这个角色", str(role.exception))
        with self.assertRaises(ValueError) as side:
            ledger.from_proposal({"kind": "link_person", "person": "张三", "role": "顾问", "side": "承包方"}, "719")
        for said in (str(role.exception), str(side.exception)):
            self.assertIn("选最接近的，原来的说法写进 duty", said)
        with self.assertRaises(ValueError) as unknown:
            ledger.from_proposal({"kind": "link_person", "person": "赵六", "role": "顾问"}, "719")
        self.assertIn("new_person", str(unknown.exception))
        db.add_org_unit("person", "张三")
        with self.assertRaises(ValueError) as twins:
            ledger.from_proposal({"kind": "link_person", "person": "张三", "role": "顾问"}, "719")
        self.assertIn("P 编号", str(twins.exception))

    def test_pm_approves_link_and_repeat_is_refused(self):
        candidates.submit("chat", "719", "pm", [{"kind": "link_person", "person": "张三", "role": "客户接口人",
                                                 "side": "客户", "influence": "高"}])
        [candidate] = db.list_candidates(projects=["719"])
        self.assertTrue(access.can_review(db.get_user("pm"), "719", "project_person", candidate["payload"]))
        self.assertTrue(candidates.review(candidate["id"], "pm", approve=True)["ok"])
        [row] = stakeholders.listing("719", "pm")
        self.assertEqual(("张三", "客户接口人", "客户", "高"), (row["name"], row["role"], row["side"], row["influence"]))
        self.assertNotIn("influence", stakeholders.listing("719", "member")[0])
        with self.assertRaises(ValueError):
            ledger.from_proposal({"kind": "link_person", "person": "张三", "role": "客户接口人", "side": "客户",
                                  "influence": "高"}, "719")
        update = ledger.from_proposal({"kind": "link_person", "person": "张三", "role": "客户接口人", "side": "客户",
                                       "duty": "需求和验收"}, "719").payload
        self.assertIn("已登记", update["detail"])

    def test_new_person_goes_to_admins_and_is_created_with_the_link(self):
        candidates.submit("chat", "719", "pm", [{"kind": "link_person", "person": "赵六", "role": "顾问",
                                                 "new_person": {"name": "赵六", "title": "架构师"}}])
        [candidate] = db.list_candidates(projects=["719"])
        self.assertTrue(access.needs_admin(candidate["target_type"], candidate["payload"]))
        self.assertEqual(["admin"], [u["open_id"] for u in access.reviewers("719", "project_person",
                                                                            candidate["payload"])])
        self.assertFalse(candidates.review(candidate["id"], "pm", approve=True)["ok"])
        self.assertIn(candidate["id"], [c["id"] for c in candidates.reviewable(db.get_user("admin"))])
        self.assertTrue(candidates.review(candidate["id"], "admin", approve=True)["ok"])
        node = people.find_node(people.Org(), "赵六", "person")
        self.assertEqual("架构师", db.org_attributes(node)["role"])
        self.assertEqual(["顾问"], [row["role"] for row in stakeholders.listing("719", "pm")])

    def test_registered_user_without_a_directory_entry_is_linked_without_admin(self):
        payload = ledger.from_proposal({"kind": "link_person", "person": "李四", "role": "核心成员"}, "719").payload
        self.assertEqual("member", payload["open_id"])
        self.assertFalse(access.needs_admin("project_person", payload))
        with db.transaction(write=True) as conn:
            ledger.apply(ledger.Change("project_person", "link", payload), project="719", actor="pm", conn=conn)
        [row] = stakeholders.listing("719", "pm")
        self.assertEqual("李四", row["name"])
        self.assertEqual("member", db.get_org_unit(row["person_id"])["feishu_id"])

    def test_people_lookup_carries_project_roles(self):
        stakeholders.link("719", self.zhang, {"role": "客户决策人", "side": "客户", "influence": "高"})
        stakeholders.link("other", self.zhang, {"role": "顾问"})
        found = people.lookup(db.get_user("pm"), name="张三")["people"][0]
        self.assertEqual(f"P{self.zhang}", found["id"])
        self.assertEqual([{"project": "719", "role": "客户决策人", "side": "客户", "duty": "", "influence": "高"}],
                         found["project_roles"])
        group = people.lookup(db.get_user("pm"), name="张三", chat_type="group")["people"][0]
        self.assertNotIn("influence", group["project_roles"][0])
        member = people.lookup(db.get_user("member"), name="张三")["people"][0]
        self.assertNotIn("influence", member["project_roles"][0])


class ProjectCreationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        setup_world(self)
        self.created = []
        hook = projects.on_created(lambda record: self.created.append(record["name"]))
        self.addCleanup(projects._HOOKS.remove, hook)
        self.enterContext(patch.object(main, "ADMIN_OPEN_IDS", {"admin"}))
        self.enterContext(patch.object(main.feishu, "send_reply_to_user", AsyncMock()))
        self.enterContext(patch.object(main.feishu, "send_card_to_user", AsyncMock()))

    def test_create_checks_names_and_survives_a_failing_hook(self):
        def broken(record):
            raise RuntimeError("boom")
        projects.on_created(broken)
        self.addCleanup(projects._HOOKS.remove, broken)
        self.assertTrue(projects.create("新项目", description="说明", created_by="admin"))
        self.assertEqual(["新项目"], self.created)
        for name in ("", access.UNBOUND_PROJECT, "新项目", "长" * 41):
            with self.assertRaises(projects.ProjectError):
                projects.create(name)

    async def test_every_entry_point_goes_through_create(self):
        self.assertIn("已创建项目", main._handle_admin_project(["add", "甲", "|", "说明"], "admin"))
        self.assertIn("已存在", main._handle_admin_project(["add", "甲"], "admin"))
        db.update_user("admin", project="719")
        self.assertIn("新建：乙", await main._handle_join("/join 乙", "admin", db.get_user("admin")))
        click = {"operator": {"open_id": "admin"}, "action": {"value": {
            "action": "approve_project", "open_id": "pm", "name": "杜莹芳", "proj_name": "丙"}}}
        await main._handle_card_trigger(click)
        app = FastAPI()
        app.include_router(web_admin.router)
        client = self.enterContext(TestClient(app))
        client.cookies.set("pm_session", web_admin._make_session(
            {"open_id": "admin", "name": "admin", "role": "super_admin", "exp": time.time() + 60}))
        self.assertIn("id", client.post("/admin/api/projects", json={"name": "丁"}).json())
        self.assertIn("已存在", client.post("/admin/api/projects", json={"name": "丁"}).json()["error"])
        self.assertEqual(["甲", "乙", "丙", "丁"], self.created)
        self.assertEqual("说明", db.get_project_by_name("甲")["description"])


class AgentProfileTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        self.zhang = db.add_org_unit("person", "张三")
        stakeholders.link("719", self.zhang, {"role": "客户接口人", "side": "客户", "influence": "高"})
        project_profile.save("719", "phase", "联调测试")
        project_profile.save("719", "focus", "接口变更")
        self.enterContext(patch.object(main.feishu, "send_card_return_id", AsyncMock(return_value="msg")))
        self.enterContext(patch.object(main.feishu, "update_message_card", AsyncMock(return_value=True)))
        self.enterContext(patch.object(main.feishu, "send_reply", AsyncMock()))

    def system_prompt(self, who="pm", chat="chat", chat_type="p2p"):
        user = db.get_user(who)
        project = main._resolve_project(chat, user, chat_type)
        question = db.add_message(chat, "user", "现在什么阶段", project=project or "")
        api = AsyncMock(side_effect=[reply("联调测试阶段。")])
        with patch.object(ai_client._client.chat.completions, "create", api), \
                patch.object(ai_client, "compact_history", AsyncMock()):
            asyncio.run(main._agent_turn(chat, chat_type, user, project, "现在什么阶段", question))
        return api.await_args_list[0].kwargs["messages"][0]["content"]

    def test_pm_member_and_group_see_their_slice(self):
        pm = self.system_prompt()
        self.assertIn("## 项目档案（719", pm)
        self.assertIn("当前阶段：联调测试", pm)
        self.assertIn("张三（客户·客户接口人）：影响力高", pm)
        self.assertIn("PM 关注点", pm)
        member = self.system_prompt("member", chat="m")
        self.assertIn("当前阶段：联调测试", member)
        self.assertNotIn("影响力", member)
        self.assertNotIn("PM 关注点", member)
        db.set_chat_binding("g", "719")
        group = self.system_prompt("pm", chat="g", chat_type="group")
        self.assertIn("当前阶段：联调测试", group)
        self.assertNotIn("影响力", group)

    def test_projects_without_a_profile_get_no_section(self):
        db.update_user("pm", project="other")
        db.add_user_project("pm", "719")
        self.assertNotIn("## 项目档案", self.system_prompt())

    def test_build_system_places_profile_after_dept_assumptions(self):
        ctx = agent.Ctx(user=db.get_user("pm"), role="pm", chat_id="c", chat_type="p2p")
        text = agent.build_system(ctx, role_text="角色", sender_info="", assumptions={"dept_assumptions": "背景"},
                                  overview="概况", projects=["719"], profile="- 当前阶段：开发")
        self.assertLess(text.index("## 部门预设"), text.index("## 项目档案"))
        self.assertLess(text.index("## 项目档案"), text.index("## 台账概况"))


class UnitTests(unittest.TestCase):
    """参与单位由关联到项目的人推出来。"""

    def setUp(self):
        setup_world(self)
        company = db.add_org_unit("company", "东软睿驰")
        software = db.add_org_unit("dept", "软件中心", parent_id=company)
        self.group = db.add_org_unit("dept", "平台组", parent_id=software)
        self.client_company = db.add_org_unit("company", "星河汽车")
        self.zhang = db.add_org_unit("person", "张三", parent_id=self.group)
        self.zhao = db.add_org_unit("person", "赵总", parent_id=self.client_company)
        self.wang = db.add_org_unit("person", "王海")

    def test_units_follow_the_people(self):
        self.assertEqual("", project_profile.for_consumer("719", "agent", "pm"))      # 没建档的项目照旧什么都不带
        db.upsert_person("pm", "杜莹芳")
        pm = next(row for row in db.list_org_units("person") if row["feishu_id"] == "pm")
        db.update_org_unit(pm["id"], parent_id=self.group)
        for person, role in ((self.zhang, "技术负责人"), (self.zhang, "核心成员"), (self.zhao, "客户决策人"),
                             (self.wang, "顾问")):
            stakeholders.link("719", person, {"role": role})
        self.assertEqual([
            {"unit": "东软睿驰", "depts": ["软件中心 / 平台组"], "people": ["张三", "杜莹芳"]},
            {"unit": "星河汽车", "depts": [], "people": ["赵总"]},
            {"unit": "", "depts": [], "people": ["李四", "王海"]}], stakeholders.units("719", "member"))
        self.assertEqual([], stakeholders.units("719", None))
        text = project_profile.show(db.get_user("pm"), "719")
        self.assertIn("- 东软睿驰（软件中心 / 平台组）：张三、杜莹芳", text)
        self.assertIn("- 还没登记单位：李四、王海", text)
        prompt = project_profile.for_consumer("719", "agent", "pm")
        self.assertIn("- 星河汽车：赵总", prompt)
        self.assertNotIn("还没登记单位", prompt)
        self.assertIn("没查过不要说没有待办", prompt)                          # 名单里只有角色，待办要另查
        self.assertIn("按这件事的关键词查一次", prompt)                        # 相关的待办可能在别人名下
        self.assertNotIn("没查过不要说没有待办", project_profile.for_consumer("719", "agent", "member"))
        self.assertNotIn("没查过不要说没有待办", project_profile.for_consumer("719", "absorb", "pm"))

    def test_moving_or_unlinking_a_person_changes_the_units(self):
        link = stakeholders.link("719", self.zhao, {"role": "客户决策人"})
        self.assertIn("星河汽车", [row["unit"] for row in stakeholders.units("719", "pm")])
        db.update_org_unit(self.zhao, parent_id=self.group)
        self.assertNotIn("星河汽车", [row["unit"] for row in stakeholders.units("719", "pm")])
        stakeholders.change(link, {"active": False})
        self.assertEqual([""], [row["unit"] for row in stakeholders.units("719", "pm")])


class ProjectPageTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        app = FastAPI()
        app.include_router(web_admin.router)
        self.client = self.enterContext(TestClient(app))
        self.zhang = db.add_org_unit("person", "张三")

    def login(self, oid="pm", role="pm"):
        self.client.cookies.set("pm_session", web_admin._make_session(
            {"open_id": oid, "name": oid, "role": role, "exp": time.time() + 60}))

    def call(self, method, path, status=200, **kwargs):
        response = self.client.request(method, "/admin/api" + path, **kwargs)
        self.assertEqual(status, response.status_code, response.text)
        return response.json()

    def test_pm_edits_own_project_only(self):
        self.login()
        page = self.call("GET", "/projects/719/profile")
        self.assertEqual([f.key for f in project_profile.fields()], [f["key"] for f in page["fields"]])
        saved = self.call("PUT", "/projects/719/profile", json={"values": {"phase": "开发", "goals": "A\nB"}})
        self.assertEqual(["当前阶段", "目标与验收标准"], saved["changed"])
        self.call("PUT", "/projects/719/profile", 400, json={"values": {"phase": "坏"}})
        for method, path in (("GET", "/projects/other/profile"), ("GET", "/projects/other/people"),
                             ("GET", "/projects/other/settings"), ("PATCH", "/projects/other/settings/absorb_mode")):
            self.call(method, path, 403, json={"value": "auto"} if method == "PATCH" else None)
        self.call("GET", "/projects/不存在/profile", 404)
        self.login("member", "member")
        self.call("GET", "/projects/719/profile", 403)

    def test_stakeholders_and_project_settings(self):
        self.login()
        options = self.call("GET", "/projects/719/people/options")
        self.assertIn(self.zhang, [o["id"] for o in options])
        link = self.call("POST", "/projects/719/people", json={"person_id": self.zhang, "role": "客户决策人",
                                                               "influence": "高"})["id"]
        self.call("POST", "/projects/719/people", 400, json={"person_id": self.zhang, "role": "不存在"})
        self.call("POST", "/projects/719/people", 400, json={"role": "顾问"})
        self.call("PATCH", f"/projects/719/people/{link}", json={"duty": "拍板验收"})
        self.call("DELETE", f"/projects/719/people/{link}")
        [row] = self.call("GET", "/projects/719/people")["people"]
        self.assertEqual(("拍板验收", False, "高"), (row["duty"], row["active"], row["influence"]))
        self.call("PATCH", f"/projects/other/people/{link}", 403, json={"duty": "x"})
        db.add_user_project("other-pm", "719")  # other-pm joins 719 but the link id must match the project
        self.login("other-pm")
        self.call("PATCH", f"/projects/other/people/{link}", 404, json={"duty": "x"})
        self.login()
        changed = self.call("PATCH", "/projects/719/settings/absorb_mode", json={"value": "auto"})
        self.assertEqual(("auto", True), (changed["value"], changed["overridden"]))
        self.call("PATCH", "/projects/719/settings/ai_model", 400, json={"value": "x"})
        self.call("PATCH", "/projects/719/settings/nope", 404, json={"value": "x"})
        page = self.call("GET", "/projects/719/settings")
        self.assertEqual(["absorb_mode"], [h["key"] for h in page["history"]])
        self.call("DELETE", "/projects/719/settings/absorb_mode")
        self.assertEqual("confirm", settings.lookup("absorb_mode").get(project="719"))


if __name__ == "__main__":
    unittest.main()
