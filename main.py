from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from collections.abc import Callable
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse

import access
import agent
import ai_client
import absorb
import adoption
import agent_work
import bootstrap
import candidates
import commands
import db
import feishu
import handover
import intake
import ledger
import onboarding
import people
import project_profile
import projects
import routing
import sources
import trial
import trust
import workspace
from intake_handlers import meetings
from web_admin import router as admin_router
from config import (
    ADMIN_OPEN_IDS,
    FEISHU_APP_ID,
    FEISHU_APP_SECRET,
    FEISHU_VERIFICATION_TOKEN,
    NOTIFY_SERVICE_STATUS,
)

_ROLE_ZH = {"super_admin": "管理员", "pm": "项目经理PM", "member": "项目成员", "pending": "待审批"}

BOT_OPEN_ID: str = ""

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

_VERSION = (Path(__file__).parent / "VERSION").read_text().strip()

_TYPE_LABELS = {
    "risk": "风险", "issue": "问题", "blocker": "阻塞", "dependency": "依赖",
    "milestone": "里程碑", "decision": "决策", "team": "人员",
    "client": "客户", "org": "组织", "process": "流程", "knowledge": "知识",
}
_DIM_LABELS = {
    "risk": "风险维度", "schedule": "进度维度", "decision": "决策维度",
    "resource": "资源维度", "stakeholder": "相关方维度", "scope": "范围维度", "system": "系统",
}
_PRIO_LABELS = {"high": "高", "medium": "中", "low": "低"}
_STATUS_LABELS = {"active": "open", "resolved": "resolved", "archived": "archived"}
_CONF_LABELS = {"universal": "铁律", "common": "通常", "assumed": "推测"}
_SCOPE_LABELS = {"dept": "部门", "project": "项目", "client": "客户", "global": "全局"}


_scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
_REVIEW_MODE_KEY = "nightly_review_mode"
_REVIEW_MODE_REPORT = "report_only"
_REVIEW_MODE_DIRECT = "direct_cleanup"
_REVIEW_MODE_ALIASES = {
    "report": _REVIEW_MODE_REPORT,
    "report_only": _REVIEW_MODE_REPORT,
    "only_report": _REVIEW_MODE_REPORT,
    "仅报告": _REVIEW_MODE_REPORT,
    "direct": _REVIEW_MODE_DIRECT,
    "direct_cleanup": _REVIEW_MODE_DIRECT,
    "cleanup": _REVIEW_MODE_DIRECT,
    "直接清洗": _REVIEW_MODE_DIRECT,
}


def _review_mode_label(mode: str) -> str:
    return "直接清洗" if mode == _REVIEW_MODE_DIRECT else "仅报告"


def _review_run_suffix(mode: str, merge_count: int, action_count: int) -> str:
    """构建洗盘完成提示的后缀，按模式区分是自动执行还是待确认。"""
    parts = []
    if merge_count:
        parts.append(f"{merge_count} 组合并建议")
    if action_count:
        parts.append(f"{action_count} 项清洗建议")
    if not parts:
        return ""
    joined = "、".join(parts)
    if mode == _REVIEW_MODE_DIRECT:
        return f" 已自动执行 {joined}。"
    return f" 另发现 {joined}，请在卡片中逐条确认。"


def _get_review_mode() -> str:
    return ai_client.REVIEW_MODE.get()


def _normalize_review_mode(value: str) -> str | None:
    return _REVIEW_MODE_ALIASES.get(value.strip().lower())


def _apply_review_commands(report: str, project: str = "") -> list[str]:
    """direct 模式：自动执行全部合并建议和清洗建议。"""
    results: list[str] = []

    for item in _extract_merge_candidates(report):
        keep_id = item.get("keep_id")
        merge_ids = item.get("merge_ids", [])
        if not keep_id or not merge_ids:
            continue
        try:
            _apply_merge_item(item)
            results.append(f"已合并 {', '.join(f'#{m}' for m in merge_ids)} → #{keep_id}")
        except Exception as e:
            results.append(f"合并失败 #{keep_id}：{e}")

    for item in _extract_action_candidates(report):
        kind   = item.get("kind", "")
        action = item.get("action", "")
        fid    = item.get("id")
        title  = item.get("title", f"#{fid}")
        if kind == "new_todo" and action == "add":
            try:
                db.add_todo(
                    item.get("title", ""),
                    body=item.get("body", ""),
                    priority=item.get("priority", "") or "medium",
                    owner=item.get("owner", ""),
                    due_date=item.get("due_date", ""),
                    source="ai",
                    project=project,
                )
                results.append(f"已新增待办：{title}")
            except Exception as e:
                results.append(f"新增待办失败：{e}")
            continue
        if not fid:
            continue
        if kind == "fact" and action == "archive":
            fact = db.get_fact(fid)
            if not fact:
                results.append(f"跳过：找不到 fact #{fid}")
                continue
            db.update_fact(fid, status="archived")
            results.append(f"已归档 #{fid}：{title}")
        elif kind == "risk" and action == "close":
            fact = db.get_fact(fid)
            if not fact:
                results.append(f"跳过：找不到 risk #{fid}")
                continue
            db.update_fact(fid, status="resolved")
            results.append(f"已关闭风险 #{fid}：{title}")
        elif kind == "todo" and action in ("done", "cancel"):
            todo = db.get_todo(fid)
            if not todo:
                results.append(f"跳过：找不到 todo #{fid}")
                continue
            new_status = "done" if action == "done" else "cancelled"
            db.update_todo(fid, status=new_status)
            results.append(f"已{action} todo #{fid}：{title}")

    if not results:
        results.append("未发现可自动执行的动作。")
    return results


def _extract_merge_candidates(report: str) -> list[dict]:
    start_marker = "===MERGE_CANDIDATES_JSON==="
    end_marker = "===END_MERGE_CANDIDATES_JSON==="
    start = report.find(start_marker)
    end = report.find(end_marker)
    if start < 0 or end < 0 or end <= start:
        return []
    raw = report[start + len(start_marker):end].strip()
    try:
        payload = json.loads(raw)
    except Exception:
        log.warning("failed to parse merge candidates JSON")
        return []

    candidates = []
    for item in payload.get("merge_candidates", []):
        try:
            keep_id = int(item.get("keep_id"))
            merge_ids = [int(mid) for mid in item.get("merge_ids", []) if int(mid) != keep_id]
        except Exception:
            continue
        if not merge_ids:
            continue
        keep_fact = db.get_fact(keep_id)
        if not keep_fact:
            continue
        valid_merge_ids = [mid for mid in merge_ids if db.get_fact(mid)]
        if not valid_merge_ids:
            continue
        candidates.append({
            "keep_id": keep_id,
            "merge_ids": valid_merge_ids,
            "reason": str(item.get("reason", ""))[:300],
            "append_text": str(item.get("append_text", ""))[:1000],
        })
    return candidates[:10]


def _extract_json_section(report: str, start_marker: str, end_marker: str) -> dict:
    start = report.find(start_marker)
    end = report.find(end_marker)
    if start < 0 or end < 0 or end <= start:
        return {}
    raw = report[start + len(start_marker):end].strip()
    try:
        return json.loads(raw)
    except Exception:
        log.warning("failed to parse JSON section %s", start_marker)
        return {}


def _extract_action_candidates(report: str) -> list[dict]:
    payload = _extract_json_section(
        report,
        "===ACTION_CANDIDATES_JSON===",
        "===END_ACTION_CANDIDATES_JSON===",
    )
    candidates = []
    for item in payload.get("action_candidates", []):
        kind = str(item.get("kind", "")).lower()
        action = str(item.get("action", "")).lower()

        if kind == "new_todo" and action == "add":
            title = str(item.get("title", "")).strip()
            if not title:
                continue
            candidates.append({
                "kind": "new_todo",
                "id": None,
                "action": "add",
                "title": title[:80],
                "body": str(item.get("body", "")),
                "priority": str(item.get("priority", "medium")),
                "owner": str(item.get("owner", "")),
                "due_date": str(item.get("due_date", "")),
                "reason": str(item.get("reason", ""))[:300],
                "type_label": "",
            })
            continue

        try:
            item_id = int(item.get("id"))
        except Exception:
            continue
        if (kind, action) not in {
            ("risk", "close"),
            ("fact", "archive"),
            ("todo", "done"),
            ("todo", "cancel"),
        }:
            continue

        title = ""
        type_label = ""
        if kind in ("risk", "fact"):
            fact = db.get_fact(item_id)
            if not fact:
                continue
            if kind == "risk" and fact.get("dimension") != "risk":
                continue
            title = fact.get("title", "")
            type_label = _TYPE_LABELS.get(fact.get("type", ""), fact.get("type", ""))
        else:
            todo = db.get_todo(item_id)
            if not todo:
                continue
            title = todo.get("title", "")
            type_label = "待办"

        candidates.append({
            "kind": kind,
            "id": item_id,
            "action": action,
            "title": title[:80],
            "reason": str(item.get("reason", ""))[:300],
            "type_label": type_label,
        })
    return candidates[:10]


def _extract_clarify(text: str) -> dict | None:
    """从 AI 回复中解析 ===CLARIFY=== 块，返回 {q, opts} 或 None。"""
    start = text.find("===CLARIFY===")
    end   = text.find("===END_CLARIFY===")
    if start < 0 or end < 0 or end <= start:
        return None
    raw = text[start + len("===CLARIFY==="):end].strip()
    try:
        return json.loads(raw)
    except Exception:
        log.warning("failed to parse CLARIFY JSON: %r", raw[:200])
        return None


def _strip_clarify(text: str) -> str:
    """从 AI 回复中剔除 ===CLARIFY=== 块。"""
    start = text.find("===CLARIFY===")
    end   = text.find("===END_CLARIFY===")
    if start >= 0 and end > start:
        text = (text[:start] + text[end + len("===END_CLARIFY==="):]).strip()
    return text


# Only first-person claims that the assistant itself wrote something; quoted material ("会议已确认") is not a claim.
_EXECUTION_CLAIM_RE = re.compile(
    r"((我|已经?)(为你|帮你)?(记录|保存|写入|录入|存档|收录)(好|了|下来)|已(为你|帮你)(记录|保存|更新|写入|添加)"
    r"|已(写入|录入|存入)(台账|系统|数据库)|我会记住|已稳定记录|系统中已|已在系统)")


def _sanitize_ai_execution_claims(text: str, will_send_card: bool = False) -> str:
    """Prevent AI from claiming DB changes were already executed in chat mode."""
    has_claim = bool(_EXECUTION_CLAIM_RE.search(text))
    has_command = any(
        line.strip().startswith(("/todo", "/risk", "/admin"))
        for line in text.splitlines()
    )
    if not has_claim or has_command:
        return text
    if will_send_card:
        return (
            "**提示：** 下面提到的内容还没入库，已作为待审建议发卡片，点「入库」后才会写进台账。\n\n"
            + text
        )
    return (
        "**提示：** AI 提及了可记录的信息，但本次没有生成待审建议，台账未改动。如需保存，请用 `/note`、`/risk add` 或 `/todo` 命令手动记录。\n\n"
        + text
    )


def _strip_merge_candidates_json(report: str) -> str:
    # 剥除机器可读 JSON 块
    for start_marker, end_marker in (
        ("===MERGE_CANDIDATES_JSON===", "===END_MERGE_CANDIDATES_JSON==="),
        ("===ACTION_CANDIDATES_JSON===", "===END_ACTION_CANDIDATES_JSON==="),
    ):
        start = report.find(start_marker)
        end = report.find(end_marker)
        if start >= 0 and end > start:
            report = (report[:start] + report[end + len(end_marker):]).strip()
    # 剥除"机器可读"章节标题行（避免空标题残留）
    report = re.sub(r"##\s+[一-十\d]+、?机器可读[^\n]*\n?", "", report)
    return report.strip()


async def _build_and_save_review(mode: str | None = None, project: str = "") -> str | None:
    facts_text = db.get_all_facts_for_review(project)
    if not facts_text:
        log.info("nightly review: no active facts for project=%s", project)
        return None

    effective_mode = mode or _get_review_mode()
    report = await ai_client.nightly_review(facts_text)
    if effective_mode == _REVIEW_MODE_DIRECT:
        results = _apply_review_commands(report, project)
        report = (
            f"{report}\n\n"
            f"=== 直接清洗执行结果 ===\n"
            + "\n".join(f"- {r}" for r in results)
        )
    db.save_nightly_review(_strip_merge_candidates_json(report), project)
    log.info("nightly review saved to DB project=%s mode=%s", project, effective_mode)
    return report


def _get_project_pm_ids(project: str) -> set[str]:
    """Active PMs of a project, including PMs for whom it is an additional project."""
    return {user["open_id"] for user in access.project_staff(project) if user["role"] == "pm" and user["open_id"]}


def _lead_ids(project: str) -> set[str]:
    """早报的收件人：负责这个项目的人，即它的 PM 和自己加入了它的管理员。只因为是管理员的不算。"""
    return {user["open_id"] for user in access.project_staff(project) if user["open_id"]}


def _pm_ids_by_project(projects: list[dict]) -> dict[str, set[str]]:
    return {p["name"]: ids for p in projects if (ids := _get_project_pm_ids(p["name"]))}


async def _send_review_to_recipients(recipients: set[str], report: str):
    for uid in recipients:
        await feishu.send_reply_to_user(uid, report, FEISHU_APP_ID, FEISHU_APP_SECRET)
    log.info("review report sent to %d recipients", len(recipients))


def _collect_review_suggestion_items(report: str, project: str = "") -> list[dict]:
    """将洗盘报告中的合并/清洗候选转为 AI 建议卡片 item 格式。"""
    items: list[dict] = []
    for c in _extract_merge_candidates(report):
        merge_ids = c.get("merge_ids", [])
        items.append({
            "kind":        "merge_fact",
            "keep_id":     c.get("keep_id"),
            "merge_ids":   merge_ids,
            "reason":      c.get("reason", ""),
            "append_text": c.get("append_text", ""),
            "title":       f"合并到 #{c.get('keep_id')}",
            "project":     project,
        })
    for c in _extract_action_candidates(report):
        items.append({
            "kind":     "review_action",
            "sub_kind": c.get("kind"),    # "risk" / "fact" / "todo" / "new_todo"
            "action":   c.get("action"),  # "close" / "archive" / "done" / "cancel" / "add"
            "id":       c.get("id"),
            "title":    c.get("title", ""),
            "body":     c.get("body", ""),
            "priority": c.get("priority", ""),
            "owner":    c.get("owner", ""),
            "due_date": c.get("due_date", ""),
            "reason":   c.get("reason", ""),
            "project":  project,
        })
    return items


async def _send_review_suggestions_card(chat_id: str, report: str, project: str = ""):
    """将洗盘的合并+清洗建议合并为一张 AI 建议确认卡片发送给单个用户/群聊。"""
    if not chat_id:
        return
    items = _collect_review_suggestion_items(report, project)
    if not items:
        return
    db.save_pending_commands(chat_id, items)
    card = feishu.build_ai_suggestions_card(items, chat_id)
    if chat_id.startswith("ou_"):
        await feishu.send_reply_to_user(chat_id, card, FEISHU_APP_ID, FEISHU_APP_SECRET)
    else:
        await feishu.send_reply(chat_id, card, FEISHU_APP_ID, FEISHU_APP_SECRET)
    log.info("sent %d review suggestion items to %s", len(items), chat_id)


async def _broadcast_suggestion_items(open_ids: set[str], items: list[dict]):
    """向多个用户各自发送建议确认卡片（每人一份 pending_commands）。"""
    if not items:
        return
    for uid in open_ids:
        if not uid:
            continue
        db.save_pending_commands(uid, items)
        card = feishu.build_ai_suggestions_card(items, uid)
        await feishu.send_reply_to_user(uid, card, FEISHU_APP_ID, FEISHU_APP_SECRET)
    log.info("broadcast %d suggestion items to %d users", len(items), len(open_ids))


async def _send_review_suggestion_cards(items_by_project: dict[str, list[dict]]):
    """One 洗盘建议 card per reviewer, limited to the projects they may review.

    The recipients and their projects come from access.review_projects: a PM gets their own
    projects' suggestions, an admin only the projects they joined (an admin without a bound
    project gets all active projects). A reviewer with several projects gets one card, as the
    pending list is kept per chat (pending_commands); every item carries its project, which the
    card shows when it mixes projects.
    """
    per_user: dict[str, list[dict]] = {}
    for user in db.list_users(status="active"):
        if not access.is_active_staff(user):
            continue
        projects = [p for p in access.review_projects(user) if p in items_by_project]
        items = [item for p in projects for item in items_by_project[p]]
        if items:
            per_user[user["open_id"]] = items
    for uid, items in per_user.items():
        await _broadcast_suggestion_items({uid}, items)


async def _morning_review_and_report():
    """每天09:00：按项目逐一洗盘，每个项目一张卡，发给负责该项目的人（_lead_ids）和 NOTIFY_OPEN_IDS。
    管理员不因为是管理员而收到。
    洗盘建议卡按 access.review_projects 只发本人可审的项目（PM 的项目 / 管理员加入的项目）。
    """
    from config import NOTIFY_OPEN_IDS
    try:
        effective_mode = _get_review_mode()

        leads = {proj["name"]: _lead_ids(proj["name"]) for proj in db.list_projects(active_only=True)}

        # 按项目逐一生成状态汇报 + 洗盘，并保存
        status_by_project: dict[str, str | None] = {}   # AI 状态汇报文本
        review_by_project: dict[str, str | None] = {}   # stripped 洗盘文本，供早报卡片使用
        full_reports: dict[str, str | None] = {}         # 含 JSON 候选，供建议卡片使用
        for proj in db.list_projects(active_only=True):
            name = proj["name"]
            full_report = await _build_and_save_review(effective_mode, name)
            full_reports[name] = full_report
            review_by_project[name] = _strip_merge_candidates_json(full_report) if full_report else None
            try:
                status_text = await ai_client.generate_project_status(name)
                db.save_morning_status(status_text, name)
            except Exception:
                log.exception("morning status generation failed for project %s", name)
                status_text = None
            status_by_project[name] = status_text

        today = datetime.now().strftime("%m月%d日")
        for name in status_by_project:
            recipients = NOTIFY_OPEN_IDS | leads.get(name, set())
            if not recipients:
                log.warning("morning report for project %s has no recipients", name)
                continue
            card = feishu.build_morning_report_card(
                name, status_by_project[name], review_by_project[name], today, extra=onboarding.report_section(name))
            for uid in recipients:
                await feishu.send_reply_to_user(uid, card, FEISHU_APP_ID, FEISHU_APP_SECRET)
            await adoption.deliver(name)      # 已有项目的接入卡随早报发，不另外打扰
        # 兜底：没有在用项目时，给 NOTIFY 发一张空卡
        if not status_by_project:
            for uid in NOTIFY_OPEN_IDS:
                await feishu.send_reply_to_user(uid, feishu.build_morning_report_card("", None, None, today),
                                                FEISHU_APP_ID, FEISHU_APP_SECRET)
        log.info("morning report sent: %d projects", len(status_by_project))

        if effective_mode != _REVIEW_MODE_DIRECT:
            # 建议卡片只发本人可审的项目（PM 的项目 / 管理员加入的项目），一人一张、项目混排时每条注明项目
            await _send_review_suggestion_cards({
                proj_name: _collect_review_suggestion_items(full_report, proj_name)
                for proj_name, full_report in full_reports.items() if full_report
            })
    except Exception:
        log.exception("morning review and report error")


def _do_db_backup():
    backup_dir = Path("backups")
    backup_dir.mkdir(exist_ok=True)
    today = datetime.now().strftime("%Y-%m-%d")
    dest = backup_dir / f"pm_assist_{today}.db"
    if dest.exists():
        return
    src = sqlite3.connect(db.DB_PATH)
    bak = sqlite3.connect(str(dest))
    src.backup(bak)
    bak.close()
    src.close()
    kept = sorted(backup_dir.glob("pm_assist_*.db"))
    for old in kept[:-7]:
        old.unlink()
    log.info("DB backup: %s", dest.name)


async def _backup_db():
    try:
        await asyncio.to_thread(db.prune_agent_continuations)
    except Exception:
        log.exception("agent continuation pruning error")
    try:
        await asyncio.to_thread(_do_db_backup)
    except Exception:
        log.exception("DB backup error")
    try:
        copied = await asyncio.to_thread(intake.backup_originals, Path("backups") / "intake")
        log.info("Intake originals backup: %d new file(s)", copied)
    except Exception:
        log.exception("intake originals backup error")
    try:
        await asyncio.to_thread(db.prune_agent_traces, agent.TRACE_DAYS.get())
    except Exception:
        log.exception("agent trace pruning error")


async def _scan_sources():
    """温故知新：每天登记各项目工作区里新增或改过的资料（2a，不调模型），再为有改动的项目准备吸收（2b）：
    默认生成确认卡，免打扰时段过后发给项目的 PM 和管理员，确认后才调模型（absorb_mode）。"""
    try:
        await asyncio.to_thread(sources.scan_all)
    except Exception:
        log.exception("source scan error")
    try:
        await asyncio.to_thread(absorb.plan_all)
        await absorb.push_requests()
    except Exception:
        log.exception("absorb planning error")


async def _send_card_to_user(open_id: str, card: dict):
    await feishu.send_reply_to_user(open_id, card, FEISHU_APP_ID, FEISHU_APP_SECRET)


async def _update_card(message_id: str, card: dict) -> bool:
    return await feishu.update_message_card(message_id, card, FEISHU_APP_ID, FEISHU_APP_SECRET)


