import json
import time
import unittest
from unittest.mock import AsyncMock, patch

from support import db, main, setup_world
import agent
from agent_tools import ensure_registered
import people


class PeopleToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        setup_world(self)
        ensure_registered()
        team = db.add_org_unit("team", "样品验证组")
        role = db.add_org_unit("role", "验证工程师", parent_id=team)
        db.add_org_unit("person", "李四", feishu_id="member", parent_id=role,
                        attributes={"aliases": ["老李"], "domain": "样品"})
        db.add_org_unit("person", "目录独立人员", parent_id=team)
        db.add_org_unit("company", "公司目录客户")
        db.add_fact("knowledge", "719 项目某团队", "联系人李四", project="719")
        db.add_fact("knowledge", "他项目客户", "联系人李四", project="other")
        db.add_fact("risk", "无关风险", "联系人李四", project="719")

    def ctx(self, who="pm", chat_type="p2p", project=None):
        user = db.get_user(who)
        return agent.Ctx(user=user, role=user["role"], chat_id="chat", chat_type=chat_type,
                         project=project or user["project"] or None, deadline=time.monotonic() + 60)

    async def call(self, tool="query_people", ctx=None, **args):
        data = await agent._execute(agent.Call("test", tool, json.dumps(args)), ctx or self.ctx())
        return json.loads(data["content"])

    async def test_alias_lookup_lists_team_roles_and_knowledge_without_open_id(self):
        self.assertEqual({"李四", "老李"}, people.names_for(" 老李 "))
        out = await self.call(name="老李")
        person = out["people"][0]
        self.assertEqual("李四", person["name"])
        self.assertEqual(["老李"], person["aliases"])
        self.assertEqual(["样品验证组"], person["teams"])
        self.assertEqual(["验证工程师"], person["org_roles"])
        self.assertEqual("member", person["role"])
        self.assertEqual("719", person["project"])
        self.assertEqual(["org_units", "users"], person["source"])
        self.assertEqual(["719 项目某团队"], [row["title"] for row in out["notes"]])
        raw = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("open_id", raw)
        self.assertNotIn("feishu_id", raw)
        self.assertNotIn("他项目客户", raw)
        team = await self.call(team="样品验证", limit=2)
        self.assertEqual(3, team["total"])
        self.assertEqual(2, len(team["people"]))
        self.assertTrue(team["hint"])

    async def test_a_person_comes_with_their_open_todos_for_the_pm_only(self):
        late = db.add_todo("补验证记录", owner="老李", due_date="2026-01-05", project="719")
        db.add_todo("整理样品", owner="张三、李四", project="719")
        done = db.add_todo("寄样品", owner="李四", project="719")
        db.update_todo(done, status="done")
        db.add_todo("别的项目的事", owner="李四", project="other")
        ctx = self.ctx()
        person = (await self.call(ctx=ctx, name="李四"))["people"][0]
        self.assertEqual(2, person["open_todos"]["total"])
        self.assertEqual({"id": f"#T{late}", "title": "补验证记录", "due_date": "2026-01-05"}, person["open_todos"]["items"][0])
        self.assertIn(f"#T{late}", ctx.ids)                                  # 答复里可以引用
        nobody = (await self.call(name="目录独立人员"))["people"][0]
        self.assertEqual({"total": 0, "items": []}, nobody["open_todos"])      # 查过、确实没有
        for ctx in (self.ctx("member"), self.ctx(chat_type="group", project="719")):
            self.assertNotIn("open_todos", json.dumps(await self.call(ctx=ctx, name="李四"), ensure_ascii=False))

    async def test_knowledge_brought_along_can_be_cited(self):
        ctx = self.ctx()
        notes = (await self.call(ctx=ctx, name="李四"))["notes"]
        self.assertTrue(notes)
        self.assertLessEqual({row["ref"] for row in notes}, ctx.ids)

    async def test_people_are_found_by_what_they_do_in_the_project(self):
        import stakeholders
        person = next(row["id"] for row in db.list_org_units("person") if row["name"] == "目录独立人员")
        stakeholders.link("719", person, {"role": "核心成员", "side": "内部", "duty": "感知团队负责人，兼架构师"}, source="manual")
        db.add_fact("knowledge", "感知团队的分工", "三个模块", project="719")
        for args, notes in (({"team": "感知团队"}, ["感知团队的分工"]), ({"name": "架构师"}, []), ({"name": "目录独立人员"}, [])):
            out = await self.call(**args)
            self.assertEqual(["目录独立人员"], [row["name"] for row in out["people"]], args)
            self.assertEqual("感知团队负责人，兼架构师", out["people"][0]["project_roles"][0]["duty"])
            self.assertEqual(notes, [row["title"] for row in out["notes"]])
        self.assertEqual([], (await self.call())["notes"])                       # 没说找谁时不把项目知识都带出来
        self.assertEqual([], (await self.call(ctx=self.ctx("other-pm"), name="架构师"))["people"])   # 别的项目的角色看不到

    async def test_project_and_role_scopes_in_private_and_group(self):
        db.update_user("admin", project="719")
        for actor, names, organizations in (
            ("admin", {"管理员", "李四", "杜莹芳", "目录独立人员"}, {"公司目录客户"}),
            ("pm", {"管理员", "李四", "杜莹芳", "目录独立人员"}, {"公司目录客户"}),
            ("member", {"管理员", "李四", "杜莹芳", "目录独立人员"}, {"公司目录客户"}),
        ):
            result = await self.call(ctx=self.ctx(actor))
            self.assertEqual(names, {row["name"] for row in result["people"]})
            self.assertEqual(organizations, {row["name"] for row in result["organizations"]})
            self.assertNotIn("无关风险", json.dumps(result, ensure_ascii=False))
        self.assertEqual("no_permission", (await self.call(ctx=self.ctx("member"), project="other"))["error"])
        admin_group = self.ctx("admin", "group", "719")
        self.assertEqual("unknown_tool", (await self.call(ctx=admin_group))["error"])
        db.set_chat_binding("chat", "719")
        for actor in ("admin", "pm", "member"):
            ctx = self.ctx(actor, "group", "719")
            self.assertEqual("no_permission", (await self.call(ctx=ctx, project="other"))["error"])
            out = await self.call(ctx=ctx)
            self.assertEqual({"管理员", "李四", "杜莹芳", "目录独立人员"}, {row["name"] for row in out["people"]})
        self.assertEqual("no_permission", (await self.call(ctx=self.ctx("other-pm", "group", "719")))["error"])
        db.upsert_user("inactive", name="停用", role="pm", project="719", status="inactive")
        self.assertEqual("unknown_tool", (await self.call(ctx=self.ctx("inactive")))["error"])

    async def test_todo_owner_uses_aliases(self):
        db.add_todo("应找到", owner="李四", project="719")
        db.add_todo("也应找到", owner="老李", project="719")
        db.add_todo("他项目", owner="李四", project="other")
        result = await self.call("query_todos", owner="老李")
        self.assertEqual({"应找到", "也应找到"}, {row["title"] for row in result["items"]})

    async def test_admin_org_alias_command_updates_and_clears_aliases(self):
        path = "/admin org alias 李四 李工,小李，老李"
        event = {"sender": {"sender_id": {"open_id": "admin"}},
                 "message": {"chat_id": "chat", "chat_type": "p2p", "message_type": "text",
                             "content": json.dumps({"text": path})}}
        with patch.object(main.feishu, "send_reply", AsyncMock()) as send:
            await main._handle_message(event)
        self.assertIn("已更新", send.await_args.args[1])
        self.assertEqual({"李四", "李工", "小李", "老李"}, people.names_for("李工"))
        attrs = db.org_attributes(next(row for row in db.list_org_units("person") if row["name"] == "李四"))
        self.assertEqual("样品", attrs["domain"])
        self.assertIn("已清空", main._handle_admin("/admin org alias 李四"))
        self.assertEqual({"李四"}, people.names_for("李四"))
        self.assertIn("/admin org add 人员 新人", main._handle_admin("/admin org alias 新人 小新"))


