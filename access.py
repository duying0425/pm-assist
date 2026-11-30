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


GENERAL_PROJECT = "默认"


def intake_projects(uploader: dict | None, *, conn=None) -> list[str]:
    """Projects an uploader's materials may be sorted into by rules, the model or a sorting card.

    Only the uploader's own bound project plus the general project 默认, so nothing lands in
    another PM's project unless someone moves it deliberately (/meeting move). An admin
    without a bound project may use every active project, matching main._resolve_project.
    """
    import db

    if not is_active_staff(uploader):
        return []
    active = [project["name"] for project in db.list_projects(conn=conn)]
    own = uploader.get("project") or ""
    if not own and is_active_admin(uploader):
        return active
    return sorted((name for name in active if name in (own, GENERAL_PROJECT)), key=lambda name: name != own)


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
