from __future__ import annotations

import base64
import hashlib
import hmac as _hmac
import json
import logging
import time
import urllib.parse
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import db
import people
import settings
import workspace
from pydantic import BaseModel
from config import ADMIN_REDIRECT_URI, FEISHU_APP_ID, FEISHU_APP_SECRET, SESSION_SECRET

router = APIRouter(prefix="/admin")
log = logging.getLogger(__name__)

_HTML = Path(__file__).parent / "static" / "admin.html"
_SESSION_COOKIE = "pm_session"
_SESSION_TTL = 8 * 3600  # 8 小时

_FEISHU_AUTHORIZE  = "https://open.feishu.cn/open-apis/authen/v1/authorize"
_FEISHU_APP_TOKEN  = "https://open.feishu.cn/open-apis/auth/v3/app_access_token/internal"
_FEISHU_USER_TOKEN = "https://open.feishu.cn/open-apis/authen/v1/access_token"

# ── Session helpers ─────────────────────────────────────────


def _make_session(data: dict) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    sig = _hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _read_session(token: str) -> dict | None:
    try:
        payload, sig = token.rsplit(".", 1)
        expected = _hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not _hmac.compare_digest(sig, expected):
            return None
        padded = payload + "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded))
        if data.get("exp", 0) < time.time():
            return None
        return data
    except Exception:
        return None


def _get_session(request: Request) -> dict | None:
    token = request.cookies.get(_SESSION_COOKIE, "")
    return _read_session(token) if token else None


def require_auth(request: Request) -> dict:
    """API dependency：无效 session 返回 401。"""
    session = _get_session(request)
    if not session:
        raise HTTPException(status_code=401, detail="未登录")
    return session


def require_super_admin(session: dict = Depends(require_auth)) -> dict:
    """API dependency：非 super_admin 返回 403。"""
    if session.get("role") != "super_admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return session


# ── Auth routes ─────────────────────────────────────────────


@router.get("/login", include_in_schema=False)
def admin_login():
    params = urllib.parse.urlencode({
        "app_id": FEISHU_APP_ID,
        "redirect_uri": ADMIN_REDIRECT_URI,
        "scope": "contact:user.base:readonly",
    })
    return RedirectResponse(f"{_FEISHU_AUTHORIZE}?{params}")


@router.get("/oauth/callback", include_in_schema=False)
async def admin_oauth_callback(code: str = "", error: str = ""):
    if error or not code:
        return HTMLResponse("<h3>授权失败，请关闭后重试</h3>", status_code=400)

    async with httpx.AsyncClient() as client:
        r1 = await client.post(
            _FEISHU_APP_TOKEN,
            json={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET},
            timeout=10,
        )
        app_token = r1.json().get("app_access_token", "")
        if not app_token:
            return HTMLResponse("<h3>获取应用凭证失败，请重试</h3>", status_code=500)
        r2 = await client.post(
            _FEISHU_USER_TOKEN,
            headers={"Authorization": f"Bearer {app_token}"},
            json={"grant_type": "authorization_code", "code": code},
            timeout=10,
        )
    data = r2.json().get("data", {})
    open_id = data.get("open_id", "")
    name = data.get("name", "")

    if not open_id:
        return HTMLResponse("<h3>获取用户信息失败，请关闭后重试</h3>", status_code=400)

    user = db.get_user(open_id)
    role = (user or {}).get("role", "")
    status = (user or {}).get("status", "")
    if role not in ("super_admin", "pm") or status != "active":
        return HTMLResponse(
            f"<h3>无访问权限</h3><p>{name}（{open_id}）不是 admin 或 PM 角色，请联系管理员。</p>",
            status_code=403,
        )

    session_data = {"open_id": open_id, "name": name, "role": role, "exp": time.time() + _SESSION_TTL}
    token = _make_session(session_data)
    response = RedirectResponse("/admin/", status_code=302)
    response.set_cookie(_SESSION_COOKIE, token, max_age=_SESSION_TTL, httponly=True, samesite="lax")
    return response


@router.get("/logout", include_in_schema=False)
def admin_logout():
    response = RedirectResponse("/admin/login", status_code=302)
    response.delete_cookie(_SESSION_COOKIE)
    return response


# ── Pages ────────────────────────────────────────────────────


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def admin_index(request: Request):
    if not _get_session(request):
        return RedirectResponse("/admin/login", status_code=302)
    return _HTML.read_text(encoding="utf-8")


# ── API: whoami ──────────────────────────────────────────────


@router.get("/api/me")
def api_me(session: dict = Depends(require_auth)):
    return {"open_id": session["open_id"], "name": session["name"], "role": session["role"]}