class OrgTreeTests(unittest.IsolatedAsyncioTestCase):
    """单位 → 部门（多层）→ 人员，加跨部门的上级；全部经 /admin org 维护。"""

    def setUp(self):
        setup_world(self)
        ensure_registered()

    def org(self, args):
        return main._handle_admin("/admin org " + args)

    def node(self, name):
        return next(row for row in db.list_org_units() if row["name"] == name)

    def build(self):
        for args in ("add 单位 本田", "add 部门 采购部 本田", "add 部门 采购一科 采购部", "add 人员 张三 采购一科",
                     "add 单位 我方公司", "add 部门 项目部 我方公司", "add 人员 赵工 我方公司"):
            self.assertIn("✓", self.org(args))
        db.upsert_person("ou_wang", "王五")  # cached from a Feishu mention, not placed yet

    def test_migration_adds_manager_and_folds_client_orgs_into_units(self):
        db.init_db()
        with db.get_conn() as conn:
            conn.execute("ALTER TABLE org_units DROP COLUMN manager_id")
            conn.execute("INSERT INTO org_units(type, name) VALUES('client_org', '老客户')")
        db.init_db()
        self.assertEqual("company", self.node("老客户")["type"])
        self.assertIsNone(self.node("老客户")["manager_id"])
        self.assertIn("**老客户**（单位）", self.org("list"))

    def test_tree_lists_every_level_and_keeps_unplaced_people_apart(self):
        self.build()
        self.assertIn("✓ 已把未归属的「王五」", self.org("add 人员 王五 采购部"))
        self.assertEqual(1, sum(row["name"] == "王五" for row in db.list_org_units()))
        db.upsert_person("ou_new", "新同事")
        tree = self.org("list")
        ids = {name: self.node(name)["id"] for name in ("本田", "采购部", "采购一科", "张三", "王五", "新同事")}
        for line in ("**本田**（单位）#{本田}", "　**采购部**（部门）#{采购部}", "　　**采购一科**（部门）#{采购一科}",
                     "　　　张三 #{张三}", "　　王五 #{王五}", "　赵工 #"):
            self.assertIn(line.format(**ids), tree)
        self.assertIn("**未归属**（1）：新同事 #{}".format(ids["新同事"]), tree)
        self.assertNotIn("我方公司", self.org("list 本田"))
        people = self.org("list 人员")
        self.assertIn("张三 #{}　本田 / 采购部 / 采购一科".format(ids["张三"]), people)
        self.assertIn("新同事 #{}　未归属".format(ids["新同事"]), people)
        self.assertIn("「本田 / 采购部」下已有部门「采购一科」", self.org("add 部门 采购一科 采购部"))
        self.assertIn("没有「科室」这种类型", self.org("add 科室 质量科 本田"))

    def test_manager_crosses_branches_and_refuses_loops(self):
        self.build()
        self.org("add 人员 王五 采购部")
        self.assertIn("✓ 张三 的上级设为 王五", self.org("manager 张三 王五"))
        self.assertIn("✓ 王五 的上级设为 赵工", self.org("manager 王五 赵工"))
        self.assertIn("不能再设为其上级", self.org("manager 赵工 张三"))
        self.assertIn("不能把自己设为上级", self.org("manager 张三 张三"))
        self.assertIn("没有人员「采购部」", self.org("manager 张三 采购部"))
        self.assertIn("　　　张三 #{}　上级 王五".format(self.node("张三")["id"]), self.org("list"))
        show = self.org("show 王五")
        self.assertIn("所属：本田 / 采购部", show)
        self.assertIn("上级：赵工", show)
        self.assertIn("下属：张三", show)
        self.assertIn("✓ 已清空 王五 的上级", self.org("manager 王五 -"))
        self.assertIn("上级：未设置", self.org("show 王五"))

    def test_move_rename_title_and_remove(self):
        self.build()
        self.org("add 人员 王五 采购部")
        self.org("manager 张三 王五")
        self.assertIn("不能把它挂到自己的下级", self.org("move 采购部 采购一科"))
        self.assertIn("不能挂在人员下面", self.org("move 采购一科 张三"))
        self.assertIn("已移到 本田", self.org("move 采购一科 本田"))
        self.assertIn("所属：本田 / 采购一科", self.org("show 张三"))
        self.assertIn("已移到 顶层", self.org("move 采购一科 -"))
        self.org("move 采购一科 采购部")
        self.assertIn("已改名为「采购二科」", self.org("rename 采购一科 采购二科"))
        self.assertIn("✓ 张三 的职务设为「采购专员」", self.org("title 张三 采购专员"))
        self.assertIn("职务：采购专员", self.org("show 张三"))
        self.assertIn("张三 #{}　采购专员 · 上级 王五".format(self.node("张三")["id"]), self.org("list"))
        self.org("title 张三 -")
        self.assertNotIn("职务", self.org("show 张三"))
        self.assertIn("下面还有 1 个节点", self.org("remove 采购二科"))
        self.assertIn("张三 的上级已清空", self.org("remove 王五"))
        self.assertNotIn("王五", self.org("list"))
        self.assertIn("上级：未设置", self.org("show 张三"))

    def test_same_names_ask_for_the_number(self):
        self.build()
        self.org("add 人员 张三 项目部")
        reply = self.org("manager 张三 赵工")
        self.assertIn("有 2 个「张三」，请改用编号", reply)
        self.assertIn("（本田 / 采购部 / 采购一科）", reply)
        first = self.node("张三")["id"]
        self.assertIn("✓ 张三 的上级设为 赵工", self.org(f"manager #{first} 赵工"))
        self.assertIn("没有编号 #9999", self.org("show #9999"))

    async def test_query_people_reads_unit_departments_and_reporting_line(self):
        self.build()
        self.org("add 人员 王五 采购部")
        self.org("manager 张三 王五")
        ctx = agent.Ctx(user=db.get_user("pm"), role="pm", chat_id="chat", chat_type="p2p", project="719",
                        deadline=time.monotonic() + 60)

        async def call(**args):
            data = await agent._execute(agent.Call("test", "query_people", json.dumps(args)), ctx)
            return json.loads(data["content"])

        zhang = (await call(name="张三"))["people"][0]
        self.assertEqual(("本田", ["采购部", "采购一科"], "王五", []),
                         (zhang["unit"], zhang["depts"], zhang["manager"], zhang["reports"]))
        self.assertEqual(["张三"], (await call(name="王五"))["people"][0]["reports"])
        honda = await call(team="本田")
        self.assertEqual({"张三", "王五"}, {row["name"] for row in honda["people"]})
        self.assertIn({"name": "采购一科", "type": "部门", "source": "org_units", "path": "本田 / 采购部"},
                      honda["organizations"])


