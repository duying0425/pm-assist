import sqlite3
import unittest
from contextlib import closing

from support import db

# Columns init_db adds to tables created by older versions. Each must come back, defined as in a fresh database.
MIGRATED_COLUMNS = [
    ("facts", "dimension"), ("facts", "last_verified_at"), ("todos", "last_verified_at"),
    ("projects", "updated_at"), ("projects", "aliases"), ("org_units", "manager_id"),
    ("meetings", "transcript_source_id"), ("conversations", "project"), ("conversations", "uses_files"),
    ("conversations", "trace"), ("workspace_jobs", "notified"), ("project_workspaces", "model_read"),
    ("project_workspaces", "excludes"), ("project_workspaces", "owner"), ("project_workspaces", "absorb_skips"),
    ("workspace_selections", "context"), ("user_chat_ids", "chat_type"),
]


def database(*statements):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    for statement in statements:
        conn.execute(statement)
    return conn


class SchemaCheckTests(unittest.TestCase):
    def test_fresh_database_has_no_drift(self):
        with closing(database()) as conn:
            db.init_db(conn)
            self.assertEqual(([], []), db.check_schema(conn))

    def test_every_migrated_column_comes_back(self):
        with closing(database()) as conn:
            db.init_db(conn)
            for table, column in MIGRATED_COLUMNS:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
            db.init_db(conn)
            db.init_db(conn)
            problems, notes = db.check_schema(conn)
        self.assertEqual([], problems)
        self.assertEqual(["已知差异 projects"], [note.split(".")[0] for note in notes])

    def test_production_shaped_tables_upgrade_with_only_known_drift(self):
        # The shapes production had on 2026-12-02: no projects.updated_at, UTC and nullable created_at.
        with closing(database(
                "CREATE TABLE projects (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL,"
                " description TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL DEFAULT '',"
                " active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))",
                "INSERT INTO projects(name, created_at) VALUES('719', '2026-11-01 10:00:00')",
                "CREATE TABLE conversations (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL,"
                " role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP)",
                "CREATE TABLE processed_events (event_id TEXT PRIMARY KEY, created_at TEXT DEFAULT CURRENT_TIMESTAMP)",
                "CREATE TABLE knowledge_old (id INTEGER)")) as conn:
            db.init_db(conn)
            problems, notes = db.check_schema(conn)
            row = conn.execute("SELECT created_at, updated_at FROM projects WHERE name='719'").fetchone()
        self.assertEqual([], problems)
        self.assertEqual("2026-11-01 10:00:00", row["updated_at"])
        self.assertIn("旧表 knowledge_old", notes)
        self.assertEqual({"conversations.created_at", "processed_events.created_at", "projects.updated_at"},
                         {note.split()[1].rstrip(":") for note in notes if note.startswith("已知差异")})

    def test_reports_missing_columns_indexes_and_unknown_differences(self):
        with closing(database(
                "CREATE TABLE pending_notes (chat_id TEXT PRIMARY KEY, items_json TEXT, created_at INTEGER NOT NULL)",
                "CREATE TABLE user_chat_ids (open_id TEXT NOT NULL, chat_id TEXT NOT NULL)")) as conn:
            db.init_db(conn)
            conn.execute("ALTER TABLE chat_bindings DROP COLUMN created_at")  # no migration re-adds it
            problems, _ = db.check_schema(conn)
        self.assertIn("缺列 chat_bindings.created_at", problems)
        self.assertTrue(any(p.startswith("定义不同 pending_notes.items_json") for p in problems), problems)
        self.assertTrue(any(p.startswith("缺索引 user_chat_ids") for p in problems), problems)


if __name__ == "__main__":
    unittest.main()
