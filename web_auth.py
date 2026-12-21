"""网页登录：管理后台（/admin）和成员网页端（/app）共用的会话和登录方式。

* 会话：签名 cookie ``pm_session``（HMAC），保持天数在设置项 ``web_session_days``
  （默认 30 天）；每次访问距签发超过 1 天，就在响应上重发新 Cookie 顺延（``install``
  装的中间件）。只记账号编号和登录时的姓名；角色、状态每次按库判断。
* 飞书登录：经 Hub（``pm-web`` 应用，``tokens: none``）。跳 ``{HUB_PUBLIC_URL}/hub/authorize``，
  Hub 认得这个浏览器就直接带一次性 ``auth_code`` 回 ``/app/hub-callback``，不再去飞书；
  回调用服务端凭证向 Hub ``/hub/api/token`` 换 open_id 和姓名。去哪里（next）和要不要
  绑定放签名的 state 里，另带随机数写短期 Cookie，回调时比对（防登录伪造）。
* 账号口令登录：中性账号（accounts.py），也适用于设置了口令的飞书账号；没配 Hub
  凭证时网页上只有这一种登录方式。
* 设置口令：管理员发的一次性链接 ``/app/password?token=…``。
* 绑定飞书：已登录的中性账号经飞书授权把飞书账号绑上来（跳 Hub 时带 ``prompt=login``）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac as _hmac
import asyncio
import html
import json
import logging
import secrets
import time
import urllib.parse

import httpx
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.datastructures import MutableHeaders

import access
import accounts
import config
import db
import settings
from config import SESSION_SECRET

router = APIRouter()
log = logging.getLogger(__name__)

SESSION_COOKIE = "pm_session"
STATE_COOKIE = "pm_oauth"        # 登录跳转的随机数，回调比对（防登录伪造）
STATE_TTL = 10 * 60
RENEW_GAP = 86400                # 会话剩余寿命少于「满期减 1 天」时顺延
TARGETS = ("/admin/", "/app/")   # 登录后能去的地方（防开放跳转）

WEB_SESSION_DAYS = settings.define(
    "web_session_days", group="系统", label="网页登录保持天数", kind="int",
    default=30, minimum=1, maximum=365, unit="天",
    description="pm_session Cookie 的有效期，关掉浏览器也不掉线；每次访问距签发"
                 "超过 1 天自动顺延同样天数。")


def hub_ready() -> bool:
    """配了 Hub 凭证才能走飞书登录；没配时只有登录名口令。"""
    return bool(config.HUB_URL and config.HUB_CLIENT_SECRET)


# ── 签名令牌（会话 cookie 和 OAuth state 同一种写法）──────────────────

def sign(data: dict) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    sig = _hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def unsign(token: str) -> dict | None:
    try:
        payload, sig = token.rsplit(".", 1)
        expected = _hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not _hmac.compare_digest(sig, expected):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return data if data.get("exp", 0) >= time.time() else None
    except Exception:
        return None


def session(request: Request) -> dict | None:
    token = request.cookies.get(SESSION_COOKIE, "")
    return unsign(token) if token else None


def current_user(request: Request) -> dict | None:
    """会话对应的、仍然启用的账号；没有则 None。"""
    found = session(request)
    user = db.get_user(found["open_id"]) if found else None
    return user if access.is_active_user(user) else None


def _target(value: str, default: str = "/app/") -> str:
    value = str(value or "")
    return value if any(value.startswith(t) for t in TARGETS) and "//" not in value[1:] else default


def _allowed(user: dict | None, target: str) -> bool:
    if not access.is_active_user(user):
        return False
    return access.is_active_staff(user) if target.startswith("/admin/") else True


def _is_https(request: Request) -> bool:
    return (request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").lower() == "https")


def _set_session_cookie(response, token: str, days: float, request: Request = None) -> None:
    response.set_cookie(SESSION_COOKIE, token, max_age=int(days * 86400),
                        httponly=True, samesite="lax",
                        secure=_is_https(request) if request is not None else False)


def start_session(user: dict, target: str, name: str = "",
                  request: Request = None) -> RedirectResponse:
    days = WEB_SESSION_DAYS.get()
    token = sign({"open_id": user["open_id"], "name": name or user.get("name", ""),
                  "role": user.get("role", ""), "iat": time.time(),
                  "exp": time.time() + days * 86400})
    response = RedirectResponse(target, status_code=302)
    _set_session_cookie(response, token, days, request)
    return response


def _renewed_cookie(request: Request) -> str | None:
    """会话剩余寿命少于「满期减 1 天」时，给出顺延后的 Set-Cookie 值；不需要顺延返回 None。
    旧 8 小时 Cookie 第一次访问就会换成新期限。账号停用的不顺延。"""
    found = session(request)
    if not found:
        return None
    days = WEB_SESSION_DAYS.get()
    if found.get("exp", 0) >= time.time() + days * 86400 - RENEW_GAP:
        return None
    user = db.get_user(found["open_id"])
    if not access.is_active_user(user):
        return None
    token = sign({"open_id": user["open_id"], "name": found.get("name", ""),
                  "role": user.get("role", ""), "iat": time.time(),
                  "exp": time.time() + days * 86400})
    carrier = HTMLResponse("")
    _set_session_cookie(carrier, token, days, request)
    return carrier.headers["set-cookie"]


class _RenewSession:
    """pm_session 顺延：只管网页（/admin、/app），其余路径（MCP、Webhook、收件）原样放过；
    响应自己已经设置或删除 pm_session（登录、退出）时不再追加。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith(("/admin", "/app")):
            return await self.app(scope, receive, send)
        cookie = await asyncio.to_thread(_renewed_cookie, Request(scope))
        if not cookie:
            return await self.app(scope, receive, send)

        async def send_with_cookie(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                own = [v for k, v in headers.items() if k == "set-cookie" and v.startswith(SESSION_COOKIE + "=")]
                if not own:
                    headers.append("set-cookie", cookie)
            await send(message)

        await self.app(scope, receive, send_with_cookie)


def install(app):
    """装上 pm_session 顺延（main.py 调一次）。"""
    app.add_middleware(_RenewSession)


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><html lang='zh'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(title)} · PM 助理</title><style>"
        "body{font-family:system-ui,-apple-system,'PingFang SC',sans-serif;max-width:420px;margin:48px auto;"
        "padding:0 16px;color:#1f2329}h2{font-weight:600}label{display:block;margin:12px 0 4px}"
        "input{width:100%;padding:8px;box-sizing:border-box;border:1px solid #c9cdd4;border-radius:6px}"
        "button,.btn{display:inline-block;margin-top:16px;padding:8px 16px;border:0;border-radius:6px;"
        "background:#3370ff;color:#fff;text-decoration:none;cursor:pointer}.err{color:#d83931}"
        "hr{margin:24px 0;border:0;border-top:1px solid #e5e6eb}.muted{color:#8f959e}</style></head><body>"
        f"<h2>{html.escape(title)}</h2>{body}</body></html>", status_code=status)


