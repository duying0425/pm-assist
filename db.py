from __future__ import annotations

import sqlite3
from collections import defaultdict
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone

import json as _json
import logging as _logging
import os as _os
import re
import time as _time

import access
import settings

DB_PATH = "pm_assist.db"
SHANGHAI = timezone(timedelta(hours=8))  # routing history and other audit times
_CONTINUATION_TTL = "-30 minutes"

# sub_type → dimension mapping (universal PM taxonomy)
TYPE_TO_DIMENSION = {
    "risk":        "risk",
    "issue":       "risk",
    "blocker":     "risk",
    "dependency":  "risk",
    "milestone":   "schedule",
    "decision":    "decision",
    "process":     "decision",
    "team":        "resource",
    "client":      "stakeholder",
    "org":         "stakeholder",
    "knowledge":   "scope",
}

_CATEGORY_TYPE_MAP = {
    "org": "org",
    "process": "process",
    "项目框架": "process",
    "工作流程": "process",
    "customer": "client",
    "risk": "knowledge",
}
_NOTE_PREFIX_TYPE = {
    "[风险]": "risk",
    "[里程碑]": "milestone",
    "[决策]": "decision",
    "[人员]": "team",
    "[客户信息]": "client",
}

ACTIONABLE_TYPES = {"risk", "issue", "blocker", "dependency", "milestone", "decision"}
KNOWLEDGE_TYPES  = {"org", "process", "client", "knowledge", "team"}

PENDING_TTL = settings.define(
    "pending_ttl", group="系统", label="追问有效期", kind="int", default=1800, minimum=60, maximum=86400,
    unit="秒", description="AI 追问（澄清问题）等多久内回答有效。待审建议（收件箱）另有有效期。")
SESSION_IDLE = settings.define(
    "session_idle_hours", group="对话与工具循环", label="会话空闲多久结束", kind="float", default=12,
    minimum=1, maximum=720, unit="小时",
    description="同一个聊天超过这么久没有新消息，下一条消息开始新会话：旧会话存档（/history 可查），"
                "它的摘要带入新会话。/clear 也会结束当前会话，但不带摘要。")
TODO_OPEN_LIMIT = settings.define(
    "todo_open_limit", group="AI 洗盘", label="带入的进行中待办", kind="int", default=30, minimum=0, maximum=500,
    unit="条", description="洗盘、状态汇报（以及整份台账模式的对话）带入的进行中待办最多条数。")
TODO_DONE_LIMIT = settings.define(
    "todo_done_limit", group="AI 洗盘", label="带入的已完成待办", kind="int", default=10, minimum=0, maximum=200,
    unit="条", description="同上场景带入的近期已完成待办最多条数。")
TODO_DONE_DAYS = settings.define(
    "todo_done_days", group="AI 洗盘", label="已完成待办的时间窗口", kind="int", default=14, minimum=1, maximum=365,
    unit="天", description="只带入最近这么多天内完成的待办。")

_CONFIDENCE_LABEL = {"universal": "铁律", "common": "通常", "assumed": "推测"}
_SCOPE_LABEL       = {"dept": "部门", "project": "项目", "client": "客户", "global": "全局"}


# 写锁最多等这么久（秒）。卡片回调另有自己的答复时限（actions.ANSWER_SECONDS），写库在线程里等，不卡事件循环。
BUSY_SECONDS = 10
# 日志模式：默认 WAL，读和写互不阻塞（卡片回调、对话、定时任务同时读写时不再排队等锁）。
# 数据库须在本机磁盘上（WAL 不支持网络文件系统）；环境变量 DB_JOURNAL_MODE=delete 可改回旧模式。
# WAL 模式下的备份要用 SQLite backup API（main._do_db_backup 已是），不能直接复制 .db 文件。
JOURNAL_MODE = _os.getenv("DB_JOURNAL_MODE", "wal").strip().lower()
_JOURNAL_MODES = {"wal", "delete", "truncate", "persist"}
_journal_set: set[str] = set()


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=BUSY_SECONDS)
    conn.row_factory = sqlite3.Row
    if DB_PATH not in _journal_set and DB_PATH != ":memory:":
        _journal_set.add(DB_PATH)          # 日志模式记在数据库文件里，每个进程设一次就够
        if JOURNAL_MODE in _JOURNAL_MODES:
            try:
                conn.execute(f"PRAGMA journal_mode={JOURNAL_MODE}")
            except sqlite3.OperationalError:
                _logging.getLogger(__name__).warning("could not set journal_mode=%s", JOURNAL_MODE)
    return conn


