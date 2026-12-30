from __future__ import annotations

import logging
from collections import Counter
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

import access
import accounts
import activity
import web_auth
import adoption
import db
import fact_kinds
import onboarding
import ops
import people
import project_profile
import projects
import settings
import stakeholders
import workspace
from pydantic import BaseModel

router = APIRouter(prefix="/admin")
log = logging.getLogger(__name__)

_HTML = Path(__file__).parent / "static" / "admin.html"
# 会话和登录方式在 web_auth.py（后台和成员网页端共用）
_make_session = web_auth.sign      # 测试和旧代码仍用这个名字


def _get_session(request: Request) -> dict | None:
    return web_auth.session(request)


def require_auth(request: Request) -> dict:
    """API dependency：无效 session 返回 401。"""
    session = _get_session(request)
    if not session:
        raise HTTPException(status_code=401, detail="未登录")
    return session


def staff_user(session: dict = Depends(require_auth)) -> dict:
    """数据接口的边界：会话只证明登录过，角色和状态每次按库里的账号判断，停用或降为成员后立即失效。
    管理员看全部项目；PM 只看自己负责的项目（当前项目和另外加入的项目，access.projects_of）。"""
    user = db.get_user(session["open_id"]) or {}
    if not access.is_active_staff(user):
        raise HTTPException(status_code=403, detail="需要已启用的 PM 或管理员账号")
    return user


def active_admin(user: dict = Depends(staff_user)) -> dict:
    """管理员专用接口：按库里的角色判断，降级的管理员在会话过期前也不能再改。"""
    if not access.is_active_admin(user):
        raise HTTPException(status_code=403, detail="需要已启用的管理员账号")
    return user


_NOT_YOURS = "只能查看和修改你负责的项目"


def visible_projects(user: dict) -> set[str] | None:
    """None 表示全部项目（管理员）。"""
    return None if access.is_active_admin(user) else set(access.projects_of(user))


def _sees(user: dict, project: str | None) -> bool:
    allowed = visible_projects(user)
    return allowed is None or project in allowed


def _project_to_write(user: dict, name) -> str:
    """新建条目的项目：必须是启用的项目，PM 还必须负责它（access.check_project）。"""
    name = str(name or "").strip()
    try:
        access.check_project(user, name)
    except access.ProjectAccessError as exc:
        if exc.reason == "no_permission":
            raise HTTPException(status_code=403, detail=f"{_NOT_YOURS}，「{name}」不在其中。") from exc
        detail = "请选择项目。" if exc.reason == "invalid_argument" else f"项目「{name}」不存在或已关闭。"
        raise HTTPException(status_code=400, detail=detail) from exc
    return name


def _required(data: dict, key: str, label: str) -> str:
    value = str(data.get(key) or "").strip()
    if not value:
        raise HTTPException(status_code=400, detail=f"{label}不能为空。")
    return value


# ── Auth routes ─────────────────────────────────────────────


@router.get("/login", include_in_schema=False)
def admin_login():
    """登录页（飞书或账号口令），登录后回后台。"""
    return RedirectResponse("/app/login?next=/admin/", status_code=302)


@router.get("/oauth/callback", include_in_schema=False)
def admin_oauth_callback():
    """兼容入口：飞书后台登记的旧地址、浏览器里的旧书签都落到这里。
    网页登录已改经 Hub（/app/hub-callback），这里只送回登录页。"""
    return RedirectResponse("/app/login", status_code=302)


@router.get("/logout", include_in_schema=False)
def admin_logout():
    return web_auth.logout()


# ── Pages ────────────────────────────────────────────────────


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def admin_index(request: Request):
    if not _get_session(request):
        return RedirectResponse("/admin/login", status_code=302)
    return _HTML.read_text(encoding="utf-8")


# ── API: whoami ──────────────────────────────────────────────


@router.get("/api/me")
def api_me(session: dict = Depends(require_auth), user: dict = Depends(staff_user)):
    """角色和项目按库里的账号给（会话里的角色是登录那一刻的）。"""
    return {"open_id": user["open_id"], "name": session.get("name") or user.get("name", ""), "role": user["role"],
            "projects": access.projects_of(user)}


