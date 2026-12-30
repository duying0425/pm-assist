"""Deterministic harness tests with a scripted fake model.

These verify the loop and its boundaries (every call answered, permissions, budgets, sources,
history), not answer quality. Answer quality is measured by replaying `evals/` with the real model.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import time
import unittest
from unittest.mock import AsyncMock, patch

from support import NAS, ai_client, bind, main, reply, setup_world, tool_messages, write
import agent
import agent_tools
import agent_work
import candidates
import chat as chat_mod
import claims
import db
import workspace


def sent_time_prefix(created_at: str) -> str:
    """conversations.created_at is UTC; the replay shows Beijing time."""
    beijing_time = datetime.fromisoformat(created_at).replace(tzinfo=timezone.utc).astimezone(workspace.SHANGHAI)
    return f"〔发送时间 {beijing_time:%Y-%m-%d %H:%M}〕\n"


class AgentHarnessTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        bind(self)

    def ask(self, script, text="问题", who="pm", chat="chat", chat_type="p2p", history=None, project="719"):
        user = db.get_user(who)
        messages = history if history is not None else [{"role": "user", "content": text}]
        api = AsyncMock(side_effect=script)
        with patch.object(ai_client._client.chat.completions, "create", api):
            result = asyncio.run(ai_client.converse(history=messages, user=user, role=user["role"], chat_id=chat,
                                                    chat_type=chat_type, project=project,
                                                    sender_info=chat_mod.sender_info(user)))
        return result, api

    @staticmethod
    def tools_offered(api, index=0):
        return {t["function"]["name"] for t in api.await_args_list[index].kwargs.get("tools", [])}

    def test_search_results_reach_the_model_and_history_resolves_second_file(self):
        write(self, "02每日/1126/乙-周会纪要.md", "# 周会\n样品延期一周。")
        write(self, "02每日/1126/甲-沟通.md", "# 沟通\n杜莹芳周五前发测试报告。")
        write(self, "无关.txt", "无关文件的正文")
        found, api = self.ask([reply(calls=[("find_files", {"query": "1126"})]),
                               reply("找到两份：\n1. 02每日/1126/乙-周会纪要.md\n2. 02每日/1126/甲-沟通.md")],
                              "找一下 1126 的材料")
        result = list(tool_messages(api.await_args_list[1].kwargs["messages"]).values())[0]
        paths = [i["path"] for i in result["items"]]
        self.assertIn("02每日/1126/甲-沟通.md", paths)
        self.assertNotIn("无关.txt", paths)
        self.assertTrue(all(i.get("path_date", "").endswith("-11-26") for i in result["items"] if i["type"] == "file"))
        self.assertEqual(next(i for i in result["items"] if i["path"].endswith("纪要.md"))["title"], "周会")
        self.assertNotIn(workspace.FILE_SOURCE, found.text)  # only searched, nothing read
        self.assertTrue(found.used_files)
        self.assertIn("find_files(1126)", found.trace)
        self.assertNotIn("1. ", found.trace)  # tool order must not compete with the order shown to the user

        question = db.add_message("chat", "user", "找一下 1126 的材料", project="719")
        db.add_message("chat", "assistant", found.text, project=found.project, uses_files=found.used_files,
                       trace=found.trace, after_id=question)
        db.add_message("chat", "user", "第二份说了什么", project="719")
        history, context = agent.history_messages("chat", db.get_user("pm"), 20)
        self.assertNotIn(agent.NOTE_MARK, history[1]["content"])  # traces stay out of the model's own words
        self.assertIn("最近几轮的工具记录", context)
        self.assertIn("find_files(1126)", context)
        second, api = self.ask([reply(calls=[("read_document", {"path": "02每日/1126/甲-沟通.md"})]),
                                reply("杜莹芳需要在周五前发测试报告。")], history=history)
        sent = api.await_args_list[0].kwargs["messages"]
        self.assertIn("02每日/1126/甲-沟通.md", sent[2]["content"])  # earlier reply + trace in history
        body = list(tool_messages(api.await_args_list[1].kwargs["messages"]).values())[0]
        self.assertEqual(body["text"], "# 沟通\n杜莹芳周五前发测试报告。")
        self.assertTrue(second.text.endswith(workspace.FILE_SOURCE + "\n02每日/1126/甲-沟通.md"))
        self.assertIn("杜莹芳需要在周五前发测试报告。", second.text)  # model wording kept

    def test_arguments_are_tolerated_and_errors_name_the_field(self):
        write(self, "1126/a.md", "x")
        _, api = self.ask([reply(calls=[("find_files", {"query": "1126", "goal": "answer", "limit": "5"}),
                                        ("query_todos", {"status": "bogus"})]),
                           reply("好的")])
        results = list(tool_messages(api.await_args_list[1].kwargs["messages"]).values())
        self.assertIn("已忽略未知参数 goal", results[0]["warnings"])
        self.assertTrue(results[0]["ok"])
        self.assertEqual(results[1]["error"], "invalid_argument")
        self.assertIn("status", results[1]["message"])
        self.assertIn("open", results[1]["next"])

    def test_every_call_is_answered_and_extra_calls_are_skipped(self):
        calls = [("query_facts", {"keyword": f"k{i}"}) for i in range(10)] + [("no_such_tool", {})]
        _, api = self.ask([reply(calls=calls), reply("完成")])
        messages = api.await_args_list[1].kwargs["messages"]
        answered = tool_messages(messages)
        self.assertEqual(len(answered), 11)
        statuses = [r.get("error") for r in answered.values()]
        self.assertEqual(statuses.count("skipped_budget"), 3)
        self.assertEqual(sum(1 for r in answered.values() if r["ok"]), 8)

    def test_unknown_tool_lists_available_tools(self):
        _, api = self.ask([reply(calls=[("project_todo", {"id": "1"})]), reply("好")])
        result = list(tool_messages(api.await_args_list[1].kwargs["messages"]).values())[0]
        self.assertEqual(result["error"], "unknown_tool")
        self.assertIn("query_todos", result["next"])

    def test_paths_projects_and_sensitive_exclusions(self):
        write(self, "personal/secret.md", "私人机密内容")
        write(self, "财务/预算.md", "预算机密内容")
        write(self, "README.md", "公开内容")
        workspace.command("admin", "/workspace exclude 719 add 财务")
        script = [reply(calls=[("find_files", {"query": "md"}),
                               ("read_document", {"path": "personal/secret.md"}),
                               ("read_document", {"path": "财务/预算.md"}),
                               ("read_document", {"path": "../719/README.md"}),
                               ("read_document", {"path": "/etc/passwd"}),
                               ("read_document", {"path": "README.md", "project": "other"}),
                               ("list_directory", {"path": "财务"})]),
                  reply("只找到公开资料。")]
        result, api = self.ask(script)
        results = list(tool_messages(api.await_args_list[1].kwargs["messages"]).values())
        self.assertEqual([i["path"] for i in results[0]["items"]], ["README.md"])
        self.assertEqual([r.get("error") for r in results[1:]],
                         ["excluded", "excluded", "outside_project", "outside_project", "no_permission", "excluded"])
        self.assertTrue(all(r["message"] for r in results[1:]))
        everything = str(api.await_args_list)
        self.assertNotIn("机密内容", everything)
        self.assertNotIn(workspace.FILE_SOURCE, result.text)
        for path in ("personal/secret.md", "财务/预算.md"):
            with self.assertRaises(workspace.WorkspaceError):
                workspace.command("pm", "/workspace read 719 " + path)
        self.assertNotIn("财务", workspace.command("pm", "/workspace ls 719 ."))

    def test_model_read_switch_controls_file_tools(self):
        workspace.command("admin", "/workspace model 719 off")
        _, api = self.ask([reply("只能查台账。")])
        self.assertNotIn("find_files", self.tools_offered(api))
        self.assertIn("query_todos", self.tools_offered(api))
        self.assertIn("719（无可读项目目录）", api.await_args_list[0].kwargs["messages"][0]["content"])
        workspace.command("admin", "/workspace model 719 on")
        _, api = self.ask([reply("好")])
        self.assertIn("find_files", self.tools_offered(api))

    def test_round_budget_forces_a_final_answer(self):
        db.set_setting("agent_max_rounds", "2")
        _, api = self.ask([reply(calls=[("query_facts", {})]), reply(calls=[("query_todos", {})]),
                           reply("根据已有结果作答。")])
        last = api.await_args_list[2].kwargs
        self.assertEqual(last["tool_choice"], "none")
        self.assertIn("上限", last["messages"][-1]["content"])

    def test_older_tool_results_are_compacted_before_the_window_fills(self):
        db.set_setting("model_context_tokens", "10000")
        write(self, "a.md", "甲" * 5000)
        write(self, "b.md", "乙" * 5000)
        result, api = self.ask([reply(calls=[("read_document", {"path": "a.md"})], usage=100),
                                reply(calls=[("read_document", {"path": "b.md"})], usage=3700),
                                reply("两份都读完了。", usage=4000)])
        third = api.await_args_list[2].kwargs["messages"]
        tools = [json.loads(m["content"]) for m in third if m["role"] == "tool"]
        self.assertTrue(tools[0].get("compacted"))
        self.assertEqual(tools[0]["path"], "a.md")
        self.assertEqual(tools[1]["text"], "乙" * 5000)
        self.assertEqual(len([m for m in third if m["role"] == "tool"]), 2)  # pairing intact
        self.assertTrue(result.text.endswith("a.md\nb.md"))

    def test_group_chat_and_member_scopes(self):
        _, api = self.ask([reply(calls=[("query_facts", {"project": "other"})]), reply("不行")],
                          chat_type="group")
        offered = self.tools_offered(api)
        self.assertFalse(offered & {"find_files", "read_document", "search_text", "list_directory"})
        self.assertNotIn("query_todos", offered)  # 群聊里 PM 也按成员视角
        denied = list(tool_messages(api.await_args_list[1].kwargs["messages"]).values())[0]
        self.assertEqual(denied["error"], "no_permission")
        db.add_fact("risk", "样品风险", "延期", project="719")
        milestone = db.add_fact("milestone", "样品交付", "12 月", project="719", due_date="2026-12-12")
        _, api = self.ask([reply(calls=[("query_facts", {"type": "risk"}), ("query_facts", {"type": "milestone"})]),
                           reply("只能看里程碑")], who="member")
        self.assertEqual(self.tools_offered(api), {"query_facts", "query_people", "search_conversations",
                                                   "read_conversation"})
        risk, schedule = tool_messages(api.await_args_list[1].kwargs["messages"]).values()
        self.assertEqual(risk["error"], "no_permission")
        self.assertEqual([i["id"] for i in schedule["items"]], [milestone])

    def test_bound_admin_private_loop_has_pm_scope(self):
        db.update_user("admin", project="719")
        user = db.get_user("admin")
        ctx = agent.Ctx(user=user, role=user["role"], project="719")
        self.assertEqual(("pm", "719"), (ctx.role, ctx.user["project"]))
        self.assertEqual(["719（目录可读）"], agent_tools.visible_projects(ctx))
        self.assertEqual("super_admin", user["role"])
        pm = db.get_user("pm")
        pm_ctx = agent.Ctx(user=pm, role=pm["role"], project="other", scope_project="other")
        self.assertIs(pm, pm_ctx.user)  # a PM cannot borrow a task project
        self.assertEqual("719", pm_ctx.project)
        calls = [(tool, {"project": "other"}) for tool in
                 ("find_files", "query_todos", "find_meetings", "query_people")]
        calls += [("workspace_status", {"project": "719"})]
        _, api = self.ask([reply(calls=calls), reply("只能查 719。")], who="admin")
        denied = list(tool_messages(api.await_args_list[1].kwargs["messages"]).values())
        self.assertEqual(["no_permission"] * 4, [r["error"] for r in denied[:4]])
        self.assertTrue(denied[4]["bound"])
        self.assertNotIn("directory", denied[4])
        prompt = api.await_args_list[0].kwargs["messages"][0]["content"]
        self.assertIn("项目经理PM-管理员（719项目", prompt)
        for forbidden in ("可查询所有项目", "数据库主要表结构", "最高权限", "全局视图"):
            self.assertNotIn(forbidden, prompt)
        people_tool = next(t["function"] for t in api.await_args_list[0].kwargs["tools"]
                           if t["function"]["name"] == "query_people")
        self.assertNotIn("全部项目", people_tool["description"])

    def test_reloading_admin_on_tool_call_keeps_this_turns_scope(self):
        db.update_user("admin", project="719")
        write(self, "纪要.md", "719 项目纪要")

        steps = iter([
            ({"project": "other"}, reply(calls=[("read_document", {"path": "纪要.md"}),
                                               ("query_todos", {"project": "other"})])),
            ({"status": "inactive"}, reply(calls=[("query_people", {})])),
            ({}, reply("查询结束。")),
        ])

        def model_reply(**kwargs):
            changes, response = next(steps)
            if changes:
                db.update_user("admin", **changes)
            return response

        _, api = self.ask(model_reply, who="admin")
        results = tool_messages(api.await_args_list[-1].kwargs["messages"])
        self.assertEqual("719 项目纪要", results["call-0-read_document"]["text"])
        self.assertEqual("no_permission", results["call-1-query_todos"]["error"])
        self.assertEqual("no_permission", results["call-0-query_people"]["error"])

    def test_admin_in_a_group_gets_what_a_pm_of_the_same_project_gets(self):
        db.update_user("admin", project="719")
        db.set_chat_binding("chat", "other")
        db.add_fact("milestone", "他项目交付", "", project="other", due_date="2099-12-01")
        db.add_todo("他项目待办", project="other")
        seen = {}
        for who in ("pm", "admin"):
            _, api = self.ask([reply(calls=[("query_facts", {}), ("query_facts", {"project": "other"}),
                                            ("query_facts", {"project": "719"})]),
                               reply("答复")], who=who, chat_type="group", project="other")
            prompt = api.await_args_list[0].kwargs["messages"][0]["content"]
            seen[who] = (self.tools_offered(api), "他项目交付" in prompt,
                         json.dumps(list(tool_messages(api.await_args_list[1].kwargs["messages"]).values()),
                                    ensure_ascii=False, sort_keys=True))
        self.assertEqual(seen["pm"], seen["admin"])
        self.assertIn("no_permission", seen["admin"][2])  # the group binding still limits both to other

    def test_unbound_admin_gets_no_project_data(self):
        self.assertIsNone(main._resolve_project("chat", db.get_user("admin"), "p2p"))
        db.add_fact("milestone", "保留项目里程碑", "", project="默认", due_date="2099-12-01")
        db.add_fact("milestone", "他项目里程碑", "", project="other", due_date="2099-12-01")
        db.add_todo("他项目待办正文", project="other")
        db.set_setting("agent_context", "full")
        _, api = self.ask([reply(calls=[("query_todos", {}), ("query_facts", {"project": "other"})]),
                           reply("你还没有绑定项目。")], who="admin", project=None)
        prompt = api.await_args_list[0].kwargs["messages"][0]["content"]
        self.assertIn("还没有绑定项目", prompt)
        for text in ("保留项目里程碑", "他项目里程碑", "他项目待办正文", "默认项目："):
            self.assertNotIn(text, prompt)
        results = list(tool_messages(api.await_args_list[1].kwargs["messages"]).values())
        self.assertEqual(["not_bound", "not_bound"], [r["error"] for r in results])
        self.assertIn("/start", results[0]["message"])

    def test_unbound_member_project_commands_and_menus_ask_to_bind(self):
        db.update_user("member", project="")
        member = db.get_user("member")
        self.assertTrue(main.access.is_unbound(main._resolve_project("chat", member, "p2p")))
        db.add_fact("milestone", "他项目里程碑", "", project="other", due_date="2099-12-01")
        sent = []
        send = AsyncMock(side_effect=lambda chat, reply, *a, **k: sent.append(reply))
        with patch.object(main.feishu, "send_reply", send), patch.object(main.feishu, "send_reply_to_user", send):
            asyncio.run(main._handle_bot_menu({"event_key": "view_schedule",
                                               "operator": {"operator_id": {"open_id": "member"}}}))
        self.assertTrue(sent)
        self.assertIn("还没有绑定项目", str(sent[-1]))
        self.assertNotIn("他项目里程碑", str(sent))

    def test_ledger_queries_filter_and_report_totals(self):
        a = db.add_todo("发测试报告", owner="杜莹芳", due_date="2026-11-27", project="719")
        b = db.add_todo("确认样品", owner="杜莹芳", due_date="2026-12-20", project="719")
        db.add_todo("别人的事", owner="王五", due_date="2026-11-27", project="719")
        db.add_todo("其他项目", owner="杜莹芳", project="other")
        done = db.add_todo("已完成", owner="杜莹芳", project="719")
        db.update_todo(done, status="done")
        _, api = self.ask([reply(calls=[("query_todos", {"owner": "杜莹芳"}),
                                        ("query_todos", {"owner": "杜莹芳", "due_to": "2026-11-30"}),
                                        ("query_todos", {"id": f"#T{done}"})]), reply("好")])
        mine, due, single = tool_messages(api.await_args_list[1].kwargs["messages"]).values()
        self.assertEqual(mine["total"], 2)
        self.assertEqual({i["id"] for i in mine["items"]}, {a, b})
        self.assertEqual([i["id"] for i in due["items"]], [a])
        self.assertEqual(single["items"][0]["status"], "done")

    def test_proposals_are_checked_and_nothing_is_written(self):
        todo = db.add_todo("发报告", project="719")
        before = len(db.list_todos(status=None))
        result, api = self.ask([
            reply(calls=[("propose_ledger_changes", {"items": [
                {"kind": "update_todo", "id": 9999, "field": "status", "value": "done"},
                {"kind": "new_todo", "title": "整理纪要", "owner": "杜莹芳", "due_date": "2026/12/05"}]})]),
            reply(calls=[("propose_ledger_changes", {"items": [
                {"kind": "update_todo", "id": todo, "field": "status", "value": "done"}]})]),
            reply("已生成确认卡片，请在卡片上确认。")])
        first = list(tool_messages(api.await_args_list[1].kwargs["messages"]).values())[0]
        self.assertEqual(first["accepted"], 1)
        self.assertIn("9999", first["rejected"][0]["reason"])
        self.assertEqual(len(result.proposals), 2)
        self.assertEqual(result.proposals[0]["due_date"], "2026-12-05")
        self.assertEqual(result.proposal_project, "719")
        self.assertEqual(len(db.list_todos(status=None)), before)
        candidates.submit("chat", result.proposal_project, "pm", result.proposals)
        queued = candidates.chat_batch("chat")
        self.assertEqual([(c["target_type"], c["op"], c["status"]) for c in queued],
                         [("todo", "add", "pending"), ("todo", "update", "pending")])
        self.assertEqual(len(db.list_todos(status=None)), before)

    def test_ask_user_ends_tool_use(self):
        result, api = self.ask([reply(calls=[("ask_user", {"question": "哪个项目？", "options": ["719", "other"]})]),
                                reply("需要先确认项目。")])
        self.assertEqual(api.await_args_list[1].kwargs["tool_choice"], "none")
        self.assertEqual(result.clarify, {"q": "哪个项目？", "opts": ["719", "other"]})

    def test_delegate_runs_a_fresh_read_only_subagent(self):
        db.update_user("admin", project="719")
        write(self, "会议/1128.md", "# 周会\n决定样品延期。")
        result, api = self.ask([
            reply(calls=[("delegate", {"task": "总结 会议/1128.md 的决定"})]),
            reply(calls=[("read_document", {"path": "会议/1128.md"}), ("query_todos", {"project": "other"})]),
            reply("决定：样品延期（会议/1128.md）"),
            reply("周会决定样品延期。")],
            who="admin",
            history=[{"role": "user", "content": "之前的问题"}, {"role": "assistant", "content": "之前的回答"},
                     {"role": "user", "content": "总结 1128 的会议"}])
        sub_first = api.await_args_list[1].kwargs
        self.assertEqual([m["role"] for m in sub_first["messages"]], ["system", "user"])
        self.assertNotIn("之前的回答", str(sub_first["messages"]))
        sub_tools = {t["function"]["name"] for t in sub_first["tools"]}
        self.assertFalse(sub_tools & {"delegate", "propose_ledger_changes", "ask_user", "start_background_task"})
        denied = tool_messages(api.await_args_list[2].kwargs["messages"])["call-1-query_todos"]
        self.assertEqual("no_permission", denied["error"])
        report = list(tool_messages(api.await_args_list[3].kwargs["messages"]).values())[0]
        self.assertIn("样品延期", report["report"])
        self.assertEqual(report["read"], ["会议/1128.md"])
        self.assertTrue(result.text.endswith("会议/1128.md"))
        depths = {row["depth"] for row in db.get_agent_traces(result.turn_id)}
        self.assertEqual(depths, {0, 1})

    def test_skills_load_on_demand_and_stale_plans_get_a_reminder(self):
        script = [reply(calls=[("load_skill", {"name": "compare"}),
                               ("update_plan", {"steps": [{"step": "读甲", "status": "in_progress"},
                                                          {"step": "读乙", "status": "pending"}]})]),
                  reply(calls=[("query_facts", {})]), reply(calls=[("query_facts", {})]),
                  reply(calls=[("query_facts", {})]), reply("完成")]
        _, api = self.ask(script)
        system = api.await_args_list[0].kwargs["messages"][0]["content"]
        self.assertIn("compare：", system)
        skill = list(tool_messages(api.await_args_list[1].kwargs["messages"]).values())[0]
        self.assertIn("按议题对齐", skill["content"])
        reminder = api.await_args_list[4].kwargs["messages"][-1]["content"]
        self.assertIn("计划中还有未完成的步骤", reminder)
        self.assertIn("读乙", reminder)

    def test_audit_trace_has_no_document_text(self):
        write(self, "机密.md", "唯一正文标记XYZ")
        result, _ = self.ask([reply(calls=[("read_document", {"path": "机密.md"})]), reply("读完了")])
        rows = db.get_agent_traces(result.turn_id)
        self.assertEqual([r["tool"] for r in rows], ["read_document", "__turn__"])
        self.assertIn("机密.md", rows[0]["args"])
        self.assertGreater(rows[0]["result_chars"], 0)
        self.assertNotIn("唯一正文标记XYZ", json.dumps(rows, ensure_ascii=False))
        self.assertIn("机密.md", main._handle_admin_trace([]))

    def test_dates_and_full_text_search(self):
        old = write(self, "其他/会议纪要.md", "李四：样品延期一周。")
        stamp = time.mktime((2026, 11, 20, 12, 0, 0, 0, 0, -1))
        os.utime(old, (stamp, stamp))
        write(self, "02每日/1126/逐字稿.md", "[00:12:05] 李四(S2)：样品要延期。\n[00:13:00] 张三(S1)：收到。")
        _, api = self.ask([reply(calls=[("find_files", {"date_from": "2026-11-26", "date_to": "2026-11-26"}),
                                        ("find_files", {"date_from": "2026-11-19", "date_to": "2026-11-21",
                                                        "kind": "markdown"}),
                                        ("search_text", {"pattern": "延期"}),
                                        ("find_files", {"date_from": "上周"}),
                                        ("list_directory", {"path": "./02每日/1126/"})]), reply("好")])
        by_path_date, by_mtime, grep, bad_date, listing = tool_messages(
            api.await_args_list[1].kwargs["messages"]).values()
        self.assertEqual([i["path"] for i in listing["items"]], ["02每日/1126/逐字稿.md"])
        self.assertIn("02每日/1126/逐字稿.md", [i["path"] for i in by_path_date["items"]])
        self.assertEqual([i["path"] for i in by_mtime["items"]], ["其他/会议纪要.md"])
        self.assertEqual({(h["path"], h["line"]) for h in grep["hits"]},
                         {("其他/会议纪要.md", 1), ("02每日/1126/逐字稿.md", 1)})
        self.assertEqual(bad_date["error"], "invalid_argument")
        self.assertIn("date_from", bad_date["message"])


class ConversationFlowTests(unittest.TestCase):
    """Through main._agent_turn: history, late replies, cards and permission changes."""

    def setUp(self):
        setup_world(self)
        bind(self)
        self.sent = []

        async def send_reply(chat_id, content, *args):
            self.sent.append(content)
        self.enterContext(patch.object(main.feishu, "send_card_return_id", AsyncMock(return_value="msg")))
        self.enterContext(patch.object(main.feishu, "update_message_card", AsyncMock(return_value=True)))
        self.enterContext(patch.object(main.feishu, "send_reply", send_reply))

    def turn(self, text, script, who="pm", chat="chat", chat_type="p2p"):
        user = db.get_user(who)
        project = main._resolve_project(chat, user, chat_type)
        question = db.add_message(chat, "user", text, project=project or "")
        self.api = AsyncMock(side_effect=script)
        with patch.object(ai_client._client.chat.completions, "create", self.api), \
                patch.object(ai_client, "compact_history", AsyncMock()):
            asyncio.run(main._agent_turn(chat, chat_type, user, project, text, question))
        return main.feishu.update_message_card.await_args.args[1]

    def test_history_keeps_reply_and_trace_and_respects_current_access(self):
        write(self, "纪要.md", "杜莹芳负责发报告。")
        card = self.turn("纪要里我要做什么", [reply(calls=[("read_document", {"path": "纪要.md"})]),
                                         reply("你负责发报告。")])
        self.assertFalse(card["config"]["enable_forward"])
        rows = db.get_history_rows("chat", 10)
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        self.assertEqual((rows[1]["project"], rows[1]["uses_files"]), ("719", 1))
        self.assertIn("read_document(纪要.md)", rows[1]["trace"])
        self.assertNotIn("杜莹芳负责发报告", rows[1]["trace"])
        self.assertEqual(len(agent.history_messages("chat", db.get_user("pm"), 20)[0]), 2)
        workspace.command("admin", "/workspace model 719 off")
        self.assertEqual([m["role"] for m in agent.history_messages("chat", db.get_user("pm"), 20)[0]], ["user"])
        workspace.command("admin", "/workspace model 719 on")
        db.update_user("pm", project="other")
        self.assertEqual(agent.history_messages("chat", db.get_user("pm"), 20)[0], [])

    def test_history_replays_each_user_send_time_before_merging(self):
        first_time = "2026-12-01 17:14:30"
        second_time = "2026-12-01 17:16:45"
        answer = db.add_message("chat", "assistant", "旧答复", project="719")
        first = db.add_message("chat", "user", "先问一个问题", project="719")
        second = db.add_message("chat", "user", "再补充一句", project="719")
        with db.get_conn() as conn:
            conn.executemany("UPDATE conversations SET created_at=? WHERE id=?", [
                ("2026-12-01 13:42:00", answer), (first_time, first), (second_time, second),
            ])

        history, _ = agent.history_messages("chat", db.get_user("pm"), 20)
        expected_user_content = (
            f"{sent_time_prefix(first_time)}先问一个问题\n\n"
            f"{sent_time_prefix(second_time)}再补充一句"
        )
        self.assertEqual(history, [
            {"role": "assistant", "content": "旧答复"},
            {"role": "user", "content": expected_user_content},
        ])
        self.assertEqual([row["content"] for row in db.get_history_rows("chat", 20)],
                         ["旧答复", "先问一个问题", "再补充一句"])

    def test_send_time_is_utc_in_storage_and_beijing_in_replay(self):
        # The live table defaults to CURRENT_TIMESTAMP; the replay must not depend on the process TZ.
        before = datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None)
        question = db.add_message("chat", "user", "现在几点", project="719")
        stored = datetime.fromisoformat(db.get_history_rows("chat", 1)[0]["created_at"])
        self.assertLessEqual(abs(stored - before), timedelta(seconds=5))
        with db.get_conn() as conn:
            conn.execute("UPDATE conversations SET created_at=? WHERE id=?", ("2026-12-01 09:14:27", question))
        history, _ = agent.history_messages("chat", db.get_user("pm"), 20)
        self.assertEqual(history, [{"role": "user", "content": "〔发送时间 2026-12-01 17:14〕\n现在几点"}])

    def test_history_replays_plain_user_content_when_send_time_is_unusable(self):
        question = db.add_message("chat", "user", "问题", project="719")
        for created_at in ("", "无效时间"):
            with self.subTest(created_at=created_at):
                with db.get_conn() as conn:
                    conn.execute("UPDATE conversations SET created_at=? WHERE id=?", (created_at, question))
                history, _ = agent.history_messages("chat", db.get_user("pm"), 20)
                self.assertEqual(history, [{"role": "user", "content": "问题"}])

    def test_admin_history_replays_only_own_project(self):
        db.update_user("admin", project="719")
        other_id = db.add_message("chat", "assistant", "他项目旧答复", project="other", trace="他项目工具轨迹")
        db.save_window_summary(db.current_session("chat"), "719", "他项目旧摘要", other_id, ["other"], False, None)
        db.add_message("chat", "assistant", "旧全量答复")
        db.add_message("chat", "assistant", "本人项目旧答复", project="719")
        db.set_setting("max_history", "3")
        self.turn("继续讨论", [reply("新答复")], who="admin")
        messages = self.api.await_args_list[0].kwargs["messages"]
        question = db.get_history_rows("chat", 2)[0]
        # Rows without a project tag replay as before; only the other project's row and summary are dropped.
        self.assertEqual(messages[1:], [
            {"role": "assistant", "content": "旧全量答复\n\n本人项目旧答复"},
            {"role": "user", "content": sent_time_prefix(question["created_at"]) + "继续讨论"},
        ])
        self.assertNotIn("他项目旧摘要", messages[0]["content"])
        db.set_setting("max_history", "10")
        self.turn("继续讨论", [reply("新答复")], who="admin")
        sent = str(self.api.await_args_list[0].kwargs["messages"])
        self.assertNotIn("他项目旧答复", sent)
        self.assertNotIn("他项目工具轨迹", sent)

    def test_late_reply_after_clear_is_not_written(self):
        def clear_then_answer(**kwargs):
            db.end_session("chat")
            return reply("迟到的答复")
        self.turn("问题", clear_then_answer)
        self.assertEqual(db.get_history_rows("chat", 10), [])

    def test_proposals_become_a_confirmation_card_without_writes(self):
        count = len(db.list_todos(status=None))
        self.turn("把整理纪要记成待办", [
            reply(calls=[("propose_ledger_changes", {"items": [{"kind": "new_todo", "title": "整理纪要"}]})]),
            reply("已生成确认卡片，请确认。")])
        self.assertEqual(len(db.list_todos(status=None)), count)
        pending = candidates.chat_batch("chat")
        self.assertEqual([(c["payload"]["kind"], c["payload"]["title"], c["project"]) for c in pending],
                         [("new_todo", "整理纪要", "719")])
        self.assertTrue(any(isinstance(c, dict) for c in self.sent))

    def test_schedule_is_proposed_confirmed_and_fired_as_a_turn(self):
        from datetime import datetime
        db.update_user("admin", project="719")
        rule = agent_work.parse_rule({"type": "weekly", "weekday": 5, "time": "17:00"})
        self.assertEqual(agent_work.next_run(rule, datetime(2026, 11, 30, 9, 0)), datetime(2026, 12, 4, 17, 0))
        self.assertEqual(agent_work.next_run(agent_work.parse_rule({"type": "workdays", "time": "09:00"}),
                                             datetime(2026, 12, 4, 10, 0)), datetime(2026, 12, 7, 9, 0))
        self.assertIsNone(agent_work.next_run({"type": "once", "at": "2026-01-01 09:00"}, datetime(2026, 11, 30)))
        with self.assertRaises(workspace.WorkspaceError):
            agent_work.parse_rule({"type": "weekly", "time": "17:00"})
        self.turn("每周五五点提醒我看本周到期的待办", [
            reply(calls=[("schedule_task", {"prompt": "列出本周到期的待办", "when": {"type": "weekly", "weekday": 5,
                                                                                 "time": "17:00"}})]),
            reply("已生成定时任务建议，请在卡片上确认。")], who="admin")
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM agent_schedules").fetchone()[0], 0)
        pending = candidates.chat_batch("chat")
        self.assertEqual(pending[0]["payload"]["kind"], "new_schedule")
        refused = candidates.handle_card({"action": "candidate_approve", "id": pending[0]["id"]}, "pm")
        self.assertEqual("error", refused["toast"]["type"])  # a scheduled task belongs to who asked for it
        candidates.handle_card({"action": "candidate_approve", "id": pending[0]["id"]}, "admin")
        self.assertIn("每周五 17:00", agent_work.remind_command("admin", "/remind list"))
        with db.get_conn() as conn:
            conn.execute("UPDATE agent_schedules SET next_run='2026-01-01 00:00'")
        script = AsyncMock(side_effect=[reply(calls=[("query_todos", {"due_to": "2026-12-06"}),
                                                     ("query_todos", {"project": "other"})]),
                                        reply("本周到期 0 条。")])
        with patch.object(ai_client._client.chat.completions, "create", script), \
                patch.object(ai_client, "compact_history", AsyncMock()):
            asyncio.run(main._run_due_schedules())
        rows = db.get_history_rows("chat", 10)
        self.assertTrue(rows[-2]["content"].startswith("〔定时任务 #1〕"))
        self.assertEqual(rows[-1]["content"], "本周到期 0 条。")
        own, other = tool_messages(script.await_args_list[1].kwargs["messages"]).values()
        self.assertEqual("719", own["project"])
        self.assertEqual("no_permission", other["error"])
        with db.get_conn() as conn:
            self.assertGreater(conn.execute("SELECT next_run FROM agent_schedules").fetchone()[0], "2026-01-01 00:00")
        self.assertIn("已取消", agent_work.remind_command("admin", "/remind cancel 1"))
        self.assertIn("暂无", agent_work.remind_command("admin", "/remind list"))
        self.turn("每天提醒我", [reply("群里不能建定时任务。")], chat="group-chat", chat_type="group")
        offered = {t["function"]["name"] for t in self.api.await_args.kwargs["tools"]}
        self.assertNotIn("schedule_task", offered)
        self.assertNotIn("query_todos", offered)  # 群聊按成员视角，不给待办

    def test_execution_claim_hint_only_for_first_person_claims(self):
        for text in ("11-28 周会已确认调整为 12-12", "文件此后已更新", "已生成确认卡片，请确认"):
            self.assertEqual(chat_mod.sanitize_execution_claims(text), text)
        for text in ("我已经帮你记录好了", "已为你保存这条待办", "已写入台账", "我会记住"):
            self.assertIn("提示", chat_mod.sanitize_execution_claims(text))

    def test_what_counts_as_saying_it_was_done(self):
        for text in ("记下了：甲是接口人。", "三件都记下了。", "好的，已经帮你关掉了", "已发出三张待审建议卡：", "确认卡已经发出",
                     "已给你发了一张确认卡片", "我已经帮你记录好了"):
            self.assertTrue(claims.this_turn(text), text)
        for text in ("系统中已有王海。", "会上说周四寄，已经改好了包装。", "还没有发卡片", "要记的话点一下卡片", "客户已发出样品，周四到",
                     "有要更新的会发卡片问你", "报价单已经发给客户", "三件都没有记下来"):
            self.assertFalse(claims.this_turn(text), text)

    def test_a_card_it_never_sent_is_not_claimed(self):
        said = "已发出两张待审建议卡，点「入库」就行。"
        self.turn("记一下寄样品", [reply(said), reply(calls=[("propose_ledger_changes", {"items": [
            {"kind": "new_todo", "title": "寄样品"}]})]), reply("已整理成待审建议。")])
        self.assertEqual(3, self.api.await_count)
        self.assertEqual("寄样品", db.list_candidates(status="pending")[0]["payload"]["title"])
        card = self.turn("再记一下寄图纸", [reply(said), reply(said)])
        self.assertEqual(2, self.api.await_count)
        self.assertIn("本次没有生成待审建议，台账未改动", json.dumps(card, ensure_ascii=False))

    def test_clarify_card_carries_chat_type(self):
        self.turn("帮我安排", [reply(calls=[("ask_user", {"question": "哪周？", "options": ["本周", "下周"]})]),
                             reply("请先确认时间。")])
        card = next(c for c in self.sent if isinstance(c, dict))
        self.assertIn('"chat_type": "p2p"', json.dumps(card, ensure_ascii=False))


class BackgroundAndHistoryTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        bind(self)

    def test_admin_command_task_runs_as_pm_of_task_project(self):
        db.update_user("admin", project="719")
        directory = "/volume2/其他资料/other"
        root = self.tmp / directory[1:]
        root.mkdir(parents=True)
        (root / "他项目.md").write_text("他项目文档", encoding="utf-8")
        workspace.CATALOG.write_text(json.dumps({NAS: [], directory: []}), encoding="utf-8")
        workspace.command("admin", f"/workspace bind other {directory}")
        self.assertIn("他项目.md", workspace.command("admin", "/workspace ls other ."))
        self.assertIn("已排队", workspace.command("admin", "/workspace task other 他项目.md | 核对", "chat"))
        user = db.get_user("admin")
        script = [reply(calls=[("read_document", {"path": "他项目.md"}),
                               ("query_todos", {"project": "719"}),
                               ("find_files", {"project": "719"})]), reply("完成核对。")]
        api = AsyncMock(side_effect=script)
        run = agent.run_task
        contexts = []

        async def capture_task(**kwargs):
            text, ctx = await run(**kwargs)
            contexts.append(ctx)
            return text, ctx

        with patch.object(agent, "run_task", side_effect=capture_task) as run_task, \
                patch.object(ai_client._client.chat.completions, "create", api):
            asyncio.run(agent_work.run_one())
        self.assertEqual(user, run_task.call_args.kwargs["user"])
        self.assertEqual("other", run_task.call_args.kwargs["project"])
        ctx, = contexts
        self.assertEqual(("pm", "other", "other"), (ctx.role, ctx.user["project"], ctx.project))
        read, ledger, files = tool_messages(api.await_args_list[1].kwargs["messages"]).values()
        self.assertEqual(("other", "他项目文档"), (read["project"], read["text"]))
        self.assertEqual(["no_permission", "no_permission"], [ledger["error"], files["error"]])
        self.assertIn("完成核对", workspace.command("admin", "/workspace result other 1", "chat"))

        write(self, "本项目.md", "本项目文档")
        calls = [("start_background_task", {"project": "other", "paths": ["他项目.md"], "question": "核对"}),
                 ("start_background_task", {"paths": ["本项目.md"], "question": "核对"})]
        api = AsyncMock(side_effect=[reply(calls=calls), reply("已提交本项目任务。")])
        with patch.object(agent_work, "enqueue", wraps=agent_work.enqueue) as enqueue, \
                patch.object(ai_client._client.chat.completions, "create", api):
            asyncio.run(ai_client.converse(history=[{"role": "user", "content": "核对"}], user=user, role=user["role"],
                                           chat_id="chat", chat_type="p2p", project="719", sender_info=""))
        other, own = tool_messages(api.await_args_list[1].kwargs["messages"]).values()
        self.assertEqual("no_permission", other["error"])
        self.assertTrue(own["ok"])
        enqueue.assert_called_once()
        actor, _, project, *_ = enqueue.call_args.args
        self.assertEqual(("pm", "719", "719"), (actor["role"], actor["project"], project))

    def test_background_job_is_pushed_and_survives_file_changes(self):
        write(self, "长文.md", "第一版内容")
        user = db.get_user("pm")
        script = [reply(calls=[("start_background_task", {"paths": ["长文.md"], "question": "核对交付"})]),
                  reply("已提交后台任务。")]
        with patch.object(ai_client._client.chat.completions, "create", AsyncMock(side_effect=script)):
            result = asyncio.run(ai_client.converse(history=[{"role": "user", "content": "放后台核对"}], user=user,
                                                    role="pm", chat_id="chat", chat_type="p2p", project="719",
                                                    sender_info=""))
        self.assertIn("start_background_task", result.trace)
        pushed = []

        async def notify(chat_id, text):
            pushed.append((chat_id, text))
        work = [reply(calls=[("read_document", {"path": "长文.md"})]), reply("核对结论：第一版。")]
        with patch.object(agent_work, "NOTIFY", notify), \
                patch.object(ai_client._client.chat.completions, "create", AsyncMock(side_effect=work)):
            asyncio.run(agent_work.run_next())
        self.assertEqual(pushed[0][0], "chat")
        self.assertIn("核对结论：第一版。", pushed[0][1])
        self.assertIn("长文.md", pushed[0][1])
        row = db.get_history_rows("chat", 5)[-1]
        self.assertEqual((row["role"], row["project"], row["uses_files"]), ("assistant", "719", 1))
        asyncio.run(agent_work.notify_finished())
        self.assertEqual(len(pushed), 1)  # pushed once
        write(self, "长文.md", "第二版内容，更长")
        shown = workspace.command("pm", "/workspace result 719 1", "chat")
        self.assertIn("核对结论：第一版。", shown)
        self.assertIn("此后已更新", shown)

    def test_history_compaction_summarizes_older_messages(self):
        for i in range(30):
            db.add_message("chat", "user" if i % 2 == 0 else "assistant", f"消息{i}", project="719")
        api = AsyncMock(return_value=reply("较早讨论了样品交付。"))
        asyncio.run(agent.compact_history("chat", 20, create=api, model="m"))
        history, summary = agent.history_messages("chat", db.get_user("pm"), 20)
        self.assertEqual(summary, "## 较早对话摘要（服务端整理）\n较早讨论了样品交付。")
        self.assertEqual(len(history), 20)
        self.assertIn("消息0", api.await_args.kwargs["messages"][1]["content"])
        db.update_user("pm", project="other")
        self.assertEqual(agent.history_messages("chat", db.get_user("pm"), 20)[1], "")
        db.end_session("chat")
        self.assertEqual(agent.history_messages("chat", db.get_user("pm"), 20), ([], ""))

    def test_v17_model_access_is_migrated_once(self):
        config = workspace.CATALOG.with_name("name-search.json")
        config.write_text(json.dumps({"719": {"path": NAS, "access": "selected_summary"},
                                      "other": {"path": NAS, "access": "directory_read"}}))
        with db.get_conn() as conn:
            conn.execute("UPDATE project_workspaces SET model_read=NULL")
            conn.execute("INSERT INTO project_workspaces(project_id,node,root_alias) VALUES(?,?,?)",
                         (self.other_pid, workspace.NODE, NAS))
        saved = workspace.bindings()
        self.assertTrue(saved[self.pid]["model_read"])
        self.assertFalse(saved[self.other_pid]["model_read"])
        config.unlink()
        self.assertTrue(workspace.bindings()[self.pid]["model_read"])  # already migrated


if __name__ == "__main__":
    unittest.main()
