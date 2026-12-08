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
from agent import ToolError

TEN_AM = datetime(2026, 12, 8, 2, 0, tzinfo=timezone.utc)  # 10:00 Beijing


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
        self.assertIn(f"C{queued['id']}", str(candidates.command(self.pm, "/inbox")))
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

    async def test_morning_review_sends_one_card_per_pm(self):
        sent = AsyncMock()
        with patch.object(main, "_broadcast_suggestion_items", sent):
            await main._send_review_items_to_pms(
                {"719": [{"kind": "merge_fact", "title": "a"}], "雅迪2": [{"kind": "merge_fact", "title": "b"}]},
                {"719": {"pm"}, "雅迪2": {"pm", "pm-b"}})
        calls = {next(iter(c.args[0])): [i["title"] for i in c.args[1]] for c in sent.await_args_list}
        self.assertEqual({"pm": ["a", "b"], "pm-b": ["b"]}, calls)