def init_db(conn=None):
    """Create missing tables and indexes and upgrade older tables (idempotent). `conn`: another database."""
    with conn if conn is not None else get_conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS facts (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                type        TEXT    NOT NULL,
                dimension   TEXT    NOT NULL DEFAULT '',
                title       TEXT    NOT NULL,
                body        TEXT    NOT NULL,
                status      TEXT    NOT NULL DEFAULT 'active',
                priority    TEXT    NOT NULL DEFAULT '',
                owner       TEXT    NOT NULL DEFAULT '',
                due_date    TEXT    NOT NULL DEFAULT '',
                project     TEXT    NOT NULL DEFAULT 'yadi',
                source      TEXT    NOT NULL DEFAULT 'manual',
                created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
                updated_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE TABLE IF NOT EXISTS assumptions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                scope       TEXT    NOT NULL DEFAULT 'dept',
                scope_ref   TEXT    NOT NULL DEFAULT '',
                title       TEXT    NOT NULL,
                body        TEXT    NOT NULL,
                confidence  TEXT    NOT NULL DEFAULT 'common',
                source      TEXT    NOT NULL DEFAULT 'manual',
                active      INTEGER NOT NULL DEFAULT 1,
                created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
                updated_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE TABLE IF NOT EXISTS org_units (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                type        TEXT    NOT NULL,
                name        TEXT    NOT NULL,
                parent_id   INTEGER DEFAULT NULL,
                manager_id  INTEGER DEFAULT NULL,
                feishu_id   TEXT    NOT NULL DEFAULT '',
                attributes  TEXT    NOT NULL DEFAULT '{}',
                active      INTEGER NOT NULL DEFAULT 1,
                created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE TABLE IF NOT EXISTS conversations (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id     TEXT    NOT NULL,
                role        TEXT    NOT NULL,
                content     TEXT    NOT NULL,
                created_at  TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP  -- UTC, as in the deployed schema
            );
            CREATE TABLE IF NOT EXISTS processed_events (
                event_id    TEXT    PRIMARY KEY,
                created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE TABLE IF NOT EXISTS card_clicks (
                key         TEXT    PRIMARY KEY,
                message_id  TEXT    NOT NULL DEFAULT '',
                status      TEXT    NOT NULL DEFAULT 'running',
                result      TEXT    NOT NULL DEFAULT '',
                updated_at  REAL    NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS pending_notes (
                chat_id     TEXT    PRIMARY KEY,
                items_json  TEXT    NOT NULL,
                created_at  INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_bindings (
                chat_id    TEXT    PRIMARY KEY,
                project    TEXT    NOT NULL,
                created_at TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE TABLE IF NOT EXISTS todos (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                title           TEXT    NOT NULL,
                body            TEXT    NOT NULL DEFAULT '',
                status          TEXT    NOT NULL DEFAULT 'open',
                priority        TEXT    NOT NULL DEFAULT 'medium',
                owner           TEXT    NOT NULL DEFAULT '',
                due_date        TEXT    NOT NULL DEFAULT '',
                project         TEXT    NOT NULL DEFAULT 'yadi',
                source_fact_id  INTEGER DEFAULT NULL,
                plan_id         INTEGER DEFAULT NULL,
                source          TEXT    NOT NULL DEFAULT 'manual',
                created_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
                updated_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE TABLE IF NOT EXISTS users (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                open_id     TEXT    UNIQUE NOT NULL,
                name        TEXT    NOT NULL DEFAULT '',
                role        TEXT    NOT NULL DEFAULT 'pending',
                project     TEXT    NOT NULL DEFAULT '',
                status      TEXT    NOT NULL DEFAULT 'pending',
                created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
                updated_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE TABLE IF NOT EXISTS projects (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                name        TEXT    UNIQUE NOT NULL,
                description TEXT    NOT NULL DEFAULT '',
                aliases     TEXT    NOT NULL DEFAULT '',
                created_by  TEXT    NOT NULL DEFAULT '',
                active      INTEGER NOT NULL DEFAULT 1,
                created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
                updated_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE TABLE IF NOT EXISTS meetings (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                project         TEXT    NOT NULL DEFAULT '',
                title           TEXT    NOT NULL DEFAULT '',
                start           TEXT    NOT NULL DEFAULT '',
                "end"           TEXT    NOT NULL DEFAULT '',
                day             TEXT    NOT NULL DEFAULT '',
                category        TEXT    NOT NULL DEFAULT '',
                visibility      TEXT    NOT NULL DEFAULT 'project',
                uploader        TEXT    NOT NULL DEFAULT '',
                participants    TEXT    NOT NULL DEFAULT '[]',
                summary         TEXT    NOT NULL DEFAULT '',
                transcript_source_id INTEGER DEFAULT NULL,
                status          TEXT    NOT NULL DEFAULT 'active',
                missing         TEXT    NOT NULL DEFAULT '[]',
                inferred        TEXT    NOT NULL DEFAULT '[]',
                warnings        TEXT    NOT NULL DEFAULT '[]',
                routed_by       TEXT    NOT NULL DEFAULT '',
                routing_reason  TEXT    NOT NULL DEFAULT '',
                routing_history TEXT    NOT NULL DEFAULT '[]',
                created_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
                updated_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE TABLE IF NOT EXISTS meeting_sources (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                meeting_id      INTEGER NOT NULL REFERENCES meetings(id),
                channel         TEXT    NOT NULL,
                producer        TEXT    NOT NULL DEFAULT '',
                artifact        TEXT    NOT NULL DEFAULT '',
                minute_url      TEXT    NOT NULL DEFAULT '',
                minute_token    TEXT    NOT NULL DEFAULT '',
                audio_sha256    TEXT    NOT NULL DEFAULT '',
                content_sha256  TEXT    NOT NULL,
                location        TEXT    NOT NULL DEFAULT 'managed',
                path            TEXT    NOT NULL,
                uploader        TEXT    NOT NULL DEFAULT '',
                version         INTEGER NOT NULL DEFAULT 1,
                superseded_by   INTEGER DEFAULT NULL,
                received_at     TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
                report          TEXT    NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS meeting_items (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                meeting_id  INTEGER NOT NULL REFERENCES meetings(id),
                source_id   INTEGER NOT NULL REFERENCES meeting_sources(id),
                kind        TEXT    NOT NULL,
                owner       TEXT    NOT NULL DEFAULT '',
                due         TEXT    NOT NULL DEFAULT '',
                done        INTEGER NOT NULL DEFAULT 0,
                text        TEXT    NOT NULL,
                todo_id     INTEGER DEFAULT NULL
            );
            CREATE TABLE IF NOT EXISTS meeting_lines (
                source_id   INTEGER NOT NULL REFERENCES meeting_sources(id),
                seq         INTEGER NOT NULL,
                ts          INTEGER DEFAULT NULL,
                speaker     TEXT    NOT NULL DEFAULT '',
                name        TEXT    NOT NULL DEFAULT '',
                text        TEXT    NOT NULL,
                PRIMARY KEY (source_id, seq)
            );
            CREATE TABLE IF NOT EXISTS system_settings (
                key         TEXT    PRIMARY KEY,
                value       TEXT    NOT NULL DEFAULT '',
                updated_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
            );
            -- 运行参数的修改记录（settings.py）。旧值/新值为 NULL 表示当时库里没有这一行，即默认值。
            CREATE TABLE IF NOT EXISTS setting_changes (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                key         TEXT    NOT NULL,
                old_value   TEXT,
                new_value   TEXT,
                actor       TEXT    NOT NULL DEFAULT '',
                created_at  TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_setting_changes_key ON setting_changes(key, id);
            CREATE TABLE IF NOT EXISTS project_workspaces (
                project_id INTEGER NOT NULL REFERENCES projects(id),
                node TEXT NOT NULL,
                root_alias TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (project_id, node)
            );
            CREATE TABLE IF NOT EXISTS user_chat_ids (
                open_id TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                chat_type TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (open_id, chat_id)
            );
            CREATE TABLE IF NOT EXISTS workspace_selections (
                chat_id TEXT NOT NULL, open_id TEXT NOT NULL, project_id INTEGER NOT NULL,
                directory TEXT NOT NULL, files TEXT NOT NULL, incomplete INTEGER NOT NULL,
                context TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY (chat_id, open_id)
            );
            CREATE INDEX IF NOT EXISTS idx_facts_status_project    ON facts(status, project);
            CREATE TABLE IF NOT EXISTS workspace_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, open_id TEXT NOT NULL,
                project_id INTEGER NOT NULL, directory TEXT NOT NULL, path TEXT NOT NULL,
                identity TEXT NOT NULL, question TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued', lease TEXT, until_at REAL,
                attempts INTEGER NOT NULL DEFAULT 0, result TEXT NOT NULL DEFAULT '',
                parent_id INTEGER REFERENCES workspace_jobs(id), is_group INTEGER NOT NULL DEFAULT 0,
                plan TEXT NOT NULL DEFAULT '[]'
            );
            CREATE TABLE IF NOT EXISTS agent_traces (
                id INTEGER PRIMARY KEY AUTOINCREMENT, turn_id TEXT NOT NULL, chat_id TEXT NOT NULL DEFAULT '',
                open_id TEXT NOT NULL DEFAULT '', project TEXT NOT NULL DEFAULT '', depth INTEGER NOT NULL DEFAULT 0,
                round INTEGER NOT NULL DEFAULT 0, tool TEXT NOT NULL, call_id TEXT NOT NULL DEFAULT '',
                args TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT '', result_chars INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0, prompt_tokens INTEGER NOT NULL DEFAULT 0,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE INDEX IF NOT EXISTS idx_agent_traces_turn ON agent_traces(turn_id);
            CREATE INDEX IF NOT EXISTS idx_agent_traces_created ON agent_traces(created_at);
            CREATE TABLE IF NOT EXISTS op_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT, op TEXT NOT NULL, via TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL DEFAULT '', project TEXT NOT NULL DEFAULT '', target TEXT NOT NULL DEFAULT '',
                args TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE INDEX IF NOT EXISTS idx_op_log_project ON op_log(project, created_at);
            CREATE TABLE IF NOT EXISTS file_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL, directory TEXT NOT NULL,
                path TEXT NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL,
                before_version TEXT NOT NULL DEFAULT '', after_version TEXT NOT NULL DEFAULT '',
                before_data BLOB, after_data BLOB, diff TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
                restores INTEGER, requested_by TEXT NOT NULL DEFAULT '', via TEXT NOT NULL DEFAULT '',
                mode TEXT NOT NULL DEFAULT '', decided_by TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                finished_at TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_file_changes_project ON file_changes(project, id);
            CREATE TABLE IF NOT EXISTS due_reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT, open_id TEXT NOT NULL, day TEXT NOT NULL,
                items TEXT NOT NULL DEFAULT '[]', older INTEGER NOT NULL DEFAULT 0,
                changes TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                UNIQUE(open_id, day)
            );
            CREATE TABLE IF NOT EXISTS briefings (
                id INTEGER PRIMARY KEY AUTOINCREMENT, open_id TEXT NOT NULL, day TEXT NOT NULL,
                slot TEXT NOT NULL, items TEXT NOT NULL DEFAULT '[]', more INTEGER NOT NULL DEFAULT 0,
                changes TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                UNIQUE(open_id, day, slot)
            );
            CREATE TABLE IF NOT EXISTS agent_continuations (
                id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, chat_type TEXT NOT NULL,
                open_id TEXT NOT NULL, project TEXT, messages TEXT NOT NULL, context TEXT NOT NULL,
                attempt INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_agent_continuations_created ON agent_continuations(created_at);
            CREATE TABLE IF NOT EXISTS agent_schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, open_id TEXT NOT NULL,
                project TEXT NOT NULL DEFAULT '', prompt TEXT NOT NULL, rule TEXT NOT NULL,
                next_run TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
                last_run TEXT NOT NULL DEFAULT '', runs INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE INDEX IF NOT EXISTS idx_agent_schedules_due ON agent_schedules(status, next_run);
            -- 个人记忆：本人要求记住的偏好、纠正和背景（memory.py）。project 为空表示跨项目。
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT, open_id TEXT NOT NULL, project TEXT NOT NULL DEFAULT '',
                type TEXT NOT NULL, content TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
                superseded_by INTEGER DEFAULT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                last_used_at TEXT NOT NULL DEFAULT '', use_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_memories_owner ON memories(open_id, status);
            CREATE TABLE IF NOT EXISTS conversation_summaries (
                chat_id TEXT PRIMARY KEY, summary TEXT NOT NULL, upto_id INTEGER NOT NULL,
                projects TEXT NOT NULL DEFAULT '[]', uses_files INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE INDEX IF NOT EXISTS idx_workspace_jobs_queue ON workspace_jobs(status, id);
            CREATE INDEX IF NOT EXISTS idx_workspace_jobs_parent ON workspace_jobs(parent_id);
            CREATE INDEX IF NOT EXISTS idx_todos_status_project     ON todos(status, project);
            CREATE INDEX IF NOT EXISTS idx_conversations_chat_id    ON conversations(chat_id);
            CREATE INDEX IF NOT EXISTS idx_processed_events_id      ON processed_events(event_id);
            CREATE INDEX IF NOT EXISTS idx_meetings_project_day     ON meetings(project, day);
            CREATE INDEX IF NOT EXISTS idx_meeting_items_owner      ON meeting_items(owner);
            CREATE INDEX IF NOT EXISTS idx_meeting_lines_source_seq ON meeting_lines(source_id, seq);
            CREATE INDEX IF NOT EXISTS idx_meeting_sources_hash     ON meeting_sources(channel, content_sha256);
            CREATE INDEX IF NOT EXISTS idx_meeting_sources_token    ON meeting_sources(minute_token);
            CREATE INDEX IF NOT EXISTS idx_meeting_sources_audio    ON meeting_sources(audio_sha256);
            CREATE INDEX IF NOT EXISTS idx_meeting_sources_meeting  ON meeting_sources(meeting_id);
            -- 温故知新：待审队列。AI 提出的台账变更在人确认前存在这里（docs/项目自动化/温故知新.md 第 4 节）。
            CREATE TABLE IF NOT EXISTS candidates (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                project      TEXT NOT NULL,
                origin       TEXT NOT NULL,
                origin_ref   TEXT NOT NULL DEFAULT '',
                op           TEXT NOT NULL,
                target_type  TEXT NOT NULL,
                target_id    INTEGER,
                payload      TEXT NOT NULL DEFAULT '{}',
                reason       TEXT NOT NULL DEFAULT '',
                fingerprint  TEXT NOT NULL,
                status       TEXT NOT NULL DEFAULT 'pending',
                requested_by TEXT NOT NULL DEFAULT '',
                batch        TEXT NOT NULL DEFAULT '',
                pushed_at    TEXT,
                reviewer     TEXT NOT NULL DEFAULT '',
                reviewed_at  TEXT,
                error        TEXT NOT NULL DEFAULT '',
                created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_candidates_fingerprint ON candidates(project, fingerprint, batch);
            -- 一人多项目：users.project 是当前（默认）项目，这里是另外加入的项目（权限规则见 access.projects_of）。
            CREATE TABLE IF NOT EXISTS user_projects (
                open_id    TEXT NOT NULL,
                project    TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (open_id, project)
            );
            CREATE INDEX IF NOT EXISTS idx_user_projects_project ON user_projects(project);
            CREATE INDEX IF NOT EXISTS idx_candidates_status ON candidates(project, status);
            CREATE INDEX IF NOT EXISTS idx_candidates_batch  ON candidates(batch);
            -- 温故知新第 2 阶段：资料登记。segments 是当前版本各章节/段落的 [指纹, 字数]，
            -- absorbed_segments 是上次吸收时的；指纹不在后者里的章节就是待吸收的新增或改动。
            CREATE TABLE IF NOT EXISTS source_items (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                project           TEXT NOT NULL,
                kind              TEXT NOT NULL,
                ref               TEXT NOT NULL,
                author            TEXT NOT NULL DEFAULT '',
                size              INTEGER NOT NULL DEFAULT 0,
                mtime             REAL NOT NULL DEFAULT 0,
                hash              TEXT NOT NULL DEFAULT '',
                segments          TEXT NOT NULL DEFAULT '[]',
                source_date       TEXT NOT NULL DEFAULT '',
                status            TEXT NOT NULL DEFAULT 'active',
                error             TEXT NOT NULL DEFAULT '',
                absorbed_hash     TEXT NOT NULL DEFAULT '',
                absorbed_segments TEXT NOT NULL DEFAULT '[]',
                absorbed_at       TEXT,
                extractor_version TEXT NOT NULL DEFAULT '',
                first_seen_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                changed_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                scanned_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (project, kind, ref)
            );
            CREATE INDEX IF NOT EXISTS idx_source_items_status ON source_items(project, status);
            CREATE TABLE IF NOT EXISTS source_scans (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                project       TEXT NOT NULL,
                started_at    TEXT NOT NULL,
                finished_at   TEXT NOT NULL,
                seen          INTEGER NOT NULL DEFAULT 0,
                added         INTEGER NOT NULL DEFAULT 0,
                changed       INTEGER NOT NULL DEFAULT 0,
                removed       INTEGER NOT NULL DEFAULT 0,
                changed_chars INTEGER NOT NULL DEFAULT 0,
                complete      INTEGER NOT NULL DEFAULT 1,
                note          TEXT NOT NULL DEFAULT '',
                triggered_by  TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_source_scans_project ON source_scans(project, started_at);
            -- 事情跟到底（tracking.py）：工作区里所有类型文件的登记（只有路径、大小、时间，没有内容）。
            -- seen_at 是这个版本第一次被看到的时间（北京时间），首次登记时已有的文件留空，按修改时间算。
            CREATE TABLE IF NOT EXISTS workspace_files (
                project TEXT NOT NULL,
                path    TEXT NOT NULL,
                size    INTEGER NOT NULL DEFAULT 0,
                mtime   REAL NOT NULL DEFAULT 0,
                seen_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (project, path)
            ) WITHOUT ROWID;
            -- 对上某件事的线索：一件事和一份文件（或一次发出的文件）只判断一次。verdict 见 tracking.py。
            CREATE TABLE IF NOT EXISTS clues (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                project      TEXT NOT NULL,
                target_type  TEXT NOT NULL,
                target_id    INTEGER NOT NULL,
                ref          TEXT NOT NULL,
                at           TEXT NOT NULL DEFAULT '',
                detail       TEXT NOT NULL DEFAULT '{}',
                verdict      TEXT NOT NULL DEFAULT '',
                candidate_id INTEGER,
                created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                UNIQUE (project, target_type, target_id, ref)
            );
            CREATE TABLE IF NOT EXISTS track_state (
                project    TEXT PRIMARY KEY,
                checked_at TEXT NOT NULL DEFAULT '',
                seconds    REAL NOT NULL DEFAULT 0,
                files      INTEGER NOT NULL DEFAULT 0,
                day        TEXT NOT NULL DEFAULT '',
                calls      INTEGER NOT NULL DEFAULT 0
            );
            -- 温故知新 2b：一次资料吸收（读资料提取变更）。先有确认卡（pending），点确认后排队（queued）再执行；
            -- calls / chars 计入当天（day，北京时间）的用量上限。时间列 UTC。
            CREATE TABLE IF NOT EXISTS absorb_runs (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                project           TEXT NOT NULL,
                status            TEXT NOT NULL DEFAULT 'pending',
                refs              TEXT NOT NULL DEFAULT '[]',
                planned_files     INTEGER NOT NULL DEFAULT 0,
                planned_chars     INTEGER NOT NULL DEFAULT 0,
                include_history   INTEGER NOT NULL DEFAULT 0,
                requested_by      TEXT NOT NULL DEFAULT '',
                decided_by        TEXT NOT NULL DEFAULT '',
                message_id        TEXT NOT NULL DEFAULT '',
                day               TEXT NOT NULL DEFAULT '',
                pushed_at         TEXT,
                decided_at        TEXT,
                started_at        TEXT,
                finished_at       TEXT,
                calls             INTEGER NOT NULL DEFAULT 0,
                chars             INTEGER NOT NULL DEFAULT 0,
                prompt_tokens     INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                files_done        INTEGER NOT NULL DEFAULT 0,
                deferred          INTEGER NOT NULL DEFAULT 0,
                proposed          INTEGER NOT NULL DEFAULT 0,
                confirmed         INTEGER NOT NULL DEFAULT 0,
                conflicts         INTEGER NOT NULL DEFAULT 0,
                dropped           INTEGER NOT NULL DEFAULT 0,
                error             TEXT NOT NULL DEFAULT '',
                look              TEXT NOT NULL DEFAULT '',
                created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_absorb_runs_project ON absorb_runs(project, status);
        """)
        # v1.38.0: 有人在对话里让看的那次（looking.py）：JSON，要不要回报、哪些早就看过；其他的为空
        if "look" not in {r["name"] for r in conn.execute("PRAGMA table_info(absorb_runs)")}:
            conn.execute("ALTER TABLE absorb_runs ADD COLUMN look TEXT NOT NULL DEFAULT ''")
        selection_columns = {r["name"] for r in conn.execute("PRAGMA table_info(workspace_selections)")}
        if "context" not in selection_columns:
            conn.execute("ALTER TABLE workspace_selections ADD COLUMN context TEXT NOT NULL DEFAULT '{}'")
        # v1.8.0: one effective workspace configuration per project (model access + exclusions).
        workspace_columns = {r["name"] for r in conn.execute("PRAGMA table_info(project_workspaces)")}
        if "model_read" not in workspace_columns:
            conn.execute("ALTER TABLE project_workspaces ADD COLUMN model_read INTEGER")
        if "excludes" not in workspace_columns:
            conn.execute("ALTER TABLE project_workspaces ADD COLUMN excludes TEXT NOT NULL DEFAULT '[]'")
        # 温故知新 2: who wrote the materials, and what is kept out of absorption.
        if "owner" not in workspace_columns:
            conn.execute("ALTER TABLE project_workspaces ADD COLUMN owner TEXT NOT NULL DEFAULT ''")
        if "absorb_skips" not in workspace_columns:
            conn.execute("ALTER TABLE project_workspaces ADD COLUMN absorb_skips TEXT NOT NULL DEFAULT '[]'")
        # v1.28.0: whether external AI clients may change the project's files (workspace.WRITE_MODES).
        if "write_mode" not in workspace_columns:
            conn.execute("ALTER TABLE project_workspaces ADD COLUMN write_mode TEXT NOT NULL DEFAULT 'off'")
        # v1.8.0: conversation history records which project data a reply used, and a short tool trace.
        conversation_columns = {r["name"] for r in conn.execute("PRAGMA table_info(conversations)")}
        for column, ddl in (("project", "TEXT NOT NULL DEFAULT ''"), ("uses_files", "INTEGER NOT NULL DEFAULT 0"),
                            ("trace", "TEXT NOT NULL DEFAULT ''"), ("session_id", "INTEGER DEFAULT NULL")):
            if column not in conversation_columns:
                conn.execute(f"ALTER TABLE conversations ADD COLUMN {column} {ddl}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_conversations_session ON conversations(session_id, id)")
        job_columns = {r["name"] for r in conn.execute("PRAGMA table_info(workspace_jobs)")}
        if "notified" not in job_columns:
            conn.execute("ALTER TABLE workspace_jobs ADD COLUMN notified INTEGER NOT NULL DEFAULT 0")
        # 迁移：会话是私聊还是群聊（旧行为空，下次收到消息时补上）
        if "chat_type" not in {row["name"] for row in conn.execute("PRAGMA table_info(user_chat_ids)")}:
            conn.execute("ALTER TABLE user_chat_ids ADD COLUMN chat_type TEXT NOT NULL DEFAULT ''")
        # upgrade: add dimension column if coming from old schema
        if "dimension" not in {r["name"] for r in conn.execute("PRAGMA table_info(facts)")}:
            conn.execute("ALTER TABLE facts ADD COLUMN dimension TEXT NOT NULL DEFAULT ''")
        project_columns = {r["name"] for r in conn.execute("PRAGMA table_info(projects)")}
        if "updated_at" not in project_columns:
            # SQLite rejects ADD COLUMN with an expression default, so add a constant one and backfill.
            conn.execute("ALTER TABLE projects ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''")
            conn.execute("UPDATE projects SET updated_at=created_at")
        if "aliases" not in project_columns:
            conn.execute("ALTER TABLE projects ADD COLUMN aliases TEXT NOT NULL DEFAULT ''")
        # v1.9.2: org tree = 单位 → 部门 → 人员; a person's 上级 (manager_id) may sit in another branch.
        org_columns = {r["name"] for r in conn.execute("PRAGMA table_info(org_units)")}
        if "manager_id" not in org_columns:
            conn.execute("ALTER TABLE org_units ADD COLUMN manager_id INTEGER DEFAULT NULL")
        conn.execute("UPDATE org_units SET type='company' WHERE type='client_org'")  # 客户单位并入「单位」
        # 温故知新 2b：条目被新资料印证（说法一致）的时间。印证只刷新它，不发卡、不改 updated_at。
        for table in ("facts", "todos"):
            if "last_verified_at" not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN last_verified_at TEXT NOT NULL DEFAULT ''")
        meeting_columns = {r["name"] for r in conn.execute("PRAGMA table_info(meetings)")}
        if "transcript_source_id" not in meeting_columns:
            conn.execute("ALTER TABLE meetings ADD COLUMN transcript_source_id INTEGER DEFAULT NULL")
        _init_coldstart(conn)
        _init_onboarding(conn)
        _init_bootstrap(conn)
        _migrate_legacy(conn)
        _migrate_dimension(conn)
        _seed_initial_project(conn)
        _migrate_project_names(conn)
        apply_migrations(conn)



# CREATE TABLE IF NOT EXISTS never changes an existing table, and ALTER TABLE ADD COLUMN cannot take an expression
# default, so an old database keeps some column definitions that differ from the CREATE TABLE above. These are known
# and harmless; check_schema reports any other difference as a problem.
KNOWN_SCHEMA_DRIFT = {
    ("conversations", "created_at"): "旧表允许为空；写入时都带时间",
    ("processed_events", "created_at"): "旧表按 UTC、允许为空；只用来去重，不读这个时间",
    ("projects", "updated_at"): "补列只能用常量默认值 ''；新建项目都显式写入时间",
}


def schema_of(conn) -> dict:
    """{table: {"columns": {name: (type, notnull, default, pk)}, "indexes": {(unique, (column, …))}}}."""
    out = {}
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
        columns = {r[1]: (r[2].upper(), r[3], r[4], r[5]) for r in conn.execute(f"PRAGMA table_info('{table}')")}
        indexes = {(r[2], tuple(c[2] for c in conn.execute(f"PRAGMA index_info('{r[1]}')")))
                   for r in conn.execute(f"PRAGMA index_list('{table}')")}
        out[table] = {"columns": columns, "indexes": indexes}
    return out


def schema_drift(conn, reference) -> tuple[list[str], list[str]]:
    """Compare a migrated database with a reference one. Returns (problems, notes).

    Problems: a table, column or index the reference has and `conn` lacks, or a column defined differently and not in
    KNOWN_SCHEMA_DRIFT. Notes: tables and columns only `conn` has (legacy), and the known drifts still present."""
    have, want = schema_of(conn), schema_of(reference)
    problems, notes = [], [f"旧表 {table}" for table in sorted(set(have) - set(want))]
    for table, spec in sorted(want.items()):
        if table not in have:
            problems.append(f"缺表 {table}")
            continue
        columns = have[table]["columns"]
        for name, definition in spec["columns"].items():
            if name not in columns:
                problems.append(f"缺列 {table}.{name}")
            elif columns[name] != definition:
                line = f"{table}.{name}: {columns[name]} ≠ {definition}"
                if (table, name) in KNOWN_SCHEMA_DRIFT:
                    notes.append("已知差异 " + line)
                else:
                    problems.append("定义不同 " + line)
        notes += [f"多余列 {table}.{name}" for name in sorted(set(columns) - set(spec["columns"]))]
        problems += [f"缺索引 {table} {index}" for index in sorted(spec["indexes"] - have[table]["indexes"], key=repr)]
    return problems, notes


def check_schema(conn) -> tuple[list[str], list[str]]:
    """Compare `conn` (init_db already run on it) with a fresh schema built in memory; see schema_drift."""
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.row_factory = sqlite3.Row
        init_db(reference)
        return schema_drift(conn, reference)

# ── 数据迁移：搬数据的改动，每项都有 up 和 down ─────────────────────────────
# 新建表、补列照旧写在 init_db 里；要搬数据或删数据的改动登记在 MIGRATIONS，init_db 按顺序执行没做过的，
# 记在 schema_migrations。回滚到旧版本前用 `python migrate.py down <名字>` 撤回（migrate.py）。

def _up_project_reports(conn):
    """洗盘和状态汇报是运行记录，从 facts（type=report / morning_status）移到 project_reports。"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS project_reports (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            project       TEXT    NOT NULL,
            kind          TEXT    NOT NULL,
            day           TEXT    NOT NULL DEFAULT '',
            trigger       TEXT    NOT NULL DEFAULT 'schedule',
            requested_by  TEXT    NOT NULL DEFAULT '',
            mode          TEXT    NOT NULL DEFAULT '',
            input         TEXT    NOT NULL DEFAULT '{}',
            summary       TEXT    NOT NULL DEFAULT '',
            body          TEXT    NOT NULL DEFAULT '',
            status        TEXT    NOT NULL DEFAULT 'ok',
            error         TEXT    NOT NULL DEFAULT '',
            usage         TEXT    NOT NULL DEFAULT '{}',
            created_at    TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_project_reports ON project_reports(project, kind, created_at)")
    conn.execute(
        "INSERT INTO project_reports(project, kind, day, trigger, input, body, status, created_at)"
        " SELECT project, CASE type WHEN 'report' THEN 'review' ELSE 'status' END, substr(created_at, 1, 10),"
        " 'legacy', json_object('legacy_fact_id', id), body, 'ok', created_at"
        " FROM facts WHERE type IN ('report', 'morning_status') ORDER BY id")
    conn.execute("DELETE FROM facts WHERE type IN ('report', 'morning_status')")


def _down_project_reports(conn):
    """撤回：报告放回 facts（迁来的保留原编号），删掉 project_reports。新版写的报告也放回去，旧版照样能看。"""
    rows = conn.execute("SELECT * FROM project_reports WHERE status='ok' ORDER BY id").fetchall()
    for row in rows:
        fact_type = "report" if row["kind"] == "review" else "morning_status"
        title = ("AI数据洗盘 " if fact_type == "report" else "AI早报状态 ") + row["day"]
        legacy_id = _json.loads(row["input"] or "{}").get("legacy_fact_id")
        conn.execute(
            "INSERT INTO facts(id,type,dimension,title,body,status,project,source,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (legacy_id, fact_type, "system", title, row["body"], "active", row["project"], "ai",
             row["created_at"], row["created_at"]))
    conn.execute("DROP TABLE project_reports")


_LEGACY_IDLE_HOURS = 12  # 迁移时不读设置（init_db 的事务里），按默认值把旧消息分成进行中或已结束


def _up_chat_sessions(conn):
    """会话存档：消息按会话（chat_sessions）归档，窗口摘要按（会话, 项目）存（session_summaries）。

    旧消息每个聊天归成一个会话：最后一条在 12 小时内的仍在进行，否则记为已结束（legacy），之后补摘要。
    旧的整聊天摘要（conversation_summaries）只涉及一个项目或没有项目时搬进对应的项目通道，混了多个项目的
    记为 '*'，不再带入。conversation_summaries 留着不动，撤回时清空。"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_sessions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id     TEXT    NOT NULL,
            started_at  TEXT    NOT NULL DEFAULT (datetime('now')),   -- UTC，同 conversations.created_at
            last_at     TEXT    NOT NULL DEFAULT (datetime('now')),
            ended_at    TEXT    NOT NULL DEFAULT '',
            end_reason  TEXT    NOT NULL DEFAULT '',                  -- idle | clear | rebind | legacy
            status      TEXT    NOT NULL DEFAULT 'open',              -- open | ended | summarized | failed
            title       TEXT    NOT NULL DEFAULT '',
            summary     TEXT    NOT NULL DEFAULT '',
            projects    TEXT    NOT NULL DEFAULT '[]',
            uses_files  INTEGER NOT NULL DEFAULT 0,
            attempts    INTEGER NOT NULL DEFAULT 0
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_sessions_chat ON chat_sessions(chat_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_sessions_status ON chat_sessions(status, id)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS session_summaries (
            session_id  INTEGER NOT NULL,
            lane        TEXT    NOT NULL DEFAULT '',                  -- 项目名；'' = 不属于任何项目
            summary     TEXT    NOT NULL,
            upto_id     INTEGER NOT NULL,
            projects    TEXT    NOT NULL DEFAULT '[]',
            uses_files  INTEGER NOT NULL DEFAULT 0,
            updated_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            PRIMARY KEY (session_id, lane)
        )""")
    legacy = conn.execute(
        "SELECT chat_id, MIN(COALESCE(created_at, '')) AS first, MAX(COALESCE(created_at, '')) AS last,"
        " MAX(COALESCE(created_at, '')) > datetime('now', ?) AS fresh"
        " FROM conversations WHERE session_id IS NULL GROUP BY chat_id",
        (f"-{_LEGACY_IDLE_HOURS} hours",)).fetchall()
    for row in legacy:
        first, last = row["first"] or "", row["last"] or ""
        session_id = conn.execute(
            "INSERT INTO chat_sessions(chat_id, started_at, last_at, ended_at, end_reason, status)"
            " VALUES(?, COALESCE(NULLIF(?, ''), datetime('now')), COALESCE(NULLIF(?, ''), datetime('now')), ?, ?, ?)",
            (row["chat_id"], first, last, "" if row["fresh"] else last, "" if row["fresh"] else "legacy",
             "open" if row["fresh"] else "ended")).lastrowid
        conn.execute("UPDATE conversations SET session_id=? WHERE chat_id=? AND session_id IS NULL",
                     (session_id, row["chat_id"]))
        saved = conn.execute("SELECT * FROM conversation_summaries WHERE chat_id=?", (row["chat_id"],)).fetchone()
        if saved:
            projects = _json.loads(saved["projects"] or "[]")
            lane = projects[0] if len(projects) == 1 else ("" if not projects else "*")
            conn.execute("INSERT OR REPLACE INTO session_summaries(session_id, lane, summary, upto_id, projects,"
                         " uses_files) VALUES(?,?,?,?,?,?)",
                         (session_id, lane, saved["summary"], saved["upto_id"], saved["projects"],
                          saved["uses_files"]))


def _down_chat_sessions(conn):
    """撤回：旧版 /clear 是删除，所以用 /clear（和群换绑）结束的会话，消息照旧版语义删掉；其余消息留着、
    去掉会话编号。整聊天摘要清空（旧版会按需重新整理），删掉两张新表。"""
    conn.execute("DELETE FROM conversations WHERE session_id IN"
                 " (SELECT id FROM chat_sessions WHERE end_reason IN ('clear', 'rebind'))")
    conn.execute("UPDATE conversations SET session_id=NULL")
    conn.execute("DELETE FROM conversation_summaries")
    conn.execute("DROP TABLE IF EXISTS session_summaries")
    conn.execute("DROP TABLE IF EXISTS chat_sessions")


_BACKGROUND_KEY = "background"   # project_profile 的「项目背景」栏
_BACKGROUND_SOURCE = "assumptions"


def _up_project_background(conn):
    """项目范围的预设并入项目档案「项目背景」：每条一行「标题：正文」（推测的加「（推测）」），
    原预设停用；迁了哪些编号记在档案修改记录的 source_ref 里，撤回时据此恢复。"""
    rows = conn.execute("SELECT id, scope_ref, title, body, confidence FROM assumptions"
                        " WHERE active=1 AND scope='project' AND scope_ref<>'' ORDER BY scope_ref, id").fetchall()
    by_project: dict[str, list] = {}
    for row in rows:
        by_project.setdefault(row["scope_ref"], []).append(row)
    for project, items in by_project.items():
        current = conn.execute("SELECT value FROM project_profiles WHERE project=? AND key=?",
                               (project, _BACKGROUND_KEY)).fetchone()
        lines = _json.loads(current["value"]) if current else []
        for row in items:
            body = " ".join(str(row["body"] or "").split())
            title = " ".join(str(row["title"] or "").split())
            line = title if not body or body == title else f"{title}：{body}"
            lines.append(("（推测）" if row["confidence"] == "assumed" else "") + line)
        ids = ",".join(str(row["id"]) for row in items)
        set_profile_value(project, _BACKGROUND_KEY, list(dict.fromkeys(lines)), source=_BACKGROUND_SOURCE,
                          source_ref=ids, conn=conn)
        conn.execute(f"UPDATE assumptions SET active=0 WHERE id IN ({ids})")


def _down_project_background(conn):
    """撤回：恢复迁走的预设；「项目背景」里迁入后没人改过的，整栏删掉（改过的留着，旧版不读这一栏）。"""
    for row in conn.execute("SELECT project, source_ref FROM project_profile_changes WHERE key=? AND source=?",
                            (_BACKGROUND_KEY, _BACKGROUND_SOURCE)).fetchall():
        ids = [int(i) for i in row["source_ref"].split(",") if i.strip().isdigit()]
        if ids:
            conn.execute(f"UPDATE assumptions SET active=1 WHERE id IN ({','.join('?' * len(ids))})", ids)
        conn.execute("DELETE FROM project_profiles WHERE project=? AND key=? AND source=?",
                     (row["project"], _BACKGROUND_KEY, _BACKGROUND_SOURCE))


def _up_outbox(conn):
    """发件箱：每条主动推送先记一条（收件人、类别、项目、内容），再由各渠道发送；失败的按退避重试，
    网页端按它列通知和已读。"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS outbox (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            open_id     TEXT    NOT NULL,
            kind        TEXT    NOT NULL DEFAULT '',                  -- 推送类别，见 notify.KINDS
            project     TEXT    NOT NULL DEFAULT '',
            content     TEXT    NOT NULL,                             -- JSON：{"text": ...} 或 {"card": ...}
            preview     TEXT    NOT NULL DEFAULT '',                  -- 纯文本摘要，网页通知列表用
            channel     TEXT    NOT NULL DEFAULT 'feishu',
            status      TEXT    NOT NULL DEFAULT 'queued',            -- queued | sent | retry | failed
            attempts    INTEGER NOT NULL DEFAULT 0,
            next_at     TEXT    NOT NULL DEFAULT '',
            error       TEXT    NOT NULL DEFAULT '',
            ref         TEXT    NOT NULL DEFAULT '',                  -- 渠道返回的消息编号
            created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            sent_at     TEXT    NOT NULL DEFAULT '',
            read_at     TEXT    NOT NULL DEFAULT ''
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_outbox_user ON outbox(open_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_outbox_retry ON outbox(status, next_at)")


def _down_outbox(conn):
    """撤回：旧版直接发、不记发件箱，删表即可（没发出去的也不再重试）。"""
    conn.execute("DROP TABLE IF EXISTS outbox")


def _up_user_identities(conn):
    """中性账号：人的编号（users.open_id 列，名字是历史原因）和登录方式分开。

    user_identities：登录方式 → 编号。provider=feishu 时 subject 是飞书 open_id，password 时是登录名（小写），
    secret 是口令哈希。老账号的编号就是当初的飞书 open_id，不另建记录（没有绑定记录的非 u_ 编号即本人飞书 open_id）。
    account_invites：设置口令的一次性链接（只存哈希）。"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_identities (
            provider    TEXT NOT NULL,
            subject     TEXT NOT NULL,
            open_id     TEXT NOT NULL,                                -- 账号编号（users.open_id）
            secret      TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            updated_at  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            PRIMARY KEY (provider, subject)
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_identities_user ON user_identities(open_id, provider)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS account_invites (
            token_hash  TEXT PRIMARY KEY,
            open_id     TEXT NOT NULL,
            created_by  TEXT NOT NULL DEFAULT '',
            expires_at  TEXT NOT NULL,
            used_at     TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )""")


def _down_user_identities(conn):
    """撤回：删两张表。新建的 u_ 账号留在 users 里，旧版没有它们的登录方式，只能在后台停用；
    绑定了飞书的 u_ 账号撤回后，本人再从飞书来会被当成新用户。"""
    conn.execute("DROP TABLE IF EXISTS account_invites")
    conn.execute("DROP TABLE IF EXISTS user_identities")


def _columns(conn, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _up_meeting_intake(conn):
    """会议投递：送达方式和生成工具分开，分拣和 AI 建议记进度。

    meeting_sources.transport：怎么送来的（api、feishu_dm、mcp、web）；channel 从此只表示哪个工具生成。
    旧数据飞书私聊固定记成 manual，所以 manual 回填为 feishu_dm，其余为 api。
    meetings.sorting_notified_at：待分拣卡发出的时间，启动时据此补跑没发出卡的分拣。
    meetings.suggested_at：会议已经跑过 AI 建议的时间。旧会议都回填，上线后不补跑历史会议。
    加列前先看有没有，撤回后再执行也不会重复加。"""
    if "transport" not in _columns(conn, "meeting_sources"):
        conn.execute("ALTER TABLE meeting_sources ADD COLUMN transport TEXT NOT NULL DEFAULT ''")
    conn.execute("UPDATE meeting_sources SET transport=CASE WHEN channel='manual' THEN 'feishu_dm' ELSE 'api' END"
                 " WHERE transport=''")
    existing = _columns(conn, "meetings")
    for column in ("sorting_notified_at", "suggested_at"):
        if column not in existing:
            conn.execute(f"ALTER TABLE meetings ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE meetings SET sorting_notified_at=? WHERE sorting_notified_at=''", (stamp,))
    conn.execute("UPDATE meetings SET suggested_at=? WHERE suggested_at=''", (stamp,))


def _down_meeting_intake(conn):
    """撤回：三列留着（旧版不读它们，SQLite 旧版本删不了列），清空后重做迁移时按旧数据重新回填。"""
    conn.execute("UPDATE meeting_sources SET transport=''")
    conn.execute("UPDATE meetings SET sorting_notified_at='', suggested_at=''")


def _up_user_keys(conn):
    """个人密钥（user_keys.py）：按用途授权的长期密钥，只存 SHA-256 哈希和显示用的前缀。

    scopes 是逗号分隔的用途名；channel 是投递时登记的生成工具；source=issued（网页生成）或 config（从
    INGEST_KEYS 导入，启动时同步）。expires_at 为空表示不过期；重新生成后旧密钥写 expires_at 和 replaced_by。
    建表前先看有没有，撤回后再执行不会出错；配置导入的密钥启动时会重新导入。"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_keys (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            owner           TEXT NOT NULL,                       -- 账号编号（users.open_id）
            key_hash        TEXT NOT NULL UNIQUE,
            prefix          TEXT NOT NULL DEFAULT '',
            label           TEXT NOT NULL DEFAULT '',
            scopes          TEXT NOT NULL DEFAULT '',
            channel         TEXT NOT NULL DEFAULT '',
            source          TEXT NOT NULL DEFAULT 'issued',
            created_by      TEXT NOT NULL DEFAULT '',
            created_at      TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            expires_at      TEXT NOT NULL DEFAULT '',
            last_used_at    TEXT NOT NULL DEFAULT '',
            last_used_scope TEXT NOT NULL DEFAULT '',
            last_used_from  TEXT NOT NULL DEFAULT '',
            use_count       INTEGER NOT NULL DEFAULT 0,
            revoked_at      TEXT NOT NULL DEFAULT '',
            revoked_by      TEXT NOT NULL DEFAULT '',
            revoke_reason   TEXT NOT NULL DEFAULT '',
            replaced_by     INTEGER
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_keys_owner ON user_keys(owner)")


def _down_user_keys(conn):
    """撤回：删表。旧版只认 .env 的 INGEST_KEYS；网页生成的密钥随表删掉，豆包等工作流要换回配置里的密钥。"""
    conn.execute("DROP TABLE IF EXISTS user_keys")


def _up_chatlog_links(conn):
    """飞书群归入项目（chatlog_links.py，给 chatlog-mcp 按项目过滤聊天记录）。

    chatlog_groups：chatlog-mcp 每分钟上报的群目录（channel+chat_id 为主键）。owners 是在 chatlogger 里
    配置了这个群的人的飞书 open_id（JSON 数组）；local 只显示 chatlog-mcp 服务器上的白名单开关
    （on/off/空），不参与「随项目开放」的计算；ai_off 是本服务管理的群级单独关闭，上报时不动它。
    present 标记最近一次上报里有没有这个群，消失的群（false）先留着，等解除登记后再清。
    chatlog_links：群 ↔ 项目的登记，一个群可以属于多个项目。建表前先看有没有，撤回后再执行不会出错。"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chatlog_groups (
            channel        TEXT NOT NULL,
            chat_id        TEXT NOT NULL,
            name           TEXT NOT NULL DEFAULT '',
            status         TEXT NOT NULL DEFAULT 'normal',
            owners         TEXT NOT NULL DEFAULT '[]',
            last_ts        INTEGER,
            message_count  INTEGER NOT NULL DEFAULT 0,
            local          TEXT NOT NULL DEFAULT '',
            present        INTEGER NOT NULL DEFAULT 1,
            reported_at    TEXT NOT NULL DEFAULT '',
            ai_off         INTEGER NOT NULL DEFAULT 0,
            ai_off_by      TEXT NOT NULL DEFAULT '',
            ai_off_at      TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (channel, chat_id)
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chatlog_links (
            channel    TEXT NOT NULL,
            chat_id    TEXT NOT NULL,
            project    TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (channel, chat_id, project)
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chatlog_links_project ON chatlog_links(project)")


def _down_chatlog_links(conn):
    """撤回：删两张表。群目录下次上报会重建（报告过什么留什么），登记的群 ↔ 项目关系要重新登记。"""
    conn.execute("DROP TABLE IF EXISTS chatlog_links")
    conn.execute("DROP TABLE IF EXISTS chatlog_groups")


MIGRATIONS = (("project_reports", _up_project_reports, _down_project_reports),
              ("chat_sessions", _up_chat_sessions, _down_chat_sessions),
              ("project_background", _up_project_background, _down_project_background),
              ("outbox", _up_outbox, _down_outbox),
              ("user_identities", _up_user_identities, _down_user_identities),
              ("meeting_intake", _up_meeting_intake, _down_meeting_intake),
              ("user_keys", _up_user_keys, _down_user_keys),
              ("chatlog_links", _up_chatlog_links, _down_chatlog_links))


def _migration_table(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                 "name TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))")


def applied_migrations(conn=None) -> list[str]:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        _migration_table(conn)
        return [row[0] for row in conn.execute("SELECT name FROM schema_migrations ORDER BY rowid")]


def apply_migrations(conn) -> list[str]:
    """Run the migrations `conn` has not had yet, in order; returns their names."""
    done = set(applied_migrations(conn))
    ran = []
    for name, up, _ in MIGRATIONS:
        if name not in done:
            up(conn)
            conn.execute("INSERT INTO schema_migrations(name) VALUES(?)", (name,))
            ran.append(name)
    return ran


def revert_migration(name: str, conn=None) -> None:
    """Undo one migration and every later one (newest first), in one transaction."""
    names = [m[0] for m in MIGRATIONS]
    if name not in names:
        raise ValueError(f"没有名为 {name} 的迁移；可选：{'、'.join(names)}")
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn, conn:
        done = set(applied_migrations(conn))
        for later, _, down in reversed(MIGRATIONS[names.index(name):]):
            if later in done:
                down(conn)
                conn.execute("DELETE FROM schema_migrations WHERE name=?", (later,))


def _migrate_legacy(conn):
    """从 knowledge_blocks + risks 一次性迁移到 facts，幂等。"""
    if conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0] > 0:
        return
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    has_kb = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='knowledge_blocks'"
    ).fetchone()[0]
    has_risks = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='risks'"
    ).fetchone()[0]
    if has_kb:
        for r in conn.execute("SELECT * FROM knowledge_blocks").fetchall():
            cat = r["category"]
            if cat == "note":
                body = r["content"]
                fact_type = "knowledge"
                for prefix, t in _NOTE_PREFIX_TYPE.items():
                    if body.startswith(prefix):
                        fact_type = t
                        break
                source = "ai"
            else:
                fact_type = _CATEGORY_TYPE_MAP.get(cat, "knowledge")
                source = "seed"
            status = "active" if r["enabled"] else "archived"
            ts = r["updated_at"] or now
            conn.execute(
                "INSERT INTO facts(type,title,body,status,source,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (fact_type, r["title"], r["content"], status, source, ts, ts),
            )
    if has_risks:
        for r in conn.execute("SELECT * FROM risks").fetchall():
            status = {"closed": "resolved", "resolved": "resolved"}.get(r["status"], "active")
            conn.execute(
                "INSERT INTO facts(type,title,body,status,priority,owner,due_date,project,"
                "source,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    r["type"], r["title"], r["description"],
                    status, r["priority"] or "", r["owner"] or "",
                    r["due_date"] or "", r["project"] or "yadi",
                    "seed", r["created_at"] or now, r["updated_at"] or now,
                ),
            )


def _migrate_dimension(conn):
    """为已有 facts 补填 dimension 字段，幂等。"""
    for type_, dim in TYPE_TO_DIMENSION.items():
        conn.execute(
            "UPDATE facts SET dimension=? WHERE type=? AND (dimension IS NULL OR dimension='')",
            (dim, type_),
        )


def _migrate_project_names(conn):
    """统一台账和项目预设的雅迪项目名，幂等。"""
    conn.execute("UPDATE facts SET project='雅迪' WHERE project='yadi'")
    conn.execute("UPDATE todos SET project='雅迪' WHERE project='yadi'")
    conn.execute("UPDATE assumptions SET scope_ref='雅迪' WHERE scope='project' AND scope_ref='yadi'")


def _seed_initial_project(conn):
    """确保系统预置项目存在，幂等。

    「默认」是未绑定用户的保留名（access.UNBOUND_PROJECT），只占住名称，建成关闭状态、不存数据。
    """
    existing = {r[0] for r in conn.execute("SELECT name FROM projects").fetchall()}
    if "默认" not in existing:
        conn.execute(
            "INSERT INTO projects(name, description, created_by, active) VALUES(?,?,?,0)",
            ("默认", "未绑定用户的保留项目（已关闭）", "system"),
        )
    if "雅迪" not in existing:
        conn.execute(
            "INSERT INTO projects(name, description, created_by) VALUES(?,?,?)",
            ("雅迪", "雅迪自动驾驶量产项目", "system"),
        )



# ── 事件去重 ───────────────────────────────────────────────

def claim_event(event_id: str) -> bool:
    """Record a Feishu event id; False when it was already recorded (a redelivery)."""
    with closing(get_conn()) as conn, conn:
        return conn.execute(
            "INSERT OR IGNORE INTO processed_events(event_id) VALUES(?)", (event_id,)
        ).rowcount == 1


# 卡片按钮的点击记录（actions.py）：同一张卡片上同一个按钮（同样的参数和表单）连点、或处理中又点，
# 只处理一次。key 由 actions.click_key 算；时间是 time.time() 秒数。

def begin_card_click(key: str, message_id: str, now: float, *, repeat_seconds: float,
                     stale_seconds: float, keep_seconds: float = 3600) -> dict | None:
    """登记一次点击。上一次同样的点击还在处理（没超过 stale_seconds）或刚处理完（repeat_seconds 内）时
    返回那条记录（status、result），这次不再处理；否则记为 running 并返回 None。"""
    with closing(get_conn()) as conn, conn:
        conn.execute("DELETE FROM card_clicks WHERE updated_at<?", (now - keep_seconds,))
        row = conn.execute("SELECT * FROM card_clicks WHERE key=?", (key,)).fetchone()
        if row is not None:
            age = now - row["updated_at"]
            if (row["status"] == "running" and age < stale_seconds) or (row["status"] == "done"
                                                                        and age < repeat_seconds):
                item = dict(row)
                try:
                    item["result"] = _json.loads(item["result"]) if item["result"] else {}
                except ValueError:
                    item["result"] = {}
                return item
        conn.execute("INSERT OR REPLACE INTO card_clicks(key, message_id, status, result, updated_at)"
                     " VALUES(?,?, 'running', '', ?)", (key, message_id, now))
        return None


def finish_card_click(key: str, result: dict, now: float) -> None:
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE card_clicks SET status='done', result=?, updated_at=? WHERE key=?",
                     (_json.dumps(result, ensure_ascii=False, default=str), now, key))


def drop_card_click(key: str) -> None:
    """处理出错：去掉记录，允许重点。"""
    with closing(get_conn()) as conn, conn:
        conn.execute("DELETE FROM card_clicks WHERE key=?", (key,))


# ── 对话历史 ───────────────────────────────────────────────

# 会话（chat_sessions）：同一个聊天里连续的一段对话。消息写入时归到进行中的会话；空闲超过
# session_idle_hours，或 /clear、群换绑项目，会话结束。结束的会话存档，摘要由 sessions.py 在后台补。
# 时间都按 UTC 存（同 conversations.created_at）。

def _idle_modifier() -> str:
    return f"-{float(SESSION_IDLE.get())} hours"


def _open_session(conn, chat_id: str):
    return conn.execute(
        "SELECT id, last_at, last_at > datetime('now', ?) AS fresh FROM chat_sessions"
        " WHERE chat_id=? AND status='open' ORDER BY id DESC LIMIT 1", (_idle_modifier(), chat_id)).fetchone()


def _end_session(conn, session_id: int, reason: str, *, at: str | None = None) -> None:
    conn.execute("UPDATE chat_sessions SET status='ended', end_reason=?, ended_at=COALESCE(?, datetime('now'))"
                 " WHERE id=? AND status='open'", (reason, at, session_id))


def _session_for_write(conn, chat_id: str) -> int:
    row = _open_session(conn, chat_id)
    if row and row["fresh"]:
        conn.execute("UPDATE chat_sessions SET last_at=datetime('now') WHERE id=?", (row["id"],))
        return row["id"]
    if row:
        _end_session(conn, row["id"], "idle", at=row["last_at"])
    return conn.execute("INSERT INTO chat_sessions(chat_id) VALUES(?)", (chat_id,)).lastrowid


def current_session(chat_id: str) -> int | None:
    """进行中且没有空闲超时的会话；没有时返回 None（下一条消息会开新会话）。"""
    with get_conn() as conn:
        row = _open_session(conn, chat_id)
    return row["id"] if row and row["fresh"] else None


def add_message(chat_id: str, role: str, content: str, *, project: str = "",
                uses_files: bool = False, trace: str = "", after_id: int | None = None) -> int | None:
    """Append a message to the chat's current session (starting one when needed). With `after_id`, write into
    that message's session and only while the session is still open, so a reply that arrives after /clear
    does not land in the next session."""
    with transaction(write=True) as conn:
        if after_id is not None:
            row = conn.execute(
                "SELECT c.session_id FROM conversations c JOIN chat_sessions s ON s.id=c.session_id"
                " WHERE c.id=? AND c.chat_id=? AND s.status='open'", (after_id, chat_id)).fetchone()
            if not row:
                return None
            session_id = row["session_id"]
            conn.execute("UPDATE chat_sessions SET last_at=datetime('now') WHERE id=?", (session_id,))
        else:
            session_id = _session_for_write(conn, chat_id)
        cur = conn.execute(
            # created_at in UTC: the deployed table defaults to CURRENT_TIMESTAMP; agent._sent_at reads UTC.
            "INSERT INTO conversations(chat_id, role, content, project, uses_files, trace, session_id, created_at)"
            " VALUES(?,?,?,?,?,?,?,datetime('now'))",
            (chat_id, role, content, project or "", int(bool(uses_files)), trace or "", session_id),
        )
        return cur.lastrowid


_ROW = "id, session_id, role, content, project, uses_files, trace, created_at"


def session_rows(session_id: int, *, limit: int | None = None) -> list[dict]:
    """一个会话的消息，按时间顺序；limit 取最后几条。"""
    with get_conn() as conn:
        rows = conn.execute(f"SELECT {_ROW} FROM conversations WHERE session_id=? ORDER BY id DESC LIMIT ?",
                            (session_id, -1 if limit is None else limit)).fetchall()
    return [dict(r) for r in reversed(rows)]


def get_history_rows(chat_id: str, limit: int) -> list[dict]:
    """聊天当前会话的最后 `limit` 条消息；没有进行中的会话时为空。"""
    session = current_session(chat_id)
    return session_rows(session, limit=limit) if session else []


def get_session(session_id: int, chat_id: str | None = None) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT s.*, (SELECT COUNT(*) FROM conversations c WHERE c.session_id=s.id) AS messages,"
            " s.status='open' AND s.last_at > datetime('now', ?) AS active"
            " FROM chat_sessions s WHERE s.id=? AND (? IS NULL OR s.chat_id=?)",
            (_idle_modifier(), session_id, chat_id, chat_id)).fetchone()
    return dict(row) if row else None


def list_sessions(chat_id: str, *, limit: int = 10, date_from: str = "", date_to: str = "",
                  ids: list[int] | None = None) -> list[dict]:
    """聊天的会话，新的在前；date_from / date_to 按开始时间（UTC 日期）过滤，ids 只取这些会话。"""
    where, args = ["s.chat_id=?"], [_idle_modifier(), chat_id]
    if date_from:
        where.append("s.last_at >= ?")
        args.append(date_from)
    if date_to:
        where.append("s.started_at < date(?, '+1 day')")
        args.append(date_to)
    if ids is not None:
        where.append(f"s.id IN ({','.join('?' * len(ids)) or 'NULL'})")
        args += ids
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT s.*, (SELECT COUNT(*) FROM conversations c WHERE c.session_id=s.id) AS messages,"
            " (SELECT content FROM conversations c WHERE c.session_id=s.id AND c.role='user' ORDER BY c.id LIMIT 1)"
            " AS opening, s.status='open' AND s.last_at > datetime('now', ?) AS active"
            f" FROM chat_sessions s WHERE {' AND '.join(where)} ORDER BY s.id DESC LIMIT ?",
            (*args, limit)).fetchall()
    return [dict(r) for r in rows]


def previous_session(chat_id: str, before_id: int) -> dict | None:
    """当前会话之前的那一次会话。"""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM chat_sessions WHERE chat_id=? AND id<? ORDER BY id DESC LIMIT 1",
                           (chat_id, before_id)).fetchone()
    return dict(row) if row else None


def search_messages(chat_id: str, words: list[str], *, date_from: str = "", date_to: str = "",
                    limit: int = 200) -> list[dict]:
    """聊天里同时含全部关键词的消息（不分大小写的子串匹配），新的在前。"""
    where, args = ["chat_id=?", "session_id IS NOT NULL"], [chat_id]
    for word in words:
        where.append("instr(lower(content), lower(?)) > 0")
        args.append(word)
    if date_from:
        where.append("created_at >= ?")
        args.append(date_from)
    if date_to:
        where.append("created_at < date(?, '+1 day')")
        args.append(date_to)
    with get_conn() as conn:
        rows = conn.execute(f"SELECT {_ROW} FROM conversations WHERE {' AND '.join(where)}"
                            " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
    return [dict(r) for r in rows]


def search_session_summaries(chat_id: str, words: list[str]) -> list[int]:
    where, args = ["chat_id=?"], [chat_id]
    for word in words:
        where.append("instr(lower(title || ' ' || summary), lower(?)) > 0")
        args.append(word)
    with get_conn() as conn:
        return [r[0] for r in conn.execute(
            f"SELECT id FROM chat_sessions WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT 50", args)]


def end_session(chat_id: str, reason: str = "clear") -> int | None:
    """结束聊天的当前会话（/clear、群换绑项目），并清掉跟它走的临时状态：文件选择、后台文件任务、
    未领取的“继续查”。消息留在存档里（/history），真正删除用 delete_sessions。返回结束的会话编号。"""
    with transaction(write=True) as conn:
        row = _open_session(conn, chat_id)
        if row:
            _end_session(conn, row["id"], reason if row["fresh"] else "idle", at=None if row["fresh"] else row["last_at"])
        _drop_chat_state(conn, chat_id)
    return row["id"] if row else None


def _drop_chat_state(conn, chat_id: str) -> None:
    conn.execute("DELETE FROM workspace_selections WHERE chat_id=?", (chat_id,))
    conn.execute("DELETE FROM workspace_jobs WHERE chat_id=?", (chat_id,))
    conn.execute("UPDATE agent_continuations SET status='expired', messages='[]', context='{}'"
                 " WHERE chat_id=? AND status IN ('pending','running')", (chat_id,))


def delete_sessions(chat_id: str, session_ids: list[int] | None = None, *, conn=None) -> int:
    """删除会话和其中的消息、窗口摘要；session_ids=None 删除这个聊天的全部会话。删到进行中的会话时，
    同 /clear 一样清掉临时状态。返回删除的会话数。"""
    with nullcontext(conn) if conn is not None else transaction(write=True) as conn:
        if session_ids is None:
            ids = [r[0] for r in conn.execute("SELECT id FROM chat_sessions WHERE chat_id=?", (chat_id,))]
        else:
            ids = [r[0] for r in conn.execute(
                f"SELECT id FROM chat_sessions WHERE chat_id=? AND id IN ({','.join('?' * len(session_ids)) or 'NULL'})",
                (chat_id, *session_ids))]
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        had_open = conn.execute(f"SELECT 1 FROM chat_sessions WHERE id IN ({marks}) AND status='open'", ids).fetchone()
        conn.execute(f"DELETE FROM conversations WHERE session_id IN ({marks})", ids)
        conn.execute(f"DELETE FROM session_summaries WHERE session_id IN ({marks})", ids)
        conn.execute(f"DELETE FROM chat_sessions WHERE id IN ({marks})", ids)
        if session_ids is None:
            conn.execute("DELETE FROM conversations WHERE chat_id=?", (chat_id,))  # 迁移前遗留、没有会话编号的
        if had_open:
            _drop_chat_state(conn, chat_id)
        return len(ids)


def end_idle_sessions() -> int:
    """把空闲超时还标着进行中的会话记为结束（结束时间取最后一条消息的时间），好让后台补摘要。"""
    with transaction(write=True) as conn:
        return conn.execute(
            "UPDATE chat_sessions SET status='ended', end_reason='idle', ended_at=last_at"
            " WHERE status='open' AND last_at <= datetime('now', ?)", (_idle_modifier(),)).rowcount


def sessions_to_summarize(limit: int = 5) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM chat_sessions WHERE status='ended' AND attempts < 3"
                            " ORDER BY id LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def save_session_summary(session_id: int, *, title: str, summary: str, projects: list[str],
                         uses_files: bool) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE chat_sessions SET status='summarized', title=?, summary=?, projects=?, uses_files=?"
                     " WHERE id=? AND status='ended'",
                     (title, summary, _json.dumps(sorted(set(projects)), ensure_ascii=False), int(uses_files),
                      session_id))


def summary_failed(session_id: int) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE chat_sessions SET attempts=attempts+1,"
                     " status=CASE WHEN attempts+1 >= 3 THEN 'failed' ELSE status END"
                     " WHERE id=? AND status='ended'", (session_id,))


def get_window_summary(session_id: int, lane: str) -> dict | None:
    """会话内某个项目通道（lane，'' = 不属于项目）滑出历史窗口的那部分对话的摘要。"""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM session_summaries WHERE session_id=? AND lane=?",
                           (session_id, lane)).fetchone()
    return dict(row) if row else None


def save_window_summary(session_id: int, lane: str, summary: str, upto_id: int, projects: list[str],
                        uses_files: bool, expected_upto: int | None) -> bool:
    """Compare-and-swap on the summarized range; a session that ended in between (/clear) wins."""
    with transaction(write=True) as conn:
        if not conn.execute("SELECT 1 FROM conversations c JOIN chat_sessions s ON s.id=c.session_id"
                            " WHERE c.id=? AND s.id=? AND s.status='open'", (upto_id, session_id)).fetchone():
            return False
        current = conn.execute("SELECT upto_id FROM session_summaries WHERE session_id=? AND lane=?",
                               (session_id, lane)).fetchone()
        if (current["upto_id"] if current else None) != expected_upto:
            return False
        conn.execute(
            "INSERT INTO session_summaries(session_id, lane, summary, upto_id, projects, uses_files)"
            " VALUES(?,?,?,?,?,?) ON CONFLICT(session_id, lane) DO UPDATE SET summary=excluded.summary,"
            " upto_id=excluded.upto_id, projects=excluded.projects, uses_files=excluded.uses_files,"
            " updated_at=datetime('now','localtime')",
            (session_id, lane, summary, upto_id, _json.dumps(sorted(set(projects)), ensure_ascii=False),
             int(uses_files)))
        return True


# ── 个人记忆（memories）──────────────────────────────────────────

def list_memories(open_id: str, *, projects: list[str] | None = None, types: tuple[str, ...] | None = None,
                  status: str = "active") -> list[dict]:
    """本人的记忆，最近用过、最近改过的在前。projects 给出时只取跨项目的和这些项目的。"""
    where, args = ["open_id=?", "status=?"], [open_id, status]
    if projects is not None:
        where.append(f"project IN ({','.join('?' * (len(projects) + 1))})")
        args += ["", *projects]
    if types:
        where.append(f"type IN ({','.join('?' * len(types))})")
        args += list(types)
    with get_conn() as conn:
        rows = conn.execute(f"SELECT * FROM memories WHERE {' AND '.join(where)}"
                            " ORDER BY max(last_used_at, updated_at) DESC, id DESC", args).fetchall()
    return [dict(r) for r in rows]


def get_memory(memory_id: int, open_id: str, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM memories WHERE id=? AND open_id=?", (memory_id, open_id)).fetchone()
    return dict(row) if row else None


def add_memory(open_id: str, *, project: str, type_: str, content: str, reason: str, source: str,
               conn) -> int:
    return conn.execute("INSERT INTO memories(open_id, project, type, content, reason, source) VALUES(?,?,?,?,?,?)",
                        (open_id, project, type_, content, reason, source)).lastrowid


def retire_memories(open_id: str, ids: list[int] | None, status: str, *, superseded_by: int | None = None,
                    conn) -> int:
    """把记忆标为 deleted 或 superseded（不物理删除）；ids=None 表示本人全部在用的记忆。"""
    where, args = ["open_id=?", "status='active'"], [open_id]
    if ids is not None:
        where.append(f"id IN ({','.join('?' * len(ids)) or 'NULL'})")
        args += ids
    return conn.execute(f"UPDATE memories SET status=?, superseded_by=?, updated_at=datetime('now','localtime')"
                        f" WHERE {' AND '.join(where)}", (status, superseded_by, *args)).rowcount


def touch_memories(ids: list[int]) -> None:
    if not ids:
        return
    with get_conn() as conn:
        conn.execute(f"UPDATE memories SET last_used_at=datetime('now','localtime'), use_count=use_count+1"
                     f" WHERE id IN ({','.join('?' * len(ids))})", ids)


def save_agent_continuation(*, id: str, chat_id: str, chat_type: str, open_id: str, project: str | None,
                            messages: list, context: dict, attempt: int, after_id: int | None) -> bool:
    with closing(get_conn()) as conn, conn:
        result = conn.execute(
            "INSERT INTO agent_continuations(id,chat_id,chat_type,open_id,project,messages,context,attempt)"
            " SELECT ?,?,?,?,?,?,?,? WHERE ? IS NULL OR EXISTS"
            " (SELECT 1 FROM conversations c JOIN chat_sessions s ON s.id=c.session_id"
            "  WHERE c.id=? AND c.chat_id=? AND s.status='open')",
            (id, chat_id, chat_type, open_id, project, _json.dumps(messages, ensure_ascii=False),
             _json.dumps(context, ensure_ascii=False), attempt, after_id, after_id, chat_id),
        )
        return bool(result.rowcount)


def decide_agent_continuation(id: str, open_id: str, chat_id: str, *, status: str) -> tuple[str, dict | None]:
    """Claim a pending card once. Load the saved JSON only for the winning resume."""
    with closing(get_conn()) as conn, conn:
        changed = conn.execute(
            "UPDATE agent_continuations SET status=?,"
            " messages=CASE WHEN ?='running' THEN messages ELSE '[]' END,"
            " context=CASE WHEN ?='running' THEN context ELSE '{}' END"
            " WHERE id=? AND open_id=? AND (?='' OR chat_id=?) AND status='pending'"
            " AND created_at > datetime('now', ?)",
            (status, status, status, id, open_id, chat_id, chat_id, _CONTINUATION_TTL),
        )
        if changed.rowcount:
            row = conn.execute("SELECT * FROM agent_continuations WHERE id=?", (id,)).fetchone() if status == "running" else None
            return status, dict(row) if row else None
        row = conn.execute(
            "SELECT open_id, chat_id, status, created_at <= datetime('now', ?) AS too_old"
            " FROM agent_continuations WHERE id=?", (_CONTINUATION_TTL, id),
        ).fetchone()
        if row and (row["open_id"] != open_id or (chat_id and row["chat_id"] != chat_id)):
            return "forbidden", None
        if not row or row["status"] == "expired" or (row["status"] == "pending" and row["too_old"]):
            conn.execute("UPDATE agent_continuations SET status='expired', messages='[]', context='{}'"
                         " WHERE id=? AND status='pending'", (id,))
            return "expired", None
        return "handled", None


def finish_agent_continuation(id: str):
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE agent_continuations SET status='done', messages='[]', context='{}'"
                     " WHERE id=? AND status='running'", (id,))


def agent_continuation_running(id: str) -> bool:
    with closing(get_conn()) as conn:
        return conn.execute("SELECT 1 FROM agent_continuations WHERE id=? AND status='running'", (id,)).fetchone() is not None


def prune_agent_continuations():
    with closing(get_conn()) as conn, conn:
        conn.execute("DELETE FROM agent_continuations WHERE created_at <= datetime('now', ?)", (_CONTINUATION_TTL,))


# ── Agent 审计轨迹 ─────────────────────────────────────────────

def add_agent_trace(**fields):
    columns = ("turn_id", "chat_id", "open_id", "project", "depth", "round", "tool", "call_id",
               "args", "status", "result_chars", "duration_ms", "prompt_tokens", "note")
    values = [fields.get(c, 0 if c in ("depth", "round", "result_chars", "duration_ms", "prompt_tokens") else "")
              for c in columns]
    with get_conn() as conn:
        conn.execute(f"INSERT INTO agent_traces({','.join(columns)}) VALUES({','.join('?' * len(columns))})", values)


def add_op_log(*, op: str, via: str, actor: str, project: str, target: str, args: str, conn=None):
    """操作层（ops.py）每次写入的记录：谁、从哪个入口、对哪一条做了什么。"""
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        conn.execute("INSERT INTO op_log(op, via, actor, project, target, args) VALUES(?,?,?,?,?,?)",
                     (op, via, actor, project or "", target or "", args or ""))


def list_op_log(project: str | None = None, limit: int = 100) -> list[dict]:
    with closing(get_conn()) as conn:
        where, params = ("WHERE project=?", [project]) if project else ("", [])
        return [dict(r) for r in conn.execute(f"SELECT * FROM op_log {where} ORDER BY id DESC LIMIT ?",
                                              (*params, limit)).fetchall()]


def get_agent_traces(turn_id: str) -> list[dict]:
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM agent_traces WHERE turn_id=? ORDER BY id", (turn_id,)).fetchall()]


def recent_agent_turns(limit: int = 5, open_id: str | None = None, *, chat_id: str | None = None) -> list[dict]:
    clauses, params = ["tool='__turn__'"], []
    if open_id:
        clauses.append("open_id=?")
        params.append(open_id)
    if chat_id is not None:
        clauses.append("chat_id=?")
        params.append(chat_id)
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            f"SELECT * FROM agent_traces WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?",
            (*params, limit)).fetchall()]


def prune_agent_traces(days: int = 30):
    with get_conn() as conn:
        conn.execute("DELETE FROM agent_traces WHERE created_at < datetime('now','localtime', ?)", (f"-{days} days",))


def ledger_counts() -> dict:
    with closing(get_conn()) as conn:
        return dict(conn.execute("SELECT (SELECT COUNT(*) FROM todos) AS todos, (SELECT COUNT(*) FROM facts) AS facts").fetchone())


def record_user_chat(open_id: str, chat_id: str, chat_type: str = ""):
    if not open_id or not chat_id:
        return
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO user_chat_ids(open_id, chat_id, chat_type) VALUES(?1,?2,?3) ON CONFLICT(open_id, chat_id)"
            " DO UPDATE SET chat_type=excluded.chat_type WHERE excluded.chat_type!='' AND chat_type!=excluded.chat_type",
            (open_id, chat_id, chat_type),
        )


def private_chat(open_id: str, *, conn=None) -> str:
    """与此人的私聊会话编号；还没私聊过（或本列加上之后还没发过消息）时为空。"""
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT chat_id FROM user_chat_ids WHERE open_id=? AND chat_type='p2p'"
                           " ORDER BY rowid DESC LIMIT 1", (open_id,)).fetchone()
    return row["chat_id"] if row else ""


def get_chat_ids_for_user(open_id: str, *, chat_types: tuple[str, ...] | None = None) -> list[str]:
    """本人发过消息的聊天；chat_types 只取这几种（'p2p'、'group'，旧行为 ''）。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT chat_id, chat_type FROM user_chat_ids WHERE open_id=?", (open_id,)
        ).fetchall()
    return [r["chat_id"] for r in rows if chat_types is None or r["chat_type"] in chat_types]


# ── facts 核心 CRUD ────────────────────────────────────────

def add_fact(type_: str, title: str, body: str, status: str = "active",
             priority: str = "", owner: str = "", due_date: str = "",
             project: str = "默认", source: str = "manual", *, conn=None) -> int:
    dimension = TYPE_TO_DIMENSION.get(type_, "scope")
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        cur = conn.execute(
            "INSERT INTO facts(type,dimension,title,body,status,priority,owner,due_date,project,source)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (type_, dimension, title, body, status, priority, owner, due_date, project, source),
        )
        return cur.lastrowid


def get_fact(fact_id: int, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM facts WHERE id=?", (fact_id,)).fetchone()
    return dict(row) if row else None


def update_fact(fact_id: int, *, conn=None, **kwargs):
    allowed = {"type", "dimension", "title", "body", "status", "priority", "owner", "due_date"}
    fields = {k: v for k, v in kwargs.items() if k in allowed}
    if "type" in fields and "dimension" not in fields:
        fields["dimension"] = TYPE_TO_DIMENSION.get(fields["type"], "scope")
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values())
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        conn.execute(
            f"UPDATE facts SET {sets}, updated_at=datetime('now','localtime') WHERE id=?",
            (*vals, fact_id),
        )


def append_to_fact(fact_id: int, addition: str):
    ts = datetime.now().strftime("%Y-%m-%d")
    with get_conn() as conn:
        row = conn.execute("SELECT body FROM facts WHERE id=?", (fact_id,)).fetchone()
        if not row:
            return
        new_body = row["body"] + f"\n[{ts} 更新] {addition}"
        conn.execute(
            "UPDATE facts SET body=?, updated_at=datetime('now','localtime') WHERE id=?",
            (new_body, fact_id),
        )


def delete_fact(fact_id: int, *, conn=None):
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        conn.execute("DELETE FROM facts WHERE id=?", (fact_id,))


def list_facts(type_: str | None = None, dimension: str | None = None,
               status: str | None = "active", project: str | None = None) -> list:
    clauses, params = [], []
    if type_:
        clauses.append("type=?")
        params.append(type_)
    if dimension:
        clauses.append("dimension=?")
        params.append(dimension)
    if status:
        clauses.append("status=?")
        params.append(status)
    if project:
        clauses.append("project=?")
        params.append(project)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with get_conn() as conn:
        return conn.execute(
            f"SELECT * FROM facts {where} ORDER BY dimension, type, id", params
        ).fetchall()


# ── 预设假设 CRUD ──────────────────────────────────────────

def add_assumption(title: str, body: str, scope: str = "dept", scope_ref: str = "",
                   confidence: str = "common", source: str = "manual") -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO assumptions(scope,scope_ref,title,body,confidence,source)"
            " VALUES(?,?,?,?,?,?)",
            (scope, scope_ref, title, body, confidence, source),
        )
        return cur.lastrowid


def get_assumption(assumption_id: int) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM assumptions WHERE id=?", (assumption_id,)).fetchone()
    return dict(row) if row else None


def update_assumption(assumption_id: int, **kwargs):
    allowed = {"title", "body", "scope", "scope_ref", "confidence", "active"}
    fields = {k: v for k, v in kwargs.items() if k in allowed}
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values())
    with get_conn() as conn:
        conn.execute(
            f"UPDATE assumptions SET {sets}, updated_at=datetime('now','localtime') WHERE id=?",
            (*vals, assumption_id),
        )


def delete_assumption(assumption_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM assumptions WHERE id=?", (assumption_id,))


def list_assumptions(scope: str | None = None, scope_ref: str | None = None,
                     active_only: bool = True) -> list:
    clauses, params = [], []
    if active_only:
        clauses.append("active=1")
    if scope:
        clauses.append("scope=?")
        params.append(scope)
    if scope_ref is not None:
        clauses.append("scope_ref=?")
        params.append(scope_ref)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    order = "ORDER BY CASE confidence WHEN 'universal' THEN 0 WHEN 'common' THEN 1 ELSE 2 END, id"
    with get_conn() as conn:
        return conn.execute(f"SELECT * FROM assumptions {where} {order}", params).fetchall()


# ── 组织单元 CRUD ──────────────────────────────────────────

def add_org_unit(type_: str, name: str, parent_id: int | None = None,
                 feishu_id: str = "", attributes: dict | None = None, *, conn=None) -> int:
    attrs = _json.dumps(attributes or {}, ensure_ascii=False)
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        cur = conn.execute(
            "INSERT INTO org_units(type,name,parent_id,feishu_id,attributes) VALUES(?,?,?,?,?)",
            (type_, name, parent_id, feishu_id, attrs),
        )
        return cur.lastrowid


def get_org_unit(unit_id: int, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM org_units WHERE id=?", (unit_id,)).fetchone()
        return dict(row) if row else None


_ORG_UNIT_FIELDS = ("name", "parent_id", "manager_id", "attributes")


def update_org_unit(unit_id: int, *, conn=None, **fields) -> None:
    """Change name / parent_id / manager_id / attributes (a dict). Callers check the tree rules (people.py)."""
    unknown = set(fields) - set(_ORG_UNIT_FIELDS)
    if unknown or not fields:
        raise ValueError(f"org_units 只能改 {'、'.join(_ORG_UNIT_FIELDS)}")
    if isinstance(fields.get("attributes"), dict):
        fields["attributes"] = _json.dumps(fields["attributes"], ensure_ascii=False)
    columns = ", ".join(f"{key}=?" for key in fields)
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        conn.execute(f"UPDATE org_units SET {columns} WHERE id=?", (*fields.values(), unit_id))


def deactivate_org_unit(unit_id: int) -> list[str]:
    """Retire one node and clear it as anyone's 上级. Returns the names whose 上级 was cleared."""
    with _write_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        reports = [row["name"] for row in conn.execute(
            "SELECT name FROM org_units WHERE manager_id=? AND active=1 ORDER BY id", (unit_id,))]
        conn.execute("UPDATE org_units SET manager_id=NULL WHERE manager_id=?", (unit_id,))
        conn.execute("UPDATE org_units SET active=0 WHERE id=?", (unit_id,))
        return reports


def list_org_units(type_: str | None = None, active_only: bool = True, *, conn=None) -> list:
    clauses, params = [], []
    if active_only:
        clauses.append("active=1")
    if type_:
        clauses.append("type=?")
        params.append(type_)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        return [dict(row) for row in conn.execute(f"SELECT * FROM org_units {where} ORDER BY parent_id, id", params)]


def set_person_aliases(name: str, aliases: list[str]) -> int:
    with closing(get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT id, attributes FROM org_units WHERE type='person' AND active=1 AND name=?",
                            (name,)).fetchall()
        for row in rows:
            attrs = org_attributes(row)
            attrs["aliases"] = aliases
            conn.execute("UPDATE org_units SET attributes=? WHERE id=?",
                         (_json.dumps(attrs, ensure_ascii=False), row["id"]))
        return len(rows)


def org_attributes(row) -> dict:
    try:
        attrs = _json.loads(row["attributes"] or "{}")
    except (TypeError, ValueError):
        return {}
    return attrs if isinstance(attrs, dict) else {}


def upsert_person(open_id: str, name: str):
    """缓存飞书用户 open_id ↔ 姓名映射到 org_units（type='person'）。"""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, name FROM org_units WHERE feishu_id=? AND type='person'", (open_id,)
        ).fetchone()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if row:
            if row["name"] != name:
                conn.execute("UPDATE org_units SET name=? WHERE id=?", (name, row["id"]))
        else:
            conn.execute(
                "INSERT INTO org_units(type,name,feishu_id,created_at) VALUES(?,?,?,?)",
                ("person", name, open_id, now),
            )


# ── Todos CRUD ────────────────────────────────────────────

def add_todo(title: str, body: str = "", priority: str = "medium", owner: str = "",
             due_date: str = "", project: str = "默认",
             source_fact_id: int | None = None, plan_id: int | None = None,
             source: str = "manual", *, conn=None) -> int:
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        cur = conn.execute(
            "INSERT INTO todos(title,body,priority,owner,due_date,project,source_fact_id,plan_id,source)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (title, body, priority, owner, due_date, project, source_fact_id, plan_id, source),
        )
        return cur.lastrowid


@contextmanager
def _write_connection():
    with closing(get_conn()) as conn, conn:
        yield conn


def _writing(conn=None):
    """The caller's transaction when given, else a connection of its own that commits at the end."""
    return nullcontext(conn) if conn is not None else _write_connection()


def get_todo(todo_id: int, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM todos WHERE id=?", (todo_id,)).fetchone()
    return dict(row) if row else None


def update_todo(todo_id: int, *, conn=None, **kwargs):
    allowed = {"title", "body", "status", "priority", "owner", "due_date", "source_fact_id", "plan_id"}
    fields = {k: v for k, v in kwargs.items() if k in allowed}
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values())
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        conn.execute(
            f"UPDATE todos SET {sets}, updated_at=datetime('now','localtime') WHERE id=?",
            (*vals, todo_id),
        )


def list_todos(status: str | None = "open", project: str | None = None,
               source_fact_id: int | None = None, plan_id: int | None = None) -> list:
    clauses, params = [], []
    if status:
        clauses.append("status=?")
        params.append(status)
    if project:
        clauses.append("project=?")
        params.append(project)
    if source_fact_id is not None:
        clauses.append("source_fact_id=?")
        params.append(source_fact_id)
    if plan_id is not None:
        clauses.append("plan_id=?")
        params.append(plan_id)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with get_conn() as conn:
        return conn.execute(
            f"SELECT * FROM todos {where}"
            " ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, id",
            params,
        ).fetchall()


def get_todos_for_context(project: str | None = None,
                          open_limit: int | None = None,
                          done_limit: int | None = None,
                          done_days: int | None = None) -> str:
    """返回待办事项文本，供 AI 上下文注入。project=None 返回全量（跨项目）。"""
    if open_limit is None:
        open_limit = TODO_OPEN_LIMIT.get()
    if done_limit is None:
        done_limit = TODO_DONE_LIMIT.get()
    if done_days is None:
        done_days = TODO_DONE_DAYS.get()
    from datetime import datetime as _dt, timedelta as _td
    _PRIO = {"high": "高", "medium": "中", "low": "低"}
    _RISK_ZH = {"risk": "风险", "issue": "问题", "blocker": "阻塞", "dependency": "依赖"}
    cutoff = (_dt.now() - _td(days=done_days)).strftime("%Y-%m-%d")
    cross_project = project is None

    with get_conn() as conn:
        if not cross_project:
            open_rows = conn.execute(
                "SELECT * FROM todos WHERE status='open' AND project=?"
                " ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, id"
                " LIMIT ?",
                (project, open_limit),
            ).fetchall()
            done_rows = conn.execute(
                "SELECT * FROM todos WHERE status='done' AND project=? AND updated_at >= ?"
                " ORDER BY updated_at DESC LIMIT ?",
                (project, cutoff, done_limit),
            ).fetchall()
        else:
            open_rows = conn.execute(
                "SELECT * FROM todos WHERE status='open'"
                " ORDER BY project, CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, id"
                " LIMIT ?",
                (open_limit,),
            ).fetchall()
            done_rows = conn.execute(
                "SELECT * FROM todos WHERE status='done' AND updated_at >= ?"
                " ORDER BY updated_at DESC LIMIT ?",
                (cutoff, done_limit),
            ).fetchall()

    if not open_rows and not done_rows:
        return ""

    # 批量拉取关联 fact 标题
    fact_ids = set()
    for r in open_rows:
        if r["source_fact_id"]: fact_ids.add(r["source_fact_id"])
        if r["plan_id"]:        fact_ids.add(r["plan_id"])
    fact_map: dict[int, dict] = {}
    if fact_ids:
        with get_conn() as conn:
            placeholders = ",".join("?" * len(fact_ids))
            for row in conn.execute(
                f"SELECT id, type, title FROM facts WHERE id IN ({placeholders})",
                list(fact_ids),
            ).fetchall():
                fact_map[row["id"]] = dict(row)

    # 分组
    risk_groups: dict[int, list] = {}
    plan_groups: dict[int, list] = {}
    standalone: list = []
    for r in open_rows:
        r = dict(r)
        if r["source_fact_id"]:
            risk_groups.setdefault(r["source_fact_id"], []).append(r)
        elif r["plan_id"]:
            plan_groups.setdefault(r["plan_id"], []).append(r)
        else:
            standalone.append(r)

    def _fmt(r: dict) -> str:
        p = _PRIO.get(r["priority"], "")
        line = f"- [ ] #T{r['id']} {r['title']}"
        if p and p != "中": line += f" [{p}]"
        if r["owner"]:    line += f"  owner:{r['owner']}"
        if r["due_date"]: line += f"  due:{r['due_date']}"
        if cross_project and r.get("project"): line += f"  项目:{r['project']}"
        line += f"  创建:{r['created_at'][:10]}"
        return line

    lines: list[str] = []

    for fid, items in risk_groups.items():
        fact = fact_map.get(fid, {})
        ft_zh = _RISK_ZH.get(fact.get("type", ""), "事项")
        lines.append(f"**来自{ft_zh} #{fid}（{fact.get('title','?')[:25]}）**")
        lines.extend(_fmt(r) for r in items)

    for pid, items in plan_groups.items():
        fact = fact_map.get(pid, {})
        lines.append(f"**挂载到里程碑 #{pid}（{fact.get('title','?')[:25]}）**")
        lines.extend(_fmt(r) for r in items)

    if standalone:
        lines.append("**独立待办**")
        lines.extend(_fmt(r) for r in standalone)

    if done_rows:
        lines.append(f"**近期完成（{done_days}天内）**")
        for r in done_rows:
            r = dict(r)
            line = f"- [x] #T{r['id']} {r['title']}"
            if r["owner"]: line += f"  owner:{r['owner']}"
            if cross_project and r.get("project"): line += f"  项目:{r['project']}"
            line += f"  完成:{r['updated_at'][:10]}"
            lines.append(line)

    return "\n".join(lines)


# ── Agent 台账查询（按需查，不再整份注入）────────────────────────

_TODO_SORTS = {
    "priority": "CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, "
                "CASE WHEN due_date='' THEN 1 ELSE 0 END, due_date, id",
    "kind": "CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, id",
    "due": "CASE WHEN due_date='' THEN 1 ELSE 0 END, due_date, id",
    "updated": "updated_at DESC, id DESC",
    "created": "created_at DESC, id DESC",
}
_FACT_SORTS = {
    "priority": "CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 WHEN 'low' THEN 2 ELSE 3 END, id",
    "due": "CASE WHEN due_date='' THEN 1 ELSE 0 END, due_date, id",
    "updated": "updated_at DESC, id DESC",
    "created": "created_at DESC, id DESC",
    "kind": "dimension, type, id",
}


def _day_after(day: str) -> str:
    from datetime import date as _date, timedelta as _td
    return (_date.fromisoformat(day) + _td(days=1)).isoformat()


def _ledger_filters(project, ids, status, owner, keyword, due_from, due_to, updated_from, updated_to):
    clauses, params = [], []
    if isinstance(project, (list, tuple, set)):
        names = sorted(project)
        clauses.append(f"project IN ({','.join('?' * len(names))})" if names else "0")
        params.extend(names)
    elif project:
        clauses.append("project=?")
        params.append(project)
    if ids:
        clauses.append(f"id IN ({','.join('?' * len(ids))})")
        params.extend(ids)
    if status and status != "all":
        clauses.append("status=?")
        params.append(status)
    if owner:
        names = [owner] if isinstance(owner, str) else sorted(owner)
        clauses.append("(" + " OR ".join("owner LIKE ?" for _ in names) + ")")
        params.extend(f"%{name}%" for name in names)
    for term in (keyword or "").split():
        clauses.append("(title LIKE ? OR body LIKE ?)")
        params.extend([f"%{term}%", f"%{term}%"])
    if due_from:
        clauses.append("due_date<>'' AND due_date>=?")
        params.append(due_from)
    if due_to:
        clauses.append("due_date<>'' AND due_date<=?")
        params.append(due_to)
    if updated_from:
        clauses.append("updated_at>=?")
        params.append(updated_from)
    if updated_to:
        clauses.append("updated_at<?")
        params.append(_day_after(updated_to))
    return clauses, params


def query_todos(project: str | None = None, *, ids: list[int] | None = None, status: str = "open",
                owner: str | set[str] = "", keyword: str = "", due_from: str = "", due_to: str = "",
                updated_from: str = "", updated_to: str = "", source_fact_id: int | None = None,
                plan_id: int | None = None, sort: str = "priority", limit: int = 30) -> dict:
    clauses, params = _ledger_filters(project, ids, status, owner, keyword, due_from, due_to,
                                      updated_from, updated_to)
    if source_fact_id is not None:
        clauses.append("source_fact_id=?")
        params.append(source_fact_id)
    if plan_id is not None:
        clauses.append("plan_id=?")
        params.append(plan_id)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with get_conn() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM todos {where}", params).fetchone()[0]
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM todos {where} ORDER BY {_TODO_SORTS.get(sort, _TODO_SORTS['priority'])} LIMIT ?",
            (*params, limit)).fetchall()]
        linked = {r[k] for r in rows for k in ("source_fact_id", "plan_id") if r[k]}
        titles, types = {}, {}
        if linked:
            for r in conn.execute(f"SELECT id, title, type FROM facts WHERE id IN ({','.join('?' * len(linked))})",
                                  list(linked)):
                titles[r["id"]], types[r["id"]] = r["title"], r["type"]
    for row in rows:
        if row["source_fact_id"]:
            row["source_fact_title"] = titles.get(row["source_fact_id"], "")
            row["source_fact_type"] = types.get(row["source_fact_id"], "")
        if row["plan_id"]:
            row["plan_title"] = titles.get(row["plan_id"], "")
    return {"total": total, "items": rows}


def query_facts(project: str | None = None, *, ids: list[int] | None = None, types: list[str] | None = None,
                dimensions: list[str] | None = None, status: str = "active", owner: str | set[str] = "", keyword: str = "",
                due_from: str = "", due_to: str = "", updated_from: str = "", updated_to: str = "",
                sort: str = "priority", limit: int = 30) -> dict:
    clauses, params = _ledger_filters(project, ids, status, owner, keyword, due_from, due_to,
                                      updated_from, updated_to)
    if types:
        clauses.append(f"type IN ({','.join('?' * len(types))})")
        params.extend(types)
    if dimensions:
        clauses.append(f"dimension IN ({','.join('?' * len(dimensions))})")
        params.extend(dimensions)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with closing(get_conn()) as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM facts {where}", params).fetchone()[0]
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM facts {where} ORDER BY {_FACT_SORTS.get(sort, _FACT_SORTS['priority'])} LIMIT ?",
            (*params, limit)).fetchall()]
    return {"total": total, "items": rows}


def get_assumptions_context(project: str | None = None) -> dict:
    """部门和全局预设，每轮都注入。项目范围的背景在项目档案「项目背景」栏（project_background 迁移）。"""
    with get_conn() as conn:
        dept = conn.execute(
            "SELECT title, body, confidence FROM assumptions WHERE active=1 AND scope IN ('dept','global')"
            " ORDER BY CASE confidence WHEN 'universal' THEN 0 WHEN 'common' THEN 1 ELSE 2 END, id").fetchall()
    return {"dept_assumptions": "\n".join(
        f"[{_CONFIDENCE_LABEL.get(r['confidence'], r['confidence'])}] {r['title']}：{r['body']}" for r in dept)}


def get_context_overview(project: str | None = None, dimensions: tuple[str, ...] | None = None) -> str:
    """A few lines that tell the agent what the ledger holds; details come from query tools."""
    from datetime import date as _date, timedelta as _td
    today = _date.today().isoformat()
    week = (_date.today() + _td(days=7)).isoformat()
    scope = "project=?" if project else "1=1"
    base = (project,) if project else ()
    lines = []
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT dimension, COUNT(*) n, SUM(priority='high') high FROM facts WHERE {scope}"
            " AND status='active' GROUP BY dimension", base).fetchall()
        labels = {"risk": "风险/问题", "schedule": "里程碑", "decision": "决策/流程", "resource": "人员",
                  "stakeholder": "相关方", "scope": "知识"}
        parts = []
        for r in rows:
            if dimensions and r["dimension"] not in dimensions:
                continue
            label = labels.get(r["dimension"], r["dimension"])
            parts.append(f"{label} {r['n']}" + (f"（高优先级 {r['high']}）" if r["dimension"] == "risk" and r["high"] else ""))
        if parts:
            lines.append("活跃事项：" + "，".join(parts))
        if not dimensions or "schedule" in dimensions:
            upcoming = conn.execute(
                f"SELECT id, title, due_date FROM facts WHERE {scope} AND dimension='schedule' AND status='active'"
                " AND due_date>=? ORDER BY due_date LIMIT 3", (*base, today)).fetchall()
            if upcoming:
                lines.append("近期里程碑：" + "；".join(f"#{r['id']} {r['title'][:30]}（{r['due_date']}）" for r in upcoming))
        if not dimensions:
            todo = conn.execute(
                f"SELECT COUNT(*) n, SUM(due_date<>'' AND due_date<?) overdue,"
                f" SUM(due_date<>'' AND due_date>=? AND due_date<=?) soon FROM todos WHERE {scope} AND status='open'",
                (today, today, week, *base)).fetchone()
            if todo and todo["n"]:
                lines.append(f"未完成待办 {todo['n']} 条（已逾期 {todo['overdue'] or 0}，7 天内到期 {todo['soon'] or 0}）")
    return "\n".join(lines) or "台账中暂无活跃事项和未完成待办。"


# ── AI 上下文拼装（三层结构）─────────────────────────────────

def get_full_context(project: str | None = None) -> dict:
    """返回结构化上下文供 AI 使用。
    project=None 时返回全量（跨项目），适合管理员无项目绑定场景。
    Layer 0: 部门预设假设（总是注入）
    Layer 1: 项目背景在项目档案（project_profile「项目背景」栏），不在这里
    Layer 2+: facts 按维度分组
    """
    _PRIO = {"high": "高", "medium": "中", "low": "低"}
    _TYPE_ZH = {
        "risk": "风险", "issue": "问题", "blocker": "阻塞", "dependency": "依赖",
        "milestone": "里程碑", "decision": "决策", "process": "流程",
        "team": "人员", "client": "客户", "org": "组织", "knowledge": "知识",
    }
    cross_project = project is None

    with get_conn() as conn:
        # Layer 0: 部门通用假设
        dept_rows = conn.execute(
            "SELECT title, body, confidence FROM assumptions"
            " WHERE active=1 AND scope IN ('dept','global')"
            " ORDER BY CASE confidence WHEN 'universal' THEN 0 WHEN 'common' THEN 1 ELSE 2 END, id"
        ).fetchall()

        # Layer 2: 风险（dimension=risk）
        if not cross_project:
            risk_rows = conn.execute(
                "SELECT id, type, title, body, owner, priority, due_date, project, created_at, updated_at FROM facts"
                " WHERE dimension='risk' AND status='active' AND project=?"
                " ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, id",
                (project,)
            ).fetchall()
        else:
            risk_rows = conn.execute(
                "SELECT id, type, title, body, owner, priority, due_date, project, created_at, updated_at FROM facts"
                " WHERE dimension='risk' AND status='active'"
                " ORDER BY project, CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, id"
            ).fetchall()

        # Layer 3: 进度（dimension=schedule）
        if not cross_project:
            schedule_rows = conn.execute(
                "SELECT id, type, title, body, due_date, project, created_at, updated_at FROM facts"
                " WHERE dimension='schedule' AND status='active' AND project=?"
                " ORDER BY due_date, id", (project,)
            ).fetchall()
        else:
            schedule_rows = conn.execute(
                "SELECT id, type, title, body, due_date, project, created_at, updated_at FROM facts"
                " WHERE dimension='schedule' AND status='active'"
                " ORDER BY project, due_date, id"
            ).fetchall()

        # Layer 4: 决策（dimension=decision）
        if not cross_project:
            decision_rows = conn.execute(
                "SELECT id, title, body, created_at, updated_at FROM facts"
                " WHERE dimension='decision' AND status='active' AND project=?"
                " ORDER BY id", (project,)
            ).fetchall()
        else:
            decision_rows = conn.execute(
                "SELECT id, title, body, created_at, updated_at FROM facts"
                " WHERE dimension='decision' AND status='active'"
                " ORDER BY project, id"
            ).fetchall()

        # Layer 5: 相关方 + 资源（stakeholder/resource/scope）
        if not cross_project:
            ref_rows = conn.execute(
                "SELECT id, type, title, body, updated_at FROM facts"
                " WHERE dimension IN ('stakeholder','resource','scope') AND status='active' AND project=?"
                " ORDER BY dimension, id", (project,)
            ).fetchall()
        else:
            ref_rows = conn.execute(
                "SELECT id, type, title, body, updated_at FROM facts"
                " WHERE dimension IN ('stakeholder','resource','scope') AND status='active'"
                " ORDER BY project, dimension, id"
            ).fetchall()

    def fmt_assumption(rows):
        if not rows:
            return ""
        lines = []
        for r in rows:
            tag = _CONFIDENCE_LABEL.get(r["confidence"], r["confidence"])
            lines.append(f"[{tag}] {r['title']}：{r['body']}")
        return "\n".join(lines)

    def fmt_risks(rows):
        if not rows:
            return ""
        lines = []
        for r in rows:
            t = _TYPE_ZH.get(r["type"], r["type"])
            p = _PRIO.get(r["priority"], r["priority"])
            line = f"[{t}·{p}] #{r['id']} {r['title']}：{r['body']}"
            if r["owner"]:    line += f"（负责人：{r['owner']}）"
            if r["due_date"]: line += f"（截止：{r['due_date']}）"
            if cross_project and r["project"]: line += f"（项目：{r['project']}）"
            line += f"（记录:{r['created_at'][:10]}"
            if r["updated_at"][:10] != r["created_at"][:10]:
                line += f" 更新:{r['updated_at'][:10]}"
            line += "）"
            lines.append(line)
        return "\n".join(lines)

    def fmt_schedule(rows):
        if not rows:
            return ""
        lines = []
        for r in rows:
            t = _TYPE_ZH.get(r["type"], r["type"])
            line = f"[{t}] #{r['id']} {r['title']}"
            if r["due_date"]: line += f"（目标:{r['due_date']}）"
            if cross_project and r["project"]: line += f"（项目：{r['project']}）"
            line += f"（记录:{r['created_at'][:10]}"
            if r["updated_at"][:10] != r["created_at"][:10]:
                line += f" 更新:{r['updated_at'][:10]}"
            line += "）"
            if r["body"] and r["body"] != r["title"]: line += f"：{r['body'][:80]}"
            lines.append(line)
        return "\n".join(lines)

    def fmt_generic(rows):
        if not rows:
            return ""
        parts = []
        for r in rows:
            updated = r["updated_at"][:10] if r["updated_at"] else ""
            header = f"【{r['title']}】" + (f"（更新:{updated}）" if updated else "")
            parts.append(f"{header}\n{r['body']}")
        return "\n\n".join(parts)

    return {
        "dept_assumptions":    fmt_assumption(dept_rows),
        "risks":               fmt_risks(risk_rows),
        "schedule":            fmt_schedule(schedule_rows),
        "decisions":           fmt_generic(decision_rows),
        "references":          fmt_generic(ref_rows),
        "todos":               get_todos_for_context(project),
    }


# ── 洗盘和状态汇报的输入 ───────────────────────────────

_PRIORITY_ORDER = "CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 WHEN 'low' THEN 2 ELSE 3 END"


def review_rows(project: str, *, todo_limit: int | None = None) -> tuple[list[dict], list[dict]]:
    """洗盘和状态汇报的输入：项目的在用事项和进行中待办，重要的在前（优先级高、最近更新）。只读。"""
    with closing(get_conn()) as conn:
        facts = conn.execute(
            "SELECT id, type, dimension, title, body, priority, owner, due_date, updated_at FROM facts"
            f" WHERE status='active' AND project=? ORDER BY {_PRIORITY_ORDER}, updated_at DESC, id DESC",
            (project,)).fetchall()
        todos = conn.execute(
            "SELECT id, title, body, priority, owner, due_date, source_fact_id, plan_id, updated_at FROM todos"
            f" WHERE status='open' AND project=? ORDER BY {_PRIORITY_ORDER},"
            " CASE WHEN due_date='' THEN 1 ELSE 0 END, due_date, id LIMIT ?",
            (project, TODO_OPEN_LIMIT.get() if todo_limit is None else todo_limit)).fetchall()
    return [dict(r) for r in facts], [dict(r) for r in todos]


def closed_todos(project: str, since: str, *, limit: int = 50) -> list[dict]:
    """项目里 since（本地时间文本）之后完成或作废的待办，新的在前。洗盘拿来提醒模型这些不用再提。只读。"""
    with closing(get_conn()) as conn:
        rows = conn.execute(
            "SELECT id, title, status, owner, due_date, updated_at FROM todos"
            " WHERE project=? AND status IN ('done','cancelled') AND updated_at>=? ORDER BY updated_at DESC, id DESC"
            " LIMIT ?", (project, since, limit)).fetchall()
    return [dict(r) for r in rows]


# ── 旧版兼容：knowledge_blocks 接口 ───────────────────────

def category_type(category: str, content: str) -> str:
    """旧 /admin add 的类别换成事项类型：note 按正文前缀（[风险] 等）判断。"""
    if category == "note":
        return next((t for prefix, t in _NOTE_PREFIX_TYPE.items() if content.startswith(prefix)), "knowledge")
    return _CATEGORY_TYPE_MAP.get(category, "knowledge")


def count_notes() -> int:
    with get_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM facts WHERE source='ai'"
        ).fetchone()[0]


# ── 旧版兼容：risks 接口 ───────────────────────────────────

# ── 待确认笔记 ────────────────────────────────────────────

def save_pending(chat_id: str, items: list[dict]):
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO pending_notes(chat_id,items_json,created_at) VALUES(?,?,?)",
            (chat_id, _json.dumps(items, ensure_ascii=False), int(_time.time())),
        )


def get_pending(chat_id: str) -> list[dict]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT items_json, created_at FROM pending_notes WHERE chat_id=?", (chat_id,)
        ).fetchone()
    if not row:
        return []
    if _time.time() - row["created_at"] > PENDING_TTL.get():
        clear_pending(chat_id)
        return []
    return _json.loads(row["items_json"])


def clear_pending(chat_id: str):
    with get_conn() as conn:
        conn.execute("DELETE FROM pending_notes WHERE chat_id=?", (chat_id,))


# ── AI 澄清问题待处理状态 ──────────────────────────────────

_CLARIFY_PREFIX = "clarify:"

def save_pending_clarify(chat_id: str, question: str, context: str = ""):
    """保存 AI 澄清问题，TTL 与 pending_notes 相同。"""
    payload = [{"question": question, "context": context}]
    save_pending(_CLARIFY_PREFIX + chat_id, payload)


def get_pending_clarify(chat_id: str) -> dict | None:
    items = get_pending(_CLARIFY_PREFIX + chat_id)
    return items[0] if items else None


def clear_pending_clarify(chat_id: str):
    clear_pending(_CLARIFY_PREFIX + chat_id)


# ── 洗盘与状态汇报（运行记录，见 reports.py）────────────────────────────

_REPORT_FIELDS = ("project", "kind", "day", "trigger", "requested_by", "mode", "input", "summary", "body", "status",
                  "error", "usage")
_REPORT_JSON = ("input", "usage")


def _report_row(row) -> dict | None:
    if not row:
        return None
    item = dict(row)
    for key in _REPORT_JSON:
        try:
            item[key] = _json.loads(item.get(key) or "{}")
        except ValueError:
            item[key] = {}
    return item


def _report_values(fields: dict) -> dict:
    unknown = set(fields) - set(_REPORT_FIELDS)
    if unknown:
        raise ValueError(f"project_reports 没有字段：{'、'.join(sorted(unknown))}")
    return {key: _json.dumps(value, ensure_ascii=False) if key in _REPORT_JSON else value
            for key, value in fields.items()}


def add_report(**fields) -> int:
    values = _report_values(fields)
    with closing(get_conn()) as conn, conn:
        return conn.execute(f"INSERT INTO project_reports({','.join(values)}) VALUES({','.join('?' * len(values))})",
                            tuple(values.values())).lastrowid


def update_report(report_id: int, **fields) -> None:
    values = _report_values(fields)
    if values:
        with closing(get_conn()) as conn, conn:
            conn.execute(f"UPDATE project_reports SET {', '.join(f'{k}=?' for k in values)} WHERE id=?",
                         (*values.values(), report_id))


def get_report(report_id: int) -> dict | None:
    with closing(get_conn()) as conn:
        return _report_row(conn.execute("SELECT * FROM project_reports WHERE id=?", (report_id,)).fetchone())


def list_reports(project: str | None = None, kind: str | None = None, *, status: str | None = "ok",
                 limit: int = 20) -> list[dict]:
    """最近的报告，新的在前。project=None 表示全部项目。"""
    clauses, params = [], []
    for column, value in (("project", project), ("kind", kind), ("status", status)):
        if value is not None:
            clauses.append(f"{column}=?")
            params.append(value)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    with closing(get_conn()) as conn:
        rows = conn.execute(f"SELECT * FROM project_reports{where} ORDER BY id DESC LIMIT ?", (*params, limit))
        return [_report_row(r) for r in rows]


def prune_reports(keep_days: int) -> int:
    """删掉 keep_days 天以前的报告（每天备份时调用）。"""
    with closing(get_conn()) as conn, conn:
        return conn.execute("DELETE FROM project_reports WHERE created_at < datetime('now','localtime',?)",
                            (f"-{int(keep_days)} days",)).rowcount


# ── 到期提醒（due_reminder.py）────────────────────────────────────

def due_reminded(day: str) -> set[str]:
    """day 那天已经处理过到期提醒的人（发了，或查过没有要提的）。"""
    with closing(get_conn()) as conn:
        return {row["open_id"] for row in conn.execute("SELECT open_id FROM due_reminders WHERE day=?", (day,))}


def add_due_reminder(open_id: str, day: str, items: list[dict], older: int) -> int | None:
    """记下这个人这一天的提醒；已经有了返回 None。"""
    with closing(get_conn()) as conn, conn:
        added = conn.execute("INSERT OR IGNORE INTO due_reminders(open_id, day, items, older) VALUES(?,?,?,?)",
                             (open_id, day, _json.dumps(items), older))
        return added.lastrowid if added.rowcount else None


def get_due_reminder(reminder_id: int) -> dict | None:
    with closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM due_reminders WHERE id=?", (reminder_id,)).fetchone()
    return {**dict(row), "items": _json.loads(row["items"]), "changes": _json.loads(row["changes"])} if row else None


def delete_due_reminder(reminder_id: int) -> None:
    with closing(get_conn()) as conn, conn:
        conn.execute("DELETE FROM due_reminders WHERE id=?", (reminder_id,))


def note_due_change(reminder_id: int, todo_id: int, change: dict | None) -> None:
    """记下在提醒卡上改了哪条待办的什么（撤回用）；change 为 None 时去掉这条记录。"""
    path = f'$."{int(todo_id)}"'
    with closing(get_conn()) as conn, conn:
        if change is None:
            conn.execute("UPDATE due_reminders SET changes=json_remove(changes, ?) WHERE id=?", (path, reminder_id))
        else:
            conn.execute("UPDATE due_reminders SET changes=json_set(changes, ?, json(?)) WHERE id=?",
                         (path, _json.dumps(change), reminder_id))


# ── 定时消息（briefing.py）──────────────────────────────────────

def _briefing_row(row) -> dict | None:
    return {**dict(row), "items": _json.loads(row["items"]), "changes": _json.loads(row["changes"])} if row else None


def add_briefing(open_id: str, day: str, slot: str, items: list[dict], more: int, created_at: str) -> int | None:
    """记下这个人这一天这个时段问了哪几件（没有要问的也记，items 为空）；已经有了返回 None。"""
    with closing(get_conn()) as conn, conn:
        added = conn.execute("INSERT OR IGNORE INTO briefings(open_id, day, slot, items, more, created_at)"
                             " VALUES(?,?,?,?,?,?)",
                             (open_id, day, slot, _json.dumps(items, ensure_ascii=False), more, created_at))
        return added.lastrowid if added.rowcount else None


def get_briefing(briefing_id: int) -> dict | None:
    with closing(get_conn()) as conn:
        return _briefing_row(conn.execute("SELECT * FROM briefings WHERE id=?", (briefing_id,)).fetchone())


def list_briefings(open_id: str, since: str) -> list[dict]:
    """这个人 since 那天（含）以后的定时消息，旧的在前。"""
    with closing(get_conn()) as conn:
        return [_briefing_row(row) for row in conn.execute(
            "SELECT * FROM briefings WHERE open_id=? AND day>=? ORDER BY id", (open_id, since))]


def delete_briefing(briefing_id: int) -> None:
    with closing(get_conn()) as conn, conn:
        conn.execute("DELETE FROM briefings WHERE id=?", (briefing_id,))


def note_briefing_change(briefing_id: int, index: int, change: dict | None) -> None:
    """记下在消息上对第 index 条做了什么（撤回用）；change 为 None 时去掉这条记录。"""
    path = f'$."{int(index)}"'
    with closing(get_conn()) as conn, conn:
        if change is None:
            conn.execute("UPDATE briefings SET changes=json_remove(changes, ?) WHERE id=?", (path, briefing_id))
        else:
            conn.execute("UPDATE briefings SET changes=json_set(changes, ?, json(?)) WHERE id=?",
                         (path, _json.dumps(change, ensure_ascii=False), briefing_id))


# ── 发件箱（notify.py）──────────────────────────────────────────

_OUTBOX_FIELDS = ("status", "attempts", "next_at", "error", "ref", "sent_at", "read_at", "channel")


def _outbox_row(row) -> dict | None:
    if not row:
        return None
    item = dict(row)
    try:
        item["content"] = _json.loads(item.get("content") or "{}")
    except ValueError:
        item["content"] = {}
    return item


def add_outbox(open_id: str, content: dict, *, kind: str = "", project: str = "", preview: str = "",
               channel: str = "feishu", created_at: str = "") -> int:
    with closing(get_conn()) as conn, conn:
        return conn.execute(
            "INSERT INTO outbox(open_id, kind, project, content, preview, channel, created_at)"
            " VALUES(?,?,?,?,?,?, COALESCE(NULLIF(?, ''), datetime('now','localtime')))",
            (open_id, kind, project or "", _json.dumps(content, ensure_ascii=False), preview, channel,
             created_at)).lastrowid


def update_outbox(outbox_id: int, **fields) -> None:
    unknown = set(fields) - set(_OUTBOX_FIELDS)
    if unknown:
        raise ValueError(f"outbox 没有字段：{'、'.join(sorted(unknown))}")
    if fields:
        with closing(get_conn()) as conn, conn:
            conn.execute(f"UPDATE outbox SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
                         (*fields.values(), outbox_id))


def replace_outbox_content(outbox_id: int, content: dict, preview: str) -> None:
    """换掉一条推送的内容（原地更新的卡片），网页通知列表随之显示新内容。"""
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE outbox SET content=?, preview=? WHERE id=?",
                     (_json.dumps(content, ensure_ascii=False), preview, outbox_id))


def get_outbox(outbox_id: int) -> dict | None:
    with closing(get_conn()) as conn:
        return _outbox_row(conn.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone())


def due_outbox(now: str, *, limit: int = 50) -> list[dict]:
    """到了重试时间的推送，旧的在前。"""
    with closing(get_conn()) as conn:
        rows = conn.execute("SELECT * FROM outbox WHERE status='retry' AND next_at<=? ORDER BY id LIMIT ?",
                            (now, limit))
        return [_outbox_row(r) for r in rows]


# 改写已发卡片的记录（notify.replace）不是通知，不进通知列表和未读数
_NOT_NOTICES = "kind<>'card_update'"


def list_outbox(open_id: str, *, unread: bool = False, before_id: int | None = None, limit: int = 20) -> list[dict]:
    """某人的通知，新的在前（发送失败的也列出，网页端照样能看）。"""
    clauses, params = ["open_id=?", _NOT_NOTICES], [open_id]
    if unread:
        clauses.append("read_at=''")
    if before_id:
        clauses.append("id<?")
        params.append(before_id)
    with closing(get_conn()) as conn:
        rows = conn.execute(f"SELECT * FROM outbox WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?",
                            (*params, limit))
        return [_outbox_row(r) for r in rows]


def count_unread_outbox(open_id: str) -> int:
    with closing(get_conn()) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM outbox WHERE open_id=? AND read_at='' AND {_NOT_NOTICES}",
                            (open_id,)).fetchone()[0]


def mark_outbox_read(open_id: str, ids: list[int] | None = None) -> int:
    """标为已读：ids 为空时全部标记。只动本人的通知；返回标记的条数。"""
    clauses, params = ["open_id=?", "read_at=''", _NOT_NOTICES], [open_id]
    if ids is not None:
        if not ids:
            return 0
        clauses.append(f"id IN ({','.join('?' * len(ids))})")
        params += list(ids)
    with closing(get_conn()) as conn, conn:
        return conn.execute(f"UPDATE outbox SET read_at=datetime('now','localtime') WHERE {' AND '.join(clauses)}",
                            params).rowcount


def prune_outbox(keep_days: int) -> int:
    with closing(get_conn()) as conn, conn:
        return conn.execute("DELETE FROM outbox WHERE created_at < datetime('now','localtime',?)",
                            (f"-{int(keep_days)} days",)).rowcount



def get_setting(key: str, default: str = "") -> str:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM system_settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str, *, actor: str = ""):
    """写入一个运行参数，值有变化时在同一事务里记一条修改记录。校验在 settings.update。"""
    with _write_connection() as conn:
        row = conn.execute("SELECT value FROM system_settings WHERE key=?", (key,)).fetchone()
        conn.execute(
            "INSERT INTO system_settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now','localtime')",
            (key, value),
        )
        if row is None or row["value"] != value:
            conn.execute("INSERT INTO setting_changes(key, old_value, new_value, actor) VALUES (?,?,?,?)",
                         (key, row["value"] if row else None, value, actor))


def delete_setting(key: str, *, actor: str = "") -> bool:
    """删除库里的值（恢复默认）并记录；本来就没有时返回 False。"""
    with _write_connection() as conn:
        row = conn.execute("SELECT value FROM system_settings WHERE key=?", (key,)).fetchone()
        if row is None:
            return False
        conn.execute("DELETE FROM system_settings WHERE key=?", (key,))
        conn.execute("INSERT INTO setting_changes(key, old_value, new_value, actor) VALUES (?,?,NULL,?)",
                     (key, row["value"], actor))
    return True


def setting_rows() -> dict[str, dict]:
    with closing(get_conn()) as conn:
        rows = conn.execute("SELECT key, value, updated_at FROM system_settings").fetchall()
    return {row["key"]: dict(row) for row in rows}


def last_setting_changes(project: str = "") -> dict[str, dict]:
    """每个键最近一次修改（修改人、UTC 时间）。project 为空是全局值的修改，否则是该项目的覆盖值。"""
    with closing(get_conn()) as conn:
        rows = conn.execute(
            "SELECT * FROM setting_changes WHERE id IN (SELECT MAX(id) FROM setting_changes"
            " WHERE COALESCE(project,'')=? GROUP BY key)", (project,)
        ).fetchall()
    return {row["key"]: dict(row) for row in rows}


def list_setting_changes(key: str | None = None, limit: int = 50, *, project: str | None = None) -> list[dict]:
    """修改记录，新的在前。project=None 列全部（全局和各项目），否则只列该项目（'' 为全局）。"""
    where, params = [], []
    if key:
        where.append("key=?")
        params.append(key)
    if project is not None:
        where.append("COALESCE(project,'')=?")
        params.append(project)
    sql = "SELECT * FROM setting_changes" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
    with closing(get_conn()) as conn:
        rows = conn.execute(sql, (*params, limit)).fetchall()
    return [dict(row) for row in rows]


# ── 群聊项目绑定 ──────────────────────────────────────────

def get_chat_binding(chat_id: str) -> str | None:
    """返回群聊绑定的项目名，未绑定返回 None。"""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT project FROM chat_bindings WHERE chat_id=?", (chat_id,)
        ).fetchone()
    return row["project"] if row else None