# ── 经 Hub 的飞书登录（也用于绑定）─────────────────────────────

def feishu_redirect(target: str, bind: str = "", silent: bool = False) -> RedirectResponse:
    """跳 Hub 的授权入口。state 带签名过的 next/bind 和随机数，随机数写进短期
    Cookie，回调时比对（防登录伪造）；绑定飞书时带 prompt=login 强制走飞书；
    silent=True 带 prompt=none：Hub 认得这个浏览器就直接回来，不认得就回登录页，不去飞书。"""
    nonce = secrets.token_hex(16)
    state = sign({"next": _target(target), "bind": bind, "nonce": nonce,
                  "exp": time.time() + STATE_TTL})
    params = {"client_id": config.HUB_CLIENT_ID, "state": state}
    if bind:
        params["prompt"] = "login"
    elif silent:
        params["prompt"] = "none"
    response = RedirectResponse(
        f"{config.HUB_PUBLIC_URL}/hub/authorize?{urllib.parse.urlencode(params)}")
    response.set_cookie(STATE_COOKIE, nonce, max_age=STATE_TTL, path="/app",
                        httponly=True, samesite="lax")
    return response


async def _hub_identity(auth_code: str) -> tuple[str, str]:
    """用一次性 auth_code 向 Hub 换 (飞书 open_id, 姓名)；失败返回空串。"""
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post(f"{config.HUB_URL}/hub/api/token", json={
                "client_id": config.HUB_CLIENT_ID,
                "client_secret": config.HUB_CLIENT_SECRET,
                "auth_code": auth_code,
            }, timeout=10)
        data = r.json()
    except (httpx.HTTPError, ValueError):
        return "", ""
    if r.status_code != 200:
        return "", ""
    return str(data.get("open_id", "")), str(data.get("name", ""))