async def _notify_job_result(chat_id: str, text: str):
    """Background task results are pushed to the private chat that started them (s11)."""
    await feishu.send_reply(chat_id, feishu.build_md_card(text, forward=False), FEISHU_APP_ID, FEISHU_APP_SECRET)


async def _run_due_schedules():
    """s12: a confirmed schedule becomes an ordinary agent turn, with the user's permissions at that moment."""
    try:
        due = await asyncio.to_thread(agent_work.claim_due_schedules)
    except Exception:
        log.exception("schedule claim failed")
        return
    for row in due:
        try:
            user = db.get_user(row["open_id"]) or {}
            if user.get("status") != "active" or user.get("role") not in ("pm", "super_admin"):
                with db.get_conn() as conn:
                    conn.execute("UPDATE agent_schedules SET status='cancelled' WHERE id=?", (row["id"],))
                continue
            # 交接转来的任务可能还不知道发到哪个会话：先提醒本人，TA 私聊过一句之后照常回答
            chat_id = row["chat_id"] or await asyncio.to_thread(db.private_chat, row["open_id"])
            if not chat_id:
                await feishu.send_reply_to_user(
                    row["open_id"], f"⏰ 定时任务 #{row['id']}（{row['project']}）到时间了：{row['prompt']}\n\n"
                    "要我现在查，把这句话直接发给我；以后到点我会直接给出结果。", FEISHU_APP_ID, FEISHU_APP_SECRET)
                continue
            # 按任务自己的项目执行；已经不在这个项目里时才用当前项目
            project = row["project"] if row["project"] in access.projects_of(user) else \
                _resolve_project(chat_id, user, "p2p")
            text = f"〔定时任务 #{row['id']}〕{row['prompt']}"
            question_id = db.add_message(chat_id, "user", text, project=project or "")
            await _agent_turn(chat_id, "p2p", user, project, text, question_id)
        except Exception:
            log.exception("schedule %s failed", row["id"])


async def _notify_service_status(message: str) -> None:
    try:
        users = await asyncio.to_thread(db.list_users, status="active")
        recipients = [user["open_id"] for user in users if user["open_id"]]
        if not recipients:
            return

        # 在并发发送前预取 token，避免缓存过期时重复申请。
        await feishu.get_tenant_token(FEISHU_APP_ID, FEISHU_APP_SECRET)
        slots = asyncio.Semaphore(8)

        async def send(open_id: str) -> None:
            async with slots:
                await feishu.send_text_to_user(open_id, message, FEISHU_APP_ID, FEISHU_APP_SECRET)

        results = await asyncio.gather(
            *(send(open_id) for open_id in recipients), return_exceptions=True
        )
        failures = [result for result in results if isinstance(result, BaseException)]
        if failures:
            log.warning(
                "Service status notice %s failed for %d of %d users: %s",
                message, len(failures), len(recipients), failures[0],
            )
        else:
            log.info("Service status notice %s sent to %d users", message, len(recipients))
    except Exception:
        log.exception("Could not send service status notice: %s", message)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global BOT_OPEN_ID
    db.init_db()
    log.info("DB initialized")
    BOT_OPEN_ID = await feishu.get_bot_open_id(FEISHU_APP_ID, FEISHU_APP_SECRET)
    log.info("Bot open_id fetched: %s", BOT_OPEN_ID)
    _scheduler.add_job(_morning_review_and_report, "cron", hour=9, minute=0, id="morning_report")
    _scheduler.add_job(_backup_db, "cron", hour=3, minute=0, id="db_backup")
    agent_work.NOTIFY = _notify_job_result
    _scheduler.add_job(agent_work.run_next, "interval", seconds=10, id="workspace_jobs",
                       max_instances=1, coalesce=True)
    _scheduler.add_job(_run_due_schedules, "interval", seconds=60, id="agent_schedules",
                       max_instances=1, coalesce=True)
    _scheduler.add_job(candidates.collect_and_push, "interval", minutes=10, id="candidates",
                       max_instances=1, coalesce=True)
    _scheduler.add_job(candidates.expire, "cron", hour=3, minute=10, id="candidates_expire")
    _scheduler.add_job(_scan_sources, "cron", hour=6, minute=30, id="source_scan")
    # 温故知新 2b：确认后的资料吸收逐个执行；确认卡在免打扰时段过后补发
    absorb.recover()
    absorb.NOTIFY, absorb.UPDATE = _send_card_to_user, _update_card
    _scheduler.add_job(absorb.run_next, "interval", seconds=20, id="absorb_runs", max_instances=1, coalesce=True)
    _scheduler.add_job(absorb.push_requests, "interval", minutes=10, id="absorb_requests",
                       max_instances=1, coalesce=True)
    # 冷启动 P5b：启动卡、每日问题、停滞提醒、新用户欢迎卡和周小结
    onboarding.NOTIFY = _send_card_to_user
    _scheduler.add_job(onboarding.push, "interval", minutes=2, id="onboarding_push",
                       max_instances=1, coalesce=True)
    # 冷启动 P5c：起草档案与基线建档逐步执行，重启后从断点接着做
    bootstrap.recover()
    bootstrap.NOTIFY = adoption.NOTIFY = _send_card_to_user
    _scheduler.add_job(bootstrap.run_next, "interval", seconds=20, id="bootstrap_runs", max_instances=1, coalesce=True)
    _scheduler.add_job(bootstrap.tick, "interval", minutes=5, id="bootstrap_tick", max_instances=1, coalesce=True)
    _scheduler.start()
    log.info("Scheduler started: morning_review@09:00, db_backup@03:00 (Asia/Shanghai)")
    startup_notice = None
    if NOTIFY_SERVICE_STATUS:
        startup_notice = asyncio.create_task(_notify_service_status("PM Assist 服务已上线。"))
    try:
        yield
    finally:
        _scheduler.shutdown()
        if startup_notice is not None:
            startup_notice.cancel()
            with suppress(asyncio.CancelledError):
                await startup_notice
            try:
                await asyncio.wait_for(_notify_service_status("PM Assist 服务已下线。"), timeout=15)
            except asyncio.TimeoutError:
                log.warning("Service shutdown notification timed out")


app = FastAPI(lifespan=lifespan)
app.include_router(admin_router)


# ── 统一收件 ──────────────────────────────────────────────

@app.post("/api/ingest")
async def api_ingest(request: Request, background_tasks: BackgroundTasks):
    length = request.headers.get("content-length", "")
    try:
        if length and int(length) > intake.MAX_BYTES:
            return JSONResponse(status_code=413, content={"detail": "资料超过 2 MB"})
    except ValueError:
        return JSONResponse(status_code=422, content={"detail": "Content-Length 格式无效"})

    try:
        credential = intake.authenticate(request.headers.get("authorization", ""))
    except intake.IntakeError as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})

    raw = await request.body()
    if len(raw) > intake.MAX_BYTES:
        return JSONResponse(status_code=413, content={"detail": "资料超过 2 MB"})
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    project = None
    json_dry_run = False
    try:
        if content_type == "text/markdown":
            markdown = raw.decode("utf-8-sig")
        elif content_type == "application/json":
            payload = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(payload, dict) or not isinstance(payload.get("markdown"), str):
                raise ValueError("JSON 请求体必须包含字符串字段 markdown")
            markdown = payload["markdown"]
            project_value = payload.get("project")
            if project_value is not None and not isinstance(project_value, str):
                raise ValueError("JSON 字段 project 必须是字符串或 null")
            dry_run_value = payload.get("dry_run", False)
            if not isinstance(dry_run_value, bool):
                raise ValueError("JSON 字段 dry_run 必须是 true 或 false")
            project = project_value.strip() or None if isinstance(project_value, str) else None
            json_dry_run = dry_run_value
        else:
            return JSONResponse(
                status_code=422,
                content={"detail": "只接受 text/markdown 或 application/json"},
            )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc)})
    query_dry_run = request.query_params.get("dry_run", "").strip().lower() in ("1", "true", "yes", "on")
    dry_run = query_dry_run or json_dry_run
    try:
        report = await asyncio.to_thread(
            intake.receive, markdown, channel=credential.channel,
            uploader=credential.uploader, project=project, dry_run=dry_run,
        )
    except intake.IntakeError as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})
    except Exception:
        log.exception("intake failed channel=%s bytes=%d", credential.channel, len(raw))
        return JSONResponse(status_code=500, content={"detail": "登记失败，请联系管理员查看服务日志"})
    if report.errors:
        return JSONResponse(status_code=422, content=report.error_response())
    intake.log_received(report, credential.channel, len(raw))
    if not dry_run and report.status != "duplicate":
        background_tasks.add_task(intake.after_receive, report)
    return report.to_dict()


# ── Webhook 入口 ──────────────────────────────────────────

@app.post("/webhook/feishu")
async def feishu_webhook(request: Request, background_tasks: BackgroundTasks):
    body = await request.json()
    log.info("webhook raw keys=%s event_type=%s", list(body.keys()), body.get("header", {}).get("event_type", body.get("type", "?")))

    if body.get("type") == "url_verification":
        if body.get("token") != FEISHU_VERIFICATION_TOKEN:
            return JSONResponse(status_code=401, content={"error": "invalid token"})
        log.info("URL verification ok")
        return {"challenge": body["challenge"]}

    if "action" in body and "open_message_id" in body:
        if body.get("token") != FEISHU_VERIFICATION_TOKEN:
            return JSONResponse(status_code=401, content={"error": "invalid token"})
        response = await _dispatch_continuation(body, background_tasks)
        return response if response is not None else await _handle_card_callback(body)

    header = body.get("header", {})
    if header.get("token") != FEISHU_VERIFICATION_TOKEN:
        log.warning("invalid token")
        return JSONResponse(status_code=401, content={"error": "invalid token"})

    event_type = header.get("event_type", "")
    event_id = header.get("event_id", "")
    log.info("event_type=%s event_id=%s", event_type, event_id)

    if event_type == "card.action.trigger":
        response = await _dispatch_continuation(body.get("event", {}), background_tasks)
        if response is not None:
            return response  # The conditional claim also handles redeliveries of this event ID.

    # SQLite waits up to 5 s for a write lock; off the event loop, so one slow write does not stall
    # every other request and the scheduler (card callbacks must be answered within 3 s).
    if event_id and not await asyncio.to_thread(db.claim_event, event_id):
        return {"ok": True}

    if event_type == "im.message.receive_v1":
        background_tasks.add_task(handle_message, body.get("event", {}))
        return {"ok": True}

    if event_type == "card.action.trigger":
        return await _handle_card_trigger(body.get("event", {}))

    if event_type == "application.bot.menu_v6":
        background_tasks.add_task(_handle_bot_menu, body.get("event", {}))
        return {"ok": True}

    return {"ok": True}


# ── 卡片回调 ──────────────────────────────────────────────

CARD_ANSWER_SECONDS = 2.5  # Feishu shows an error when a card callback is not answered within 3 seconds
_late_card_updates: set[asyncio.Task] = set()


async def _answer_in_time(work: Callable[[], dict], message_id: str) -> dict:
    """Run a synchronous card handler (database writes) off the event loop and answer Feishu in time.

    When the handler is not done before the deadline (a write waiting for the database lock), Feishu
    gets a toast now and the result is put on the card in place once it is ready; the handler itself
    is not cancelled, so the change is still made exactly once.
    """
    task = asyncio.ensure_future(asyncio.to_thread(work))
    done, _ = await asyncio.wait({task}, timeout=CARD_ANSWER_SECONDS)
    if done:
        return task.result()

    async def update_when_done():
        try:
            result = await task
        except Exception:
            log.exception("late card handler failed message=%s", message_id)
            return
        card = (result.get("card") or {}).get("data")
        if card and not await feishu.update_message_card(message_id, card, FEISHU_APP_ID, FEISHU_APP_SECRET):
            log.warning("late card update failed message=%s", message_id)

    late = asyncio.create_task(update_when_done())
    _late_card_updates.add(late)
    late.add_done_callback(_late_card_updates.discard)
    log.warning("card handler over %.1fs, answering first message=%s", CARD_ANSWER_SECONDS, message_id)
    return {"toast": {"type": "info", "content": "正在处理，完成后卡片会自动更新"}}


# 按钮动作按前缀交给各模块：处理函数(按钮 value, 点击人, 消息编号, 表单内容)，同步执行，回 toast 和要换上的卡片。
_CARD_MODULES: dict[str, Callable[[dict, str, str, dict | None], dict]] = {
    "intake_assign": lambda value, actor, message_id, form: routing.handle_assign(value, actor),
    "candidate_": lambda value, actor, message_id, form: candidates.handle_card(value, actor),
    "absorb_": lambda value, actor, message_id, form: absorb.handle_card(value, actor, message_id),
    "onboarding_": lambda value, actor, message_id, form: onboarding.handle_card(value, actor, message_id),
    "bootstrap_": lambda value, actor, message_id, form: bootstrap.handle_card(value, form, actor),
    "adopt_": lambda value, actor, message_id, form: adoption.handle_card(value, form, actor),
    "handover_": lambda value, actor, message_id, form: handover.handle_card(value, actor),
    "trial_": lambda value, actor, message_id, form: trial.handle_card(value, actor),
    "trust_": lambda value, actor, message_id, form: trust.handle_card(value, actor),
}


def _module_card(action, value: dict, actor: str, message_id: str, form: dict | None):
    """动作属于哪个模块就返回它的处理过程（待 await），都不是时返回 None。"""
    handler = next((run for prefix, run in _CARD_MODULES.items() if str(action).startswith(prefix)), None)
    return handler and _answer_in_time(lambda: handler(value, actor, message_id, form), message_id)


async def _dispatch_continuation(payload: dict, background_tasks: BackgroundTasks) -> dict | None:
    value = payload.get("action", {}).get("value", {})
    action = value.get("action") if isinstance(value, dict) else None
    if not isinstance(action, str) or action not in feishu.CONTINUATION_ACTIONS:
        return None
    chat_id = payload.get("context", {}).get("open_chat_id") or payload.get("open_chat_id") or ""
    status, saved = await asyncio.to_thread(agent.decide_continuation, str(value.get("continuation_id", "")),
                                            feishu.card_operator(payload), chat_id, resume=action == "agent_continue")
    if saved:
        background_tasks.add_task(_resume_agent_turn, saved)
    return feishu.continuation_response(status)


def _save_fact_item(item: dict):
    """统一保存逻辑：新增或追加更新到已有条目。"""
    action = item.get("action", "new")
    project = item.get("project", "默认")
    if action == "update" and item.get("fact_id"):
        db.append_to_fact(item["fact_id"], item["content"])
    else:
        label = _TYPE_LABELS.get(item["type"], item["type"])
        db.add_fact(
            item["type"],
            f"[{label}] {item['content'][:20]}",
            item["content"],
            source="ai",
            project=project,
        )


_ADMIN_CARD_ACTIONS = {"approve_user", "reject_user", "approve_project", "reject_project"}
_LEDGER_CARD_ACTIONS = {
    "merge_one", "merge_all", "skip_merges", "review_action_one", "review_action_all", "skip_review_actions",
    "suggestion_save_one", "suggestion_skip_one", "suggestion_save_all", "suggestion_skip_all", "clarify_option",
}


def _card_refusal(action: str, chat_id: str, actor_open_id: str) -> dict | None:
    """Who may press the older card buttons. Returns a toast-only refusal, or None to proceed.

    Approvals need an active admin. Buttons that write or clear ledger items need an active PM or
    admin, and on a card in a group bound to a project, someone who may use that project.
    Read-only detail views stay open to whoever received the card.
    """
    actor = db.get_user(actor_open_id) if actor_open_id else None
    refusal = ""
    if action in _ADMIN_CARD_ACTIONS and not access.is_active_admin(actor):
        refusal = "无权限：只有管理员可以审批"
    elif action in _LEDGER_CARD_ACTIONS:
        bound = db.get_chat_binding(chat_id) if chat_id else None
        if not access.is_active_staff(actor):
            refusal = "无权限：只有项目经理或管理员可以操作"
        elif bound and not access.can_use_project(actor, bound):
            refusal = f"无权限：你不能操作项目「{bound}」的台账"
    return {"toast": {"type": "error", "content": refusal}} if refusal else None


async def _handle_card_callback(body: dict) -> dict:
    value = body.get("action", {}).get("value", {})
    action = value.get("action")
    chat_id = value.get("chat_id", "")
    log.info("card callback action=%s chat_id=%s", action, chat_id)

    actor = feishu.card_operator(body)
    answer = _module_card(action, value, actor, body.get("open_message_id", ""), body.get("action", {}).get("form_value"))
    if answer:
        return await answer
    refusal = _card_refusal(action, chat_id, actor)
    if refusal:
        return refusal

    # ── 合并确认卡片 ──
    if action == "merge_one":
        return _card_merge_one(value, chat_id)
    if action == "merge_all":
        return _card_merge_all(value, chat_id)
    if action == "skip_merges":
        db.clear_pending_merges(chat_id)
        return feishu.card_merge_skipped_response()

    # ── 风险/待办处理确认卡片 ──
    if action == "review_action_one":
        return _card_review_action_one(value, chat_id)
    if action == "review_action_all":
        return _card_review_action_all(value, chat_id)
    if action == "skip_review_actions":
        db.clear_pending_actions(chat_id)
        return feishu.card_action_skipped_response()

    # ── AI 建议确认卡片 ──
    if action == "suggestion_save_one":
        return _card_suggestion_save_one(value, chat_id, actor)
    if action == "suggestion_skip_one":
        return _card_suggestion_skip_one(value, chat_id)
    if action == "suggestion_save_all":
        return _card_suggestion_save_all(value, chat_id, actor)
    if action == "suggestion_skip_all":
        return _card_suggestion_skip_all(value, chat_id)
    if action == "suggestion_view_detail":
        index = int(value.get("index", -1))
        items = db.get_pending_commands(chat_id)
        if index < 0 or index >= len(items):
            return feishu.card_skipped_response()
        return {
            "toast": {"type": "info", "content": "已打开详情"},
            "card": {"type": "raw", "data": feishu.build_suggestion_detail_card(items[index], chat_id, index)},
        }
    if action == "suggestion_back_to_list":
        return {
            "toast": {"type": "info", "content": "已返回建议清单"},
            "card": _card_suggestions_update(chat_id),
        }

    return feishu.card_skipped_response()


def _save_todo_item(t: dict):
    db.add_todo(
        t["title"],
        body=t.get("body", ""),
        priority=t.get("priority", "medium"),
        owner=t.get("owner", ""),
        due_date=t.get("due_date", ""),
        project=t.get("project", "默认"),
        source_fact_id=t.get("source_fact_id"),
        plan_id=t.get("plan_id"),
        source="ai",
    )



def _apply_merge_item(item: dict):
    keep_id = int(item["keep_id"])
    merge_ids = [int(mid) for mid in item.get("merge_ids", [])]
    append_text = item.get("append_text", "").strip()
    reason = item.get("reason", "").strip()
    source = ", ".join(f"#{mid}" for mid in merge_ids)
    addition_parts = [f"合并自 {source}"]
    if reason:
        addition_parts.append(f"原因：{reason}")
    if append_text:
        addition_parts.append(f"补充：{append_text}")
    db.append_to_fact(keep_id, "；".join(addition_parts))
    for mid in merge_ids:
        if mid != keep_id:
            db.update_fact(mid, status="archived")


def _card_merge_one(value: dict, chat_id: str) -> dict:
    index = int(value.get("index", -1))
    saved_count = int(value.get("saved_count", 0))
    saved, remaining = db.pop_pending_merge(chat_id, index)
    if saved:
        _apply_merge_item(saved)
        saved_count += 1
        if remaining:
            return feishu.card_merge_one_saved_response(saved, remaining, chat_id, saved_count)
        return feishu.card_merge_saved_response(saved_count)
    return feishu.card_merge_skipped_response()


def _card_merge_all(value: dict, chat_id: str) -> dict:
    prev_saved = int(value.get("saved_count", 0))
    pending = db.get_pending_merges(chat_id)
    if pending:
        for item in pending:
            _apply_merge_item(item)
        db.clear_pending_merges(chat_id)
        return feishu.card_merge_saved_response(prev_saved + len(pending))
    db.clear_pending_merges(chat_id)
    return feishu.card_merge_skipped_response()


def _apply_review_action(item: dict):
    kind = item.get("kind")
    action = item.get("action")
    if kind == "new_todo" and action == "add":
        db.add_todo(
            item.get("title", ""),
            body=item.get("body", ""),
            priority=item.get("priority", "") or "medium",
            owner=item.get("owner", ""),
            due_date=item.get("due_date", ""),
            source="ai",
            project=item.get("project", ""),
        )
        return
    item_id = int(item["id"])
    if kind == "risk" and action == "close":
        db.update_risk(item_id, status="closed")
    elif kind == "fact" and action == "archive":
        db.update_fact(item_id, status="archived")
    elif kind == "todo" and action == "done":
        db.update_todo(item_id, status="done")
    elif kind == "todo" and action == "cancel":
        db.update_todo(item_id, status="cancelled")
    else:
        raise ValueError(f"unsupported review action: {kind}.{action}")


def _card_review_action_one(value: dict, chat_id: str) -> dict:
    index = int(value.get("index", -1))
    saved_count = int(value.get("saved_count", 0))
    saved, remaining = db.pop_pending_action(chat_id, index)
    if saved:
        _apply_review_action(saved)
        saved_count += 1
        if remaining:
            return feishu.card_action_one_saved_response(saved, remaining, chat_id, saved_count)
        return feishu.card_action_saved_response(saved_count)
    return feishu.card_action_skipped_response()


