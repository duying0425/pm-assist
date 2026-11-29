"""Cross-entry binding, access boundaries, and model tool dispatch."""
import asyncio
import gc
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openai.types.chat import ChatCompletion

import db
import workspace
import agent_work

with patch.dict(os.environ, {key: "test" for key in (
        "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_VERIFICATION_TOKEN", "OPENROUTER_API_KEY")}):
    import ai_client
    import web_admin


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(gc.collect)
        self.enterContext(patch.object(db, "DB_PATH", str(self.tmp / "test.sqlite")))
        self.enterContext(patch.object(workspace, "NAS_FILESYSTEM", self.tmp))
        self.enterContext(patch.object(workspace, "CATALOG", self.tmp / "config.json"))
        self.enterContext(patch.object(workspace, "mount_state", return_value="可读"))
        self.nas = "/volume2/工作资料/719"
        workspace.CATALOG.write_text(json.dumps({self.nas: ["README.md", "日期/方案.md"]}), encoding="utf-8")
        self.root = self.tmp / self.nas[1:]
        (self.root / "日期").mkdir(parents=True)
        (self.root / "README.md").write_text("# Valid", encoding="utf-8")
        (self.root / "日期/方案.md").write_text("sample", encoding="utf-8")
        db.init_db()
        self.pid = db.add_project("719")
        db.add_project("other")
        db.upsert_user("admin", role="super_admin", status="active")
        db.upsert_user("pm", role="pm", project="719", status="active")
        db.upsert_user("other-pm", role="pm", project="other", status="active")
        app = FastAPI()
        app.include_router(web_admin.router)
        self.client = self.enterContext(TestClient(app))

    def login(self, oid="admin"):
        self.client.cookies.set("pm_session", web_admin._make_session({
            "open_id": oid, "name": "测试管理员", "role": "super_admin", "exp": time.time()+60}))

    def bind(self):
        workspace.command("admin", "/workspace bind 719 " + self.nas)

    def enable_reader(self):
        self.bind()
        workspace.CATALOG.with_name("name-search.json").write_text(json.dumps({
            "719": {"path": self.nas, "access": "selected_summary"}}))

    @staticmethod
    def model_response(name=None, args=None, text=""):
        msg = {"role": "assistant", "content": text}
        if name:
            msg["tool_calls"] = [{"id": "tool-" + name, "type": "function", "function": {
                "name": name, "arguments": json.dumps(args)}}]
        return ChatCompletion.model_validate({"id":"t", "object":"chat.completion", "created":0,
            "model":"test", "choices":[{"index":0,"finish_reason":"stop","message":msg}]})

    def test_compose_files_ledger_plan_and_revision(self):
        self.enable_reader()
        for path, content in [("甲.md","当时待验证"),("乙.md","已经完成验证"),("私人.md","其他资料")]:
            (self.root / path).write_text(content, encoding="utf-8")
        db.add_todo("核对样品交付", project="719")
        q = "请对照甲.md 与乙.md 并查看样品交付待办，拟出修订。"
        response = self.model_response
        api = AsyncMock(side_effect=[
            response("read_document", {"project": "719", "path": "甲.md"}),
            response("update_plan", {"steps": [{"step":"对照后来的记录", "status":"active"}]}),
            response("load_guide", {"name":"compare"}),
            response("read_document", {"path": "乙.md"}),
            response("lookup_project_context", {"query": "样品交付"}),
            response("read_document", {"path": "私人.md"}),
            response("preview_edit", {"path":"甲.md","before":"当时待验证","after":"当时待验证，后续已完成"}),
            response(text="前后记录有更新。")])
        with patch.object(ai_client._client.chat.completions, "create", api):
            answer, used = asyncio.run(ai_client.workspace_chat([{"role":"user","content":q}], {}, "", "pm","pm",q,"chat"))
        self.assertTrue(used)
        self.assertIn("+当时待验证，后续已完成", answer)
        self.assertTrue(answer.endswith(workspace.FILE_SOURCE+"甲.md\n乙.md"))
        messages = api.await_args.kwargs["messages"]
        observations = [m["content"] for m in messages if m["role"] == "tool"]
        self.assertIn("已经完成验证", str(observations))
        self.assertIn("核对样品交付", str(observations))
        self.assertNotIn("其他资料", str(messages))
        self.assertEqual((self.root/"甲.md").read_text(encoding="utf-8"), "当时待验证")

    def test_file_discussion_tracks_mixed_turns_without_reusing_ledger_facts(self):
        self.enable_reader()
        db.add_todo("复测尚待回执", project="719")
        workspace.command("pm", "/workspace find 719 README", "chat")
        actor = workspace.actor("pm")
        for i in range(5):
            selected = workspace.selection(actor, "chat")
            question = f"对照原文和台账核对第 {i + 1} 项"
            replies = [self.model_response("lookup_project_context", {"query": "复测"}),
                       self.model_response(text="当时台账说复测尚待回执")]
            if i == 4:
                replies.append(self.model_response(text="较早问题涉及台账，需重新核实。"))
            with patch.object(ai_client._client.chat.completions, "create", AsyncMock(side_effect=replies)) as api:
                answer = asyncio.run(ai_client._work_with_document(
                    actor, "719", "README.md", self.nas, question, chat_id="chat", selected=selected))
            self.assertIn("复测尚待回执", answer)
        state = workspace.selection(actor, "chat").context
        self.assertIn("重新核实", state["note"])
        self.assertEqual(state["exchanges"][-1][0], question)
        old = json.loads(api.await_args.kwargs["messages"][-1]["content"])["较早问答"]
        self.assertEqual(len(old), 3)
        self.assertTrue(all("台账" in a and "复测尚待回执" not in a for _, a in old + state["exchanges"]))

    def test_team_jobs_delivery_and_scope(self):
        self.enable_reader()
        def cmd(text, who="pm", chat="chat"):
            return workspace.command(who, "/workspace "+text, chat)
        msg = cmd("compare 719 README.md | 日期/方案.md | 比较结论")
        self.assertIn("#1", msg)
        self.assertIn("排队中", cmd("result 719 1"))
        with self.assertRaises(workspace.WorkspaceError):
            cmd("result 719 1", who="admin", chat="chat2")
        with patch.object(ai_client._client.chat.completions, "create", AsyncMock(
                side_effect=[self.model_response(text="证据甲"), self.model_response(text="证据乙"),
                             self.model_response(text="仅核对了甲"),
                             self.model_response(text='{"verdict":"revise","reason":"还要根据乙核对结论"}'),
                             self.model_response(text="两份材料核对完成"),
                             self.model_response(text='{"verdict":"met","reason":"两份记录均已覆盖"}')])) as api:
            asyncio.run(agent_work.run_next())
            self.assertEqual(api.await_count, 2)
            asyncio.run(agent_work.run_next())
            checked = json.loads(api.await_args.kwargs["messages"][-1]["content"])
            reports = checked["独立核对结果"]
            self.assertEqual({r["文件"] for r in reports}, {"README.md", "日期/方案.md"})
            self.assertEqual(checked["候选答复"], "两份材料核对完成")
            revision = json.loads(api.await_args_list[-2].kwargs["messages"][-1]["content"])
            self.assertEqual(revision["独立复核意见"], "还要根据乙核对结论")
        self.assertIn("两份材料核对完成", cmd("result 719 1"))
        (self.root/"日期/方案.md").write_text("已换版", encoding="utf-8")
        with self.assertRaisesRegex(workspace.WorkspaceError, "换版"):
            cmd("result 719 1")
        cmd("task 719 README.md | 单项核对")
        first = agent_work.claim()
        self.assertIsNotNone(first)
        with db.get_conn() as conn:
            conn.execute("UPDATE workspace_jobs SET until_at=0 WHERE id=?", (first["id"],))
        retry = agent_work.claim()
        self.assertEqual(retry["id"], first["id"])
        self.assertNotEqual(retry["lease"], first["lease"])
        self.assertIn("已取消", cmd(f"cancel 719 {retry['id']}"))
        self.assertIsNone(agent_work.claim())
        db.clear_history("chat")
        self.assertEqual(cmd("jobs 719"), "暂无任务。")

    def test_comparison_stops_with_gaps_or_budget(self):
        reports = [{"文件": "甲.md", "核对结果": "缺交付回执"}, {"文件": "乙.md", "核对结果": "只记录计划"}]
        with patch.object(agent_work, "team_reports", return_value=reports):
            for verdict, attempts, expected in [("insufficient", 1, "材料不足"), ("revise", 2, "仍有待核对")]:
                with self.subTest(verdict=verdict):
                    api = AsyncMock(side_effect=[self.model_response(text="全都交付了"),
                        self.model_response(text=json.dumps({"verdict": verdict, "reason": "缺回执"}))] * attempts)
                    result = asyncio.run(agent_work.review_comparison({"id": 1, "question": "交付了吗？"}, api, {}))
                    self.assertEqual(api.await_count, attempts * 2)
                    self.assertIn(expected, result)
                    self.assertIn("缺回执", result)
                    self.assertNotIn("全都交付了", result)
                    self.assertTrue(result.endswith("甲.md\n乙.md"))

    def test_named_inputs_must_be_read_before_finishing(self):
        self.enable_reader()
        q = "读取 `README.md` 与 `日期/方案.md`，比较两者内容。"
        api = AsyncMock(side_effect=[self.model_response(text="草率的单文件结论"),
                                     self.model_response("read_document", {"path":"日期/方案.md"}),
                                     self.model_response(text="两份均已核对。")])
        with patch.object(ai_client._client.chat.completions, "create", api):
            answer, used = asyncio.run(ai_client.workspace_chat([], {}, "", "pm", "pm", q, "chat"))
        self.assertTrue(used)
        self.assertNotIn("草率", answer)
        self.assertTrue(answer.endswith(workspace.FILE_SOURCE + "README.md\n日期/方案.md"))
        self.assertEqual(json.loads(api.await_args.kwargs["messages"][-1]["content"])["正文"], "sample")

    def test_repeat_lookup_keeps_same_source_and_clear_wins(self):
        self.enable_reader()
        actor = workspace.actor("pm")
        workspace.command("pm", "/workspace find 719 README", "chat")
        previous = workspace.selection(actor, "chat")
        workspace.update_selection(actor, "chat", previous, path="README.md", note="讨论进度")
        workspace.command("pm", "/workspace find 719 README", "chat")
        self.assertEqual(workspace.selection(actor, "chat").context["note"], "讨论进度")
        scan = workspace.search_names
        def clear_during_scan(*args):
            db.clear_history("chat")
            return scan(*args)
        with patch.object(workspace, "search_names", clear_during_scan):
            workspace.command("pm", "/workspace find 719 README", "chat")
        self.assertIsNone(workspace.selection(actor, "chat"))

    def test_binding_shared_and_persistent(self):
        url = f"/admin/api/workspaces/{self.pid}"
        self.assertEqual(self.client.get("/admin/api/workspaces").status_code, 401)
        self.login()
        self.assertEqual(self.client.put(url, json={"path": self.nas}).status_code, 200)
        self.bind()
        db.init_db()
        self.assertEqual(workspace.bindings()[self.pid]["path"], self.nas)
        data = self.client.get("/admin/api/workspaces").json()
        self.assertIn(self.nas, [p["path"] for p in data["projects"]])
        self.assertEqual(self.client.put(url, json={}).status_code, 422)
        self.assertEqual(self.client.put(url, json={"path": None}).status_code, 200)
        self.assertNotIn(self.pid, workspace.bindings())
        db.update_user("admin", status="rejected")
        self.assertEqual(self.client.get("/admin/api/workspaces").status_code, 403)

    def test_scope_and_mount(self):
        with self.assertRaises(workspace.WorkspaceError):
            workspace.command("pm", "/workspace bind 719 " + self.nas)
        with self.assertRaises(workspace.WorkspaceError):
            workspace.command("other-pm", "/workspace fields 719")
        with self.assertRaisesRegex(workspace.WorkspaceError, "尚未绑定"):
            workspace.command("pm", "/workspace ls 719 .")
        self.bind()
        for path in ("../secret.md", "/etc/passwd", "private.md"):
            with self.assertRaises(workspace.WorkspaceError):
                workspace.command("pm", "/workspace read 719 " + path)
        with patch.object(workspace, "mount_state", return_value="未挂载"):
            with self.assertRaisesRegex(workspace.WorkspaceError, "未挂载"):
                workspace.command("pm", "/workspace find 719 README")
            self.assertIn("due_date", workspace.command("pm", "/workspace fields 719"))

    @unittest.skipUnless(sys.platform.startswith("linux"), "NAS file descriptor checks require Linux")
    def test_files_and_symlinks(self):
        self.bind()
        self.assertEqual(workspace.command("pm", "/workspace ls 719 ."), "README.md\n日期/")
        self.assertEqual(workspace.command("pm", "/workspace find 719 方案"), "日期/方案.md")
        self.assertIn("# Valid", workspace.command("pm", "/workspace read 719 README.md"))
        (self.root / "README.md").unlink()
        (self.root / "README.md").symlink_to(workspace.CATALOG)
        with self.assertRaises(workspace.WorkspaceError):
            workspace.command("pm", "/workspace read 719 README.md")
        workspace.command("admin", "/workspace bind 719 " + self.nas + "/日期")
        self.assertEqual(workspace.command("pm", "/workspace ls 719 ."), "方案.md")
        self.assertIn("sample", workspace.command("pm", "/workspace read 719 方案.md"))
        with self.assertRaises(workspace.WorkspaceError):
            workspace.command("pm", "/workspace read 719 README.md")
        (self.root / "外部目录").symlink_to(self.tmp, target_is_directory=True)
        self.assertNotIn(self.nas + "/外部目录", workspace.browse(self.nas)["directories"])
        with self.assertRaises(workspace.WorkspaceError):
            workspace.set_binding(workspace.actor("admin"), "719", self.nas + "/外部目录")

    def test_directory_picker_and_old_binding(self):
        self.login()
        api = "/admin/api/workspace-directories"
        self.assertEqual(self.client.get(api).json()["directories"], [self.nas])
        self.assertEqual(self.client.get(api, params={"path": self.nas}).json()["directories"],
                         [self.nas + "/日期"])
        for path in (self.nas + "/../719", self.nas + "0", self.nas + "/missing", "/etc"):
            self.assertEqual(self.client.get(api, params={"path": path}).status_code, 400)
            with self.assertRaises(workspace.WorkspaceError):
                workspace.set_binding(workspace.actor("admin"), "719", path)
        folder = "Project  A's files"
        (self.root / folder).mkdir()
        reply = workspace.command("admin", f"/workspace bind 719 {self.nas}/{folder}")
        self.assertIn(self.nas + "/" + folder, reply)
        workspace.CATALOG.with_name("legacy-paths.json").write_text(json.dumps({"nas-719": self.nas}))
        with db.get_conn() as conn:
            conn.execute("UPDATE project_workspaces SET root_alias='nas-719' WHERE project_id=?", (self.pid,))
        self.assertEqual(workspace.bindings()[self.pid]["path"], self.nas)
        self.assertNotIn("nas-719", workspace.command("admin", "/workspace"))

    def test_material_search_and_read_scope(self):
        self.bind()
        path = "每日/1126/沟通录音.wav"
        (self.root / path).parent.mkdir(parents=True)
        (self.root / path).touch()
        self.assertNotIn(path, workspace.command("pm", "/workspace find 719 1126"))
        config = workspace.CATALOG.with_name("name-search.json")
        config.write_text(json.dumps({"719": self.nas}))
        for hidden in (".git", "@eaDir", "#recycle"):
            (self.root / hidden).mkdir()
            (self.root / hidden / "1126.md").touch()
        if sys.platform.startswith("linux"):
            (self.root / "1126链接").symlink_to(self.tmp, target_is_directory=True)
            (self.root / "1126链接.md").symlink_to(config)
            with self.assertRaises(workspace.WorkspaceError):
                workspace.command("pm", "/workspace ls 719 1126链接")
        cmd = workspace.command("pm", "/workspace find 719 1126")
        self.assertEqual(cmd.splitlines()[1:], ["每日/1126/", path])
        self.assertIn("沟通录音.wav", workspace.command("pm", "/workspace ls 719 每日/1126"))
        with self.assertRaisesRegex(workspace.WorkspaceError, "允许读取"):
            workspace.command("pm", "/workspace read 719 " + path)
        with self.assertRaisesRegex(workspace.WorkspaceError, "无权"):
            workspace.command("other-pm", "/workspace find 719 1126")
        (self.root / "日期/1126.docx").touch()
        workspace.command("admin", "/workspace bind 719 " + self.nas + "/日期")
        scoped = workspace.command("pm", "/workspace find 719 1126")
        self.assertIn("1126.docx", scoped)
        self.assertNotIn(path, scoped)
        self.assertIn("没有找到", workspace.command("pm", "/workspace find 719 missing"))
        with patch.object(workspace, "SEARCH_ENTRIES", 0):
            self.assertIn("结果不完整", workspace.command("pm", "/workspace find 719 missing"))
        workspace.command("admin", "/workspace bind other " + self.nas)
        self.assertNotIn(path, workspace.command("other-pm", "/workspace find other 1126"))

    def test_dated_material_question(self):
        self.bind()
        workspace.CATALOG.with_name("name-search.json").write_text(json.dumps({"719": self.nas}))
        (self.root / "1126").mkdir()
        (self.root / "1126/会议纪要.md").touch()
        api = AsyncMock(side_effect=AssertionError("date lookup called external model"))
        with patch.object(ai_client._client.chat.completions, "create", api):
            for phrase in ("找一下1126的材料", "11月26日有哪些文件？", "719项目找一下1126的材料"):
                reply, used = asyncio.run(ai_client.workspace_chat([], {}, "", "super_admin", "admin", phrase))
                self.assertTrue(used)
                self.assertIn("1126/会议纪要.md", reply)
            workspace.command("admin", "/workspace bind other " + self.nas)
            reply, _ = asyncio.run(ai_client.workspace_chat([], {}, "", "super_admin", "admin", "找一下1126的材料"))
            self.assertIn("指定项目", reply)
            self.assertNotIn("会议纪要", reply)
            api.assert_not_awaited()
        for question in ("查1126的待办", "把1126的文件删除", "找一下1131的材料", "找一下1126的材料里提到的合同"):
            self.assertEqual(ai_client._material_date(question), "")

    def test_search_then_read_and_summarize_the_selected_file(self):
        self.bind()
        config = workspace.CATALOG.with_name("name-search.json")
        config.write_text(json.dumps({"719": {"path": self.nas, "access": "selected_summary"}}))
        folder = self.root / "1126"
        folder.mkdir()
        content = "周会沟通。\n" * 700 + "最终约定由甲方周五交付样件。"
        (folder / "会议记录.txt").write_text(content, encoding="utf-8")
        (self.root / "无关.txt").write_text("无关文件的正文", encoding="utf-8")
        api = AsyncMock(return_value=ChatCompletion.model_validate({"id": "summary", "object": "chat.completion",
            "created": 0, "model": "test", "choices": [{"index": 0, "finish_reason": "stop",
            "message": {"role": "assistant", "content": "甲方周五交付样件。"}}]}))
        def ask(q, history=None, chat_id="private"):
            return asyncio.run(ai_client.workspace_chat(history or [], {}, "", "pm", "pm", q, chat_id))[0]
        with patch.object(ai_client._client.chat.completions, "create", api):
            self.assertIn("1126/会议记录.txt", ask("找一下1126的材料"))
            api.assert_not_awaited()
            self.assertIn("甲方周五交付", ask("这份材料说了什么"))
            data = json.loads(api.await_args.kwargs["messages"][-1]["content"])
            self.assertEqual(data["正文"], content)
            self.assertEqual(data["文件"], "1126/会议记录.txt")
            self.assertEqual(api.await_args.kwargs["max_tokens"], ai_client._chat_max_tokens())
            self.assertNotIn("无关文件的正文", str(api.await_args))
            self.assertEqual(api.await_count, 1)
            self.assertIn("先在这个私聊", ask("这份材料说了什么", chat_id="other-chat"))
            db.clear_history("private")
            self.assertIn("甲方周五交付", ask("这份材料说了什么", [{"role": "user", "content": "找一下1126的材料"}]))
            (folder / "第二份.txt").touch()
            ask("找一下1126的材料")
            self.assertIn("请选择", ask("这份材料说了什么"))
            self.assertEqual(api.await_count, 2)
            self.assertIn("甲方周五交付", ask("总结第 1 份"))
            with patch.object(workspace, "MODEL_CHARS", 2000):
                ask("总结第 1 份")
            parts = [json.loads(call.kwargs["messages"][-1]["content"]) for call in api.await_args_list[3:]]
            self.assertEqual("".join(p["正文"] for p in parts), content)
            self.assertIn("此前段落的解读", parts[-1])
            workspace.command("admin", "/workspace bind 719 " + self.nas + "/日期")
            self.assertIn("先在这个私聊", ask("这份材料说了什么"))
            self.assertEqual(api.await_count, 3 + len(parts))
            workspace.command("admin", "/workspace bind 719 " + self.nas)
            workspace.command("pm", "/workspace read 719 1126/会议记录.txt", chat_id="private")
            empty = api.return_value.model_copy(deep=True)
            empty.choices[0].finish_reason = "length"
            empty.choices[0].message.content = ""
            api.side_effect = [empty, api.return_value]
            self.assertIn("甲方周五交付", ask("这份材料说了什么"))

    def test_read_all_normal_text_and_model_policy(self):
        self.bind()
        workspace.CATALOG.with_name("name-search.json").write_text(json.dumps({
            "719": {"path": self.nas, "access": "directory_read"}}))
        content = "段" * workspace.PAGE_CHARS + "后续条款"
        (self.root / "旧资料").write_bytes(content.encode("utf-16"))
        self.assertIn("下一页", workspace.command("pm", "/workspace read 719 旧资料"))
        self.assertIn("后续条款", workspace.command("pm", "/workspace read 719 --page 2 旧资料"))
        with self.assertRaisesRegex(workspace.WorkspaceError, "本地读取"):
            workspace.query(workspace.actor("pm"), "model_text", "719", "旧资料")
        (self.root / "图像.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        with self.assertRaisesRegex(workspace.WorkspaceError, "格式"):
            workspace.command("pm", "/workspace read 719 图像.png")
        with self.assertRaises(workspace.WorkspaceError):
            workspace.command("pm", "/workspace read 719 ../旧资料")
        if sys.platform.startswith("linux"):
            (self.root / "链接.txt").symlink_to(workspace.CATALOG)
            with self.assertRaisesRegex(workspace.WorkspaceError, "链接"):
                workspace.command("pm", "/workspace read 719 链接.txt")

    def test_status_cannot_replace_a_file_search(self):
        def tool(name, args):
            return ChatCompletion.model_validate({"id": "t", "object": "chat.completion", "created": 0,
                "model": "test", "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                    "role": "assistant", "tool_calls": [{"id": name, "type": "function", "function": {
                        "name": name, "arguments": json.dumps(args)}}]}}]})
        self.bind()
        workspace.CATALOG.with_name("name-search.json").write_text(json.dumps({"719": self.nas}))
        (self.root / "沟通-周会.pdf").touch()
        api = AsyncMock(side_effect=[tool("workspace_status", {"project": ""}),
                                     tool("find_files", {"project": "", "query": "周会"})])
        with patch.object(ai_client._client.chat.completions, "create", api):
            reply, used = asyncio.run(ai_client.workspace_chat([], {}, "", "pm", "pm", "帮我找周会文件"))
        self.assertTrue(used)
        self.assertIn("沟通-周会.pdf", reply)
        self.assertNotIn("绑定更新时间", reply)
        self.assertNotIn("沟通-周会.pdf", str(api.await_args_list))

    def test_incomplete_search_then_md_answer_and_implicit_followup(self):
        self.bind()
        workspace.CATALOG.with_name("name-search.json").write_text(
            json.dumps({"719": {"path": self.nas, "access": "selected_summary"}}))
        (self.root / "1126").mkdir()
        path = "1126/微信记录.md"
        (self.root / path).write_text("NFS 是候选协议，性能有待验证。", encoding="utf-8")
        entries = workspace.directory_entries
        def skip_one(folder):
            if folder.name == "日期":
                raise workspace.WorkspaceError("无法列出所选目录。")
            return entries(folder)
        def reply(text=None, tool=None):
            msg = {"role": "assistant", "content": text}
            if tool:
                msg["tool_calls"] = [{"id": "ask", "type": "function", "function": {
                    "name": tool, "arguments": '{"project":"719","path":""}'}}]
            return ChatCompletion.model_validate({"id": "t", "object": "chat.completion", "created": 0,
                "model": "test", "choices": [{"index": 0, "finish_reason": "stop", "message": msg}]})
        api = AsyncMock(side_effect=[reply("NFS 性能待验证。"), reply(tool="read_document"),
                                     reply("原文仅列为候选。"), reply("已复测。")])
        def ask(q):
            return asyncio.run(ai_client.workspace_chat([{"role": "user", "content": q}], {}, "", "pm", "pm", q, "chat"))[0]
        with patch.object(workspace, "directory_entries", skip_one), patch.object(ai_client._client.chat.completions, "create", api):
            db.clear_history("chat")
            found = ask("找一下1126的材料")
            self.assertIn("结果不完整", found)
            self.assertIn(path, found)
            self.assertEqual(ask("找到的这份md说了什么"), f"NFS 性能待验证。\n\n{workspace.FILE_SOURCE}{path}")
            self.assertIn("原文仅列为候选", ask("那性能最后定了吗？"))
            first, planner, last = [a.kwargs["messages"] for a in api.await_args_list]
            self.assertEqual(json.loads(first[-1]["content"])["正文"], (self.root / path).read_text(encoding="utf-8"))
            self.assertNotIn("候选协议", str(planner))
            self.assertIn("同版文件近期问答", json.loads(last[-1]["content"]))
            (self.root / path).write_text("新版本记录了复测结果。", encoding="utf-8")
            self.assertIn("已复测", ask("找到的这份md说了什么"))
            changed = json.loads(api.await_args.kwargs["messages"][-1]["content"])
            self.assertNotIn("同版文件近期问答", changed)
            self.assertEqual(changed["正文"], "新版本记录了复测结果。")
            db.clear_history("chat")
            self.assertIn("先在这个私聊", ask("找到的这份md说了什么"))
        self.assertEqual(api.await_count, 4)

    def test_discussion_compaction_and_topic_switch(self):
        self.bind()
        workspace.CATALOG.with_name("name-search.json").write_text(json.dumps({
            "719": {"path": self.nas, "access": "selected_summary"}}))
        path = "讨论.md"
        (self.root / path).write_text("00:08 方案仍待验证。", encoding="utf-8")
        workspace.command("pm", "/workspace read 719 " + path, chat_id="chat")
        actor = workspace.actor("pm")
        selected = workspace.selection(actor, "chat")
        identity = workspace.query(actor, "model_text", "719", path).identity
        workspace.update_selection(actor, "chat", selected, path=path, identity=identity,
                                   question="旧版会话的问题", answer="旧版会话的答案")
        calls = []
        def response(**kw):
            last = kw["messages"][-1]["content"]
            msg = {"role": "assistant", "content": "按原文仍待验证。"}
            if "tools" in kw and not last.startswith("{"):
                general = "周末" in str(kw["messages"][-1])
                name = "reply_without_file" if general else "read_document"
                args = {"answer": "周末可以去散步。"} if general else {"project": "719", "path": ""}
                msg["tool_calls"] = [{"id": "pick", "type": "function", "function": {
                    "name": name, "arguments": json.dumps(args)}}]
            else:
                data = json.loads(last)
                calls.append(data)
                if "较早问答" in data:
                    msg["content"] = "00:08 当时待验证。"
            return ChatCompletion.model_validate({"id":"t", "object":"chat.completion", "created":0,
                "model":"test", "choices":[{"index":0,"finish_reason":"stop","message":msg}]})
        def ask(q):
            return asyncio.run(ai_client.workspace_chat([{"role":"user","content":q}], {}, "", "pm", "pm", q, "chat"))
        with patch.object(ai_client._client.chat.completions, "create", AsyncMock(side_effect=response)):
            for i in range(5):
                answer, used = ask(f"第 {i + 1} 轮我该怎么跟进？")
                self.assertTrue(used)
                self.assertTrue(answer.endswith(workspace.FILE_SOURCE + path))
            self.assertEqual(calls[0]["同版文件近期问答"], [["旧版会话的问题", "旧版会话的答案"]])
            compact = next(c for c in calls if "较早问答" in c)
            self.assertEqual(compact["较早问答"][0][0], "旧版会话的问题")
            self.assertEqual(calls[-1]["较早讨论笔记"], "00:08 当时待验证。")
            self.assertEqual(calls[-1]["正文"], "00:08 方案仍待验证。")
            count = len(calls)
            self.assertEqual(ask("周末如何放松？"), ("周末可以去散步。", False))
            self.assertEqual(len(calls), count)
            (self.root / path).write_text("新版已有另一结论。", encoding="utf-8")
            ask("这份材料说了什么")
            self.assertNotIn("较早讨论笔记", calls[-1])
            self.assertNotIn("同版文件近期问答", calls[-1])
            db.clear_history("chat")
            self.assertIsNone(workspace.selection(actor, "chat"))

    def test_unavailable_compactor_keeps_excerpts_and_recent_questions(self):
        turns = [[f"问题{i}", f"答复{i}"] for i in range(5)]
        with patch.object(ai_client._client.chat.completions, "create", AsyncMock(side_effect=TimeoutError)):
            note, recent = asyncio.run(ai_client._fit_discussion("原笔记", turns))
        self.assertIn("原笔记", note)
        self.assertIn("答复2", note)
        self.assertEqual(recent, turns[-2:])

    def test_document_task_repairs_missing_evidence_and_resumes_choice(self):
        self.bind()
        workspace.CATALOG.with_name("name-search.json").write_text(
            json.dumps({"719": {"path": self.nas, "access": "selected_summary"}}))
        for name in ("议程甲.md", "议程乙.md"):
            (self.root / name).write_text(name + "内容", encoding="utf-8")
        def message(name=None, query=None, content=None):
            msg = {"role": "assistant", "content": content}
            if name:
                args = {"project": "719", "query": query, "goal": "answer"}
                msg.update(reasoning_content="protocol-field", tool_calls=[{"id": name + query, "type":"function",
                    "function": {"name":name, "arguments":json.dumps(args)}}])
            return ChatCompletion.model_validate({"id":"t", "created":0, "model":"test", "object":"chat.completion",
                "choices":[{"index":0, "finish_reason":"stop","message":msg}]})
        api = AsyncMock(side_effect=[message(content="猜测的答案"), message("find_files","未命中词"),
                                     message("find_files","议程"), message(content="来自所选议程的解读")])
        def ask(q):
            return asyncio.run(ai_client.workspace_chat([], {}, "", "pm", "pm", q, "chat"))[0]
        with patch.object(ai_client._client.chat.completions, "create", api):
            options = ask("找出议程文件并总结要点")
            self.assertIn("请选择", options)
            self.assertNotIn("猜测的答案", options)
            second_file = options.split("2. ")[1].splitlines()[0]
            answer = ask("2")
            self.assertIn(second_file, answer)
            sent = json.loads(api.await_args.kwargs["messages"][-1]["content"])
            self.assertEqual(sent["正文"], second_file + "内容")
            self.assertEqual(sent["问题"], "找出议程文件并总结要点")
            self.assertTrue(any(m.get("reasoning_content") == "protocol-field"
                                for m in api.await_args_list[2].kwargs["messages"]))
            api.side_effect = [message("find_files","不存在")] * 8
            with patch.object(workspace, "search_names", wraps=workspace.search_names) as searches:
                blocked = ask("查找缺失文件，再总结找到的这份md")
                self.assertIn("尚未取得正文", blocked)
                self.assertNotIn(workspace.LOCAL_NAMES, blocked)
                self.assertEqual(searches.call_count, 1)

    def test_model_round_trip(self):
        def response(message):
            return ChatCompletion.model_validate({"id": "fixture", "object": "chat.completion", "created": 0,
                "model": "fake", "choices": [{"index": 0, "finish_reason": "stop", "message": message}]})
        tool = {"id":"call1", "type":"function", "function":{"name":"project_fields","arguments":'{"project":"719"}'}}
        api = AsyncMock(side_effect=[response({"role":"assistant","tool_calls":[tool]}),
                                     response({"role":"assistant","content":"due_date 是截止日期"})])
        with patch.object(ai_client._client.chat.completions, "create", api):
            answer, used = asyncio.run(ai_client.workspace_chat([], {}, "", "pm", "pm"))
        self.assertTrue(used)
        self.assertIn("due_date", answer)
        result = api.await_args_list[-1].kwargs["messages"][-1]
        self.assertEqual(result["tool_call_id"], "call1")
        self.assertIn("due_date", result["content"])

    def test_search_keeps_verified_filename(self):
        def choice(message):
            return ChatCompletion.model_validate({"id":"x", "object":"chat.completion", "created":0,
                "model":"fake", "choices":[{"index":0, "finish_reason":"stop", "message":message}]})
        tool = {"id":"call", "type":"function", "function":{"name":"find_files",
                "arguments":'{"project":"","query":"sample"}'}}
        api = AsyncMock(side_effect=[choice({"role":"assistant","tool_calls":[tool]}),
                                     choice({"role":"assistant","content":"已找到。"})])
        with patch.object(ai_client._client.chat.completions, "create", api), \
                patch.object(workspace, "query", return_value="日期/sample-719.md") as lookup:
            reply, used = asyncio.run(ai_client.workspace_chat([], {}, "", "super_admin", "admin",
                                                               "请帮我找719项目里文件名含 sample 的资料"))
        self.assertTrue(used)
        self.assertEqual(lookup.call_args.args[2], "719")
        self.assertIn("日期/sample-719.md", reply)