def set_chat_binding(chat_id: str, project: str):
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO chat_bindings(chat_id, project) VALUES(?,?)",
            (chat_id, project),
        )


def delete_chat_binding(chat_id: str):
    with get_conn() as conn:
        conn.execute("DELETE FROM chat_bindings WHERE chat_id=?", (chat_id,))


def list_chat_bindings() -> list:
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM chat_bindings ORDER BY chat_id"
        ).fetchall()]


# ── 用户管理 CRUD ─────────────────────────────────────────


# ── 账号与登录方式（accounts.py）────────────────────────────────

def find_identity(provider: str, subject: str) -> dict | None:
    with closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM user_identities WHERE provider=? AND subject=?",
                           (provider, subject)).fetchone()
        return dict(row) if row else None


def identities_of(open_id: str) -> list[dict]:
    with closing(get_conn()) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM user_identities WHERE open_id=? ORDER BY provider, created_at", (open_id,))]


def add_identity(provider: str, subject: str, open_id: str, secret: str = "") -> None:
    """登记一种登录方式；同一 (provider, subject) 已经登记过会抛 sqlite3.IntegrityError。"""
    with closing(get_conn()) as conn, conn:
        conn.execute("INSERT INTO user_identities(provider, subject, open_id, secret) VALUES(?,?,?,?)",
                     (provider, subject, open_id, secret))


