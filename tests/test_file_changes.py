"""项目文件的读写操作（ops_files.py、file_changes.py、workspace_write.py）：权限、两种写入方式、版本、备份、撤回和中断。"""
import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

import support

import actions
import agent_tools
import db
import feishu
import file_changes
import mcp_server
import notify
import ops
import workspace
import workspace_write

LINUX = sys.platform.startswith("linux")


def mcp(open_id="pm", project="719"):
    return ops.Principal(db.get_user(open_id), "mcp", "p2p", project)


class FileCase(unittest.TestCase):
    def setUp(self):
        support.setup_world(self)
        self.plan = support.write(self, "计划/方案.md", "# 方案\n用 NFS 共享。\n第三行\n")
        support.bind(self)
        # 可写挂载在测试里就是同一棵目录树的另一个入口；/proc 里的挂载表换成假的
        self.enterContext(patch.object(workspace_write, "WRITE_ROOT", self.tmp))
        self.mount = [str(self.root), ["rw", "relatime"]]
        self.enterContext(patch.object(workspace, "mounts", lambda: iter([tuple(self.mount)])))
        self.sent = AsyncMock(return_value="om_1")
        self.enterContext(patch.dict(notify.CHANNELS, {"feishu": self.sent}))

    def mode(self, mode):
        return workspace.command("admin", f"/workspace write 719 {mode}")

    def call(self, name, args, who=None):
        return ops.call(name, args, who or mcp())

    def refused(self, code, name, args, who=None):
        with self.assertRaises(ops.OpError) as caught:
            self.call(name, args, who)
        self.assertEqual(code, caught.exception.code, caught.exception.message)
        return caught.exception

    def version(self, path="计划/方案.md"):
        return self.call("file.read", {"path": path})["version"]

    def edit(self, before="NFS", after="SMB", **extra):
        return self.call("file.edit", {"path": "计划/方案.md", "version": self.version(),
                                       "edits": [{"before": before, "after": after}], **extra})

    def press(self, action, change, who="pm"):
        return file_changes.handle_card({"action": action, "id": int(change["id"][1:])}, who)

    def leftovers(self):
        return [p for p in self.root.rglob(".pm-assist-*.tmp")]


class ReadTests(FileCase):
    def test_reads_share_scope_and_exclusions_with_the_agent_tools(self):
        support.write(self, "personal/日记.md", "NFS 秘密")
        listing = self.call("file.list", {})
        self.assertEqual(["计划/"], [i["path"] for i in listing["items"]])
        self.assertEqual(["计划/方案.md"], [i["path"] for i in self.call("file.find", {"query": "方案"})["items"]])
        self.assertEqual([("计划/方案.md", 2)],
                         [(h["path"], h["line"]) for h in self.call("file.search", {"pattern": "nfs"})["hits"]])
        page = self.call("file.read", {"path": "./计划/方案.md"})
        self.assertEqual((self.plan.read_text(encoding="utf-8"), None), (page["text"], page["next_offset"]))
        self.refused("excluded", "file.read", {"path": "personal/日记.md"})
        for path in ("../x.md", "/etc/passwd", ".git/config", "@eaDir/a.md"):
            self.refused("outside_project", "file.read", {"path": path})

    def test_who_can_read(self):
        self.refused("no_permission", "file.read", {"path": "计划/方案.md"}, mcp("member"))
        self.refused("no_permission", "file.list", {"project": "719"}, mcp("other-pm", "other"))
        self.refused("no_permission", "file.list", {}, ops.Principal(db.get_user("pm"), "mcp", "group", "719"))
        self.assertEqual("719", self.call("file.list", {"project": "719"}, mcp("admin", None))["project"])
        workspace.command("admin", "/workspace model 719 off")
        self.refused("model_read_off", "file.list", {})

    def test_hints_name_the_callers_own_tools(self):
        error = self.refused("not_found", "file.read", {"path": "没有.md"})
        self.assertIn("file_find", error.hint)
        self.assertNotIn("find_files", error.hint)
        with self.assertRaises(ops.OpError) as caught:
            self.call("file.read", {"path": "没有.md", "project": "719"}, ops.Principal(db.get_user("pm"), "agent", "p2p", "719"))
        self.assertIn("find_files", caught.exception.hint)
        error = self.refused("unbound", "file.list", {"project": "other"}, mcp("admin", None))
        self.assertIn("719", error.hint)             # 说明哪个项目能查
        self.assertIn("能查文件的项目：719", self.refused("invalid_argument", "file.list", {}, mcp("admin", None)).hint)

    def test_mounts_are_parsed_from_the_kernel_table(self):
        with patch.object(workspace.Path, "read_text", return_value="36 35 8:1 / /a\\040b ro,nosuid shared:1 - btrfs /dev/x rw\n"):
            self.assertEqual([("/a b", ["ro", "nosuid"])], list(REAL_MOUNTS()))