class NameIndexTests(unittest.TestCase):
    """姓名规范化与解析：分拣、检索和负责人归属共用一份索引。"""

    def setUp(self):
        setup_world(self)
        self.li = db.add_org_unit("person", "李四", feishu_id="member", attributes={"aliases": ["老李", "小李"]})
        self.lv = db.add_org_unit("person", "吕建国", attributes={"aliases": ["Jason Lv"]})
        self.zhang = db.add_org_unit("person", "张三", attributes={"aliases": ["小李"]})
        db.add_org_unit("person", "王五")          # unlinked entry; the only account named 王五 is other-pm
        db.upsert_user("pending-x", name="赵六", role="pending", status="pending")  # an account with no entry

    def index(self):
        return people.NameIndex.build()

    def test_normalize_name(self):
        key = people.normalize_name
        self.assertEqual(key("李四").text, key(" 李 四 ").text)
        self.assertEqual("李四", key("李四（东软）").text)
        self.assertEqual("lisi", key("Li Si (client)").text)
        self.assertEqual("lisi", key("ＬＩ　ＳＩ").text)            # full width
        self.assertEqual("马丁路德", key("马丁·路德").text)
        self.assertIn(key("Zhang San").keys[-1], key("San Zhang").keys)  # word order
        self.assertEqual("zhangsan", key("Zhang.San").text)
        self.assertEqual(("吕", "总"), (key("吕总").stem, key("吕总").title))
        self.assertEqual(("王", "总经理"), (key("王总经理", ["总", "总经理"]).stem, key("王总经理", ["总", "总经理"]).title))
        self.assertEqual("", key("总").stem)                         # a title alone is not a title form
        for label in ("S1", "说话人 2", "Speaker 3", "", None):
            self.assertEqual("", key(label).text)

    def test_resolve_names_aliases_and_strangers(self):
        index = self.index()
        li = f"p:{self.li}"
        for written in ("李四", "老李", "李四（东软）", "李 四"):
            self.assertEqual(("exact", (li,)), (index.resolve(written).status, index.resolve(written).identities))
        self.assertEqual(li, index.user_identity("member"))                       # the linked account
        self.assertEqual(("exact", (f"p:{self.lv}",)), (index.resolve("lv jason").status, index.resolve("lv jason").identities))
        shared = index.resolve("小李")
        self.assertEqual(("ambiguous", {li, f"p:{self.zhang}"}), (shared.status, set(shared.identities)))
        self.assertEqual(("unknown", ("n:钱七",)), (index.resolve("钱七").status, index.resolve("钱七").identities))
        self.assertEqual("none", index.resolve("S1").status)
        wang = index.resolve("王五")                                              # unlinked entry = the one account
        self.assertEqual("exact", wang.status)
        self.assertEqual(wang.identities, (index.user_identity("other-pm"),))
        self.assertEqual(("exact", ("u:pending-x",)), (index.resolve("赵六").status, index.resolve("赵六").identities))
        self.assertEqual("exact", index.resolve("张三老师").status)                # stem is a full name

    def test_title_forms_and_registered_aliases(self):
        index = self.index()
        lv = index.resolve("吕总")
        self.assertEqual(("title", (f"p:{self.lv}",)), (lv.status, lv.identities))
        db.add_org_unit("person", "吕方")
        self.assertEqual(2, len(self.index().resolve("吕总").identities))
        db.update_org_unit(self.lv, attributes={"aliases": ["吕总"]})
        self.assertEqual(("exact", (f"p:{self.lv}",)), (self.index().resolve("吕总").status, self.index().resolve("吕总").identities))
        self.assertEqual("unknown", self.index().resolve("钟总").status)
        db.set_setting("people_honorifics", "老师")
        self.assertEqual("unknown", self.index().resolve("吕工").status)          # titles come from the setting

    def test_names_for_and_canonical_keep_their_rules(self):
        self.assertEqual({"李四", "老李", "小李"}, people.names_for("老李"))
        self.assertEqual({"小李"}, people.names_for("小李"))                     # shared alias is not guessed
        self.assertEqual({"钱七"}, people.names_for(" 钱七 "))
        self.assertEqual(set(), people.names_for("  "))
        index = self.index()
        self.assertEqual("李四", index.canonical("老李"))
        self.assertIsNone(index.canonical("小李"))
        self.assertIsNone(index.canonical("钱七"))