async def _login_with_identity(request: Request, feishu_open_id: str, name: str,
                               wanted: dict) -> HTMLResponse | RedirectResponse:
    """换到飞书身份后的登录/绑定逻辑（经飞书登录和绑定飞书共用这一份）。"""
    target = _target(wanted.get("next", ""), "/app/")
    bind = wanted.get("bind", "")
    if bind:
        me = current_user(request)
        if not me or me["open_id"] != bind:
            return _page("绑定失败", "<p>登录已过期，请重新登录后再绑定。</p>", 400)
        try:
            accounts.bind_feishu(bind, feishu_open_id)
        except accounts.AccountError as exc:
            return _page("绑定失败", f"<p class='err'>{html.escape(str(exc))}</p>"
                         f"<a class='btn' href='{target}'>返回</a>", 400)
        log.info("account %s bound feishu %s", bind, feishu_open_id)
        return RedirectResponse(target, status_code=302)

    user = db.get_user(accounts.from_feishu(feishu_open_id))
    if not _allowed(user, target):
        what = "不是已启用的 PM 或管理员" if target.startswith("/admin/") else "还没有在 PM 助理里启用"
        return _page("无访问权限", f"<p>{html.escape(name)} {what}，请联系管理员。</p>", 403)
    return start_session(user, target, name, request)


@router.get("/app/hub-callback", include_in_schema=False)
async def hub_callback(request: Request, auth_code: str = "", state: str = "", error: str = ""):
    """Hub 带一次性 auth_code 回来（经飞书或免登录）。state 必须是本服务签发、
    且随机数与短期 Cookie 一致。"""
    wanted = unsign(state) if state else None
    if error == "login_required" and wanted:
        # 静默登录没成（Hub 不认得这个浏览器）：显示本服务的登录页，飞书和口令都在
        result = _page("登录 PM 助理", _login_form(_target(wanted.get("next", ""))))
        result.delete_cookie(STATE_COOKIE, path="/app")
        return result
    if error or not auth_code:
        return _page("授权失败", "<p>请关闭后重试。</p>", 400)
    nonce = (wanted or {}).get("nonce", "")
    if not nonce or not _hmac.compare_digest(
            nonce.encode(), request.cookies.get(STATE_COOKIE, "").encode()):
        return _page("登录已过期", "<p>请回到登录页重新发起。</p>", 400)
    feishu_open_id, name = await _hub_identity(auth_code)
    if not feishu_open_id:
        result = _page("获取用户信息失败", "<p>请关闭后重试。</p>", 400)
    else:
        result = await _login_with_identity(request, feishu_open_id, name, wanted)
    result.delete_cookie(STATE_COOKIE, path="/app")
    return result


# ── 页面 ─────────────────────────────────────────────────────────

def _login_form(target: str, error: str = "", login: str = "") -> str:
    message = f"<p class='err'>{html.escape(error)}</p>" if error else ""
    feishu = ""
    if hub_ready():
        feishu = (f"<a class='btn' href='/app/feishu?next={urllib.parse.quote(target)}'>"
                  "用飞书登录</a><hr>")
    return (f"{feishu}"
            f"<form method='post' action='/app/login'>{message}"
            f"<input type='hidden' name='next' value='{html.escape(target)}'>"
            f"<label>登录名</label><input name='login' value='{html.escape(login)}' autocomplete='username' required>"
            "<label>口令</label><input name='password' type='password' autocomplete='current-password' required>"
            "<button>登录</button></form>"
            "<p class='muted'>没有飞书的账号由管理员开通，首次登录前用管理员给的链接设置口令。</p>")