@router.get("/api/version")
def api_version(session: dict = Depends(require_auth)):
    try:
        ver = (Path(__file__).parent / "VERSION").read_text().strip()
    except Exception:
        ver = "unknown"
    return {"version": ver}


# ── Stats ─────────────────────────────────────────────────────

@router.get("/api/stats")
def api_stats(session: dict = Depends(require_auth)):
    return db.get_system_stats()


# ── Settings ──────────────────────────────────────────────────
# 配置项来自各模块的 settings.define 声明（见 settings.py），这里不再维护元数据。


def active_admin(session: dict = Depends(require_super_admin)) -> dict:
    """写操作的边界：会话之外再查一次库，降级或停用的管理员在会话过期前也不能再改。"""
    user = db.get_user(session["open_id"]) or {}
    if user.get("status") != "active" or user.get("role") != "super_admin":
        raise HTTPException(status_code=403, detail="需要已启用的管理员账号")
    return user


class SettingValue(BaseModel):
    value: str | int | float | bool


@router.get("/api/settings")
def api_list_settings(user: dict = Depends(active_admin)):
    return settings.describe()


@router.get("/api/settings/history")
def api_setting_history(key: str = "", limit: int = Query(default=50, ge=1, le=200),
                        user: dict = Depends(active_admin)):
    return settings.history(key or None, limit)


