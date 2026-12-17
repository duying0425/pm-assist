"""账号：人在系统里的编号和登录方式分开（第 6 步「渠道解耦」）。

* 编号存在 users.open_id 列（列名是历史原因，所有表都用它指人）。老账号的编号就是当初的飞书 open_id；
  新建的非飞书账号编号是 ``u_`` 加 16 位十六进制。
* 登录方式记在 user_identities：``feishu``（飞书 open_id）、``password``（登录名 + 口令哈希）。
  没有绑定记录的非 ``u_`` 编号即本人的飞书 open_id，所以老账号不用迁数据。
* 飞书进来的事件（消息、卡片、菜单、Hub 令牌、Web 登录）先经 from_feishu 换成编号；发飞书私信前经
  feishu_id 换回飞书 open_id，没绑定飞书的账号只在网页端收通知。
* 新账号由管理员建（account.create），再发一次性链接（account.invite）让本人设登录名和口令；
  登录后也可以绑定飞书（bind_feishu，须经飞书授权证明是本人）。
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta

import access
import db
import ops

PREFIX = "u_"
FEISHU, PASSWORD = "feishu", "password"
INVITE_HOURS = 72
LOGIN_RE = re.compile(r"[a-z0-9][a-z0-9._@-]{2,31}")
MIN_PASSWORD = 10
_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32}
LOCK_AFTER, LOCK_SECONDS = 5, 15 * 60
_failures: dict[str, list[float]] = {}


class AccountError(Exception):
    """给用户看的原因。"""


def is_neutral(key: str) -> bool:
    return str(key or "").startswith(PREFIX)


def new_key() -> str:
    return PREFIX + secrets.token_hex(8)


# ── 飞书身份 ↔ 编号 ─────────────────────────────────────────────

def from_feishu(open_id: str) -> str:
    """飞书 open_id → 账号编号；没绑定过的就是它自己（老账号、还没注册的人）。"""
    if not open_id:
        return ""
    found = db.find_identity(FEISHU, open_id)
    return found["open_id"] if found else open_id


def feishu_id(key: str) -> str | None:
    """账号编号 → 飞书 open_id；没绑定飞书的中性账号返回 None。"""
    if not key:
        return None
    for row in db.identities_of(key):
        if row["provider"] == FEISHU:
            return row["subject"]
    return None if is_neutral(key) else key


def bind_feishu(key: str, open_id: str) -> None:
    """把飞书账号绑到中性账号上（调用方已经用飞书授权证明了是本人）。这个飞书账号已经是系统里的人时拒绝，
    免得两份数据混在一起。"""
    if not is_neutral(key):
        raise AccountError("这个账号本来就是飞书账号。")
    if feishu_id(key):
        raise AccountError("这个账号已经绑定了飞书。")
    if db.find_identity(FEISHU, open_id) or db.get_user(open_id):
        raise AccountError("这个飞书账号已经在 PM 助理里有账号了，请用飞书登录，或请管理员处理。")
    try:
        db.add_identity(FEISHU, open_id, key)
    except sqlite3.IntegrityError as exc:
        raise AccountError("这个飞书账号刚被绑定到别的账号。") from exc


# ── 口令 ────────────────────────────────────────────────────────

def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return f"scrypt${salt.hex()}${digest.hex()}"


def _matches(password: str, stored: str) -> bool:
    try:
        scheme, salt, digest = stored.split("$")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    candidate = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), **_SCRYPT)
    return hmac.compare_digest(candidate.hex(), digest)


def _check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise AccountError(f"口令至少 {MIN_PASSWORD} 个字符。")
    if len(password) > 200:
        raise AccountError("口令太长。")


def normalize_login(login: str) -> str:
    value = str(login or "").strip().lower()
    if not LOGIN_RE.fullmatch(value):
        raise AccountError("登录名 3～32 位，用小写字母、数字和 . _ @ -，以字母或数字开头。")
    return value


def verify(login: str, password: str, *, clock=time.monotonic) -> str | None:
    """账号口令登录：返回编号，不对返回 None。同一登录名连续错 LOCK_AFTER 次锁 LOCK_SECONDS 秒（锁定时也返回 None）。"""
    try:
        name = normalize_login(login)
    except AccountError:
        return None
    now = clock()
    recent = [t for t in _failures.get(name, []) if now - t < LOCK_SECONDS]
    if len(recent) >= LOCK_AFTER:
        _failures[name] = recent
        return None
    found = db.find_identity(PASSWORD, name)
    if found and found["secret"] and _matches(password, found["secret"]):
        user = db.get_user(found["open_id"])
        if user and access.is_active_user(user):
            _failures.pop(name, None)
            return found["open_id"]
    else:
        hash_password(password, b"\0" * 16)          # 登录名不存在时花同样的时间，不泄露哪些登录名存在
    _failures[name] = recent + [now]
    return None


def locked(login: str, *, clock=time.monotonic) -> bool:
    try:
        name = normalize_login(login)
    except AccountError:
        return False
    return len([t for t in _failures.get(name, []) if clock() - t < LOCK_SECONDS]) >= LOCK_AFTER


# ── 新账号和设置口令的链接 ───────────────────────────────────────

def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def invite(key: str, by: str = "", *, now: datetime | None = None) -> str:
    """给账号发一个设置（或重设）口令的一次性令牌，INVITE_HOURS 小时有效；之前没用的作废。返回原始令牌。"""
    if not db.get_user(key):
        raise AccountError("没有这个账号。")
    token = secrets.token_urlsafe(24)
    expires = (now or datetime.now()) + timedelta(hours=INVITE_HOURS)
    db.add_invite(_token_hash(token), key, _stamp(expires), by)
    return token


def invite_target(token: str, *, now: datetime | None = None) -> dict | None:
    """令牌有效时返回账号（设置口令页显示姓名用），否则 None。"""
    row = db.get_invite(_token_hash(token or ""))
    if not row or row["used_at"] or row["expires_at"] <= _stamp(now or datetime.now()):
        return None
    user = db.get_user(row["open_id"])
    return user if user and access.is_active_user(user) else None


def accept_invite(token: str, login: str, password: str, *, now: datetime | None = None) -> str:
    """用一次性令牌设登录名和口令；已有登录名的账号只改口令（login 被忽略）。返回编号。"""
    user = invite_target(token, now=now)
    if not user:
        raise AccountError("链接无效或已过期，请找管理员重新发一个。")
    _check_password(password)
    key = user["open_id"]
    current = [r for r in db.identities_of(key) if r["provider"] == PASSWORD]
    if not current:
        name = normalize_login(login)
        if db.find_identity(PASSWORD, name):
            raise AccountError("这个登录名已经有人用了。")
    if not db.use_invite(_token_hash(token), _stamp(now or datetime.now())):
        raise AccountError("链接无效或已过期，请找管理员重新发一个。")
    if current:
        db.set_identity_secret(PASSWORD, current[0]["subject"], hash_password(password))
    else:
        try:
            db.add_identity(PASSWORD, name, key, hash_password(password))
        except sqlite3.IntegrityError as exc:
            raise AccountError("这个登录名已经有人用了。") from exc
    return key


def logins(key: str) -> dict:
    rows = db.identities_of(key)
    return {"feishu": feishu_id(key) is not None,
            "login": next((r["subject"] for r in rows if r["provider"] == PASSWORD), "")}


# ── 操作：管理员建账号、发链接 ───────────────────────────────────

def _admin(principal: ops.Principal) -> bool:
    """只在网页后台由管理员本人操作：链接里带一次性令牌，不交给外部 AI。"""
    return principal.via == "web" and access.is_active_admin(principal.user)


@ops.op("account.create", "新建一个不用飞书的账号（中性编号），再用 account.invite 发设置口令的链接。", {
    "name": {"type": "string", "description": "姓名"},
    "role": {"type": "string", "enum": ["pm", "member"], "description": "角色，默认 member"},
    "project": {"type": "string", "description": "所属项目"}},
    required=("name", "project"), mode="action", allow=_admin)
def create(args, principal):
    name = " ".join(args["name"].split())[:40]
    if not name:
        raise ops.OpError("invalid_argument", "姓名不能为空。")
    project = args["project"].strip()
    try:
        access.check_project(principal.user, project)
    except access.ProjectAccessError as exc:
        raise ops.OpError("invalid_argument", f"项目「{project}」不存在或已关闭。") from exc
    key = new_key()
    db.upsert_user(key, name=name, role=args.get("role") or "member", project=project, status="active")
    return {"open_id": key, "name": name, "role": args.get("role") or "member", "project": project,
            "ref": key}


@ops.op("account.invite", "给账号发一个设置或重设口令的一次性链接（72 小时有效，之前的作废）。", {
    "open_id": {"type": "string", "description": "账号编号"}},
    required=("open_id",), mode="action", allow=_admin)
def send_invite(args, principal):
    try:
        token = invite(args["open_id"], principal.open_id)
    except AccountError as exc:
        raise ops.OpError("not_found", str(exc)) from exc
    import config
    base = (config.WEB_PUBLIC_URL or "").rstrip("/")
    return {"open_id": args["open_id"], "ref": args["open_id"], "hours": INVITE_HOURS,
            "link": f"{base}/app/password?token={token}"}
