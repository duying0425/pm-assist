"""会议资料的操作：投递、看登记状态、改项目。

投递和接口 /api/ingest、飞书私聊发文件走同一条 intake.submit（去重、回执、分拣都一样），
这里只是让 MCP 和网页端也能交资料。看状态和改项目与 /meeting show、/meeting move、回执卡按钮共用 meetings 的实现。
"""
from __future__ import annotations

import db
import intake
import meetings
import ops
import people

_MEETING_ID = {"type": "string", "description": "会议编号，如 M12"}
_TRANSPORT = {"mcp": "mcp", "web": "web"}


def _meeting_id(value) -> int:
    try:
        return meetings.parse_card_id(str(value).strip().upper())
    except (TypeError, ValueError):
        raise ops.OpError("invalid_argument", f"会议编号「{value}」不对，应为 M12 这样的格式。") from None


@ops.op("meeting.submit", "投递一份 pm-meeting/1 格式的会议资料（Markdown 全文）。登记后回执和分拣结果发到本人的通知。", {
    "content": {"type": "string", "description": "pm-meeting/1 Markdown 全文，最大 2 MB"},
    "project": {"type": "string", "description": "指定项目；不填则按内容自动分拣"},
    "dry_run": {"type": "boolean", "description": "只校验不登记，默认 false"}},
    required=("content",), mode="action",
    allow=lambda p: p.via in _TRANSPORT and ops.staff(p))
def submit(args, principal):
    result = intake.submit(args["content"], uploader=principal.user, transport=_TRANSPORT[principal.via],
                           project=(args.get("project") or "").strip() or None,
                           dry_run=bool(args.get("dry_run")))
    if result.status_code != 200:
        raise ops.OpError("invalid_argument", result.message)
    report = result.report
    return {"status": report.status, "id": report.item_id, "project": report.project,
            "missing": report.missing, "warnings": report.warnings, "message": result.message}


@ops.op("meeting.status", "看一场会议的登记和分拣状态：所属项目、缺哪些字段、决议和行动项数量。",
        {"id": _MEETING_ID}, required=("id",))
def status(args, principal):
    meeting_id = _meeting_id(args["id"])
    item = meetings.card(meeting_id, visible_to=principal.user, compact=True, roles=people.RoleBook())
    if not item:
        raise ops.OpError("not_found", f"找不到你能看的会议 M{meeting_id}。")
    detail = db.get_meeting(meeting_id)
    item.update(status=detail["status"], visibility=detail["visibility"])
    return item


@ops.op("meeting.move", f"把会议改到另一个项目，或改成「{meetings.PERSONAL_TARGET}」。原分拣记录保留。", {
    "id": _MEETING_ID,
    "target": {"type": "string", "description": f"目标项目名，或「{meetings.PERSONAL_TARGET}」"}},
    required=("id", "target"), mode="action", allow=ops.staff)
def move(args, principal):
    meeting_id = _meeting_id(args["id"])
    how = {"mcp": "MCP", "web": "网页"}.get(principal.via, "命令")
    try:
        result = meetings.move(principal.user, meeting_id, args["target"], how=how)
    except meetings.MoveError as exc:
        text = str(exc)
        code = "no_permission" if text.startswith("无权限") else "not_found" if text.endswith("不存在。") else "invalid_argument"
        raise ops.OpError(code, text) from None
    return {"id": f"M{meeting_id}", "changed": result["changed"], "message": result["message"]}