@router.patch("/api/settings/{key}")
def api_update_setting(key: str, data: SettingValue, user: dict = Depends(active_admin)):
    try:
        return settings.update(key, data.value, actor=user["open_id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"未知配置项：{key}") from exc
    except settings.SettingError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/settings/{key}")
def api_reset_setting(key: str, user: dict = Depends(active_admin)):
    try:
        return settings.reset(key, actor=user["open_id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"未知配置项：{key}") from exc


# ── Org ──────────────────────────────────────────────────────
# 组织结构的规则都在 people.py（与 /admin org 命令共用），这里只把编号和字段转过去。

class OrgNew(BaseModel):
    type: str
    name: str
    parent_id: int | None = None


class OrgChange(BaseModel):
    """只带要改的字段；parent_id / manager_id 写 null 表示顶层 / 不设上级。"""
    name: str | None = None
    parent_id: int | None = None
    manager_id: int | None = None
    title: str | None = None
    aliases: list[str] | str | None = None


def _org_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/org")
def api_org(user: dict = Depends(active_admin)):
    return people.tree()


@router.post("/api/org")
def api_add_org_node(data: OrgNew, user: dict = Depends(active_admin)):
    message = _org_call(people.add_node, data.type, data.name, data.parent_id)
    log.info("org add by %s: %s", user["open_id"], message)
    return {"message": message}


@router.patch("/api/org/{node_id}")
def api_change_org_node(node_id: int, data: OrgChange, user: dict = Depends(active_admin)):
    changes = {key: getattr(data, key) for key in data.model_fields_set}
    if "name" in changes and changes["name"] is None:
        raise HTTPException(status_code=400, detail="名称不能为空。")
    done = _org_call(people.change_node, node_id, **changes)
    if done:
        log.info("org change #%s by %s: %s", node_id, user["open_id"], " / ".join(done))
    return {"messages": done}


@router.delete("/api/org/{node_id}")
def api_remove_org_node(node_id: int, user: dict = Depends(active_admin)):
    message = _org_call(people.remove_node, node_id)
    log.info("org remove #%s by %s: %s", node_id, user["open_id"], message)
    return {"message": message}


# ── Projects ─────────────────────────────────────────────────

class WorkspaceSelection(BaseModel):
    path: str | None


workspace_admin = active_admin


@router.get("/api/workspaces")
def api_workspaces(user: dict = Depends(workspace_admin)):
    try:
        return workspace.overview(user)
    except workspace.WorkspaceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.put("/api/workspaces/{project_id}")
def api_set_workspace(project_id: int, data: WorkspaceSelection, user: dict = Depends(workspace_admin)):
    project = db.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    try:
        return {"message": workspace.set_binding(user, project["name"], data.path)}
    except workspace.WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/workspace-directories")
def api_workspace_directories(path: str = "", user: dict = Depends(workspace_admin)):
    try:
        return workspace.browse(path)
    except workspace.WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

@router.get("/api/projects")
def api_list_projects(session: dict = Depends(require_auth)):
    return [dict(r) for r in db.list_projects(active_only=False)]


@router.post("/api/projects")
def api_create_project(data: dict, session: dict = Depends(require_super_admin)):
    try:
        pid = db.add_project(data["name"], data.get("description", ""))
        return {"id": pid}
    except Exception:
        return {"error": "项目名已存在"}


# ── Facts ────────────────────────────────────────────────────

@router.get("/api/facts")
def api_list_facts(
    fact_type: str = Query(default="", alias="type"),
    status: str = Query(default="active"),
    project: str = Query(default=""),
    session: dict = Depends(require_auth),
):
    rows = db.list_facts(
        type_=fact_type or None,
        status=status or None,
        project=project or None,
    )
    return [dict(r) for r in rows]


@router.post("/api/facts")
def api_create_fact(data: dict, session: dict = Depends(require_auth)):
    fid = db.add_fact(
        data["type"], data["title"], data.get("body", ""),
        status=data.get("status", "active"),
        priority=data.get("priority", ""),
        owner=data.get("owner", ""),
        due_date=data.get("due_date", ""),
        project=data.get("project", "默认"),
        source="manual",
    )
    return {"id": fid}


@router.patch("/api/facts/{fact_id}")
def api_update_fact(fact_id: int, data: dict, session: dict = Depends(require_auth)):
    db.update_fact(fact_id, **data)
    return {"ok": True}


@router.delete("/api/facts/{fact_id}")
def api_archive_fact(fact_id: int, session: dict = Depends(require_auth)):
    db.update_fact(fact_id, status="archived")
    return {"ok": True}


# ── Todos ─────────────────────────────────────────────────────

@router.get("/api/todos")
def api_list_todos(
    status: str = Query(default="open"),
    project: str = Query(default=""),
    session: dict = Depends(require_auth),
):
    rows = db.list_todos(status=status or None, project=project or None)
    return [dict(r) for r in rows]


@router.post("/api/todos")
def api_create_todo(data: dict, session: dict = Depends(require_auth)):
    tid = db.add_todo(
        data["title"],
        body=data.get("body", ""),
        priority=data.get("priority", "medium"),
        owner=data.get("owner", ""),
        due_date=data.get("due_date", ""),
        project=data.get("project", "默认"),
        source="manual",
    )
    return {"id": tid}


@router.patch("/api/todos/{todo_id}")
def api_update_todo(todo_id: int, data: dict, session: dict = Depends(require_auth)):
    db.update_todo(todo_id, **data)
    return {"ok": True}


# ── Users ─────────────────────────────────────────────────────

@router.get("/api/users")
def api_list_users(
    role: str = Query(default=""),
    status: str = Query(default=""),
    session: dict = Depends(require_auth),
):
    rows = db.list_users(role=role or None, status=status or None)
    conv_stats = db.get_user_conv_stats()
    result = []
    for r in rows:
        u = dict(r)
        stats = conv_stats.get(u["open_id"], {"chat_count": 0, "msg_count": 0})
        u["conv_chat_count"] = stats["chat_count"]
        u["conv_msg_count"] = stats["msg_count"]
        result.append(u)
    return result


@router.patch("/api/users/{open_id}")
def api_update_user(open_id: str, data: dict, session: dict = Depends(require_super_admin)):
    db.update_user(open_id, **data)
    return {"ok": True}


# ── Assumptions ───────────────────────────────────────────────

@router.get("/api/assumptions")
def api_list_assumptions(
    scope: str = Query(default=""),
    active_only: bool = Query(default=True),
    session: dict = Depends(require_auth),
):
    rows = db.list_assumptions(scope=scope or None, active_only=active_only)
    return [dict(r) for r in rows]


@router.post("/api/assumptions")
def api_create_assumption(data: dict, session: dict = Depends(require_auth)):
    aid = db.add_assumption(
        data["title"], data.get("body", ""),
        scope=data.get("scope", "dept"),
        scope_ref=data.get("scope_ref", ""),
        confidence=data.get("confidence", "common"),
    )
    return {"id": aid}


@router.patch("/api/assumptions/{assumption_id}")
def api_update_assumption(assumption_id: int, data: dict, session: dict = Depends(require_auth)):
    db.update_assumption(assumption_id, **data)
    return {"ok": True}


@router.delete("/api/assumptions/{assumption_id}")
def api_archive_assumption(assumption_id: int, session: dict = Depends(require_auth)):
    db.update_assumption(assumption_id, active=0)
    return {"ok": True}


# ── Logs ──────────────────────────────────────────────────────

_LOG = Path(__file__).parent / "logs" / "app.log"


@router.get("/api/logs")
def api_get_logs(lines: int = Query(default=100, le=500), session: dict = Depends(require_auth)):
    if not _LOG.exists():
        return {"lines": [], "total": 0, "size": 0, "exists": False}
    with _LOG.open(encoding="utf-8", errors="replace") as f:
        all_lines = f.readlines()
    tail = all_lines[-lines:]
    return {
        "lines": [ln.rstrip("\n") for ln in tail],
        "total": len(all_lines),
        "size": _LOG.stat().st_size,
        "exists": True,
    }