@router.get("/api/version")
def api_version(session: dict = Depends(require_auth)):
    try:
        ver = (Path(__file__).parent / "VERSION").read_text().strip()
    except Exception:
        ver = "unknown"
    return {"version": ver}


# ── Stats ─────────────────────────────────────────────────────

@router.get("/api/stats")
def api_stats(user: dict = Depends(staff_user)):
    """PM 只统计自己负责的项目，会话数是全局的，不给 PM。"""
    allowed = visible_projects(user)
    stats = db.get_system_stats(None if allowed is None else sorted(allowed))
    counts = Counter({fact_kinds.TODO.name: sum(row["cnt"] for row in stats["todos"] if row["status"] == "open")})
    for row in stats["facts"]:
        counts[fact_kinds.of(row["type"]).name] += row["cnt"]
    return {**stats, "kinds": [{**kind, "cnt": counts[kind["name"]]} for kind in fact_kinds.described()]}


# ── Settings ──────────────────────────────────────────────────
# 配置项来自各模块的 settings.define 声明（见 settings.py），这里不再维护元数据。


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


class WorkspaceChange(BaseModel):
    """只带要改的字段。排除规则传增减，不传整份。"""
    model_read: bool | None = None
    write_mode: str | None = None
    exclude_add: list[str] = []
    exclude_remove: list[str] = []


@router.patch("/api/workspaces/{project_id}")
def api_configure_workspace(project_id: int, data: WorkspaceChange, user: dict = Depends(workspace_admin)):
    project = db.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    if data.write_mode is not None and data.write_mode not in workspace.ADMIN_WRITE_MODES:
        raise HTTPException(status_code=400, detail="后台只能选关闭或逐次确认。")
    try:
        message = workspace.configure(user, project["name"], **data.model_dump())
    except workspace.WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=f"{exc}{exc.hint}") from exc
    if message:
        log.info("workspace %s by %s: %s", project["name"], user["open_id"], message.replace("\n", " / "))
    return {"message": message or "没有改动。"}


# AI 改过的项目文件：查看、同意、拒绝、撤回都走操作层（ops_files.py），权限和审计在那里。
_CHANGE_ACTIONS = {"approve": "file.approve", "reject": "file.reject", "restore": "file.restore"}


@router.get("/api/projects/{name}/file-changes")
def api_file_changes(name: str, user: dict = Depends(staff_user)):
    return _op("file.history", {"project": name, "limit": 50}, user)


@router.get("/api/file-changes/{change_id}")
def api_file_change(change_id: int, user: dict = Depends(staff_user)):
    return _op("file.history", {"id": change_id}, user)


@router.post("/api/file-changes/{change_id}/{action}")
def api_decide_file_change(change_id: int, action: str, user: dict = Depends(staff_user)):
    if action not in _CHANGE_ACTIONS:
        raise HTTPException(status_code=404, detail="没有这个操作。")
    return _op(_CHANGE_ACTIONS[action], {"id": change_id}, user)


@router.get("/api/workspace-directories")
def api_workspace_directories(path: str = "", user: dict = Depends(workspace_admin)):
    try:
        return workspace.browse(path)
    except workspace.WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

@router.get("/api/projects")
def api_list_projects(user: dict = Depends(staff_user)):
    allowed = visible_projects(user)
    return [dict(r) for r in db.list_projects(active_only=False) if allowed is None or r["name"] in allowed]


@router.post("/api/projects")
def api_create_project(data: dict, user: dict = Depends(active_admin)):
    try:
        return {"id": projects.create(_required(data, "name", "项目名"), description=data.get("description", ""),
                                      created_by=user["open_id"])}
    except projects.ProjectError as exc:
        return {"error": str(exc)}


# ── Facts / Todos ────────────────────────────────────────────
# 都走操作层（ops_ledger.py）：PM 只看、只改自己负责的项目；新建时项目必填（不再默认写进已关闭的「默认」）。

def _web(user: dict) -> ops.Principal:
    return ops.Principal(user, "web")


def _op(name: str, args: dict, user: dict) -> dict:
    try:
        return ops.call(name, args, _web(user))
    except ops.OpError as exc:
        raise HTTPException(status_code=ops.HTTP_STATUS.get(exc.code, 400), detail=exc.message) from exc