REAL_MOUNTS = workspace.mounts


@unittest.skipUnless(LINUX, "写入只在 Linux 上可用")
class WriteTests(FileCase):
    def test_off_by_default_and_only_admins_open_it(self):
        self.refused("no_permission", "file.write", {"path": "a.md", "content": "x"})
        with self.assertRaises(workspace.WorkspaceError):
            workspace.command("pm", "/workspace write 719 direct")
        self.assertIn("直接写入", self.mode("direct"))
        self.assertIn("外部 AI 改文件：直接写入", workspace.command("pm", "/workspace status 719"))
        self.call("file.write", {"path": "a.md", "content": "x"})
        self.refused("no_permission", "file.write", {"path": "a.md", "content": "x"}, mcp("other-pm", "other"))
        self.refused("no_permission", "file.write", {"path": "a.md", "content": "x"}, mcp("member"))
        # 对话里的模型没有写操作，只能预览
        self.refused("no_permission", "file.write", {"path": "a.md", "content": "x"},
                     ops.Principal(db.get_user("pm"), "agent", "p2p", "719"))
        self.assertFalse([t for t in agent_tools.agent.REGISTRY if "write" in t])

    def test_needs_a_writable_mount_of_the_same_directory(self):
        self.mount[1] = ["ro"]
        self.assertIn("现在还写不了", self.mode("direct"))
        self.assertIn("只读", self.refused("not_writable", "file.write", {"path": "a.md", "content": "x"}).message)
        self.mount[:] = ["/somewhere", ["rw"]]
        self.assertIn("没有可写挂载", self.refused("not_writable", "file.write", {"path": "a.md", "content": "x"}).message)
        other = self.tmp / "elsewhere"
        (other / self.nas[1:]).mkdir(parents=True)
        self.mount[:] = [str(other), ["rw"]]
        with patch.object(workspace_write, "WRITE_ROOT", other):
            self.assertIn("不是同一个目录", self.refused("not_writable", "file.write", {"path": "a.md", "content": "x"}).message)
        self.assertFalse((self.root / "a.md").exists())

    def test_direct_edit_writes_backs_up_and_is_audited(self):
        self.mode("direct")
        os.chmod(self.plan, 0o640)
        result = self.edit(reason="改用 SMB")
        self.assertEqual(("applied", "修改"), (result["status"], result["action_name"]))
        self.assertIn("-用 NFS 共享。\n+用 SMB 共享。", result["diff"])
        self.assertEqual("# 方案\n用 SMB 共享。\n第三行\n", self.plan.read_text(encoding="utf-8"))
        self.assertEqual(0o640, self.plan.stat().st_mode & 0o777)
        self.assertEqual(result["version"], self.version())      # 可以接着改
        self.assertEqual([], self.leftovers())
        log = db.list_op_log("719")[0]
        self.assertEqual(("file.edit", "mcp", "pm", "W1 计划/方案.md"), (log["op"], log["via"], log["actor"], log["target"]))
        self.sent.assert_not_awaited()
        undone = self.call("file.restore", {"id": "1"})
        self.assertEqual(("applied", "W1"), (undone["status"], undone["restores"]))
        self.assertIn("NFS", self.plan.read_text(encoding="utf-8"))

    def test_stale_versions_are_refused(self):
        self.mode("direct")
        old = self.version()
        self.plan.write_text("别人改过\n", encoding="utf-8")
        for name, extra in (("file.edit", {"edits": [{"before": "NFS", "after": "SMB"}]}),
                            ("file.write", {"content": "全新"}), ("file.delete", {})):
            self.refused("conflict", name, {"path": "计划/方案.md", "version": old, **extra})
        self.refused("conflict", "file.write", {"path": "计划/方案.md", "content": "没给版本"})
        self.refused("not_found", "file.write", {"path": "新.md", "content": "x", "version": old})
        self.assertEqual("别人改过\n", self.plan.read_text(encoding="utf-8"))

    def test_a_change_between_check_and_replace_is_not_overwritten(self):
        self.mode("direct")
        real = workspace_write._keep_attributes

        def meanwhile(*args):
            self.plan.write_text("同步客户端刚写的\n", encoding="utf-8")
            return real(*args)

        with patch.object(workspace_write, "_keep_attributes", meanwhile):
            error = self.refused("conflict", "file.edit", {"path": "计划/方案.md", "version": self.version(),
                                                            "edits": [{"before": "NFS", "after": "SMB"}]})
        self.assertIn("没有写入", error.message)
        self.assertEqual("同步客户端刚写的\n", self.plan.read_text(encoding="utf-8"))
        self.assertEqual([], self.leftovers())
        self.assertEqual("failed", db.get_file_change(1)["status"])

    def test_edits_must_match_exactly_once(self):
        self.mode("direct")
        for before in ("没有这句", "\n"):
            self.assertIn("唯一命中", self.refused("invalid_argument", "file.edit", {
                "path": "计划/方案.md", "version": self.version(), "edits": [{"before": before, "after": "x"}]}).message)
        self.refused("invalid_argument", "file.edit", {"path": "计划/方案.md", "version": self.version(), "edits": ["x"]})
        self.assertEqual([], db.list_file_changes())

    def test_encoding_and_newlines_are_kept(self):
        self.mode("direct")
        cases = {"gbk.txt": ("gb18030", b""), "bom.csv": ("utf-8", b"\xef\xbb\xbf"),
                 "u16.txt": ("utf-16-le", b"\xff\xfe"), "u16be.txt": ("utf-16-be", b"\xfe\xff")}
        for name, (encoding, bom) in cases.items():
            with self.subTest(name):
                path = self.root / name
                path.write_bytes(bom + "第一行\r\n接口延期\r\n单独\n结尾".encode(encoding))
                self.call("file.edit", {"path": name, "version": self.version(name),
                                        "edits": [{"before": "第一行\n接口延期", "after": "第一行\n接口\n按期"}]})
                self.assertEqual(bom + "第一行\r\n接口\r\n按期\r\n单独\n结尾".encode(encoding), path.read_bytes())
        self.call("file.write", {"path": "gbk.txt", "version": self.version("gbk.txt"), "content": "甲\n乙"})
        self.assertEqual("甲\r\n乙".encode("gb18030"), (self.root / "gbk.txt").read_bytes())

    def test_create_makes_folders_and_refuses_unsafe_targets(self):
        self.mode("direct")
        made = self.call("file.write", {"path": "纪要/2026/周会.md", "content": "# 周会\n"})
        self.assertEqual("create", made["action"])
        self.assertEqual("# 周会\n", (self.root / "纪要/2026/周会.md").read_text(encoding="utf-8"))
        for path, code in (("../逃.md", "outside_project"), (".hidden/a.md", "outside_project"),
                           ("personal/a.md", "excluded"), ("a.docx", "unsupported_format"),
                           (workspace_write.RECYCLE + "/a.md", "outside_project")):
            self.refused(code, "file.write", {"path": path, "content": "x"})
        self.refused("invalid_argument", "file.write", {"path": "a.md", "content": "x\x00"})
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.root / "链接").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ops.OpError):
            self.call("file.write", {"path": "链接/a.md", "content": "x"})
        self.assertEqual([], list(outside.iterdir()))
        self.call("file.restore", {"id": made["id"][1:]})
        self.assertFalse((self.root / "纪要/2026/周会.md").exists())

    def test_delete_moves_to_the_recycle_folder_and_back(self):
        self.mode("direct")
        report = self.root / "报告.docx"
        report.write_bytes(b"PK\x03\x04 any format")
        gone = self.call("file.delete", {"path": "报告.docx"})
        self.assertFalse(report.exists())
        self.assertEqual(b"PK\x03\x04 any format", (self.root / workspace_write.RECYCLE / gone["id"] / "报告.docx").read_bytes())
        self.assertNotIn("报告", str(self.call("file.find", {"query": "报告"})["items"]))    # 回收目录查不到
        support.write(self, "报告.docx", "占位")
        self.refused("conflict", "file.restore", {"id": gone["id"][1:]})
        report.unlink()
        self.call("file.restore", {"id": gone["id"][1:]})
        self.assertEqual(b"PK\x03\x04 any format", report.read_bytes())
        with self.assertRaises(ops.OpError):
            self.call("file.delete", {"path": "计划"})       # 目录不能删
        self.assertTrue(self.plan.exists())

    def test_history(self):
        self.mode("direct")
        self.edit()
        self.call("file.write", {"path": "b.md", "content": "b"})
        self.assertEqual(["W2", "W1"], [i["id"] for i in self.call("file.history", {})["items"]])
        self.assertEqual(["W1"], [i["id"] for i in self.call("file.history", {"path": "计划/方案.md"})["items"]])
        self.assertIn("SMB", self.call("file.history", {"id": "W1"})["diff"])
        self.refused("not_found", "file.history", {"id": 1}, mcp("other-pm", "other"))
        self.assertIn("W2", workspace.command("pm", "/workspace changes 719"))
        shown = workspace.command("pm", "/workspace changes 719 W1")
        self.assertIn("撤回这次改动", str(shown))

    def test_backups_expire_but_the_record_stays(self):
        self.mode("direct")
        self.edit()
        with db.get_conn() as conn:
            conn.execute("UPDATE file_changes SET created_at=datetime('now','-200 days')")
        file_changes.prune()
        self.assertFalse(self.call("file.history", {"id": 1})["can_restore"])
        self.refused("not_found", "file.restore", {"id": 1})


