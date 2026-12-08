"""温故知新第 2a 阶段：资料登记、每日扫描、读取器和 /absorb（docs/项目自动化/温故知新.md 第 2、5、6 节）。"""
import asyncio
import os
import time
import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

from support import bind, db, main, setup_world, write
import sources
import workspace


def body(n, word="进展"):
    return "\n".join(f"第{i}行{word}内容，记录事项编号{i}。" for i in range(n))


class ReaderTests(unittest.TestCase):
    def test_markdown_is_cut_by_headings_and_ignores_headings_in_code(self):
        text = "前言一句\n# 总体\n说明\n## 风险\n- 供应商延期\n```\n# 不是标题\n```\n# 计划\n周五评审"
        pieces = sources.markdown_segments(text)
        self.assertEqual(["开头", "总体", "总体 / 风险", "计划"], [p.locator.split(" · ")[0] for p in pieces])
        self.assertIn("# 不是标题", pieces[2].text)
        self.assertEqual("计划 · L9-10", pieces[3].locator)

    def test_long_text_is_cut_by_content_so_an_insert_changes_few_segments(self):
        lines = body(600).splitlines()
        before = {sources.fingerprint(p.text)[0] for p in sources.text_segments("\n".join(lines))}
        lines.insert(300, "新增：客户要求提前到 12 月 20 日交付。")
        after = {sources.fingerprint(p.text)[0] for p in sources.text_segments("\n".join(lines))}
        self.assertGreater(len(before), 5)
        self.assertLessEqual(len(after - before), 2)

    def test_fingerprint_ignores_layout_and_punctuation(self):
        self.assertEqual(sources.fingerprint("| 负责人 | 张三 |\n|---|---|")[0],
                         sources.fingerprint("|负责人|张三|")[0])
        self.assertEqual(sources.fingerprint("截止：12月5日。")[0], sources.fingerprint("截止 12月5日")[0])
        self.assertNotEqual(sources.fingerprint("截止 12月5日")[0], sources.fingerprint("截止 12月6日")[0])
        self.assertEqual(("", 0), sources.fingerprint("  --- \n"))


class ScanTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        bind(self)
        write(self, "周报/1126.md", "# 周报\n本周完成接口联调。\n# 风险\n供应商延期。")
        write(self, "notes.txt", body(20))
        write(self, "config.json", "{}")
        write(self, "私人/日记.md", "不应读取")
        write(self, ".hidden/草稿.md", "不应读取")

    def items(self):
        return {i["ref"]: i for i in db.list_source_items("719")}

    def touch(self, relative, text=None):
        path = self.root / relative
        if text is not None:
            path.write_bytes(text.encode())
        stamp = time.time() + 5
        os.utime(path, (stamp, stamp))

    def test_new_changed_unchanged_and_deleted(self):
        first = sources.scan("719")
        self.assertEqual((2, 2, 0, 0), (first["seen"], first["added"], first["changed"], first["removed"]))
        items = self.items()
        self.assertEqual({"周报/1126.md", "notes.txt"}, set(items))  # json, excluded and hidden left out
        self.assertEqual("2026-11-26", items["周报/1126.md"]["source_date"])
        self.assertEqual("pm", items["周报/1126.md"]["author"])  # the only PM of 719
        self.assertEqual(2, len(items["周报/1126.md"]["segments"]))

        with patch.object(workspace, "read_bytes", wraps=workspace.read_bytes) as reads:
            again = sources.scan("719")
        self.assertEqual(0, reads.call_count)  # size and mtime unchanged: nothing is read
        self.assertEqual((0, 0, 0), (again["added"], again["changed"], again["changed_chars"]))

        self.touch("notes.txt")  # saved again, same bytes
        self.touch("周报/1126.md", "# 周报\n本周完成接口联调\n\n# 风险\n供应商  延期")  # layout only
        layout = sources.scan("719")
        self.assertEqual((0, 0), (layout["changed"], layout["changed_chars"]))

        self.touch("周报/1126.md", "# 周报\n本周完成接口联调。\n# 风险\n供应商延期。\n# 下周\n客户评审定在 12 月 3 日。")
        grown = sources.scan("719")
        self.assertEqual(1, grown["changed"])
        self.assertLess(grown["changed_chars"], 30)  # only the new section counts

        (self.root / "notes.txt").unlink()
        with patch.object(workspace, "walk_files", return_value=([], False, "扫描时间达到上限")):
            self.assertEqual(0, sources.scan("719")["removed"])  # an unfinished walk never deletes
        self.assertEqual(1, sources.scan("719")["removed"])
        self.assertEqual("deleted", self.items()["notes.txt"]["status"])

    def test_exclusions_skips_and_unreadable_files(self):
        write(self, "草稿/ai.md", "AI 协作中间稿")
        write(self, "财务/预算.md", "金额")
        sources.scan("719")
        workspace.command("admin", "/workspace exclude 719 add 财务")
        sources.command(db.get_user("pm"), "/absorb skip 719 草稿")
        with patch.object(workspace, "read_bytes", wraps=workspace.read_bytes) as reads:
            sources.scan("719")
        read = {call.args[1] for call in reads.call_args_list}
        self.assertNotIn("财务/预算.md", read)
        self.assertNotIn("草稿/ai.md", read)
        items = self.items()
        self.assertEqual(("excluded", "skipped"), (items["财务/预算.md"]["status"], items["草稿/ai.md"]["status"]))
        sources.command(db.get_user("pm"), "/absorb unskip 719 草稿")
        sources.scan("719")
        self.assertEqual("active", self.items()["草稿/ai.md"]["status"])

        write(self, "大文件.txt", "x" * 64)
        with patch.object(workspace, "TEXT_BYTES", 16):
            sources.scan("719")
        self.assertEqual("error", self.items()["大文件.txt"]["status"])
        with patch.object(workspace, "read_bytes", wraps=workspace.read_bytes) as reads:
            sources.scan("719")
        self.assertEqual(0, reads.call_count)  # a failed file is retried only when it changes

    def test_model_read_off_is_not_scanned(self):
        workspace.command("admin", "/workspace model 719 off")
        with self.assertRaises(workspace.WorkspaceError):
            sources.scan("719")
        self.assertEqual([], sources.scan_all())
        self.assertIn("未开启模型读取", sources.command(db.get_user("pm"), "/absorb"))


class CommandTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        bind(self)
        write(self, "20261201_周会.md", "# 结论\n确认交付计划。")
        write(self, "2026-09-01 总体设计.md", "# 架构\n分三层。")

    def test_status_lists_recent_materials_and_sets_old_ones_apart(self):
        pm = db.get_user("pm")
        reply = sources.command(pm, "/absorb scan")
        self.assertIn("新增 2", reply)
        with patch.object(sources, "_now", return_value=datetime(2026, 12, 8, 2, tzinfo=timezone.utc)):
            status = sources.project_status("719", today=date(2026, 12, 8))
        self.assertIn("资料作者：杜莹芳", status)
        self.assertIn("待吸收 1 份", status)
        self.assertIn("20261201_周会.md · 12-01", status)
        self.assertIn("另有 1 份资料日期在 30 天前", status)
        self.assertNotIn("总体设计.md ·", status)

    def test_rights(self):
        self.assertIn("仅限", sources.command(db.get_user("member"), "/absorb"))
        self.assertIn("未绑定工作区", sources.command(db.get_user("other-pm"), "/absorb"))
        self.assertIn("只能扫描你负责的项目", sources.command(db.get_user("other-pm"), "/absorb scan 719"))
        self.assertIn("无权", sources.command(db.get_user("other-pm"), "/absorb skip 719 草稿"))
        self.assertIn("仅管理员", sources.command(db.get_user("pm"), "/absorb owner 719 杜莹芳"))
        self.assertIn("资料作者：王五", sources.command(db.get_user("admin"), "/absorb owner 719 王五"))
        self.assertEqual("other-pm", workspace.bindings()[self.pid]["owner"])
        self.assertIn("找不到用户", sources.command(db.get_user("admin"), "/absorb owner 719 不存在"))
        self.assertIn("/absorb scan", sources.command(db.get_user("pm"), "/absorb help"))

    def test_daily_job_scans_off_the_event_loop(self):
        with patch.object(sources, "scan_all") as scan_all:
            asyncio.run(main._scan_sources())
        scan_all.assert_called_once()


if __name__ == "__main__":
    unittest.main()
