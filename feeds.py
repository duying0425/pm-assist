"""只读订阅：日程订阅（iCalendar）和只读看板，用个人密钥认人（docs/架构/个人密钥.md 第 7 节）。

* 两个用途 ``calendar``（日程订阅）、``board``（只读看板）登记在这里，都是 ``in_url=True``：日历程序和
  书签只能填一个地址，所以密钥可以放在 ``?key=``。也接受 ``Authorization: Bearer``。
* 数据一律经操作层取：``feed.calendar`` / ``feed.board`` 在本人的每个项目上调 ``todo.query`` 和
  ``fact.query``（入口 ``via="link"``），权限、成员视角（看不到待办、风险、决策）与网页端和飞书完全一样。
  只查本人负责或加入的项目（access.projects_of），管理员也不放宽成全部项目。
* 链接里有密钥，所以：响应不缓存、不带 Referer、不让搜索引擎收录；页面里没有外链和脚本。
  本服务的访问日志由 user_keys.RedactFilter 去掉密钥；网关日志要另外处理（见设计文档）。
"""
from __future__ import annotations

import html
from datetime import date, datetime, timedelta, timezone

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response

import access
import ops
import user_keys
from ops import OpError, Principal, op

_SHANGHAI = timezone(timedelta(hours=8))

CALENDAR = user_keys.scope(
    "calendar", label="日程订阅", in_url=True, path="/feed/calendar.ics",
    description="生成一个日历订阅地址，加进手机、Outlook 或 Google 日历：你负责或加入的项目的里程碑，"
                "PM 还能看到待办的截止日。只读，日历程序定时刷新。")
BOARD = user_keys.scope(
    "board", label="只读看板", in_url=True, path="/feed/board",
    description="生成一个网页链接，打开就是你的项目看板：逾期和快到期的待办、近期里程碑、未关闭的高优先级风险、"
                "最近的决策（成员只看里程碑）。只读，可放书签或大屏。")

_LINK_HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "X-Content-Type-Options": "nosniff",
}


def _today() -> date:
    return datetime.now(_SHANGHAI).date()


def _link_only(principal: Principal) -> bool:
    return principal.via in ("link", "web")


def _projects(principal: Principal, wanted: str = "") -> list[str]:
    mine = [p for p in access.projects_of(principal.user) if not access.is_unbound(p)]
    if wanted:
        if wanted not in mine:
            raise OpError("no_permission", f"「{wanted}」不是你负责或加入的项目。")
        return [wanted]
    return mine


def _query(name: str, args: dict, principal: Principal, project: str) -> list[dict]:
    """在一个项目上查；成员查不了的（待办、风险、决策）返回空，不报错。"""
    scoped = Principal(principal.user, principal.via, "p2p", project)
    try:
        return ops.call(name, {**args, "project": project, "limit": args.get("limit", 500)}, scoped)["items"]
    except OpError as exc:
        if exc.code == "no_permission":
            return []
        raise


_PROJECT = {"type": "string", "description": "只看这个项目；留空是你负责或加入的全部项目"}


# ── 日程订阅 ────────────────────────────────────────────────────

@op("feed.calendar", "日程订阅的条目：里程碑，以及待办的截止日（只给 PM 视角）。",
    {"project": _PROJECT, "days_back": {"type": "integer", "description": "往前看几天，默认 30"},
     "days_ahead": {"type": "integer", "description": "往后看几天，默认 365"}},
    allow=_link_only)
def feed_calendar(args, principal):
    today = _today()
    start = (today - timedelta(days=max(0, min(366, args.get("days_back", 30))))).isoformat()
    end = (today + timedelta(days=max(1, min(730, args.get("days_ahead", 365))))).isoformat()
    window = {"due_from": start, "due_to": end, "sort": "due", "limit": 2000}
    events = []
    for project in _projects(principal, args.get("project", "")):
        for fact in _query("fact.query", {**window, "type": "milestone", "status": "all"}, principal, project):
            if fact.get("status") == "archived":
                continue
            events.append({"uid": f"fact-{fact['id']}", "date": fact["due_date"], "project": project,
                           "kind": "里程碑", "ref": f"#{fact['id']}", "title": fact["title"],
                           "owner": fact.get("owner", ""), "body": fact.get("body", ""),
                           "done": fact.get("status") == "resolved"})
        for todo in _query("todo.query", {**window, "status": "all"}, principal, project):
            if todo.get("status") == "cancelled":
                continue
            events.append({"uid": f"todo-{todo['id']}", "date": todo["due_date"], "project": project,
                           "kind": "待办", "ref": f"T{todo['id']}", "title": todo["title"],
                           "owner": todo.get("owner", ""), "body": todo.get("body", ""),
                           "done": todo.get("status") == "done"})
    events.sort(key=lambda e: (e["date"], e["project"], e["uid"]))
    return {"name": principal.user.get("name", ""), "from": start, "to": end, "events": events}


