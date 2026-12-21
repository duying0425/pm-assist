"""Hub 用户飞书授权持久化：按人一份授权 + 应用登录登记 + 旧刷新令牌别名 + 登录会话。

飞书的刷新令牌 7 天有效且一次性：应用各自保存会很快失效，所以 Hub 按人
保存唯一一份授权（feishu_grants），应用要用访问令牌时向 Hub 现取。
client_users 记录「这个人登录过这个应用」，是应用能代这个人取令牌的前提。
refresh_aliases_v2 认旧刷新令牌：查到就映射到这个人当前的那份授权。
hub_sessions 是「这个浏览器是谁」的登录会话（hub_session Cookie 只存会话号
明文，库里只存其 SHA-256）；各网页经 /hub/authorize 免登录靠它。
旧版按 (client_id, open_id) 存的 user_tokens / refresh_aliases 表保留只读
（回退旧版 Hub 仍可读），建库时做一次幂等迁移，之后不再写入。
"""
from __future__ import annotations

import hashlib
import math
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


class HubTokenStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # 先以私有权限创建文件，避免首次连接 SQLite 时凭证文件短暂可被其他用户读取。
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        self.path.chmod(0o600)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS feishu_grants (
                    open_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    access_token TEXT NOT NULL,
                    refresh_token TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    refresh_expires_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_used_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS client_users (
                    client_id TEXT NOT NULL,
                    open_id TEXT NOT NULL,
                    first_at REAL NOT NULL,
                    last_at REAL NOT NULL,
                    PRIMARY KEY (client_id, open_id)
                );
                CREATE TABLE IF NOT EXISTS refresh_aliases_v2 (
                    token_hash TEXT PRIMARY KEY,
                    open_id TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS hub_sessions (
                    id_hash TEXT PRIMARY KEY,
                    open_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked_at REAL
                );
            """)
            self._migrate_legacy(conn)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def _migrate_legacy(self, conn: sqlite3.Connection):
        """把旧版按应用存的授权迁到按人的新表；全部 INSERT OR IGNORE，可重复执行。"""
        def exists(name: str) -> bool:
            return conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone() is not None

        if not exists("user_tokens") and not exists("refresh_aliases"):
            return
        if exists("user_tokens"):
            rows = conn.execute(
                "SELECT client_id, open_id, name, access_token, refresh_token,"
                " expires_at, refresh_expires_at, updated_at FROM user_tokens"
            ).fetchall()
            # 每个人取刷新令牌最晚过期的一行作为这一人的授权
            best: dict[str, sqlite3.Row] = {}
            for row in rows:
                prev = best.get(row["open_id"])
                if prev is None or row["refresh_expires_at"] > prev["refresh_expires_at"]:
                    best[row["open_id"]] = row
            for row in best.values():
                conn.execute(
                    "INSERT OR IGNORE INTO feishu_grants VALUES (?,?,?,?,?,?,?,?)",
                    (row["open_id"], row["name"], row["access_token"], row["refresh_token"],
                     row["expires_at"], row["refresh_expires_at"], row["updated_at"],
                     row["updated_at"]))
            for row in rows:
                conn.execute("INSERT OR IGNORE INTO client_users VALUES (?,?,?,?)",
                             (row["client_id"], row["open_id"], row["updated_at"],
                              row["updated_at"]))
                # 旧应用还拿着的当前刷新令牌也要认得
                if row["refresh_token"]:
                    conn.execute("INSERT OR IGNORE INTO refresh_aliases_v2 VALUES (?,?,?)",
                                 (self._hash(row["refresh_token"]), row["open_id"],
                                  row["refresh_expires_at"]))
        if exists("refresh_aliases"):
            for row in conn.execute(
                "SELECT token_hash, open_id, expires_at FROM refresh_aliases"
            ).fetchall():
                conn.execute("INSERT OR IGNORE INTO refresh_aliases_v2 VALUES (?,?,?)",
                             (row["token_hash"], row["open_id"], row["expires_at"]))

    def save_grant(self, grant: dict, previous_refresh_token: str = "", *, used: bool = True) -> dict:
        """覆盖保存这个人的飞书授权。previous_refresh_token 是被替换掉的旧刷新
        令牌，登记为别名后，还拿着它的旧应用仍能找到这个人。
        used=False（后台续期）时不改 last_used_at：续期不算「用过」，否则没人用的授权会被一直续下去。"""
        values = {
            "open_id": grant["open_id"],
            "name": str(grant.get("name", "")),
            "access_token": grant["access_token"],
            "refresh_token": str(grant.get("refresh_token", "")),
            "expires_at": float(grant["expires_at"]),
            "refresh_expires_at": float(grant.get("refresh_expires_at", 0)),
            "updated_at": time.time(),
            "last_used_at": time.time(),
            "used": 1 if used else 0,
        }
        if not values["open_id"] or not values["access_token"]:
            raise ValueError("用户标识和 access_token 不能为空")
        if not all(math.isfinite(values[k]) for k in ("expires_at", "refresh_expires_at")):
            raise ValueError("凭证到期时间无效")
        with self._connect() as conn:
            conn.execute("""
                INSERT INTO feishu_grants VALUES (
                    :open_id, :name, :access_token, :refresh_token,
                    :expires_at, :refresh_expires_at, :updated_at, :last_used_at
                ) ON CONFLICT(open_id) DO UPDATE SET
                    name=excluded.name, access_token=excluded.access_token,
                    refresh_token=excluded.refresh_token, expires_at=excluded.expires_at,
                    refresh_expires_at=excluded.refresh_expires_at,
                    updated_at=excluded.updated_at,
                    last_used_at=CASE WHEN :used THEN excluded.last_used_at
                                      ELSE feishu_grants.last_used_at END
            """, values)
            if values["refresh_token"]:
                conn.execute("""
                    INSERT INTO refresh_aliases_v2 VALUES (?, ?, ?)
                    ON CONFLICT(token_hash) DO UPDATE SET
                        open_id=excluded.open_id, expires_at=excluded.expires_at
                """, (self._hash(values["refresh_token"]), values["open_id"],
                      values["refresh_expires_at"]))
            if previous_refresh_token:
                # 已记录的旧别名保持原到期时间
                conn.execute("INSERT OR IGNORE INTO refresh_aliases_v2 VALUES (?, ?, ?)",
                             (self._hash(previous_refresh_token), values["open_id"],
                              values["refresh_expires_at"]))
            conn.execute("DELETE FROM refresh_aliases_v2 WHERE expires_at <= ?", (time.time(),))
        return values

    def get_grant(self, open_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM feishu_grants WHERE open_id=?",
                               (open_id,)).fetchone()
        return dict(row) if row else None

    def touch_grant(self, open_id: str):
        """令牌被取走即视为「最近用过」，keep_alive 据此决定要不要续期。"""
        with self._connect() as conn:
            conn.execute("UPDATE feishu_grants SET last_used_at=? WHERE open_id=?",
                         (time.time(), open_id))

    def record_client(self, client_id: str, open_id: str) -> dict:
        """登记/更新「这个人登录过这个应用」；first_at 只在首次登记时写入。"""
        now = time.time()
        with self._connect() as conn:
            conn.execute("""
                INSERT INTO client_users VALUES (?, ?, ?, ?)
                ON CONFLICT(client_id, open_id) DO UPDATE SET last_at=excluded.last_at
            """, (client_id, open_id, now, now))
        return {"client_id": client_id, "open_id": open_id, "first_at": now, "last_at": now}

    def get_client_user(self, client_id: str, open_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM client_users WHERE client_id=? AND open_id=?",
                (client_id, open_id)).fetchone()
        return dict(row) if row else None

    def find_refresh(self, refresh_token: str) -> dict | None:
        """旧刷新令牌 -> 这个人（含当前令牌；拿到就映射到这个人的一份授权）。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT token_hash, open_id, expires_at FROM refresh_aliases_v2"
                " WHERE token_hash=? AND expires_at>?",
                (self._hash(refresh_token), time.time())).fetchone()
        return dict(row) if row else None

    def invalidate_refresh(self, open_id: str):
        with self._connect() as conn:
            conn.execute("UPDATE feishu_grants SET refresh_expires_at=0 WHERE open_id=?",
                         (open_id,))

    def list_accounts(self) -> list[dict]:
        """按人列出授权（一人一份）。"""
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT open_id, name, expires_at, refresh_expires_at, last_used_at
                FROM feishu_grants ORDER BY open_id
            """).fetchall()
        return [dict(row) for row in rows]

    def latest_client(self, open_id: str) -> str | None:
        """这个人最近登录的应用，用于回显 client_id 和拼授权入口。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT client_id FROM client_users WHERE open_id=?"
                " ORDER BY last_at DESC LIMIT 1", (open_id,)).fetchone()
        return row["client_id"] if row else None

    def grants_for_keepalive(self, now: float, used_within: float,
                             refresh_margin: float) -> list[dict]:
        """最近用过、且刷新令牌即将到期的授权。"""
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT * FROM feishu_grants
                WHERE last_used_at >= ? AND refresh_expires_at > ? AND refresh_expires_at <= ?
                ORDER BY refresh_expires_at
            """, (now - used_within, now, now + refresh_margin)).fetchall()
        return [dict(row) for row in rows]

    # ── 登录会话（hub_sessions）──────────────────────────────

    def create_session(self, open_id: str, name: str, days: float) -> tuple[str, dict]:
        """新会话：返回（会话号明文，行）。明文只放进 Cookie，库里只存哈希。"""
        session_id = secrets.token_urlsafe(32)
        now = time.time()
        row = {
            "id_hash": self._hash(session_id), "open_id": open_id, "name": str(name or ""),
            "created_at": now, "last_seen_at": now, "expires_at": now + days * 86400,
            "revoked_at": None,
        }
        with self._connect() as conn:
            conn.execute("INSERT INTO hub_sessions VALUES (?,?,?,?,?,?,?)",
                         tuple(row.values()))
        return session_id, row

    def get_session(self, session_id: str, now: float | None = None) -> dict | None:
        """有效会话的行；没有、过期、已作废都返回 None。"""
        now = time.time() if now is None else now
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM hub_sessions WHERE id_hash=? AND expires_at > ?"
                " AND revoked_at IS NULL", (self._hash(session_id), now)).fetchone()
        return dict(row) if row else None

    def extend_session(self, id_hash: str, days: float, now: float | None = None) -> None:
        """顺延会话：只在超过 last_extend_gap 秒没顺延时调用。"""
        now = time.time() if now is None else now
        with self._connect() as conn:
            conn.execute("UPDATE hub_sessions SET expires_at=?, last_seen_at=? WHERE id_hash=?",
                         (now + days * 86400, now, id_hash))

    def touch_session(self, id_hash: str, now: float | None = None) -> None:
        """记一次使用，不动 expires_at。"""
        now = time.time() if now is None else now
        with self._connect() as conn:
            conn.execute("UPDATE hub_sessions SET last_seen_at=? WHERE id_hash=?", (now, id_hash))

    def revoke_session(self, id_hash: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE hub_sessions SET revoked_at=? WHERE id_hash=?",
                         (time.time(), id_hash))