def _card_review_action_all(value: dict, chat_id: str) -> dict:
    prev_saved = int(value.get("saved_count", 0))
    pending = db.get_pending_actions(chat_id)
    if pending:
        for item in pending:
            _apply_review_action(item)
        db.clear_pending_actions(chat_id)
        return feishu.card_action_saved_response(prev_saved + len(pending))
    db.clear_pending_actions(chat_id)
    return feishu.card_action_skipped_response()


def _extract_command_candidates(text: str, sender_open_id: str,
                                project: str | None) -> list[dict]:
    # Legacy command extraction — kept for potential future use but no longer called in main flow.
    return []
    candidates: list[dict] = []
    seen: set[str] = set()
    user_role = (db.get_user(sender_open_id) or {}).get("role", "")
    allowed = (
        re.compile(r"^/admin\s+fact\s+update\s+\d+\s+(status|owner|priority|due_date|title|body)\s+.+$", re.I),
        re.compile(r"^/admin\s+fact\s+archive\s+\d+\s*$", re.I),
        re.compile(r"^/admin\s+fact\s+add\s+(risk|issue|milestone|decision|team|client|knowledge|process|org)\s+.+$", re.I),
        re.compile(r"^/risk\s+add\s+(risk|issue|blocker|dependency)\s+(high|medium|low)\s+.+$", re.I),
        re.compile(r"^/risk\s+owner\s+\d+\s+.+$", re.I),
        re.compile(r"^/risk\s+(close|reopen)\s+\d+\s*$", re.I),
        re.compile(r"^/todo\s+update\s+\d+\s+(title|body|priority|owner|due_date)\s+.+$", re.I),
        re.compile(r"^/todo\s+(done|cancel)\s+\d+\s*$", re.I),
        re.compile(r"^/todo\s+(?!list\b|show\b|help\b).+", re.I),
    )
    def describe_command(cmd: str) -> str:
        m = re.match(r"^/risk\s+owner\s+(\d+)\s+(.+)$", cmd, re.I)
        if m:
            rid = int(m.group(1))
            new_owner = m.group(2).strip()
            fact = db.get_fact(rid)
            if fact:
                old_owner = fact.get("owner") or "未设置"
                return f"目标：风险 #{rid}《{fact.get('title','')}》；负责人：{old_owner} -> {new_owner}"
            return f"目标：风险 #{rid}（未找到详情）"

        m = re.match(r"^/risk\s+(close|reopen)\s+(\d+)$", cmd, re.I)
        if m:
            action = m.group(1).lower()
            rid = int(m.group(2))
            fact = db.get_fact(rid)
            if fact:
                status = fact.get("status") or "unknown"
                target = "closed" if action == "close" else "open"
                return f"目标：风险 #{rid}《{fact.get('title','')}》；状态：{status} -> {target}"
            return f"目标：风险 #{rid}（未找到详情）"

        m = re.match(r"^/admin\s+fact\s+update\s+(\d+)\s+([a-z_]+)\s+(.+)$", cmd, re.I)
        if m:
            fid = int(m.group(1))
            field = m.group(2).lower()
            new_val = m.group(3).strip()
            fact = db.get_fact(fid)
            if fact:
                old_val = fact.get(field) if field in fact.keys() else ""
                old_show = old_val if old_val not in (None, "") else "未设置"
                return f"目标：#{fid}《{fact.get('title','')}》；{field}：{old_show} -> {new_val}"
            return f"目标：事实 #{fid}（未找到详情）"

        m = re.match(r"^/admin\s+fact\s+archive\s+(\d+)$", cmd, re.I)
        if m:
            fid = int(m.group(1))
            fact = db.get_fact(fid)
            if fact:
                return f"目标：#{fid}《{fact.get('title','')}》；状态 -> archived"
            return f"目标：事实 #{fid}（未找到详情）"

        m = re.match(r"^/todo\s+update\s+(\d+)\s+([a-z_]+)\s+(.+)$", cmd, re.I)
        if m:
            tid = int(m.group(1))
            field = m.group(2).lower()
            new_val = m.group(3).strip()
            todo = db.get_todo(tid)
            if todo:
                old_val = todo.get(field) if field in todo.keys() else ""
                old_show = old_val if old_val not in (None, "") else "未设置"
                return f"目标：#T{tid}《{todo.get('title','')}》；{field}：{old_show} -> {new_val}"
            return f"目标：待办 #T{tid}（未找到详情）"

        m = re.match(r"^/todo\s+(done|cancel)\s+(\d+)$", cmd, re.I)
        if m:
            action = m.group(1).lower()
            tid = int(m.group(2))
            todo = db.get_todo(tid)
            if todo:
                status = "done" if action == "done" else "cancelled"
                return f"目标：#T{tid}《{todo.get('title','')}》；状态 -> {status}"
            return f"目标：待办 #T{tid}（未找到详情）"

        m = re.match(r"^/todo\s+(.+?)\s+(risk|plan)\s+(\d+)\s*$", cmd, re.I)
        if m:
            bind_type = m.group(2).lower()
            bind_id = int(m.group(3))
            if bind_type == "risk":
                fact = db.get_fact(bind_id)
                if fact:
                    return f"关联：风险 #{bind_id}《{fact.get('title','')}》"
            if bind_type == "plan":
                fact = db.get_fact(bind_id)
                if fact:
                    return f"关联：里程碑 #{bind_id}《{fact.get('title','')}》"
            return f"关联：{bind_type} #{bind_id}"

        # Generic fallback: extract first numeric ID and try to resolve entity title.
        nums = re.findall(r"\b\d+\b", cmd)
        if nums:
            item_id = int(nums[0])
            if cmd.startswith("/todo"):
                todo = db.get_todo(item_id)
                if todo:
                    return f"目标：#T{item_id}《{todo.get('title','')}》"
            fact = db.get_fact(item_id)
            if fact:
                return f"目标：#{item_id}《{fact.get('title','')}》"
            return f"目标：#{item_id}（未找到详情）"

        return ""

    def target_of_command(cmd: str) -> tuple[str, int] | tuple[None, None]:
        m = re.match(r"^/risk\s+(owner|close|reopen)\s+(\d+)\b", cmd, re.I)
        if m:
            return "risk", int(m.group(2))
        m = re.match(r"^/admin\s+fact\s+(update|archive)\s+(\d+)\b", cmd, re.I)
        if m:
            return "fact", int(m.group(2))
        m = re.match(r"^/todo\s+(update|done|cancel)\s+(\d+)\b", cmd, re.I)
        if m:
            return "todo", int(m.group(2))
        return None, None

    for line in text.splitlines():
        cmd = line.strip().strip("`")
        cmd = re.sub(r"^[-*•]\s+", "", cmd)
        cmd = re.sub(r"^\d+[.)、]\s+", "", cmd)
        cmd = cmd.strip().strip("`")
        if cmd.startswith("[AUTO]"):
            cmd = cmd[len("[AUTO]"):].strip()
        if not cmd.startswith(("/admin", "/risk", "/todo")):
            continue
        if cmd.startswith("/admin") and user_role != "super_admin":
            continue
        if not any(pattern.match(cmd) for pattern in allowed):
            continue
        if cmd in seen:
            continue
        seen.add(cmd)
        if cmd.startswith("/admin fact update"):
            title = "更新知识库字段"
        elif cmd.startswith("/admin fact archive"):
            title = "归档知识库条目"
        elif cmd.startswith("/admin fact add"):
            title = "新增知识库条目"
        elif cmd.startswith("/risk add"):
            title = "新增风险"
        elif cmd.startswith("/risk owner"):
            title = "更新风险负责人"
        elif re.match(r"^/risk\s+(close|reopen)\b", cmd, re.I):
            title = "更新风险状态"
        elif cmd.startswith("/todo update"):
            title = "更新待办"
        elif re.match(r"^/todo\s+(done|cancel)\b", cmd, re.I):
            title = "处理待办"
        else:
            title = "新增待办"
        target_kind, target_id = target_of_command(cmd)
        target_meta: dict = {}
        if target_kind == "risk" and target_id:
            fact = db.get_fact(int(target_id))
            if fact:
                target_meta = {
                    "id": int(fact.get("id", 0) or 0),
                    "title": fact.get("title", ""),
                    "type": fact.get("type", ""),
                    "priority": fact.get("priority", ""),
                    "owner": fact.get("owner", ""),
                    "due_date": fact.get("due_date", ""),
                }
        command_type = "other"
        if cmd.startswith("/risk"):
            command_type = "risk"
        elif cmd.startswith("/todo"):
            command_type = "todo"
        elif cmd.startswith("/admin fact"):
            command_type = "fact"
        candidates.append({
            "command": cmd,
            "title": title,
            "description": describe_command(cmd),
            "target_kind": target_kind or "",
            "target_id": int(target_id) if target_id else 0,
            "target_meta": target_meta,
            "command_type": command_type,
            "status": "pending",
            "sender_open_id": sender_open_id,
            "project": project,
        })
    return candidates[:10]


def _execute_confirmed_command(item: dict) -> str:
    cmd = item.get("command", "").strip()
    project = item.get("project")
    sender_open_id = item.get("sender_open_id", "")
    if cmd.startswith("/admin"):
        return _handle_admin(cmd, sender_open_id, project, "")
    if cmd.startswith("/risk"):
        args = cmd.split(None, 1)[1].split() if len(cmd.split(None, 1)) > 1 else []
        return _handle_admin_risk(args, project=project)
    if cmd.startswith("/todo"):
        return _handle_todo(cmd, project=project)
    raise ValueError(f"unsupported command: {cmd}")


def _get_command_list(chat_id: str) -> list[dict]:
    return db.get_pending_commands(chat_id)


def _save_command_list(chat_id: str, items: list[dict]):
    db.save_pending_commands(chat_id, items)


def _count_processed_commands(items: list[dict]) -> int:
    return sum(1 for x in items if x.get("status") in ("saved", "skipped"))


def _build_command_preview(item: dict) -> str:
    if item.get("suggestion_kind") == "fact":
        fact_item = item.get("fact_item", {}) or {}
        ftype = fact_item.get("type", "knowledge")
        content = fact_item.get("content", "")
        action = fact_item.get("action", "new")
        if action == "update":
            fid = fact_item.get("fact_id")
            ftitle = fact_item.get("fact_title", "")
            return (
                f"**建议类型**\n知识库更新\n\n"
                f"**目标**\n#{fid} {ftitle}\n\n"
                f"**变更点**\n追加信息：{content[:300]}"
            )
        return (
            f"**建议类型**\n知识库新增\n\n"
            f"**分类**\n{ftype}\n\n"
            f"**变更点**\n{content[:300]}"
        )
    cmd = item.get("command", "").strip()
    lines = [f"**建议命令**\n`{cmd}`"]
    lines.append(f"\n**说明**\n{item.get('description') or '—'}")
    m = re.match(r"^/risk\s+owner\s+(\d+)\s+(.+)$", cmd, re.I)
    if m:
        rid = int(m.group(1))
        new_owner = m.group(2).strip()
        fact = db.get_fact(rid)
        if fact:
            lines.append(
                f"\n**更新后预览（风险 #{rid}）**\n"
                f"标题：{fact.get('title','')}\n"
                f"负责人：~~{fact.get('owner') or '未设置'}~~ **{new_owner}**"
            )
        return "\n".join(lines)
    m = re.match(r"^/admin\s+fact\s+update\s+(\d+)\s+([a-z_]+)\s+(.+)$", cmd, re.I)
    if m:
        fid = int(m.group(1)); field = m.group(2).lower(); new_val = m.group(3).strip()
        fact = db.get_fact(fid)
        if fact:
            old = fact.get(field) if field in fact.keys() else ""
            lines.append(
                f"\n**更新后预览（条目 #{fid}）**\n"
                f"标题：{fact.get('title','')}\n"
                f"{field}：~~{old or '未设置'}~~ **{new_val}**"
            )
        return "\n".join(lines)
    m = re.match(r"^/todo\s+update\s+(\d+)\s+([a-z_]+)\s+(.+)$", cmd, re.I)
    if m:
        tid = int(m.group(1)); field = m.group(2).lower(); new_val = m.group(3).strip()
        todo = db.get_todo(tid)
        if todo:
            old = todo.get(field) if field in todo.keys() else ""
            lines.append(
                f"\n**更新后预览（待办 #T{tid}）**\n"
                f"标题：{todo.get('title','')}\n"
                f"{field}：~~{old or '未设置'}~~ **{new_val}**"
            )
        return "\n".join(lines)
    return "\n".join(lines + ["\n**更新后预览**\n请按命令执行结果为准。"])


# ── AI 建议（===SUGGESTIONS===）解析与保存 ──────────────────────

def _extract_suggestions(text: str) -> list[dict] | None:
    """从 AI 回复中解析 ===SUGGESTIONS=== 块，返回 items 或 None。"""
    start = text.find("===SUGGESTIONS===")
    end   = text.find("===END_SUGGESTIONS===")
    if start < 0 or end < 0 or end <= start:
        return None
    raw = text[start + len("===SUGGESTIONS==="):end].strip()
    try:
        data = json.loads(raw)
        items = data.get("items", [])
        return items if isinstance(items, list) else None
    except Exception:
        log.warning("failed to parse SUGGESTIONS JSON: %r", raw[:200])
        return None


def _strip_suggestions(text: str) -> str:
    """从 AI 回复中剔除 ===SUGGESTIONS=== 块。"""
    start = text.find("===SUGGESTIONS===")
    end   = text.find("===END_SUGGESTIONS===")
    if start >= 0 and end > start:
        text = (text[:start] + text[end + len("===END_SUGGESTIONS==="):]).strip()
    return text


def _save_suggestion_item(item: dict, actor: str = "") -> bool:
    """将旧建议卡（pending_commands：洗盘合并与清洗，及上线前已发出的卡片）中的一条写入数据库。

    台账条目和定时任务交给 ledger，与待审队列共用同一条校验和写入路径。
    """
    kind    = item.get("kind", "")
    project = item.get("project") or ""
    try:
        if kind in ledger.kinds():
            change = ledger.from_proposal(item, project)
            with db.transaction(write=True) as conn:
                ledger.apply(change, project=project, actor=actor, conn=conn)
        elif kind == "merge_fact":
            _apply_merge_item({
                "keep_id":     item.get("keep_id"),
                "merge_ids":   item.get("merge_ids", []),
                "append_text": item.get("append_text", ""),
                "reason":      item.get("reason", ""),
            })
        elif kind == "review_action":
            _apply_review_action({
                "kind":     item.get("sub_kind"),
                "action":   item.get("action"),
                "id":       item.get("id"),
                "title":    item.get("title", ""),
                "body":     item.get("body", ""),
                "priority": item.get("priority", ""),
                "owner":    item.get("owner", ""),
                "due_date": item.get("due_date", ""),
                "project":  project,
            })
        return True
    except Exception:
        log.exception("_save_suggestion_item error kind=%s", kind)
        return False


def _card_suggestions_update(chat_id: str) -> dict:
    """返回刷新后的 AI 建议卡片 response dict。"""
    items = db.get_pending_commands(chat_id)
    return {"type": "raw", "data": feishu.build_ai_suggestions_card(items, chat_id)}


def _card_suggestion_save_one(value: dict, chat_id: str, actor: str = "") -> dict:
    index = int(value.get("index", -1))
    items = db.get_pending_commands(chat_id)
    if index < 0 or index >= len(items):
        return feishu.card_skipped_response()
    item = items[index]
    if item.get("status") in ("saved", "skipped"):
        return {"toast": {"type": "info", "content": "已处理"},
                "card": _card_suggestions_update(chat_id)}
    if not _save_suggestion_item(item, actor):
        return {"toast": {"type": "error", "content": "保存失败，请确认权限或重新查询来源后再生成建议。"}}
    item["status"] = "saved"
    items[index] = item
    db.save_pending_commands(chat_id, items)
    return {
        "toast": {"type": "success", "content": f"已保存：{item.get('title', '')[:20]}"},
        "card": {"type": "raw", "data": feishu.build_ai_suggestions_card(items, chat_id)},
    }


def _card_suggestion_skip_one(value: dict, chat_id: str) -> dict:
    index = int(value.get("index", -1))
    items = db.get_pending_commands(chat_id)
    if index < 0 or index >= len(items):
        return feishu.card_skipped_response()
    item = items[index]
    if item.get("status") in ("saved", "skipped"):
        return {"toast": {"type": "info", "content": "已处理"},
                "card": _card_suggestions_update(chat_id)}
    item["status"] = "skipped"
    items[index] = item
    db.save_pending_commands(chat_id, items)
    return {
        "toast": {"type": "info", "content": f"已跳过：{item.get('title', '')[:20]}"},
        "card": {"type": "raw", "data": feishu.build_ai_suggestions_card(items, chat_id)},
    }


def _card_suggestion_save_all(value: dict, chat_id: str, actor: str = "") -> dict:
    items = db.get_pending_commands(chat_id)
    n_saved, n_failed = 0, 0
    for item in items:
        if item.get("status") not in ("saved", "skipped"):
            if _save_suggestion_item(item, actor):
                item["status"] = "saved"
                n_saved += 1
            else:
                n_failed += 1
    db.save_pending_commands(chat_id, items)
    toast = ({"type": "error", "content": f"已保存 {n_saved} 项，{n_failed} 项失败，请确认权限或重新查询来源。"}
             if n_failed else {"type": "success", "content": f"已全部保存（{n_saved} 项）"})
    return {
        "toast": toast,
        "card": {"type": "raw", "data": feishu.build_ai_suggestions_card(items, chat_id)},
    }


def _card_suggestion_skip_all(value: dict, chat_id: str) -> dict:
    items = db.get_pending_commands(chat_id)
    n_skipped = 0
    for i, item in enumerate(items):
        if item.get("status") not in ("saved", "skipped"):
            item["status"] = "skipped"
            items[i] = item
            n_skipped += 1
    db.save_pending_commands(chat_id, items)
    return {
        "toast": {"type": "info", "content": f"已全部跳过（{n_skipped} 项）"},
        "card": {"type": "raw", "data": feishu.build_ai_suggestions_card(items, chat_id)},
    }


