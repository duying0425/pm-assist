"""一人负责多个项目：users.project 是当前项目，user_projects 是另外加入的项目，权限只在 access.py 判断。"""
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from intake_support import IntakeTestCase, meeting_doc
from support import db, main
import access
import agent
import agent_tools
import candidates
import meetings
import reports
import views
from agent import ToolError

TEN_AM = datetime(2026, 12, 8, 2, 0, tzinfo=timezone.utc)  # 10:00 Beijing


def card_projects(card) -> set[str]:
    """Projects of the candidates a 待审建议 card shows (its buttons carry their ids)."""
    ids = set()

    def walk(node):
        if isinstance(node, dict):
            ids.update(node.get("ids") or ())
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    walk(card)
    return {c["project"] for c in db.get_candidates(sorted(ids))}


class MultiProjectTests(IntakeTestCase):
    def setUp(self):
        super().setUp()
        db.add_project("雅迪2")
        db.add_project("第三个")
        main._admin_user_extra_project("addproject", "pm", "雅迪2")
        self.pm = db.get_user("pm")

    def test_rights_cover_every_joined_project_and_nothing_else(self):
        self.assertEqual(["719", "雅迪2"], access.projects_of(self.pm))
        for name in ("719", "雅迪2"):
            self.assertTrue(access.can_use_project(self.pm, name))
        self.assertFalse(access.can_use_project(self.pm, "第三个"))
        self.assertEqual(["719", "雅迪2"], access.review_projects(self.pm))
        self.assertEqual(["719", "雅迪2"], access.intake_projects(self.pm))
        self.assertIn("pm", [u["open_id"] for u in access.project_reviewers("雅迪2")])
        self.assertEqual({"pm"}, main._get_project_pm_ids("雅迪2"))
        self.assertIn("pm", [u["open_id"] for u in db.list_users(project="雅迪2")])
        with self.assertRaises(access.ProjectAccessError):
            access.people_project(self.pm, "第三个")
        self.assertEqual("雅迪2", access.people_project(self.pm, "雅迪2"))
        self.assertTrue(agent.can_see(self.pm, "雅迪2", False))
        self.assertFalse(agent.can_see(self.pm, "第三个", False))

    def test_model_loop_defaults_to_current_project_and_may_name_another(self):
        ctx = agent.Ctx(user=self.pm, role="pm", chat_id="chat", chat_type="p2p")
        self.assertEqual("719", ctx.project)
        self.assertEqual("719", agent_tools.resolve_project(ctx, None))
        self.assertEqual("雅迪2", agent_tools.resolve_project(ctx, "雅迪2"))
        with self.assertRaises(ToolError) as caught:
            agent_tools.resolve_project(ctx, "第三个")
        self.assertIn("719、雅迪2", caught.exception.message)
        self.assertEqual(2, len(agent_tools.visible_projects(ctx)))
        # Group chats stay on the group's project.
        group = agent.Ctx(user=self.pm, role="pm", chat_id="g", chat_type="group", project="719")
        with self.assertRaises(ToolError):
            agent_tools.resolve_project(group, "雅迪2")

    def test_switch_leave_and_admin_commands(self):
        self.assertIn("719、雅迪2", main._handle_project_switch("/project", "pm", self.pm))
        self.assertIn("没有加入", main._handle_project_switch("/project 第三个", "pm", self.pm))
        self.assertIn("已切换", main._handle_project_switch("/project 雅迪2", "pm", self.pm))
        pm = db.get_user("pm")
        self.assertEqual("雅迪2", pm["project"])
        self.assertEqual(["雅迪2", "719"], access.projects_of(pm))  # the old current project stays joined
        reply = main._handle_leave("pm", pm)
        self.assertIn("切换为「719」", reply)
        pm = db.get_user("pm")
        self.assertEqual(("pm", "719", ["719"]), (pm["role"], pm["project"], access.projects_of(pm)))
        main._admin_user_extra_project("addproject", "pm", "第三个")
        main._admin_user_extra_project("dropproject", "pm", "719")
        pm = db.get_user("pm")
        self.assertEqual(("第三个", ["第三个"]), (pm["project"], access.projects_of(pm)))
        self.assertIn("找不到项目", main._admin_user_extra_project("addproject", "pm", "默认"))

    async def test_meetings_of_the_extra_project_reach_the_pm_and_can_be_approved(self):
        self.ingest(meeting_doc(project_hint="雅迪2", token="yd", title="雅迪2 周会"), project="雅迪2")
        self.assertEqual(1, candidates.collect())
        self.dm_send.reset_mock()
        self.assertEqual(1, await candidates.push(TEN_AM))
        self.assertEqual(["pm"], [c.args[0] for c in self.dm_send.await_args_list])
        queued = db.list_candidates(projects=["雅迪2"])[0]
        self.assertEqual("雅迪2", queued["project"])
        self.assertIn(f"'id': {queued['id']}", str(candidates.command(self.pm, "/inbox")))
        self.ingest(meeting_doc(token="m719", title="719 周会"))
        candidates.collect()
        mixed = str(candidates.command(self.pm, "/inbox"))  # two projects on one card: each row names its own
        self.assertIn("项目：719", mixed)
        self.assertIn("项目：雅迪2", mixed)
        self.assertEqual("approved", candidates.review(queued["id"], "pm", approve=True)["status"])
        self.assertEqual(1, db.query_todos("雅迪2")["total"])
        other = db.get_user("other-pm")
        self.assertFalse(access.can_review(other, "雅迪2"))

    def test_pm_moves_meetings_between_own_projects_only(self):
        meeting = self.ingest(meeting_doc(token="mv"))["meeting_id"]
        self.assertIn("已移动到「雅迪2」", meetings.command(self.pm, f"/meeting move {meeting} 雅迪2"))
        self.assertIn(meeting, meetings.command(self.pm, "/meeting list"))
        self.assertIn("无权限", meetings.command(self.pm, f"/meeting move {meeting} 第三个"))
        self.assertIn("已移动到「719」", meetings.command(self.pm, f"/meeting move {meeting} 719"))

    def queue_reviews(self, *projects):
        ids = []
        for name in projects:
            fact = db.add_fact("risk", f"{name} 的风险", "", project=name)
            ids += candidates.queue(name, "review", [{"kind": "update_fact", "id": fact, "field": "priority",
                                                      "value": "high", "title": name}])[0]
        return ids

    async def delivered(self, ids):
        sent = AsyncMock()
        with patch.object(main.feishu, "send_reply_to_user", sent):
            await candidates.deliver(ids)
        return {call.args[0]: card_projects(call.args[1]) for call in sent.await_args_list}

    async def test_morning_review_sends_one_card_per_reviewer_scoped_to_their_projects(self):
        # 负责多个项目的 PM 收一张合并卡；other-pm 没有可审条目就不发卡。洗盘建议和其他待审建议一样只推给
        # 项目的人（access.project_reviewers）：没绑定项目的管理员不收推送，在收件箱里看全部项目的
        ids = self.queue_reviews("719", "雅迪2", "第三个")
        cards = await self.delivered(ids)
        self.assertEqual({"pm": {"719", "雅迪2"}}, cards)
        self.assertEqual(set(ids), {c["id"] for c in candidates.reviewable(db.get_user("admin"))})

    async def test_bound_admin_does_not_get_suggestions_for_unjoined_projects(self):
        db.update_user("admin", project="719")
        cards = await self.delivered(self.queue_reviews("719", "第三个"))
        self.assertEqual({"pm": {"719"}, "admin": {"719"}}, cards)

    async def test_morning_report_goes_to_project_leads_not_to_admins_as_such(self):
        for name in ("雅迪2", "第三个"):
            db.add_fact("risk", f"{name} 的风险", "", project=name)

        runs = iter(range(10))

        async def run():
            sent, n = AsyncMock(), next(runs)
            review = AsyncMock(side_effect=lambda name, *a, **k: (
                {"summary": "", "report": "报告",
                 "changes": [{"kind": "new_todo", "title": f"跟进 {name} 第{n}次"}]}, {}))
            with patch.object(main, "ADMIN_OPEN_IDS", {"admin"}), patch("config.NOTIFY_OPEN_IDS", {"watcher"}), \
                    patch.object(reports.ai_client, "review_project", review), \
                    patch.object(reports.ai_client, "project_status", AsyncMock(return_value=("正常", {}))), \
                    patch.object(reports.absorb, "call_model", AsyncMock(return_value=('{"results": []}', {}))), \
                    patch.object(main.feishu, "send_reply_to_user", sent):
                await main._morning_review_and_report()
            morning, items = {}, {}
            for call in sent.await_args_list:
                card = main.feishu.render(call.args[1]) if views.is_view(call.args[1]) else call.args[1]
                title = card["header"]["title"]["content"]
                if "早报" in title:
                    morning.setdefault(call.args[0], set()).add(title.split()[-1].removesuffix("早报"))
                else:
                    items.setdefault(call.args[0], set()).update(card_projects(card))
            return morning, items

        every = {p["name"] for p in db.list_projects()}
        db.update_user("admin", project="")
        cards, items = await run()
        self.assertEqual(every, cards["watcher"])
        self.assertEqual({"719", "雅迪2"}, cards["pm"])
        self.assertNotIn("admin", cards)
        self.assertNotIn("admin", items)              # 没绑定项目的管理员在收件箱里审，不收推送
        db.update_user("admin", project="第三个")
        cards, items = await run()
        self.assertEqual(({"第三个"}, {"第三个"}), (cards["admin"], items["admin"]))