def _listed(name: str, user: dict, **query) -> list[dict]:
    args = {k: v for k, v in query.items() if v}
    args.update(status=query.get("status") or "all", sort="kind", limit=5000)
    if not query.get("project"):
        args["scope"] = "all"
    return _op(name, args, user)["items"]


# ── API: 我的档案和个人记忆（memory.py；只看、只删自己的）─────────────────

@router.get("/api/me/profile")
def api_my_profile(user: dict = Depends(staff_user)):
    return _op("me.profile", {}, user)


@router.get("/api/me/memories")
def api_my_memories(user: dict = Depends(staff_user)):
    return _op("memory.list", {}, user)


@router.delete("/api/me/memories/{memory_id}")
def api_forget_memory(memory_id: str, user: dict = Depends(staff_user)):
    return _op("memory.forget", {"id": memory_id}, user)


@router.get("/api/memory")
def api_project_memory(project: str = Query(default=""), user: dict = Depends(staff_user)):
    """「项目记忆」页：待办和事项合在一起，各状态都给，页面自己筛；两边仍分开存、分开改（/api/todos、/api/facts）。"""
    return {"kinds": fact_kinds.described(),
            "items": fact_kinds.board(_listed("fact.query", user, project=project),
                                      _listed("todo.query", user, project=project))}


@router.get("/api/facts")
def api_list_facts(
    fact_type: str = Query(default="", alias="type"),
    status: str = Query(default="active"),
    project: str = Query(default=""),
    user: dict = Depends(staff_user),
):
    return _listed("fact.query", user, type=fact_type, status=status, project=project)


@router.post("/api/facts")
def api_create_fact(data: dict, user: dict = Depends(staff_user)):
    return {"id": _op("fact.add", data, user)["id"]}


@router.patch("/api/facts/{fact_id}")
def api_update_fact(fact_id: int, data: dict, user: dict = Depends(staff_user)):
    _op("fact.update", {**data, "id": fact_id}, user)
    return {"ok": True}


@router.delete("/api/facts/{fact_id}")
def api_archive_fact(fact_id: int, user: dict = Depends(staff_user)):
    _op("fact.update", {"id": fact_id, "status": "archived"}, user)
    return {"ok": True}


@router.get("/api/todos")
def api_list_todos(
    status: str = Query(default="open"),
    project: str = Query(default=""),
    user: dict = Depends(staff_user),
):
    return _listed("todo.query", user, status=status, project=project)


@router.post("/api/todos")
def api_create_todo(data: dict, user: dict = Depends(staff_user)):
    return {"id": _op("todo.add", {"priority": "medium", **data}, user)["id"]}


@router.patch("/api/todos/{todo_id}")
def api_update_todo(todo_id: int, data: dict, user: dict = Depends(staff_user)):
    _op("todo.update", {**data, "id": todo_id}, user)
    return {"ok": True}


# ── Users ─────────────────────────────────────────────────────
# PM 看得到自己项目里的人（含另外加入的），改用户只给管理员。

_ROLES = ("super_admin", "pm", "member")
_USER_STATUSES = ("active", "pending", "rejected", "inactive")


@router.get("/api/users")
def api_list_users(
    role: str = Query(default=""),
    status: str = Query(default=""),
    user: dict = Depends(staff_user),
):
    allowed = visible_projects(user)
    if allowed is None:
        rows = db.list_users(role=role or None, status=status or None)
    else:
        seen = {}
        for project in sorted(allowed):
            for row in db.list_users(role=role or None, status=status or None, project=project):
                seen.setdefault(row["open_id"], row)
        rows = sorted(seen.values(), key=lambda r: (r.get("role") or "", r.get("name") or ""))
    conv_stats = db.get_user_conv_stats()
    result = []
    for r in rows:
        u = dict(r)
        stats = conv_stats.get(u["open_id"], {"chat_count": 0, "msg_count": 0})
        u["conv_chat_count"] = stats["chat_count"]
        u["conv_msg_count"] = stats["msg_count"]
        u["projects"] = access.projects_of(u)
        u["logins"] = accounts.logins(u["open_id"])
        result.append(u)
    return result


