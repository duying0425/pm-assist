"""OAuth 2.1 授权服务器的 SQLite 存储；所有 SQL 只在本模块。

沿用 hub_tokens.py 的写法：文件 0600、WAL、写操作持进程内单连接写锁、
秘密（客户端 secret、CSRF、授权码、刷新令牌）只存 sha256。

表：
- oauth_clients    动态注册（RFC 7591）的客户端
- pending_requests 待授权请求（authorize 校验通过后暂存，10 分钟有效）
- token_families   刷新令牌族（授权码签发时建立，吊销的兜底标记）
- auth_codes       授权码（只存哈希，单次使用，5 分钟有效）
- refresh_tokens   刷新令牌（只存哈希，轮换，族吊销）
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


@dataclass(frozen=True)
class OAuthClientRecord:
    """一条动态注册客户端的记录；不含 secret 明文。"""

    client_id: str
    client_name: str
    redirect_uris: list[str]
    token_endpoint_auth_method: str
    has_secret: bool
    created_at: float


@dataclass(frozen=True)
class PendingRequest:
    """一条待授权请求及其绑定状态。"""

    request_id: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    resource: str
    scope: str
    client_state: str
    open_id: str | None
    name: str | None
    created_at: float
    expires_at: float


@dataclass(frozen=True)
class StoredAuthorizationCode:
    """授权码通过校验并消费后的内容（PKCE 校验用 code_challenge）。"""

    client_id: str
    redirect_uri: str
    code_challenge: str
    resource: str
    scope: str
    open_id: str
    family_id: str


@dataclass(frozen=True)
class RefreshRotation:
    """刷新令牌轮换成功的结果；refresh_token 是唯一一次出现的明文。"""

    refresh_token: str
    family_id: str
    client_id: str
    open_id: str
    resource: str
    scope: str


@dataclass(frozen=True)
class StoredRefreshGrant:
    """一条刷新令牌对应的授权内容（吊销端点核对属主用）。"""

    family_id: str
    client_id: str
    open_id: str
    resource: str
    scope: str
    expires_at: float


class HubOAuthStore:
    """OAuth 授权服务器存储。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # 先以私有权限创建文件，避免首次连接 SQLite 时文件短暂可被其他用户读取。
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        self.path.chmod(0o600)
        self._lock = threading.RLock()
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS oauth_clients (
                    client_id TEXT PRIMARY KEY,
                    client_name TEXT NOT NULL,
                    redirect_uris TEXT NOT NULL,
                    token_endpoint_auth_method TEXT NOT NULL,
                    secret_hash TEXT,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pending_requests (
                    request_id TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    code_challenge TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    client_state TEXT NOT NULL DEFAULT '',
                    open_id TEXT,
                    name TEXT,
                    csrf_hash TEXT,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS token_families (
                    family_id TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    open_id TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS auth_codes (
                    code_hash TEXT PRIMARY KEY,
                    family_id TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    code_challenge TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    open_id TEXT NOT NULL,
                    issued_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS refresh_tokens (
                    token_hash TEXT PRIMARY KEY,
                    family_id TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    open_id TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    issued_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0
                );
            """)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """写事务：先取数据库写锁再读，「查后改」（单次使用、轮换）跨进程也只成功一次。"""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    @staticmethod
    def _hash(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    def _cleanup(self, conn: sqlite3.Connection) -> None:
        """删除过期待授权请求、授权码与刷新令牌，以及随之死掉的族；写操作时调用。"""
        now = time.time()
        conn.execute("DELETE FROM pending_requests WHERE expires_at <= ?", (now,))
        conn.execute("DELETE FROM auth_codes WHERE expires_at <= ?", (now,))
        conn.execute("DELETE FROM refresh_tokens WHERE expires_at <= ?", (now,))
        # 没有刷新令牌、也没有未过期授权码的族已无吊销价值，连同其残余授权码一并删除
        conn.execute("""
            DELETE FROM token_families WHERE family_id NOT IN
                (SELECT DISTINCT family_id FROM refresh_tokens)
            AND family_id NOT IN
                (SELECT DISTINCT family_id FROM auth_codes WHERE expires_at > ?)
        """, (now,))
        conn.execute("""
            DELETE FROM auth_codes WHERE family_id NOT IN
                (SELECT family_id FROM token_families)
        """)

    def _revoke_family(self, conn: sqlite3.Connection, family_id: str) -> None:
        """在既有事务里吊销整族（族标记 + 删除族内刷新令牌）。"""
        conn.execute("UPDATE token_families SET revoked = 1 WHERE family_id = ?",
                     (family_id,))
        conn.execute("DELETE FROM refresh_tokens WHERE family_id = ?", (family_id,))

    def register_client(self, client_name: str, redirect_uris: list[str],
                        token_endpoint_auth_method: str = "none",
                        secret: str | None = None) -> OAuthClientRecord:
        """登记一个动态注册客户端；secret 只存哈希。"""
        if not client_name or not redirect_uris or not all(redirect_uris):
            raise ValueError("client_name 与 redirect_uris 不能为空")
        with self._write() as conn:
            while True:
                client_id = "dcr_" + secrets.token_urlsafe(18)
                if not conn.execute("SELECT 1 FROM oauth_clients WHERE client_id=?",
                                    (client_id,)).fetchone():
                    break
            record = OAuthClientRecord(
                client_id=client_id, client_name=client_name,
                redirect_uris=list(redirect_uris),
                token_endpoint_auth_method=token_endpoint_auth_method,
                has_secret=secret is not None, created_at=time.time(),
            )
            conn.execute(
                "INSERT INTO oauth_clients VALUES (?, ?, ?, ?, ?, ?)",
                (record.client_id, record.client_name,
                 json.dumps(record.redirect_uris), record.token_endpoint_auth_method,
                 self._hash(secret) if secret is not None else None, record.created_at))
            self._cleanup(conn)
            return record

    def get_client(self, client_id: str) -> OAuthClientRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM oauth_clients WHERE client_id=?",
                               (client_id,)).fetchone()
        if row is None:
            return None
        return OAuthClientRecord(
            client_id=row["client_id"], client_name=row["client_name"],
            redirect_uris=json.loads(row["redirect_uris"]),
            token_endpoint_auth_method=row["token_endpoint_auth_method"],
            has_secret=row["secret_hash"] is not None,
            created_at=row["created_at"])

    def client_secret_matches(self, client_id: str, secret: str) -> bool:
        """常数时间核对客户端 secret；公共客户端恒为 False。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT secret_hash FROM oauth_clients WHERE client_id=?",
                (client_id,)).fetchone()
        if row is None or row["secret_hash"] is None or not secret:
            return False
        return hmac.compare_digest(row["secret_hash"], self._hash(secret))

    @staticmethod
    def _pending_from_row(row: sqlite3.Row) -> PendingRequest:
        return PendingRequest(
            request_id=row["request_id"], client_id=row["client_id"],
            redirect_uri=row["redirect_uri"], code_challenge=row["code_challenge"],
            resource=row["resource"], scope=row["scope"],
            client_state=row["client_state"], open_id=row["open_id"],
            name=row["name"], created_at=row["created_at"],
            expires_at=row["expires_at"])

    def create_pending_request(self, client_id: str, redirect_uri: str,
                                code_challenge: str, resource: str, scope: str,
                                client_state: str, ttl_seconds: float = 600.0
                                ) -> PendingRequest:
        """存一条待授权请求，返回带服务端编号的记录。"""
        now = time.time()
        request = PendingRequest(
            request_id=secrets.token_urlsafe(18), client_id=client_id,
            redirect_uri=redirect_uri, code_challenge=code_challenge,
            resource=resource, scope=scope, client_state=client_state,
            open_id=None, name=None, created_at=now,
            expires_at=now + ttl_seconds)
        with self._write() as conn:
            conn.execute(
                "INSERT INTO pending_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (request.request_id, request.client_id, request.redirect_uri,
                 request.code_challenge, request.resource, request.scope,
                 request.client_state, None, None, None,
                 request.created_at, request.expires_at))
            self._cleanup(conn)
            return request

    def get_pending_request(self, request_id: str) -> PendingRequest | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pending_requests WHERE request_id=? AND expires_at > ?",
                (request_id, time.time())).fetchone()
        return self._pending_from_row(row) if row else None

    def bind_identity(self, request_id: str, open_id: str, name: str) -> PendingRequest | None:
        """把飞书身份写进待授权请求。"""
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE pending_requests SET open_id=?, name=? "
                "WHERE request_id=? AND expires_at > ?",
                (open_id, name, request_id, time.time()))
            if cursor.rowcount != 1:
                return None
            row = conn.execute("SELECT * FROM pending_requests WHERE request_id=?",
                               (request_id,)).fetchone()
            return self._pending_from_row(row)

    def mint_csrf(self, request_id: str) -> str | None:
        """为待授权请求生成一次性 CSRF 值（存哈希，明文只此一次）。"""
        csrf_token = secrets.token_urlsafe(32)
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE pending_requests SET csrf_hash=? WHERE request_id=? AND expires_at > ?",
                (self._hash(csrf_token), request_id, time.time()))
            if cursor.rowcount != 1:
                return None
            return csrf_token

    def consume_pending_request(self, request_id: str, csrf_token: str) -> PendingRequest | None:
        """核对 CSRF 并作废请求（同意或拒绝后调用）。"""
        with self._write() as conn:
            row = conn.execute(
                "SELECT * FROM pending_requests WHERE request_id=? AND expires_at > ?",
                (request_id, time.time())).fetchone()
            if row is None:
                return None
            if not csrf_token or not hmac.compare_digest(
                    row["csrf_hash"] or "", self._hash(csrf_token)):
                return None
            conn.execute("DELETE FROM pending_requests WHERE request_id=?",
                         (request_id,))
            self._cleanup(conn)
            return self._pending_from_row(row)

    def delete_pending_request(self, request_id: str) -> None:
        with self._write() as conn:
            conn.execute("DELETE FROM pending_requests WHERE request_id=?",
                         (request_id,))
            self._cleanup(conn)

    def issue_authorization_code(self, client_id: str, redirect_uri: str,
                                code_challenge: str, resource: str, scope: str,
                                open_id: str, ttl_seconds: float = 300.0) -> str:
        """签发授权码（只存哈希），同时建立刷新令牌族；返回明文授权码。"""
        now = time.time()
        family_id = secrets.token_urlsafe(18)
        code = secrets.token_urlsafe(32)
        with self._write() as conn:
            conn.execute(
                "INSERT INTO token_families VALUES (?, ?, ?, ?, ?, ?, 0)",
                (family_id, client_id, open_id, resource, scope, now))
            conn.execute(
                "INSERT INTO auth_codes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (self._hash(code), family_id, client_id, redirect_uri,
                 code_challenge, resource, scope, open_id, now, now + ttl_seconds))
            self._cleanup(conn)
            return code

    def consume_authorization_code(self, code: str, client_id: str,
                                   redirect_uri: str) -> StoredAuthorizationCode | None:
        """消费授权码：过期或属主不符返回 None；重用吊销整族。"""
        with self._write() as conn:
            row = conn.execute("SELECT * FROM auth_codes WHERE code_hash=?",
                               (self._hash(code),)).fetchone()
            if row is None:
                return None
            if row["used"]:
                self._revoke_family(conn, row["family_id"])
                return None
            if row["expires_at"] <= time.time():
                return None
            if row["client_id"] != client_id or row["redirect_uri"] != redirect_uri:
                return None
            conn.execute("UPDATE auth_codes SET used=1 WHERE code_hash=?",
                         (row["code_hash"],))
            self._cleanup(conn)
            return StoredAuthorizationCode(
                client_id=row["client_id"], redirect_uri=row["redirect_uri"],
                code_challenge=row["code_challenge"], resource=row["resource"],
                scope=row["scope"], open_id=row["open_id"],
                family_id=row["family_id"])

    def issue_refresh_token(self, family_id: str, ttl_seconds: float,
                            scope: str | None = None) -> str | None:
        """向未吊销的族签发刷新令牌，返回明文（前缀 hrt_）。"""
        token = "hrt_" + secrets.token_urlsafe(32)
        now = time.time()
        with self._write() as conn:
            family = conn.execute("SELECT * FROM token_families WHERE family_id=?",
                                  (family_id,)).fetchone()
            if family is None or family["revoked"]:
                return None
            conn.execute("INSERT INTO refresh_tokens VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                         (self._hash(token), family_id, family["client_id"],
                          family["open_id"], family["resource"],
                          scope if scope is not None else family["scope"],
                          now, now + ttl_seconds))
            self._cleanup(conn)
            return token

    def rotate_refresh_token(self, refresh_token: str, client_id: str,
                             ttl_seconds: float, scope: str | None = None,
                             resource: str | None = None) -> RefreshRotation | None:
        """轮换刷新令牌；重用已轮换的令牌吊销整族并返回 None。"""
        now = time.time()
        with self._write() as conn:
            row = conn.execute("SELECT * FROM refresh_tokens WHERE token_hash=?",
                               (self._hash(refresh_token),)).fetchone()
            if row is None or row["client_id"] != client_id:
                return None
            family = conn.execute("SELECT revoked FROM token_families WHERE family_id=?",
                                  (row["family_id"],)).fetchone()
            if family is None or family["revoked"]:
                return None
            if row["used"]:
                # 已轮换过的令牌再次出现：判为泄露，吊销整族（先于其他参数检查）
                self._revoke_family(conn, row["family_id"])
                return None
            if row["expires_at"] <= now or (
                    resource is not None and resource != row["resource"]):
                return None
            new_scope = row["scope"] if scope is None else " ".join(scope.split())
            if scope is not None and not set(new_scope.split()) <= set(row["scope"].split()):
                return None
            conn.execute("UPDATE refresh_tokens SET used=1 WHERE token_hash=?",
                         (row["token_hash"],))
            token = "hrt_" + secrets.token_urlsafe(32)
            conn.execute("INSERT INTO refresh_tokens VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                         (self._hash(token), row["family_id"], client_id,
                          row["open_id"], row["resource"], new_scope,
                          now, now + ttl_seconds))
            self._cleanup(conn)
            return RefreshRotation(
                refresh_token=token, family_id=row["family_id"],
                client_id=client_id, open_id=row["open_id"],
                resource=row["resource"], scope=new_scope)

    def find_refresh_grant(self, refresh_token: str) -> StoredRefreshGrant | None:
        """按刷新令牌查授权内容（不做有效期过滤，供吊销核对属主）。"""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM refresh_tokens WHERE token_hash=?",
                               (self._hash(refresh_token),)).fetchone()
        if row is None:
            return None
        return StoredRefreshGrant(
            family_id=row["family_id"], client_id=row["client_id"],
            open_id=row["open_id"], resource=row["resource"],
            scope=row["scope"], expires_at=row["expires_at"])

    def revoke_family(self, family_id: str) -> None:
        """吊销整族刷新令牌。"""
        with self._write() as conn:
            self._revoke_family(conn, family_id)
            self._cleanup(conn)

    def revoke_refresh_token(self, refresh_token: str) -> bool:
        """吊销刷新令牌所在族；令牌不存在返回 False。"""
        with self._write() as conn:
            row = conn.execute("SELECT family_id FROM refresh_tokens WHERE token_hash=?",
                               (self._hash(refresh_token),)).fetchone()
            if row is None:
                return False
            self._revoke_family(conn, row["family_id"])
            self._cleanup(conn)
            return True