def card_click(who, action, **value):
    return {"operator": {"open_id": who}, "action": {"value": {"action": action, **value}}}


class JoinTests(IntakeTestCase):
    """/join 加入一个或多个项目，原项目保留。"""

    def setUp(self):
        super().setUp()
        db.add_project("雅迪2")
        db.add_project("第三个")
        self.enterContext(patch.object(main, "ADMIN_OPEN_IDS", {"admin"}))
        self.enterContext(patch.object(main.feishu, "get_user_name", AsyncMock(return_value="新人")))

    def card_values(self):
        """Button values of the cards sent to admins: (action, project) per approve button."""
        found = []
        for call in self.dm_send.await_args_list:
            if call.args[0] != "admin":
                continue
            text = str(call.args[1])
            for action in ("approve_user", "approve_project"):
                if f"'{action}'" in text:
                    found.append(action)
        return found

    async def click(self, action, **value):
        return await main._handle_card_trigger(card_click("admin", action, **value))

    async def test_admin_joins_several_projects_at_once_and_keeps_the_old_one(self):
        db.update_user("admin", project="719")
        reply = await main._handle_join("/join 雅迪2 新项目", "admin", db.get_user("admin"))
        self.assertIn("当前项目：雅迪2", reply)
        self.assertIn("新建：新项目", reply)
        admin = db.get_user("admin")
        self.assertEqual(("雅迪2", ["雅迪2", "719", "新项目"]), (admin["project"], access.projects_of(admin)))
        self.assertIn("你已在项目", await main._handle_join("/join 719", "admin", admin))
        self.assertIn("系统保留名", await main._handle_join("/join 默认", "admin", admin))

    async def test_registered_pm_asks_for_more_projects_and_keeps_current_one(self):
        pm = db.get_user("pm")
        reply = await main._handle_join("/join 雅迪2 第三个 新项目", "pm", pm)
        self.assertIn("加入「雅迪2」、加入「第三个」、创建「新项目」", reply)
        self.assertEqual(["approve_user", "approve_user", "approve_project"], self.card_values())
        self.assertEqual(("pm", "719", "active"), tuple(db.get_user("pm")[k] for k in ("role", "project", "status")))
        approved = await self.click("approve_user", open_id="pm", name="杜莹芳", role="pm", project="雅迪2")
        self.assertEqual("success", approved["toast"]["type"])
        self.assertEqual("info", (await self.click("approve_user", open_id="pm", name="杜莹芳", role="pm",
                                                   project="雅迪2"))["toast"]["type"])  # double click
        await self.click("reject_user", open_id="pm", name="杜莹芳", project="第三个")
        await self.click("approve_project", open_id="pm", name="杜莹芳", proj_name="新项目")
        pm = db.get_user("pm")
        self.assertEqual(("pm", "719", "active"), (pm["role"], pm["project"], pm["status"]))
        self.assertEqual(["719", "雅迪2", "新项目"], access.projects_of(pm))
        notices = [c.args[1] for c in self.dm_send.await_args_list]
        self.assertTrue(any("加入项目「雅迪2」的申请已通过" in n for n in notices))
        self.assertTrue(any("加入项目「第三个」的申请未通过" in n for n in notices))
        member = db.get_user("member")
        self.assertIn("找不到项目", await main._handle_join("/join 不存在", "member", member))

    async def test_new_user_registers_for_two_projects(self):
        reply = await main._handle_join("/join 719 雅迪2 pm", "newbie", {})
        self.assertIn("申请加入：719、雅迪2", reply)
        self.assertEqual(("pending", "719"), tuple(db.get_user("newbie")[k] for k in ("status", "project")))
        self.assertEqual(2, len(self.card_values()))
        await self.click("approve_user", open_id="newbie", name="新人", role="pm", project="雅迪2")
        await self.click("approve_user", open_id="newbie", name="新人", role="pm", project="719")
        user = db.get_user("newbie")
        self.assertEqual(("active", "pm", "雅迪2", ["雅迪2", "719"]),
                         (user["status"], user["role"], user["project"], access.projects_of(user)))
        self.assertIn("用法", await main._handle_join("/join 719", "nobody", {}))

    async def test_only_admins_approve(self):
        refused = await main._handle_card_trigger(card_click("pm", "approve_project", open_id="pm", proj_name="x"))
        self.assertEqual("error", refused["toast"]["type"])
        self.assertIsNone(db.get_project_by_name("x"))