@router.patch("/api/users/{open_id}")
def api_update_user(open_id: str, data: dict, user: dict = Depends(active_admin)):
    if not db.get_user(open_id):
        raise HTTPException(status_code=404, detail="没有这个用户。")
    if "role" in data and data["role"] not in _ROLES:
        raise HTTPException(status_code=400, detail=f"角色只能是：{'、'.join(_ROLES)}。")
    if "status" in data and data["status"] not in _USER_STATUSES:
        raise HTTPException(status_code=400, detail=f"状态只能是：{'、'.join(_USER_STATUSES)}。")
    if open_id == user["open_id"] and any(data.get(k, user[k]) != user[k] for k in ("role", "status")):
        raise HTTPException(status_code=400, detail="不能在后台改自己的角色或状态，请另一位管理员操作。")
    if data.get("project"):
        project = db.get_project_by_name(data["project"])
        if not project or not project["active"] or access.is_unbound(data["project"]):
            raise HTTPException(status_code=400, detail=f"项目「{data['project']}」不存在或已关闭。")
    db.update_user(open_id, **data)
    log.info("user %s changed by %s: %s", open_id, user["open_id"],
             {k: v for k, v in data.items() if k in ("name", "role", "status", "project")})
    return {"ok": True}


@router.post("/api/accounts")
def api_create_account(data: dict, user: dict = Depends(active_admin)):
    """新建不用飞书的账号；建好后用下面的接口发设置口令的链接。"""
    return _op("account.create", data, user)


@router.post("/api/accounts/{open_id}/invite")
def api_invite_account(open_id: str, user: dict = Depends(active_admin)):
    return _op("account.invite", {"open_id": open_id}, user)



# ── 个人密钥（user_keys.py）：PM 管自己的，管理员看全部、给别人生成、吊销任何一把 ──

@router.get("/api/keys")
def api_list_keys(owner: str = "", include_revoked: bool = False, user: dict = Depends(staff_user)):
    return _op("key.list", {"owner": owner or ("all" if access.is_active_admin(user) else ""),
                            "include_revoked": include_revoked}, user)


@router.post("/api/keys")
def api_create_key(response: Response, data: dict, user: dict = Depends(staff_user)):
    response.headers["Cache-Control"] = "no-store"
    return _op("key.create", {k: data.get(k) for k in ("scopes", "label", "channel", "owner")}, user)


@router.post("/api/keys/{key_id}/rotate")
def api_rotate_key(key_id: str, response: Response, user: dict = Depends(staff_user)):
    response.headers["Cache-Control"] = "no-store"
    return _op("key.rotate", {"id": key_id}, user)


@router.post("/api/keys/{key_id}/revoke")
def api_revoke_key(key_id: str, data: dict | None = None, user: dict = Depends(staff_user)):
    return _op("key.revoke", {"id": key_id, "reason": (data or {}).get("reason", "")}, user)

# ── Assumptions ───────────────────────────────────────────────
# 部门、全局、客户范围的预设是大家共用的：PM 能看、只有管理员能改；项目范围的只给负责该项目的人。

_SCOPES = ("dept", "project", "client", "global")
_CONFIDENCES = ("universal", "common", "assumed")


def _assumption_visible(user: dict, row) -> bool:
    return row["scope"] != "project" or _sees(user, row["scope_ref"])


def _assumption_writable(user: dict, scope: str, scope_ref: str):
    if scope not in _SCOPES:
        raise HTTPException(status_code=400, detail=f"范围只能是：{'、'.join(_SCOPES)}。")
    if scope == "project":
        raise HTTPException(status_code=400, detail=project_profile.BACKGROUND_MOVED)
    if not access.is_active_admin(user):
        raise HTTPException(status_code=403, detail="预设只有管理员能改；项目背景请到项目页的档案里改。")


def _assumption(user: dict, assumption_id: int) -> dict:
    row = db.get_assumption(assumption_id)
    if not row:
        raise HTTPException(status_code=404, detail=f"没有编号 #{assumption_id} 的预设。")
    if not _assumption_visible(user, row):
        raise HTTPException(status_code=403, detail=_NOT_YOURS + "。")
    return row


@router.get("/api/assumptions")
def api_list_assumptions(
    scope: str = Query(default=""),
    active_only: bool = Query(default=True),
    user: dict = Depends(staff_user),
):
    rows = db.list_assumptions(scope=scope or None, active_only=active_only)
    return [dict(r) for r in rows if _assumption_visible(user, r)]


