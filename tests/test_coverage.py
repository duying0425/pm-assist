"""查漏：台账可能缺什么（coverage.py）。台账新不代表全。"""
import unittest
from datetime import date, timedelta

from support import bind, main, setup_world, write
import candidates
import coverage
import db
import sources

TODAY = date.today()


class CoverageTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def gaps(self):
        return "\n".join(coverage.gaps("719", TODAY))

    def test_a_busy_ledger_can_still_lack_whole_kinds(self):
        for number in range(30):
            db.add_todo(f"待办{number}", project="719", owner="李四", due_date=TODAY.isoformat())
        self.assertIn("台账里没有今天以后的里程碑、在跟的风险问题或依赖、做过的决定", self.gaps())
        db.add_fact("milestone", "过去的节点", "", project="719", due_date=(TODAY - timedelta(days=1)).isoformat())
        self.assertIn("今天以后的里程碑", self.gaps())                   # 过去的不算
        db.add_fact("milestone", "样件交付", "", project="719", due_date=(TODAY + timedelta(days=9)).isoformat())
        db.add_fact("risk", "接口对不上", "", project="719", owner="李四")
        db.add_fact("decision", "用方案二", "", project="719")
        db.add_fact("risk", "别的项目的", "", project="other")
        self.assertNotIn("台账里没有", self.gaps())

    def test_closed_risks_do_not_count(self):
        number = db.add_fact("risk", "缺芯片", "", project="719")
        self.assertNotIn("风险问题或依赖", self.gaps())
        db.update_fact(number, status="resolved")
        self.assertIn("风险问题或依赖", self.gaps())

    def test_unread_documents_and_waiting_suggestions(self):
        bind(self)
        write(self, "周报/1.md", "# 本周\n接口联调安排和负责人。")
        write(self, "周报/2.md", "# 上周\n样件交付时间和风险。")
        main.sources.command(db.get_user("admin"), "/absorb owner 719 杜莹芳")
        sources.scan("719")
        self.assertIn("登记的 2 份资料里，2 份没读过", self.gaps())
        with db.get_conn() as conn:
            conn.execute("UPDATE source_items SET absorbed_at=datetime('now'), absorbed_segments=segments")
        self.assertNotIn("没读过", self.gaps())
        candidates.queue("719", "file", [{"kind": "new_todo", "title": "整理接口"}])
        self.assertIn("收件箱里还有 1 条待审建议", self.gaps())


if __name__ == "__main__":
    unittest.main()