def _ics_text(value: str) -> str:
    return (value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", ""))


def _fold(line: str) -> str:
    """RFC 5545：每行最多 75 个字节，续行以一个空格开头；按 UTF-8 字符边界切。"""
    out, current, size = [], "", 0
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > (75 if not out else 74):
            out.append(current)
            current, size = "", 0
        current += char
        size += width
    out.append(current)
    return "\r\n ".join(out)


def to_ics(feed: dict, *, stamp: datetime | None = None) -> str:
    stamp_text = (stamp or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    name = f"PM 助理 · {feed['name']}" if feed.get("name") else "PM 助理"
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//pm-assist//feed//ZH", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", f"X-WR-CALNAME:{_ics_text(name)}", "X-WR-TIMEZONE:Asia/Shanghai",
             "REFRESH-INTERVAL;VALUE=DURATION:PT1H", "X-PUBLISHED-TTL:PT1H"]
    for event in feed["events"]:
        try:
            day = date.fromisoformat(event["date"][:10])
        except ValueError:
            continue
        owner = f"（{event['owner']}）" if event.get("owner") else ""
        mark = "✓ " if event.get("done") else ""
        summary = f"{mark}[{event['project']}] {event['kind']} {event['ref']}：{event['title']}{owner}"
        lines += ["BEGIN:VEVENT", f"UID:{event['uid']}@pm-assist", f"DTSTAMP:{stamp_text}",
                  f"DTSTART;VALUE=DATE:{day:%Y%m%d}", f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}",
                  f"SUMMARY:{_ics_text(summary)}", "TRANSP:TRANSPARENT",
                  f"CATEGORIES:{_ics_text(event['kind'])},{_ics_text(event['project'])}"]
        if event.get("body"):
            lines.append(f"DESCRIPTION:{_ics_text(event['body'][:1000])}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


# ── 只读看板 ────────────────────────────────────────────────────

@op("feed.board", "只读看板：每个项目的逾期和快到期待办、近期里程碑、未关闭的高优先级风险、最近的决策。",
    {"project": _PROJECT, "soon_days": {"type": "integer", "description": "快到期看几天，默认 14"}},
    allow=_link_only)
def feed_board(args, principal):
    today = _today()
    soon = today + timedelta(days=max(1, min(90, args.get("soon_days", 14))))
    yesterday = (today - timedelta(days=1)).isoformat()
    projects = []
    for project in _projects(principal, args.get("project", "")):
        todos = _query("todo.query", {"status": "open", "due_to": soon.isoformat(), "sort": "due", "limit": 200},
                       principal, project)
        risks = _query("fact.query", {"dimension": "risk", "status": "active", "sort": "priority", "limit": 50},
                       principal, project)
        projects.append({
            "project": project,
            "overdue": [t for t in todos if t["due_date"] <= yesterday],
            "due_soon": [t for t in todos if t["due_date"] > yesterday],
            "milestones": _query("fact.query", {"type": "milestone", "status": "active",
                                                "due_from": today.isoformat(),
                                                "due_to": (today + timedelta(days=60)).isoformat(),
                                                "sort": "due", "limit": 20}, principal, project),
            "risks": [r for r in risks if r.get("priority") == "high"][:10],
            "decisions": _query("fact.query", {"type": "decision", "status": "all", "sort": "updated",
                                               "updated_from": (today - timedelta(days=14)).isoformat(),
                                               "limit": 10}, principal, project),
        })
    return {"name": principal.user.get("name", ""), "today": today.isoformat(), "soon": soon.isoformat(),
            "viewer": principal.viewer(), "projects": projects}


_PRIORITY = {"high": "高", "medium": "中", "low": "低"}
_SECTIONS = (("overdue", "逾期待办"), ("due_soon", "快到期的待办"), ("milestones", "近期里程碑"),
             ("risks", "未关闭的高优先级风险"), ("decisions", "最近两周的决策"))
_STYLE = """
body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;padding:16px;background:#f6f7f9;color:#1f2328}
h1{font-size:20px;margin:0 0 4px}.sub{color:#656d76;font-size:13px;margin-bottom:16px}
.grid{display:grid;gap:16px;grid-template-columns:repeat(auto-fill,minmax(340px,1fr))}
.card{background:#fff;border:1px solid #d0d7de;border-radius:8px;padding:12px 16px}
h2{font-size:17px;margin:0 0 8px}h3{font-size:13px;color:#656d76;margin:12px 0 4px}
ul{margin:0;padding-left:18px}li{margin:3px 0;font-size:14px}.meta{color:#656d76;font-size:12px}
.overdue h3{color:#cf222e}.empty{color:#8c959f;font-size:13px}
@media (prefers-color-scheme:dark){body{background:#0d1117;color:#e6edf3}.card{background:#161b22;border-color:#30363d}}
"""


def _line(kind: str, row: dict) -> str:
    ref = f"T{row['id']}" if kind in ("overdue", "due_soon") else f"#{row['id']}"
    priority = _PRIORITY.get(row.get("priority", ""), row.get("priority", "")) if kind == "risks" else ""
    meta = [m for m in (row.get("due_date") if kind != "decisions" else (row.get("updated_at") or "")[:10],
                        row.get("owner"), priority) if m]
    tail = f' <span class="meta">{html.escape(" · ".join(meta))}</span>' if meta else ""
    return f"<li>{html.escape(ref)} {html.escape(row['title'])}{tail}</li>"


def to_html(board: dict) -> str:
    cards = []
    for entry in board["projects"]:
        parts = [f"<h2>{html.escape(entry['project'])}</h2>"]
        for key, label in _SECTIONS:
            rows = entry[key]
            if board["viewer"] != "pm" and key != "milestones":
                continue
            body = "".join(_line(key, row) for row in rows) if rows else '<li class="empty">没有</li>'
            parts.append(f'<div class="{key}"><h3>{label}（{len(rows)}）</h3><ul>{body}</ul></div>')
        cards.append(f'<section class="card">{"".join(parts)}</section>')
    if not cards:
        cards.append('<section class="card"><p class="empty">你还没有负责或加入的项目。</p></section>')
    title = f"PM 助理看板 · {board['name']}" if board.get("name") else "PM 助理看板"
    return ("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<meta name=\"referrer\" content=\"no-referrer\"><meta name=\"robots\" content=\"noindex,nofollow\">"
            "<meta http-equiv=\"refresh\" content=\"300\">"
            f"<title>{html.escape(title)}</title><style>{_STYLE}</style></head><body>"
            f"<h1>{html.escape(title)}</h1><div class=\"sub\">{html.escape(board['today'])} · 每 5 分钟刷新 · 只读"
            f"</div><div class=\"grid\">{''.join(cards)}</div></body></html>")


# ── HTTP ────────────────────────────────────────────────────────

router = APIRouter()


def _principal(request: Request, scope: user_keys.Scope) -> Principal:
    credential = user_keys.from_request(request, scope.name)
    user = credential.user
    return Principal(user, "link", "p2p", access.private_project(user))


def _refused(exc: Exception, *, page: bool) -> Response:
    status = getattr(exc, "status_code", 401) if isinstance(exc, user_keys.KeyRefused) else 403
    message = str(exc) if isinstance(exc, user_keys.KeyRefused) else (getattr(exc, "message", "") or str(exc))
    if page:
        body = (f"<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\"><title>无法打开</title></head>"
                f"<body><p>{html.escape(message)}</p></body></html>")
        return HTMLResponse(body, status_code=status, headers=_LINK_HEADERS)
    return PlainTextResponse(message, status_code=status, headers=_LINK_HEADERS)


def _int(request: Request, name: str) -> dict:
    value = request.query_params.get(name, "")
    return {name: int(value)} if value.isdigit() else {}


@router.get("/feed/calendar.ics")
async def calendar_feed(request: Request):
    try:
        principal = await anyio.to_thread.run_sync(_principal, request, CALENDAR)
        args = {"project": request.query_params.get("project", ""), **_int(request, "days_back"),
                **_int(request, "days_ahead")}
        feed = await anyio.to_thread.run_sync(ops.call, "feed.calendar", args, principal)
    except (user_keys.KeyRefused, OpError) as exc:
        return _refused(exc, page=False)
    return Response(to_ics(feed), media_type="text/calendar; charset=utf-8",
                    headers={**_LINK_HEADERS, "Content-Disposition": 'inline; filename="pm-assist.ics"'})


@router.get("/feed/board")
async def board_page(request: Request):
    try:
        principal = await anyio.to_thread.run_sync(_principal, request, BOARD)
        args = {"project": request.query_params.get("project", ""), **_int(request, "soon_days")}
        board = await anyio.to_thread.run_sync(ops.call, "feed.board", args, principal)
    except (user_keys.KeyRefused, OpError) as exc:
        return _refused(exc, page=True)
    return HTMLResponse(to_html(board), headers={
        **_LINK_HEADERS, "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})
