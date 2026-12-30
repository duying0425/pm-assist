"""后台运行记录：无感支持替项目在后台做了什么，和几个看效果的数。

PM 面前只有一条消息，后台做的事都要查得到（后台「日志」页，只给管理员）。这里只读现成的记录拼成一张时间表，不另外记账：
读资料（absorb_runs）、每周整理（project_reports）、定时消息和当场问（briefings）、自动记上的进展（candidates，
记在 system: 名下）、系统自己归好的会议。对话里问「你最近替我改了什么」用 ``changes``，同一批记录，本人能撤回。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from statistics import median

import access
import briefing
import candidates
import db
import quiet
import routing

DAYS = 14
MAX_DAYS = 60
_STAMP = "%Y-%m-%d %H:%M:%S"
_RUN = {"done": "ok", "ok": "ok", "failed": "failed", "running": "running", "queued": "waiting", "pending": "waiting",
        "later": "waiting"}


def _beijing(stamp: str | None) -> str:
    """UTC 的时间列换成北京时间，到分钟。"""
    return "" if not stamp else datetime.strptime(stamp[:19], _STAMP).replace(tzinfo=timezone.utc).astimezone(
        db.SHANGHAI).strftime("%Y-%m-%d %H:%M")


def _entry(at: str, what: str, result: str, status: str = "ok") -> dict:
    return {"at": at, "what": what, "result": result, "status": status}


def _people(rows: list[dict]) -> dict[str, str]:
    return {open_id: (db.get_user(open_id) or {}).get("name") or "未知" for open_id in {row["open_id"] for row in rows}}


def timeline(project: str, rows: dict) -> list[dict]:
    """一条条发生的事，新的在前。"""
    found = []
    for run in rows["runs"]:
        read = f"读了 {run['files_done']} 份、{run['chars']} 字，调用 {run['calls']} 次，读出 {run['proposed']} 件"
        found.append(_entry(_beijing(run["finished_at"] or run["started_at"] or run["created_at"]), "读资料",
                            f"{read}。{run['error']}".rstrip("。") if run["error"] else read, _RUN.get(run["status"], run["status"])))
    for row in rows["reports"]:
        found.append(_entry(row["created_at"][:16], "每周整理", row["error"] or row["summary"][:200] or "整理完了",
                            _RUN.get(row["status"], row["status"])))
    names = _people(rows["briefings"])
    for row in rows["briefings"]:
        items = [entry for entry in row["items"] if entry["kind"] != briefing.SAYS and briefing._project_of(entry) in (project, "")]
        if not items:
            continue
        kind = ("当场问" if row["slot"].startswith(briefing.NOW) else "看完资料问" if row["slot"].startswith(briefing.LOOK) else
                "定时消息")
        found.append(_entry(row["created_at"][:16], kind, f"发给 {names[row['open_id']]}，{len(items)} 件"))
    for row in rows["automatic"]:
        found.append(_entry(_beijing(row["reviewed_at"]), "自动记上", briefing.change_line(row)))
    for row in rows["meetings"]:
        found.append(_entry(row["created_at"][:16], "会议归项目", f"《{row['title'] or '未命名会议'}》归到 {project}"))
    return sorted(found, key=lambda item: item["at"], reverse=True)


def figures(project: str, rows: dict, days: int) -> list[dict]:
    """看效果的几个数：找 PM 几次、问了几件、问能不能关时问对多少、多久问到、消息里有没有内部说法。"""
    staff = {user["open_id"] for user in access.project_staff(project)}
    sent = [row for row in rows["outbox"] if row["open_id"] in staff]
    workdays = max(1, sum((datetime.now(db.SHANGHAI) - timedelta(days=back)).weekday() < 5 for back in range(days)))
    asked = sum(entry["kind"] != briefing.SAYS and briefing._project_of(entry) in (project, "")
                for row in rows["briefings"] for entry in row["items"])
    right = sum(row["status"] == "approved" for row in rows["closings"])
    wrong = sum(row["status"] == "ignored" for row in rows["closings"])
    waits = [(datetime.strptime(_beijing(row["pushed_at"]), "%Y-%m-%d %H:%M")
              - datetime.strptime(row["seen"][:16], "%Y-%m-%d %H:%M")).total_seconds() / 3600
             for row in rows["closings"] if row["pushed_at"] and row["seen"] and len(row["seen"]) >= 16]
    leaked = sum(row["kind"] == "briefing" and not quiet.plain(row["preview"]) for row in sent)
    return [
        {"label": "主动发给 PM 的消息", "value": f"{len(sent)} 条", "note": f"平均每个工作日 {len(sent) / workdays:.1f} 条"},
        {"label": "问了几件", "value": f"{asked} 件", "note": f"平均每个工作日 {asked / workdays:.1f} 件"},
        {"label": "问能不能关，问对的", "value": f"{round(100 * right / (right + wrong))}%" if right + wrong else "还没有",
         "note": f"关掉 {right}，还没完 {wrong}，没回答 {len(rows['closings']) - right - wrong}；目标 80% 以上"},
        {"label": "看到依据到问出来", "value": f"{median(waits):.1f} 小时" if waits else "还没有",
         "note": f"{len(waits)} 件的中位数，夜里看到的等到早上 8 点"},
        {"label": "消息里出现内部说法", "value": f"{leaked} 条", "note": "应该是 0"},
    ]


def overview(project: str, days: int = DAYS) -> dict:
    days = max(1, min(MAX_DAYS, days))
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    rows = db.activity_rows(project, since_utc=since.strftime(_STAMP),
                            since_local=since.astimezone(db.SHANGHAI).strftime(_STAMP), routed_by=sorted(routing.CORRECTABLE))
    rows["closings"] = [row for row in rows["closings"] if candidates.closing(row["payload"])]
    state = rows["track"]
    watch = (f"上次对照工作区 {state['checked_at'][:16]}，{state['files']} 个文件，用了 {state['seconds']:.1f} 秒；"
             f"当天请模型判断 {state['calls']} 次" if state else "还没有对照过工作区")
    return {"project": project, "enabled": quiet.enabled(project), "days": days, "watch": watch,
            "figures": figures(project, rows, days), "entries": timeline(project, rows)[:300]}


def changes(user: dict, projects: list[str], days: int) -> list[dict]:
    """这几天在这些项目里改过的（candidates 里已经写进去的），新的在前；自动记上的排在本人说的、点的前面。"""
    since = (datetime.now(timezone.utc) - timedelta(days=max(1, min(MAX_DAYS, days)))).strftime(_STAMP)
    rows = db.list_candidates(projects=projects, status="approved", reviewed_since=since) if projects else []
    rows = [row for row in rows if access.can_review(user, row["project"], row["target_type"], row["payload"])]
    return sorted(rows, key=lambda row: (row["reviewer"].startswith("system:"), row["reviewed_at"]), reverse=True)