async def _handle_card_trigger(event: dict) -> dict:
    try:
        value = event.get("action", {}).get("value", {})
        action = value.get("action")
        chat_id = value.get("chat_id", "")
        log.info("card trigger action=%s chat_id=%s", action, chat_id)

        actor = feishu.card_operator(event)
        message_id = event.get("context", {}).get("open_message_id", "")
        answer = _module_card(action, value, actor, message_id, event.get("action", {}).get("form_value"))
        if answer:
            return await answer
        refusal = _card_refusal(action, chat_id, actor)
        if refusal:
            return refusal

        # ── 注册审批 ──
        if action == "approve_user":
            open_id = value.get("open_id", "")
            name    = value.get("name", "")
            role    = value.get("role", "member")
            project = value.get("project", "")
            existing = db.get_user(open_id)
            if existing and access.is_active_user(existing) and existing.get("project"):
                # 已注册的人再加入一个项目（或新用户一次申请了多个项目，后批准的那个）：
                # 加为另一个项目，当前项目和角色不变
                if project and project not in access.projects_of(existing):
                    db.add_user_project(open_id, project)
                    await feishu.send_reply_to_user(
                        open_id,
                        f"🎉 你加入项目「{project}」的申请已通过！\n"
                        f"当前项目仍是「{existing['project']}」，发 /project {project} 切换。",
                        FEISHU_APP_ID, FEISHU_APP_SECRET,
                    )
                    log.info("approved %s joining project %s", open_id, project)
                    return feishu.card_approved_response(name, existing.get("role", role), project)
            if existing and existing.get("status") == "active":
                return {
                    "toast": {"type": "info", "content": "已由其他管理员审批通过"},
                    "card": {"type": "raw", "data": {
                        "schema": "2.0",
                        "config": {"enable_forward": False},
                        "body": {"elements": [{"tag": "markdown",
                                               "content": f"✅ {name} 已审批通过（重复操作已忽略）"}]},
                    }},
                }
            db.update_user(open_id, role=role, project=project, status="active")
            onboarding.on_user_activated(open_id)
            role_zh = _ROLE_ZH.get(role, role)
            await feishu.send_reply_to_user(
                open_id,
                f"🎉 你的注册申请已通过！\n角色：{role_zh}\n项目：{project}\n\n"
                f"现在可以直接 @Bot 与我对话了，发 /help 查看可用命令。",
                FEISHU_APP_ID, FEISHU_APP_SECRET,
            )
            log.info("approved user %s name=%s role=%s project=%s", open_id, name, role, project)
            return feishu.card_approved_response(name, role, project)

        if action == "reject_user":
            open_id = value.get("open_id", "")
            name    = value.get("name", "")
            project = value.get("project", "")
            existing = db.get_user(open_id)
            if (existing and existing.get("status") == "active"
                    and project and project not in access.projects_of(existing)):
                # 已注册的人加入另一个项目被拒：账号和已有项目不受影响
                await feishu.send_reply_to_user(
                    open_id, f"很抱歉，你加入项目「{project}」的申请未通过。如有疑问请联系管理员。",
                    FEISHU_APP_ID, FEISHU_APP_SECRET,
                )
                log.info("rejected %s joining project %s", open_id, project)
                return feishu.card_rejected_response(name)
            if existing and existing.get("status") in ("rejected", "active"):
                return {
                    "toast": {"type": "info", "content": "该申请已处理"},
                    "card": {"type": "raw", "data": {
                        "schema": "2.0",
                        "config": {"enable_forward": False},
                        "body": {"elements": [{"tag": "markdown",
                                               "content": "该申请已处理（重复操作已忽略）"}]},
                    }},
                }
            db.update_user(open_id, status="rejected")
            await feishu.send_reply_to_user(
                open_id,
                f"很抱歉，你{f'加入「{project}」' if project else ''}的注册申请已被拒绝。如有疑问请联系管理员。",
                FEISHU_APP_ID, FEISHU_APP_SECRET,
            )
            log.info("rejected user %s name=%s", open_id, name)
            return feishu.card_rejected_response(name)

        # ── 创建项目审批 ──
        if action == "approve_project":
            open_id     = value.get("open_id", "")
            name        = value.get("name", "")
            proj_name   = value.get("proj_name", "")
            description = value.get("description", "")
            existing_proj = db.get_project_by_name(proj_name)
            if existing_proj:
                return {
                    "toast": {"type": "info", "content": f"项目「{proj_name}」已存在"},
                    "card": {"type": "raw", "data": {
                        "schema": "2.0",
                        "config": {"enable_forward": False},
                        "body": {"elements": [{"tag": "markdown",
                                               "content": f"⚠️ 项目「{proj_name}」已存在（可能已由其他管理员批准）"}]},
                    }},
                }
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
            await feishu.send_reply_to_user(
                open_id,
                f"🎉 你的项目创建申请已通过！\n项目：{proj_name}\n\n{joined}",
                FEISHU_APP_ID, FEISHU_APP_SECRET,
            )
            log.info("approved project %s by %s name=%s", proj_name, open_id, name)
            return feishu.card_project_approved_response(name, proj_name)

        if action == "reject_project":
            open_id   = value.get("open_id", "")
            name      = value.get("name", "")
            proj_name = value.get("proj_name", "")
            await feishu.send_reply_to_user(
                open_id,
                f"很抱歉，你申请创建的项目「{proj_name}」已被拒绝。如有疑问请联系管理员。",
                FEISHU_APP_ID, FEISHU_APP_SECRET,
            )
            log.info("rejected project %s by %s name=%s", proj_name, open_id, name)
            return feishu.card_project_rejected_response(name, proj_name)

        # ── 合并确认卡片 ──
        if action == "merge_one":
            return _card_merge_one(value, chat_id)
        if action == "merge_all":
            return _card_merge_all(value, chat_id)
        if action == "skip_merges":
            db.clear_pending_merges(chat_id)
            return feishu.card_merge_skipped_response()

        # ── 风险/待办处理确认卡片 ──
        if action == "review_action_one":
            return _card_review_action_one(value, chat_id)
        if action == "review_action_all":
            return _card_review_action_all(value, chat_id)
        if action == "skip_review_actions":
            db.clear_pending_actions(chat_id)
            return feishu.card_action_skipped_response()

        if action == "clarify_option":
            option_text  = value.get("text", "")
            chat_id      = value.get("chat_id", "")
            sender_oid   = value.get("sender_open_id", "")
            if not option_text or not chat_id:
                return feishu.card_skipped_response()
            db.clear_pending_clarify(chat_id)
            user = db.get_user(sender_oid) or {}
            if user.get("status") != "active":
                return feishu.card_skipped_response()
            # Cards sent before v1.8.0 carry no chat type; treat them as group chats (fewer tools).
            chat_type = value.get("chat_type") or "group"
            project = _resolve_project(chat_id, user, chat_type)
            question_id = db.add_message(chat_id, "user", option_text, project=project or "")
            asyncio.create_task(_clarify_and_respond(
                chat_id, sender_oid, user, project, option_text, chat_type=chat_type, question_id=question_id
            ))
            return {
                "toast": {"type": "info", "content": f"已选择：{option_text[:20]}"},
                "card": {"type": "raw", "data": feishu.build_md_card("⏳ 正在整合信息，稍候...")},
            }

        # ── 风险/待办详情查看 ──
        if action == "view_risk_detail":
            rid = int(value.get("id", 0))
            fact = db.get_fact(rid)
            if not fact or fact.get("dimension") != "risk":
                return {"toast": {"type": "error", "content": "找不到该条目"},
                        "card": {"type": "raw", "data": feishu.build_md_card("找不到该条目")}}
            open_todos = db.list_todos(status="open", source_fact_id=rid)
            detail = feishu.build_risk_show_card(dict(fact), [dict(t) for t in open_todos])
            return {"toast": {"type": "info", "content": f"已加载 #{rid} 详情"},
                    "card": {"type": "raw", "data": detail}}

        if action == "view_todo_detail":
            tid = int(value.get("id", 0))
            todo = db.get_todo(tid)
            if not todo:
                return {"toast": {"type": "error", "content": "找不到该待办"},
                        "card": {"type": "raw", "data": feishu.build_md_card("找不到该待办")}}
            todo = dict(todo)
            src = db.get_fact(todo["source_fact_id"]) if todo.get("source_fact_id") else None
            plan = db.get_fact(todo["plan_id"]) if todo.get("plan_id") else None
            detail = feishu.build_todo_show_card(todo, dict(src) if src else None, dict(plan) if plan else None)
            return {"toast": {"type": "info", "content": f"已加载 #T{tid} 详情"},
                    "card": {"type": "raw", "data": detail}}

        if action == "view_fact_detail":
            fid = int(value.get("id", 0))
            fact = db.get_fact(fid)
            if not fact:
                return {"toast": {"type": "error", "content": "找不到该条目"},
                        "card": {"type": "raw", "data": feishu.build_md_card("找不到该条目")}}
            detail = feishu.build_fact_show_card(dict(fact))
            return {"toast": {"type": "info", "content": f"已加载 #{fid} 详情"},
                    "card": {"type": "raw", "data": detail}}

        if action == "view_milestone_detail":
            mid = int(value.get("id", 0))
            fact = db.get_fact(mid)
            if not fact or fact.get("type") != "milestone":
                return {"toast": {"type": "error", "content": "找不到该里程碑"},
                        "card": {"type": "raw", "data": feishu.build_md_card("找不到该里程碑")}}
            open_todos = db.list_todos(status="open", plan_id=mid)
            detail = feishu.build_milestone_show_card(dict(fact), [dict(t) for t in open_todos])
            return {"toast": {"type": "info", "content": f"已加载里程碑 #{mid} 详情"},
                    "card": {"type": "raw", "data": detail}}

        # ── AI 建议确认卡片 ──
        if action == "suggestion_save_one":
            return _card_suggestion_save_one(value, chat_id, actor)
        if action == "suggestion_skip_one":
            return _card_suggestion_skip_one(value, chat_id)
        if action == "suggestion_save_all":
            return _card_suggestion_save_all(value, chat_id, actor)
        if action == "suggestion_skip_all":
            return _card_suggestion_skip_all(value, chat_id)
        if action == "suggestion_view_detail":
            index = int(value.get("index", -1))
            items = db.get_pending_commands(chat_id)
            if index < 0 or index >= len(items):
                return feishu.card_skipped_response()
            return {
                "toast": {"type": "info", "content": "已打开详情"},
                "card": {"type": "raw", "data": feishu.build_suggestion_detail_card(items[index], chat_id, index)},
            }
        if action == "suggestion_back_to_list":
            return {
                "toast": {"type": "info", "content": "已返回建议清单"},
                "card": _card_suggestions_update(chat_id),
            }

        return feishu.card_skipped_response()
    except Exception:
        log.exception("handle_card_trigger error")
        return feishu.card_skipped_response()


# ── 消息处理 ──────────────────────────────────────────────

async def handle_message(event: dict):
    try:
        await _handle_message(event)
    except Exception:
        log.exception("handle_message error")


async def _handle_bot_menu(event: dict):
    """处理机器人快捷菜单点击事件（application.bot.menu_v6）。"""
    try:
        open_id = event.get("operator", {}).get("operator_id", {}).get("open_id", "")
        event_key = event.get("event_key", "")
        if not open_id or not event_key:
            return

        log.info("bot_menu event_key=%s open_id=%s", event_key, open_id)

        async def send(content):
            await feishu.send_reply_to_user(open_id, content, FEISHU_APP_ID, FEISHU_APP_SECRET)

        user = _get_or_init_user(open_id, "")
        user_role = user.get("role", "unknown")
        user_status = user.get("status", "unknown")

        # 全员可用
        if event_key == "show_help":
            await send(_help_text(user_role, user_status))
            return
        if event_key == "show_version":
            await send(f"pm-assist v{_VERSION}")
            return

        # 需要已注册且 active
        if not commands.is_active(user):
            await send(commands.inactive_reply(user))
            return

        # open_id 作为 chat_id（菜单事件无 chat_id，group binding 不适用，回落到用户绑定项目）
        chat_id = open_id
        project = _resolve_project(chat_id, user)

        if event_key == "clear_chat":
            # 菜单事件无 chat_id，需通过 open_id 反查用户曾发过消息的所有 chat_id
            all_chat_ids = db.get_chat_ids_for_user(open_id)
            all_chat_ids.append(open_id)  # 兼容旧存量 / P2P
            for cid in all_chat_ids:
                db.clear_history(cid)
                db.clear_pending(cid)
                db.clear_pending_todos(cid)
                db.clear_pending_commands(cid)
            await send("对话历史已清除。")
            return

        # 项目类菜单：未绑定的非管理员不查任何项目（否则 None 会变成全部项目）
        if access.is_unbound(project) and event_key in (
                "view_todos", "view_risks", "view_schedule", "view_morning_report", "run_review", "run_status"):
            await send(_UNBOUND_REPLY)
            return

        # 查看类菜单：按角色分级访问
        if event_key in ("view_todos", "view_risks", "view_schedule"):
            # super_admin 无项目绑定时 project 为 None，查全量；其他角色按绑定项目过滤
            query_project = project
            if event_key == "view_schedule":
                # member/pm/super_admin 均可查看里程碑；super_admin 无绑定时 query_project=None 查全量
                await send(_handle_schedule([], project=query_project))
            else:
                # view_todos / view_risks：仅 pm 和 super_admin
                if user_role not in ("pm", "super_admin"):
                    await send("此功能仅限项目经理PM和管理员使用。")
                    return
                if event_key == "view_todos":
                    await send(_handle_todo("/todo list", project=query_project))
                else:
                    await send(_handle_admin_risk(["list", "open"], project=query_project))
            return

        # PM + 管理员：查看早报
        if event_key == "view_morning_report":
            if user_role not in ("pm", "super_admin"):
                await send("此功能仅限项目经理PM和管理员使用。")
                return
            today = datetime.now().strftime("%m月%d日")
            query_project = project
            status_text = db.get_latest_morning_status(query_project)
            review = db.get_latest_nightly_review(query_project)
            review_text = _strip_merge_candidates_json(review) if review else None
            card = feishu.build_morning_report_card(query_project or "", status_text, review_text, today,
                                                    extra=onboarding.report_section(query_project))
            await send(card)
            return

        # PM + 管理员：AI 洗盘
        if event_key == "run_review":
            if user_role not in ("pm", "super_admin"):
                await send("此功能仅限项目经理PM和管理员使用。")
                return
            await send("开始 AI 洗盘，完成后会发送报告。")
            result = await _handle_review_run(
                "/review run",
                project=project,
                user_role=user_role,
            )
            await send(result)
            return

        # PM + 管理员：AI 项目状态汇报
        if event_key == "run_status":
            if user_role not in ("pm", "super_admin"):
                await send("此功能仅限项目经理PM和管理员使用。")
                return
            await send("开始生成项目状态汇报，完成后会发送结果。")
            result = await _handle_status_run(
                project=project,
                user_role=user_role,
            )
            await send(result)
            return

        # 人员信息查询：member/pm/super_admin 均可，按角色展示不同内容
        if event_key == "admin_users":
            my_user = db.get_user(open_id)
            if user_role == "super_admin":
                all_users = [dict(u) for u in db.list_users()]
                card = feishu.build_user_info_card(my_user or {}, all_users=all_users)
            elif user_role == "pm":
                members = {}
                for name in access.projects_of(my_user):
                    for u in db.list_users(project=name):
                        if u["open_id"] != open_id:
                            members[u["open_id"]] = dict(u)
                members = list(members.values())
                card = feishu.build_user_info_card(my_user or {}, members=members)
            else:
                card = feishu.build_user_info_card(my_user or {})
            await send(card)
            return

        # 管理员专用
        if user_role != "super_admin":
            await send("无权限：此操作仅限管理员使用。")
            return

    except Exception:
        log.exception("_handle_bot_menu error event_key=%s", event.get("event_key", ""))


def _resolve_project(chat_id: str, user: dict, chat_type: str = "group") -> str | None:
    """确定本次对话的项目：群聊绑定 > 用户绑定 > 管理员返回 None（全量）> 未绑定标记。
    只有群聊（chat_type=group）才查 chat_bindings；单聊跟着"人"走。
    未绑定的非管理员返回 access.UNBOUND_PROJECT（已关闭、无数据），项目命令和工具据此提示先绑定，
    不能返回空值：台账查询把空项目当作全部项目。
    """
    if chat_type == "group":
        binding = db.get_chat_binding(chat_id)
        if binding:
            return binding
    p = user.get("project", "")
    if p:
        return p
    if user.get("role") == "super_admin":
        return None  # admin without binding sees cross-project data
    return access.UNBOUND_PROJECT


_UNBOUND_REPLY = "你还没有绑定项目，项目信息不可查。发 /start 查看项目并申请加入。"


def _get_or_init_user(open_id: str, name: str) -> dict:
    """获取用户信息；若是 .env 里配置的 admin 则自动注册为 super_admin。"""
    user = db.get_user(open_id)
    if user:
        # 同步姓名（飞书姓名可能变动）
        if name and user.get("name") != name:
            db.update_user(open_id, name=name)
            user["name"] = name
        return user
    # 首次出现：env 中的 admin 直接注册为 super_admin（active）
    if open_id in ADMIN_OPEN_IDS:
        db.upsert_user(open_id, name=name, role="super_admin", status="active")
        return db.get_user(open_id) or {"open_id": open_id, "name": name,
                                         "role": "super_admin", "project": "", "status": "active"}
    return {"open_id": open_id, "name": name, "role": "unknown",
            "project": "", "status": "unknown"}


def _sender_info(user: dict) -> str:
    """生成注入 AI 的说话人描述文字。"""
    role = user.get("role", "unknown")
    name = user.get("name", "未知用户")
    project = user.get("project", "")
    joined = access.projects_of(user)
    if len(joined) > 1:
        proj_tag = f"（{'、'.join(joined)}项目，默认 {project}）"
    else:
        proj_tag = f"（{project}项目）" if project else ""
    if role == "super_admin":
        label = f"{project}项目" if project else "未绑定项目"
        return f"项目经理PM-{name}（{label}，也是系统管理员，管理操作用 /admin 命令或 Web 后台）"
    if role == "pm":
        return f"项目经理PM-{name}{proj_tag}"
    if role == "member":
        return f"项目成员-{name}{proj_tag}"
    return f"{name}（未注册用户）"


_CONFIRM_SAVE_TEXTS = {
    "保存", "确认", "确认保存", "全部保存", "保存全部", "同意", "可以", "执行", "全部执行",
    "更新", "确认更新", "保存吧", "存", "存一下",
}
_CONFIRM_SKIP_TEXTS = {"跳过", "取消", "不保存", "不用保存", "忽略", "算了"}


def _normalized_confirm_text(text: str) -> str:
    return re.sub(r"[\s。.!！?？]+", "", text.strip().lower())


def _has_pending_confirmation(chat_id: str) -> bool:
    return any((
        db.get_pending(chat_id),
        db.get_pending_todos(chat_id),
        db.get_pending_commands(chat_id),
        db.get_pending_merges(chat_id),
        db.get_pending_actions(chat_id),
    ))


def _clear_all_pending_confirmations(chat_id: str):
    db.clear_pending(chat_id)
    db.clear_pending_todos(chat_id)
    db.clear_pending_commands(chat_id)
    db.clear_pending_merges(chat_id)
    db.clear_pending_actions(chat_id)


async def _handle_text_confirmation(chat_id: str, text: str, actor: str = "") -> bool:
    normalized = _normalized_confirm_text(text)
    if normalized not in _CONFIRM_SAVE_TEXTS and normalized not in _CONFIRM_SKIP_TEXTS:
        return False

    # 待审队列中本会话最新一张卡（对话建议）；旧的 pending_notes 只剩洗盘和旧提取
    queued = await asyncio.to_thread(
        candidates.confirm_text, chat_id, actor, approve=normalized in _CONFIRM_SAVE_TEXTS)

    if normalized in _CONFIRM_SKIP_TEXTS:
        if _has_pending_confirmation(chat_id) or queued:
            _clear_all_pending_confirmations(chat_id)
            await feishu.send_reply(chat_id, "已跳过当前待确认项。", FEISHU_APP_ID, FEISHU_APP_SECRET)
        else:
            await feishu.send_reply(chat_id, "当前没有待确认项。", FEISHU_APP_ID, FEISHU_APP_SECRET)
        return True

    fact_items = db.get_pending(chat_id)
    todo_items = db.get_pending_todos(chat_id)
    command_items = db.get_pending_commands(chat_id)
    merge_items = db.get_pending_merges(chat_id)
    action_items = db.get_pending_actions(chat_id)

    if not any((fact_items, todo_items, command_items, merge_items, action_items, queued)):
        await feishu.send_reply(chat_id, "当前没有待确认项；需要保存时请点击确认卡片，或先发具体内容。", FEISHU_APP_ID, FEISHU_APP_SECRET)
        return True

    saved_parts: list[str] = []
    n_saved, unsaved = queued or (0, 0)
    for item in fact_items:
        _save_fact_item(item)
    if fact_items:
        db.clear_pending(chat_id)
        saved_parts.append(f"知识库 {len(fact_items)} 条")

    for item in todo_items:
        _save_todo_item(item)
    if todo_items:
        db.clear_pending_todos(chat_id)
        saved_parts.append(f"待办 {len(todo_items)} 条")

    pending = [item for item in command_items if item.get("status") not in ("saved", "skipped")]
    for item in pending:
        if not item.get("meeting_item_id") and _save_suggestion_item(item, actor):
            item["status"] = "saved"
            n_saved += 1
    remaining = [item for item in pending if item.get("status") != "saved"]
    unsaved += len(remaining)
    if remaining:
        db.save_pending_commands(chat_id, command_items)
    elif pending:
        db.clear_pending_commands(chat_id)
    if n_saved:
        saved_parts.append(f"建议 {n_saved} 项")

    for item in merge_items:
        _apply_merge_item(item)
    if merge_items:
        db.clear_pending_merges(chat_id)
        saved_parts.append(f"合并 {len(merge_items)} 组")

    for item in action_items:
        _apply_review_action(item)
    if action_items:
        db.clear_pending_actions(chat_id)
        saved_parts.append(f"处理建议 {len(action_items)} 项")

    message = "已确认：" + "、".join(saved_parts) if saved_parts else ""
    if unsaved:
        message = "\n".join(filter(None, [message, "剩余建议请在确认卡片上操作。"]))
    message = message or "当前没有待确认项。"
    await feishu.send_reply(chat_id, message, FEISHU_APP_ID, FEISHU_APP_SECRET)
    return True


def _decode_message_content(content) -> dict:
    if isinstance(content, dict):
        return content
    if not content:
        return {}
    try:
        return json.loads(content)
    except Exception:
        return {"text": str(content)}


def _message_content_payload(message: dict):
    if "content" in message:
        return message.get("content", "")
    body = message.get("body") or {}
    return body.get("content", "")


def _message_type(message: dict) -> str:
    return message.get("message_type") or message.get("msg_type") or ""


def _mention_open_id(mention) -> str:
    if not isinstance(mention, dict):
        return ""
    mention_id = mention.get("id")
    if isinstance(mention_id, dict):
        return mention_id.get("open_id", "")
    if isinstance(mention_id, str):
        id_type = mention.get("id_type", "open_id")
        return mention_id if id_type in ("", "open_id") else ""
    return ""


def _extract_message_text(message: dict) -> str:
    msg_type = _message_type(message)
    raw = _decode_message_content(_message_content_payload(message))

    if msg_type == "post":
        # 飞书 post 消息：直接是 {"title":..., "content":[...]}，无语言包装层
        # content 外层为段落数组，内层为行内节点；段落间用 \n 分隔保留排版
        post_body = raw.get("zh_cn") or raw.get("en_us") or raw
        para_texts = []
        for paragraph in post_body.get("content", []):
            inline = []
            for node in paragraph:
                tag = node.get("tag", "")
                if tag == "text":
                    inline.append(node.get("text", ""))
                elif tag == "at":
                    uid = node.get("user_id", "")
                    uname = node.get("user_name", "")
                    if uid != BOT_OPEN_ID:
                        if uid and uname:
                            db.upsert_person(uid, uname)
                        inline.append(f"@{uname}" if uname else "")
                elif tag == "a":
                    inline.append(node.get("text", ""))
            para_texts.append("".join(inline))
        text = "\n".join(para_texts).strip()
        for mention in message.get("mentions", []):
            if not isinstance(mention, dict):
                continue
            open_id = _mention_open_id(mention)
            name = mention.get("name", "")
            if open_id and name and open_id != BOT_OPEN_ID:
                db.upsert_person(open_id, name)
        return text

    if msg_type == "text":
        text = raw.get("text", "").strip()
        for mention in message.get("mentions", []):
            if not isinstance(mention, dict):
                continue
            key = mention.get("key", "")
            if not key:
                continue
            open_id = _mention_open_id(mention)
            if open_id == BOT_OPEN_ID:
                text = text.replace(key, "").strip()
            else:
                name = mention.get("name", "")
                if open_id and name:
                    db.upsert_person(open_id, name)
                text = text.replace(key, f"@{name}" if name else "").strip()
        return text

    return ""