def set_identity_secret(provider: str, subject: str, secret: str) -> None:
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE user_identities SET secret=?, updated_at=datetime('now','localtime')"
                     " WHERE provider=? AND subject=?", (secret, provider, subject))


def remove_identities(open_id: str, provider: str) -> int:
    with closing(get_conn()) as conn, conn:
        return conn.execute("DELETE FROM user_identities WHERE open_id=? AND provider=?",
                            (open_id, provider)).rowcount


def add_invite(token_hash: str, open_id: str, expires_at: str, created_by: str = "") -> None:
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE account_invites SET used_at='superseded' WHERE open_id=? AND used_at=''", (open_id,))
        conn.execute("INSERT INTO account_invites(token_hash, open_id, created_by, expires_at) VALUES(?,?,?,?)",
                     (token_hash, open_id, created_by, expires_at))


def get_invite(token_hash: str) -> dict | None:
    with closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM account_invites WHERE token_hash=?", (token_hash,)).fetchone()
        return dict(row) if row else None


def use_invite(token_hash: str, now: str) -> bool:
    """标记链接已用；已经用过、作废或过期时返回 False（并发时只有一个成功）。"""
    with closing(get_conn()) as conn, conn:
        return conn.execute("UPDATE account_invites SET used_at=? WHERE token_hash=? AND used_at='' AND expires_at>?",
                            (now, token_hash, now)).rowcount == 1


