"""会议行动项是会议原话，待办是台账里那条：同一件事已有待办时不新建，关联过去（会议成了那条待办的出处）。
基本一样的由对账自动关联；只是相近的提「关联到 #T…」的待审建议，确认后执行、能撤回；关联被忽略后改提新增。"""
import json
import time

from intake_support import IntakeTestCase, meeting_doc
from support import db
import agent
import agent_tools  # noqa: F401  注册对话工具
import candidates
import meetings


class MeetingLinkTests(IntakeTestCase):
    def meeting(self):
        result = self.ingest(meeting_doc(token="links", title="719 样品交付周会", artifact="summary",
                                         summary="第二批样品的交付安排。", decisions="- 确认发货数量",
                                         actions="- [ ] 张三 | 2026-12-05 | 提交报告", include_transcript=False))
        meeting_id = int(result["meeting_id"][1:])
        db.set_meeting_route(meeting_id, project="719", visibility="project", status="active",
                             routed_by="test", reason="测试")
        return meeting_id

    def action(self, meeting_id):
        return next(item for item in meetings.card(meeting_id)["items"] if item["kind"] == "action")

    def queued(self):
        return [row["payload"] for row in db.list_candidates(projects=["719"])]

    def test_same_as_live_todo_links_without_a_suggestion(self):
        todo = db.add_todo("提交报告", owner="张三", due_date="2026-12-05", project="719")
        meeting_id = self.meeting()
        candidates.collect()
        self.assertEqual([], self.queued())
        self.assertEqual(todo, self.action(meeting_id)["todo_id"])
        self.assertTrue(db.get_todo(todo)["last_verified_at"])
        self.assertEqual("提交报告", db.get_todo(todo)["title"])          # 待办本身不改
        candidates.collect()
        self.assertEqual([], self.queued())                                # 关联后不再收

    def test_same_as_recently_done_todo_links_to_it(self):
        todo = db.add_todo("提交报告", owner="张三", due_date="2026-12-05", project="719")
        db.update_todo(todo, status="done")
        meeting_id = self.meeting()
        candidates.collect()
        self.assertEqual([], self.queued())
        self.assertEqual(todo, self.action(meeting_id)["todo_id"])
        self.assertEqual("done", db.get_todo(todo)["status"])

    def test_near_todo_becomes_a_link_suggestion_that_can_be_undone(self):
        todo = db.add_todo("提交测试报告", owner="张三", project="719")
        meeting_id = self.meeting()
        candidates.collect()
        [payload] = self.queued()
        self.assertEqual("link_todo", payload["kind"])
        self.assertEqual(todo, payload["id"])
        self.assertIn(f"#T{todo}", payload["headline"])
        self.assertIsNone(self.action(meeting_id)["todo_id"])             # 等人确认
        [candidate] = db.list_candidates(projects=["719"])
        self.assertEqual("approved", candidates.review(candidate["id"], "pm", approve=True)["status"])
        self.assertEqual(todo, self.action(meeting_id)["todo_id"])
        self.assertEqual(1, db.query_todos("719")["total"])               # 没新建
        candidates.undo(candidate["id"], "pm")
        self.assertIsNone(self.action(meeting_id)["todo_id"])

    def test_ignored_link_falls_back_to_a_new_todo(self):
        db.add_todo("提交测试报告", owner="张三", project="719")
        self.meeting()
        candidates.collect()
        [candidate] = db.list_candidates(projects=["719"])
        candidates.review(candidate["id"], "pm", approve=False)
        candidates.collect()
        [payload] = self.queued()
        self.assertEqual("new_todo", payload["kind"])
        self.assertEqual("提交报告", payload["title"])
        self.assertIn("similar", payload)                                  # 卡上仍标可能重复

    def test_link_rejected_when_todo_is_in_another_project(self):
        theirs = db.add_todo("提交报告", project="720")
        self.meeting()
        candidates.collect()
        [payload] = self.queued()
        self.assertEqual("new_todo", payload["kind"])                     # 只和本项目的比
        self.assertNotEqual(theirs, payload.get("id"))


class ChatLinkTests(IntakeTestCase):
    def ctx(self):
        user = db.get_user("pm")
        return agent.Ctx(user=user, role=user["role"], chat_id="chat", chat_type="p2p", project="719",
                         deadline=time.monotonic() + 60)

    async def call(self, ctx, **args):
        result = await agent._execute(agent.Call("test", "propose_ledger_changes", json.dumps(args)), ctx)
        return json.loads(result["content"])

    async def test_action_same_as_todo_is_sent_back_to_link(self):
        todo = db.add_todo("提交报告", owner="张三", due_date="2026-12-05", project="719")
        result = self.ingest(meeting_doc(token="chat", actions="- [ ] 张三 | 2026-12-05 | 提交报告",
                                         include_transcript=False))
        meeting_id = int(result["meeting_id"][1:])
        item_id = next(item["id"] for item in db.list_meeting_items(meeting_id) if item["kind"] == "action")
        ctx = self.ctx()
        out = await self.call(ctx, items=[{"kind": "new_todo", "title": "提交报告", "owner": "张三",
                                           "due_date": "2026-12-05", "meeting_item_id": item_id}])
        self.assertEqual(0, out["accepted"])
        self.assertIn("link_todo", out["rejected"][0]["reason"])
        self.assertEqual(f"#T{todo}", out["rejected"][0]["existing"])
        out = await self.call(ctx, items=[{"kind": "link_todo", "id": f"T{todo}", "meeting_item_id": item_id}])
        self.assertEqual(1, out["accepted"], out)
        self.assertEqual("link_todo", ctx.proposals[0]["kind"])
