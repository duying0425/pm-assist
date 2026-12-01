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
        db.add_org_unit("client_org", "公司目录客户")
        db.add_fact("team", "719 项目某团队", "联系人李四", project="719")
        db.add_fact("client", "他项目客户", "联系人李四", project="other")
        db.add_fact("risk", "无关风险", "联系人李四", project="719")

    def ctx(self, who="pm", chat_type="p2p", project=None):
        user = db.get_user(who)
        return agent.Ctx(user=user, role=user["role"], chat_id="chat", chat_type=chat_type,
                         project=project or user["project"] or None, deadline=time.monotonic() + 60)

    async def call(self, tool="query_people", ctx=None, **args):
        data = await agent._execute(agent.Call("test", tool, json.dumps(args)), ctx or self.ctx())
        return json.loads(data["content"])

    async def test_alias_lookup_lists_team_roles_and_visible_facts_without_open_id(self):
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
        self.assertEqual(["719 项目某团队"], [row["name"] for row in out["teams"]])
        raw = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("open_id", raw)
        self.assertNotIn("feishu_id", raw)
        self.assertNotIn("他项目客户", raw)
        team = await self.call(team="样品验证", limit=2)
        self.assertEqual(3, team["total"])
        self.assertEqual(2, len(team["people"]))
        self.assertTrue(team["hint"])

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
        self.assertIn("/admin org add person 新人", main._handle_admin("/admin org alias 新人 小新"))