# ── 个人密钥（user_keys.py）─────────────────────────────────────

def get_user_key(key_hash: str) -> dict | None:
    with closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM user_keys WHERE key_hash=?", (key_hash,)).fetchone()
        return dict(row) if row else None


def get_user_key_by_id(key_id: int, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM user_keys WHERE id=?", (key_id,)).fetchone()
        return dict(row) if row else None


def list_user_keys(owner: str | None = None) -> list[dict]:
    with closing(get_conn()) as conn:
        where, params = ("WHERE owner=?", (owner,)) if owner else ("", ())
        return [dict(r) for r in conn.execute(f"SELECT * FROM user_keys {where} ORDER BY owner, id DESC", params)]


def count_live_user_keys(owner: str, now: str) -> int:
    with closing(get_conn()) as conn:
        return conn.execute("SELECT COUNT(*) FROM user_keys WHERE owner=? AND revoked_at=''"
                            " AND (expires_at='' OR expires_at>?)", (owner, now)).fetchone()[0]


def add_user_key(*, owner: str, key_hash: str, prefix: str, label: str, scopes: str, channel: str,
                 created_by: str, expires_at: str = "", source: str = "issued", conn=None) -> int:
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        return conn.execute(
            "INSERT INTO user_keys(owner, key_hash, prefix, label, scopes, channel, source, created_by, expires_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (owner, key_hash, prefix, label, scopes, channel, source, created_by, expires_at)).lastrowid


def touch_user_key(key_id: int, now: str, scope: str, source: str) -> None:
    """记一次使用。失败（库忙）不影响这次鉴权。"""
    try:
        with _write_connection() as conn:
            conn.execute("UPDATE user_keys SET last_used_at=?, last_used_scope=?, last_used_from=?,"
                         " use_count=use_count+1 WHERE id=?", (now, scope, source, key_id))
    except sqlite3.OperationalError:
        _logging.getLogger(__name__).warning("could not record use of user key %s", key_id)


def revoke_user_key(key_id: int, now: str, by: str, reason: str = "", *, conn=None) -> bool:
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        return conn.execute("UPDATE user_keys SET revoked_at=?, revoked_by=?, revoke_reason=? WHERE id=? AND revoked_at=''",
                            (now, by, reason, key_id)).rowcount == 1


def retire_user_key(key_id: int, *, replaced_by: int, expires_at: str, conn=None) -> None:
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        conn.execute("UPDATE user_keys SET replaced_by=?, expires_at=? WHERE id=?", (replaced_by, expires_at, key_id))


def upsert_config_key(key_hash: str, *, owner: str, channel: str, prefix: str) -> bool:
    """登记或更新一把从 INGEST_KEYS 导入的投递密钥；新登记返回 True。没有变化时不写库。"""
    found = get_user_key(key_hash)
    if found and (found["owner"], found["channel"], found["source"]) == (owner, channel, "config"):
        return False
    with _write_connection() as conn:
        if found:
            conn.execute("UPDATE user_keys SET owner=?, channel=?, source='config' WHERE id=?",
                         (owner, channel, found["id"]))
            return False
        conn.execute("INSERT INTO user_keys(owner, key_hash, prefix, label, scopes, channel, source, created_by)"
                     " VALUES(?,?,?,?,?,?,'config','INGEST_KEYS')",
                     (owner, key_hash, prefix, "从 INGEST_KEYS 导入", "ingest", channel))
        return True


def revoke_config_keys_except(kept: set[str], now: str) -> int:
    """配置里已经删掉的导入密钥标为吊销。"""
    with closing(get_conn()) as conn:
        stale = [r["id"] for r in conn.execute(
            "SELECT id, key_hash FROM user_keys WHERE source='config' AND revoked_at=''") if r["key_hash"] not in kept]
    if not stale:
        return 0
    with _write_connection() as conn:
        conn.executemany("UPDATE user_keys SET revoked_at=?, revoked_by='INGEST_KEYS', revoke_reason=? WHERE id=?",
                         [(now, "已从 INGEST_KEYS 删除", key_id) for key_id in stale])
    return len(stale)


def get_user(open_id: str, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM users WHERE open_id=?", (open_id,)).fetchone()
    return dict(row) if row else None


def upsert_user(open_id: str, name: str = "", role: str = "pending",
                project: str = "", status: str = "pending") -> int:
    """插入或更新用户（以 open_id 为唯一键）。"""
    with get_conn() as conn:
        row = conn.execute("SELECT id FROM users WHERE open_id=?", (open_id,)).fetchone()
        if row:
            conn.execute(
                "UPDATE users SET name=?, role=?, project=?, status=?,"
                " updated_at=datetime('now','localtime') WHERE open_id=?",
                (name, role, project, status, open_id),
            )
            return row["id"]
        cur = conn.execute(
            "INSERT INTO users(open_id, name, role, project, status) VALUES(?,?,?,?,?)",
            (open_id, name, role, project, status),
        )
        return cur.lastrowid


def update_user(open_id: str, *, conn=None, **kwargs):
    allowed = {"name", "role", "project", "status"}
    fields = {k: v for k, v in kwargs.items() if k in allowed}
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values())
    with _writing(conn) as conn:
        conn.execute(
            f"UPDATE users SET {sets}, updated_at=datetime('now','localtime') WHERE open_id=?",
            (*vals, open_id),
        )


def list_users(role: str | None = None, status: str | None = None, *, project: str | None = None,
               conn=None) -> list:
    clauses, params = [], []
    if role:
        clauses.append("role=?")
        params.append(role)
    if status:
        clauses.append("status=?")
        params.append(status)
    if project is not None:
        # Members of a project: it is their current project or one they also joined (user_projects).
        clauses.append("(project=? OR open_id IN (SELECT open_id FROM user_projects WHERE project=?))")
        params.extend((project, project))
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        return [dict(r) for r in conn.execute(
            f"SELECT * FROM users {where} ORDER BY role, name", params
        ).fetchall()]


def get_user_projects(open_id: str, *, conn=None) -> list[str]:
    """Projects a user joined besides the current one (users.project), oldest first."""
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        return [row["project"] for row in conn.execute(
            "SELECT project FROM user_projects WHERE open_id=? ORDER BY created_at, rowid", (open_id,))]


def add_user_project(open_id: str, project: str, *, conn=None) -> None:
    with _writing(conn) as conn:
        conn.execute("INSERT OR IGNORE INTO user_projects(open_id, project) VALUES(?,?)", (open_id, project))


def remove_user_project(open_id: str, project: str, *, conn=None) -> None:
    with _writing(conn) as conn:
        conn.execute("DELETE FROM user_projects WHERE open_id=? AND project=?", (open_id, project))


def switch_user_project(open_id: str, project: str, *, conn=None) -> None:
    """Make `project` the current one; the previous current project stays joined."""
    with _writing(conn) as conn:
        row = conn.execute("SELECT project FROM users WHERE open_id=?", (open_id,)).fetchone()
        previous = (row["project"] if row else "") or ""
        if previous and previous != project:
            conn.execute("INSERT OR IGNORE INTO user_projects(open_id, project) VALUES(?,?)", (open_id, previous))
        conn.execute("DELETE FROM user_projects WHERE open_id=? AND project=?", (open_id, project))
        conn.execute("UPDATE users SET project=?, updated_at=datetime('now','localtime') WHERE open_id=?",
                     (project, open_id))


def get_user_conv_stats() -> dict[str, dict]:
    """返回每个用户的会话统计：{open_id: {chat_count, msg_count}}。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT uci.open_id,"
            " COUNT(DISTINCT uci.chat_id) AS chat_count,"
            " COUNT(c.id) AS msg_count"
            " FROM user_chat_ids uci"
            " LEFT JOIN conversations c ON uci.chat_id = c.chat_id"
            " GROUP BY uci.open_id"
        ).fetchall()
    return {r["open_id"]: {"chat_count": r["chat_count"], "msg_count": r["msg_count"]} for r in rows}


def delete_user(open_id: str):
    with get_conn() as conn:
        conn.execute("DELETE FROM users WHERE open_id=?", (open_id,))
        conn.execute("DELETE FROM user_projects WHERE open_id=?", (open_id,))


# ── 项目管理 CRUD ─────────────────────────────────────────

def get_project_by_name(name: str, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM projects WHERE name=?", (name,)).fetchone()
    return dict(row) if row else None


def get_project(project_id: int) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    return dict(row) if row else None


def add_project(name: str, description: str = "", created_by: str = "", *, conn=None) -> int:
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        cur = conn.execute(
            "INSERT INTO projects(name, description, created_by, updated_at)"
            " VALUES(?,?,?,datetime('now','localtime'))",
            (name, description, created_by),
        )
        return cur.lastrowid


def list_projects(active_only: bool = True, *, conn=None) -> list:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        if active_only:
            rows = conn.execute(
                "SELECT * FROM projects WHERE active=1 ORDER BY id"
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM projects ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def update_project(project_id: int, **kwargs):
    allowed = {"name", "description", "aliases", "active"}
    fields = {k: v for k, v in kwargs.items() if k in allowed}
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values())
    with get_conn() as conn:
        conn.execute(
            f"UPDATE projects SET {sets}, updated_at=datetime('now','localtime') WHERE id=?",
            (*vals, project_id),
        )


# ── 飞书群归入项目（chatlog_links.py，迁移 chatlog_links）────────────────

def report_chatlog_groups(threads: list[dict], *, conn=None) -> None:
    """chatlog-mcp 的整批上报，一个写事务：逐行 upsert 上报的列（不动 ai_off 三列），这次没出现的
    行置 present=0，全部行记同一 reported_at。threads 的字段已由 chatlog_links.report 校验过。"""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        conn.execute("UPDATE chatlog_groups SET present=0")
        for item in threads:
            conn.execute(
                "INSERT INTO chatlog_groups(channel, chat_id, name, status, owners, last_ts, message_count,"
                " local, present, reported_at)"
                " VALUES(?,?,?,?,?,?,?,?,1,?)"
                " ON CONFLICT(channel, chat_id) DO UPDATE SET name=excluded.name, status=excluded.status,"
                " owners=excluded.owners, last_ts=excluded.last_ts, message_count=excluded.message_count,"
                " local=excluded.local, present=1, reported_at=excluded.reported_at",
                (item["channel"], item["chat_id"], item["name"], item["status"],
                 _json.dumps(item["owners"], ensure_ascii=False), item["last_ts"], item["message_count"],
                 item["local"], stamp))


def list_chatlog_groups(*, conn=None) -> list[dict]:
    """全部群目录，按最后消息时间倒序（没有的排后面）。"""
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        rows = conn.execute(
            "SELECT * FROM chatlog_groups"
            " ORDER BY CASE WHEN last_ts IS NULL THEN 1 ELSE 0 END, last_ts DESC, channel, chat_id").fetchall()
    return [dict(r) for r in rows]


def get_chatlog_group(channel: str, chat_id: str, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM chatlog_groups WHERE channel=? AND chat_id=?",
                           (channel, chat_id)).fetchone()
    return dict(row) if row else None


def chatlog_reported_at(*, conn=None) -> str:
    """最近一次上报的时间；没上报过为空串。"""
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT MAX(reported_at) AS at FROM chatlog_groups").fetchone()
    return (row["at"] or "") if row else ""


def add_chatlog_link(channel: str, chat_id: str, project: str, created_by: str = "", *, conn=None) -> None:
    """登记群到项目；已登记时什么都不改（不换登记人和时间）。"""
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO chatlog_links(channel, chat_id, project, created_by, created_at)"
            " VALUES(?,?,?,?,datetime('now'))",
            (channel, chat_id, project, created_by))


def remove_chatlog_link(channel: str, chat_id: str, project: str, *, conn=None) -> bool:
    """解除一条登记；没登记过返回 False。"""
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        cur = conn.execute("DELETE FROM chatlog_links WHERE channel=? AND chat_id=? AND project=?",
                            (channel, chat_id, project))
    return bool(cur.rowcount)


def list_chatlog_links(project: str | None = None, *, conn=None) -> list[dict]:
    """群 ↔ 项目的登记；project 只列该项目的。"""
    where, params = ("WHERE project=?", [project]) if project else ("", [])
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        rows = conn.execute(f"SELECT * FROM chatlog_links {where} ORDER BY project, channel, chat_id",
                            params).fetchall()
    return [dict(r) for r in rows]


def chatlog_link_exists(channel: str, chat_id: str, project: str, *, conn=None) -> bool:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT 1 FROM chatlog_links WHERE channel=? AND chat_id=? AND project=?",
                           (channel, chat_id, project)).fetchone()
    return row is not None


def set_chatlog_ai_off(channel: str, chat_id: str, off: bool, by: str = "", *, conn=None) -> bool:
    """群级「单独关闭对 AI 开放」；群不在目录里时返回 False。恢复（off=False）清空关闭人和时间。"""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        cur = conn.execute(
            "UPDATE chatlog_groups SET ai_off=?, ai_off_by=?, ai_off_at=? WHERE channel=? AND chat_id=?",
            (1 if off else 0, by if off else "", stamp if off else "", channel, chat_id))
    return bool(cur.rowcount)


# ── 会议索引 CRUD ─────────────────────────────────────────

_MEETING_JSON_FIELDS = ("participants", "missing", "inferred", "warnings", "routing_history")


def _meeting_row(row) -> dict | None:
    if not row:
        return None
    item = dict(row)
    for field in _MEETING_JSON_FIELDS:
        try:
            item[field] = _json.loads(item.get(field) or "[]")
        except (TypeError, ValueError):
            item[field] = []
    return item


def get_meeting(meeting_id: int, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM meetings WHERE id=?", (meeting_id,)).fetchone()
    return _meeting_row(row)


def _meeting_source_row(row) -> dict:
    item = dict(row)
    try:
        item["report"] = _json.loads(item.get("report") or "{}")
    except (TypeError, ValueError):
        item["report"] = {}
    return item


def get_meeting_source(source_id: int) -> dict | None:
    with closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM meeting_sources WHERE id=?", (source_id,)).fetchone()
    return _meeting_source_row(row) if row else None


def _meeting_sources(conn, meeting_id: int) -> list[dict]:
    return [_meeting_source_row(row) for row in conn.execute(
        "SELECT * FROM meeting_sources WHERE meeting_id=? ORDER BY id", (meeting_id,)
    )]


def list_meeting_sources(meeting_id: int, *, conn=None) -> list[dict]:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        return _meeting_sources(conn, meeting_id)


def _meeting_items(conn, meeting_id: int) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT * FROM meeting_items WHERE meeting_id=? ORDER BY kind, id", (meeting_id,)
    )]


def meeting_decisions(project: str, since: str) -> list[dict]:
    """这个项目某天以来的会议定下的事（会议记录里的决议），新的在前。"""
    with closing(get_conn()) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT i.text, m.day FROM meeting_items i JOIN meetings m ON m.id=i.meeting_id"
            " WHERE i.kind='decision' AND m.project=? AND m.day>=? ORDER BY m.day DESC, i.id DESC", (project, since))]


def list_meeting_items(meeting_id: int, *, conn=None) -> list[dict]:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        return _meeting_items(conn, meeting_id)


def meeting_speakers(conn, meeting_id: int) -> list[str]:
    """Named speakers in a meeting's indexed transcripts, in order of first appearance."""
    return _meeting_speakers(conn, [meeting_id])[meeting_id]


def _meeting_speakers(conn, meeting_ids: list[int]) -> dict[int, list[str]]:
    speakers = defaultdict(list)
    if meeting_ids:
        for row in conn.execute(
                "SELECT s.meeting_id, l.name, MIN(l.source_id) first_source, MIN(l.seq) first_seq FROM meeting_lines l"
                f" JOIN meeting_sources s ON s.id=l.source_id WHERE s.meeting_id IN ({','.join('?' for _ in meeting_ids)})"
                " AND l.name!='' GROUP BY s.meeting_id, l.name ORDER BY s.meeting_id, first_source, first_seq",
                meeting_ids):
            speakers[row["meeting_id"]].append(row["name"])
    return speakers


def list_meetings_for_user(user: dict, date_from: str = "", date_to: str = "",
                           limit: int = 50) -> list[dict]:
    clauses, params = _meeting_lookup_filters(user, date_from, date_to, indexed=False)
    params.append(max(1, min(100, int(limit))))
    with closing(get_conn()) as conn:
        rows = conn.execute(
            "SELECT m.*,"
            " (SELECT COUNT(*) FROM meeting_items i WHERE i.meeting_id=m.id AND i.kind='decision') decisions_count,"
            " (SELECT COUNT(*) FROM meeting_items i WHERE i.meeting_id=m.id AND i.kind='action') actions_count,"
            " (SELECT COUNT(*) FROM meeting_lines l WHERE l.source_id=m.transcript_source_id) transcript_lines"
            f" FROM meetings m WHERE {' AND '.join(clauses)}"
            " ORDER BY m.start DESC, m.id DESC LIMIT ?",
            params,
        ).fetchall()
    return [_meeting_row(r) for r in rows]


def can_view_meeting(user: dict, meeting_id: int) -> bool:
    with closing(get_conn()) as conn:
        return _select_meeting(conn, meeting_id, user or {}) is not None


def _select_meeting(conn, meeting_id: int, visible_to: dict | None, *, indexed: bool = False):
    predicate, params = access.visible_items_sql(visible_to, "m") if visible_to is not None else ("1", [])
    if indexed:
        predicate = f"({predicate}) AND m.status='active'"
    return conn.execute(
        f"SELECT m.* FROM meetings m WHERE m.id=? AND ({predicate})", [meeting_id, *params]
    ).fetchone()


@contextmanager
def transaction(*, write: bool = False):
    """A connection with an explicit transaction; write=True takes the write lock up front."""
    with closing(get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield conn


meeting_transaction = transaction


def get_meeting_details(meeting_id: int, *, visible_to: dict | None = None,
                        indexed: bool = False, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else meeting_transaction() as conn:
        meeting = _meeting_row(_select_meeting(conn, meeting_id, visible_to, indexed=indexed))
        if not meeting:
            return None
        sources = _meeting_sources(conn, meeting_id)
        items = _meeting_items(conn, meeting_id)
        row = conn.execute(
            "SELECT COUNT(*), coalesce(SUM(length(text)), 0) FROM meeting_lines WHERE source_id=?",
            (meeting.get("transcript_source_id"),),
        ).fetchone()
    meeting["sources"] = sources
    meeting["items"] = items
    meeting["transcript_chars"] = row[1]
    meeting["counts"] = {
        "decisions": sum(i["kind"] == "decision" for i in items),
        "actions": sum(i["kind"] == "action" for i in items),
        "transcript_lines": row[0],
    }
    return meeting


def _matches_names(column: str, names: set[str], params: list) -> str:
    params.extend(sorted(names))
    return f"{column} COLLATE NOCASE IN ({','.join('?' for _ in names)})"


def _meeting_lookup_filters(user, date_from, date_to, project="", *, indexed=True):
    predicate, params = access.visible_items_sql(user, "m")
    clauses = [predicate, "m.status='active'" if indexed else "m.status!='archived'"]
    for column, op, value in (("day", ">=", date_from), ("day", "<=", date_to), ("project", "=", project)):
        if value:
            clauses.append(f"m.{column}{op}?")
            params.append(value)
    return clauses, params


def _like_term(term: str) -> str:
    return "%" + term.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


def _line_terms(terms, params, alias="l"):
    params.extend(_like_term(term) for term in terms)
    return [f"{alias}.text LIKE ? ESCAPE '!'" for _ in terms]


def search_meetings(conn, user: dict, *, date_from: str = "", date_to: str = "", project: str = "",
                    category: str = "", terms: list[str], in_transcript: bool,
                    owners: set[str], participants: set[str]) -> list[dict]:
    clauses, params = _meeting_lookup_filters(user, date_from, date_to, project)
    if category:
        clauses.append("m.category=?")
        params.append(category)
    if owners:
        owner = _matches_names("i.owner", owners, params)
        clauses.append(f"EXISTS (SELECT 1 FROM meeting_items i WHERE i.meeting_id=m.id AND i.kind='action' AND {owner})")
    if participants:
        participant = _matches_names("json_extract(p.value, '$.name')", participants, params)
        clauses.append(f"EXISTS (SELECT 1 FROM json_each(m.participants) p WHERE {participant})")
    if terms:
        metadata = []
        for term in terms:
            params.extend([_like_term(term)] * 3)
            metadata.append("(m.title LIKE ? ESCAPE '!' OR m.summary LIKE ? ESCAPE '!' OR EXISTS "
                            "(SELECT 1 FROM meeting_items i WHERE i.meeting_id=m.id AND i.text LIKE ? ESCAPE '!'))")
        keyword = "(" + " AND ".join(metadata) + ")"
        if in_transcript:
            match = " AND ".join(_line_terms(terms, params))
            keyword += (" OR EXISTS (SELECT 1 FROM meeting_sources s JOIN meeting_lines l ON l.source_id=s.id"
                        f" WHERE s.meeting_id=m.id AND s.superseded_by IS NULL AND {match})")
        clauses.append(f"({keyword})")
    return [dict(row) for row in conn.execute(
        f"SELECT m.id, m.title, m.day, m.transcript_source_id FROM meetings m"
        f" WHERE {' AND '.join(clauses)} ORDER BY m.start DESC, m.id DESC",
        params,
    )]


def meeting_transcript_hits(conn, meeting_id: int, preferred_source: int | None, terms: list[str]) -> list[dict]:
    params = [meeting_id]
    match = " AND ".join(_line_terms(terms, params))
    rows = conn.execute(
        "SELECT l.ts, l.name, l.speaker, l.text, l.source_id FROM meeting_lines l"
        " JOIN meeting_sources s ON s.id=l.source_id"
        f" WHERE s.meeting_id=? AND s.superseded_by IS NULL AND {match}"
        " ORDER BY (s.id=?) DESC, s.id, l.seq",
        [*params, preferred_source],
    )
    hits, seen = [], set()
    for row in rows:
        key = (row["ts"], row["name"] or row["speaker"], row["text"])
        if key not in seen:
            seen.add(key)
            hits.append(dict(row))
            if len(hits) == 5:
                break
    return hits


def read_meeting_lines(conn, source_id: int, *, terms: list[str], speakers: set[str],
                       from_time: int | None, to_time: int | None) -> list[dict]:
    params = []
    clauses = _line_terms(terms, params)
    if speakers:
        name = _matches_names("l.name", speakers, params)
        speaker = _matches_names("l.speaker", speakers, params)
        clauses.append(f"({name} OR {speaker})")
    for op, value in ((">=", from_time), ("<=", to_time)):
        if value is not None:
            clauses.append(f"l.ts{op}?")
            params.append(value)
    match = " AND ".join(clauses) or "1"
    if terms:
        sql = ("WITH hits AS (SELECT seq FROM meeting_lines l WHERE l.source_id=?"
               f" AND {match}) SELECT l.* FROM meeting_lines l WHERE l.source_id=?"
               " AND EXISTS (SELECT 1 FROM hits h WHERE l.seq BETWEEN h.seq-2 AND h.seq+2) ORDER BY l.seq")
        params = [source_id, *params, source_id]
    else:
        sql = f"SELECT l.* FROM meeting_lines l WHERE l.source_id=? AND {match} ORDER BY l.seq"
        params = [source_id, *params]
    return [dict(row) for row in conn.execute(sql, params)]


def count_my_pending_meetings(conn, user: dict) -> int:
    predicate, params = access.visible_items_sql(user, "m")
    return conn.execute(
        f"SELECT COUNT(*) FROM meetings m WHERE ({predicate}) AND m.status='unassigned' AND m.uploader=?",
        [*params, user["open_id"]],
    ).fetchone()[0]


def get_visible_meeting_action(conn, user: dict, item_id: int) -> dict | None:
    predicate, params = access.visible_items_sql(user, "m")
    row = conn.execute(
        "SELECT i.*, m.project, m.visibility FROM meeting_items i JOIN meetings m ON m.id=i.meeting_id"
        f" WHERE i.id=? AND i.kind='action' AND m.status='active' AND ({predicate})", [item_id, *params],
    ).fetchone()
    return dict(row) if row else None


def set_meeting_action_todo(conn, item_id: int, todo_id: int | None) -> None:
    conn.execute("UPDATE meeting_items SET todo_id=? WHERE id=?", (todo_id, item_id))


def candidate_status(project: str, fingerprint: str, *, conn=None) -> str | None:
    """The newest candidate with this fingerprint: its status, or None when there is none."""
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = find_candidate(conn, project, fingerprint)
    return row["status"] if row else None


def set_meeting_route(meeting_id: int, *, project: str = "", visibility: str = "project",
                      status: str = "active", routed_by: str, reason: str,
                      actor: str = "", only_unassigned: bool = False,
                      visible_to: dict | None = None, conn=None, at: str | None = None,
                      detail: dict | None = None) -> dict | None:
    """Update assignment and append one entry to its audit history in the same transaction.

    `detail` (optional) is what the routing rules saw, kept only in the history entry."""
    with nullcontext(conn) if conn is not None else meeting_transaction(write=True) as conn:
        current = _meeting_row(_select_meeting(conn, meeting_id, visible_to))
        if not current:
            return None
        if only_unassigned and (current["status"] != "unassigned" or current["visibility"] == "personal"):
            return None
        history = current["routing_history"]
        history.append({
            "project": project,
            "visibility": visibility,
            "status": status,
            "routed_by": routed_by,
            "reason": reason,
            "actor": actor,
            "at": at or datetime.now(SHANGHAI).isoformat(timespec="seconds"),
            **({"detail": detail} if detail else {}),
        })
        conn.execute(
            "UPDATE meetings SET project=?, visibility=?, status=?, routed_by=?, routing_reason=?,"
            " routing_history=?, updated_at=datetime('now','localtime') WHERE id=?",
            (project, visibility, status, routed_by, reason,
             _json.dumps(history, ensure_ascii=False), meeting_id),
        )
        return _meeting_row(_select_meeting(conn, meeting_id, None))


def mark_meeting(meeting_id: int, *, conn=None, **fields) -> None:
    """记会议的后台进度（sorting_notified_at、suggested_at）。值给 None 表示记成现在。"""
    allowed = ("sorting_notified_at", "suggested_at")
    unknown = set(fields) - set(allowed)
    if unknown or not fields:
        raise ValueError(f"meetings 进度字段：{'、'.join(sorted(unknown)) or '未给'}")
    stamp = datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
    values = [stamp if v is None else v for v in fields.values()]
    sql = f"UPDATE meetings SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?"
    if conn is not None:          # 调用方的事务里，不在这里提交
        conn.execute(sql, (*values, meeting_id))
        return
    with closing(get_conn()) as conn, conn:
        conn.execute(sql, (*values, meeting_id))


def meetings_awaiting_sorting_notice(since: str, *, limit: int = 50) -> list[int]:
    """待分拣、卡还没发出的会议（since 之后建的），旧的在前。重启时补跑分拣用。"""
    with closing(get_conn()) as conn:
        return [row[0] for row in conn.execute(
            "SELECT id FROM meetings WHERE status='unassigned' AND visibility!='personal'"
            " AND sorting_notified_at='' AND created_at>=? ORDER BY id LIMIT ?", (since, limit))]


def filed_meetings(uploader: str, routed_by: list[str], since: str, until: str) -> list[dict]:
    """这个人上传的会议里，(since, until] 之间登记、由系统自己归到项目的（routed_by 是哪几种归法）：id、title、project。"""
    with closing(get_conn()) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id, title, project FROM meetings WHERE status='active' AND visibility='project' AND uploader=?"
            f" AND routed_by IN ({','.join('?' * len(routed_by))}) AND created_at>? AND created_at<=? ORDER BY id",
            (uploader, *routed_by, since, until))]


def unsorted_meetings(uploader: str, since: str, *, limit: int = 20) -> list[int]:
    """这个人上传的、还没归到项目的会议（since 之后建的），新的在前。"""
    with closing(get_conn()) as conn:
        return [row[0] for row in conn.execute(
            "SELECT id FROM meetings WHERE status='unassigned' AND visibility!='personal'"
            " AND uploader=? AND created_at>=? ORDER BY id DESC LIMIT ?", (uploader, since, limit))]


def claim_meeting_for_suggestions() -> dict | None:
    """取一场还没跑 AI 建议的项目会议，同时记上 suggested_at（先占住，失败也不反复重跑）。"""
    stamp = datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
    with closing(get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, project FROM meetings WHERE status='active' AND visibility='project' AND project!=''"
            " AND suggested_at='' ORDER BY id LIMIT 1").fetchone()
        if not row:
            return None
        conn.execute("UPDATE meetings SET suggested_at=? WHERE id=?", (stamp, row["id"]))
        return dict(row)


def pending_candidates_from(conn, origin: str, origin_ref: str) -> list[dict]:
    """某个来源（如会议 M12）还没人审的建议。"""
    return [dict(row) for row in conn.execute(
        "SELECT id, project FROM candidates WHERE origin=? AND origin_ref=? AND status='pending'",
        (origin, origin_ref))]


def project_meeting_people(conn, projects: list[str], since: str, until: str, limit: int = 500) -> list[dict]:
    """Recent meetings filed under these projects, newest first, with the names in them.

    Only active project meetings count (not personal, unsorted or ignored ones), held on days since..until.
    Each row: id, project, title, day, routed_by, participants (as stored), speakers (named transcript speakers),
    owners (action owners)."""
    if not projects:
        return []
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        rows = [_meeting_row(row) for row in conn.execute(
            "SELECT id, project, title, day, routed_by, participants FROM meetings"
            " WHERE status='active' AND visibility='project'"
            f" AND project IN ({','.join('?' for _ in projects)}) AND day>=? AND day<=?"
            " ORDER BY start DESC, id DESC LIMIT ?", [*projects, since, until, limit])]
        if not rows:
            return []
        ids = [row["id"] for row in rows]
        speakers, owners = _meeting_speakers(conn, ids), defaultdict(list)
        for row in conn.execute(
                "SELECT DISTINCT meeting_id, owner FROM meeting_items"
                f" WHERE meeting_id IN ({','.join('?' for _ in ids)}) AND kind='action' AND owner!=''", ids):
            owners[row["meeting_id"]].append(row["owner"])
    for row in rows:
        row.update(speakers=speakers[row["id"]], owners=owners[row["id"]])
    return rows


def project_owner_names(conn, projects: list[str]) -> list[dict]:
    """Distinct (project, owner) of open todos and active facts in these projects."""
    if not projects:
        return []
    marks = ",".join("?" for _ in projects)
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        return [dict(row) for row in conn.execute(
            f"SELECT project, owner FROM todos WHERE project IN ({marks}) AND status='open' AND owner!=''"
            f" UNION SELECT project, owner FROM facts WHERE project IN ({marks}) AND status='active' AND owner!=''",
            [*projects, *projects])]


def find_duplicate_meeting_source(conn, *, content_hash: str, uploader: str, visibility: str) -> dict | None:
    """同样内容已登记过（不论哪个工具生成、从哪里送来）。私人资料只和本人的比。"""
    row = conn.execute(
        "SELECT s.id source_id, s.meeting_id, m.project, m.visibility, m.status meeting_status,"
        " 0 blocked FROM meeting_sources s JOIN meetings m ON m.id=s.meeting_id"
        " WHERE s.content_sha256=?"
        " AND (m.uploader=? OR (m.visibility!='personal' AND ?!='personal'))"
        " ORDER BY s.id LIMIT 1", (content_hash, uploader, visibility),
    ).fetchone()
    return dict(row) if row else None


def find_linked_meeting_source(conn, *, token: str, audio: str, uploader: str, visibility: str) -> dict | None:
    clauses, params = [], []
    for column, value in (("minute_token", token), ("audio_sha256", audio)):
        if value:
            clauses.append(f"s.{column}=?")
            params.append(value)
    if not clauses:
        return None
    row = conn.execute(
        "SELECT s.*, m.project, m.visibility, m.status meeting_status,"
        " ((m.visibility='personal' AND m.uploader!=?) OR"
        " (?='personal' AND m.visibility!='personal' AND (m.status!='unassigned' OR m.uploader!=?)))"
        " AS blocked FROM meeting_sources s JOIN meetings m ON m.id=s.meeting_id"
        f" WHERE {' OR '.join(clauses)}"
        " ORDER BY blocked, (s.superseded_by IS NULL) DESC, s.id DESC LIMIT 1",
        [uploader, visibility, uploader, *params],
    ).fetchone()
    return dict(row) if row else None


def next_meeting_source_id(conn) -> int:
    return conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM meeting_sources").fetchone()[0]


def list_meeting_source_paths(conn) -> list[dict]:
    return [dict(row) for row in conn.execute("SELECT path, location FROM meeting_sources")]


def create_meeting(conn, uploader: str) -> int:
    return conn.execute(
        "INSERT INTO meetings(id,uploader) SELECT COALESCE(MAX(id),0)+1,? FROM meetings", (uploader,)
    ).lastrowid


def insert_meeting_source(conn, *, source_id: int, meeting_id: int, channel: str, token: str,
                          content_hash: str, location: str, path: str, uploader: str,
                          received_at: str, report: dict, transport: str = "") -> int | None:
    previous = conn.execute(
        "SELECT id, version FROM meeting_sources WHERE meeting_id=? AND channel=?"
        " AND minute_token=? AND superseded_by IS NULL ORDER BY id DESC LIMIT 1",
        (meeting_id, channel, token),
    ).fetchone() if token else None
    version = int(previous["version"] or 1) + 1 if previous else 1
    conn.execute(
        "INSERT INTO meeting_sources(id,meeting_id,channel,minute_token,content_sha256,location,path,"
        " uploader,version,received_at,report,transport) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (source_id, meeting_id, channel, token, content_hash, location, path, uploader, version,
         received_at, _json.dumps(report, ensure_ascii=False), transport),
    )
    if previous:
        conn.execute("UPDATE meeting_sources SET superseded_by=? WHERE id=?", (source_id, previous["id"]))
        return previous["id"]
    return None


def update_meeting_source(conn, source_id: int, *, producer: str, artifact: str, minute_url: str,
                          minute_token: str, audio_sha256: str, report: dict) -> None:
    conn.execute(
        "UPDATE meeting_sources SET producer=?, artifact=?, minute_url=?, minute_token=?,"
        " audio_sha256=?, report=? WHERE id=?",
        (producer, artifact, minute_url, minute_token, audio_sha256, _json.dumps(report, ensure_ascii=False), source_id),
    )


def replace_meeting_index(conn, meeting_id: int, *, fields: dict, items: list[tuple], lines: list[tuple]) -> None:
    conn.execute("DELETE FROM meeting_items WHERE meeting_id=?", (meeting_id,))
    conn.execute(
        "DELETE FROM meeting_lines WHERE source_id IN (SELECT id FROM meeting_sources WHERE meeting_id=?)",
        (meeting_id,),
    )
    conn.executemany(
        "INSERT INTO meeting_items(meeting_id,source_id,kind,owner,due,text,done,todo_id) VALUES(?,?,?,?,?,?,?,?)",
        items,
    )
    conn.executemany("INSERT INTO meeting_lines(source_id,seq,ts,speaker,name,text) VALUES(?,?,?,?,?,?)", lines)
    conn.execute(
        'UPDATE meetings SET title=:title, start=:start, "end"=:end, day=:day, category=:category,'
        ' participants=:participants, summary=:summary, transcript_source_id=:transcript_source_id,'
        ' missing=:missing, inferred=:inferred, warnings=:warnings, updated_at=datetime(\'now\',\'localtime\')'
        ' WHERE id=:id',
        {"id": meeting_id, **fields, **{
            field: _json.dumps(fields[field], ensure_ascii=False)
            for field in ("participants", "missing", "inferred", "warnings")
        }},
    )


def meeting_ids_and_source_count(conn) -> tuple[list[int], int]:
    ids = [row[0] for row in conn.execute("SELECT id FROM meetings ORDER BY id")]
    return ids, conn.execute("SELECT COUNT(*) FROM meeting_sources").fetchone()[0]


# ── 系统统计 ──────────────────────────────────────────────

def get_system_stats(projects: list[str] | None = None) -> dict:
    """后台概览。projects 为 None 时统计全部；给了项目清单（PM）时只统计这些项目，会话数是全局的，不给。"""
    if projects is None:
        scope, args, users_scope, users_args = "1=1", [], "1=1", []
    else:
        marks = ",".join("?" * len(projects)) or "NULL"
        scope, args = f"project IN ({marks})", list(projects)
        users_scope = f"(project IN ({marks}) OR open_id IN (SELECT open_id FROM user_projects WHERE project IN ({marks})))"
        users_args = [*projects, *projects]
    with get_conn() as conn:
        user_rows = conn.execute(
            f"SELECT role, status, COUNT(*) as cnt FROM users WHERE {users_scope} GROUP BY role, status", users_args
        ).fetchall()
        project_count = conn.execute(
            f"SELECT COUNT(*) FROM projects WHERE active=1 AND {scope.replace('project IN', 'name IN')}", args
        ).fetchone()[0]
        fact_rows = conn.execute(
            f"SELECT type, COUNT(*) as cnt FROM facts WHERE status='active' AND {scope} GROUP BY type", args
        ).fetchall()
        todo_rows = conn.execute(
            f"SELECT status, COUNT(*) as cnt FROM todos WHERE {scope} GROUP BY status", args
        ).fetchall()
        review_row = conn.execute(
            f"SELECT created_at FROM project_reports WHERE kind='review' AND status='ok' AND {scope}"
            " ORDER BY id DESC LIMIT 1", args
        ).fetchone()
        if projects is None:
            conv_chat_count = conn.execute(
                "SELECT COUNT(DISTINCT chat_id) FROM conversations"
            ).fetchone()[0]
            conv_msg_count = conn.execute(
                "SELECT COUNT(*) FROM conversations"
            ).fetchone()[0]
        else:
            conv_chat_count = conv_msg_count = None
    return {
        "users": [dict(r) for r in user_rows],
        "project_count": project_count,
        "facts": [dict(r) for r in fact_rows],
        "todos": [dict(r) for r in todo_rows],
        "last_review": review_row["created_at"][:10] if review_row else "无",
        "review_mode": get_setting("nightly_review_mode", "report_only"),
        "conv_chat_count": conv_chat_count,
        "conv_msg_count": conv_msg_count,
    }


# ── 温故知新：待审队列 candidates ──────────────────────────────
# 业务规则在 candidates.py；这里只放 SQL。时间列为 UTC（CURRENT_TIMESTAMP 格式）。

def _candidate_row(row) -> dict | None:
    if not row:
        return None
    item = dict(row)
    item["payload"] = _json.loads(item.get("payload") or "{}")
    return item


def insert_candidate(conn, *, project: str, origin: str, origin_ref: str, op: str, target_type: str,
                     payload: dict, reason: str, fingerprint: str, requested_by: str = "",
                     batch: str = "", target_id: int | None = None) -> int | None:
    """Returns the new id, or None when the same (project, fingerprint, batch) already exists."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO candidates(project,origin,origin_ref,op,target_type,target_id,payload,reason,"
        "fingerprint,requested_by,batch) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (project, origin, origin_ref, op, target_type, target_id, _json.dumps(payload, ensure_ascii=False),
         reason, fingerprint, requested_by, batch),
    )
    return cur.lastrowid if cur.rowcount else None


def find_candidate(conn, project: str, fingerprint: str, *, statuses: tuple[str, ...] = ()) -> dict | None:
    """The newest candidate with this fingerprint in any batch, optionally limited to some statuses."""
    sql = "SELECT * FROM candidates WHERE project=? AND fingerprint=?"
    params: list = [project, fingerprint]
    if statuses:
        sql += f" AND status IN ({','.join('?' * len(statuses))})"
        params.extend(statuses)
    return _candidate_row(conn.execute(sql + " ORDER BY id DESC LIMIT 1", params).fetchone())


def get_candidate(candidate_id: int, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        return _candidate_row(conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone())


def get_candidates(ids: list[int], *, conn=None) -> list[dict]:
    """Candidates in the order of ids; unknown ids are skipped."""
    if not ids:
        return []
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        rows = conn.execute(f"SELECT * FROM candidates WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
    found = {row["id"]: _candidate_row(row) for row in rows}
    return [found[i] for i in ids if i in found]


def list_candidates(*, projects: list[str] | None = None, status: str | None = "pending",
                    batch: str | None = None, origin_ref: str | None = None, background: bool = False,
                    unpushed: bool = False, reviewed_since: str | None = None, origin: str | None = None,
                    created_since: str | None = None, limit: int | None = None, conn=None) -> list[dict]:
    """projects=None means every project; background=True means not tied to a chat card (batch='')."""
    clauses, params = [], []
    if projects is not None:
        if not projects:
            return []
        clauses.append(f"project IN ({','.join('?' * len(projects))})")
        params.extend(projects)
    if status:
        clauses.append("status=?")
        params.append(status)
    if batch is not None:
        clauses.append("batch=?")
        params.append(batch)
    if origin_ref is not None:
        clauses.append("origin_ref=?")
        params.append(origin_ref)
    if background:
        clauses.append("batch=''")
    if unpushed:
        clauses.append("pushed_at IS NULL")
    if reviewed_since:
        clauses.append("reviewed_at>=?")
        params.append(reviewed_since)
    if origin is not None:
        clauses.append("origin=?")
        params.append(origin)
    if created_since:
        clauses.append("created_at>=?")
        params.append(created_since)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"SELECT * FROM candidates {where} ORDER BY id"
    if limit:
        sql += f" LIMIT {int(limit)}"
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        return [_candidate_row(row) for row in conn.execute(sql, params).fetchall()]


def decided_on(target_type: str, target_id: int) -> list[dict]:
    """对这一条做过决定的建议（同意的、不要的），新的在前。"""
    with closing(get_conn()) as conn:
        return [_candidate_row(row) for row in conn.execute(
            "SELECT * FROM candidates WHERE target_type=? AND target_id=? AND status IN ('approved', 'ignored')"
            " ORDER BY reviewed_at DESC, id DESC", (target_type, target_id))]


def told_nobody(projects: list[str], since: str) -> list[dict]:
    """系统自己改的（reviewer 是 system:quiet）、还没告诉过人的，旧的在前。"""
    if not projects:
        return []
    with closing(get_conn()) as conn:
        return [_candidate_row(row) for row in conn.execute(
            f"SELECT * FROM candidates WHERE project IN ({','.join('?' * len(projects))}) AND status='approved'"
            " AND reviewer='system:quiet' AND pushed_at IS NULL AND reviewed_at>=? ORDER BY reviewed_at, id", (*projects, since))]


def latest_candidate_batch(origin_ref: str) -> str:
    with closing(get_conn()) as conn:
        row = conn.execute(
            "SELECT batch FROM candidates WHERE origin_ref=? AND batch!='' ORDER BY id DESC LIMIT 1", (origin_ref,),
        ).fetchone()
    return row["batch"] if row else ""


def finish_candidate(conn, candidate_id: int, status: str, *, reviewer: str,
                     target_id: int | None = None, error: str = "") -> None:
    conn.execute(
        "UPDATE candidates SET status=?, reviewer=?, reviewed_at=CURRENT_TIMESTAMP,"
        " target_id=COALESCE(?, target_id), error=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (status, reviewer, target_id, error[:500], candidate_id),
    )


def amend_candidate(conn, candidate_id: int, payload: dict) -> None:
    """The reviewer changed the content before approving: keep what was approved. The fingerprint stays, so the
    change as first proposed is still remembered as handled."""
    conn.execute("UPDATE candidates SET payload=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                 (_json.dumps(payload, ensure_ascii=False), candidate_id))


def revive_candidate(conn, candidate_id: int, *, origin: str, origin_ref: str, payload: dict, reason: str) -> None:
    """Put a change nobody decided on (expired, failed) back into the queue, as newly proposed by this source."""
    conn.execute(
        "UPDATE candidates SET status='pending', origin=?, origin_ref=?, payload=?, reason=?, error='', reviewer='',"
        " reviewed_at=NULL, pushed_at=NULL, created_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (origin, origin_ref, _json.dumps(payload, ensure_ascii=False), reason, candidate_id))


def mark_candidates_pushed(ids: list[int], at: str) -> None:
    if not ids:
        return
    with _write_connection() as conn:
        conn.execute(
            f"UPDATE candidates SET pushed_at=?, updated_at=CURRENT_TIMESTAMP"
            f" WHERE id IN ({','.join('?' * len(ids))}) AND pushed_at IS NULL", [at, *ids],
        )


def last_candidate_push(project: str) -> str | None:
    with closing(get_conn()) as conn:
        row = conn.execute("SELECT MAX(pushed_at) AS at FROM candidates WHERE project=?", (project,)).fetchone()
    return row["at"] if row else None


def projects_with_unpushed_candidates() -> list[str]:
    with closing(get_conn()) as conn:
        return [row["project"] for row in conn.execute(
            "SELECT DISTINCT project FROM candidates WHERE status='pending' AND batch='' AND pushed_at IS NULL"
            " ORDER BY project")]


def expire_candidates(before: str) -> int:
    """Pending candidates created, or last mentioned again (reconcile.note_again), before `before` (UTC) become expired."""
    with _write_connection() as conn:
        return conn.execute(
            "UPDATE candidates SET status='expired', updated_at=CURRENT_TIMESTAMP"
            " WHERE status='pending' AND COALESCE(json_extract(payload, '$.seen_at'), created_at)<?", (before,),
        ).rowcount


def list_unlinked_meeting_actions(project: str, *, conn=None) -> list[dict]:
    """Open action items of a project's shared meetings that have no todo yet."""
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT i.id, i.meeting_id, i.owner, i.due, i.text, m.title, m.day FROM meeting_items i"
            " JOIN meetings m ON m.id=i.meeting_id"
            " WHERE m.project=? AND m.status='active' AND m.visibility='project'"
            " AND i.kind='action' AND i.done=0 AND i.todo_id IS NULL ORDER BY m.day, i.id", (project,))]