@router.post("/api/assumptions")
def api_create_assumption(data: dict, user: dict = Depends(staff_user)):
    scope, scope_ref = data.get("scope", "dept"), str(data.get("scope_ref") or "").strip()
    _assumption_writable(user, scope, scope_ref)
    confidence = data.get("confidence", "common")
    if confidence not in _CONFIDENCES:
        raise HTTPException(status_code=400, detail=f"置信度只能是：{'、'.join(_CONFIDENCES)}。")
    aid = db.add_assumption(_required(data, "title", "标题"), data.get("body", ""),
                            scope=scope, scope_ref=scope_ref, confidence=confidence)
    return {"id": aid}


@router.patch("/api/assumptions/{assumption_id}")
def api_update_assumption(assumption_id: int, data: dict, user: dict = Depends(staff_user)):
    row = _assumption(user, assumption_id)
    _assumption_writable(user, row["scope"], row["scope_ref"])
    _assumption_writable(user, data.get("scope", row["scope"]), data.get("scope_ref", row["scope_ref"]))
    if "confidence" in data and data["confidence"] not in _CONFIDENCES:
        raise HTTPException(status_code=400, detail=f"置信度只能是：{'、'.join(_CONFIDENCES)}。")
    if "title" in data:
        _required(data, "title", "标题")
    db.update_assumption(assumption_id, **data)
    return {"ok": True}


@router.delete("/api/assumptions/{assumption_id}")
def api_archive_assumption(assumption_id: int, user: dict = Depends(staff_user)):
    row = _assumption(user, assumption_id)
    _assumption_writable(user, row["scope"], row["scope_ref"])
    db.update_assumption(assumption_id, active=0)
    return {"ok": True}


# ── 项目页：档案、干系人、本项目设置（冷启动 P5a）──────────────────
# 栏目、角色和可按项目设置的参数都来自声明（project_profile.define、stakeholders.ROLES、
# settings.define(per_project=True)），这里只管权限和转发。管理员看全部项目，PM 只看、只改自己负责的项目。

def _managed_project(user: dict, name: str) -> str:
    name = str(name or "").strip()
    record = db.get_project_by_name(name)
    if not record or access.is_unbound(name):
        raise HTTPException(status_code=404, detail=f"没有项目「{name}」。")
    if not access.can_manage_project(user, name):
        raise HTTPException(status_code=403, detail=f"{_NOT_YOURS}，「{name}」不在其中。")
    return name


@router.get("/api/projects/{name}/profile")
def api_project_profile(name: str, user: dict = Depends(staff_user)):
    name = _managed_project(user, name)
    return {"project": name, "fields": project_profile.describe(name, "pm"),
            "history": project_profile.history(name, 30)}


@router.put("/api/projects/{name}/profile")
def api_save_project_profile(name: str, data: dict, user: dict = Depends(staff_user)):
    name = _managed_project(user, name)
    values = data.get("values")
    if not isinstance(values, dict) or not values:
        raise HTTPException(status_code=400, detail="没有要保存的栏目。")
    try:
        changed = project_profile.update(name, values, actor=user["open_id"])
    except project_profile.ProfileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"changed": changed, "fields": project_profile.describe(name, "pm")}


@router.get("/api/projects/{name}/people")
def api_project_people(name: str, user: dict = Depends(staff_user)):
    name = _managed_project(user, name)
    return {"people": stakeholders.listing(name, "pm", active_only=False), "units": stakeholders.units(name, "pm"),
            "roles": list(stakeholders.ROLES.get()),
            "sides": list(stakeholders.SIDES), "influence": list(stakeholders.INFLUENCE)}


@router.get("/api/projects/{name}/people/options")
def api_project_people_options(name: str, user: dict = Depends(staff_user)):
    """可登记的人：人员树里启用的人员和所属路径（公司组织结构对 PM 本来可查，见 query_people）。"""
    _managed_project(user, name)
    org = people.Org()
    return [{"id": row["id"], "name": row["name"], "path": org.path(row["id"])}
            for row in org.nodes.values() if row["type"] == "person"]


