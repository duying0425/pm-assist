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


def is_active_user(user: dict | None) -> bool:
    return is_active_staff(user) or bool(user and user.get("status") == "active" and user.get("role") == "member")


def fact_dimensions(user: dict) -> tuple[str, ...] | None:
    return MEMBER_DIMENSIONS if user.get("role") == "member" else None


def people_project(user: dict, project: str | None) -> str | None:
    """Scope of registered users and ledger entries. None means all projects."""
    if not is_active_user(user):
        raise ProjectAccessError("no_permission")
    if is_active_admin(user):
        return project or None
    own = user.get("project") or ""
    if project and project != own:
        raise ProjectAccessError("no_permission")
    return own


def offers_meeting_tools(user: dict, chat_type: str) -> bool:
    return chat_type == "p2p" and is_active_staff(user)


def check_project(user: dict | None, name: str, *, conn=None, scope_first: bool = False) -> dict:
    import db

    if not name:
        raise ProjectAccessError("invalid_argument")
    in_scope = is_active_staff(user) and (is_active_admin(user) or user.get("project") == name)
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
    active = [p for p in db.list_projects() if is_active_admin(user) or p["name"] in (project, bound)]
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


def intake_projects(uploader: dict | None, *, conn=None) -> list[str]:
    """Projects an uploader's materials may be sorted into by rules, the model or a sorting card.

    Only the uploader's own bound project, so nothing lands in another PM's project unless
    someone moves it deliberately (/meeting move). An admin without a bound project may use
    every active project, matching main._resolve_project.
    """
    import db

    if not is_active_staff(uploader):
        return []
    active = [project["name"] for project in db.list_projects(conn=conn)]
    own = uploader.get("project") or ""
    if not own and is_active_admin(uploader):
        return active
    return [name for name in active if name == own]


def visible_items_sql(user: dict, alias: str) -> tuple[str, list]:
    if not is_active_staff(user):
        return "0", []
    item = f"{alias}." if alias else ""
    open_id = user.get("open_id", "")
    if is_active_admin(user):
        return f"({item}visibility!='personal' OR {item}uploader=?)", [open_id]
    return (
        f"(({item}status='active' AND {item}visibility='project' AND {item}project=?)"
        f" OR ({item}status='active' AND {item}visibility='personal' AND {item}uploader=?)"
        f" OR ({item}status='unassigned' AND {item}uploader=?))",
        [user.get("project", ""), open_id, open_id],
    )
