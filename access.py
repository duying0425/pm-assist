"""Permissions for explicit project access and intake items.

agent_tools.resolve_project and main._resolve_project also resolve chat bindings
and default projects. They retain those conversation-specific semantics.
"""
from __future__ import annotations


class ProjectAccessError(ValueError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def is_active_staff(user: dict | None) -> bool:
    return bool(user and user.get("status") == "active" and user.get("role") in ("pm", "super_admin"))


def is_active_admin(user: dict | None) -> bool:
    return is_active_staff(user) and user["role"] == "super_admin"


def agent_identity(user: dict, project: str | None = None) -> dict:
    """Inside a model loop, an admin acts as a PM of their bound project or command task project."""
    if user.get("role") == "super_admin":
        return {**user, "role": "pm", "project": project or user.get("project") or ""}
    return user


MEMBER_DIMENSIONS = ("schedule", "stakeholder", "resource", "scope")

# 角色的中文名：回复、卡片、通知里统一用这一份
ROLE_NAMES = {"super_admin": "管理员", "pm": "项目经理PM", "member": "项目成员", "pending": "待审批"}


def is_active_user(user: dict | None) -> bool:
    return is_active_staff(user) or bool(user and user.get("status") == "active" and user.get("role") == "member")


def ledger_viewer(user: dict | None, chat_type: str = "p2p") -> str:
    """台账按谁的眼光给：'pm'（全部维度和待办）或 'member'（MEMBER_DIMENSIONS，不含风险、决策和待办）。

    私聊里 PM 和管理员是 'pm'；群聊里无论谁问都按 'member'（群里人人看得到答复），与 profile_viewer 一致。
    对话的查询工具、提示词里的台账概况和人员查询都按这里判断，不在别处另写。"""
    staff = bool(user) and user.get("role") in ("pm", "super_admin")
    return "pm" if staff and chat_type == "p2p" else "member"


def fact_dimensions(user: dict, chat_type: str = "p2p") -> tuple[str, ...] | None:
    """可查询的事项维度；None 表示不限。"""
    return None if ledger_viewer(user, chat_type) == "pm" else MEMBER_DIMENSIONS


def in_project(item: dict | None, project: str | None) -> bool:
    """命令、卡片和洗盘按编号改条目前的项目核对：条目存在且属于本次的项目。

    project 为 None 表示未绑定项目的管理员（main._resolve_project 的全量范围），不限项目。"""
    return bool(item) and (project is None or item.get("project") == project)


def projects_of(user: dict | None) -> list[str]:
    """Projects a user belongs to: the current one (users.project) first, then others they joined.

    The current project is the default for commands, menus and the model loop; every listed project may be
    used when named explicitly. The reserved unbound project is never one of them.
    """
    if not user:
        return []
    if "projects" in user:
        extra = user["projects"]
    else:
        import db
        extra = db.get_user_projects(user["open_id"]) if user.get("open_id") else []
    names = [user.get("project") or "", *extra]
    return [name for name in dict.fromkeys(names) if name and not is_unbound(name)]


def people_project(user: dict, project: str | None) -> str | None:
    """Scope of registered users and ledger entries. None means all projects."""
    if not is_active_user(user):
        raise ProjectAccessError("no_permission")
    if is_active_admin(user):
        return project or None
    if project:
        if project not in projects_of(user):
            raise ProjectAccessError("no_permission")
        return project
    return user.get("project") or ""


def offers_meeting_tools(user: dict, chat_type: str) -> bool:
    return chat_type == "p2p" and is_active_staff(user)


def check_project(user: dict | None, name: str, *, conn=None, scope_first: bool = False) -> dict:
    import db

    if not name:
        raise ProjectAccessError("invalid_argument")
    in_scope = is_active_staff(user) and (is_active_admin(user) or name in projects_of(user))
    if scope_first and not in_scope:
        raise ProjectAccessError("no_permission")
    project = db.get_project_by_name(name, conn=conn) if conn is not None else db.get_project_by_name(name)
    if not project or not project["active"]:
        raise ProjectAccessError("not_found")
    if not in_scope:
        raise ProjectAccessError("no_permission")
    return project


def can_use_project(user: dict | None, name: str, *, conn=None) -> bool:
    try:
        check_project(user, name, conn=conn)
    except ProjectAccessError:
        return False
    return True


def continuation_scope(user: dict, chat_id: str, chat_type: str) -> dict:
    """Capture the permissions behind a prompt that may be replayed later."""
    import db
    import workspace

    bound = db.get_chat_binding(chat_id) if chat_type == "group" else None
    project = user.get("project") or ""
    own = projects_of(user)
    active = [p for p in db.list_projects() if is_active_admin(user) or p["name"] in (*own, bound)]
    saved = workspace.bindings() if offers_meeting_tools(user, chat_type) else {}
    files = {p["name"]: saved[p["id"]] for p in active if p["id"] in saved and can_use_project(user, p["name"])}
    return {"role": user.get("role"), "project": project, "binding": bound,
            "active": sorted(p["name"] for p in active), "files": files}


UNBOUND_PROJECT = "默认"
"""Where a non-admin without a bound project resolves to (main._resolve_project, agent.Ctx).

The project row is closed and holds no data (closed 2026-12-02 after it had become a shared
bucket). Project tools and project commands answer "bind a project first" for it instead of
querying, and it is never offered for sorting or reopened, so the name only marks "no project".
"""


def is_unbound(project: str | None) -> bool:
    return project == UNBOUND_PROJECT


def private_project(user: dict) -> str | None:
    """单聊（以及按单聊算的入口，如 MCP）的当前项目：跟着人走。

    用户绑定的项目 > 管理员返回 None（不限项目）> 未绑定标记 UNBOUND_PROJECT。
    不能返回空值：台账查询把空项目当作全部项目。"""
    if user.get("project"):
        return user["project"]
    return None if user.get("role") == "super_admin" else UNBOUND_PROJECT


def unbound_hint(chat_type: str) -> str:
    """没有项目可查时，告诉对方怎么办：群聊是群没绑定，单聊是本人没加入项目。"""
    if chat_type == "group":
        return "本群还没有绑定项目：请项目经理在群里发一条消息自动绑定，或由管理员发 /admin project bind [项目名]"
    return "当前用户还没有绑定项目：请用户发 /start 查看项目并申请加入"


def intake_projects(uploader: dict | None, *, conn=None) -> list[str]:
    """Projects an uploader's materials may be sorted into by rules, the model or a sorting card.

    Only the uploader's own projects, so nothing lands in another PM's project unless
    someone moves it deliberately (/meeting move). An admin without a bound project may use
    every active project, matching main._resolve_project.
    """
    import db

    if not is_active_staff(uploader):
        return []
    active = [project["name"] for project in db.list_projects(conn=conn)]
    if not uploader.get("project") and is_active_admin(uploader):
        return active
    own = projects_of(uploader)
    return [name for name in active if name in own]


def visible_items_sql(user: dict, alias: str) -> tuple[str, list]:
    if not is_active_staff(user):
        return "0", []
    item = f"{alias}." if alias else ""
    open_id = user.get("open_id", "")
    if is_active_admin(user):
        return f"({item}visibility!='personal' OR {item}uploader=?)", [open_id]
    own = projects_of(user) or [""]
    marks = ",".join("?" * len(own))
    return (
        f"(({item}status='active' AND {item}visibility='project' AND {item}project IN ({marks}))"
        f" OR ({item}status='active' AND {item}visibility='personal' AND {item}uploader=?)"
        f" OR ({item}status='unassigned' AND {item}uploader=?))",
        [*own, open_id, open_id],
    )


def review_projects(user: dict | None) -> list[str]:
    """Projects whose review queue (candidates) a user may act on.

    A PM: their projects. An admin: their projects when bound (as in the model loop), otherwise every
    active project. Nobody reviews the reserved unbound project.
    """
    import db

    if not is_active_staff(user):
        return []
    if not user.get("project") and is_active_admin(user):
        return [p["name"] for p in db.list_projects() if not is_unbound(p["name"])]
    return [name for name in projects_of(user) if can_use_project(user, name)]


def project_staff(project: str) -> list[dict]:
    """Active PMs of a project and admins who joined it (current or additional project)."""
    import db

    if not project or is_unbound(project):
        return []
    return [user for user in db.list_users(status="active", project=project) if is_active_staff(user)]


def project_reviewers(project: str) -> list[dict]:
    """Who receives a project's background review cards: for now the project's staff (later the workspace owner)."""
    return project_staff(project)


# 组织结构是全公司的，只由管理员维护：从项目资料里提出的人员变更也只发给管理员确认。
ADMIN_TARGETS = ("person",)


def needs_admin(target_type: str, payload: dict | None = None) -> bool:
    """组织结构改动只由管理员确认：人员目标，以及顺带新建人员的建议（payload 带 new_person）。"""
    return target_type in ADMIN_TARGETS or bool((payload or {}).get("new_person"))


def admins() -> list[dict]:
    """在用的系统管理员。"""
    import db

    return [user for user in db.list_users(status="active") if is_active_admin(user)]


def reviewers(project: str, target_type: str = "", payload: dict | None = None) -> list[dict]:
    """Who should see a queued change of this target type from this project."""
    if needs_admin(target_type, payload):
        return admins()
    return project_reviewers(project)


def can_manage_project(user: dict | None, project: str) -> bool:
    """改项目的档案、干系人和本项目设置，管理项目资料吸收：管理员，或负责该项目的 PM。"""
    if not project or is_unbound(project):
        return False
    return is_active_admin(user) or (is_active_staff(user) and project in projects_of(user))


def can_manage_absorb(user: dict | None, project: str) -> bool:
    """温故知新 2：手动扫描资料、修改不吸收清单。项目的 PM 和管理员。"""
    return can_manage_project(user, project)


def profile_viewer(user: dict | None, project: str | None, chat_type: str = "p2p") -> str | None:
    """项目档案和干系人按谁的眼光给：'pm'（全部栏目和影响力）、'member'（成员可见的栏目，无影响力）或 None。

    项目的 PM 和管理员私聊时是 'pm'；群聊里无论谁问都按 'member'（内容大家都看得到）；本项目成员是 'member'。
    对话、后台、早报都按这里判断，不在别处另写。"""
    if not project or is_unbound(project) or not is_active_user(user):
        return None
    if chat_type == "p2p" and can_manage_project(user, project):
        return "pm"
    if chat_type != "p2p" or project in projects_of(user) or is_active_admin(user):
        return "member"
    return None


def can_review(user: dict | None, project: str, target_type: str = "", payload: dict | None = None) -> bool:
    """May this user approve or ignore one queued change? Checked again at every click, with current rights.

    A scheduled task belongs to the person who asked for it; ledger changes need the right to use the project.
    """
    if target_type == "schedule":
        return is_active_staff(user) and (payload or {}).get("open_id") == user.get("open_id")
    if needs_admin(target_type, payload):
        return is_active_admin(user)
    return bool(project) and not is_unbound(project) and can_use_project(user, project)
