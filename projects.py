"""项目创建收口：建项目的入口（/admin project add、管理员 /join、创建项目审批卡、后台新建项目）都调 ``create``。

加入和退出项目的规则（当前项目怎么换）也在这里：``join`` / ``leave``。

有了唯一的「项目已创建」时机，冷启动的启动清单（P5b ``onboarding``）和项目模板（P5c）用 ``on_created(fn)``
登记钩子，不再分别改四个入口。钩子在项目写入并提交后依次调用，出错只记日志，不影响项目已建好。
"""
from __future__ import annotations

import logging
from collections.abc import Callable

import access
import db

log = logging.getLogger(__name__)

NAME_CHARS = 40

_HOOKS: list[Callable[[dict], None]] = []


class ProjectError(ValueError):
    """不能建的项目；消息原样给人看。"""


def on_created(hook: Callable[[dict], None]) -> Callable[[dict], None]:
    """登记「项目已创建」钩子，参数是新项目的 projects 行（dict）。可当装饰器用。"""
    if hook not in _HOOKS:
        _HOOKS.append(hook)
    return hook


def check_name(name: str) -> str:
    name = str(name or "").strip()
    if not name:
        raise ProjectError("项目名不能为空。")
    if access.is_unbound(name):
        raise ProjectError(f"「{name}」是系统保留名，不能用作项目名。")
    if len(name) > NAME_CHARS:
        raise ProjectError(f"项目名不超过 {NAME_CHARS} 个字。")
    return name


def create(name: str, *, description: str = "", created_by: str = "") -> int:
    """建项目并触发钩子；重名、保留名、空名抛 ProjectError。返回项目编号。"""
    name = check_name(name)
    with db.transaction(write=True) as conn:
        if db.get_project_by_name(name, conn=conn):
            raise ProjectError(f"项目「{name}」已存在。")
        project_id = db.add_project(name, str(description or "").strip(), created_by, conn=conn)
    record = db.get_project(project_id)
    for hook in list(_HOOKS):
        try:
            hook(record)
        except Exception:
            log.exception("project created hook failed project=%s hook=%s", name, getattr(hook, "__name__", hook))
    log.info("project created name=%s id=%s by=%s", name, project_id, created_by or "-")
    return project_id


def join(open_id: str, project: str, *, conn=None) -> bool:
    """加入项目：还没有当前项目时设为当前项目，否则加为另一个项目。本来就在里面返回 False。权限由调用方检查。"""
    user = db.get_user(open_id, conn=conn)
    if not user.get("project"):
        db.remove_user_project(open_id, project, conn=conn)
        db.update_user(open_id, project=project, conn=conn)
        return True
    if project == user["project"] or project in db.get_user_projects(open_id, conn=conn):
        return False
    db.add_user_project(open_id, project, conn=conn)
    return True


def leave(open_id: str, project: str, *, conn=None) -> None:
    """退出项目：退出的是当前项目时换成另一个，没有了就清空。角色不变。"""
    user = db.get_user(open_id, conn=conn)
    if project == user.get("project"):
        others = [name for name in db.get_user_projects(open_id, conn=conn) if name != project
                  and not access.is_unbound(name)]
        if others:
            db.switch_user_project(open_id, others[0], conn=conn)
        else:
            db.update_user(open_id, project="", conn=conn)
    db.remove_user_project(open_id, project, conn=conn)