def find_meeting_actions(conn, meeting_id: int, *, owner: str, due: str, text: str) -> list[dict]:
    """Current action items of a meeting with these fields (item ids change when the index is rebuilt)."""
    return [dict(row) for row in conn.execute(
        "SELECT * FROM meeting_items WHERE meeting_id=? AND kind='action' AND owner=? AND due=? AND text=?"
        " ORDER BY (todo_id IS NULL) DESC, id", (meeting_id, owner, due, text))]


def get_meeting_item(item_id: int, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM meeting_items WHERE id=?", (item_id,)).fetchone()
    return dict(row) if row else None


# ── 温故知新第 2 阶段：资料登记 ─────────────────────────────────────

_SOURCE_JSON = ("segments", "absorbed_segments")


def _source_row(row) -> dict:
    item = dict(row)
    for key in _SOURCE_JSON:
        try:
            item[key] = _json.loads(item[key] or "[]")
        except ValueError:
            item[key] = []
    return item


def list_source_items(project: str, kind: str = "file", *, conn=None) -> list[dict]:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        return [_source_row(r) for r in conn.execute(
            "SELECT * FROM source_items WHERE project=? AND kind=? ORDER BY ref", (project, kind))]


def save_source_item(conn, project: str, kind: str, ref: str, **fields) -> None:
    """Insert or update one registered material; JSON columns take lists."""
    values = {k: _json.dumps(v, ensure_ascii=False) if k in _SOURCE_JSON else v for k, v in fields.items()}
    columns = ", ".join(values)
    marks = ", ".join("?" * len(values))
    updates = ", ".join(f"{k}=excluded.{k}" for k in values)
    conn.execute(
        f"INSERT INTO source_items(project, kind, ref, {columns}) VALUES(?, ?, ?, {marks})"
        f" ON CONFLICT(project, kind, ref) DO UPDATE SET {updates}",
        (project, kind, ref, *values.values()))


def set_source_status(conn, ids: list[int], status: str, *, at: str) -> None:
    if ids:
        marks = ",".join("?" * len(ids))
        conn.execute(f"UPDATE source_items SET status=?, changed_at=?, scanned_at=? WHERE id IN ({marks})",
                     (status, at, at, *ids))


def add_source_scan(project: str, **fields) -> None:
    with closing(get_conn()) as conn, conn:
        columns = ", ".join(fields)
        conn.execute(f"INSERT INTO source_scans(project, {columns}) VALUES(?, {', '.join('?' * len(fields))})",
                     (project, *fields.values()))


def list_source_scans(project: str, since: str) -> list[dict]:
    with closing(get_conn()) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM source_scans WHERE project=? AND started_at>=? ORDER BY started_at", (project, since))]


def last_source_scan(project: str) -> dict | None:
    with closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM source_scans WHERE project=? ORDER BY id DESC LIMIT 1", (project,)).fetchone()
    return dict(row) if row else None


# ── 事情跟到底（tracking.py）：文件登记、线索、每个项目的检查情况 ─────────────────

def workspace_files(project: str) -> dict[str, tuple[int, float, str]]:
    """{路径: (大小, 修改时间, 第一次看到这个版本的时间)}。"""
    with closing(get_conn()) as conn:
        return {row["path"]: (row["size"], row["mtime"], row["seen_at"]) for row in conn.execute(
            "SELECT path, size, mtime, seen_at FROM workspace_files WHERE project=?", (project,))}


def save_workspace_files(project: str, changed: list[tuple[str, int, float, str]], removed: list[str]) -> None:
    if not changed and not removed:
        return
    with transaction(write=True) as conn:
        conn.executemany("INSERT OR REPLACE INTO workspace_files(project, path, size, mtime, seen_at) VALUES(?,?,?,?,?)",
                         [(project, *row) for row in changed])
        conn.executemany("DELETE FROM workspace_files WHERE project=? AND path=?", [(project, path) for path in removed])


def _clue_row(row) -> dict:
    return {**dict(row), "detail": _json.loads(row["detail"] or "{}")}


def list_clues(project: str, *, verdict: str | None = None) -> list[dict]:
    with closing(get_conn()) as conn:
        return [_clue_row(row) for row in conn.execute(
            "SELECT * FROM clues WHERE project=?" + (" AND verdict=?" if verdict is not None else "") + " ORDER BY id",
            (project,) if verdict is None else (project, verdict))]


def save_clue(project: str, target_type: str, target_id: int, ref: str, *, at: str, detail: dict, verdict: str,
              candidate_id: int | None = None) -> None:
    with closing(get_conn()) as conn, conn:
        conn.execute(
            "INSERT INTO clues(project, target_type, target_id, ref, at, detail, verdict, candidate_id)"
            " VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(project, target_type, target_id, ref) DO UPDATE SET"
            " at=excluded.at, detail=excluded.detail, verdict=excluded.verdict, candidate_id=excluded.candidate_id",
            (project, target_type, target_id, ref, at, _json.dumps(detail, ensure_ascii=False), verdict, candidate_id))


def activity_rows(project: str, *, since_utc: str, since_local: str, routed_by: list[str]) -> dict:
    """后台运行记录（activity.py）要的原始行：这个项目从 since 起读资料、整理、发消息、自动记上、归会议各做了什么。"""
    with closing(get_conn()) as conn:
        def rows(sql: str, *params) -> list[dict]:
            return [dict(row) for row in conn.execute(sql, params)]

        def changes(where: str) -> list[dict]:
            return [_candidate_row(row) for row in conn.execute(
                "SELECT c.*, (SELECT MIN(k.at) FROM clues k WHERE k.candidate_id=c.id) AS seen FROM candidates c"
                f" WHERE c.project=? AND {where} ORDER BY c.id", (project, since_utc))]

        return {
            "runs": rows("SELECT * FROM absorb_runs WHERE project=? AND created_at>=?", project, since_utc),
            "reports": [_report_row(row) for row in conn.execute(
                "SELECT * FROM project_reports WHERE project=? AND kind='review' AND created_at>=?", (project, since_local))],
            "briefings": [_briefing_row(row) for row in conn.execute(
                "SELECT * FROM briefings WHERE created_at>=? AND items!='[]'", (since_local,))],
            "automatic": changes("c.status='approved' AND c.reviewer LIKE 'system:%' AND c.reviewed_at>=?"),
            "closings": changes("c.batch='' AND c.pushed_at>=? AND c.reviewer NOT LIKE 'system:%'"),
            "meetings": rows("SELECT id, title, created_at FROM meetings WHERE project=? AND status='active' AND created_at>=?"
                             f" AND routed_by IN ({','.join('?' * len(routed_by))})", project, since_local, *routed_by),
            "outbox": rows("SELECT open_id, kind, preview FROM outbox WHERE created_at>=?", since_local),
            "track": next(iter(rows("SELECT * FROM track_state WHERE project=? AND checked_at!=''", project)), None),
        }


def track_state(project: str) -> dict:
    with closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM track_state WHERE project=?", (project,)).fetchone()
    return dict(row) if row else {"project": project, "checked_at": "", "seconds": 0, "files": 0, "day": "", "calls": 0}


def save_track_state(project: str, **fields) -> None:
    unknown = set(fields) - {"checked_at", "seconds", "files", "day", "calls"}
    if unknown:
        raise ValueError(f"track_state 没有字段：{'、'.join(sorted(unknown))}")
    with closing(get_conn()) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO track_state(project) VALUES(?)", (project,))
        conn.execute(f"UPDATE track_state SET {', '.join(f'{key}=?' for key in fields)} WHERE project=?",
                     (*fields.values(), project))


# ── 温故知新 2b：资料吸收 ─────────────────────────────────────────

_RUN_FIELDS = ("status", "refs", "planned_files", "planned_chars", "include_history", "requested_by", "decided_by",
               "message_id", "day", "pushed_at", "decided_at", "started_at", "finished_at", "calls", "chars",
               "prompt_tokens", "completion_tokens", "files_done", "deferred", "proposed", "confirmed",
               "conflicts", "dropped", "error", "look")


def _absorb_run_row(row) -> dict:
    item = dict(row)
    try:
        item["refs"] = _json.loads(item["refs"] or "[]")
    except ValueError:
        item["refs"] = []
    item["look"] = _json.loads(item["look"]) if item.get("look") else {}
    return item


def _run_values(fields: dict) -> dict:
    unknown = set(fields) - set(_RUN_FIELDS)
    if unknown:
        raise ValueError(f"absorb_runs 没有这些列：{'、'.join(sorted(unknown))}")
    return {k: _json.dumps(v, ensure_ascii=False) if k in ("refs", "look") else v for k, v in fields.items()}


def add_absorb_run(project: str, *, conn=None, **fields) -> int:
    values = _run_values(fields)
    columns = ", ".join(values)
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        return conn.execute(f"INSERT INTO absorb_runs(project, {columns}) VALUES(?, {', '.join('?' * len(values))})",
                            (project, *values.values())).lastrowid


def get_absorb_run(run_id: int, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM absorb_runs WHERE id=?", (run_id,)).fetchone()
    return _absorb_run_row(row) if row else None


def list_absorb_runs(*, project: str | None = None, statuses: tuple[str, ...] = (), limit: int | None = None,
                     conn=None) -> list[dict]:
    clauses, params = [], []
    if project is not None:
        clauses.append("project=?")
        params.append(project)
    if statuses:
        clauses.append(f"status IN ({','.join('?' * len(statuses))})")
        params.extend(statuses)
    sql = "SELECT * FROM absorb_runs" + (" WHERE " + " AND ".join(clauses) if clauses else "") + " ORDER BY id DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        return [_absorb_run_row(r) for r in conn.execute(sql, params)]


def update_absorb_run(run_id: int, *, only_if: tuple[str, ...] = (), conn=None, **fields) -> bool:
    """Change a run; with only_if, only while its status is one of them. Returns whether a row changed, so
    two clicks on the same card (or two cards of the same run) start it once."""
    values = _run_values(fields)
    sql = f"UPDATE absorb_runs SET {', '.join(f'{k}=?' for k in values)} WHERE id=?"
    params = [*values.values(), run_id]
    if only_if:
        sql += f" AND status IN ({','.join('?' * len(only_if))})"
        params.extend(only_if)
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        return conn.execute(sql, params).rowcount > 0


def absorb_usage(project: str, day: str) -> dict:
    """Model calls and material chars this project's absorption has used on a Beijing day."""
    with closing(get_conn()) as conn:
        row = conn.execute("SELECT COALESCE(SUM(calls), 0) AS calls, COALESCE(SUM(chars), 0) AS chars"
                           " FROM absorb_runs WHERE project=? AND day=?", (project, day)).fetchone()
    return {"calls": row["calls"], "chars": row["chars"]}


def mark_verified(table: str, ids: list[int], at: str, *, conn=None) -> None:
    """印证：只刷新 last_verified_at，不动 updated_at（「多久没更新」和「多久没核对」分开算）。"""
    if table not in ("facts", "todos") or not ids:
        return
    marks = ",".join("?" * len(ids))
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        conn.execute(f"UPDATE {table} SET last_verified_at=? WHERE id IN ({marks})", (at, *ids))


def append_note(table: str, row_id: int, text: str, *, conn=None) -> None:
    """Add a dated progress line to a fact's or todo's body (the earlier text stays)."""
    if table not in ("facts", "todos"):
        raise ValueError(table)
    stamp = datetime.now().strftime("%Y-%m-%d")
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        row = conn.execute(f"SELECT body FROM {table} WHERE id=?", (row_id,)).fetchone()
        if row:
            body = (row["body"] or "").rstrip()
            conn.execute(f"UPDATE {table} SET body=?, updated_at=datetime('now','localtime') WHERE id=?",
                         ((body + "\n" if body else "") + f"[{stamp} 进展] {text}", row_id))


def remove_note(table: str, row_id: int, text: str, *, conn=None) -> bool:
    """Take back the newest progress line append_note wrote with this text; False when it is no longer there."""
    if table not in ("facts", "todos"):
        raise ValueError(table)
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        row = conn.execute(f"SELECT body FROM {table} WHERE id=?", (row_id,)).fetchone()
        body = (row["body"] or "") if row else ""
        found = list(re.finditer(r"(?:^|\n)\[\d{4}-\d\d-\d\d 进展\] " + re.escape(text) + r"(?=\n|$)", body))
        if not found:
            return False
        conn.execute(f"UPDATE {table} SET body=?, updated_at=datetime('now','localtime') WHERE id=?",
                     ((body[:found[-1].start()] + body[found[-1].end():]).strip("\n"), row_id))
    return True


# ── 冷启动（P5a）：项目档案、项目干系人、项目级设置 ─────────────────
# 三张表都按项目名存（与台账一致），时间列 UTC。旧逻辑不读它们，回退旧镜像时原样留着。

def _init_coldstart(conn):
    conn.executescript("""
        -- 项目档案：按栏目存，只存人写或确认过的值（栏目声明在 project_profile.py）。value 是 JSON。
        CREATE TABLE IF NOT EXISTS project_profiles (
            project      TEXT NOT NULL,
            key          TEXT NOT NULL,
            value        TEXT NOT NULL,
            source       TEXT NOT NULL DEFAULT 'manual',
            source_ref   TEXT NOT NULL DEFAULT '',
            confirmed_by TEXT NOT NULL DEFAULT '',
            updated_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (project, key)
        );
        -- 档案修改记录，只追加；旧值/新值为 NULL 表示当时没有这一栏。
        CREATE TABLE IF NOT EXISTS project_profile_changes (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            project     TEXT NOT NULL,
            key         TEXT NOT NULL,
            old_value   TEXT,
            new_value   TEXT,
            source      TEXT NOT NULL DEFAULT 'manual',
            source_ref  TEXT NOT NULL DEFAULT '',
            actor       TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_profile_changes ON project_profile_changes(project, key, id);
        -- 项目干系人：人员树里的人（org_units type=person）在某个项目里的角色。停用不删。
        CREATE TABLE IF NOT EXISTS project_people (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            project     TEXT    NOT NULL,
            person_id   INTEGER NOT NULL,
            role        TEXT    NOT NULL,
            side        TEXT    NOT NULL DEFAULT '',
            duty        TEXT    NOT NULL DEFAULT '',
            influence   TEXT    NOT NULL DEFAULT '',
            active      INTEGER NOT NULL DEFAULT 1,
            source      TEXT    NOT NULL DEFAULT 'manual',
            source_ref  TEXT    NOT NULL DEFAULT '',
            created_at  TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at  TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (project, person_id, role)
        );
        CREATE INDEX IF NOT EXISTS idx_project_people_person ON project_people(person_id);
        -- 项目级设置：settings.define(per_project=True) 的项目覆盖值；没有这一行就用全局值。
        CREATE TABLE IF NOT EXISTS project_settings (
            project     TEXT NOT NULL,
            key         TEXT NOT NULL,
            value       TEXT NOT NULL,
            updated_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (project, key)
        );
    """)
    if "project" not in {r["name"] for r in conn.execute("PRAGMA table_info(setting_changes)")}:
        conn.execute("ALTER TABLE setting_changes ADD COLUMN project TEXT NOT NULL DEFAULT ''")


def _profile_row(row) -> dict:
    item = dict(row)
    item["value"] = _json.loads(item["value"])
    return item


def get_profile(project: str, *, conn=None) -> dict[str, dict]:
    """{栏目键: {value(已解码), source, source_ref, confirmed_by, updated_at}}。"""
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        rows = conn.execute("SELECT * FROM project_profiles WHERE project=?", (project,)).fetchall()
    return {row["key"]: _profile_row(row) for row in rows}


def set_profile_value(project: str, key: str, value, *, actor: str = "", source: str = "manual",
                      source_ref: str = "", conn=None) -> bool:
    """写一栏并在同一事务里记修改；值没变时什么都不写，返回 False。校验在 project_profile。"""
    encoded = _json.dumps(value, ensure_ascii=False)
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        row = conn.execute("SELECT value FROM project_profiles WHERE project=? AND key=?",
                           (project, key)).fetchone()
        if row and row["value"] == encoded:
            return False
        conn.execute(
            "INSERT INTO project_profiles(project, key, value, source, source_ref, confirmed_by, updated_at)"
            " VALUES (?,?,?,?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(project, key) DO UPDATE SET"
            " value=excluded.value, source=excluded.source, source_ref=excluded.source_ref,"
            " confirmed_by=excluded.confirmed_by, updated_at=CURRENT_TIMESTAMP",
            (project, key, encoded, source, source_ref, actor))
        conn.execute("INSERT INTO project_profile_changes(project, key, old_value, new_value, source, source_ref, actor)"
                     " VALUES (?,?,?,?,?,?,?)",
                     (project, key, row["value"] if row else None, encoded, source, source_ref, actor))
    return True


def delete_profile_value(project: str, key: str, *, actor: str = "", source: str = "manual",
                         source_ref: str = "", conn=None) -> bool:
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        row = conn.execute("SELECT value FROM project_profiles WHERE project=? AND key=?",
                           (project, key)).fetchone()
        if row is None:
            return False
        conn.execute("DELETE FROM project_profiles WHERE project=? AND key=?", (project, key))
        conn.execute("INSERT INTO project_profile_changes(project, key, old_value, new_value, source, source_ref, actor)"
                     " VALUES (?,?,?,NULL,?,?,?)", (project, key, row["value"], source, source_ref, actor))
    return True


def list_profile_changes(project: str, key: str | None = None, limit: int = 50, *, conn=None) -> list[dict]:
    sql = "SELECT * FROM project_profile_changes WHERE project=?" + (" AND key=?" if key else "")
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        rows = conn.execute(sql + " ORDER BY id DESC LIMIT ?",
                            (project, *((key,) if key else ()), limit)).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        for column in ("old_value", "new_value"):
            item[column] = None if item[column] is None else _json.loads(item[column])
        result.append(item)
    return result


_PROJECT_PERSON_FIELDS = ("role", "side", "duty", "influence", "active", "source", "source_ref")


def list_project_people(project: str | None = None, *, person_ids=None, active_only: bool = True,
                        conn=None) -> list[dict]:
    """项目干系人，带人员姓名（person_name）和人员是否仍启用（person_active）。"""
    where, params = [], []
    if project is not None:
        where.append("pp.project=?")
        params.append(project)
    if person_ids is not None:
        ids = list(person_ids)
        if not ids:
            return []
        where.append(f"pp.person_id IN ({','.join('?' * len(ids))})")
        params.extend(ids)
    if active_only:
        where.append("pp.active=1")
    sql = ("SELECT pp.*, o.name AS person_name, COALESCE(o.active, 0) AS person_active"
           " FROM project_people pp LEFT JOIN org_units o ON o.id=pp.person_id"
           + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY pp.project, pp.id")
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def get_project_person(link_id: int, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT pp.*, o.name AS person_name FROM project_people pp"
                           " LEFT JOIN org_units o ON o.id=pp.person_id WHERE pp.id=?", (link_id,)).fetchone()
    return dict(row) if row else None


def find_project_person(project: str, person_id: int, role: str, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM project_people WHERE project=? AND person_id=? AND role=?",
                           (project, person_id, role)).fetchone()
    return dict(row) if row else None


def link_project_person(project: str, person_id: int, role: str, *, side: str = "", duty: str = "",
                        influence: str = "", source: str = "manual", source_ref: str = "", conn=None) -> int:
    """挂人到项目；同一人同一角色已有（含停用的）就更新并启用。返回编号。"""
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        conn.execute(
            "INSERT INTO project_people(project, person_id, role, side, duty, influence, source, source_ref)"
            " VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(project, person_id, role) DO UPDATE SET"
            " side=excluded.side, duty=excluded.duty, influence=excluded.influence, active=1,"
            " source=excluded.source, source_ref=excluded.source_ref, updated_at=CURRENT_TIMESTAMP",
            (project, person_id, role, side, duty, influence, source, source_ref))
        return conn.execute("SELECT id FROM project_people WHERE project=? AND person_id=? AND role=?",
                            (project, person_id, role)).fetchone()["id"]


def update_project_person(link_id: int, *, conn=None, **fields) -> bool:
    fields = {k: v for k, v in fields.items() if k in _PROJECT_PERSON_FIELDS}
    if not fields:
        return False
    assignments = ", ".join(f"{k}=?" for k in fields)
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        return conn.execute(f"UPDATE project_people SET {assignments}, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                            (*fields.values(), link_id)).rowcount > 0


def person_for_account(open_id: str, name: str, *, conn=None) -> int:
    """注册用户在人员树里的那个人（feishu_id 关联）；没有就补建一个未归属的人员，和 upsert_person 缓存一样。"""
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        row = conn.execute("SELECT id FROM org_units WHERE feishu_id=? AND type='person' AND active=1",
                           (open_id,)).fetchone()
        if row:
            return row["id"]
        return conn.execute("INSERT INTO org_units(type, name, feishu_id) VALUES ('person', ?, ?)",
                            (name, open_id)).lastrowid


def get_project_setting(project: str, key: str, *, conn=None) -> str | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT value FROM project_settings WHERE project=? AND key=?",
                           (project, key)).fetchone()
    return row["value"] if row else None


def project_setting_rows(project: str | None = None) -> list[dict]:
    """项目覆盖值；project=None 列全部项目的。"""
    sql = "SELECT * FROM project_settings" + (" WHERE project=?" if project is not None else "")
    with closing(get_conn()) as conn:
        rows = conn.execute(sql + " ORDER BY project, key", (project,) if project is not None else ()).fetchall()
    return [dict(row) for row in rows]


def set_project_setting(project: str, key: str, value: str, *, actor: str = "", conn=None):
    """写项目覆盖值，值有变化时在同一事务里记修改（setting_changes.project）。校验在 settings.update。"""
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        row = conn.execute("SELECT value FROM project_settings WHERE project=? AND key=?",
                           (project, key)).fetchone()
        conn.execute(
            "INSERT INTO project_settings(project, key, value) VALUES (?,?,?) ON CONFLICT(project, key)"
            " DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP", (project, key, value))
        if row is None or row["value"] != value:
            conn.execute("INSERT INTO setting_changes(key, old_value, new_value, actor, project) VALUES (?,?,?,?,?)",
                         (key, row["value"] if row else None, value, actor, project))


def delete_project_setting(project: str, key: str, *, actor: str = "", conn=None) -> bool:
    """删掉项目覆盖值（回到全局值）并记录；本来就没有时返回 False。"""
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        row = conn.execute("SELECT value FROM project_settings WHERE project=? AND key=?",
                           (project, key)).fetchone()
        if row is None:
            return False
        conn.execute("DELETE FROM project_settings WHERE project=? AND key=?", (project, key))
        conn.execute("INSERT INTO setting_changes(key, old_value, new_value, actor, project) VALUES (?,?,NULL,?,?)",
                     (key, row["value"], actor, project))
    return True


# ── 冷启动（P5b）：启动清单与问答建档。业务规则在 onboarding.py，这里只放 SQL。─────────
# 两张表的时间列都是 UTC。facts / meetings / meeting_sources / agent_traces 按 datetime('now','localtime')
# 写本地时间，和 UTC 比较时用 SQLite 的 'utc' / 'localtime' 换算，时区和写入时一致。

def _init_onboarding(conn):
    conn.executescript("""
        -- 启动清单的人工标记和系统记号。清单项完成与否每次查数据算，不存；这里只存人对某项的处理
        -- （skipped 跳过 / later 稍后再说 / na 不适用）和系统记号（step 以 ~ 开头，见 onboarding.py）。
        CREATE TABLE IF NOT EXISTS onboarding_marks (
            subject_kind TEXT NOT NULL,              -- project | user
            subject      TEXT NOT NULL,              -- 项目名或 open_id
            step         TEXT NOT NULL,
            state        TEXT NOT NULL,
            until        TEXT NOT NULL DEFAULT '',   -- later / ~suspend 的截止（UTC）
            note         TEXT NOT NULL DEFAULT '',
            count        INTEGER NOT NULL DEFAULT 0,
            actor        TEXT NOT NULL DEFAULT '',   -- 人操作时为 open_id，系统写入为空
            created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (subject_kind, subject, step)
        );
        -- 助手向人提的问题（问答建档、每日问题、复核题）。同一对象同一 key 同时只有一个未答问题。
        CREATE TABLE IF NOT EXISTS assistant_questions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            subject_kind TEXT NOT NULL,
            subject      TEXT NOT NULL,
            step         TEXT NOT NULL,              -- 提出它的清单项，回答交给这一项处理
            key          TEXT NOT NULL,              -- 例：profile:phase、people:客户接口人、milestones、user:aliases
            text         TEXT NOT NULL,
            kind         TEXT NOT NULL DEFAULT 'short',   -- choice 只能选 | short | open（选项表示「不适用」）
            options      TEXT NOT NULL DEFAULT '[]',      -- JSON
            reason       TEXT NOT NULL DEFAULT '',        -- 为什么问（卡片上小字显示）
            status       TEXT NOT NULL DEFAULT 'pending', -- pending 待问 | asked 已问 | answered | skipped | expired
            asked_at     TEXT,
            answered_at  TEXT,                            -- 回答或跳过的时间
            answer       TEXT,                            -- JSON：{"value", "text", "undo", "pending"}
            answered_by  TEXT NOT NULL DEFAULT '',
            created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_questions_open ON assistant_questions(subject_kind, subject, key)
            WHERE status IN ('pending', 'asked');
        CREATE INDEX IF NOT EXISTS idx_questions_subject ON assistant_questions(subject_kind, subject, status);
    """)


def list_onboarding_marks(subject_kind: str, subject: str | None = None, *, step: str | None = None) -> list[dict]:
    sql, params = "SELECT * FROM onboarding_marks WHERE subject_kind=?", [subject_kind]
    for column, value in (("subject", subject), ("step", step)):
        if value is not None:
            sql += f" AND {column}=?"
            params.append(value)
    with closing(get_conn()) as conn:
        return [dict(row) for row in conn.execute(sql + " ORDER BY subject, step", params)]


def get_onboarding_mark(subject_kind: str, subject: str, step: str) -> dict | None:
    with closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM onboarding_marks WHERE subject_kind=? AND subject=? AND step=?",
                           (subject_kind, subject, step)).fetchone()
    return dict(row) if row else None


def set_onboarding_mark(subject_kind: str, subject: str, step: str, state: str = "on", *, until: str = "",
                        note: str = "", count: int = 0, actor: str = "", at: str | None = None, conn=None) -> None:
    """写一条标记，已有则整条覆盖（保留 created_at）。at 为写入时间（UTC 文本），默认当前时间。"""
    with _writing(conn) as conn:
        conn.execute(
            "INSERT INTO onboarding_marks(subject_kind, subject, step, state, until, note, count, actor, created_at,"
            " updated_at) VALUES (?1,?2,?3,?4,?5,?6,?7,?8, COALESCE(?9, CURRENT_TIMESTAMP),"
            " COALESCE(?9, CURRENT_TIMESTAMP)) ON CONFLICT(subject_kind, subject, step) DO UPDATE SET"
            " state=excluded.state, until=excluded.until, note=excluded.note, count=excluded.count,"
            " actor=excluded.actor, updated_at=excluded.updated_at",
            (subject_kind, subject, step, state, until, note, count, actor, at))


def delete_onboarding_mark(subject_kind: str, subject: str, step: str) -> bool:
    with _write_connection() as conn:
        return conn.execute("DELETE FROM onboarding_marks WHERE subject_kind=? AND subject=? AND step=?",
                            (subject_kind, subject, step)).rowcount > 0


def _question_row(row) -> dict | None:
    if not row:
        return None
    item = dict(row)
    item["options"] = _json.loads(item["options"] or "[]")
    item["answer"] = _json.loads(item["answer"]) if item["answer"] else None
    return item


def add_question(subject_kind: str, subject: str, step: str, key: str, text: str, *, kind: str = "short",
                 options=(), reason: str = "") -> dict:
    """建一道待问的问题并返回它；同一 (kind, subject, key) 已有未答问题时返回已有的那道。"""
    with transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO assistant_questions(subject_kind, subject, step, key, text, kind, options, reason)"
            " VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            (subject_kind, subject, step, key, text, kind, _json.dumps(list(options), ensure_ascii=False), reason))
        return _question_row(conn.execute(
            "SELECT * FROM assistant_questions WHERE subject_kind=? AND subject=? AND key=?"
            " AND status IN ('pending','asked')", (subject_kind, subject, key)).fetchone())


def get_question(question_id: int) -> dict | None:
    with closing(get_conn()) as conn:
        return _question_row(conn.execute("SELECT * FROM assistant_questions WHERE id=?", (question_id,)).fetchone())


def list_questions(subject_kind: str, subject: str, *, statuses: tuple[str, ...], since: str | None = None,
                   limit: int = 200) -> list[dict]:
    """某对象的问题，新的在前；since（UTC 文本）只列之后回答或跳过的。"""
    sql = ("SELECT * FROM assistant_questions WHERE subject_kind=? AND subject=?"
           f" AND status IN ({','.join('?' * len(statuses))})")
    params = [subject_kind, subject, *statuses]
    if since:
        sql += " AND answered_at>=?"
        params.append(since)
    with closing(get_conn()) as conn:
        return [_question_row(row) for row in conn.execute(sql + " ORDER BY id DESC LIMIT ?", (*params, limit))]


_QUESTION_FIELDS = ("status", "asked_at", "answered_at", "answered_by", "answer")


def update_question(question_id: int, *, only_if: tuple[str, ...], **fields) -> bool:
    """改一道题；只在当前状态属于 only_if 时生效，返回是否改到（重复点击只生效一次）。"""
    if not fields or set(fields) - set(_QUESTION_FIELDS):
        raise ValueError(f"assistant_questions 只能改 {'、'.join(_QUESTION_FIELDS)}")
    if fields.get("answer") is not None:
        fields["answer"] = _json.dumps(fields["answer"], ensure_ascii=False)
    with _write_connection() as conn:
        return conn.execute(
            f"UPDATE assistant_questions SET {', '.join(f'{key}=?' for key in fields)}"
            f" WHERE id=? AND status IN ({','.join('?' * len(only_if))})",
            (*fields.values(), question_id, *only_if)).rowcount > 0


def expire_questions(subject_kind: str, subject: str, before: str) -> int:
    """某对象问出去（还没问的按生成时间）早于 before（UTC）仍没答的问题置为过期。"""
    with _write_connection() as conn:
        return conn.execute("UPDATE assistant_questions SET status='expired' WHERE subject_kind=? AND subject=?"
                            " AND status IN ('pending','asked') AND COALESCE(asked_at, created_at)<?",
                            (subject_kind, subject, before)).rowcount


def count_questions_asked(subject_kind: str, subject: str, since: str) -> int:
    with closing(get_conn()) as conn:
        return conn.execute("SELECT COUNT(*) FROM assistant_questions WHERE subject_kind=? AND subject=?"
                            " AND asked_at>=?", (subject_kind, subject, since)).fetchone()[0]


def last_onboarding_progress(project: str) -> str | None:
    """本项目最近一次「推进」的时间（UTC 文本）：回答启动问题、审建议、改档案、登记干系人、人工标记清单项、
    确认挑好的资料或草稿、新里程碑、新会议。"""
    with closing(get_conn()) as conn:
        return conn.execute(
            "SELECT MAX(at) FROM ("
            " SELECT MAX(answered_at) AS at FROM assistant_questions"
            "  WHERE subject_kind='project' AND subject=?1 AND status='answered'"
            " UNION ALL SELECT MAX(reviewed_at) FROM candidates WHERE project=?1 AND status IN ('approved','ignored')"
            " UNION ALL SELECT MAX(created_at) FROM project_profile_changes WHERE project=?1"
            " UNION ALL SELECT MAX(updated_at) FROM project_people WHERE project=?1"
            " UNION ALL SELECT MAX(updated_at) FROM onboarding_marks"
            "  WHERE subject_kind='project' AND subject=?1 AND actor!='' AND substr(step,1,1)!='~'"
            " UNION ALL SELECT MAX(decided_at) FROM bootstrap_runs WHERE project=?1"
            " UNION ALL SELECT datetime(MAX(created_at),'utc') FROM facts WHERE project=?1 AND type='milestone'"
            " UNION ALL SELECT datetime(MAX(created_at),'utc') FROM meetings WHERE project=?1)",
            (project,)).fetchone()[0]


def count_dated_milestones(project: str) -> int:
    with closing(get_conn()) as conn:
        return conn.execute("SELECT COUNT(*) FROM facts WHERE project=? AND status='active' AND type='milestone'"
                            " AND COALESCE(due_date,'')!=''", (project,)).fetchone()[0]


# 「超期」和「久未更新」只在这里定义一次：接入评估的计数和体检清单用同一个口径。印证过（last_verified_at）也算新。
_OVERDUE = "(due_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' AND due_date<:today)"
_TOUCHED = "substr(MAX(COALESCE(updated_at, created_at, ''), COALESCE(last_verified_at, '')), 1, 10)"
_STALE = f"({_TOUCHED}<:stale_before)"


def project_signals(project: str, *, today: str, stale_before: str, recent_since: str) -> dict:
    """已有项目接入评估用的数字，一次读齐；只读。日期参数都是 YYYY-MM-DD。"""
    args = {"project": project, "today": today, "stale_before": stale_before, "recent_since": recent_since}
    with closing(get_conn()) as conn:
        return dict(conn.execute(f"""
            SELECT (SELECT substr(created_at, 1, 10) FROM projects WHERE name=:project) AS created,
                   f.facts, f.milestones, f.undated, t.todos, t.overdue, t.stale, t.outdated,
                   m.meetings, m.recent_meetings, m.first_meeting, m.last_meeting, s.docs, s.absorbed,
                   (SELECT MAX(day) FROM (SELECT MAX({_TOUCHED}) AS day FROM facts WHERE project=:project
                     UNION ALL SELECT MAX({_TOUCHED}) FROM todos WHERE project=:project)) AS last_update
            FROM (SELECT COUNT(*) AS facts, COALESCE(SUM(type='milestone'), 0) AS milestones,
                         COALESCE(SUM(type='milestone' AND COALESCE(due_date, '')=''), 0) AS undated
                    FROM facts WHERE project=:project AND status='active') f,
                 (SELECT COUNT(*) AS todos, COALESCE(SUM({_OVERDUE}), 0) AS overdue, COALESCE(SUM({_STALE}), 0) AS stale,
                         COALESCE(SUM({_OVERDUE} OR {_STALE}), 0) AS outdated
                    FROM todos WHERE project=:project AND status='open') t,
                 (SELECT COUNT(*) AS meetings, COALESCE(SUM(day>=:recent_since), 0) AS recent_meetings,
                         MIN(NULLIF(day, '')) AS first_meeting, MAX(day) AS last_meeting
                    FROM meetings WHERE project=:project AND status='active') m,
                 (SELECT COUNT(*) AS docs, COALESCE(SUM(absorbed_at IS NOT NULL), 0) AS absorbed
                    FROM source_items WHERE project=:project AND status='active') s""", args).fetchone())


def ledger_coverage(project: str, *, today: str, recent_since: str) -> dict:
    """查漏用的计数：upcoming 今天以后的里程碑，risks 在跟的风险类，decisions 决定，docs 登记的资料，unread 其中没读过的，
    recent_unread 其中最近的，pending 待审的台账建议（不含档案和人员）。只读。"""
    with closing(get_conn()) as conn:
        return dict(conn.execute("""
            SELECT f.*, s.*, c.* FROM
                (SELECT COALESCE(SUM(type='milestone' AND COALESCE(due_date, '')>=:today), 0) AS upcoming,
                        COALESCE(SUM(type IN ('risk', 'issue', 'blocker', 'dependency')), 0) AS risks,
                        COALESCE(SUM(type IN ('decision', 'process')), 0) AS decisions
                   FROM facts WHERE project=:project AND status='active') f,
                (SELECT COUNT(*) AS docs, COALESCE(SUM(absorbed_at IS NULL), 0) AS unread,
                        COALESCE(SUM(absorbed_at IS NULL AND source_date>=:recent_since), 0) AS recent_unread
                   FROM source_items WHERE project=:project AND status='active') s,
                (SELECT COUNT(*) AS pending FROM candidates WHERE project=:project AND status='pending'
                    AND target_type IN ('todo', 'fact', 'schedule')) c""",
            {"project": project, "today": today, "recent_since": recent_since}).fetchone())


def list_outdated(project: str, *, today: str, stale_before: str) -> list[dict]:
    """台账体检要看的：超期或久未更新的未完成待办（超期久的在前），和没写日期的里程碑。只读。

    每行 table / id / title / owner / due_date / touched（最后一次更新或印证的日期）。"""
    args = {"project": project, "today": today, "stale_before": stale_before}
    columns = f"id, title, COALESCE(owner, '') AS owner, COALESCE(due_date, '') AS due_date, {_TOUCHED} AS touched"
    with closing(get_conn()) as conn:
        todos = conn.execute(f"SELECT 'todos' AS \"table\", {columns} FROM todos WHERE project=:project AND status='open'"
                             f" AND ({_OVERDUE} OR {_STALE}) ORDER BY NOT {_OVERDUE}, due_date, touched, id", args)
        rows = [dict(row) for row in todos]
        milestones = conn.execute(f"SELECT 'facts' AS \"table\", {columns} FROM facts WHERE project=:project"
                                  " AND status='active' AND type='milestone' AND COALESCE(due_date, '')=''"
                                  " ORDER BY touched, id", {"project": project})
        return rows + [dict(row) for row in milestones]


def count_project_meetings(project: str) -> int:
    with closing(get_conn()) as conn:
        return conn.execute("SELECT COUNT(*) FROM meetings WHERE project=? AND status='active'",
                            (project,)).fetchone()[0]


def user_activity(open_id: str, since: str = "1970-01-01 00:00:00") -> dict[str, int]:
    """某人 since（UTC 文本）之后的活动量：对话轮数 turns、上传纪要份数 uploads、审过的建议条数 reviews。"""
    with closing(get_conn()) as conn:
        row = conn.execute(
            "SELECT (SELECT COUNT(*) FROM agent_traces WHERE tool='__turn__' AND open_id=?1"
            "  AND created_at>=datetime(?2,'localtime')) AS turns,"
            " (SELECT COUNT(*) FROM meeting_sources WHERE uploader=?1"
            "  AND received_at>=datetime(?2,'localtime')) AS uploads,"
            " (SELECT COUNT(*) FROM candidates WHERE reviewer=?1 AND reviewed_at>=?2) AS reviews",
            (open_id, since)).fetchone()
    return dict(row)


def touch_profile_value(project: str, key: str) -> bool:
    """复核题答「还对」时刷新一栏的 updated_at，重新计复核周期；值没变，不写修改记录。"""
    with _write_connection() as conn:
        return conn.execute("UPDATE project_profiles SET updated_at=CURRENT_TIMESTAMP WHERE project=? AND key=?",
                            (project, key)).rowcount > 0


# ── 冷启动（P5c）：起草档案与基线建档。编排在 bootstrap.py，这里只放 SQL。────────────────
# 时间列 UTC。草稿和基线条目本身是普通的待审建议（candidates.origin_ref = 'B' + 执行编号），这里只存过程。

def _init_bootstrap(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS bootstrap_runs (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            project      TEXT NOT NULL,
            phase        TEXT NOT NULL DEFAULT 'pick',      -- adopt 已有项目接入 | pick 挑资料 | draft 起草档案
                                                            -- | refresh 补挑 | baseline 基线
            status       TEXT NOT NULL DEFAULT 'queued',    -- queued 排队 | running 进行中 | waiting 等人确认
                                                            -- | done | declined | failed
            docs         TEXT NOT NULL DEFAULT '[]',        -- JSON：[{ref, date, chars, reason, by, selected}]
            results      TEXT NOT NULL DEFAULT '{}',        -- JSON：{阶段: {资料: 这份读出的内容}}，重启后接着读
            usage        TEXT NOT NULL DEFAULT '{}',        -- JSON：{北京日期: {calls, chars, prompt, completion}}
            requested_by TEXT NOT NULL DEFAULT '',          -- 人发起时为 open_id，系统自动发起为空
            decided_by   TEXT NOT NULL DEFAULT '',          -- 最近一次确认的人
            decided_at   TEXT,
            picked_at    TEXT,                              -- 挑资料时看到的目录时间，补挑只看之后的改动
            baseline_at  TEXT,                              -- 开始读基线资料的时间，增量吸收从这里接上
            notified     TEXT NOT NULL DEFAULT '',          -- 已经发过哪一步的卡：「阶段:状态」
            error        TEXT NOT NULL DEFAULT '',
            created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_bootstrap_project ON bootstrap_runs(project, status);
    """)


_BOOTSTRAP_JSON = {"docs": [], "results": {}, "usage": {}}
_BOOTSTRAP_FIELDS = ("phase", "status", *_BOOTSTRAP_JSON, "requested_by", "decided_by", "decided_at", "picked_at",
                     "baseline_at", "notified", "error")


def _bootstrap_row(row) -> dict:
    item = dict(row)
    for key, empty in _BOOTSTRAP_JSON.items():
        item[key] = _json.loads(item[key] or _json.dumps(empty))
    return item


def _bootstrap_values(fields: dict) -> dict:
    if unknown := set(fields) - set(_BOOTSTRAP_FIELDS):
        raise ValueError(f"bootstrap_runs 没有这些列：{'、'.join(sorted(unknown))}")
    return {key: _json.dumps(value, ensure_ascii=False) if key in _BOOTSTRAP_JSON else value
            for key, value in fields.items()}


def add_bootstrap_run(project: str, *, conn=None, **fields) -> int:
    values = {"project": project, **_bootstrap_values(fields)}
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        return conn.execute(f"INSERT INTO bootstrap_runs({', '.join(values)}) VALUES({', '.join('?' * len(values))})",
                            list(values.values())).lastrowid


def get_bootstrap_run(run_id: int, *, conn=None) -> dict | None:
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM bootstrap_runs WHERE id=?", (run_id,)).fetchone()
    return _bootstrap_row(row) if row else None


def list_bootstrap_runs(*, project: str | None = None, statuses: tuple[str, ...] = (), limit: int | None = None,
                        conn=None) -> list[dict]:
    """新的在前。"""
    clauses, params = [], []
    if project is not None:
        clauses.append("project=?")
        params.append(project)
    if statuses:
        clauses.append(f"status IN ({','.join('?' * len(statuses))})")
        params.extend(statuses)
    sql = ("SELECT * FROM bootstrap_runs" + (" WHERE " + " AND ".join(clauses) if clauses else "")
           + " ORDER BY id DESC" + (f" LIMIT {int(limit)}" if limit else ""))
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        return [_bootstrap_row(row) for row in conn.execute(sql, params)]


def update_bootstrap_run(run_id: int, *, only_if: tuple[str, ...] = (), phase_is: str = "", conn=None,
                         **fields) -> bool:
    """改一次执行；带 only_if / phase_is 时只在状态、阶段相符时改，返回是否改到（重复点击只生效一次）。"""
    values = _bootstrap_values(fields)
    sql = f"UPDATE bootstrap_runs SET {', '.join(f'{key}=?' for key in values)}, updated_at=CURRENT_TIMESTAMP WHERE id=?"
    params = [*values.values(), run_id]
    if only_if:
        sql += f" AND status IN ({','.join('?' * len(only_if))})"
        params.extend(only_if)
    if phase_is:
        sql += " AND phase=?"
        params.append(phase_is)
    with nullcontext(conn) if conn is not None else _write_connection() as conn:
        return conn.execute(sql, params).rowcount > 0


def bootstrap_usage(project: str, day: str) -> int:
    """本项目某个北京日期的起草和基线调用次数（各次执行合计）。"""
    return sum(run["usage"].get(day, {}).get("calls", 0) for run in list_bootstrap_runs(project=project))


def bootstrap_baseline(project: str, *, conn=None) -> str:
    """最近一次开始读基线资料的时间（UTC 文本）；没做过基线返回空串。"""
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        return conn.execute("SELECT MAX(baseline_at) FROM bootstrap_runs WHERE project=?", (project,)).fetchone()[0] or ""


# ── 冷启动（P5d）：交接与渐进信任。业务规则在 handover.py / trust.py，这里只放 SQL。──────────────

def set_workspace_owner(project_id: int, node: str, open_id: str, *, conn=None) -> bool:
    """资料作者；open_id 为空表示未指定。项目没绑工作区时返回 False。"""
    with _writing(conn) as conn:
        return conn.execute("UPDATE project_workspaces SET owner=? WHERE project_id=? AND node=?",
                            (open_id, project_id, node)).rowcount > 0


def set_source_author(project: str, previous: str, open_id: str, *, conn=None) -> int:
    """把登记为 previous 写的资料和没记作者的资料改记为 open_id 写的；别人写的不动。"""
    with _writing(conn) as conn:
        return conn.execute("UPDATE source_items SET author=? WHERE project=? AND author IN ('', ?)",
                            (open_id, project, previous)).rowcount


def list_schedules(open_id: str, project: str, *, conn=None) -> list[dict]:
    """某人在某项目下还生效的定时任务。"""
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM agent_schedules WHERE open_id=? AND project=? AND status='active' ORDER BY next_run, id",
            (open_id, project))]


def move_schedules(ids: list[int], open_id: str, chat_id: str, *, conn=None) -> None:
    """定时任务转给另一个人，以后发到 TA 的私聊；chat_id 为空表示还不知道是哪个会话，到点时再查。"""
    if ids:
        with _writing(conn) as conn:
            conn.execute(f"UPDATE agent_schedules SET open_id=?, chat_id=? WHERE id IN ({','.join('?' * len(ids))})",
                         (open_id, chat_id, *ids))


def list_people_routings(*, conn=None) -> list[dict]:
    """按参会人打过分的会议：现在的归属和历次分拣（routing_history 已解析）。"""
    with nullcontext(conn) if conn is not None else closing(get_conn()) as conn:
        rows = conn.execute("SELECT id, project, status, visibility, routed_by, routing_history FROM meetings"
                            " WHERE routing_history LIKE '%\"people\"%' ORDER BY id").fetchall()
    return [{**dict(row), "routing_history": _json.loads(row["routing_history"] or "[]")} for row in rows]


# ── 项目文件的改动（file_changes.py）────────────────────────────────────────────

_FILE_CHANGE_COLUMNS = ("id, project, directory, path, action, status, before_version, after_version, diff, reason,"
                        " restores, requested_by, via, mode, decided_by, error, created_at, finished_at,"
                        " before_data IS NOT NULL AS has_backup")


def set_workspace_write_mode(project_id: int, node: str, mode: str, *, conn=None) -> None:
    with _writing(conn) as conn:
        conn.execute("UPDATE project_workspaces SET write_mode=? WHERE project_id=? AND node=?",
                     (mode, project_id, node))


def add_file_change(**fields) -> int:
    with _write_connection() as conn:
        return conn.execute(f"INSERT INTO file_changes({','.join(fields)}) VALUES({','.join('?' * len(fields))})",
                            tuple(fields.values())).lastrowid


def get_file_change(change_id: int, *, data: bool = False) -> dict | None:
    """data=True 时另带改前、改后的内容（压缩过的字节）。"""
    columns = _FILE_CHANGE_COLUMNS + (", before_data, after_data" if data else "")
    with closing(get_conn()) as conn:
        row = conn.execute(f"SELECT {columns} FROM file_changes WHERE id=?", (change_id,)).fetchone()
    return dict(row) if row else None


def list_file_changes(*, project: str | None = None, path: str = "", status: str = "", limit: int = 30) -> list[dict]:
    clauses, params = ["1"], []
    for column, value in (("project", project), ("path", path), ("status", status)):
        if value:
            clauses.append(f"{column}=?")
            params.append(value)
    with closing(get_conn()) as conn:
        return [dict(row) for row in conn.execute(
            f"SELECT {_FILE_CHANGE_COLUMNS} FROM file_changes WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?",
            (*params, limit))]


def move_file_change(change_id: int, before: str, after: str, *, decided_by: str = "", error: str = "",
                     after_version: str = "") -> bool:
    """状态从 before 改成 after；已不是 before 时什么都不做、返回 False（重复点击、两处同时处理）。

    待写内容只在等确认和写入期间需要，结束后清掉；改前内容留作备份，到期由 prune_file_changes 清。"""
    done = after != "applying"
    with _write_connection() as conn:
        return conn.execute(
            "UPDATE file_changes SET status=?, error=?,"
            " decided_by=CASE WHEN ?='' THEN decided_by ELSE ? END,"
            " after_version=CASE WHEN ?='' THEN after_version ELSE ? END"
            + (", after_data=NULL, finished_at=datetime('now','localtime')" if done else "")
            + " WHERE id=? AND status=?",
            (after, error, decided_by, decided_by, after_version, after_version, change_id, before)).rowcount > 0


def prune_file_changes(pending_days: int, backup_days: int) -> None:
    """过了期还没人确认的作废；备份内容过了保留期清掉，改动记录本身一直留着。"""
    with _write_connection() as conn:
        conn.execute("UPDATE file_changes SET status='expired', after_data=NULL, finished_at=datetime('now','localtime')"
                     " WHERE status='pending' AND created_at < datetime('now','localtime',?)", (f"-{pending_days} days",))
        conn.execute("UPDATE file_changes SET before_data=NULL WHERE before_data IS NOT NULL"
                     " AND status NOT IN ('pending', 'applying')"
                     " AND created_at < datetime('now','localtime',?)", (f"-{backup_days} days",))
