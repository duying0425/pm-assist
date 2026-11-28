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

with patch.dict(os.environ, {key: "test" for key in (
        "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_VERIFICATION_TOKEN", "OPENROUTER_API_KEY")}):
    import ai_client
    import web_admin


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(gc.collect)
        self.enterContext(patch.object(db, "DB_PATH", str(self.tmp / "test.sqlite")))
        self.enterContext(patch.object(workspace, "MOUNTS", self.tmp))
        self.enterContext(patch.object(workspace, "CATALOG", self.tmp / "config.json"))
        self.enterContext(patch.object(workspace, "mount_state", return_value="可读"))
        workspace.CATALOG.write_text(json.dumps({"nas-719": ["README.md", "日期/方案.md"]}), encoding="utf-8")
        self.root = self.tmp / "nas-719"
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
        workspace.command("admin", "/workspace bind 719 nas-719")

    def test_binding_shared_and_persistent(self):
        url = f"/admin/api/workspaces/{self.pid}"
        self.assertEqual(self.client.get("/admin/api/workspaces").status_code, 401)
        self.login()
        self.assertEqual(self.client.put(url, json={"alias": "nas-719"}).status_code, 200)
        self.bind()
        db.init_db()
        self.assertEqual(workspace.bindings()[self.pid]["root_alias"], "nas-719")
        data = self.client.get("/admin/api/workspaces").json()
        self.assertIn("nas-719", [p["alias"] for p in data["projects"]])
        self.assertEqual(self.client.put(url, json={}).status_code, 422)
        self.assertEqual(self.client.put(url, json={"alias": None}).status_code, 200)
        self.assertNotIn(self.pid, workspace.bindings())
        db.update_user("admin", status="rejected")
        self.assertEqual(self.client.get("/admin/api/workspaces").status_code, 403)

    def test_scope_and_mount(self):
        with self.assertRaises(workspace.WorkspaceError):
            workspace.command("pm", "/workspace bind 719 nas-719")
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
