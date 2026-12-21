"""认证跳板 Hub：兄弟应用复用本应用的飞书凭证完成 OAuth，APP_SECRET 不出本服务。

由 hub_main.py 独立进程运行（127.0.0.1:8002），与 pm-assist 业务进程（8000）隔离，
业务发版重启不影响其他应用的认证。对外 URL 恒为 https://pm.tmhcorps.cn/hub/...
（nginx location /hub/ 转发），飞书侧回调配置永不变化。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Iterable

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, StrictBool

import feishu
from config import (
    ADMIN_OPEN_IDS, FEISHU_APP_ID, FEISHU_APP_SECRET, HUB_ADMIN_API_KEY,
    HUB_CALLBACK_URI, HUB_SECRET, HUB_TOKEN_DB_PATH,
)
from hub_tokens import HubTokenStore

log = logging.getLogger("auth_hub")
router = APIRouter(prefix="/hub")

_FEISHU_AUTHORIZE = "https://open.feishu.cn/open-apis/authen/v1/authorize"
_FEISHU_TOKEN_V2 = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
_FEISHU_USER_INFO = "https://open.feishu.cn/open-apis/authen/v1/user_info"

_STATE_TTL = 600      # 授权跳转 state 有效期（秒）
_AUTH_CODE_TTL = 300  # 一次性 auth_code 有效期（秒）
_SESSION_EXTEND_GAP = 86400  # 会话顺延的最小间隔（秒）：超过 1 天没顺延才往后推
SESSION_COOKIE = "hub_session"

# hub 配置文件：全局授权 scope + client 注册表，每次请求现读，改动免重启
_HUB_CONFIG_FILE = Path(__file__).with_name("hub_config.json")

# 一次性 auth_code -> {client_id, open_id, name, exp}，用后即删；单进程部署故存内存即可
_auth_codes: dict[str, dict] = {}
_token_store: HubTokenStore | None = None
_token_locks: dict[str, asyncio.Lock] = {}
_REFRESH_MARGIN = 300


def token_store() -> HubTokenStore:
    global _token_store
    if _token_store is None:
        _token_store = HubTokenStore(HUB_TOKEN_DB_PATH)
    return _token_store


def _token_lock(open_id: str) -> asyncio.Lock:
    # 部署为一个 uvicorn 进程；同一人的换发/续期共用此锁。
    return _token_locks.setdefault(open_id, asyncio.Lock())


def _authorize_url(client_id: str) -> str:
    return HUB_CALLBACK_URI.rsplit("/", 1)[0] + "/authorize?" + urllib.parse.urlencode({
        "client_id": client_id,
    })


def _authorization_required(client_id: str) -> HTTPException:
    return HTTPException(status_code=409, detail={
        "code": "authorization_required",
        "message": "请在接入应用中重新登录飞书，授权成功后即可取 token。",
        "authorize_url": _authorize_url(client_id),
    })


def _legacy_token_response(grant: dict) -> dict:
    now = time.time()
    return {
        "access_token": grant["access_token"],
        "refresh_token": grant["refresh_token"],
        "expires_in": max(0, int(grant["expires_at"] - now)),
        "refresh_token_expires_in": max(0, int(grant["refresh_expires_at"] - now)),
    }


async def _request_refresh(client_id: str, refresh_token: str) -> dict:
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post(_FEISHU_TOKEN_V2, json={
                "grant_type": "refresh_token",
                "client_id": FEISHU_APP_ID,
                "client_secret": FEISHU_APP_SECRET,
                "refresh_token": refresh_token,
            }, timeout=10)
        d = r.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(status_code=502, detail="飞书刷新服务暂时不可用") from None
    if r.status_code != 200 or d.get("code") != 0:
        log.warning("refresh failed client=%s code=%s", client_id, d.get("code"))
        # 原客户端依赖 20073 等飞书错误码提示重新登录。
        raise HTTPException(status_code=400, detail={"code": d.get("code"),
                                                    "msg": "飞书拒绝刷新凭证"})
    if not d.get("access_token") or not d.get("refresh_token") or d.get("expires_in", 0) <= 0:
        raise HTTPException(status_code=502, detail="飞书返回的凭证不完整")
    return d


def _refreshed_grant(previous: dict, data: dict) -> dict:
    now = time.time()
    return {
        "open_id": previous["open_id"], "name": previous["name"],
        "access_token": data["access_token"], "refresh_token": data["refresh_token"],
        "expires_at": now + data["expires_in"],
        "refresh_expires_at": now + data.get("refresh_token_expires_in", 0),
    }


async def _managed_token(open_id: str, force_refresh: bool = False,
                         presented_refresh: str | None = None,
                         client_id: str = "", touch: bool = True) -> tuple[dict, bool]:
    """管这个人唯一的一份授权；刷新只有这一个入口。
    client_id 只用于 409 时拼授权入口地址（缺省用这个人最近登录的应用）。
    touch=False 给后台续期用：不算这个人「用过」。"""
    async with _token_lock(open_id):
        grant = token_store().get_grant(open_id)
        if not grant:
            raise _authorization_required(client_id or token_store().latest_client(open_id) or "")
        # 旧客户端拿着轮换前的刷新凭证时，返回 Hub 当前凭证，避免重复使用一次性凭证。
        force = force_refresh or (presented_refresh is not None and hmac.compare_digest(
            presented_refresh.encode(), grant["refresh_token"].encode()
        ))
        if not force and grant["expires_at"] > time.time() + _REFRESH_MARGIN:
            if touch:
                token_store().touch_grant(open_id)
            return grant, False
        if not grant["refresh_token"] or grant["refresh_expires_at"] <= time.time():
            raise _authorization_required(client_id or token_store().latest_client(open_id) or "")
        try:
            data = await _request_refresh(
                client_id or token_store().latest_client(open_id) or open_id,
                grant["refresh_token"])
        except HTTPException as exc:
            if isinstance(exc.detail, dict) and exc.detail.get("code") == 20073:
                token_store().invalidate_refresh(open_id)
                raise _authorization_required(
                    client_id or token_store().latest_client(open_id) or "") from None
            raise
        saved = token_store().save_grant(_refreshed_grant(grant, data),
                                          previous_refresh_token=grant["refresh_token"], used=touch)
        log.info("managed token refreshed open_id=%s", open_id)
        return saved, True


def _require_admin(authorization: str):
    if not HUB_ADMIN_API_KEY or not ADMIN_OPEN_IDS:
        raise HTTPException(status_code=503, detail="后台 token API 尚未配置")
    scheme, _, key = authorization.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        key.encode(), HUB_ADMIN_API_KEY.encode()
    ):
        raise HTTPException(status_code=401, detail="invalid admin API key")


def _admin_accounts() -> list[dict]:
    # 授权按人一份，不再按应用过滤
    return [a for a in token_store().list_accounts() if a["open_id"] in ADMIN_OPEN_IDS]


class UserTokenRequest(BaseModel):
    client_id: str | None = None
    open_id: str | None = None
    force_refresh: StrictBool = False


# feishu_keepalive 配置段缺省值：最近 30 天用过、到期前 48 小时续、每小时跑一轮
_KEEPALIVE_DEFAULTS = {"days": 30, "margin_hours": 48, "interval_seconds": 3600}


def keepalive_settings(cfg: dict) -> dict:
    """读 feishu_keepalive 配置段；缺省用默认值，出现非正数视为配置错误。"""
    raw = cfg.get("feishu_keepalive")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("feishu_keepalive 必须为对象")
    out = {}
    for key, default in _KEEPALIVE_DEFAULTS.items():
        value = raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f"feishu_keepalive.{key} 必须为正数")
        out[key] = value
    return out


# sso 配置段缺省值：登录会话保持 30 天
_SSO_DEFAULTS = {"login_days": 30}


def sso_settings(cfg: dict) -> dict:
    """读 sso 配置段；缺省用默认值，login_days 必须是 1–365 的整数。"""
    raw = cfg.get("sso")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("sso 必须为对象")
    out = {}
    for key, default in _SSO_DEFAULTS.items():
        value = raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 365:
            raise ValueError(f"sso.{key} 必须为 1–365 的整数")
        out[key] = value
    return out


def load_hub_config() -> dict:
    try:
        cfg = json.loads(_HUB_CONFIG_FILE.read_text(encoding="utf-8"))
        if not isinstance(cfg.get("scopes"), list) or not cfg["scopes"]:
            raise ValueError("scopes 必须为非空数组")
        if not isinstance(cfg.get("clients"), list) or not cfg["clients"]:
            raise ValueError("clients 必须为非空数组")
        for i, c in enumerate(cfg["clients"]):
            if not isinstance(c, dict):
                raise ValueError(f"clients[{i}] 必须为对象")
            if c.get("tokens", "legacy") not in ("hub", "legacy", "none"):
                raise ValueError(f'clients[{i}].tokens 只能为 "hub"、"legacy" 或 "none"')
        keepalive_settings(cfg)
        sso_settings(cfg)
    except (OSError, ValueError) as e:
        log.error("hub_config.json 加载失败: %s", e)
        raise HTTPException(status_code=500, detail="hub 配置加载失败，请检查 hub_config.json")
    return cfg


def _clients(cfg: dict) -> dict:
    if any(str(c["id"]).startswith(INTERNAL_PREFIX) for c in cfg["clients"]):
        log.error("hub_config.json 的 clients.id 不能以 %s 开头", INTERNAL_PREFIX)
        raise HTTPException(status_code=500, detail="hub 配置有误，请检查 hub_config.json")
    return {c["id"]: c for c in cfg["clients"]}


# ── client 凭证校验 ──────────────────────────────────────────

def _require_client(data: dict) -> dict:
    c = _clients(load_hub_config()).get(str(data.get("client_id", "")))
    if not c or not hmac.compare_digest(
        c["secret"].encode(), str(data.get("client_secret", "")).encode()
    ):
        raise HTTPException(status_code=401, detail="invalid client credentials")
    return c


# ── state 签名（无状态 HMAC，防伪造/防 CSRF）──────────────────

def sign(payload: str) -> str:
    return hmac.new(HUB_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _make_state(client_id: str, client_state: str) -> str:
    # client_state 放最后，允许其自身包含任意字符
    payload = f"{client_id}:{int(time.time())}:{secrets.token_hex(8)}:{client_state}"
    return f"{payload}:{sign(payload)}"


def _read_state(state: str) -> dict | None:
    try:
        client_id, ts, nonce, rest = state.split(":", 3)
        client_state, sig = rest.rsplit(":", 1)
        payload = f"{client_id}:{ts}:{nonce}:{client_state}"
    except ValueError:
        return None
    if not hmac.compare_digest(sign(payload).encode(), sig.encode()):
        return None
    if int(ts) + _STATE_TTL < time.time():
        return None
    return {"client_id": client_id, "client_state": client_state}


# ── 飞书登录（兄弟应用与 Hub 自带的登录流程共用）──────────────

# state 的 client 段以此开头的，是 Hub 自带的登录流程，不是兄弟应用
INTERNAL_PREFIX = "@"

# 处理函数参数：请求、发起时给 state 带上的值、飞书 code、飞书 error
InternalCallback = Callable[[Request, str, str, str], Awaitable[Response]]
_internal_callbacks: dict[str, InternalCallback] = {}


def register_internal_callback(name: str, handler: InternalCallback) -> None:
    """登记一个 Hub 自带的登录流程；飞书回调按 state 里的名字转给它。"""
    if not name.startswith(INTERNAL_PREFIX):
        raise ValueError(f"名称必须以 {INTERNAL_PREFIX} 开头")
    _internal_callbacks[name] = handler


def feishu_login_url(client_id: str, client_state: str, scopes: Iterable[str] = ()) -> str:
    """飞书授权页地址；不给 scopes 时只确认身份。"""
    params = {"client_id": FEISHU_APP_ID, "redirect_uri": HUB_CALLBACK_URI}
    if scope := " ".join(scopes):
        params["scope"] = scope
    params["state"] = _make_state(client_id, client_state)
    return f"{_FEISHU_AUTHORIZE}?{urllib.parse.urlencode(params)}"


@dataclass(frozen=True)
class FeishuIdentity:
    """飞书 code 换到的用户身份和凭证。"""

    open_id: str
    name: str
    grant: dict
    received_at: float


class FeishuLoginError(Exception):
    """飞书登录失败；message 可直接显示给用户。"""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.message = message
        self.status = status


async def feishu_identity(code: str, client_id: str) -> FeishuIdentity:
    """用飞书 code 换凭证并取用户身份；client_id 只用于日志。"""
    async with httpx.AsyncClient() as client:
        r = await client.post(_FEISHU_TOKEN_V2, json={
            "grant_type": "authorization_code",
            "client_id": FEISHU_APP_ID,
            "client_secret": FEISHU_APP_SECRET,
            "code": code,
            "redirect_uri": HUB_CALLBACK_URI,
        }, timeout=10)
    data = r.json()
    if data.get("code") != 0:
        log.warning("token exchange failed client=%s code=%s msg=%s",
                    client_id, data.get("code"), data.get("msg"))
        raise FeishuLoginError("换取凭证失败，请重试", 500)
    received_at = time.time()

    async with httpx.AsyncClient() as client:
        r2 = await client.get(
            _FEISHU_USER_INFO,
            headers={"Authorization": f"Bearer {data['access_token']}"},
            timeout=10,
        )
    info = r2.json().get("data", {})
    open_id = info.get("open_id", "")
    if r2.status_code != 200 or not open_id:
        raise FeishuLoginError("获取用户身份失败，请重试", 502)
    return FeishuIdentity(open_id, info.get("name", ""), data, received_at)


# ── 授权入口 / 回调（浏览器 302 链路）────────────────────────

# ── 登录会话（hub_session Cookie）──────────────────────────────

def start_session(open_id: str, name: str, cfg: dict) -> dict:
    """经飞书确认了身份后建会话，返回带 ``id``（会话号明文）的行。"""
    session_id, row = token_store().create_session(open_id, name, sso_settings(cfg)["login_days"])
    row["id"] = session_id
    return row


def attach_session(response: Response, open_id: str, name: str, cfg: dict) -> Response:
    """经飞书确认了身份后建会话并把 Cookie 挂到响应上（建会话/下发 Cookie 的唯一入口）。"""
    session = start_session(open_id, name, cfg)
    return _set_session_cookie(response, session["id"], sso_settings(cfg)["login_days"])


def _session_cookie_kwargs(days: float) -> dict:
    return {"path": "/hub", "httponly": True, "secure": True, "samesite": "lax",
            "max_age": int(days * 86400)}


def _set_session_cookie(response: Response, session_id: str, days: float) -> Response:
    response.set_cookie(SESSION_COOKIE, session_id, **_session_cookie_kwargs(days))
    return response


def _load_session(request: Request, cfg: dict) -> dict | None:
    """带有效 hub_session 时返回会话行（附 ``id``）；需要顺延时行里带 ``_extend``，
    由调用方用 ``_apply_session_extension`` 挂到响应上。"""
    session_id = request.cookies.get(SESSION_COOKIE, "")
    if not session_id:
        return None
    store = token_store()
    row = store.get_session(session_id)
    if not row:
        return None
    days = sso_settings(cfg)["login_days"]
    now = time.time()
    if row["expires_at"] - now < days * 86400 - _SESSION_EXTEND_GAP:
        # 距上次顺延超过 1 天：会话和 Cookie 一起往后推
        store.extend_session(row["id_hash"], days)
        row = store.get_session(session_id) or row
        row["id"] = session_id
        row["_extend"] = days
    else:
        store.touch_session(row["id_hash"])
    return row


def _apply_session_extension(response: Response, session: dict | None) -> Response:
    """_load_session 判定要顺延时，把新 Cookie 挂到响应上。"""
    if session and session.get("_extend"):
        _set_session_cookie(response, session["id"], session["_extend"])
    return response


@router.get("/logout")
def hub_logout(request: Request, client_id: str = ""):
    """作废当前 Hub 会话、清 Cookie，跳该应用登记的 logout_uri；
    没登记或不认识 client_id 时只显示「已退出」页，不跳转（防开放跳转）。"""
    cfg = load_hub_config()
    session_id = request.cookies.get(SESSION_COOKIE, "")
    if session_id and (row := token_store().get_session(session_id)):
        token_store().revoke_session(row["id_hash"])
    response: Response = HTMLResponse("<h3>已退出 PM 助理登录。</h3>")
    response.delete_cookie(SESSION_COOKIE, path="/hub")
    if client_id and (c := _clients(cfg).get(client_id)) and c.get("logout_uri"):
        response = RedirectResponse(c["logout_uri"], status_code=302)
    return response


def _issue_auth_code(client_id: str, open_id: str, name: str) -> str:
    """发一次性 auth_code（经飞书与免登录共用这一个发码函数，内容一样）。"""
    _purge_expired()
    auth_code = secrets.token_urlsafe(32)
    _auth_codes[auth_code] = {
        "client_id": client_id,
        "open_id": open_id,
        "name": name,
        "exp": time.time() + _AUTH_CODE_TTL,
    }
    log.info("auth_code issued client=%s open_id=%s", client_id, open_id)
    return auth_code


def _back_to_client(c: dict, client_state: str, params: dict) -> RedirectResponse:
    sep = "&" if "?" in c["redirect_uri"] else "?"
    if client_state:
        params = {**params, "state": client_state}
    return RedirectResponse(c["redirect_uri"] + sep + urllib.parse.urlencode(params))


def _redirect_with_code(c: dict, client_state: str, open_id: str, name: str) -> RedirectResponse:
    return _back_to_client(c, client_state, {"auth_code": _issue_auth_code(c["id"], open_id, name)})


def _feishu_grant_usable(open_id: str) -> bool:
    """这个人的飞书授权还能用：访问令牌没过期，或刷新令牌没过期。"""
    grant = token_store().get_grant(open_id)
    return bool(grant) and (grant["expires_at"] > time.time()
                            or (grant["refresh_token"] and grant["refresh_expires_at"] > time.time()))


@router.get("/authorize")
def hub_authorize(request: Request, client_id: str = "", state: str = "", prompt: str = ""):
    """应用登录入口。带有效 Hub 会话时按应用注册的 tokens 模式决定能否免登录：
    none 直接发码；hub 在这个人的飞书授权还能用时发码并补记应用登记；
    legacy 照旧每次去飞书。prompt=login 一律去飞书（换人、绑定飞书账号）；
    prompt=none 只试免登录，不行就带 error=login_required 回应用（应用显示自己的登录页，
    给没有飞书的口令账号留出入口）。"""
    cfg = load_hub_config()
    c = _clients(cfg).get(client_id)
    if not c:
        raise HTTPException(status_code=404, detail="未注册的接入应用")
    session = _load_session(request, cfg) if prompt != "login" else None
    if (session and c.get("tokens", "legacy") != "legacy"
            and (c.get("tokens") == "none" or _feishu_grant_usable(session["open_id"]))):
        if c.get("tokens") == "hub":
            token_store().record_client(c["id"], session["open_id"])
        response = _redirect_with_code(c, state, session["open_id"], session["name"])
        return _apply_session_extension(response, session)
    if prompt == "none":
        return _apply_session_extension(_back_to_client(c, state, {"error": "login_required"}), session)
    scopes = cfg["scopes"] if c.get("tokens", "legacy") != "none" else ()
    return RedirectResponse(feishu_login_url(client_id, state, scopes))


@router.get("/callback")
async def hub_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    parsed = _read_state(state)
    if parsed and (handler := _internal_callbacks.get(parsed["client_id"])):
        return await handler(request, parsed["client_state"], code, error)
    if error or not code or not parsed:
        return HTMLResponse("<h3>授权失败，请关闭后重试</h3>", status_code=400)
    c = _clients(load_hub_config()).get(parsed["client_id"])
    if not c:
        return HTMLResponse("<h3>未注册的接入应用</h3>", status_code=400)

    try:
        identity = await feishu_identity(code, c["id"])
    except FeishuLoginError as e:
        return HTMLResponse(f"<h3>{e.message}</h3>", status_code=e.status)
    data, received_at = identity.grant, identity.received_at

    if c.get("tokens") != "none":
        # 授权按人一份：飞书返回的授权覆盖这个人的旧授权（被替换的旧刷新令牌
        # 登记为别名，还拿着它的旧应用仍能找到这个人），并登记「登录过该应用」。
        async with _token_lock(identity.open_id):
            previous = token_store().get_grant(identity.open_id)
            token_store().save_grant({
                "open_id": identity.open_id, "name": identity.name,
                "access_token": data["access_token"], "refresh_token": data["refresh_token"],
                "expires_at": received_at + data.get("expires_in", 0),
                "refresh_expires_at": received_at + data.get("refresh_token_expires_in", 0),
            }, previous_refresh_token=(previous or {}).get("refresh_token", ""))
    token_store().record_client(c["id"], identity.open_id)

    # 经飞书确认了身份：统一建 Hub 会话并下发 Cookie
    cfg = load_hub_config()
    response = _redirect_with_code(c, parsed["client_state"], identity.open_id, identity.name)
    return attach_session(response, identity.open_id, identity.name, cfg)


# ── 换发接口（接入应用服务端 → hub）──────────────────────────

def _purge_expired():
    now = time.time()
    for k in [k for k, v in _auth_codes.items() if v["exp"] < now]:
        del _auth_codes[k]


@router.post("/api/token")
async def api_token(data: dict):
    c = _require_client(data)
    _purge_expired()
    auth_code = str(data.get("auth_code", ""))
    entry = _auth_codes.get(auth_code)
    if not entry or entry["client_id"] != c["id"]:
        raise HTTPException(status_code=400, detail="auth_code 无效或已过期")
    async with _token_lock(entry["open_id"]):
        if _auth_codes.get(auth_code) is not entry or entry["exp"] <= time.time():
            raise HTTPException(status_code=400, detail="auth_code 无效或已过期")
        del _auth_codes[auth_code]
    token_store().record_client(c["id"], entry["open_id"])
    if c.get("tokens") == "none":
        # 只换身份的应用（PM 助理网页）：不需要飞书令牌
        return {"open_id": entry["open_id"], "name": entry["name"]}
    grant, _ = await _managed_token(entry["open_id"], client_id=c["id"])
    log.info("token delivered client=%s open_id=%s", c["id"], entry["open_id"])
    if c.get("tokens") == "hub":
        # 新方式：应用不拿刷新令牌，要用飞书接口时经 /hub/api/feishu-token 现取
        return {
            "open_id": grant["open_id"], "name": grant["name"],
            "access_token": grant["access_token"],
            "expires_in": max(0, int(grant["expires_at"] - time.time())),
        }
    return {
        **_legacy_token_response(grant),
        "open_id": grant["open_id"], "name": grant["name"],
    }


@router.post("/api/feishu-token")
async def api_feishu_token(data: dict):
    """新方式：应用凭证 + open_id 换这个人当下有效的访问令牌（不含刷新令牌）。"""
    c = _require_client(data)
    if c.get("tokens") != "hub":
        raise HTTPException(status_code=403, detail="该应用未按 hub 令牌模式注册")
    open_id = str(data.get("open_id", ""))
    if not open_id:
        raise HTTPException(status_code=400, detail="open_id 不能为空")
    if not token_store().get_client_user(c["id"], open_id):
        raise HTTPException(status_code=403, detail="这个人没有登录过该应用")
    grant, _ = await _managed_token(open_id, client_id=c["id"])
    token_store().record_client(c["id"], open_id)
    log.info("feishu token delivered client=%s open_id=%s", c["id"], open_id)
    return {
        "access_token": grant["access_token"],
        "expires_in": max(0, int(grant["expires_at"] - time.time())),
        "open_id": grant["open_id"], "name": grant["name"],
    }


@router.post("/api/refresh")
async def api_refresh(data: dict):
    c = _require_client(data)
    refresh_token = str(data.get("refresh_token", ""))
    if not refresh_token:
        raise HTTPException(status_code=400, detail="refresh_token 不能为空")
    # 同一旧凭证的首次迁移也串行处理，避免向飞书重复提交一次性 refresh_token。
    legacy_key = "refresh:" + hashlib.sha256(refresh_token.encode()).hexdigest()
    async with _token_lock(legacy_key):
        alias = token_store().find_refresh(refresh_token)
        if alias:
            try:
                current, _ = await _managed_token(alias["open_id"],
                                                   presented_refresh=refresh_token,
                                                   client_id=c["id"])
            except HTTPException as exc:
                if exc.status_code == 409:
                    raise HTTPException(status_code=400, detail={
                        "code": 20073, "msg": "授权已失效，请重新登录飞书",
                    }) from None
                raise
            return _legacy_token_response(current)

        # 尚未进入 Hub 持久化的旧客户端：保留原刷新接口，成功后尝试登记用户身份。
        d = await _request_refresh(c["id"], refresh_token)
        received_at = time.time()
        try:
            async with httpx.AsyncClient() as client:
                r = await client.get(_FEISHU_USER_INFO,
                                     headers={"Authorization": "Bearer " + d["access_token"]},
                                     timeout=10)
            info = r.json().get("data", {})
            if r.status_code == 200 and info.get("open_id"):
                open_id = info["open_id"]
                async with _token_lock(open_id):
                    previous = token_store().get_grant(open_id)
                    token_store().save_grant({
                        "open_id": open_id, "name": info.get("name", ""),
                        "access_token": d["access_token"], "refresh_token": d["refresh_token"],
                        "expires_at": received_at + d["expires_in"],
                        "refresh_expires_at": received_at + d.get("refresh_token_expires_in", 0),
                    }, previous_refresh_token=refresh_token)
                token_store().record_client(c["id"], open_id)
        except (httpx.HTTPError, ValueError):
            # 上游已经轮换凭证，即使身份查询失败也必须把新凭证交还原客户端。
            log.warning("legacy token identity unavailable client=%s", c["id"])
    log.info("token refreshed client=%s", c["id"])
    return {
        "access_token": d["access_token"],
        "refresh_token": d["refresh_token"],
        "expires_in": d.get("expires_in", 0),
        "refresh_token_expires_in": d.get("refresh_token_expires_in", 0),
    }


@router.post("/api/tenant-token")
async def api_tenant_token(data: dict):
    c = _require_client(data)
    token = await feishu.get_tenant_token(FEISHU_APP_ID, FEISHU_APP_SECRET)
    log.info("tenant token delivered client=%s", c["id"])
    return {"tenant_access_token": token}


# ── 后台一键获取用户 token（独立管理 API Key）────────────────

@router.post("/api/user-token/accounts")
async def api_user_token_accounts(authorization: str = Header(default="")):
    _require_admin(authorization)
    now = time.time()
    return {"accounts": [{
        "client_id": token_store().latest_client(a["open_id"]) or "",
        "open_id": a["open_id"], "name": a["name"],
        "expires_at": datetime.fromtimestamp(a["expires_at"], timezone.utc).isoformat(),
        "refresh_available": a["refresh_expires_at"] > now,
    } for a in _admin_accounts()]}


@router.post("/api/user-token")
async def api_user_token(data: UserTokenRequest, authorization: str = Header(default="")):
    _require_admin(authorization)
    registered = _clients(load_hub_config())
    if data.open_id and data.open_id not in ADMIN_OPEN_IDS:
        raise HTTPException(status_code=403, detail="仅允许获取已配置管理员的授权 token")
    if data.client_id and data.client_id not in registered:
        raise HTTPException(status_code=404, detail="未注册的接入应用")
    # 授权按人一份：client_id 只校验注册并回显，不再影响取哪份令牌
    accounts = [a for a in _admin_accounts()
                if not data.open_id or a["open_id"] == data.open_id]
    if not accounts:
        client_id = data.client_id or next(iter(registered))
        raise _authorization_required(client_id)
    if len(accounts) != 1:
        raise HTTPException(status_code=409, detail={
            "code": "account_required", "message": "存在多个授权，请指定 open_id。",
            "accounts": [{
                "client_id": token_store().latest_client(a["open_id"]) or "",
                "open_id": a["open_id"], "name": a["name"],
            } for a in accounts],
        })
    account = accounts[0]
    client_id = data.client_id or token_store().latest_client(account["open_id"]) or ""
    grant, refreshed = await _managed_token(account["open_id"],
                                            force_refresh=data.force_refresh,
                                            client_id=client_id)
    log.info("admin user token delivered client=%s open_id=%s refreshed=%s",
             client_id, account["open_id"], refreshed)
    return {
        "user_access_token": grant["access_token"], "token_type": "Bearer",
        "expires_in": max(0, int(grant["expires_at"] - time.time())),
        "expires_at": datetime.fromtimestamp(grant["expires_at"], timezone.utc).isoformat(),
        "client_id": client_id, "open_id": grant["open_id"], "name": grant["name"],
        "refreshed": refreshed,
    }


# ── 后台续期：最近用过的人，刷新令牌到期前主动刷新 ───────────

async def keep_alive(now: float | None = None, cfg: dict | None = None,
                     refresh=None) -> dict:
    """对 last_used_at 在 feishu_keepalive.days 天内、且刷新令牌在
    feishu_keepalive.margin_hours 小时内到期的授权强制刷新。
    单个人失败只记日志，不影响别人；now、cfg、refresh 可注入，便于测试直接调用
    （refresh 缺省用 _managed_token，生产环境不传）。"""
    cfg = load_hub_config() if cfg is None else cfg
    ka = keepalive_settings(cfg)
    now = time.time() if now is None else now
    refresh = _managed_token if refresh is None else refresh
    grants = token_store().grants_for_keepalive(now, ka["days"] * 86400,
                                                ka["margin_hours"] * 3600)
    result = {"checked": len(grants), "refreshed": 0, "failed": 0}
    for g in grants:
        try:
            await refresh(g["open_id"], force_refresh=True, touch=False)
            result["refreshed"] += 1
            log.info("keepalive refreshed open_id=%s", g["open_id"])
        except HTTPException as exc:
            # 20073 时 _managed_token 已把这份授权标失效（refresh_expires_at=0）
            result["failed"] += 1
            log.warning("keepalive failed open_id=%s status=%s", g["open_id"], exc.status_code)
        except Exception:
            result["failed"] += 1
            log.warning("keepalive error open_id=%s", g["open_id"], exc_info=True)
    return result
