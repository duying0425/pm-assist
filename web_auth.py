"""网页登录：管理后台（/admin）和成员网页端（/app）共用的会话和登录方式。

* 会话：签名 cookie ``pm_session``（HMAC，8 小时），只记账号编号和登录时的姓名；角色、状态每次按库判断。
* 飞书登录：跳飞书授权，回调仍是飞书后台登记过的 ``/admin/oauth/callback``；去哪里（next）和要不要绑定
  放在签名的 state 里。飞书 open_id 经 accounts.from_feishu 换成账号编号。
* 账号口令登录：中性账号（accounts.py），也适用于设置了口令的飞书账号。
* 设置口令：管理员发的一次性链接 ``/app/password?token=…``。
* 绑定飞书：已登录的中性账号经飞书授权把飞书账号绑上来，之后飞书消息也认得是同一个人。
"""
from __future__ import annotations

import base64
import hashlib
import hmac as _hmac
import html
import json
import logging
import time
import urllib.parse

import httpx
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import access
import accounts
import db
from config import ADMIN_REDIRECT_URI, FEISHU_APP_ID, FEISHU_APP_SECRET, SESSION_SECRET

router = APIRouter()
log = logging.getLogger(__name__)

SESSION_COOKIE = "pm_session"
SESSION_TTL = 8 * 3600
STATE_TTL = 10 * 60
TARGETS = ("/admin/", "/app/")          # 登录后能去的地方（防开放跳转）

_FEISHU_AUTHORIZE = "https://open.feishu.cn/open-apis/authen/v1/authorize"
_FEISHU_APP_TOKEN = "https://open.feishu.cn/open-apis/auth/v3/app_access_token/internal"
_FEISHU_USER_TOKEN = "https://open.feishu.cn/open-apis/authen/v1/access_token"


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


def start_session(user: dict, target: str, name: str = "") -> RedirectResponse:
    token = sign({"open_id": user["open_id"], "name": name or user.get("name", ""), "role": user.get("role", ""),
                  "exp": time.time() + SESSION_TTL})
    response = RedirectResponse(target, status_code=302)
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="lax")
    return response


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


# ── 飞书登录（也用于绑定）─────────────────────────────────────────

def feishu_redirect(target: str, bind: str = "") -> RedirectResponse:
    state = sign({"next": _target(target), "bind": bind, "exp": time.time() + STATE_TTL})
    params = urllib.parse.urlencode({"app_id": FEISHU_APP_ID, "redirect_uri": ADMIN_REDIRECT_URI,
                                     "scope": "contact:user.base:readonly", "state": state})
    return RedirectResponse(f"{_FEISHU_AUTHORIZE}?{params}")


async def _feishu_identity(code: str) -> tuple[str, str]:
    """授权码 → (飞书 open_id, 姓名)；失败返回空串。"""
    async with httpx.AsyncClient() as client:
        r1 = await client.post(_FEISHU_APP_TOKEN, json={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET},
                               timeout=10)
        app_token = r1.json().get("app_access_token", "")
        if not app_token:
            return "", ""
        r2 = await client.post(_FEISHU_USER_TOKEN, headers={"Authorization": f"Bearer {app_token}"},
                               json={"grant_type": "authorization_code", "code": code}, timeout=10)
    data = r2.json().get("data", {}) or {}
    return data.get("open_id", ""), data.get("name", "")


async def feishu_callback(request: Request, code: str, error: str, state: str) -> HTMLResponse | RedirectResponse:
    if error or not code:
        return _page("授权失败", "<p>请关闭后重试。</p>", 400)
    wanted = unsign(state) if state else None
    target = _target((wanted or {}).get("next", ""), "/admin/")      # 没有 state 的旧链接回后台
    feishu_open_id, name = await _feishu_identity(code)
    if not feishu_open_id:
        return _page("获取用户信息失败", "<p>请关闭后重试。</p>", 400)

    bind = (wanted or {}).get("bind", "")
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
    return start_session(user, target, name)


# ── 页面 ─────────────────────────────────────────────────────────

def _login_form(target: str, error: str = "", login: str = "") -> str:
    message = f"<p class='err'>{html.escape(error)}</p>" if error else ""
    return (f"<a class='btn' href='/app/feishu?next={urllib.parse.quote(target)}'>用飞书登录</a><hr>"
            f"<form method='post' action='/app/login'>{message}"
            f"<input type='hidden' name='next' value='{html.escape(target)}'>"
            f"<label>登录名</label><input name='login' value='{html.escape(login)}' autocomplete='username' required>"
            "<label>口令</label><input name='password' type='password' autocomplete='current-password' required>"
            "<button>登录</button></form>"
            "<p class='muted'>没有飞书的账号由管理员开通，首次登录前用管理员给的链接设置口令。</p>")


@router.get("/app/login", include_in_schema=False)
def login_page(next: str = "/app/"):
    return _page("登录 PM 助理", _login_form(_target(next)))


@router.get("/app/feishu", include_in_schema=False)
def feishu_login(next: str = "/app/"):
    return feishu_redirect(next)


@router.post("/app/login", include_in_schema=False)
def password_login(login: str = Form(""), password: str = Form(""), next: str = Form("/app/")):
    target = _target(next)
    if accounts.locked(login):
        return _page("登录 PM 助理", _login_form(target, "错误次数太多，请 15 分钟后再试。", login), 429)
    key = accounts.verify(login, password)
    user = db.get_user(key) if key else None
    if not user:
        return _page("登录 PM 助理", _login_form(target, "登录名或口令不对，或账号未启用。", login), 401)
    if not _allowed(user, target):
        return _page("无访问权限", "<p>管理后台只对 PM 和管理员开放。</p><a class='btn' href='/app/'>去网页端</a>", 403)
    return start_session(user, target)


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
def set_password(token: str = Form(""), login: str = Form(""), password: str = Form(""), again: str = Form("")):
    user = accounts.invite_target(token)
    if not user:
        return _page("链接无效", "<p>链接无效或已过期，请找管理员重新发一个。</p>", 400)
    if password != again:
        return _page("设置口令", _password_form(token, user, "两次输入的口令不一样。"), 400)
    try:
        accounts.accept_invite(token, login, password)
    except accounts.AccountError as exc:
        return _page("设置口令", _password_form(token, user, str(exc)), 400)
    return start_session(db.get_user(user["open_id"]), "/app/")


@router.get("/app/bind-feishu", include_in_schema=False)
def bind_feishu(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/app/login", status_code=302)
    return feishu_redirect("/app/", bind=user["open_id"])


@router.get("/app/logout", include_in_schema=False)
def logout():
    response = RedirectResponse("/app/login", status_code=302)
    response.delete_cookie(SESSION_COOKIE)
    return response


def require_user(request: Request) -> dict:
    """网页端接口的依赖：已登录且启用的账号（成员也可以）。"""
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    return user
