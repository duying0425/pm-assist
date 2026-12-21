"""个人密钥：识别账号的长期密钥，按用途授权（docs/架构/个人密钥.md）。

* 密钥属于一个账号（users.open_id），是一种**凭证**，不是登录方式：拿着它只能做它被授权的用途，
  开不了网页会话，也管不了密钥本身（发放、重新生成只在已登录的网页上做）。
* 用途（scope）由用到它的模块登记一次，像 settings.define：
  ``INGEST = user_keys.scope("ingest", label="会议投递", description=..., allow=access.is_active_staff)``。
  用途写明谁能拿（allow）、能不能放在链接里（in_url，只给只读的订阅类用途）。
  鉴权一律 ``user_keys.authenticate(token, "ingest", ...)``，不再各自比对密钥。
* 一人可以有多把，每把选一个或几个用途、可带一个生成工具（channel，投递时登记用）。
  库里只存 SHA-256 哈希和前缀（pk_xxxxxxxx，用来认是哪一把）；明文只在生成时显示一次。
* 每次用都记最后使用时间、用途、来源地址和次数；发放、重新生成、吊销记 op_log（经操作层）。
* 旧配置 INGEST_KEYS 启动时导入成「配置导入」的密钥（只有投递用途），之后照样能用；在后台吊销即失效，
  从 .env 删掉也会在下次启动时吊销。新密钥一律在网页上生成。
"""
from __future__ import annotations

import hashlib
import hmac
import importlib
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

import access
import db
import ops
import settings

log = logging.getLogger(__name__)

PREFIX = "pk_"
SHOWN = 11                      # 对外显示的前缀长度：pk_ + 8 位
CHANNEL_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,31}")
URL_PARAM = "key"
_MODULES = ("intake", "mcp_server", "feeds", "key_check")   # 登记了用途的模块；列用途前先导入

MAX_PER_USER = settings.define(
    "user_key_max_per_user", group="系统", label="每人最多几把个人密钥", kind="int", default=10,
    minimum=1, maximum=50, description="一个账号同时有效的个人密钥上限（吊销的不算）。")
ROTATE_GRACE = settings.define(
    "user_key_rotate_grace_hours", group="系统", label="重新生成后旧密钥保留", kind="float", default=24,
    minimum=0, maximum=720, unit="小时",
    description="重新生成密钥后，旧密钥还能用多久，留时间去改豆包等工作流里的配置；0 表示立即失效。")
EXPIRE_DAYS = settings.define(
    "user_key_expire_days", group="系统", label="新密钥有效期", kind="int", default=0, minimum=0, maximum=3650,
    unit="天", description="新生成的密钥多少天后自动失效；0 表示不过期（要吊销或重新生成才失效）。")


class KeyRefused(Exception):
    """鉴权失败：status_code 给 HTTP 入口，消息给调用方看（不含密钥）。"""

    def __init__(self, message: str, status_code: int = 401):
        super().__init__(message)
        self.status_code = status_code


# ── 用途登记 ─────────────────────────────────────────────────────

@dataclass(frozen=True)
class Scope:
    name: str
    label: str
    description: str
    allow: Callable[[dict], bool]
    deny_message: str
    in_url: bool = False
    path: str = ""          # in_url 用途的地址（如 /feed/calendar.ics）：生成密钥时直接给出带密钥的链接


_SCOPES: dict[str, Scope] = {}


def scope(name: str, *, label: str, description: str, allow: Callable[[dict], bool] = access.is_active_user,
          deny_message: str = "账号没有这个用途的权限", in_url: bool = False, path: str = "") -> Scope:
    """登记一个用途并返回它。in_url=True 的用途才接受放在链接参数里的密钥，只给只读用途；
    这类用途给了 path，生成密钥时直接返回带密钥的链接。"""
    if not re.fullmatch(r"[a-z][a-z0-9_.]{1,31}", name):
        raise ValueError(f"bad scope name {name!r}")
    if path and not (in_url and path.startswith("/")):
        raise ValueError(f"scope {name}: path is only for in_url scopes")
    found = _SCOPES.get(name)
    made = Scope(name, label, description, allow, deny_message, in_url, path)
    if found and (found.label, found.in_url) != (label, in_url):
        raise ValueError(f"scope {name} declared twice with different meaning")
    _SCOPES[name] = found or made
    return _SCOPES[name]


