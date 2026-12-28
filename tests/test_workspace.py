"""Workspace configuration, explicit /workspace commands, file boundaries and background jobs."""
import asyncio
import json
import sys
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support import ai_client, reply, setup_world, web_admin, write
import agent_work
import db
import workspace


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        write(self, "README.md", "# Valid")
        write(self, "日期/方案.md", "sample")
        app = FastAPI()
        app.include_router(web_admin.router)
        self.client = self.enterContext(TestClient(app))

    def login(self, oid="admin"):
        self.client.cookies.set("pm_session", web_admin._make_session({
            "open_id": oid, "name": "测试管理员", "role": "super_admin", "exp": __import__("time").time() + 60}))

    def bind(self, suffix=""):
        return workspace.command("admin", "/workspace bind 719 " + self.nas + suffix)

    def test_binding_shared_and_persistent(self):
        url = f"/admin/api/workspaces/{self.pid}"
        self.assertEqual(self.client.get("/admin/api/workspaces").status_code, 401)
        self.login()
        self.assertEqual(self.client.put(url, json={"path": self.nas}).status_code, 200)
        self.bind()
        db.init_db()
        self.assertEqual(workspace.bindings()[self.pid]["path"], self.nas)
        data = self.client.get("/admin/api/workspaces").json()
        project = next(p for p in data["projects"] if p["name"] == "719")
        self.assertEqual((project["path"], project["model_read"]), (self.nas, True))
        self.assertIn("personal", data["default_excludes"])
        self.assertEqual(self.client.put(url, json={}).status_code, 422)
        self.assertEqual(self.client.put(url, json={"path": None}).status_code, 200)
        self.assertNotIn(self.pid, workspace.bindings())
        db.update_user("admin", status="rejected")
        self.assertEqual(self.client.get("/admin/api/workspaces").status_code, 403)

    def test_admin_page_configures_the_workspace(self):
        url = f"/admin/api/workspaces/{self.pid}"
        shown = lambda: next(p for p in self.client.get("/admin/api/workspaces").json()["projects"] if p["name"] == "719")
        self.assertEqual(self.client.patch(url, json={"model_read": False}).status_code, 401)
        self.login()
        self.assertEqual(self.client.patch(url, json={"model_read": False}).status_code, 400)   # 还没绑定
        self.assertEqual(self.client.patch("/admin/api/workspaces/99999", json={}).status_code, 404)
        self.bind()
        self.assertEqual("off", shown()["write_mode"])
        self.assertIn("没有开放写入", shown()["write_problem"])
        answer = self.client.patch(url, json={"model_read": False, "write_mode": "confirm", "exclude_add": ["财务/", "合同"]})
        self.assertEqual(200, answer.status_code, answer.text)
        self.assertIn("现在还写不了", answer.json()["message"])
        self.assertEqual((False, "confirm", ["财务", "合同"]),
                         tuple(shown()[k] for k in ("model_read", "write_mode", "excludes")))
        # 只带的字段才改；按增减改，别人刚加的规则不会被冲掉
        workspace.command("admin", "/workspace exclude 719 add 薪资")
        self.client.patch(url, json={"exclude_remove": ["合同"], "exclude_add": ["报价"]})
        self.assertEqual((False, "confirm", ["财务", "薪资", "报价"]),
                         tuple(shown()[k] for k in ("model_read", "write_mode", "excludes")))
        # 有一项不合格就一项都不改；后台不提供 direct，满了要说出来而不是悄悄丢掉
        for bad in ({"write_mode": "direct"}, {"write_mode": "x"}, {"model_read": True, "exclude_add": ["../x"]},
                    {"model_read": True, "exclude_add": [f"d{i}" for i in range(60)]}):
            self.assertEqual(400, self.client.patch(url, json=bad).status_code, bad)
        self.assertEqual((False, "confirm", 3), (shown()["model_read"], shown()["write_mode"], len(shown()["excludes"])))
        self.login("pm")
        self.assertEqual(self.client.patch(url, json={"write_mode": "off"}).status_code, 403)

    def test_scope_and_mount(self):
        with self.assertRaises(workspace.WorkspaceError):
            workspace.command("pm", "/workspace bind 719 " + self.nas)
        with self.assertRaises(workspace.WorkspaceError):
            workspace.command("pm", "/workspace model 719 on")
        with self.assertRaises(workspace.WorkspaceError):
            workspace.command("other-pm", "/workspace fields 719")
        with self.assertRaisesRegex(workspace.WorkspaceError, "尚未绑定"):
            workspace.command("pm", "/workspace ls 719 .")
        self.bind()
        for path in ("../secret.md", "/etc/passwd", "private.md", ".git/config", "@eaDir/x.md"):
            with self.assertRaises(workspace.WorkspaceError):
                workspace.command("pm", "/workspace read 719 " + path)
        with patch.object(workspace, "mount_state", return_value="未挂载"):
            with self.assertRaisesRegex(workspace.WorkspaceError, "未挂载"):
                workspace.command("pm", "/workspace find 719 README")
            self.assertIn("未挂载", workspace.command("pm", "/workspace status 719"))
            self.assertIn("due_date", workspace.command("pm", "/workspace fields 719"))

    def test_model_switch_and_exclusions_are_one_configuration(self):
        self.bind()
        status = workspace.command("pm", "/workspace status 719")
        self.assertIn("模型读取：已开启", status)
        self.assertIn("personal", status)
        self.assertIn("未开启", workspace.command("admin", "/workspace model 719 off") + "未开启")
        with self.assertRaises(workspace.WorkspaceError) as caught:
            workspace.scope_for(workspace.actor("pm"), "719", for_model=True)
        self.assertEqual(caught.exception.code, "model_read_off")
        self.assertIn("/workspace model", caught.exception.hint)
        self.assertIn("sample", workspace.command("pm", "/workspace read 719 日期/方案.md"))  # user still can
        self.assertIn("日期", workspace.command("admin", "/workspace exclude 719 add 日期"))
        with self.assertRaisesRegex(workspace.WorkspaceError, "排除"):
            workspace.command("pm", "/workspace read 719 日期/方案.md")
        self.assertNotIn("日期/方案.md", workspace.command("pm", "/workspace find 719 方案"))
        workspace.command("admin", "/workspace exclude 719 remove 日期")
        self.assertIn("日期/方案.md", workspace.command("pm", "/workspace find 719 方案"))
        self.bind("/日期")
        self.assertFalse(workspace.bindings()[self.pid]["model_read"])  # rebinding keeps the switch

    def test_exclusion_patterns(self):
        cases = [("personal/a.md", (), True), ("a/私人/b.md", (), True), ("个人总结.md", (), False),
                 ("财务/预算.md", ("财务",), True), ("x/财务.md", ("财务.md",), True),
                 ("02/私密/a.md", ("02/私密",), True), ("03/私密/a.md", ("02/私密",), False),
                 ("02/草稿/a.tmp", ("*.tmp",), True), ("A/Secret/b.md", ("secret",), True)]
        for path, patterns, expected in cases:
            with self.subTest(path=path, patterns=patterns):
                self.assertEqual(workspace.is_excluded(path, patterns), expected)

    @unittest.skipUnless(sys.platform.startswith("linux"), "NAS file descriptor checks require Linux")
    def test_files_and_symlinks(self):
        self.bind()
        listing = workspace.command("pm", "/workspace ls 719 .")
        self.assertEqual(listing.splitlines()[1:], ["README.md", "日期/"])
        self.assertIn("日期/方案.md", workspace.command("pm", "/workspace find 719 方案"))
        self.assertIn("# Valid", workspace.command("pm", "/workspace read 719 README.md"))
        (self.root / "README.md").unlink()
        (self.root / "README.md").symlink_to(workspace.CATALOG)
        with self.assertRaises(workspace.WorkspaceError):
            workspace.command("pm", "/workspace read 719 README.md")
        scope = workspace.scope_for(workspace.actor("pm"), "719", for_model=True)
        with self.assertRaises(workspace.WorkspaceError):
            workspace.read_text(scope, "README.md")
        self.bind("/日期")
        self.assertIn("方案.md", workspace.command("pm", "/workspace ls 719 ."))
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
        reply_text = workspace.command("admin", f"/workspace bind 719 {self.nas}/{folder}")
        self.assertIn(self.nas + "/" + folder, reply_text)
        workspace.CATALOG.with_name("legacy-paths.json").write_text(json.dumps({"nas-719": self.nas}))
        with db.get_conn() as conn:
            conn.execute("UPDATE project_workspaces SET root_alias='nas-719' WHERE project_id=?", (self.pid,))
        self.assertEqual(workspace.bindings()[self.pid]["path"], self.nas)
        self.assertNotIn("nas-719", workspace.command("admin", "/workspace"))

    def test_material_search_and_read_scope(self):
        self.bind()
        path = "每日/1126/沟通录音.wav"
        write(self, path, "")
        for hidden in (".git", "@eaDir", "#recycle"):
            write(self, f"{hidden}/1126.md", "")
        if sys.platform.startswith("linux"):
            (self.root / "1126链接").symlink_to(self.tmp, target_is_directory=True)
            (self.root / "1126链接.md").symlink_to(workspace.CATALOG)
            with self.assertRaises(workspace.WorkspaceError):
                workspace.command("pm", "/workspace ls 719 1126链接")
        found = workspace.command("pm", "/workspace find 719 1126")
        self.assertEqual(found.splitlines()[1:], ["每日/1126/", path])
        self.assertIn("沟通录音.wav", workspace.command("pm", "/workspace ls 719 每日/1126"))
        with self.assertRaisesRegex(workspace.WorkspaceError, "格式"):
            workspace.command("pm", "/workspace read 719 " + path)
        with self.assertRaisesRegex(workspace.WorkspaceError, "无权"):
            workspace.command("other-pm", "/workspace find 719 1126")
        write(self, "日期/1126.docx", "")
        self.bind("/日期")
        scoped = workspace.command("pm", "/workspace find 719 1126")
        self.assertIn("1126.docx", scoped)
        self.assertNotIn(path, scoped)
        self.assertIn("没有找到", workspace.command("pm", "/workspace find 719 missing"))
        with patch.object(workspace, "SEARCH_ENTRIES", 0):
            self.assertIn("结果不完整", workspace.command("pm", "/workspace find 719 missing"))
        workspace.command("admin", "/workspace bind other " + self.nas + "/日期")
        other = workspace.command("other-pm", "/workspace find other 1126")
        self.assertIn("1126.docx", other)
        self.assertNotIn(path, other)

    def test_read_text_pages_and_formats(self):
        self.bind()
        content = "段" * workspace.PAGE_CHARS + "后续条款"
        (self.root / "旧资料").write_bytes(content.encode("utf-16"))
        self.assertIn("下一页", workspace.command("pm", "/workspace read 719 旧资料"))
        self.assertIn("后续条款", workspace.command("pm", "/workspace read 719 --page 2 旧资料"))
        with self.assertRaisesRegex(workspace.WorkspaceError, "超出"):
            workspace.command("pm", "/workspace read 719 --page 9 旧资料")
        scope = workspace.scope_for(workspace.actor("pm"), "719", for_model=True)
        page = workspace.read_text(scope, "旧资料", 0, 2000)
        self.assertEqual((page.next_offset, page.total), (2000, len(content)))
        rest = workspace.read_text(scope, "旧资料", page.next_offset)
        self.assertEqual(page.text + rest.text, content)
        self.assertIsNone(rest.next_offset)
        (self.root / "gbk.txt").write_bytes("国标编码正文".encode("gb18030"))
        self.assertEqual(workspace.read_text(scope, "gbk.txt").text, "国标编码正文")
        (self.root / "图像.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        with self.assertRaisesRegex(workspace.WorkspaceError, "格式"):
            workspace.command("pm", "/workspace read 719 图像.png")
        with self.assertRaises(workspace.WorkspaceError):
            workspace.command("pm", "/workspace read 719 ../旧资料")
        if sys.platform.startswith("linux"):
            (self.root / "链接.txt").symlink_to(workspace.CATALOG)
            with self.assertRaisesRegex(workspace.WorkspaceError, "链接"):
                workspace.command("pm", "/workspace read 719 链接.txt")

    def test_path_dates(self):
        from datetime import date
        today = date(2026, 11, 30)
        self.assertEqual(workspace.path_date("02每日/1126/微信709 徐新羽_20261126_082814.md", today), date(2026, 11, 26))
        self.assertEqual(workspace.path_date("周报/2026-11-27 周会.md", today), date(2026, 11, 27))
        self.assertEqual(workspace.path_date("1215/计划.md", today), date(2026, 12, 15))
        self.assertEqual(workspace.path_date("0302/计划.md", today), date(2026, 3, 2))
        self.assertIsNone(workspace.path_date("会议/计划.md", today))
        self.assertIsNone(workspace.path_date("709/x.md", today))

    def test_team_jobs_delivery_and_scope(self):
        self.bind()

        def cmd(text, who="pm", chat="chat"):
            return workspace.command(who, "/workspace " + text, chat)
        msg = cmd("compare 719 README.md | 日期/方案.md | 比较结论")
        self.assertIn("#1", msg)
        self.assertIn("排队中", cmd("result 719 1"))
        with self.assertRaises(workspace.WorkspaceError):
            cmd("result 719 1", who="admin", chat="chat2")
        with patch.object(ai_client._client.chat.completions, "create", AsyncMock(
                side_effect=[reply("证据甲"), reply("证据乙"),
                             reply("仅核对了甲"), reply('{"verdict":"revise","reason":"还要根据乙核对结论"}'),
                             reply("两份材料核对完成"), reply('{"verdict":"met","reason":"两份记录均已覆盖"}')])) as api:
            asyncio.run(agent_work.run_next())
            self.assertEqual(api.await_count, 2)
            child = api.await_args_list[0].kwargs["messages"]
            self.assertEqual([m["role"] for m in child], ["system", "user"])
            self.assertIn("只针对文件", child[1]["content"])
            asyncio.run(agent_work.run_next())
            checked = json.loads(api.await_args.kwargs["messages"][-1]["content"])
            self.assertEqual({r["文件"] for r in checked["独立核对结果"]}, {"README.md", "日期/方案.md"})
            self.assertEqual(checked["候选答复"], "两份材料核对完成")
            revision = json.loads(api.await_args_list[-2].kwargs["messages"][-1]["content"])
            self.assertEqual(revision["独立复核意见"], "还要根据乙核对结论")
        self.assertIn("两份材料核对完成", cmd("result 719 1"))
        self.assertIn("后台任务 #1 已完成", db.get_history_rows("chat", 5)[-1]["content"])
        write(self, "日期/方案.md", "已换版")
        shown = cmd("result 719 1")
        self.assertIn("两份材料核对完成", shown)
        self.assertIn("此后已更新", shown)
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
        db.end_session("chat")
        self.assertEqual(cmd("jobs 719"), "暂无任务。")

    def test_comparison_stops_with_gaps_or_budget(self):
        reports = [{"文件": "甲.md", "核对结果": "缺交付回执"}, {"文件": "乙.md", "核对结果": "只记录计划"}]
        with patch.object(agent_work, "team_reports", return_value=reports):
            for verdict, attempts, expected in [("insufficient", 1, "材料不足"), ("revise", 2, "仍有待核对")]:
                with self.subTest(verdict=verdict):
                    api = AsyncMock(side_effect=[reply("全都交付了"),
                                                 reply(json.dumps({"verdict": verdict, "reason": "缺回执"}))] * attempts)
                    result = asyncio.run(agent_work.review_comparison({"id": 1, "question": "交付了吗？"}, api, {}))
                    self.assertEqual(api.await_count, attempts * 2)
                    self.assertIn(expected, result)
                    self.assertIn("缺回执", result)
                    self.assertNotIn("全都交付了", result)
                    self.assertTrue(result.endswith("甲.md\n乙.md"))


if __name__ == "__main__":
    unittest.main()