@router.get("/app/login", include_in_schema=False)
def login_page(next: str = "/app/", out: str = ""):
    """配了 Hub 且不是刚退出时，先静默问 Hub（认得就无感回来，不认得回到这一页）；
    ?out=1（退出登录后的落点）只显示登录页，不自动跳，避免退出后又被登回去。"""
    target = _target(next)
    if not out and hub_ready():
        return feishu_redirect(target, silent=True)
    return _page("登录 PM 助理", _login_form(target))


@router.get("/app/feishu", include_in_schema=False)
def feishu_login(next: str = "/app/"):
    if not hub_ready():
        return RedirectResponse("/app/login", status_code=302)
    return feishu_redirect(next)


@router.post("/app/login", include_in_schema=False)
def password_login(request: Request, login: str = Form(""), password: str = Form(""),
                    next: str = Form("/app/")):
    target = _target(next)
    if accounts.locked(login):
        return _page("登录 PM 助理", _login_form(target, "错误次数太多，请 15 分钟后再试。", login), 429)
    key = accounts.verify(login, password)
    user = db.get_user(key) if key else None
    if not user:
        return _page("登录 PM 助理", _login_form(target, "登录名或口令不对，或账号未启用。", login), 401)
    if not _allowed(user, target):
        return _page("无访问权限", "<p>管理后台只对 PM 和管理员开放。</p><a class='btn' href='/app/'>去网页端</a>", 403)
    return start_session(user, target, request=request)


def _password_form(token: str, user: dict, error: str = "") -> str:
    has_login = accounts.logins(user["open_id"])["login"]
    message = f"<p class='err'>{html.escape(error)}</p>" if error else ""
    login_field = (f"<p>登录名：<b>{html.escape(has_login)}</b></p>" if has_login else
                   "<label>登录名（3～32 位小写字母、数字或 . _ @ -）</label>"
                   "<input name='login' autocomplete='username' required>")
    return (f"<p>{html.escape(user.get('name', ''))}，请设置{'新' if has_login else '登录名和'}口令。</p>"
            f"<form method='post' action='/app/password'>{message}"
            f"<input type='hidden' name='token' value='{html.escape(token)}'>{login_field}"
            f"<label>口令（至少 {accounts.MIN_PASSWORD} 位）</label>"
            "<input name='password' type='password' autocomplete='new-password' required>"
            "<label>再输一次</label><input name='again' type='password' autocomplete='new-password' required>"
            "<button>保存</button></form>")


@router.get("/app/password", include_in_schema=False)
def password_page(token: str = ""):
    user = accounts.invite_target(token)
    if not user:
        return _page("链接无效", "<p>链接无效或已过期，请找管理员重新发一个。</p>", 400)
    return _page("设置口令", _password_form(token, user))


@router.post("/app/password", include_in_schema=False)
def set_password(request: Request, token: str = Form(""), login: str = Form(""),
                 password: str = Form(""), again: str = Form("")):
    user = accounts.invite_target(token)
    if not user:
        return _page("链接无效", "<p>链接无效或已过期，请找管理员重新发一个。</p>", 400)
    if password != again:
        return _page("设置口令", _password_form(token, user, "两次输入的口令不一样。"), 400)
    try:
        accounts.accept_invite(token, login, password)
    except accounts.AccountError as exc:
        return _page("设置口令", _password_form(token, user, str(exc)), 400)
    return start_session(db.get_user(user["open_id"]), "/app/", request=request)


@router.get("/app/bind-feishu", include_in_schema=False)
def bind_feishu(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/app/login", status_code=302)
    return feishu_redirect("/app/", bind=user["open_id"])


@router.get("/app/logout", include_in_schema=False)
def logout():
    """清 pm_session；配了 Hub 时跳 Hub 的 /hub/logout 作废会话，由 Hub 跳回
    登录页（logout_uri 登记为 /app/login?out=1，不会再自动跳）。"""
    response = (RedirectResponse(
        f"{config.HUB_PUBLIC_URL}/hub/logout?"
        + urllib.parse.urlencode({"client_id": config.HUB_CLIENT_ID}), status_code=302)
        if hub_ready() else RedirectResponse("/app/login?out=1", status_code=302))
    response.delete_cookie(SESSION_COOKIE)
    return response


def require_user(request: Request) -> dict:
    """网页端接口的依赖：已登录且启用的账号（成员也可以）。"""
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    return user