# ── 项目页：群聊（chatlogger 归档的飞书群归入本项目，chatlog_links.py）─────
# 登记、移除、单独关闭的规则和同步接口都在 chatlog_links.py，这里只管权限和转发。

@router.get("/api/projects/{name}/chatlog")
def api_project_chatlog(name: str, user: dict = Depends(staff_user)):
    _managed_project(user, name)
    return _op("chatlog.groups", {"project": name}, user)


@router.post("/api/projects/{name}/chatlog")
def api_link_project_chatlog(name: str, data: dict, user: dict = Depends(staff_user)):
    _managed_project(user, name)
    return _op("chatlog.link", {"project": name, **data}, user)


@router.delete("/api/projects/{name}/chatlog/{chat_id}")
def api_unlink_project_chatlog(name: str, chat_id: str, user: dict = Depends(staff_user)):
    _managed_project(user, name)
    return _op("chatlog.unlink", {"project": name, "chat_id": chat_id}, user)


@router.patch("/api/projects/{name}/chatlog/{chat_id}")
def api_close_project_chatlog(name: str, chat_id: str, data: dict, user: dict = Depends(staff_user)):
    _managed_project(user, name)
    closed = data.get("closed")
    if not isinstance(closed, bool):
        raise HTTPException(status_code=400, detail="closed 应为 true 或 false。")
    return _op("chatlog.close", {"project": name, "chat_id": chat_id, "closed": closed}, user)


def _stakeholder_call(fn, *args):
    try:
        return fn(*args)
    except stakeholders.StakeholderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/projects/{name}/people")
def api_add_project_person(name: str, data: dict, user: dict = Depends(staff_user)):
    name = _managed_project(user, name)
    try:
        person_id = int(data.get("person_id"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="请从人员树里选人；人员树里还没有的人，管理员先在「组织」页添加。") from None
    return {"id": _stakeholder_call(stakeholders.link, name, person_id, data)}


def _project_person(user: dict, name: str, link_id: int) -> str:
    name = _managed_project(user, name)
    row = db.get_project_person(link_id)
    if not row or row["project"] != name:
        raise HTTPException(status_code=404, detail="没有这条干系人登记。")
    return name


@router.patch("/api/projects/{name}/people/{link_id}")
def api_change_project_person(name: str, link_id: int, data: dict, user: dict = Depends(staff_user)):
    _project_person(user, name, link_id)
    return {"ok": _stakeholder_call(stakeholders.change, link_id, data)}


@router.delete("/api/projects/{name}/people/{link_id}")
def api_remove_project_person(name: str, link_id: int, user: dict = Depends(staff_user)):
    _project_person(user, name, link_id)
    return {"ok": _stakeholder_call(stakeholders.change, link_id, {"active": 0})}


@router.get("/api/projects/{name}/settings")
def api_project_settings(name: str, user: dict = Depends(staff_user)):
    name = _managed_project(user, name)
    return {"settings": settings.describe(project=name), "history": settings.history(limit=30, project=name)}


def _project_setting_call(fn, key: str, *args, **kwargs):
    try:
        return fn(key, *args, **kwargs)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"未知配置项：{key}") from exc
    except settings.SettingError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/api/projects/{name}/settings/{key}")
def api_update_project_setting(name: str, key: str, data: SettingValue, user: dict = Depends(staff_user)):
    name = _managed_project(user, name)
    return _project_setting_call(settings.update, key, data.value, actor=user["open_id"], project=name)


@router.delete("/api/projects/{name}/settings/{key}")
def api_reset_project_setting(name: str, key: str, user: dict = Depends(staff_user)):
    name = _managed_project(user, name)
    return _project_setting_call(settings.reset, key, actor=user["open_id"], project=name)


# ── 项目页：启动清单（冷启动 P5b）──────────────────────────────
# 规则（就绪度、停滞、阶段、标记、挂起）都在 onboarding.py，这里只管权限和转发。