@unittest.skipUnless(LINUX, "写入只在 Linux 上可用")
class ConfirmTests(FileCase):
    def setUp(self):
        super().setUp()
        self.mode("confirm")

    def test_nothing_is_written_until_the_card_is_approved(self):
        before = self.plan.read_bytes()
        change = self.edit(reason="改用 SMB")
        self.assertEqual("pending", change["status"])
        self.assertIn("现在文件还没变", change["message"])
        self.assertEqual(before, self.plan.read_bytes())
        (who, card), _ = self.sent.await_args
        self.assertEqual("pm", who)
        self.assertIn("+用 SMB 共享。", str(card))
        feishu.render(card)
        self.assertTrue(actions.on_web("file_change_approve"))
        self.assertIn("权限", self.press("file_change_approve", change, "member")["toast"]["content"])
        self.assertEqual("error", self.press("file_change_approve", change, "other-pm")["toast"]["type"])
        self.assertEqual(before, self.plan.read_bytes())
        answer = self.press("file_change_approve", change)
        self.assertEqual("success", answer["toast"]["type"])
        self.assertIn("SMB", self.plan.read_text(encoding="utf-8"))
        self.assertEqual(["file.approve", "file.edit"], [r["op"] for r in db.list_op_log("719")])
        self.press("file_change_approve", change)                # 重复点击：还是同一个结果
        self.assertEqual("applied", db.get_file_change(1)["status"])
        self.assertEqual("applied", self.call("file.history", {"id": 1})["status"])
        # 人在卡上点撤回，这一下就是确认，不再发卡
        self.press("file_change_undo", change)
        self.assertIn("NFS", self.plan.read_text(encoding="utf-8"))
        self.assertEqual(1, self.sent.await_count)

    def test_ai_cannot_approve_its_own_change(self):
        self.edit()
        self.refused("no_permission", "file.approve", {"id": 1})
        scopes = frozenset({mcp_server.SCOPE_READ, mcp_server.SCOPE_WRITE})
        offered = {n for n, found in ops.registry().items() if mcp_server.offered(found, mcp(), scopes)}
        self.assertTrue({"file.write", "file.edit", "file.delete", "file.restore"} <= offered)
        self.assertFalse({"file.approve", "file.reject"} & offered)

    def test_reject_and_restore_also_wait(self):
        change = self.edit()
        self.press("file_change_reject", change)
        self.assertEqual("rejected", db.get_file_change(1)["status"])
        self.press("file_change_approve", change)                # 旧卡再点同意不生效
        self.assertIn("NFS", self.plan.read_text(encoding="utf-8"))
        self.press("file_change_approve", self.edit())
        self.assertEqual("pending", self.call("file.restore", {"id": 2})["status"])
        self.assertIn("SMB", self.plan.read_text(encoding="utf-8"))

    def test_approval_checks_everything_again(self):
        change = self.edit()
        self.plan.write_text("手工改过\n", encoding="utf-8")
        answer = self.press("file_change_approve", change)
        self.assertIn("改过", answer["toast"]["content"])
        self.assertEqual("手工改过\n", self.plan.read_text(encoding="utf-8"))
        for command in ("/workspace write 719 off", "/workspace exclude 719 add 计划", "/workspace model 719 off"):
            with self.subTest(command):
                self.plan.write_text("用 NFS\n", encoding="utf-8")
                change = self.edit()
                workspace.command("admin", command)
                self.assertEqual("error", self.press("file_change_approve", change)["toast"]["type"])
                self.assertEqual("用 NFS\n", self.plan.read_text(encoding="utf-8"))
                workspace.command("admin", "/workspace exclude 719 remove 计划")
                workspace.command("admin", "/workspace model 719 on")
                self.mode("confirm")

    def test_unanswered_changes_expire(self):
        change = self.edit()
        with db.get_conn() as conn:
            conn.execute("UPDATE file_changes SET created_at=datetime('now','-9 days')")
        file_changes.prune()
        self.press("file_change_approve", change)
        self.assertEqual("expired", db.get_file_change(1)["status"])
        self.assertIn("NFS", self.plan.read_text(encoding="utf-8"))

    def test_an_interrupted_write_is_settled_by_what_is_on_disk(self):
        for landed in (True, False):
            with self.subTest(landed=landed):
                self.plan.write_text("用 NFS\n", encoding="utf-8")
                number = int(self.edit()["id"][1:])
                db.move_file_change(number, "pending", "applying", decided_by="pm")
                (self.plan.parent / f".pm-assist-W{number}.tmp").write_text("半截")
                if landed:
                    self.plan.write_text("用 SMB\n", encoding="utf-8")
                file_changes.recover()
                self.assertEqual("applied" if landed else "failed", db.get_file_change(number)["status"])
                self.assertEqual([], self.leftovers())

    def test_long_diffs_say_they_are_cut_and_fences_stay_closed(self):
        self.call("file.write", {"path": "长.md", "content": "```\n代码\n```\n" + "行\n" * 9000})
        card = file_changes.card(db.get_file_change(1))
        self.assertIn("没显示完", str(card))
        rendered = feishu.render(card)
        block = next(e["content"] for e in rendered["body"]["elements"] if e.get("content", "").startswith("```diff"))
        self.assertEqual(2, block.count("```"))


if __name__ == "__main__":
    unittest.main()
