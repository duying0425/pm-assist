import unittest

from support import db, setup_world


class ProjectMigrationTests(unittest.TestCase):
    def test_legacy_yadi_project_assumptions_are_injected_idempotently(self):
        setup_world(self)
        db.add_fact("knowledge", "已有台账", "背景", project="雅迪")
        for number in range(4):
            db.add_assumption(f"项目预设{number}", "项目背景", scope="project", scope_ref="yadi")
        db.add_assumption("客户预设", "客户背景", scope="client", scope_ref="yadi")

        db.init_db()
        db.init_db()

        context = db.get_assumptions_context("雅迪")["project_assumptions"]
        for number in range(4):
            self.assertEqual(1, context.count(f"项目预设{number}"))
        self.assertNotIn("客户预设", context)