def scopes() -> dict[str, Scope]:
    for module in _MODULES:
        importlib.import_module(module)
    return _SCOPES


def scopes_for(user: dict) -> list[Scope]:
    return [s for s in scopes().values() if s.allow(user)]


# ── 密钥本身 ─────────────────────────────────────────────────────

def digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _new_token() -> str:
    return PREFIX + secrets.token_urlsafe(32)


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _now() -> datetime:
    return datetime.now()


def mask(token: str) -> str:
    """日志和回显里只留前缀。"""
    token = token or ""
    return token[:SHOWN] + "…" if len(token) > SHOWN else "…"


_URL_KEY = re.compile(rf"([?&]{URL_PARAM}=)[^&\s\"']+")


def redact(text: str) -> str:
    """把链接里的 key=… 换成前缀，访问日志、错误信息里用。"""
    return _URL_KEY.sub(lambda m: m.group(1) + mask(m.group(0)[len(m.group(1)):]), text or "")


class RedactFilter(logging.Filter):
    """装在访问日志上：带密钥的链接不落盘。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        return True


def install_log_filter() -> None:
    for name in ("uvicorn.access", "uvicorn.error"):
        logger = logging.getLogger(name)
        if not any(isinstance(f, RedactFilter) for f in logger.filters):
            logger.addFilter(RedactFilter())


def state(row: dict, now: str | None = None) -> str:
    now = now or _stamp(_now())
    if row["revoked_at"]:
        return "revoked"
    if row["expires_at"] and row["expires_at"] <= now:
        return "expired"
    return "expiring" if row["expires_at"] else "active"


STATE_NAMES = {"active": "有效", "expiring": "有效（到期失效）", "expired": "已过期", "revoked": "已吊销"}


def _scope_list(row: dict) -> list[str]:
    return [s for s in (row.get("scopes") or "").split(",") if s]


# ── 鉴权 ─────────────────────────────────────────────────────────

@dataclass
class Credential:
    key_id: int
    user: dict
    channel: str          # 生成工具，没设为空串
    scope: str            # 通过的第一个用途
    granted: tuple[str, ...] = ()   # 这次请求接受的用途里，这把密钥开通且账号够格的全部用途


def authenticate(token: str, scope_name: str | tuple[str, ...], *, in_url: bool = False,
                 source: str = "") -> Credential:
    """核对一把密钥能不能用于 scope_name（可给几个，开通其中任一即可），能用就记一次使用。

    失败抛 KeyRefused，消息里不带密钥。"""
    names = (scope_name,) if isinstance(scope_name, str) else tuple(scope_name)
    known = scopes()
    for name in names:
        if name not in known:
            raise ValueError(f"unknown scope {name}")
    wanted = [known[name] for name in names]
    labels = "、".join(f"「{w.label}」" for w in wanted)
    token = (token or "").strip()
    if not token:
        raise KeyRefused("缺少密钥")
    if in_url and not all(w.in_url for w in wanted):
        raise KeyRefused(f"{labels}的密钥只能放在 Authorization 请求头里，不能放在链接里", 400)
    hashed = digest(token)
    row = db.get_user_key(hashed)
    if row is None and _in_config(hashed):
        sync_config()
        row = db.get_user_key(hashed)
    # 再比一次原文哈希，防止查询路径上的意外（大小写、编码）
    if row is None or not hmac.compare_digest(row["key_hash"], hashed):
        raise KeyRefused("密钥无效")
    now = _stamp(_now())
    current = state(row, now)
    if current in ("revoked", "expired"):
        raise KeyRefused("密钥已吊销" if current == "revoked" else "密钥已过期")
    opened = [w for w in wanted if w.name in _scope_list(row)]
    if not opened:
        raise KeyRefused(f"这把密钥没有开通{labels}用途", 403)
    user = db.get_user(row["owner"])
    if not user:
        raise KeyRefused("密钥登记的账号尚未注册", 403)
    if user.get("status") != "active":
        raise KeyRefused(f"密钥登记的账号状态为 {user.get('status') or '未知'}，必须为 active", 403)
    granted = tuple(w.name for w in opened if w.allow(user))
    if not granted:
        raise KeyRefused(f"密钥登记的账号{opened[0].deny_message}", 403)
    db.touch_user_key(row["id"], now, ",".join(granted), source[:64])
    log.info("user key used id=%s prefix=%s scope=%s owner=%s", row["id"], row["prefix"], ",".join(granted),
             row["owner"])
    return Credential(row["id"], user, row["channel"] or "", granted[0], granted)


def from_request(request, scope_name: str) -> Credential:
    """HTTP 入口用：先看 Authorization: Bearer，用途允许时再看链接参数 key。"""
    header = request.headers.get("authorization", "")
    token, in_url = (header[7:], False) if header.startswith("Bearer ") else ("", False)
    if not token and URL_PARAM in request.query_params:
        token, in_url = request.query_params.get(URL_PARAM, ""), True
    return authenticate(token, scope_name, in_url=in_url, source=client_address(request))


def client_address(request) -> str:
    """来源地址：网关和 Cloudflare 转发时取最前一跳。"""
    for name in ("cf-connecting-ip", "x-forwarded-for", "x-real-ip"):
        value = request.headers.get(name, "")
        if value:
            return value.split(",")[0].strip()
    return request.client.host if getattr(request, "client", None) else ""


# ── 旧配置 INGEST_KEYS ────────────────────────────────────────────

def _in_config(hashed: str) -> bool:
    import config
    return any(hmac.compare_digest(digest(e["key"]), hashed) for e in config.INGEST_KEYS)


def sync_config(entries: list[dict] | None = None) -> int:
    """把 INGEST_KEYS 的每一项登记成「配置导入」的投递密钥（只存哈希），幂等。

    已登记的：配置里的渠道和上传人照配置更新，吊销的保持吊销；从配置里删掉的配置导入密钥标为吊销。
    返回新登记的条数。"""
    import accounts
    import config

    entries = config.INGEST_KEYS if entries is None else entries
    seen, added = set(), 0
    for entry in entries:
        hashed = digest(entry["key"])
        seen.add(hashed)
        owner = accounts.from_feishu(entry["uploader_open_id"]) or entry["uploader_open_id"]
        if db.upsert_config_key(hashed, owner=owner, channel=entry["channel"], prefix=entry["key"][:8]):
            added += 1
    db.revoke_config_keys_except(seen, _stamp(_now()))
    return added


# ── 操作：列出、生成、重新生成、吊销 ────────────────────────────────
# 列出谁都能从各入口调（MCP 也行，只给前缀）；生成和重新生成会显示明文，只在网页上；吊销网页和飞书命令都行。

def _web_only(principal: ops.Principal) -> bool:
    return principal.via == "web" and access.is_active_user(principal.user)


def _manage(principal: ops.Principal) -> bool:
    return principal.via in ("web", "command") and access.is_active_user(principal.user)


def _public(row: dict, names: dict[str, str] | None = None, now: str | None = None) -> dict:
    all_scopes = scopes()
    current = state(row, now)
    return {
        "id": row["id"], "ref": f"K{row['id']}", "prefix": row["prefix"], "label": row["label"],
        "owner": row["owner"], "owner_name": (names or {}).get(row["owner"], ""),
        "scopes": [{"name": s, "label": all_scopes[s].label if s in all_scopes else s} for s in _scope_list(row)],
        "channel": row["channel"], "source": row["source"],
        "state": current, "state_name": STATE_NAMES[current],
        "created_at": row["created_at"], "created_by": row["created_by"], "expires_at": row["expires_at"],
        "last_used_at": row["last_used_at"], "last_used_scope": row["last_used_scope"],
        "last_used_from": row["last_used_from"], "use_count": row["use_count"],
        "revoked_at": row["revoked_at"], "revoke_reason": row["revoke_reason"], "replaced_by": row["replaced_by"],
    }


def _key_id(value) -> int:
    match = re.fullmatch(r"[Kk]?(\d+)", str(value).strip())
    if not match:
        raise ops.OpError("invalid_argument", f"密钥编号「{value}」不对，应为 K3 这样的格式。")
    return int(match.group(1))


def _own_row(principal: ops.Principal, value) -> dict:
    row = db.get_user_key_by_id(_key_id(value))
    if not row or row["owner"] != principal.open_id and not access.is_active_admin(principal.user):
        raise ops.OpError("not_found", f"找不到你的密钥 K{_key_id(value)}。")
    return row


def _clean_scopes(raw, owner: dict) -> list[str]:
    names = [s.strip() for s in (raw if isinstance(raw, list) else str(raw or "").split(",")) if s.strip()]
    if not names:
        raise ops.OpError("invalid_argument", "至少选一个用途。")
    known = scopes()
    for name in names:
        if name not in known:
            raise ops.OpError("invalid_argument", f"没有「{name}」这个用途，可选：{'、'.join(known)}。")
        if not known[name].allow(owner):
            raise ops.OpError("no_permission", f"这个账号{known[name].deny_message}，不能开通「{known[name].label}」。")
    return list(dict.fromkeys(names))


def _clean_channel(value) -> str:
    value = str(value or "").strip().lower()
    if value and not CHANNEL_RE.fullmatch(value):
        raise ops.OpError("invalid_argument", "生成工具只能用小写字母、数字和 _ . -，如 doubao。")
    return value


def _issue(owner: dict, scope_names: list[str], *, label: str, channel: str, by: str,
           replaces: int | None = None, conn=None) -> tuple[str, dict]:
    token = _new_token()
    days = EXPIRE_DAYS.get()
    expires = _stamp(_now() + timedelta(days=days)) if days else ""
    key_id = db.add_user_key(owner=owner["open_id"], key_hash=digest(token), prefix=mask(token)[:-1],
                             label=label, scopes=",".join(scope_names), channel=channel,
                             created_by=by, expires_at=expires, conn=conn)
    return token, db.get_user_key_by_id(key_id, conn=conn)


SCOPE_ARG = {"type": "array", "items": {"type": "string"},
             "description": "用途名列表，如 [\"ingest\"]；可选的用途见 key.list 返回的 available_scopes"}


@ops.op("key.list", "列出我的个人密钥（只给前缀、用途、最后使用时间，不给密钥本身）。管理员可列全部或指定账号。", {
    "owner": {"type": "string", "description": "账号编号；只有管理员能填，填 all 列全部"},
    "include_revoked": {"type": "boolean", "description": "是否列出已吊销、已过期的，默认否"}})
def list_keys(args, principal):
    owner = args.get("owner") or principal.open_id
    if owner != principal.open_id and not access.is_active_admin(principal.user):
        raise ops.OpError("no_permission", "只有管理员能看别人的密钥。")
    rows = db.list_user_keys(None if owner == "all" else owner)
    now = _stamp(_now())
    if not args.get("include_revoked"):
        rows = [r for r in rows if state(r, now) not in ("revoked", "expired")]
    names = {u["open_id"]: u.get("name", "") for u in db.list_users()}
    return {"items": [_public(r, names, now) for r in rows],
            "available_scopes": [{"name": s.name, "label": s.label, "description": s.description,
                                  "in_url": s.in_url} for s in scopes_for(principal.user)]}


@ops.op("key.create", "生成一把个人密钥，明文只在返回里出现这一次。", {
    "scopes": SCOPE_ARG,
    "label": {"type": "string", "description": "备注，如「我的豆包工作流」"},
    "channel": {"type": "string", "description": "投递用：资料由哪个工具生成，如 doubao；留空按资料文件头"},
    "owner": {"type": "string", "description": "给谁生成；只有管理员能给别人生成，留空是自己"}},
    required=("scopes",), mode="action", allow=_web_only)
def create(args, principal):
    owner_id = (args.get("owner") or principal.open_id).strip()
    if owner_id != principal.open_id and not access.is_active_admin(principal.user):
        raise ops.OpError("no_permission", "只有管理员能给别人生成密钥。")
    owner = db.get_user(owner_id)
    if not owner or not access.is_active_user(owner):
        raise ops.OpError("not_found", "没有这个启用的账号。")
    scope_names = _clean_scopes(args["scopes"], owner)
    label, channel = " ".join(str(args.get("label") or "").split())[:40], _clean_channel(args.get("channel"))
    if db.count_live_user_keys(owner_id, _stamp(_now())) >= MAX_PER_USER.get():
        raise ops.OpError("conflict", f"每人最多 {MAX_PER_USER.get()} 把有效密钥，请先吊销不用的。")
    token, row = _issue(owner, scope_names, label=label, channel=channel, by=principal.open_id)
    _tell_owner(owner_id, principal, f"管理员给你生成了个人密钥 {row['prefix']}（用途：{_labels(scope_names)}）。")
    return {**_public(row), "key": token, "links": links(token, scope_names), "project": "", "ref": f"K{row['id']}",
            "message": "密钥只显示这一次，请马上复制保存；丢了只能重新生成。"}


@ops.op("key.rotate", "重新生成一把密钥：发新密钥（明文只显示一次），旧的按设置保留一段时间后失效。", {
    "id": {"type": "string", "description": "密钥编号，如 K3"}},
    required=("id",), mode="action", allow=_web_only)
def rotate(args, principal):
    row = _own_row(principal, args["id"])
    if state(row) in ("revoked", "expired"):
        raise ops.OpError("conflict", f"K{row['id']} 已失效，请直接生成新的。")
    owner = db.get_user(row["owner"]) or {}
    if not access.is_active_user(owner):
        raise ops.OpError("conflict", "密钥的账号已停用。")
    grace = ROTATE_GRACE.get()
    now = _now()
    with db.transaction(write=True) as conn:
        token, new = _issue(owner, _clean_scopes(_scope_list(row), owner), label=row["label"], channel=row["channel"],
                            by=principal.open_id, conn=conn)
        if grace > 0:
            ends = _stamp(now + timedelta(hours=grace))
            db.retire_user_key(row["id"], replaced_by=new["id"], expires_at=min(ends, row["expires_at"] or ends),
                               conn=conn)
        else:
            db.revoke_user_key(row["id"], _stamp(now), principal.open_id, f"已重新生成为 K{new['id']}", conn=conn)
            db.retire_user_key(row["id"], replaced_by=new["id"], expires_at=row["expires_at"], conn=conn)
    _tell_owner(row["owner"], principal, f"管理员重新生成了你的个人密钥 {row['prefix']}，新密钥 {new['prefix']}。")
    old_until = f"旧密钥 {row['prefix']} 到 {ends} 失效" if grace > 0 else f"旧密钥 {row['prefix']} 已失效"
    return {**_public(new), "key": token, "links": links(token, _scope_list(new)), "project": "",
            "ref": f"K{new['id']}", "replaces": f"K{row['id']}",
            "message": f"新密钥只显示这一次，请马上复制并换到工作流里；{old_until}。"}


@ops.op("key.revoke", "吊销一把个人密钥，立即失效，不能恢复。", {
    "id": {"type": "string", "description": "密钥编号，如 K3"},
    "reason": {"type": "string", "description": "原因，可不填"}},
    required=("id",), mode="action", allow=_manage, destructive=True)
def revoke(args, principal):
    row = _own_row(principal, args["id"])
    if row["revoked_at"]:
        return {"id": row["id"], "ref": f"K{row['id']}", "prefix": row["prefix"], "changed": False,
                "message": f"K{row['id']} 之前已吊销。"}
    reason = " ".join(str(args.get("reason") or "").split())[:100]
    db.revoke_user_key(row["id"], _stamp(_now()), principal.open_id, reason)
    _tell_owner(row["owner"], principal, f"管理员吊销了你的个人密钥 {row['prefix']}" + (f"：{reason}" if reason else "。"))
    return {"id": row["id"], "ref": f"K{row['id']}", "prefix": row["prefix"], "changed": True,
            "message": f"已吊销 K{row['id']}（{row['prefix']}…），用它的工作流会收到 401。"}


def links(token: str, scope_names) -> list[dict]:
    """带密钥的订阅链接（只有 in_url 且登记了 path 的用途），生成时和明文一起显示一次。"""
    import config
    known = scopes()
    return [{"scope": name, "label": known[name].label, "url": f"{config.WEB_PUBLIC_URL}{known[name].path}?{URL_PARAM}={token}"}
            for name in scope_names if name in known and known[name].in_url and known[name].path]


def _labels(names) -> str:
    known = scopes()
    return "、".join(known[n].label if n in known else n for n in names)


def _tell_owner(owner: str, principal: ops.Principal, text: str) -> None:
    """管理员动了别人的密钥，记进对方的通知（发件箱，后台发）。"""
    if owner == principal.open_id:
        return
    try:
        import background
        import notify
        background.spawn(notify.push(owner, text, kind="account"), name="user key notice")
    except Exception:
        log.exception("could not queue user key notice")


# ── 飞书命令 /key ────────────────────────────────────────────────

HELP = (
    "**个人密钥（仅私聊）**\n\n"
    "- `/key list`（或 `/key`）列出我的个人密钥（只显示前缀、用途和最后使用时间）\n"
    "- `/key revoke K3 [原因]` 吊销一把，立即失效\n"
    "- `/key new` 告诉你去哪里生成：生成和重新生成只在网页端（/app 右上角「个人密钥」）做，密钥只显示一次，不在聊天里发。"
)


def command(args: list[str], principal: ops.Principal) -> str:
    sub = args[0].lower() if args else ""
    try:
        if sub in ("", "list"):
            return _format(ops.call("key.list", {}, principal))
        if sub == "revoke":
            if len(args) < 2:
                return "用法：/key revoke K3 [原因]"
            return ops.call("key.revoke", {"id": args[1], "reason": " ".join(args[2:])}, principal)["message"]
        if sub in ("new", "create", "rotate"):
            return _web_hint()
    except ops.OpError as exc:
        return exc.message
    return HELP


def _web_hint() -> str:
    import config
    return f"密钥只在网页端生成，明文只显示一次：{config.WEB_PUBLIC_URL}/app/ 右上角「个人密钥」。"


def _format(result: dict) -> str:
    if not result["items"]:
        return "你还没有个人密钥。" + _web_hint()
    lines = ["**我的个人密钥**"]
    for item in result["items"]:
        used = f"最后使用 {item['last_used_at'][:16]}" if item["last_used_at"] else "还没用过"
        extra = f"，{item['state_name']} {item['expires_at'][:16]}" if item["state"] == "expiring" else ""
        lines.append(f"- K{item['id']}｜{item['prefix']}…｜{'、'.join(s['label'] for s in item['scopes'])}"
                     f"{'｜' + item['label'] if item['label'] else ''}｜{used}{extra}")
    lines.append("吊销：/key revoke K编号")
    return "\n".join(lines)
