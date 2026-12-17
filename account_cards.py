"""账号与项目申请的审批按钮（approve_user / reject_user / approve_project / reject_project）。

只有已启用的管理员能点。结果通知经发件箱发给申请人（background.spawn，不等发送）。
处理函数由 actions.respond 在线程里调。
"""
from __future__ import annotations

import logging

import access
import actions
import background
import db
import feishu
import notify
import onboarding
import projects

log = logging.getLogger(__name__)

def _tell(open_id: str, text: str) -> None:
    background.spawn(notify.push(open_id, text, kind="account"), name=f"account notice {open_id}")


def _already(toast: str, text: str) -> dict:
    return {"toast": {"type": "info", "content": toast},
            "card": {"type": "raw", "data": {"schema": "2.0", "config": {"enable_forward": False},
                                             "body": {"elements": [{"tag": "markdown", "content": text}]}}}}


def _admin_only(run):
    def guarded(value: dict, actor: str, message_id: str, form: dict | None) -> dict:
        if not access.is_active_admin(db.get_user(actor) if actor else None):
            return {"toast": {"type": "error", "content": "无权限：只有管理员可以审批"}}
        return run(value)
    return guarded


@_admin_only
def approve_user(value: dict) -> dict:
    open_id, name = value.get("open_id", ""), value.get("name", "")
    role, project = value.get("role", "member"), value.get("project", "")
    existing = db.get_user(open_id)
    if existing and access.is_active_user(existing) and existing.get("project"):
        # 已注册的人再加入一个项目（或新用户一次申请了多个项目，后批准的那个）：加为另一个项目，当前项目和角色不变
        if project and project not in access.projects_of(existing):
            db.add_user_project(open_id, project)
            _tell(open_id, f"🎉 你加入项目「{project}」的申请已通过！\n"
                           f"当前项目仍是「{existing['project']}」，发 /project {project} 切换。")
            log.info("approved %s joining project %s", open_id, project)
            return feishu.card_approved_response(name, existing.get("role", role), project)
    if existing and existing.get("status") == "active":
        return _already("已由其他管理员审批通过", f"✅ {name} 已审批通过（重复操作已忽略）")
    db.update_user(open_id, role=role, project=project, status="active")
    onboarding.on_user_activated(open_id)
    _tell(open_id, f"🎉 你的注册申请已通过！\n角色：{access.ROLE_NAMES.get(role, role)}\n项目：{project}\n\n"
                   f"现在可以直接 @Bot 与我对话了，发 /help 查看可用命令。")
    log.info("approved user %s name=%s role=%s project=%s", open_id, name, role, project)
    return feishu.card_approved_response(name, role, project)


@_admin_only
def reject_user(value: dict) -> dict:
    open_id, name, project = value.get("open_id", ""), value.get("name", ""), value.get("project", "")
    existing = db.get_user(open_id)
    if existing and existing.get("status") == "active" and project and project not in access.projects_of(existing):
        # 已注册的人加入另一个项目被拒：账号和已有项目不受影响
        _tell(open_id, f"很抱歉，你加入项目「{project}」的申请未通过。如有疑问请联系管理员。")
        log.info("rejected %s joining project %s", open_id, project)
        return feishu.card_rejected_response(name)
    if existing and existing.get("status") in ("rejected", "active"):
        return _already("该申请已处理", "该申请已处理（重复操作已忽略）")
    db.update_user(open_id, status="rejected")
    _tell(open_id, f"很抱歉，你{f'加入「{project}」' if project else ''}的注册申请已被拒绝。如有疑问请联系管理员。")
    log.info("rejected user %s name=%s", open_id, name)
    return feishu.card_rejected_response(name)


@_admin_only
def approve_project(value: dict) -> dict:
    open_id, name = value.get("open_id", ""), value.get("name", "")
    proj_name, description = value.get("proj_name", ""), value.get("description", "")
    if db.get_project_by_name(proj_name):
        return _already(f"项目「{proj_name}」已存在", f"⚠️ 项目「{proj_name}」已存在（可能已由其他管理员批准）")
    try:
        projects.create(proj_name, description=description, created_by=open_id)
    except projects.ProjectError as exc:
        return {"toast": {"type": "info", "content": str(exc)}}
    requester = db.get_user(open_id)
    if requester and access.is_active_user(requester) and requester.get("project"):
        db.add_user_project(open_id, proj_name)  # 已注册的人：新项目加为另一个项目，当前项目不变
        joined = f"已加入该项目，当前项目仍是「{requester['project']}」，发 /project {proj_name} 切换。"
    else:
        db.upsert_user(open_id, name=name, role="pm", project=proj_name, status="active")
        onboarding.on_user_activated(open_id)
        joined = "你已绑定到该项目，发 /help 查看可用命令。"
    _tell(open_id, f"🎉 你的项目创建申请已通过！\n项目：{proj_name}\n\n{joined}")
    log.info("approved project %s by %s name=%s", proj_name, open_id, name)
    return feishu.card_project_approved_response(name, proj_name)


@_admin_only
def reject_project(value: dict) -> dict:
    open_id, name, proj_name = value.get("open_id", ""), value.get("name", ""), value.get("proj_name", "")
    _tell(open_id, f"很抱歉，你申请创建的项目「{proj_name}」已被拒绝。如有疑问请联系管理员。")
    log.info("rejected project %s by %s name=%s", proj_name, open_id, name)
    return feishu.card_project_rejected_response(name, proj_name)


for _name, _run in {"approve_user": approve_user, "reject_user": reject_user,
                    "approve_project": approve_project, "reject_project": reject_project}.items():
    actions.register(_name, _run)
