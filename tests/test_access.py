"""Explicit project and intake visibility policies."""
import unittest

from support import db, setup_world
import access


class AccessTests(unittest.TestCase):
    def setUp(self):
        setup_world(self)

    def test_only_active_staff_can_use_enabled_projects_in_scope(self):
        admin, pm, member = (db.get_user(user) for user in ("admin", "pm", "member"))
        self.assertTrue(access.is_active_staff(admin))
        self.assertTrue(access.is_active_staff(pm))
        self.assertFalse(access.is_active_staff(member))
        self.assertFalse(access.is_active_staff(dict(pm, status="pending")))
        self.assertEqual(self.other_pid, access.check_project(admin, "other")["id"])
        self.assertTrue(access.can_use_project(pm, "719"))
        self.assertFalse(access.can_use_project(pm, "other"))
        self.assertFalse(access.can_use_project(member, "719"))
        with self.assertRaises(access.ProjectAccessError) as caught:
            access.check_project(pm, "other")
        self.assertEqual("no_permission", caught.exception.reason)
        db.update_project(self.other_pid, active=0)
        with self.assertRaises(access.ProjectAccessError) as caught:
            access.check_project(admin, "other")
        self.assertEqual("not_found", caught.exception.reason)

    def test_visibility_predicate_uses_supplied_alias_and_denies_inactive_staff(self):
        pm = db.get_user("pm")
        sql, params = access.visible_items_sql(pm, "material")
        self.assertIn("material.visibility", sql)
        self.assertNotIn("m.visibility", sql)
        self.assertEqual(["719", "pm", "pm"], params)
        self.assertEqual(("0", []), access.visible_items_sql(dict(pm, status="pending"), "material"))
