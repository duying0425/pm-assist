from datetime import date
import json
import time
from unittest.mock import AsyncMock, patch

from intake_support import IntakeTestCase, meeting_doc
from support import ai_client, db, main, reply
import agent
import agent_tools
import candidates
import meetings


class MeetingToolTests(IntakeTestCase):
    def ctx(self, who="pm", chat_type="p2p"):
        user = db.get_user(who)
        return agent.Ctx(user=user, role=user["role"], chat_id="chat", chat_type=chat_type,
                         project=user["project"] or None, deadline=time.monotonic() + 60)

    async def call(self, name, ctx=None, **args):
        result = await agent._execute(agent.Call("test", name, json.dumps(args)), ctx or self.ctx())
        return json.loads(result["content"])

    def delivery(self):
        memo = self.ingest(meeting_doc(token="delivery", title="719 样品交付周会", artifact="summary",
                                      summary="第二批样品的交付安排。", decisions="- 确认发货数量",
                                      actions="- [ ] 张三 | 2026-12-05 | 提交报告\n- [ ] 杜莹芳 | | 发出纪要",
                                      include_transcript=False))
        transcript = "\n".join(f"[00:00:{i:02}] {'张三(S1)' if i == 5 else '杜莹芳(S2)'}："
                               f"{'样品可能延期' if i == 5 else f'发言片段{i}'}" for i in range(1, 10))
        minutes = self.ingest(meeting_doc(channel="feishu_minutes", token="delivery", artifact="transcript",
                                         title="719 样品交付周会",
                                         include_summary=False, include_decisions=False, include_actions=False,
                                         transcript=transcript), channel="feishu_minutes")
        return memo["meeting_id"], minutes["meeting_id"]

    async def test_find_filters_and_merges_sources(self):
        db.add_org_unit("person", "张三", attributes={"aliases": ["老张"]})
        meeting_id, minutes_id = self.delivery()
        self.assertEqual(meeting_id, minutes_id)
        self.ingest(meeting_doc(token="earlier", start="2026-11-27", title="719 样品回顾"))
        ctx = self.ctx()
        result = await self.call("find_meetings", ctx, date_from="2026-11-28", date_to="2026-11-28",
                                 project="719", owner="老张", participant="老张", category="周会",
                                 keyword="交付 发货 提交")
        self.assertEqual(1, result["total"])
        item = result["items"][0]
        self.assertEqual(meeting_id, item["id"])
        self.assertEqual(["doubao 纪要", "feishu_minutes 逐字稿"], item["sources"])
        self.assertEqual(["张三"], [a["owner"] for a in item["actions"]])
        self.assertIsNone(item["actions"][0]["todo"])
        self.assertEqual(9, item["transcript"]["lines"])
        self.assertGreater(item["transcript"]["chars"], 0)
        self.assertIn(meeting_id, ctx.ids)
        self.assertEqual([], (await self.call("find_meetings", keyword="样品 延期"))["items"])
        hit_result = await self.call("find_meetings", keyword="样品 延期", in_transcript=True)
        hit = hit_result["items"][0]["hits"][0]
        self.assertEqual(("00:00:05", "张三", "样品可能延期"), (hit["ts"], hit["name"], hit["text"]))

    async def test_owner_search_names_alias_owners_and_lists_transcript_only_meetings(self):
        db.add_org_unit("person", "杜莹芳", feishu_id="pm", attributes={"aliases": ["杜工"]})
        self.ingest(meeting_doc(token="alias", title="719 周会", start="2026-11-28T14:00:00+08:00",
                                actions="- [ ] 杜工 | 2026-12-04 | 核对样品标签\n- [ ] 张三 | | 提交报告",
                                include_transcript=False))
        only = self.ingest(meeting_doc(token="raw", title="719 接口校准沟通", start="2026-11-27T14:00:00+08:00",
                                       artifact="transcript", include_summary=False, include_decisions=False,
                                       include_actions=False,
                                       transcript="[00:00:41] 杜莹芳(S2)：我会同步这个安排"))
        self.ingest(meeting_doc(token="later", title="719 下周会", start="2026-12-02T10:00:00+08:00",
                                artifact="transcript", include_summary=False, include_decisions=False,
                                include_actions=False, transcript="[00:00:01] 张三(S1)：开始"))
        result = await self.call("find_meetings", owner="杜莹芳", date_from="2026-11-23", date_to="2026-11-29")
        actions = result["items"][0]["actions"]
        self.assertEqual([("杜工", "杜莹芳")], [(a["owner"], a.get("owner_is")) for a in actions])
        self.assertEqual([only["meeting_id"]], [m["id"] for m in result["transcript_only"]])
        self.assertIn("speaker", result["hint"])
        plain = await self.call("find_meetings", date_from="2026-11-23", date_to="2026-11-29")
        self.assertNotIn("transcript_only", plain)
        lines = await self.call("read_meeting", id=only["meeting_id"], speaker="杜工")
        self.assertIn("我会同步这个安排", lines["text"])

    async def test_find_summary_action_decision_limits_and_total_budget(self):
        for i in range(6):
            self.ingest(meeting_doc(token=f"long-{i}", title=f"719 碰头 {i}", summary="摘要" * 400,
                                    decisions="\n".join(f"- 决议 {j} 内容" for j in range(6)),
                                    actions="\n".join(f"- [ ] 张三 | | {j} {'行动说明' * 70}" for j in range(12))))
        result = await self.call("find_meetings", limit=30)
        self.assertEqual(6, result["total"])
        self.assertGreater(len(result["items"]), 0)
        self.assertLess(len(result["items"]), result["total"])
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False)), 12_000)
        self.assertIn("12,000", result["hint"])
        item = result["items"][0]
        self.assertTrue(item["summary_truncated"])
        self.assertEqual(300, len(item["summary"]))
        self.assertEqual((5, 6), (len(item["decisions"]), item["decisions_total"]))
        self.assertEqual((10, 12), (len(item["actions"]), item["actions_total"]))

    async def test_find_and_read_enforce_visibility_and_offer(self):
        db.update_user("admin", project="719")
        mine = self.ingest(meeting_doc(token="mine", visibility="personal"))["meeting_id"]
        private = self.ingest(meeting_doc(token="private", visibility="personal"),
                              uploader_open_id="other-pm")["meeting_id"]
        pending = self.ingest(meeting_doc(token="pending", title="待分拣", project_hint=None))["meeting_id"]
        own_project = self.ingest(meeting_doc(token="own-project", title="719 周会"))["meeting_id"]
        admin_mine = self.ingest(meeting_doc(token="admin-mine", visibility="personal"),
                                 uploader_open_id="admin")["meeting_id"]
        admin_pending = self.ingest(meeting_doc(token="admin-pending", title="管理员待分拣", project_hint=None),
                                    uploader_open_id="admin")["meeting_id"]
        other = self.ingest(meeting_doc(token="other", title="他项目周会", project_hint="other"),
                            uploader_open_id="other-pm")["meeting_id"]
        archived = self.ingest(meeting_doc(token="archived"))["meeting_id"]
        db.set_meeting_route(int(archived[1:]), project="719", status="archived", routed_by="test", reason="忽略")
        all_ids = {mine, private, pending, own_project, admin_mine, admin_pending, other, archived}
        for who, expected in (("pm", {mine, own_project}), ("admin", {own_project, admin_mine}),
                              ("other-pm", {other, private})):
            ctx = self.ctx(who)
            result = await self.call("find_meetings", ctx)
            self.assertEqual(expected, {row["id"] for row in result["items"]})
            for forbidden in all_ids - expected:
                self.assertEqual("not_found", (await self.call("read_meeting", ctx, id=forbidden))["error"])
        admin_list = meetings.command(db.get_user("admin"), "/meeting list")
        self.assertIn("他项目周会", admin_list)
        self.assertIn("719 周会", admin_list)
        for ctx in (self.ctx("member"), self.ctx("pm", "group"), self.ctx("admin", "group")):
            self.assertFalse({"find_meetings", "read_meeting"} & {t.name for t in agent.offered_tools(ctx)})
        sub = self.ctx()
        sub.depth = 1
        sub.allowed = set(agent_tools.READ_ONLY_TOOLS)
        self.assertTrue({"find_meetings", "read_meeting"} <= {t.name for t in agent.offered_tools(sub)})

    async def test_an_oversized_card_still_returns_a_readable_meeting_reference(self):
        text = "行动内容" * 4000
        meeting_id = self.ingest(meeting_doc(actions=f"- [ ] 张三 | | {text}"))["meeting_id"]
        out = await self.call("find_meetings")
        self.assertEqual(1, out["total"])
        card = out["items"][0]
        self.assertEqual(meeting_id, card["id"])
        self.assertTrue(card["content_truncated"])
        self.assertEqual(1, card["actions_total"])
        self.assertIn("read_meeting", out["hint"])
        result = await self.call("read_meeting", id=meeting_id, section="行动项")
        self.assertIn(text, result["text"])

    async def test_read_sections_transcript_context_speaker_and_time(self):
        meeting_id, _ = self.delivery()
        db.add_org_unit("person", "张三", attributes={"aliases": ["老张"]})
        ctx = self.ctx()
        default = await self.call("read_meeting", ctx, id=meeting_id)
        for header in ("摘要", "决议", "行动项"):
            self.assertIn(f"## {header}", default["text"])
        self.assertNotIn("样品可能延期", default["text"])
        self.assertTrue(default["path"].endswith(".md"))
        self.assertEqual("- 确认发货数量", (await self.call("read_meeting", id=meeting_id, section="决议"))["text"])
        self.assertIn("原始材料", (await self.call("read_meeting", id=meeting_id, section="附件"))["text"])
        match = await self.call("read_meeting", id=meeting_id, query="样品 延期", speaker="老张")
        self.assertEqual([f"00:00:{i:02}" for i in range(3, 8)],
                         [line[1:9] for line in match["text"].splitlines()])
        self.assertEqual("feishu_minutes", match["sources"][0]["channel"])
        period = await self.call("read_meeting", id=meeting_id, section="逐字稿",
                                 from_time="00:00:05", to_time="00:00:06")
        self.assertEqual(2, len(period["text"].splitlines()))
        self.assertTrue(period["text"].startswith("[00:00:05]"))
        no_match = await self.call("read_meeting", id=meeting_id, query="延期", speaker="杜莹芳")
        self.assertEqual("", no_match["text"])
        alternate = await self.call("read_meeting", id=meeting_id, section="摘要", source_id=default["sources"][0]["id"])
        self.assertEqual("第二批样品的交付安排。", alternate["text"])
        self.assertEqual("not_found", (await self.call("read_meeting", id=meeting_id, source_id=999))["error"])
        self.assertIn(f"会议来源：\n{meeting_id} · 2026-11-28", agent.source_footer(ctx))

    async def test_read_pages_do_not_drop_even_a_single_very_long_line(self):
        content = '长发言\\"' * 9000
        meeting_id = self.ingest(meeting_doc(transcript=f"[00:00:09] 张三(S1)：{content}"))["meeting_id"]
        parts, offset = [], 0
        while offset is not None:
            page = await self.call("read_meeting", id=meeting_id, section="逐字稿", offset=offset)
            self.assertLessEqual(len(json.dumps(page, ensure_ascii=False)), 20_000)
            parts.append(page["text"])
            if page["next_offset"] is not None:
                self.assertGreater(page["next_offset"], offset)
            offset = page["next_offset"]
        self.assertGreater(len(parts), 1)
        self.assertEqual("[00:00:09] 张三(S1)：" + content, "".join(parts))

    async def test_system_prompt_overview_source_and_fabricated_ref(self):
        db.update_user("admin", project="719")
        meeting_id, _ = self.delivery()
        self.ingest(meeting_doc(token="pending", title="待分拣", project_hint=None))
        self.ingest(meeting_doc(token="admin-pending", title="管理员待分拣", project_hint=None),
                    uploader_open_id="admin")
        self.ingest(meeting_doc(token="other", title="他项目的会议", project_hint="other", start="2026-11-29"),
                    uploader_open_id="other-pm")
        ctx = self.ctx()
        with patch.object(agent, "today_date", return_value=date(2026, 12, 1)):
            script = [reply(calls=[("read_meeting", {"id": meeting_id, "section": "摘要"})]),
                      reply(f"会议{meeting_id}的摘要，误引M878。")]
            api = AsyncMock(side_effect=script)
            with patch.object(ai_client._client.chat.completions, "create", api):
                response = await ai_client.converse(history=[], user=ctx.user, role=ctx.role,
                                                    chat_id="chat", chat_type="p2p", project="719", sender_info="")
            system = api.await_args_list[0].kwargs["messages"][0]["content"]
            self.assertIn(f"会议：近 14 天 1 场，最近一场为 11-28 719 样品交付周会（{meeting_id}）；本人待分拣 1 场", system)
            self.assertNotIn("他项目的会议", system)
            self.assertIn(f"会议来源：\n{meeting_id} · 2026-11-28 719 样品交付周会", response.text)
            traces = db.get_agent_traces(response.turn_id)
            self.assertEqual(["M878"], json.loads(next(t["args"] for t in traces if t["tool"] == "__turn__"))["fabricated"])
            for who, chat_type in (("member", "p2p"), ("pm", "group"), ("admin", "p2p")):
                user = db.get_user(who)
                api = AsyncMock(return_value=reply("答复"))
                with patch.object(ai_client._client.chat.completions, "create", api):
                    await ai_client.converse(history=[], user=user, role=user["role"], chat_id="chat",
                                             chat_type=chat_type, project=user["project"], sender_info="")
                prompt = api.await_args.kwargs["messages"][0]["content"]
                if who == "admin":
                    self.assertIn(f"会议：近 14 天 1 场，最近一场为 11-28 719 样品交付周会（{meeting_id}）；本人待分拣 1 场", prompt)
                    self.assertNotIn("他项目的会议", prompt)
                    self.assertNotIn("系统注册用户", prompt)
                    self.assertNotIn("王五", prompt)
                else:
                    self.assertNotIn("会议：近 14 天", prompt)

    async def test_linked_action_is_written_only_by_card_and_saved_once(self):
        meeting_id, _ = self.delivery()
        result = await self.call("find_meetings")
        action_id = result["items"][0]["actions"][0]["meeting_item_id"]
        context = self.ctx()
        proposal = {"kind": "new_todo", "title": "提交报告", "owner": "张三", "meeting_item_id": action_id}
        out = await self.call("propose_ledger_changes", context, items=[proposal, proposal])
        self.assertEqual(1, out["accepted"])
        self.assertEqual(1, len(out["rejected"]))
        self.assertEqual(0, db.query_todos("719")["total"])
        for chat in ("chat", "retry-chat"):
            candidates.submit(chat, "719", "pm", context.proposals)
        # The same meeting action asked about in two chats is one queued change, shown on both cards.
        first, second = candidates.chat_batch("chat"), candidates.chat_batch("retry-chat")
        self.assertEqual(1, len(first))
        self.assertEqual([], second)
        queued = first[0]["id"]
        with patch.object(db, "set_meeting_action_todo", side_effect=RuntimeError("rollback")):
            click = await main._handle_card_trigger({"operator": {"open_id": "pm"}, "action": {"value": {
                "action": "candidate_approve", "id": queued, "ids": [queued]}}})
        self.assertEqual("error", click["toast"]["type"])
        self.assertEqual(0, db.query_todos("719")["total"])
        self.assertEqual("pending", db.get_candidate(queued)["status"])
        for who, action, expected in (("other-pm", "candidate_approve", "error"),
                                      ("pm", "candidate_approve", "success"),
                                      ("pm", "candidate_approve_all", "info")):  # 本页已没有待审的
            card = await main._handle_card_trigger(
                {"operator": {"open_id": who}, "action": {"value": {"action": action, "id": queued, "ids": [queued]}}})
            self.assertEqual(expected, card["toast"]["type"])
        self.assertEqual(1, db.query_todos("719")["total"])
        detail = meetings.card(int(meeting_id[1:]))
        todo_id = next(item["todo_id"] for item in detail["items"] if item["id"] == action_id)
        self.assertIsNotNone(todo_id)
        after = await self.call("find_meetings")
        self.assertEqual(f"#T{todo_id}", after["items"][0]["actions"][0]["todo"])
        duplicate = await self.call("propose_ledger_changes", items=[proposal])
        self.assertEqual(0, duplicate["accepted"])
        self.assertIn(f"#T{todo_id}", duplicate["rejected"][0]["reason"])

    async def test_proposal_rejects_invisible_meeting_action(self):
        result = self.ingest(meeting_doc(visibility="personal"), uploader_open_id="other-pm")
        action_id = next(item["id"] for item in db.list_meeting_items(int(result["meeting_id"][1:]))
                         if item["kind"] == "action")
        out = await self.call("propose_ledger_changes", items=[
            {"kind": "new_todo", "title": "不可见", "meeting_item_id": action_id}])
        self.assertEqual(0, out["accepted"])
        self.assertIn("可引用", out["rejected"][0]["reason"])