def _onboarding_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (ValueError, workspace.WorkspaceError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _onboarding_project(user: dict, name: str, *, need_enrolled: bool = False) -> str:
    name = _managed_project(user, name)
    if need_enrolled and not onboarding.enrolled(name):
        raise HTTPException(status_code=400, detail="本项目没有走启动流程，可在「本项目设置」里打开。")
    return name


@router.get("/api/projects/{name}/onboarding")
def api_project_onboarding(name: str, user: dict = Depends(staff_user)):
    name = _onboarding_project(user, name)
    return onboarding.admin_view(name)


@router.post("/api/projects/{name}/onboarding/marks")
def api_mark_onboarding(name: str, data: dict, user: dict = Depends(staff_user)):
    name = _onboarding_project(user, name, need_enrolled=True)
    step_ref, state = data.get("step"), data.get("state")
    if not isinstance(step_ref, str) or not step_ref.strip() or not isinstance(state, str) or not state.strip():
        raise HTTPException(status_code=400, detail="请提供清单项 step 和标记 state（skipped / later / na / clear）。")
    days = data.get("days")
    if days is None:
        days = onboarding.REST_DAYS
    elif not isinstance(days, int) or isinstance(days, bool):
        raise HTTPException(status_code=400, detail="days 应为整数天数。")
    text = _onboarding_call(onboarding.mark, name, step_ref, state, user["open_id"], days=days)
    return {"text": text, **onboarding.admin_view(name)}


@router.post("/api/projects/{name}/onboarding/suspend")
def api_suspend_onboarding(name: str, data: dict, user: dict = Depends(staff_user)):
    name = _onboarding_project(user, name, need_enrolled=True)
    until = data.get("until")
    if until is None:
        text = onboarding.resume(name)
    else:
        day = _onboarding_call(workspace.parse_day, until, "挂起日期")
        if day is None:
            raise HTTPException(status_code=400, detail="挂起日期应为 YYYY-MM-DD 格式；要恢复请传 null。")
        text = _onboarding_call(onboarding.suspend, name, day, user["open_id"])
    return {"text": text, **onboarding.admin_view(name)}


@router.get("/api/onboarding/projects")
def api_onboarding_projects(user: dict = Depends(active_admin)):
    return {"projects": onboarding.started_projects()}


# ── 项目页：已有项目接入（冷启动 P5e）─────────────────────────────
# 评估、类型和撤回的规则在 adoption.py；接入开关是项目级设置 onboarding_existing_mode，走上面的设置接口。

@router.get("/api/adoption/projects")
def api_adoption_projects(user: dict = Depends(active_admin)):
    return {"projects": adoption.evaluations(),
            "modes": [{"value": value, "label": label} for value, label in adoption.MODE.choices],
            "kinds": [{"key": kind.key, "label": kind.label} for kind in adoption.KINDS.values()]}


@router.put("/api/projects/{name}/adoption")
def api_set_adoption_kind(name: str, data: dict, user: dict = Depends(active_admin)):
    name, kind = _managed_project(user, name), data.get("kind")
    if not isinstance(kind, str):
        raise HTTPException(status_code=400, detail="请提供类型 kind；空串表示恢复自动判定。")
    _onboarding_call(adoption.set_kind, name, kind, user["open_id"])
    return {"ok": True}


@router.get("/api/projects/{name}/batches")
def api_project_batches(name: str, user: dict = Depends(staff_user)):
    return {"batches": adoption.batches(_managed_project(user, name))}


@router.post("/api/projects/{name}/batches/undo")
def api_undo_batch_entry(name: str, data: dict, user: dict = Depends(staff_user)):
    name, entry = _managed_project(user, name), data.get("id")
    if not isinstance(entry, int) or isinstance(entry, bool):
        raise HTTPException(status_code=400, detail="请提供要撤回的条目编号 id。")
    text = _onboarding_call(adoption.undo, name, entry, user["open_id"])
    return {"text": text, "batches": adoption.batches(name)}


@router.get("/api/projects/{name}/activity")
def api_project_activity(name: str, days: int = Query(default=activity.DAYS, ge=1, le=activity.MAX_DAYS),
                         user: dict = Depends(active_admin)):
    """后台替这个项目做了什么，和看效果的几个数。只给管理员。"""
    return activity.overview(_managed_project(user, name), days)


# ── Logs ──────────────────────────────────────────────────────
# 应用日志含所有项目的消息摘要和 open_id，只给管理员。

_LOG = Path(__file__).parent / "logs" / "app.log"


@router.get("/api/logs")
def api_get_logs(lines: int = Query(default=100, le=500), user: dict = Depends(active_admin)):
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