def _referenced_message_id(message: dict) -> str:
    current_message_id = message.get("message_id", "")
    for key in ("parent_id", "root_id"):
        message_id = message.get(key, "")
        if message_id and message_id != current_message_id:
            return message_id
    return ""


def _message_sender_open_id(message: dict) -> str:
    sender = message.get("sender", {})
    sender_id = sender.get("sender_id") or {}
    return (
        sender_id.get("open_id", "")
        or sender.get("open_id", "")
        or (sender.get("id", "") if sender.get("id_type") == "open_id" else "")
    )


async def _message_sender_label(message: dict) -> str:
    sender = message.get("sender", {})
    sender_id = sender.get("sender_id") or {}
    open_id = _message_sender_open_id(message)
    name = sender_id.get("name", "") or sender.get("name", "")
    if not name and open_id:
        cached_user = db.get_user(open_id)
        name = (cached_user or {}).get("name", "")
    if not name and open_id:
        name = await feishu.get_user_name(open_id, FEISHU_APP_ID, FEISHU_APP_SECRET)
    if name and open_id:
        db.upsert_person(open_id, name)
        return f"{name}（open_id: {open_id}）"
    return name or open_id or "未知用户"


def _format_feishu_time(value) -> str:
    if not value:
        return ""
    try:
        timestamp = int(value)
        if timestamp > 10_000_000_000:
            timestamp = timestamp / 1000
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(value)


async def _build_reference_context(message: dict) -> str:
    ref_message_id = _referenced_message_id(message)
    if not ref_message_id:
        return ""

    quoted = await feishu.get_message(ref_message_id, FEISHU_APP_ID, FEISHU_APP_SECRET)
    if not quoted:
        log.warning("referenced message not found parent_id=%s", ref_message_id)
        return "【被引用消息】\n（无法读取被引用消息内容）"

    quoted_text = _extract_message_text(quoted)
    if not quoted_text:
        quoted_text = f"（{_message_type(quoted) or 'unknown'} 消息，暂不支持提取正文或正文为空）"
    if len(quoted_text) > 4000:
        quoted_text = quoted_text[:4000] + "\n...（引用内容过长，已截断）"

    sender_label = await _message_sender_label(quoted)
    create_time = _format_feishu_time(quoted.get("create_time"))
    time_line = f"\n发送时间：{create_time}" if create_time else ""
    log.info(
        "referenced parent_id=%s sender=%s msg_type=%s text=%r",
        ref_message_id, _message_sender_open_id(quoted), _message_type(quoted), quoted_text[:500],
    )
    return f"【被引用消息】\n发送人：{sender_label}{time_line}\n内容：\n{quoted_text}"


def _compose_ai_user_text(text: str, reference_context: str) -> str:
    text = (text or "").strip()
    if not reference_context:
        return text
    current_part = text or "（无补充，仅引用消息并 @机器人）"
    return f"{reference_context}\n\n【当前发送人的补充/指令】\n{current_part}"


async def _handle_message(event: dict):
    message = event.get("message", {})
    sender = event.get("sender", {})

    msg_type = message.get("message_type", "")
    chat_id = message.get("chat_id", "")
    chat_type = message.get("chat_type", "")
    sender_open_id = sender.get("sender_id", {}).get("open_id", "")

    log.info(
        "chat_id=%s sender=%s msg_type=%s chat_type=%s message_id=%s parent_id=%s root_id=%s",
        chat_id,
        sender_open_id,
        msg_type,
        chat_type,
        message.get("message_id", ""),
        message.get("parent_id", ""),
        message.get("root_id", ""),
    )
    db.record_user_chat(sender_open_id, chat_id, chat_type)

    # 群聊中只响应 @Bot 的消息
    if chat_type == "group":
        mention_open_ids = {_mention_open_id(m) for m in message.get("mentions", [])}
        if BOT_OPEN_ID:
            bot_mentioned = BOT_OPEN_ID in mention_open_ids
        else:
            # BOT_OPEN_ID 未拉到时降级：有任何 mention 即响应（飞书默认只推 @Bot 消息）
            bot_mentioned = bool(mention_open_ids)
        if not bot_mentioned:
            return

    # 通过飞书消息中的发送者信息获取姓名
    sender_name = sender.get("sender_id", {}).get("name", "") or ""

    # 获取/初始化用户信息；文件入口也使用相同角色与状态判断。
    user = _get_or_init_user(sender_open_id, sender_name)
    user_role = user.get("role", "unknown")

    if msg_type == "file":
        payload = _decode_message_content(_message_content_payload(message))
        await intake.receive_file(message, payload, user)
        return
    if msg_type not in ("text", "post"):
        return

    text = _extract_message_text(message)

    # 像命令的消息（/ 或 ／ 开头）一律走命令表，不进 AI：打错的命令和子命令回提示和建议。
    parsed = commands.parse(text)
    if parsed:
        log.info("command: %r", text)
        await _dispatch_command(parsed, chat_id, chat_type, user)
        return

    reference_context = await _build_reference_context(message)
    log.info("text: %r reference=%s", text, bool(reference_context))
    if not text and not reference_context:
        return

    # ── 未注册/待审批用户：只能用公开命令 ──
    if not commands.is_active(user):
        await feishu.send_reply(chat_id, commands.inactive_reply(user), FEISHU_APP_ID, FEISHU_APP_SECRET)
        return

    project = await _message_project(chat_id, chat_type, user)

    if user_role in ("pm", "super_admin") and await _handle_text_confirmation(chat_id, text, sender_open_id):
        return

    # ── AI 对话（member/pm/super_admin 均可，上下文深度不同）──

    ai_text = _compose_ai_user_text(text, reference_context)

    # 若有待处理澄清问题，把上下文拼入用户消息，然后清除
    pending_clarify = db.get_pending_clarify(chat_id)
    if pending_clarify:
        db.clear_pending_clarify(chat_id)
        clarify_ctx = pending_clarify.get("context", "")
        if clarify_ctx:
            ai_text = f"[补充信息：{ai_text}]（关于之前的问题：{clarify_ctx}）"

    question_id = db.add_message(chat_id, "user", ai_text, project=project or "")
    await _agent_turn(chat_id, chat_type, user, project, ai_text, question_id)


async def _message_project(chat_id: str, chat_type: str, user: dict) -> str | None:
    """本条消息所属项目。PM/管理员在未绑定的群聊里首次发消息时，自动把群绑定到其当前项目并提示。"""
    project = _resolve_project(chat_id, user, chat_type)
    if (chat_type == "group"
            and user.get("role") in ("pm", "super_admin")
            and user.get("project")
            and not db.get_chat_binding(chat_id)):
        project = user.get("project")
        db.set_chat_binding(chat_id, project)
        await feishu.send_reply(
            chat_id,
            f"ℹ️ 已将本群自动绑定到项目「{project}」。\n"
            "如需更改，管理员可发 /admin project bind [项目名] 重新绑定。",
            FEISHU_APP_ID, FEISHU_APP_SECRET,
        )
    return project


async def _dispatch_command(parsed: commands.Parsed, chat_id: str, chat_type: str, user: dict):
    """命令表统一分发：查表 → 权限/私聊/用法检查 → 项目 → handler → 回复。"""
    cmd = commands.lookup(parsed.name)
    if cmd is None:
        log.info("unknown command token=%r open_id=%s", parsed.token, user.get("open_id", ""))
        reply = commands.unknown_reply(parsed.token, user)
    else:
        reply = commands.check(cmd, parsed, user, chat_type)
    if reply is None:
        inv = commands.Invocation(command=cmd, text=parsed.text, rest=parsed.rest, args=list(parsed.args),
                                  chat_id=chat_id, chat_type=chat_type, user=user)
        if cmd.uses_project:
            inv.project = await _message_project(chat_id, chat_type, user)
        if cmd.needs_bound_project and access.is_unbound(inv.project):
            reply = _UNBOUND_REPLY
        else:
            reply = await cmd.handler(inv)
    if reply is not None:
        await feishu.send_reply(chat_id, reply, FEISHU_APP_ID, FEISHU_APP_SECRET)

def _history_limit() -> int:
    return ai_client.HISTORY.get()


_THINKING_HEARTBEAT_SECONDS = 20


@asynccontextmanager
async def _thinking_updater(msg_id: str):
    """Refresh elapsed time during slow model requests and keep the latest round or plan visible."""
    loop = asyncio.get_running_loop()
    started, last = loop.time(), 0.0
    latest = "⏳ 正在分析问题"
    done = asyncio.Event()

    async def send():
        nonlocal last
        now = loop.time()
        if not msg_id or now - last < 1.5:
            return
        last = now
        card = feishu.build_md_card(f"{latest}\n\n已用 {int(now - started)} 秒", forward=False)
        try:
            await asyncio.wait_for(feishu.update_message_card(msg_id, card, FEISHU_APP_ID, FEISHU_APP_SECRET), 3)
        except Exception:
            log.warning("thinking card update failed message_id=%s", msg_id)

    async def update(text: str):
        nonlocal latest
        latest = text
        await send()

    async def heartbeat():
        while not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), _THINKING_HEARTBEAT_SECONDS)
            except TimeoutError:
                await send()

    task = asyncio.create_task(heartbeat()) if msg_id else None
    try:
        yield update
    finally:
        done.set()
        if task:
            await task


async def _resume_agent_turn(saved: dict):
    chat_id = saved["chat_id"]
    try:
        user = db.get_user(saved["open_id"])
        if not access.is_active_user(user):
            await _deliver_chat_reply(chat_id, "", "当前账号已停用，无法继续查询。")
            return
        state = json.loads(saved["context"])
        await _agent_turn(chat_id, saved["chat_type"], user, saved["project"], state["ai_text"],
                          state["question_id"], continuation=saved)
    finally:
        db.finish_agent_continuation(saved["id"])


async def _agent_turn(chat_id: str, chat_type: str, user: dict, project: str | None, ai_text: str,
                      question_id: int | None, *, continuation: dict | None = None):
    """One user message → one agent loop → reply, history, confirmation and clarify cards."""
    user_role = user.get("role", "member")
    history, summary = ([], "") if continuation else agent.history_messages(chat_id, user, _history_limit())

    # 先发"思考中"卡片占位，拿到 message_id 以便后续原地更新进度和答复
    msg_id = ""
    try:
        msg_id = await feishu.send_card_return_id(
            chat_id, feishu.build_thinking_card(), FEISHU_APP_ID, FEISHU_APP_SECRET
        )
    except Exception:
        log.warning("failed to send thinking indicator for chat_id=%s", chat_id)

    result = None
    try:
        budget = agent.Budget.from_settings()
        async with _thinking_updater(msg_id) as progress:
            result = await asyncio.wait_for(ai_client.converse(
                history=history, user=user, role=user_role, chat_id=chat_id, chat_type=chat_type,
                project=project, sender_info=_sender_info(user), summary=summary, progress=progress,
                budget=budget, continuation=continuation, question_id=question_id, ai_text=ai_text), budget.seconds + 30)
        reply = result.text
    except agent.ContinuationUnavailable as exc:
        reply = str(exc)
    except asyncio.TimeoutError:
        reply = "AI 响应超时，请稍后重试，或把问题拆小一些。"
        log.warning("AI chat timeout chat_id=%s", chat_id)
    except Exception:
        reply = "AI 响应出错，请稍后重试。"
        log.exception("AI chat error chat_id=%s", chat_id)

    # 兼容：模型仍可能在正文里写旧的 ===CLARIFY=== / ===SUGGESTIONS=== 块
    clarify_data = (result.clarify if result else None) or _extract_clarify(reply)
    clean_reply = _strip_clarify(reply)
    if result and result.proposals:
        suggestions = list(result.proposals)
    else:
        suggestions = [item for item in (_extract_suggestions(clean_reply) or [])
                       if isinstance(item, dict) and "meeting_item_id" not in item]
    clean_reply = _strip_suggestions(clean_reply)
    suggestion_project = (result.proposal_project if result and result.proposals else None) or project
    staff = user_role in ("pm", "super_admin")

    # 历史保存用户看到的答复和工具轨迹（不含工具正文）；/clear 之后迟到的答复不写入
    if result:
        if continuation:
            db.add_message(chat_id, "user", "继续查", project=project or "", after_id=question_id)
        db.add_message(chat_id, "assistant", clean_reply, project=result.project, uses_files=result.used_files,
                       trace=result.trace, after_id=question_id)
        log.info("agent turn=%s chat=%s rounds_trace=%d proposals=%d clarify=%s",
                 result.turn_id, chat_id, len(result.trace.splitlines()), len(suggestions), bool(clarify_data))
    display_reply = _sanitize_ai_execution_claims(clean_reply, will_send_card=bool(suggestions) and staff)
    await _deliver_chat_reply(chat_id, msg_id, display_reply, private=bool(result and result.used_files))

    if result and result.continuation:
        card = feishu.build_continuation_card(**result.continuation)
        await feishu.send_reply(chat_id, card, FEISHU_APP_ID, FEISHU_APP_SECRET)

    if suggestions and staff:
        card = await asyncio.to_thread(
            candidates.submit, chat_id, suggestion_project or "", user.get("open_id", ""), suggestions)
        log.info("queued suggestions chat_id=%s raw=%d card=%s", chat_id, len(suggestions), bool(card))
        if card:
            await feishu.send_reply(chat_id, card, FEISHU_APP_ID, FEISHU_APP_SECRET)

    if clarify_data and staff:
        question = clarify_data.get("q", "")
        opts = clarify_data.get("opts", [])
        if question:
            db.save_pending_clarify(chat_id, question, context=ai_text)
            clarify_card = feishu.build_clarify_card(
                question, opts, chat_id, sender_open_id=user.get("open_id", ""), chat_type=chat_type
            )
            await feishu.send_reply(chat_id, clarify_card, FEISHU_APP_ID, FEISHU_APP_SECRET)
            log.info("clarify card sent chat_id=%s question=%r", chat_id, question[:60])

    # 本轮用 answer_question 记下的启动问题：答复后发带「撤销」的卡片
    if result and result.answered:
        answered_card = await asyncio.to_thread(onboarding.answered_card, result.answered)
        await feishu.send_reply(chat_id, answered_card, FEISHU_APP_ID, FEISHU_APP_SECRET)
        log.info("onboarding answered card sent chat_id=%s questions=%d", chat_id, len(result.answered))

    if result:
        asyncio.create_task(ai_client.compact_history(chat_id, _history_limit()))


async def _deliver_chat_reply(chat_id: str, msg_id: str, text: str, private: bool = False):
    # Replies built from project files are not forwardable out of the private chat.
    card = feishu.build_md_card(text, forward=not private)
    if msg_id and await feishu.update_message_card(msg_id, card, FEISHU_APP_ID, FEISHU_APP_SECRET):
        return
    await feishu.send_reply(chat_id, card, FEISHU_APP_ID, FEISHU_APP_SECRET)


def _register_text() -> str:
    projects = db.list_projects(active_only=True)
    if projects:
        proj_lines = "\n".join(
            f"  {i+1}. {p['name']}" + (f"（{p['description']}）" if p["description"] else "")
            for i, p in enumerate(projects)
        )
    else:
        proj_lines = "  （暂无项目，请联系管理员创建）"
    return (
        "📋 pm-assist 注册系统\n\n"
        f"可加入的项目：\n{proj_lines}\n\n"
        "注册步骤：\n"
        "1. 发送 /join [项目名] [pm|member] 申请加入\n"
        "   例：/join 雅迪 pm；同时负责多个项目：/join 雅迪 719 pm\n"
        "2. 等待管理员审批（审批后会收到通知）\n"
        "3. 批准后即可使用完整功能\n\n"
        "角色说明：\n"
        "- pm：项目经理，可使用完整PM工作功能（风险管理、待办、AI辅助等）\n"
        "- member：普通成员，可与AI对话咨询团队/项目问题\n\n"
        "💡 如果需要的项目不在列表中，可直接发送 /join [新项目名] pm 申请创建，管理员审批后自动创建并绑定。\n"
        "💡 已注册的人再加入项目：/join 项目名（可写多个），原项目保留，角色不变；用 /project 切换当前项目。"
    )


_JOIN_USAGE = (
    "用法：/join 项目名 [项目名…] [pm|member]\n"
    "例：/join 雅迪 pm；一次加入多个：/join 雅迪 719 pm\n"
    "已注册的人再加入项目只需 /join 项目名（可写多个），原项目保留，角色不变。\n\n"
    "发 /start 查看可用项目列表。"
)


async def _send_to_admins(card: dict, what: str):
    try:
        for admin_id in ADMIN_OPEN_IDS:
            await feishu.send_card_to_user(admin_id, card, FEISHU_APP_ID, FEISHU_APP_SECRET)
        log.info("%s sent to %d admins", what, len(ADMIN_OPEN_IDS))
    except Exception:
        log.exception("failed to send %s", what)


async def _handle_join(text: str, sender_open_id: str, user: dict) -> str:
    """/join 项目名 [项目名…] [pm|member]：加入一个或多个项目。

    管理员直接加入（项目不存在时创建），第一个设为当前项目；已注册的人每个项目各发一张审批卡，
    批准后加为另一个项目，当前项目和角色不变；新用户按所选角色申请注册。原来的项目始终保留。
    """
    args = text.split()[1:]
    role_req = args.pop().lower() if args and args[-1].lower() in ("pm", "member") else ""
    names = list(dict.fromkeys(args))
    if not names:
        return _JOIN_USAGE
    reserved = [n for n in names if access.is_unbound(n)]
    if reserved:
        return f"「{reserved[0]}」是系统保留名，不能加入或创建。发 /start 查看可用项目。"

    current = user.get("project") or ""
    joined = access.projects_of(user) if access.is_active_user(user) else []
    todo = [n for n in names if n not in joined]
    if not todo:
        return f"你已在项目「{'、'.join(names)}」。切换当前项目：/project 项目名"
    records = {n: db.get_project_by_name(n) for n in todo}
    closed = [n for n, r in records.items() if r and not r.get("active")]
    if closed:
        return f"项目「{'、'.join(closed)}」已关闭，请管理员先用 /admin project open 重新启用。"
    missing = [n for n, r in records.items() if not r]
    existing = [n for n in todo if n not in missing]
    already = f"（已在：{'、'.join(n for n in names if n in joined)}）" if len(todo) < len(names) else ""

    # 管理员：直接加入，第一个设为当前项目
    if access.is_active_admin(user):
        for n in missing:
            try:
                projects.create(n, created_by=sender_open_id)
            except projects.ProjectError as exc:
                return f"创建项目「{n}」失败：{exc}"
        db.switch_user_project(sender_open_id, todo[0])
        for n in todo[1:]:
            db.add_user_project(sender_open_id, n)
        created = f"（新建：{'、'.join(missing)}）" if missing else ""
        kept = f"原项目「{current}」仍保留。" if current else ""
        return (f"✓ 已加入「{'、'.join(todo)}」{created}{already}，当前项目：{todo[0]}。{kept}"
                "用 /project 查看和切换。")

    async def applicant_name() -> str:
        return (user.get("name") or await feishu.get_user_name(sender_open_id, FEISHU_APP_ID, FEISHU_APP_SECRET)
                or sender_open_id[:8])

    # 已注册的人再加入项目：每个项目一张审批卡，角色不变
    if access.is_active_user(user) and current:
        role = user.get("role", "member")
        if missing and role != "pm":
            return f"找不到项目「{'、'.join(missing)}」。发 /start 查看可用项目。"
        name = await applicant_name()
        for n in existing:
            await _send_to_admins(feishu.build_approval_card(sender_open_id, name, role, n, joining=True),
                                  f"join request {sender_open_id} -> {n}")
        for n in missing:
            await _send_to_admins(feishu.build_project_request_card(sender_open_id, name, n, ""),
                                  f"project request {sender_open_id} -> {n}")
        asked = "、".join(f"加入「{n}」" for n in existing) + ("、" if existing and missing else "") + \
            "、".join(f"创建「{n}」" for n in missing)
        role_note = (f"角色仍是{_ROLE_ZH.get(role, role)}，变更角色请联系管理员。"
                     if role_req and role_req != role else "")
        return (f"✅ 已申请{asked}{already}，管理员批准后会通知你。"
                f"你现在的项目（{'、'.join(joined)}）保留不变。{role_note}")

    # 新用户注册
    if not role_req:
        return _JOIN_USAGE
    if user.get("status") == "pending":
        return "你已有一条待审批的申请，请等待管理员处理。"
    if missing and role_req == "member":
        active = db.list_projects(active_only=True)
        options = "、".join(p["name"] for p in active if not access.is_unbound(p["name"])) or "（暂无）"
        return (f"找不到项目「{'、'.join(missing)}」。\n当前可用项目：{options}\n\n"
                "发 /start 查看详情；如需创建新项目请以 pm 角色申请：\n"
                f"/join {missing[0]} pm")
    name = await applicant_name()
    for n in missing:
        # pm 申请创建新项目：发创建审批卡片，批准时建项目并绑定
        await _send_to_admins(feishu.build_project_request_card(sender_open_id, name, n, ""),
                              f"project request {sender_open_id} -> {n}")
    if existing:
        # 写入 pending；每个项目一张审批卡，先批的成为当前项目，后批的加为另一个项目
        db.upsert_user(sender_open_id, name=name, role=role_req, project=existing[0], status="pending")
        for n in existing:
            await _send_to_admins(feishu.build_approval_card(sender_open_id, name, role_req, n),
                                  f"approval card {sender_open_id} role={role_req} project={n}")
    role_zh = _ROLE_ZH.get(role_req, role_req)
    lines = [f"✅ 申请已提交！\n角色：{role_zh}"]
    if existing:
        lines.append(f"申请加入：{'、'.join(existing)}")
    if missing:
        lines.append(f"申请创建：{'、'.join(missing)}（项目尚不存在，批准后自动创建并绑定）")
    return "\n".join(lines) + "\n\n等待管理员审批，批准后会收到通知。"


