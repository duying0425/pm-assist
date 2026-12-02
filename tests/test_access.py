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

    def test_old_projects_table_gains_updated_at(self):
        # Production's projects table predates updated_at; the old ALTER with an expression default failed silently.
        conn = db.get_conn()
        conn.executescript(
            "CREATE TABLE projects_old AS SELECT id, name, description, aliases, created_by, active, created_at"
            " FROM projects; DROP TABLE projects; ALTER TABLE projects_old RENAME TO projects;")
        conn.close()
        db.init_db()
        before = db.get_project_by_name("719")
        self.assertEqual(before["created_at"], before["updated_at"])
        db.update_project(self.other_pid, active=0)
        self.assertEqual(0, db.get_project(self.other_pid)["active"])
        db.add_project("新项目")
        self.assertTrue(db.get_project_by_name("新项目")["updated_at"])

    def test_unbound_project_is_reserved_and_closed(self):
        reserved = db.get_project_by_name(access.UNBOUND_PROJECT)
        self.assertEqual(0, reserved["active"])
        self.assertNotIn(access.UNBOUND_PROJECT, [p["name"] for p in db.list_projects()])

    def test_visibility_predicate_uses_supplied_alias_and_denies_inactive_staff(self):
        pm = db.get_user("pm")
        sql, params = access.visible_items_sql(pm, "material")
        self.assertIn("material.visibility", sql)
        self.assertNotIn("m.visibility", sql)
        self.assertEqual(["719", "pm", "pm"], params)
        self.assertEqual(("0", []), access.visible_items_sql(dict(pm, status="pending"), "material"))
