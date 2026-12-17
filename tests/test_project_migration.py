import unittest

from support import db, setup_world


class ProjectMigrationTests(unittest.TestCase):
    def test_legacy_yadi_project_assumptions_move_into_the_profile_once(self):
        setup_world(self)
        db.revert_migration("project_background")   # 模拟升级前的库
        db.add_fact("knowledge", "已有台账", "背景", project="雅迪")
        for number in range(4):
            db.add_assumption(f"项目预设{number}", "项目背景", scope="project", scope_ref="yadi")
        db.add_assumption("客户预设", "客户背景", scope="client", scope_ref="yadi")

        db.init_db()
        db.init_db()

        lines = db.get_profile("雅迪")["background"]["value"]
        self.assertEqual([f"项目预设{n}：项目背景" for n in range(4)], lines)
        self.assertEqual(1, len(db.list_assumptions(scope="client")))
        self.assertEqual([], db.list_assumptions(scope="project"))

    def test_project_background_migration_reverts(self):
        setup_world(self)
        db.revert_migration("project_background")
        kept = db.add_assumption("对外文档", "用日文", scope="project", scope_ref="719", confidence="assumed")
        db.init_db()
        self.assertEqual(["（推测）对外文档：用日文"], db.get_profile("719")["background"]["value"])
        self.assertNotIn("对外文档", db.get_assumptions_context("719")["dept_assumptions"])
        db.revert_migration("project_background")
        self.assertNotIn("background", db.get_profile("719"))
        self.assertEqual(1, db.get_assumption(kept)["active"])