def _handle_project_switch(text: str, sender_open_id: str, user: dict) -> str:
    """/project [项目名]：查看自己加入的项目，或在其间切换当前项目（命令、菜单和对话的默认项目）。"""
    joined = access.projects_of(user)
    current = user.get("project") or ""
    target = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
    if not target:
        if not joined:
            return _UNBOUND_REPLY
        return (f"你的项目：{'、'.join(joined)}\n当前项目：{current or '无'}\n"
                "切换当前项目：/project 项目名。对话中也可以直接说明要查哪个项目。")
    if target == current:
        return f"当前项目已是「{target}」。"
    if target not in joined:
        return (f"你没有加入项目「{target}」。你的项目：{'、'.join(joined) or '无'}。"
                "需要加入新项目请联系管理员。")
    db.switch_user_project(sender_open_id, target)
    return f"✓ 当前项目已切换为「{target}」，之后的命令、菜单和对话默认使用该项目。"


def _handle_leave(sender_open_id: str, user: dict) -> str:
    """处理 /leave：用户退出当前项目绑定。"""
    role = user.get("role", "unknown")
    if role == "super_admin":
        return "管理员无需退出项目，项目绑定不适用于管理员角色。"
    if role == "unknown" or user.get("status") != "active":
        return "你尚未加入任何项目，无需退出。"
    project = user.get("project", "")
    if not project:
        return "你当前没有绑定任何项目。"
    others = [p for p in access.projects_of(user) if p != project]
    if others:
        # 还负责其他项目：退出当前项目，切到下一个，角色不变
        projects.leave(sender_open_id, project)
        return f"✅ 已退出项目「{project}」，当前项目切换为「{others[0]}」。你仍在：{'、'.join(others)}。"
    db.update_user(sender_open_id, project="", role="member")
    name = user.get("name", sender_open_id[:8])
    return (f"✅ 已退出项目「{project}」。\n"
            f"角色已变更为普通成员，AI 对话仍可继续使用。\n"
            f"如需加入新项目，发 /start 查看可用项目列表。")


async def _clarify_and_respond(chat_id: str, sender_oid: str, user: dict,
                               project: str | None, user_text: str, *, chat_type: str = "group",
                               question_id: int | None = None):
    """用户回答了澄清问题后，用同一个 Agent 循环继续作答。"""
    try:
        await _agent_turn(chat_id, chat_type, user, project, user_text, question_id)
    except Exception:
        log.exception("_clarify_and_respond error chat_id=%s", chat_id)


async def _extract_and_card(chat_id: str, text: str, project: str = "默认"):
    return  # Replaced by ===SUGGESTIONS=== flow in AI response
    try:
        items = await ai_client.extract_facts(text)
        if not items:
            return
        enriched = []
        for item in items:
            similar = db.find_similar_fact(item["type"], item["content"])
            if similar:
                enriched.append({
                    **item,
                    "action": "update",
                    "fact_id": similar["id"],
                    "fact_title": similar["title"],
                    "project": project,
                })
            else:
                enriched.append({**item, "action": "new", "project": project})
        existing = db.get_pending_commands(chat_id)
        fact_suggestions = []
        for item in enriched[:10]:
            title = "更新知识库条目" if item.get("action") == "update" else "新增知识库条目"
            desc = (f"目标：#{item.get('fact_id')}《{item.get('fact_title','')}》"
                    if item.get("action") == "update"
                    else f"类型：{item.get('type','knowledge')}")
            fact_suggestions.append({
                "suggestion_kind": "fact",
                "title": title,
                "description": desc,
                "command_type": "fact",
                "status": "pending",
                "fact_item": item,
            })
        merged = existing + fact_suggestions
        db.save_pending_commands(chat_id, merged)
        # Avoid duplicate cards: if command suggestions already produced a card in this turn,
        # only merge data into pending list and do not send a second card here.
        if existing:
            return
        sent = await feishu.send_command_confirm_card(chat_id, merged, FEISHU_APP_ID, FEISHU_APP_SECRET)
        if not sent:
            await feishu.send_reply(
                chat_id,
                "检测到可保存的知识条目，但确认卡片发送失败。请回复“保存”直接入库，或稍后重试。",
                FEISHU_APP_ID, FEISHU_APP_SECRET,
            )
    except Exception:
        log.exception("extract_and_card error")


async def _extract_todos_and_card(chat_id: str, text: str, project: str = "默认"):
    return  # Replaced by ===SUGGESTIONS=== flow in AI response
    try:
        todos = await ai_client.extract_todo_intent(text)
        if not todos:
            return
        for t in todos:
            t["project"] = project
        db.save_pending_todos(chat_id, todos)
        sent = await feishu.send_todo_confirm_card(chat_id, todos, FEISHU_APP_ID, FEISHU_APP_SECRET)
        if not sent:
            await feishu.send_reply(
                chat_id,
                "检测到待办建议，但确认卡片发送失败。请回复“保存”直接入库，或稍后重试。",
                FEISHU_APP_ID, FEISHU_APP_SECRET,
            )
    except Exception:
        log.exception("extract_todos_and_card error")


# ── Todo 命令（PM / 管理员）─────────────────────────────────


def _handle_todo(text: str, project: str | None = "默认") -> str:
    import re
    rest = text[len("/todo"):].strip()
    if not rest or rest.lower() == "help":
        return _TODO_HELP

    parts = rest.split()
    sub = parts[0].lower()

    if sub == "list":
        filter_type = parts[1].lower() if len(parts) > 1 else ""
        if filter_type == "all":
            rows = db.list_todos(status=None, project=project)
        elif filter_type in ("risk", "plan") and len(parts) > 2:
            try:
                bind_id = int(parts[2])
            except ValueError:
                return "ID 必须是数字"
            if filter_type == "risk":
                rows = db.list_todos(status=None, source_fact_id=bind_id, project=project)
            else:
                rows = db.list_todos(status=None, plan_id=bind_id, project=project)
        else:
            rows = db.list_todos(status="open", project=project)
        return feishu.build_todo_list_card([dict(r) for r in rows])

    if sub == "done" and len(parts) >= 2 and parts[1].isdigit():
        tid = int(parts[1])
        todo = db.get_todo(tid)
        if not todo:
            return f"找不到待办 #T{tid}"
        db.update_todo(tid, status="done")
        return f"✅ #T{tid} 已完成：{todo['title']}"

    if sub == "cancel" and len(parts) >= 2 and parts[1].isdigit():
        tid = int(parts[1])
        todo = db.get_todo(tid)
        if not todo:
            return f"找不到待办 #T{tid}"
        db.update_todo(tid, status="cancelled")
        return f"↩ #T{tid} 已取消：{todo['title']}"

    if sub == "show" and len(parts) >= 2:
        if not parts[1].isdigit():
            return "ID 必须是数字"
        tid = int(parts[1])
        todo = db.get_todo(tid)
        if not todo:
            return f"找不到待办 #T{tid}"
        todo = dict(todo)
        source_fact = db.get_fact(todo["source_fact_id"]) if todo.get("source_fact_id") else None
        plan_fact = db.get_fact(todo["plan_id"]) if todo.get("plan_id") else None
        return feishu.build_todo_show_card(
            todo,
            dict(source_fact) if source_fact else None,
            dict(plan_fact) if plan_fact else None,
        )

    if sub == "update" and len(parts) >= 3:
        if not parts[1].isdigit():
            return "ID 必须是数字"
        tid = int(parts[1])
        todo = db.get_todo(tid)
        if not todo:
            return f"找不到待办 #T{tid}"
        field = parts[2].lower()
        allowed_fields = {"title", "body", "priority", "owner", "due_date"}
        if field not in allowed_fields:
            return f"可更新字段：title|body|priority|owner|due_date"
        value = " ".join(parts[3:]) if len(parts) > 3 else ""
        if not value:
            return "请提供要更新的值"
        if field == "priority" and value not in ("high", "medium", "low"):
            return "priority 只能是 high|medium|low"
        db.update_todo(tid, **{field: value})
        return f"✓ 已更新 #T{tid}.{field} = {value}"

    # 新建待办：支持末尾 "risk N" 或 "plan N" 绑定
    content = rest
    source_fact_id = None
    plan_id = None
    m = re.search(r'\s+(risk|plan)\s+(\d+)\s*$', content, re.IGNORECASE)
    if m:
        btype = m.group(1).lower()
        bid   = int(m.group(2))
        content = content[:m.start()].strip()
        if btype == "risk":
            source_fact_id = bid
        else:
            plan_id = bid

    if not content:
        return "请输入待办内容"

    tid = db.add_todo(content, source_fact_id=source_fact_id, plan_id=plan_id, project=project)
    suffix = (f"（关联 risk#{source_fact_id}）" if source_fact_id
              else f"（挂载到 milestone#{plan_id}）" if plan_id
              else "")
    return f"✓ 已新增待办 #T{tid}：{content}{suffix}"


# ── 管理员 async 命令（需要 AI 调用）────────────────────────

async def _handle_admin_fact_decompose(text: str, chat_id: str = "", requested_by: str = "") -> str:
    parts = text.split(None, 4)
    if len(parts) < 4 or not parts[3].isdigit():
        return "用法：/admin fact decompose [ID]"
    fact_id = int(parts[3])
    fact = db.get_fact(fact_id)
    if not fact:
        return f"找不到 fact #{fact_id}"
    if fact["dimension"] != "risk":
        return f"#{fact_id} 不是风险类型（dimension={fact['dimension']}），仅支持分解 risk/issue/blocker/dependency"
    todos = await ai_client.decompose_risk(fact)
    if not todos:
        return "AI 未能分解出待办事项，请检查条目内容是否足够具体"
    # 标记来源 fact，以便确认后写入时保留追溯关系
    project = fact.get("project", "默认")
    for t in todos:
        t["source_fact_id"] = fact_id
        t["project"] = project
    if chat_id:
        card = await asyncio.to_thread(
            candidates.submit, chat_id, project, requested_by, [{**t, "kind": "new_todo"} for t in todos])
        if not card:
            return "拆出的条目都不完整，没有生成待审建议。"
        await feishu.send_reply(chat_id, card, FEISHU_APP_ID, FEISHU_APP_SECRET)
        return (f"已为 #{fact_id}《{fact['title'][:20]}》拆出 {len(todos)} 条待审建议（新增待办），"
                "在卡片上点「入库」后才成为待办。")
    # 无 chat_id 时直接入库（兜底，正常不会走到这里）
    saved: list[tuple[int, str]] = []
    for t in todos:
        tid = db.add_todo(
            t["title"],
            body=t.get("body", ""),
            priority=t.get("priority", "medium"),
            owner=t.get("owner", ""),
            source_fact_id=fact_id,
            source="ai",
            project=project,
        )
        saved.append((tid, t["title"]))
    lines = [f"已从 #{fact_id}《{fact['title']}》分解 {len(saved)} 条待办："]
    for tid, title in saved:
        lines.append(f"  #T{tid} {title}")
    return "\n".join(lines)


def _strip_action_command_lines(text: str) -> str:
    """Hide raw action commands from AI visible reply; keep them for card extraction only."""
    kept: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        normalized = re.sub(r"^[-*\d\.\)\s]+", "", s)
        if normalized.startswith("[AUTO]"):
            normalized = normalized[len("[AUTO]"):].strip()
        if normalized.startswith(("/todo", "/risk", "/admin")):
            continue
        kept.append(line)
    out = "\n".join(kept).strip()
    return out or "我已整理出待处理建议，请在确认卡片中逐条处理。"


async def _run_review_and_broadcast(mode: str | None = None, project: str = "") -> tuple[str | None, int, int]:
    """单项目洗盘并广播报告给管理员 + 该项目 PM。
    返回 (full_report, merge_count, action_count)。
    """
    effective_mode = mode or _get_review_mode()
    report = await _build_and_save_review(effective_mode, project)
    if not report:
        return None, 0, 0
    proj_pm_ids = _get_project_pm_ids(project)
    recipients = set(ADMIN_OPEN_IDS) | proj_pm_ids
    await _send_review_to_recipients(recipients, _strip_merge_candidates_json(report))
    review_items = _collect_review_suggestion_items(report, project)
    merge_count  = sum(1 for x in review_items if x["kind"] == "merge_fact")
    action_count = sum(1 for x in review_items if x["kind"] == "review_action")
    if effective_mode != _REVIEW_MODE_DIRECT:
        await _send_review_suggestion_cards({project: review_items})
    return report, merge_count, action_count


async def _run_review_all_projects(mode: str | None = None) -> list[tuple[str, str | None, int, int]]:
    """管理员：遍历所有活跃项目逐一洗盘。
    建议卡片按 access.review_projects 只发本人可审的项目。
    返回 [(project_name, report, merge_count, action_count), ...]。
    """
    effective_mode = mode or _get_review_mode()
    projects = db.list_projects(active_only=True)

    pm_by_project = _pm_ids_by_project(projects)

    results: list[tuple[str, str | None, int, int]] = []
    items_by_project: dict[str, list[dict]] = {}

    for proj in projects:
        name = proj["name"]
        report = await _build_and_save_review(effective_mode, name)
        if not report:
            results.append((name, None, 0, 0))
            continue

        proj_pm_ids = pm_by_project.get(name, set())
        recipients = set(ADMIN_OPEN_IDS) | proj_pm_ids
        await _send_review_to_recipients(recipients, _strip_merge_candidates_json(report))

        items = _collect_review_suggestion_items(report, name)
        merge_count  = sum(1 for x in items if x["kind"] == "merge_fact")
        action_count = sum(1 for x in items if x["kind"] == "review_action")
        results.append((name, report, merge_count, action_count))

        if effective_mode != _REVIEW_MODE_DIRECT and items:
            items_by_project[name] = items

    # 建议卡片发本人可审的项目（PM 的项目 / 管理员加入的项目），一人一张、项目混排时每条注明项目
    if effective_mode != _REVIEW_MODE_DIRECT:
        await _send_review_suggestion_cards(items_by_project)

    return results


def _review_all_summary(results: list[tuple[str, str | None, int, int]], mode: str) -> str:
    done = [r[0] for r in results if r[1] is not None]
    if not done:
        return "当前没有 active 项目信息条目，未生成洗盘报告。"
    total_merge  = sum(r[2] for r in results)
    total_action = sum(r[3] for r in results)
    suffix = _review_run_suffix(mode, total_merge, total_action)
    return (
        f"✓ 已完成 AI 洗盘（{_review_mode_label(mode)}），"
        f"共 {len(done)} 个项目：{'、'.join(done)}，"
        f"报告已发送给各项目相关人员。{suffix}"
    )


async def _handle_review_run(text: str, project: str | None = None, user_role: str = "pm") -> str:
    """PM/管理员均可用：/review run [report|direct]"""
    mode_args = text.split()[2:]  # 跳过 /review run
    mode = _get_review_mode()
    if mode_args:
        requested = _normalize_review_mode(mode_args[0])
        if not requested:
            return "模式只能是 report/仅报告 或 direct/直接清洗"
        mode = requested

    if user_role == "super_admin":
        results = await _run_review_all_projects(mode)
        return _review_all_summary(results, mode)
    else:
        if not project:
            return "您当前未绑定项目，无法执行洗盘。请先绑定项目或联系管理员。"
        report, merge_count, action_count = await _run_review_and_broadcast(mode, project)
        if not report:
            return f"项目「{project}」当前没有 active 信息条目，未生成洗盘报告。"
        suffix = _review_run_suffix(mode, merge_count, action_count)
        return f"✓ 已完成「{project}」AI 洗盘（{_review_mode_label(mode)}），报告已发送给相关人员。{suffix}"


async def _handle_admin_review_run(text: str, chat_id: str = "") -> str:
    # text 形如 "/admin review run" 或 "/admin review run report"
    mode_args = text.split()[3:]  # 跳过 /admin review run
    mode = _get_review_mode()
    if mode_args:
        requested = _normalize_review_mode(mode_args[0])
        if not requested:
            return "模式只能是 report/仅报告 或 direct/直接清洗"
        mode = requested

    results = await _run_review_all_projects(mode)
    return _review_all_summary(results, mode).replace("AI 洗盘", "手动 AI 洗盘", 1)


async def _run_status_single(project: str) -> str | None:
    """单项目状态汇报：生成并保存，返回状态文本（失败返回 None）。"""
    try:
        status_text = await ai_client.generate_project_status(project)
        db.save_morning_status(status_text, project)
        return status_text
    except Exception:
        log.exception("status generation failed for project %s", project)
        return None


async def _run_status_all_projects() -> list[tuple[str, str | None]]:
    """管理员：遍历所有活跃项目逐一生成状态汇报。
    返回 [(project_name, status_text_or_None), ...]。
    """
    results: list[tuple[str, str | None]] = []
    for proj in db.list_projects(active_only=True):
        name = proj["name"]
        status_text = await _run_status_single(name)
        proj_pm_ids = _get_project_pm_ids(name)
        recipients = set(ADMIN_OPEN_IDS) | proj_pm_ids
        if status_text:
            card = feishu.build_morning_report_card(
                name, status_text, None, datetime.now().strftime("%m月%d日")
            )
            for uid in recipients:
                await feishu.send_reply_to_user(uid, card, FEISHU_APP_ID, FEISHU_APP_SECRET)
        results.append((name, status_text))
    return results


async def _handle_status_run(project: str | None = None, user_role: str = "pm") -> str:
    """PM/管理员均可用：/status run"""
    if user_role == "super_admin":
        results = await _run_status_all_projects()
        done = [name for name, txt in results if txt]
        if not done:
            return "当前没有活跃项目，未生成状态汇报。"
        return (
            f"✓ 已完成项目状态汇报，共 {len(done)} 个项目：{'、'.join(done)}，"
            "结果已发送给各项目相关人员。"
        )
    else:
        if not project:
            return "您当前未绑定项目，无法生成状态汇报。请先绑定项目或联系管理员。"
        status_text = await _run_status_single(project)
        if not status_text:
            return f"项目「{project}」状态汇报生成失败，请稍后重试。"
        proj_pm_ids = _get_project_pm_ids(project)
        recipients = set(ADMIN_OPEN_IDS) | proj_pm_ids
        card = feishu.build_morning_report_card(
            project, status_text, None, datetime.now().strftime("%m月%d日")
        )
        for uid in recipients:
            await feishu.send_reply_to_user(uid, card, FEISHU_APP_ID, FEISHU_APP_SECRET)
        return f"✓ 已完成「{project}」状态汇报，结果已发送给相关人员。"


async def _handle_admin_user_approve_reject(text: str) -> str:
    """处理 /admin user approve/reject [open_id]，含飞书通知。"""
    parts = text.split()
    if len(parts) < 4:
        return "用法：/admin user approve [姓名或open_id] 或 /admin user reject [姓名或open_id]"
    sub = parts[2]  # approve or reject
    user, err = people.find_user(" ".join(parts[3:]))
    if not user:
        return err
    open_id = user["open_id"]
    name = user.get("name") or open_id[:16]

    if sub == "approve":
        if user.get("status") == "active":
            return f"{name} 已是激活状态，无需重复审批。"
        role = user.get("role", "member")
        project = user.get("project", "")
        db.update_user(open_id, status="active")
        onboarding.on_user_activated(open_id)
        role_zh = _ROLE_ZH.get(role, role)
        try:
            await feishu.send_reply_to_user(
                open_id,
                f"🎉 你的注册申请已通过！\n角色：{role_zh}\n项目：{project}\n\n"
                f"现在可以直接 @Bot 与我对话了，发 /help 查看可用命令。",
                FEISHU_APP_ID, FEISHU_APP_SECRET,
            )
        except Exception:
            log.exception("failed to notify user %s on approve", open_id)
        log.info("admin approved user %s name=%s role=%s project=%s", open_id, name, role, project)
        return f"✓ 已批准 {name} [{role_zh}·{project}]，已发送通知"

    else:  # reject
        if user.get("status") == "rejected":
            return f"{name} 的申请已是拒绝状态。"
        db.update_user(open_id, status="rejected")
        try:
            await feishu.send_reply_to_user(
                open_id,
                "很抱歉，你的注册申请已被拒绝。如有疑问请联系管理员。",
                FEISHU_APP_ID, FEISHU_APP_SECRET,
            )
        except Exception:
            log.exception("failed to notify user %s on reject", open_id)
        log.info("admin rejected user %s name=%s", open_id, name)
        return f"✓ 已拒绝 {name} 的申请，已发送通知"


def _handle_admin_review(args: list[str]) -> str:
    sub = args[0].lower() if args else ""
    current = _get_review_mode()

    if sub in ("", "status"):
        return f"当前 AI 洗盘模式：{_review_mode_label(current)}\n\n{_ADMIN_REVIEW_HELP}"

    if sub == "mode":
        if len(args) < 2:
            return f"当前 AI 洗盘模式：{_review_mode_label(current)}"
        mode = _normalize_review_mode(args[1])
        if not mode:
            return "模式只能是 report/仅报告 或 direct/直接清洗"
        db.set_setting(_REVIEW_MODE_KEY, mode)
        return f"✓ 已设置 AI 洗盘模式：{_review_mode_label(mode)}"

    return _ADMIN_REVIEW_HELP


# ── 管理员命令 ────────────────────────────────────────────

def _handle_admin(text: str, sender_open_id: str = "",
                  project: str = "默认", chat_id: str = "") -> str:
    parts = text.split(None, 4)
    cmd = parts[1].lower() if len(parts) > 1 else ""
    admin_args = text.split()[2:] if len(parts) > 2 else []

    if cmd == "list":
        blocks = db.list_blocks()
        if not blocks:
            return "暂无条目"
        lines = [
            f"#{b['id']} [{b['category']}] {b['title']}"
            f" {'✓' if b['enabled'] else '✗'} ({b['updated_at'][:10]})"
            for b in blocks
        ]
        return "\n".join(lines)

    if cmd == "add" and len(parts) >= 5:
        _, _, category, title, content = text.split(None, 4)
        bid = db.add_block(category, title, content)
        return f"✓ 已添加 ID:{bid}"

    if cmd == "update" and len(parts) >= 4:
        try:
            bid = int(parts[2])
        except ValueError:
            return "ID 必须是数字"
        content = parts[3] if len(parts) > 3 else ""
        db.update_block(bid, content)
        return f"✓ 已更新 ID:{bid}"

    if cmd == "disable" and len(parts) >= 3:
        try:
            bid = int(parts[2])
        except ValueError:
            return "ID 必须是数字"
        db.toggle_block(bid, False)
        return f"✓ 已禁用 ID:{bid}"

    if cmd == "enable" and len(parts) >= 3:
        try:
            bid = int(parts[2])
        except ValueError:
            return "ID 必须是数字"
        db.toggle_block(bid, True)
        return f"✓ 已启用 ID:{bid}"

    if cmd == "delete" and len(parts) >= 3:
        try:
            bid = int(parts[2])
        except ValueError:
            return "ID 必须是数字"
        db.delete_block(bid)
        return f"✓ 已删除 ID:{bid}"

    if cmd == "fact":
        return _handle_admin_fact(admin_args, project=project)

    if cmd == "assumption":
        return _handle_admin_assumption(admin_args)

    if cmd == "org":
        return people.command(admin_args)

    if cmd == "user":
        return _handle_admin_user(admin_args)

    if cmd == "project":
        return _handle_admin_project(admin_args, sender_open_id, chat_id)

    if cmd == "meeting":
        if admin_args[:1] != ["reindex"]:
            return "用法：/admin meeting reindex"
        return meetings.reindex_message(meetings.reindex())

    if cmd == "review":
        return _handle_admin_review(admin_args)

    if cmd == "stats":
        return _handle_admin_stats()

    if cmd == "trace":
        return _handle_admin_trace(admin_args)

    return _admin_help() + "\n\n发送 `/help` 查看当前账号的全部命令。"


def _handle_admin_trace(args: list[str]) -> str:
    """最近几轮 Agent 对话的工具调用轨迹（只含工具名、参数摘要、字符数和状态，不含正文）。"""
    try:
        limit = max(1, min(10, int(args[0]))) if args else 3
    except ValueError:
        return "用法：/admin trace [轮数，默认 3，最多 10]"
    turns = db.recent_agent_turns(limit)
    if not turns:
        return "暂无 Agent 轨迹。"
    blocks = []
    for turn in turns:
        meta = json.loads(turn["args"] or "{}")
        lines = [f"**{turn['created_at']}** · {turn['project'] or '全局'} · {turn['round']} 轮 · "
                 f"{turn['duration_ms'] / 1000:.1f}s · {turn['prompt_tokens']} tokens · {turn['status']}"]
        for call in db.get_agent_traces(turn["turn_id"]):
            if call["tool"] == "__turn__":
                continue
            prefix = "  ↳ " if call["depth"] else "- "
            lines.append(f"{prefix}R{call['round']} {call['tool']} {call['args'][:120]} → "
                         f"{call['status']} · {call['result_chars']} 字 · {call['duration_ms']}ms")
        if meta.get("reads"):
            lines.append("已读：" + "、".join(meta["reads"][:8]))
        if meta.get("fabricated"):
            lines.append("⚠️ 答复中出现未由工具返回的引用：" + "、".join(meta["fabricated"]))
        if meta.get("internal_fields"):
            lines.append("⚠️ 答复中出现内部字段名：" + "、".join(meta["internal_fields"]))
        if meta.get("hash_list_numbers"):
            lines.append("⚠️ 列表或表格中出现疑似用 # 编号：" + "、".join(meta["hash_list_numbers"]))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _handle_schedule(args: list[str], project: str | None = "默认") -> str | dict:
    sub = args[0].lower() if args else "list"

    if sub == "list":
        filter_all = len(args) > 1 and args[1].lower() == "all"
        rows = db.list_facts(type_="milestone",
                             status=None if filter_all else "active",
                             project=project)
        return feishu.build_milestone_list_card([dict(r) for r in rows])

    if sub == "show" and len(args) >= 2:
        try:
            fid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        fact = db.get_fact(fid)
        if not fact or fact.get("type") != "milestone":
            return f"找不到里程碑 #{fid}"
        open_todos = db.list_todos(status="open", plan_id=fid)
        return feishu.build_milestone_show_card(dict(fact), [dict(t) for t in open_todos])

    return _SCHEDULE_HELP


def _handle_admin_risk(args: list[str], project: str = "默认") -> str:
    sub = args[0].lower() if args else ""

    if sub == "list":
        filter_status = args[1] if len(args) > 1 else "open"
        rows = db.list_risks(status=None if filter_status == "all" else filter_status,
                             project=project)
        return feishu.build_risk_list_card([dict(r) for r in rows], filter_status)

    if sub == "show" and len(args) >= 2:
        try:
            rid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        fact = db.get_fact(rid)
        if not fact or fact.get("dimension") != "risk":
            return f"找不到风险 #{rid}"
        open_todos = db.list_todos(status="open", source_fact_id=rid)
        return feishu.build_risk_show_card(dict(fact), [dict(t) for t in open_todos])

    if sub == "close" and len(args) >= 2:
        try:
            rid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        db.update_risk(rid, status="closed")
        return f"✓ 已关闭 #{rid}"

    if sub == "reopen" and len(args) >= 2:
        try:
            rid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        db.update_risk(rid, status="open")
        return f"✓ 已重新打开 #{rid}"

    if sub == "owner" and len(args) >= 3:
        try:
            rid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        owner = " ".join(args[2:])
        db.update_risk(rid, owner=owner)
        return f"✓ 已设置 #{rid} 负责人为 {owner}"

    if sub == "add" and len(args) >= 4:
        # /risk add [type] [priority] [title] | [description]
        type_ = args[1] if args[1] in ("risk", "issue", "blocker", "dependency") else "risk"
        priority = args[2] if args[2] in ("high", "medium", "low") else "medium"
        rest = " ".join(args[3:])
        if "|" in rest:
            title, desc = rest.split("|", 1)
            title, desc = title.strip(), desc.strip()
        else:
            title, desc = rest.strip(), rest.strip()
        rid = db.add_risk(type_, title, desc, priority=priority, project=project)
        return f"✓ 已新增 #{rid} [{type_}·{priority}] {title}（{project}）"

    return _RISK_HELP


def _handle_admin_fact(args: list[str], project: str = "默认") -> str:
    sub = args[0].lower() if args else ""

    if sub == "list":
        type_filter = args[1] if len(args) > 1 and args[1] != "all" else None
        status_filter = args[2] if len(args) > 2 else "active"
        if len(args) > 1 and args[1] == "all":
            status_filter = None
        # admin list 默认显示所有项目，加 project 参数时过滤
        rows = db.list_facts(type_=type_filter, status=status_filter)
        if not rows:
            return "无匹配条目"
        # 判断是否存在多个项目的数据
        projects_in_data = {r["project"] for r in rows if r["project"]}
        multi_project = len(projects_in_data) > 1
        lines = []
        for r in rows:
            label = _TYPE_LABELS.get(r["type"], r["type"])
            status = _STATUS_LABELS.get(r["status"], r["status"])
            prio = f"·{_PRIO_LABELS[r['priority']]}" if r["priority"] in _PRIO_LABELS else ""
            owner = f"（{r['owner']}）" if r["owner"] else ""
            date = r["updated_at"][:10]
            proj_tag = f"[{r['project']}]" if multi_project and r["project"] else ""
            lines.append(f"#{r['id']} {proj_tag}[{label}{prio}·{status}] {r['title']}{owner} [{date}]")
        return "\n".join(lines)

    if sub == "show" and len(args) >= 2:
        try:
            fid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        row = db.get_fact(fid)
        if not row:
            return f"找不到 #{fid}"
        label = _TYPE_LABELS.get(row["type"], row["type"])
        status = _STATUS_LABELS.get(row["status"], row["status"])
        lines = [
            f"#{row['id']} [{label}·{status}] {row['title']}",
            f"优先级：{_PRIO_LABELS.get(row['priority'], row['priority'] or '—')}",
            f"负责人：{row['owner'] or '—'}",
            f"截止：{row['due_date'] or '—'}",
            f"来源：{row['source']}",
            f"创建：{row['created_at'][:16]}  更新：{row['updated_at'][:16]}",
            "---",
            row["body"],
        ]
        return "\n".join(lines)

    if sub == "update" and len(args) >= 4:
        try:
            fid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        field = args[2].lower()
        value = " ".join(args[3:])
        allowed = {"status", "owner", "priority", "due_date", "title", "body"}
        if field not in allowed:
            return f"可更新字段：{', '.join(sorted(allowed))}"
        # 对 status 做用户友好映射
        if field == "status":
            value = {"open": "active", "closed": "resolved"}.get(value, value)
        db.update_fact(fid, **{field: value})
        return f"✓ 已更新 #{fid}.{field} = {value}"

    if sub == "archive" and len(args) >= 2:
        try:
            fid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        db.update_fact(fid, status="archived")
        return f"✓ 已归档 #{fid}"

    if sub == "delete" and len(args) >= 2:
        try:
            fid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        db.delete_fact(fid)
        return f"✓ 已删除 #{fid}"

    if sub == "add" and len(args) >= 3:
        type_ = args[1]
        rest = " ".join(args[2:])
        if "|" in rest:
            title, body = rest.split("|", 1)
            title, body = title.strip(), body.strip()
        else:
            title, body = rest.strip(), rest.strip()
        fid = db.add_fact(type_, title, body, source="manual", project=project)
        return f"✓ 已新增 #{fid} [{type_}] {title}（{project}）"

    return _ADMIN_FACT_HELP


def _handle_admin_assumption(args: list[str]) -> str:
    sub = args[0].lower() if args else ""

    if sub == "list":
        scope_filter = args[1] if len(args) > 1 else None
        rows = db.list_assumptions(scope=scope_filter)
        if not rows:
            return "暂无预设假设"
        lines = []
        for r in rows:
            scope_tag = _SCOPE_LABELS.get(r["scope"], r["scope"])
            conf_tag  = _CONF_LABELS.get(r["confidence"], r["confidence"])
            ref = f"/{r['scope_ref']}" if r["scope_ref"] else ""
            lines.append(
                f"#{r['id']} [{scope_tag}{ref}·{conf_tag}] {r['title']}"
            )
        return "\n".join(lines)

    if sub == "show" and len(args) >= 2:
        try:
            aid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        row = db.get_assumption(aid)
        if not row:
            return f"找不到 #{aid}"
        scope_tag = _SCOPE_LABELS.get(row["scope"], row["scope"])
        conf_tag  = _CONF_LABELS.get(row["confidence"], row["confidence"])
        return (
            f"#{row['id']} [{scope_tag}·{conf_tag}] {row['title']}\n"
            f"范围参考：{row['scope_ref'] or '—'}\n"
            f"创建：{row['created_at'][:16]}  更新：{row['updated_at'][:16]}\n---\n"
            f"{row['body']}"
        )

    if sub == "add" and len(args) >= 3:
        # /admin assumption add [scope] [confidence] [标题] | [正文]
        # scope: dept|project|client|global
        # confidence: universal|common|assumed
        scope_token = args[1]
        scope_ref = ""
        if "/" in scope_token:
            scope_token, scope_ref = scope_token.split("/", 1)
        scope      = scope_token if scope_token in ("dept","project","client","global") else "dept"
        confidence = args[2] if args[2] in ("universal","common","assumed") else "common"
        rest = " ".join(args[3:])
        if not rest.strip():
            return "用法：/admin assumption add [scope] [confidence] [标题] | [正文]\n例如：/admin assumption add dept common 会议纪要规则 | 所有关键决策必须记录 owner 和截止时间"
        if "|" in rest:
            title, body = rest.split("|", 1)
            title, body = title.strip(), body.strip()
        else:
            title, body = rest.strip(), rest.strip()
        # 支持 project/雅迪 这种格式指定 scope_ref
        if not title or not body:
            return "标题和正文不能为空。格式：/admin assumption add [scope] [confidence] [标题] | [正文]"
        aid = db.add_assumption(title, body, scope=scope, scope_ref=scope_ref, confidence=confidence)
        return f"✓ 已添加预设假设 #{aid} [{scope}·{confidence}] {title}"

    if sub == "update" and len(args) >= 4:
        try:
            aid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        field = args[2].lower()
        value = " ".join(args[3:])
        allowed = {"title", "body", "scope", "scope_ref", "confidence"}
        if field not in allowed:
            return f"可更新字段：{', '.join(sorted(allowed))}"
        db.update_assumption(aid, **{field: value})
        return f"✓ 已更新 #{aid}.{field}"

    if sub == "archive" and len(args) >= 2:
        try:
            aid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        db.update_assumption(aid, active=0)
        return f"✓ 已归档预设 #{aid}"

    if sub == "delete" and len(args) >= 2:
        try:
            aid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        db.delete_assumption(aid)
        return f"✓ 已删除预设 #{aid}"

    return _ADMIN_ASSUMPTION_HELP


def _handle_admin_user(args: list[str]) -> str:
    sub = args[0].lower() if args else ""

    if sub == "list":
        rows = db.list_users()
        if not rows:
            return "暂无注册用户"
        lines = []
        for r in rows:
            status_tag = {"active": "✓", "pending": "⏳", "rejected": "✗", "inactive": "—"}.get(
                r["status"], r["status"])
            role_zh = _ROLE_ZH.get(r["role"], r["role"])
            proj = f"/{r['project']}" if r["project"] else ""
            lines.append(
                f"{status_tag} {r['name'] or '(未知)'} [{role_zh}{proj}]"
                f"  {r['open_id']}  加入:{r['created_at'][:10]}"
            )
        return f"用户列表（共 {len(rows)} 人）：\n" + "\n".join(lines)

    if sub == "show" and len(args) >= 2:
        keyword = " ".join(args[1:])
        # 按 open_id 或 name 模糊查找
        rows = db.list_users()
        matches = [r for r in rows if keyword in r["open_id"] or keyword in (r["name"] or "")]
        if not matches:
            return f"找不到用户：{keyword}"
        lines = []
        for r in matches:
            lines.append(
                f"姓名：{r['name'] or '(未知)'}\n"
                f"open_id：{r['open_id']}\n"
                f"角色：{_ROLE_ZH.get(r['role'], r['role'])}\n"
                f"项目：{r['project'] or '—'}\n"
                f"状态：{r['status']}\n"
                f"注册：{r['created_at'][:16]}"
            )
        return "\n---\n".join(lines)

    if sub == "role" and len(args) >= 3:
        new_role = args[2].lower()
        if new_role not in ("pm", "member", "super_admin"):
            return "角色只能是 pm | member | super_admin"
        user, err = people.find_user(args[1])
        if not user:
            return err
        db.update_user(user["open_id"], role=new_role)
        return f"✓ 已将 {user.get('name') or user['open_id'][:16]} 的角色改为 {new_role}"

    if sub == "remove" and len(args) >= 2:
        user, err = people.find_user(" ".join(args[1:]))
        if not user:
            return err
        db.delete_user(user["open_id"])
        return f"✓ 已删除用户 {user.get('name') or user['open_id'][:16]}（{user['open_id']}）"

    if sub in ("addproject", "dropproject") and len(args) >= 3:
        return _admin_user_extra_project(sub, args[1], args[2])

    if sub == "project" and len(args) >= 3:
        new_project = args[2]
        user, err = people.find_user(args[1])
        if not user:
            return err
        open_id = user["open_id"]
        name = user.get("name") or open_id[:16]
        if new_project == "-":
            db.update_user(open_id, project="")
            return f"✓ 已清除 {name} 的项目绑定"
        proj = db.get_project_by_name(new_project)
        if not proj or not proj.get("active"):
            projects = db.list_projects(active_only=True)
            names = "、".join(p["name"] for p in projects) if projects else "（暂无）"
            return f"找不到项目「{new_project}」，当前可用：{names}"
        db.update_user(open_id, project=new_project)
        return f"✓ 已将 {name} 的项目绑定改为「{new_project}」"

    return _ADMIN_USER_HELP


def _admin_user_extra_project(sub: str, who: str, project_name: str) -> str:
    """/admin user addproject|dropproject：一人负责多个项目。当前项目仍由 /admin user project 设置。"""
    user, err = people.find_user(who)
    if not user:
        return err
    open_id = user["open_id"]
    name = user.get("name") or open_id[:16]
    if sub == "addproject":
        proj = db.get_project_by_name(project_name)
        if not proj or not proj.get("active") or access.is_unbound(project_name):
            names = "、".join(p["name"] for p in db.list_projects(active_only=True)
                             if not access.is_unbound(p["name"])) or "（暂无）"
            return f"找不到项目「{project_name}」，当前可用：{names}"
        projects.join(open_id, project_name)
    else:
        projects.leave(open_id, project_name)
    joined = access.projects_of(db.get_user(open_id))
    return f"✓ {name} 现在的项目：{'、'.join(joined) or '无'}（当前：{(db.get_user(open_id) or {}).get('project') or '无'}）"


def _handle_admin_project(args: list[str], sender_open_id: str = "", chat_id: str = "") -> str:
    sub = args[0].lower() if args else ""

    if sub == "list":
        rows = db.list_projects(active_only=False)
        if not rows:
            return "暂无项目"
        bindings = {b["project"]: b["chat_id"] for b in db.list_chat_bindings()}
        lines = []
        for r in rows:
            status = "✓" if r["active"] else "✗"
            bound = f"（已绑群聊）" if r["name"] in bindings else ""
            desc = f"（{r['description']}）" if r["description"] else ""
            aliases = f" [别名：{r['aliases']}]" if r.get("aliases") else ""
            lines.append(f"#{r['id']} {status} {r['name']}{desc}{aliases}{bound}")
        return "\n".join(lines)

    if sub == "add" and len(args) >= 2:
        rest = " ".join(args[1:])
        if "|" in rest:
            name, desc = rest.split("|", 1)
            name, desc = name.strip(), desc.strip()
        else:
            name, desc = rest.strip(), ""
        try:
            pid = projects.create(name, description=desc, created_by=sender_open_id)
            return f"✓ 已创建项目 #{pid}「{name}」"
        except projects.ProjectError as exc:
            return f"创建失败：{exc}"

    if sub == "close" and len(args) >= 2:
        try:
            pid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        db.update_project(pid, active=0)
        return f"✓ 项目 #{pid} 已关闭"

    if sub == "open" and len(args) >= 2:
        try:
            pid = int(args[1])
        except ValueError:
            return "ID 必须是数字"
        target = db.get_project(pid)
        if target and access.is_unbound(target["name"]):
            return f"「{target['name']}」是未绑定用户的保留项目，已永久关闭，不能重新开启。"
        db.update_project(pid, active=1)
        return f"✓ 项目 #{pid} 已重新开启"

    if sub == "alias" and len(args) >= 2:
        rest = args[1:]
        project = None
        alias_parts: list[str] = []
        for split_at in range(len(rest), 0, -1):
            candidate = " ".join(rest[:split_at])
            found = db.get_project_by_name(candidate)
            if found:
                project = found
                alias_parts = rest[split_at:]
                break
        if not project:
            return f"找不到项目「{' '.join(rest)}」。用 /admin project list 查看项目名。"
        aliases = []
        if alias_parts:
            aliases = [item.strip() for item in " ".join(alias_parts).split(",") if item.strip()]
        aliases = list(dict.fromkeys(aliases))
        db.update_project(project["id"], aliases=",".join(aliases))
        if aliases:
            return f"✓ 项目「{project['name']}」的别名已设为：{'、'.join(aliases)}"
        return f"✓ 已清空项目「{project['name']}」的别名"

    if sub == "bind" and len(args) >= 2:
        # /admin project bind [项目名]  — 绑定当前 chat 到项目
        proj_name = " ".join(args[1:])
        proj = db.get_project_by_name(proj_name)
        if not proj or not proj["active"]:
            projs = db.list_projects(active_only=True)
            names = "、".join(p["name"] for p in projs)
            return f"找不到项目「{proj_name}」，当前项目：{names}"
        if not chat_id:
            return "无法获取当前群聊 ID，请在群聊中使用此命令"
        db.set_chat_binding(chat_id, proj_name)
        db.clear_history(chat_id)
        return f"✓ 当前群聊已绑定到项目「{proj_name}」\n已自动清除本群对话历史，避免旧项目上下文干扰。"

    if sub == "unbind":
        if not chat_id:
            return "无法获取当前群聊 ID"
        db.delete_chat_binding(chat_id)
        return "✓ 当前群聊的项目绑定已解除"

    if sub == "bindings":
        rows = db.list_chat_bindings()
        if not rows:
            return "暂无群聊绑定"
        return "\n".join(f"{r['chat_id']} → {r['project']}" for r in rows)

    return _ADMIN_PROJECT_HELP


def _handle_admin_stats() -> str:
    stats = db.get_system_stats()
    # 用户统计
    user_summary: dict[str, dict] = {}
    for r in stats["users"]:
        role = r["role"]
        status = r["status"]
        if role not in user_summary:
            user_summary[role] = {}
        user_summary[role][status] = r["cnt"]
    user_lines = []
    for role in ("super_admin", "pm", "member", "pending"):
        if role in user_summary:
            statuses = user_summary[role]
            active = statuses.get("active", 0)
            pending = statuses.get("pending", 0)
            role_zh = _ROLE_ZH.get(role, role)
            s = f"  {role_zh}：{active} 人"
            if pending:
                s += f"（{pending} 待审批）"
            user_lines.append(s)
    # facts 统计
    fact_summary = {r["type"]: r["cnt"] for r in stats["facts"]}
    risk_cnt = sum(fact_summary.get(t, 0) for t in ("risk", "issue", "blocker", "dependency"))
    # todos 统计
    todo_summary = {r["status"]: r["cnt"] for r in stats["todos"]}
    lines = [
        "=== 系统统计 ===",
        f"项目数：{stats['project_count']} 个（活跃）",
        "用户：",
        *user_lines,
        f"知识库（active）：{sum(fact_summary.values())} 条",
        f"  风险/问题：{risk_cnt} | 里程碑：{fact_summary.get('milestone', 0)}"
        f" | 决策：{fact_summary.get('decision', 0)} | 知识：{fact_summary.get('knowledge', 0)}",
        f"待办：open {todo_summary.get('open', 0)} | done {todo_summary.get('done', 0)}"
        f" | cancelled {todo_summary.get('cancelled', 0)}",
        f"最近洗盘：{stats['last_review']}",
        f"会话：{stats['conv_chat_count']} 个会话 / {stats['conv_msg_count']} 条消息",
    ]
    return "\n".join(lines)


_SCHEDULE_HELP = (
    "**里程碑**\n\n"
    "- `/schedule` 或 `/schedule list` 查看进行中的里程碑\n"
    "- `/schedule list all` 查看全部里程碑\n"
    "- `/schedule show [ID]` 查看里程碑详情和关联待办\n"
    "- `/schedule help` 查看用法"
)
_RISK_HELP = (
    "**风险和问题**\n\n"
    "- `/risk` 或 `/risk help` 查看用法\n"
    "- `/risk list [open|closed|archived|all]` 按状态查看，默认 `open`，`resolved` 等同于 `closed`\n"
    "- `/risk show [ID]` 查看正文和关联待办\n"
    "- `/risk close [ID]` 关闭风险\n"
    "- `/risk reopen [ID]` 重开风险\n"
    "- `/risk owner [ID] [姓名]` 设置负责人\n"
    "- `/risk add [类型] [优先级] [标题] [| 描述]` 新增风险\n"
    "  类型可用 `risk|issue|blocker|dependency`，优先级可用 `high|medium|low`"
)
_TODO_HELP = (
    "**待办事项**\n\n"
    "- `/todo` 或 `/todo help` 查看用法\n"
    "- `/todo list` 查看进行中的待办\n"
    "- `/todo list all` 查看全部待办\n"
    "- `/todo list risk [ID]` 查看风险关联的待办\n"
    "- `/todo list plan [ID]` 查看里程碑关联的待办\n"
    "- `/todo show [ID]` 查看待办详情\n"
    "- `/todo [内容]` 新建独立待办\n"
    "- `/todo [内容] risk [ID]` 新建待办并关联风险\n"
    "- `/todo [内容] plan [ID]` 新建待办并关联里程碑\n"
    "- `/todo update [ID] [字段] [值]` 更新 `title|body|priority|owner|due_date`，"
    "优先级可用 `high|medium|low`\n"
    "- `/todo done [ID]` 标记完成\n"
    "- `/todo cancel [ID]` 取消待办\n\n"
    "AI 提出的新待办先进收件箱（`/inbox`），入库后才出现在这里。"
)
_REVIEW_HELP = (
    "**AI 洗盘**\n\n"
    "- `/review` 或 `/review help` 查看用法\n"
    "- `/review run [report|direct]` 立即洗盘。省略模式沿用当前设置，"
    "`report` 仅报告，`direct` 直接清洗。PM 执行当前项目，管理员执行所有活跃项目\n"
    "- `report` 也可写作 `report_only`、`only_report` 或 `仅报告`，"
    "`direct` 也可写作 `direct_cleanup`、`cleanup` 或 `直接清洗`"
)
_STATUS_HELP = (
    "**项目状态汇报**\n\n"
    "- `/status` 或 `/status help` 查看用法\n"
    "- `/status run` 立即生成项目状态汇报并发送给相关管理员和 PM。"
    "PM 执行当前项目，管理员执行所有活跃项目"
)
_ADMIN_USER_HELP = (
    "**用户管理**\n\n"
    "- `/admin user` 查看用法\n"
    "- `/admin user list` 列出所有用户\n"
    "- `/admin user show [姓名或open_id]` 查看用户详情\n"
    "- `/admin user role [姓名或open_id] [pm|member|super_admin]` 修改角色\n"
    "- `/admin user project [姓名或open_id] [项目名|-]` 修改当前项目绑定，`-` 清除绑定\n"
    "- `/admin user addproject [姓名或open_id] [项目名]` 让此人再负责一个项目（一人多项目）\n"
    "- `/admin user dropproject [姓名或open_id] [项目名]` 移出一个项目\n"
    "- `/admin user approve [姓名或open_id]` 批准申请并通知用户\n"
    "- `/admin user reject [姓名或open_id]` 拒绝申请并通知用户\n"
    "- `/admin user remove [姓名或open_id]` 删除用户；同名多人时需用 open_id"
)
_ADMIN_PROJECT_HELP = (
    "**项目和群聊绑定**\n\n"
    "- `/admin project` 查看用法\n"
    "- `/admin project list` 列出所有项目\n"
    "- `/admin project add [名称] [| 描述]` 创建项目\n"
    "- `/admin project close [ID]` 关闭项目\n"
    "- `/admin project open [ID]` 重新开启项目\n"
    "- `/admin project alias [项目名] [别名1,别名2]` 设置别名；不带别名表示清空\n"
    "- `/admin project bind [项目名]` 绑定当前群聊并清除本群会话历史和文件任务\n"
    "- `/admin project unbind` 解除当前群聊绑定\n"
    "- `/admin project bindings` 查看所有群聊绑定"
)
_ADMIN_FACT_HELP = (
    "**项目台账**\n\n"
    "- `/admin fact` 查看用法\n"
    "- `/admin fact list [类型] [active|resolved|archived]` 列出台账，默认 `active`\n"
    "- `/admin fact list all` 列出所有状态的条目\n"
    "- `/admin fact show [ID]` 查看完整条目\n"
    "- `/admin fact update [ID] [字段] [值]` 更新 `status|owner|priority|due_date|title|body`。"
    "状态 `open` 等同于 `active`，`closed` 等同于 `resolved`\n"
    "- `/admin fact archive [ID]` 归档条目\n"
    "- `/admin fact delete [ID]` 删除条目\n"
    "- `/admin fact add [类型] [标题] [| 正文]` 新增条目。常用类型包括 "
    "`risk|issue|blocker|dependency|milestone|decision|team|client|knowledge|process|org`\n"
    "- `/admin fact decompose [ID]` 用 AI 将风险拆成待审建议（新增待办），在卡片上入库后成为待办"
)
_ADMIN_REVIEW_HELP = (
    "**洗盘管理**\n\n"
    "- `/admin review`、`/admin review status` 或 `/admin review mode` 查看当前模式\n"
    "- `/admin review mode [report|direct]` 修改默认洗盘模式\n"
    "- `/admin review run [report|direct]` 立即洗盘所有活跃项目，模式同 `/review run`"
)
_ADMIN_ASSUMPTION_HELP = (
    "**预设假设**\n\n"
    "- `/admin assumption` 查看用法\n"
    "- `/admin assumption list [dept|project|client|global]` 列出预设假设\n"
    "- `/admin assumption show [ID]` 查看详情\n"
    "- `/admin assumption add [范围] [置信度] [标题] [| 正文]` 新增预设。"
    "范围可用 `dept|project|client|global`，可用 `project/项目名` 指定范围参考。"
    "置信度可用 `universal|common|assumed`\n"
    "- `/admin assumption update [ID] [字段] [值]` 更新 `title|body|scope|scope_ref|confidence`\n"
    "- `/admin assumption archive [ID]` 归档预设\n"
    "- `/admin assumption delete [ID]` 删除预设"
)
_ADMIN_BLOCK_HELP = (
    "**旧版知识条目命令**\n\n"
    "- `/admin list` 列出条目\n"
    "- `/admin add [类别] [标题] [正文]` 新增条目，标题使用单个词\n"
    "- `/admin update [ID] [正文]` 更新正文，正文使用单个词\n"
    "- `/admin disable [ID]` 禁用条目\n"
    "- `/admin enable [ID]` 启用条目\n"
    "- `/admin delete [ID]` 删除条目"
)
_ADMIN_MEETING_HELP = (
    "**会议索引管理**\n\n"
    "- `/admin meeting reindex` 从原件重建会议索引，跳过有效原件缺失或无法解析的会议"
)


def _admin_help() -> str:
    system = (
        "**管理员命令**\n\n"
        "- `/admin` 或 `/admin help` 查看管理命令\n"
        "- `/admin stats` 查看系统统计\n"
        "- `/admin trace [轮数]` 查看最近的 AI 工具调用轨迹，默认 3 轮，最多 10 轮"
    )
    return "\n\n".join((system, _ADMIN_USER_HELP, _ADMIN_PROJECT_HELP, _ADMIN_MEETING_HELP,
                        _ADMIN_FACT_HELP, _ADMIN_REVIEW_HELP, _ADMIN_ASSUMPTION_HELP,
                        people.ORG_HELP, _ADMIN_BLOCK_HELP))


def _help_text(role: str, status: str) -> str:
    """完整命令帮助（/help 和快捷菜单「使用帮助」共用），由命令表生成。"""
    return commands.help_text({"role": role, "status": status})


# ── 命令表 ──────────────────────────────────────────────
# 每个斜杠命令在这里登记一次：分发、权限、私聊限制、/help、未知命令和子命令打错时的建议都读这张表
# （见 commands.py）。登记顺序就是 /help 的顺序；帮助块标题相同的相邻命令在 /help 里合成一节。
# subcommands 要和帮助块里写的 `/命令 子命令` 一致（tests/test_commands.py 会检查）。

_ACCOUNT_HELP = "**账号和帮助**\n\n"
_NOTES_HELP = "**笔记和定时任务**\n\n"


@commands.command("start", level=commands.PUBLIC, takes_args=False, summary="查看可加入的项目",
                  help=_ACCOUNT_HELP + "- `/start` 查看可加入的项目")
async def _cmd_start(inv: commands.Invocation):
    return _register_text()


def _join_help(role: str) -> str:
    lines = ["- `/join 项目名 [项目名…] [pm|member]` 申请加入一个或多个项目（已注册的人只需 `/join 项目名`，原项目保留）"]
    if role == "super_admin":
        lines.append("- `/join 项目名 [项目名…]` 管理员直接加入，第一个设为当前项目（原项目保留）")
    return _ACCOUNT_HELP + "\n".join(lines)


@commands.command("join", level=commands.PUBLIC, free_text=True, summary="申请加入一个或多个项目", help=_join_help)
async def _cmd_join(inv: commands.Invocation):
    return await _handle_join(inv.text, inv.open_id, inv.user)


@commands.command("version", level=commands.PUBLIC, takes_args=False, summary="查看当前版本",
                  help=_ACCOUNT_HELP + "- `/version` 查看当前版本")
async def _cmd_version(inv: commands.Invocation):
    return f"pm-assist v{_VERSION}"


@commands.command("help", level=commands.PUBLIC, free_text=True, summary="查看当前账号可用的命令",
                  help=_ACCOUNT_HELP + "- `/help [命令]` 查看当前账号可用的命令，或某个命令的用法（如 `/help todo`）")
async def _cmd_help(inv: commands.Invocation):
    if inv.args:
        return commands.help_for(inv.args[0], inv.user)
    return commands.help_text(inv.user)


@commands.command("leave", level=commands.ACTIVE, takes_args=False, summary="退出当前项目",
                  help=lambda role: "" if role == "super_admin" else (
                      _ACCOUNT_HELP + "- `/leave` 退出当前项目（还负责其他项目时切到下一个，否则角色变为普通成员）"))
async def _cmd_leave(inv: commands.Invocation):
    return _handle_leave(inv.open_id, inv.user)


@commands.command("project", level=commands.ACTIVE, free_text=True, summary="查看或切换当前项目",
                  help=_ACCOUNT_HELP + "- `/project [项目名]` 查看自己加入的项目，或切换当前项目")
async def _cmd_project(inv: commands.Invocation):
    return _handle_project_switch(inv.text, inv.open_id, inv.user)


def _clear_chat(chat_id: str):
    db.clear_history(chat_id)
    _clear_all_pending_confirmations(chat_id)
    db.clear_pending_clarify(chat_id)


@commands.command("clear", level=commands.ACTIVE, takes_args=False, summary="清除当前会话历史",
                  help="**会话**\n\n"
                       "- 私聊可直接发消息与 AI 对话\n"
                       "- `/clear` 清除当前会话历史、待确认项和后台文件任务（待审建议不受影响，仍在收件箱 `/inbox` 里）")
async def _cmd_clear(inv: commands.Invocation):
    await asyncio.to_thread(_clear_chat, inv.chat_id)
    return "对话历史已清除。"


@commands.command("schedule", level=commands.ACTIVE, summary="查看里程碑", help=_SCHEDULE_HELP,
                  subcommands=("list", "show"), needs_bound_project=True)
async def _cmd_schedule(inv: commands.Invocation):
    return _handle_schedule(inv.args, project=inv.project)


@commands.command("risk", level=commands.STAFF, summary="风险和问题：查看、新增、关闭", help=_RISK_HELP,
                  subcommands=("list", "show", "close", "reopen", "owner", "add"), needs_bound_project=True)
async def _cmd_risk(inv: commands.Invocation):
    return _handle_admin_risk(inv.args, project=inv.project)


@commands.command("todo", level=commands.STAFF, summary="待办：查看、新建、更新、标记完成", help=_TODO_HELP,
                  subcommands=("list", "show", "update", "done", "cancel"), free_text=True,
                  needs_bound_project=True)
async def _cmd_todo(inv: commands.Invocation):
    return _handle_todo(inv.text, project=inv.project)


@commands.command("review", level=commands.STAFF, summary="AI 洗盘", help=_REVIEW_HELP,
                  subcommands=("run",), needs_bound_project=True)
async def _cmd_review(inv: commands.Invocation):
    if inv.args[:1] and inv.args[0].lower() == "run":
        await feishu.send_reply(inv.chat_id, "开始 AI 洗盘，完成后会发送报告。", FEISHU_APP_ID, FEISHU_APP_SECRET)
        return await _handle_review_run(inv.text, project=inv.project, user_role=inv.role)
    return _REVIEW_HELP


@commands.command("status", level=commands.STAFF, summary="生成项目状态汇报", help=_STATUS_HELP,
                  subcommands=("run",), needs_bound_project=True)
async def _cmd_status(inv: commands.Invocation):
    if inv.args[:1] and inv.args[0].lower() == "run":
        await feishu.send_reply(inv.chat_id, "开始生成项目状态汇报，完成后会发送结果。", FEISHU_APP_ID, FEISHU_APP_SECRET)
        return await _handle_status_run(project=inv.project, user_role=inv.role)
    return _STATUS_HELP


@commands.command("meeting", level=commands.STAFF, summary="查看和调整会议（私聊）", help=meetings.HELP,
                  subcommands=("list", "show", "move"), p2p_only=True)
async def _cmd_meeting(inv: commands.Invocation):
    return meetings.command(inv.user, inv.text)


def _add_note(note: str, project: str | None) -> int:
    return db.add_fact("knowledge", f"笔记#{db.count_notes() + 1}", note, source="manual", project=project)


@commands.command("note", level=commands.STAFF, summary="快速记录笔记到知识库", free_text=True,
                  help=_NOTES_HELP + "- `/note [内容]` 快速记录笔记到知识库", needs_bound_project=True)
async def _cmd_note(inv: commands.Invocation):
    if not inv.rest:
        return inv.usage
    bid = await asyncio.to_thread(_add_note, inv.rest, inv.project)
    return f"✓ 已记录 (ID:{bid})"


@commands.command("remind", level=commands.STAFF, summary="查看或取消定时任务", subcommands=("list", "cancel"),
                  help=_NOTES_HELP
                  + "- `/remind` 或 `/remind list` 查看自己的定时任务\n"
                    "- `/remind cancel [ID]` 取消定时任务\n\n"
                    "创建定时任务可在私聊说「每周五下午五点提醒我检查到期待办」，然后确认卡片。")
async def _cmd_remind(inv: commands.Invocation):
    return await asyncio.to_thread(agent_work.remind_command, inv.open_id, inv.text)


@commands.command("inbox", level=commands.STAFF, summary="打开收件箱，审核待审建议（私聊）", subcommands=("all",),
                  p2p_only=True,
                  help="**收件箱（待审建议）**\n\n"
                       "- `/inbox` 打开收件箱：AI 提出、等你确认的待审建议（对话里提的、会议行动项等），在卡片上逐条入库或忽略\n"
                       "- `/inbox all` 同时列出最近 7 天已处理的\n\n"
                       "待审建议 30 天内都可以确认，入库后才写进台账。会议归入项目后，还没记成待办的行动项会作为待审建议自动送来，"
                       "入库后成为待办（#T 编号）。")
async def _cmd_inbox(inv: commands.Invocation):
    return await asyncio.to_thread(candidates.command, inv.user, inv.text)


@commands.command("absorb", level=commands.STAFF, summary="查看和吸收项目资料（私聊）", help=sources.HELP,
                  subcommands=("scan", "run", "skip", "unskip", "owner"), p2p_only=True)
async def _cmd_absorb(inv: commands.Invocation):
    # 扫描读 NAS，放在线程里
    return await asyncio.to_thread(sources.command, inv.user, inv.text)


@commands.command("profile", level=commands.ACTIVE, summary="查看和填写项目档案", help=project_profile.HELP,
                  subcommands=("set", "clear"), free_text=True)
async def _cmd_profile(inv: commands.Invocation):
    return await asyncio.to_thread(project_profile.command, inv.user, inv.text, inv.chat_type)


@commands.command("onboarding", level=commands.ACTIVE, summary="项目启动清单和上手清单（私聊）", help=onboarding.HELP,
                  subcommands=onboarding.SUBCOMMANDS, p2p_only=True)
async def _cmd_onboarding(inv: commands.Invocation):
    return await asyncio.to_thread(onboarding.command, inv.user, inv.text)


@commands.command("handover", level=commands.STAFF, summary="看交接简报，把项目交接给另一位 PM（私聊）",
                  help=handover.HELP, p2p_only=True)
async def _cmd_handover(inv: commands.Invocation):
    return await asyncio.to_thread(handover.command, inv.user, inv.text)


@commands.command("workspace", level=commands.STAFF, summary="查看和检索项目工作区（私聊）",
                  help=workspace.command_help, p2p_only=True,
                  subcommands=("ls", "find", "read", "status", "fields", "todo", "task", "compare", "jobs",
                               "result", "cancel", "bind", "unbind", "model", "exclude"))
async def _cmd_workspace(inv: commands.Invocation):
    try:
        reply = await asyncio.to_thread(workspace.command, inv.open_id, inv.text, inv.chat_id)
    except workspace.WorkspaceError as exc:
        reply = str(exc)
    if reply.startswith((workspace.LOCAL_NAMES, workspace.LOCAL_EXCERPT)):
        reply = feishu.build_file_list_card(reply)
    return reply


@commands.command("admin", level=commands.ADMIN, summary="管理员命令", help=lambda role: _admin_help(),
                  subcommands=("list", "add", "update", "disable", "enable", "delete", "fact", "assumption",
                               "org", "user", "project", "meeting", "review", "stats", "trace"),
                  uses_project=True)
async def _cmd_admin(inv: commands.Invocation):
    head = inv.args[:2]
    if head == ["fact", "decompose"]:
        return await _handle_admin_fact_decompose(inv.text, chat_id=inv.chat_id, requested_by=inv.open_id)
    if head == ["review", "run"]:
        await feishu.send_reply(inv.chat_id, "开始 AI 洗盘，完成后会发送报告。", FEISHU_APP_ID, FEISHU_APP_SECRET)
        return await _handle_admin_review_run(inv.text, chat_id=inv.chat_id)
    if head in (["user", "approve"], ["user", "reject"]) and len(inv.args) > 2:
        return await _handle_admin_user_approve_reject(inv.text)
    return _handle_admin(inv.text, inv.open_id, inv.project, inv.chat_id)
