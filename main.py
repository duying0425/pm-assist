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
import accounts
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
import views
import handover
import intake
import ledger
import mcp_server
import memory
import notify
import onboarding
import ops
import people
import project_profile
import projects
import reports
import routing
import sources
import trust
import workspace
from intake_handlers import meetings
from web_admin import router as admin_router
import web_app
import web_auth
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


def _get_project_pm_ids(project: str) -> set[str]:
    """Active PMs of a project, including PMs for whom it is an additional project."""
    return {user["open_id"] for user in access.project_staff(project) if user["role"] == "pm" and user["open_id"]}


def _lead_ids(project: str) -> set[str]:
    """早报的收件人：负责这个项目的人，即它的 PM 和自己加入了它的管理员。只因为是管理员的不算。"""
    return {user["open_id"] for user in access.project_staff(project) if user["open_id"]}


async def _morning_review_and_report():
    """每天09:00：按项目逐一洗盘和状态汇报（reports，同一份输入），每个项目一张早报卡，
    发给负责该项目的人（_lead_ids）和 NOTIFY_OPEN_IDS；管理员不因为是管理员而收到。
    仅报告模式下洗盘提的台账改动随后发给各项目的审核人（待审建议卡）。
    """
    from config import NOTIFY_OPEN_IDS
    try:
        run_mode = reports.mode()
        today = datetime.now().strftime("%m月%d日")
        projects = db.list_projects(active_only=True)
        results: list[reports.Result | None] = []
        for proj in projects:
            name = proj["name"]
            try:
                status_text, review_text = await _run_reports(name, run_mode, results)
            except Exception:
                log.exception("morning reports failed for project %s", name)
                status_text = review_text = None
            recipients = NOTIFY_OPEN_IDS | _lead_ids(name)
            if not recipients:
                log.warning("morning report for project %s has no recipients", name)
                continue
            card = feishu.build_morning_report_card(name, status_text, review_text, today,
                                                    extra=onboarding.report_section(name))
            await _send_to(recipients, card, name)
            await adoption.deliver(name)      # 已有项目的接入卡随早报发，不另外打扰
        # 兜底：没有在用项目时，给 NOTIFY 发一张空卡
        if not projects:
            await _send_to(NOTIFY_OPEN_IDS, feishu.build_morning_report_card("", None, None, today))
        log.info("morning report sent: %d projects", len(projects))
        await reports.deliver(results)
    except Exception:
        log.exception("morning review and report error")


async def _run_reports(project: str, run_mode: str, results: list) -> tuple[str | None, str | None]:
    """早报用：洗盘和状态汇报读同一份输入。返回 (状态汇报正文, 洗盘报告正文)，没有或失败的为 None。"""
    inp = await asyncio.to_thread(reports.build_input, project)
    if not inp:
        return None, None
    review = await reports.run_review(project, run_mode=run_mode, inp=inp)
    results.append(review)
    status = await reports.run_status(project, inp=inp)
    review_text = reports.text(db.get_report(review.report_id)) if review.status == "ok" else None
    return (status.body if status.status == "ok" else None), review_text


async def _send_to(open_ids, message, project: str = ""):
    """洗盘、状态汇报和早报：经发件箱发给多人。"""
    await notify.push_many(open_ids, message, kind="report", project=project)


def _report_recipients(project: str) -> set[str]:
    """手动洗盘、状态汇报的收件人：管理员（ADMIN_OPEN_IDS）和项目的 PM。"""
    return set(ADMIN_OPEN_IDS) | _get_project_pm_ids(project)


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
    try:
        await asyncio.to_thread(reports.prune)
    except Exception:
        log.exception("report pruning error")
    try:
        await asyncio.to_thread(notify.prune)
    except Exception:
        log.exception("outbox pruning error")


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


def _pusher(kind: str):
    """注入给各模块的私聊推送：(open_id, card) 经发件箱发出。"""
    async def push(open_id: str, card: dict):
        await notify.push(open_id, card, kind=kind)
    return push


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
                await notify.push(
                    row["open_id"], f"⏰ 定时任务 #{row['id']}（{row['project']}）到时间了：{row['prompt']}\n\n"
                    "要我现在查，把这句话直接发给我；以后到点我会直接给出结果。", kind="schedule", project=row["project"])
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
    """服务上线、下线通知：经发件箱发给所有在用账号（并发，失败的由发件箱重试）。"""
    try:
        users = await asyncio.to_thread(db.list_users, status="active")
        recipients = [user["open_id"] for user in users if user["open_id"]]
        if not recipients:
            return
        # 在并发发送前预取 token，避免缓存过期时重复申请。
        await feishu.get_tenant_token(FEISHU_APP_ID, FEISHU_APP_SECRET)
        ids = await notify.push_many(recipients, message, kind="service")
        log.info("Service status notice %s queued for %d users", message, len(ids))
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
    _scheduler.add_job(notify.retry_due, "interval", minutes=1, id="outbox_retry", max_instances=1, coalesce=True)
    _scheduler.add_job(candidates.collect_and_push, "interval", minutes=10, id="candidates",
                       max_instances=1, coalesce=True)
    _scheduler.add_job(candidates.expire, "cron", hour=3, minute=10, id="candidates_expire")
    _scheduler.add_job(ai_client.summarize_sessions, "interval", minutes=30, id="session_summaries",
                       max_instances=1, coalesce=True)
    _scheduler.add_job(_scan_sources, "cron", hour=6, minute=30, id="source_scan")
    # 温故知新 2b：确认后的资料吸收逐个执行；确认卡在免打扰时段过后补发
    absorb.recover()
    absorb.NOTIFY, absorb.UPDATE = _pusher("absorb"), _update_card
    _scheduler.add_job(absorb.run_next, "interval", seconds=20, id="absorb_runs", max_instances=1, coalesce=True)
    _scheduler.add_job(absorb.push_requests, "interval", minutes=10, id="absorb_requests",
                       max_instances=1, coalesce=True)
    # 冷启动 P5b：启动卡、每日问题、停滞提醒、新用户欢迎卡和周小结
    onboarding.NOTIFY = _pusher("onboarding")
    _scheduler.add_job(onboarding.push, "interval", minutes=2, id="onboarding_push",
                       max_instances=1, coalesce=True)
    # 冷启动 P5c：起草档案与基线建档逐步执行，重启后从断点接着做
    bootstrap.recover()
    bootstrap.NOTIFY = adoption.NOTIFY = _pusher("onboarding")
    _scheduler.add_job(bootstrap.run_next, "interval", seconds=20, id="bootstrap_runs", max_instances=1, coalesce=True)
    _scheduler.add_job(bootstrap.tick, "interval", minutes=5, id="bootstrap_tick", max_instances=1, coalesce=True)
    _scheduler.start()
    log.info("Scheduler started: morning_review@09:00, db_backup@03:00 (Asia/Shanghai)")
    startup_notice = None
    if NOTIFY_SERVICE_STATUS:
        startup_notice = asyncio.create_task(_notify_service_status("PM Assist 服务已上线。"))
    try:
        async with mcp_server.running(MCP_APP):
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
app.include_router(web_auth.router)
app.include_router(web_app.router)
MCP_APP = mcp_server.install(app)     # 外部 AI 的 MCP 入口；没配置 MCP_PUBLIC_URL 时为 None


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


def _feishu_answer(result: dict) -> dict:
    """模块回的卡片可以是视图（views.py），回给飞书前画成卡片。"""
    data = (result or {}).get("card", {}).get("data") if isinstance((result or {}).get("card"), dict) else None
    if views.is_view(data):
        result = {**result, "card": {**result["card"], "data": feishu.render(data)}}
    return result


async def _answer_in_time(work: Callable[[], dict], message_id: str) -> dict:
    """Run a synchronous card handler (database writes) off the event loop and answer Feishu in time.

    When the handler is not done before the deadline (a write waiting for the database lock), Feishu
    gets a toast now and the result is put on the card in place once it is ready; the handler itself
    is not cancelled, so the change is still made exactly once.
    """
    task = asyncio.ensure_future(asyncio.to_thread(work))
    done, _ = await asyncio.wait({task}, timeout=CARD_ANSWER_SECONDS)
    if done:
        return _feishu_answer(task.result())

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
    "onboarding_": lambda value, actor, message_id, form: onboarding.handle_card(value, form, actor),
    "bootstrap_": lambda value, actor, message_id, form: bootstrap.handle_card(value, form, actor),
    "adopt_": lambda value, actor, message_id, form: adoption.handle_card(value, form, actor),
    "handover_": lambda value, actor, message_id, form: handover.handle_card(value, actor),
    "trial_": lambda value, actor, message_id, form: trust.handle_trial_card(value, actor),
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
                                            _card_actor(payload), chat_id, resume=action == "agent_continue")
    if saved:
        background_tasks.add_task(_resume_agent_turn, saved)
    return feishu.continuation_response(status)


_ADMIN_CARD_ACTIONS = {"approve_user", "reject_user", "approve_project", "reject_project"}
_LEDGER_CARD_ACTIONS = {"clarify_option"}
# 1.13 以前的洗盘建议卡（pending_commands）和更早的合并、清洗确认卡的按钮：洗盘改动现在进待审建议。
_RETIRED_CARD_ACTIONS = {
    "merge_one", "merge_all", "skip_merges", "review_action_one", "review_action_all", "skip_review_actions",
    "suggestion_save_one", "suggestion_skip_one", "suggestion_save_all", "suggestion_skip_all",
    "suggestion_view_detail", "suggestion_back_to_list",
}
_RETIRED_CARD = {"toast": {"type": "info", "content": "这张卡片已失效：洗盘建议现在在收件箱（/inbox）里逐条处理"}}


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


_DETAIL_VIEWS = {  # action -> (操作, 参数里的 kind, 卡片, 名称, 编号前缀)
    "view_risk_detail": ("fact.show", "risk", lambda r: feishu.build_risk_show_card(r["item"], r["todos"]), "", "#"),
    "view_milestone_detail": ("fact.show", "milestone",
                              lambda r: feishu.build_milestone_show_card(r["item"], r["todos"]), "里程碑 ", "#"),
    "view_fact_detail": ("fact.show", "", lambda r: feishu.build_fact_show_card(r["item"]), "", "#"),
    "view_todo_detail": ("todo.show", "",
                         lambda r: feishu.build_todo_show_card(r["item"], r["source_fact"], r["plan"]), "", "#T"),
}


def _detail_view(action: str, value: dict) -> dict:
    name, kind, build, label, prefix = _DETAIL_VIEWS[action]
    try:
        found = ops.call(name, {"id": value.get("id", 0), **({"kind": kind} if kind else {})},
                         ops.Principal({}, "card"))
    except ops.OpError as exc:
        return {"toast": {"type": "error", "content": exc.message},
                "card": {"type": "raw", "data": feishu.build_md_card(exc.message)}}
    return {"toast": {"type": "info", "content": f"已加载{label}{prefix}{found['item']['id']} 详情"},
            "card": {"type": "raw", "data": build(found)}}


async def _handle_card_callback(body: dict) -> dict:
    value = body.get("action", {}).get("value", {})
    action = value.get("action")
    chat_id = value.get("chat_id", "")
    log.info("card callback action=%s chat_id=%s", action, chat_id)

    actor = _card_actor(body)
    answer = _module_card(action, value, actor, body.get("open_message_id", ""), body.get("action", {}).get("form_value"))
    if answer:
        return await answer
    if action in _RETIRED_CARD_ACTIONS:
        return _RETIRED_CARD
    refusal = _card_refusal(action, chat_id, actor)
    if refusal:
        return refusal

    return feishu.card_skipped_response()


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


async def _handle_card_trigger(event: dict) -> dict:
    try:
        value = event.get("action", {}).get("value", {})
        action = value.get("action")
        chat_id = value.get("chat_id", "")
        log.info("card trigger action=%s chat_id=%s", action, chat_id)

        actor = _card_actor(event)
        message_id = event.get("context", {}).get("open_message_id", "")
        answer = _module_card(action, value, actor, message_id, event.get("action", {}).get("form_value"))
        if answer:
            return await answer
        if action in _RETIRED_CARD_ACTIONS:
            return _RETIRED_CARD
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
                    await notify.push(
                        open_id,
                        f"🎉 你加入项目「{project}」的申请已通过！\n"
                        f"当前项目仍是「{existing['project']}」，发 /project {project} 切换。",
                        kind="account",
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
            await notify.push(
                open_id,
                f"🎉 你的注册申请已通过！\n角色：{role_zh}\n项目：{project}\n\n"
                f"现在可以直接 @Bot 与我对话了，发 /help 查看可用命令。",
                kind="account",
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
                await notify.push(
                    open_id, f"很抱歉，你加入项目「{project}」的申请未通过。如有疑问请联系管理员。",
                    kind="account",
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
            await notify.push(
                open_id,
                f"很抱歉，你{f'加入「{project}」' if project else ''}的注册申请已被拒绝。如有疑问请联系管理员。",
                kind="account",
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
            await notify.push(
                open_id,
                f"🎉 你的项目创建申请已通过！\n项目：{proj_name}\n\n{joined}",
                kind="account",
            )
            log.info("approved project %s by %s name=%s", proj_name, open_id, name)
            return feishu.card_project_approved_response(name, proj_name)

        if action == "reject_project":
            open_id   = value.get("open_id", "")
            name      = value.get("name", "")
            proj_name = value.get("proj_name", "")
            await notify.push(
                open_id,
                f"很抱歉，你申请创建的项目「{proj_name}」已被拒绝。如有疑问请联系管理员。",
                kind="account",
            )
            log.info("rejected project %s by %s name=%s", proj_name, open_id, name)
            return feishu.card_project_rejected_response(name, proj_name)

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

        # ── 列表卡片上的「详情」按钮：给收到卡片的人看（ops.Principal.viewer）──
        if action in _DETAIL_VIEWS:
            return _detail_view(action, value)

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
        feishu_open_id = event.get("operator", {}).get("operator_id", {}).get("open_id", "")
        event_key = event.get("event_key", "")
        if not feishu_open_id or not event_key:
            return
        open_id = accounts.from_feishu(feishu_open_id)

        log.info("bot_menu event_key=%s open_id=%s", event_key, open_id)

        async def send(content):
            await feishu.send_reply_to_user(feishu_open_id, content, FEISHU_APP_ID, FEISHU_APP_SECRET)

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
        project = _resolve_project(chat_id, user, "p2p")

        if event_key == "clear_chat":
            # 菜单事件无 chat_id，需通过 open_id 反查用户曾发过消息的所有 chat_id
            # 只结束本人的私聊会话：群里的会话大家共用，不能被一个人的菜单结束
            all_chat_ids = db.get_chat_ids_for_user(open_id, chat_types=("p2p", ""))
            all_chat_ids.append(open_id)  # 兼容旧存量 / P2P
            for cid in dict.fromkeys(all_chat_ids):
                _clear_chat(cid)
            await send(_CLEARED)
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
                await send(_handle_schedule([], _command_principal(user, query_project)))
            else:
                # view_todos / view_risks：仅 pm 和 super_admin
                if user_role not in ("pm", "super_admin"):
                    await send("此功能仅限项目经理PM和管理员使用。")
                    return
                if event_key == "view_todos":
                    await send(_handle_todo("/todo list", _command_principal(user, query_project)))
                else:
                    await send(_handle_admin_risk(["list", "open"], _command_principal(user, query_project)))
            return

        # PM + 管理员：查看早报
        if event_key == "view_morning_report":
            if user_role not in ("pm", "super_admin"):
                await send("此功能仅限项目经理PM和管理员使用。")
                return
            today = datetime.now().strftime("%m月%d日")
            query_project = project
            status_text = reports.text(reports.latest(query_project, reports.STATUS))
            review_text = reports.text(reports.latest(query_project, reports.REVIEW))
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
            result = await _handle_review_run("/review run", project=project, user_role=user_role,
                                              requested_by=open_id)
            await send(result)
            return

        # PM + 管理员：AI 项目状态汇报
        if event_key == "run_status":
            if user_role not in ("pm", "super_admin"):
                await send("此功能仅限项目经理PM和管理员使用。")
                return
            await send("开始生成项目状态汇报，完成后会发送结果。")
            result = await _handle_status_run(project=project, user_role=user_role, requested_by=open_id)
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
    """确定本次对话的项目。
    群聊只看群绑定：没绑定的群返回 access.UNBOUND_PROJECT，不拿提问人自己的项目回答（群里人人看得到）；
    PM/管理员在没绑定的群里发消息时由 _message_project 把群绑定到其当前项目。
    单聊跟着"人"走：用户绑定 > 管理员返回 None（全量）> 未绑定标记。
    未绑定时返回 access.UNBOUND_PROJECT（已关闭、无数据），项目命令和工具据此提示先绑定，
    不能返回空值：台账查询把空项目当作全部项目。
    """
    if chat_type == "group":
        return db.get_chat_binding(chat_id) or access.UNBOUND_PROJECT
    return access.private_project(user)


_UNBOUND_REPLY = "你还没有绑定项目，项目信息不可查。发 /start 查看项目并申请加入。"
_UNBOUND_GROUP_REPLY = ("本群还没有绑定项目，项目信息不可查。请项目经理在群里发一条消息自动绑定，"
                        "或由管理员发 /admin project bind [项目名]。")


def _unbound_reply(chat_type: str) -> str:
    return _UNBOUND_GROUP_REPLY if chat_type == "group" else _UNBOUND_REPLY


def _card_actor(payload: dict) -> str:
    """卡片回调的操作人：飞书 open_id 换成账号编号（accounts.from_feishu）。"""
    return accounts.from_feishu(feishu.card_operator(payload))


async def _feishu_name(open_id: str) -> str:
    """账号的飞书姓名；没绑定飞书的账号返回空串。"""
    feishu_open_id = accounts.feishu_id(open_id)
    return await feishu.get_user_name(feishu_open_id, FEISHU_APP_ID, FEISHU_APP_SECRET) if feishu_open_id else ""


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


def _sender_info(user: dict, project: str | None = None, chat_type: str = "p2p") -> str:
    """注入 AI 的说话人描述（memory.sender_line：身份一行，私聊再加「我的档案」里的别名、职务和上级）。"""
    return memory.sender_line(user, project, chat_type)


_CONFIRM_SAVE_TEXTS = {
    "保存", "确认", "确认保存", "全部保存", "保存全部", "同意", "可以", "执行", "全部执行",
    "更新", "确认更新", "保存吧", "存", "存一下",
}
_CONFIRM_SKIP_TEXTS = {"跳过", "取消", "不保存", "不用保存", "忽略", "算了"}


def _normalized_confirm_text(text: str) -> str:
    return re.sub(r"[\s。.!！?？]+", "", text.strip().lower())


async def _handle_text_confirmation(chat_id: str, text: str, actor: str = "") -> bool:
    """打字「保存」/「跳过」：处理本会话最新一张待审建议卡上还没处理的改动。"""
    normalized = _normalized_confirm_text(text)
    if normalized not in _CONFIRM_SAVE_TEXTS and normalized not in _CONFIRM_SKIP_TEXTS:
        return False
    approve = normalized in _CONFIRM_SAVE_TEXTS
    queued = await asyncio.to_thread(candidates.confirm_text, chat_id, actor, approve=approve)
    if not queued:
        message = ("当前没有待确认项；需要保存时请点击确认卡片，或先发具体内容。" if approve else "当前没有待确认项。")
    elif not approve:
        message = "已跳过当前待确认项。"
    else:
        n_saved, unsaved = queued
        message = "\n".join(filter(None, [n_saved and f"已确认：建议 {n_saved} 项",
                                          unsaved and "剩余建议请在确认卡片上操作。"])) or "当前没有待确认项。"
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
                            db.upsert_person(accounts.from_feishu(uid), uname)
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
                db.upsert_person(accounts.from_feishu(open_id), name)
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
                    db.upsert_person(accounts.from_feishu(open_id), name)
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
    return accounts.from_feishu(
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
        name = await _feishu_name(open_id)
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
    sender_open_id = accounts.from_feishu(sender.get("sender_id", {}).get("open_id", ""))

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
            reply = _unbound_reply(chat_type)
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
    history, summary = ([], "") if continuation else agent.history_messages(chat_id, user, _history_limit(), project)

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
                project=project, sender_info=_sender_info(user, project, chat_type), summary=summary, progress=progress,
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
    if result and result.memory_notes:
        clean_reply = clean_reply.rstrip() + "\n\n" + "\n".join(result.memory_notes)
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
        asyncio.create_task(ai_client.compact_history(chat_id, _history_limit(), project))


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
        await notify.push_many(ADMIN_OPEN_IDS, card, kind="approval")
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
        return (user.get("name") or await _feishu_name(sender_open_id)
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


# ── Todo 命令（PM / 管理员）─────────────────────────────────


def _command_principal(user: dict | None, project: str | None, chat_type: str = "p2p",
                       chat_id: str = "") -> ops.Principal:
    """命令和菜单的调用者：项目是本次的当前项目（群绑定或本人当前项目；未绑定的管理员为 None，即全部项目）。"""
    return ops.Principal(user or {}, "command", chat_type, project, chat_id)


def _inv_principal(inv: commands.Invocation) -> ops.Principal:
    return _command_principal(inv.user, inv.project, inv.chat_type, inv.chat_id)


def _refused(exc: ops.OpError) -> str:
    return exc.message + (f"（{exc.hint}）" if exc.hint else "")


def _handle_todo(text: str, principal: ops.Principal) -> str | dict:
    rest = text[len("/todo"):].strip()
    if not rest or rest.lower() == "help":
        return _TODO_HELP
    parts = rest.split()
    sub = parts[0].lower()
    try:
        if sub == "list":
            kind = parts[1].lower() if len(parts) > 1 else ""
            args = {"status": "all" if kind == "all" else "open", "sort": "kind", "limit": 500}
            if kind in ("risk", "plan") and len(parts) > 2:
                if not parts[2].isdigit():
                    return "ID 必须是数字"
                args.update(status="all", **{"source_fact_id" if kind == "risk" else "plan_id": int(parts[2])})
            return feishu.build_todo_list_card(ops.call("todo.query", args, principal)["items"])

        # done/cancel 后面不是编号时按新建待办处理（如「/todo done 清单整理」）
        if len(parts) >= 2 and (sub in ("show", "update") or (sub in ("done", "cancel") and parts[1].isdigit())):
            if not parts[1].isdigit():
                return "ID 必须是数字"
            tid = int(parts[1])
            if sub == "show":
                found = ops.call("todo.show", {"id": tid}, principal)
                return feishu.build_todo_show_card(found["item"], found["source_fact"], found["plan"])
            if sub in ("done", "cancel"):
                status = "done" if sub == "done" else "cancelled"
                title = ops.call("todo.update", {"id": tid, "status": status}, principal)["item"]["title"]
                return f"✅ #T{tid} 已完成：{title}" if sub == "done" else f"↩ #T{tid} 已取消：{title}"
            if len(parts) < 3:
                return _TODO_HELP
            field = parts[2].lower()
            if field not in ("title", "body", "priority", "owner", "due_date"):
                return "可更新字段：title|body|priority|owner|due_date"
            value = " ".join(parts[3:])
            if not value:
                return "请提供要更新的值"
            saved = ops.call("todo.update", {"id": tid, field: value}, principal)["item"]
            return f"✓ 已更新 #T{tid}.{field} = {saved[field]}"

        # 新建待办：末尾可带 "risk N"（来源事项）或 "plan N"（里程碑）
        content, link = rest, {}
        found = re.search(r"\s+(risk|plan)\s+(\d+)\s*$", content, re.IGNORECASE)
        if found:
            content = content[:found.start()].strip()
            link = {"source_fact_id" if found.group(1).lower() == "risk" else "plan_id": int(found.group(2))}
        if not content:
            return "请输入待办内容"
        made = ops.call("todo.add", {"title": content, **link}, principal)
        suffix = (f"（关联 risk#{link['source_fact_id']}）" if "source_fact_id" in link
                  else f"（挂载到 milestone#{link['plan_id']}）" if link else "")
        return f"✓ 已新增待办 {made['ref']}：{content}{suffix}"
    except ops.OpError as exc:
        return _refused(exc)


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


def _review_mode_arg(args: list[str]) -> tuple[str | None, str]:
    """`/review run [模式]` 的模式参数：返回 (模式, 错误提示)。"""
    if not args:
        return reports.mode(), ""
    run_mode = reports.normalize_mode(args[0])
    return (run_mode, "") if run_mode else (None, "模式只能是 report/仅报告 或 direct/直接清洗")


async def _review_projects(names: list[str], run_mode: str, requested_by: str = "") -> list[tuple[str, object]]:
    """手动洗盘：逐个项目洗盘，报告发给管理员和项目 PM，仅报告模式下改动建议发给审核人。"""
    done = []
    for name in names:
        result = await reports.run_review(name, run_mode=run_mode, trigger="manual", requested_by=requested_by)
        if result and result.status == "ok":
            body = reports.text(db.get_report(result.report_id))
            await _send_to(_report_recipients(name), f"🤖 「{name}」AI 洗盘报告（{reports.mode_label(run_mode)}）\n\n{body}",
                           name)
        done.append((name, result))
    await reports.deliver([r for _, r in done])
    return done


def _review_summary(done: list[tuple[str, object]], run_mode: str, *, single: bool = False) -> str:
    ok = [(name, r) for name, r in done if r and r.status == "ok"]
    failed = [name for name, r in done if r and r.status == "failed"]
    if not ok and not failed:
        return (f"项目「{done[0][0]}」当前没有在用的事项或待办，未生成洗盘报告。" if single and done
                else "当前没有在用的事项或待办，未生成洗盘报告。")
    lines = []
    if ok:
        names = "、".join(name for name, _ in ok)
        lines.append(f"✓ 已完成「{names}」AI 洗盘（{reports.mode_label(run_mode)}），报告已发送给相关人员。")
    queued = sum(len(r.queued or []) for _, r in ok)
    applied = sum(r.applied for _, r in ok)
    unapplied = sum(len(r.failed or []) for _, r in ok)
    if run_mode == reports.MODE_DIRECT and queued:
        lines.append(f"已自动入库 {applied} 条台账改动，可在收件箱（/inbox）撤回"
                     + (f"；{unapplied} 条没能入库，留在待审建议里" if unapplied else "") + "。")
    elif queued:
        lines.append(f"另提出 {queued} 条台账改动，已发到待审建议，请在卡片或收件箱（/inbox）逐条处理。")
    if failed:
        lines.append(f"「{'、'.join(failed)}」洗盘失败，请稍后重试。")
    return "\n".join(lines)


async def _handle_review_run(text: str, project: str | None = None, user_role: str = "pm",
                             requested_by: str = "") -> str:
    """PM/管理员均可用：/review run [report|direct]。PM 洗当前项目，管理员洗所有活跃项目。"""
    run_mode, error = _review_mode_arg(text.split()[2:])
    if error:
        return error
    if user_role == "super_admin":
        names = [p["name"] for p in db.list_projects(active_only=True)]
        return _review_summary(await _review_projects(names, run_mode, requested_by), run_mode)
    if not project:
        return "您当前未绑定项目，无法执行洗盘。请先绑定项目或联系管理员。"
    return _review_summary(await _review_projects([project], run_mode, requested_by), run_mode, single=True)


async def _handle_admin_review_run(text: str, chat_id: str = "", requested_by: str = "") -> str:
    # text 形如 "/admin review run" 或 "/admin review run report"
    run_mode, error = _review_mode_arg(text.split()[3:])
    if error:
        return error
    names = [p["name"] for p in db.list_projects(active_only=True)]
    return _review_summary(await _review_projects(names, run_mode, requested_by), run_mode).replace(
        "AI 洗盘", "手动 AI 洗盘", 1)


async def _status_projects(names: list[str], requested_by: str = "") -> list[str]:
    """手动状态汇报：逐个项目生成，卡片发给管理员和项目 PM。返回生成了的项目。"""
    done = []
    today = datetime.now().strftime("%m月%d日")
    for name in names:
        result = await reports.run_status(name, trigger="manual", requested_by=requested_by)
        if result and result.status == "ok":
            await _send_to(_report_recipients(name), feishu.build_morning_report_card(name, result.body, None, today),
                           name)
            done.append(name)
    return done


async def _handle_status_run(project: str | None = None, user_role: str = "pm", requested_by: str = "") -> str:
    """PM/管理员均可用：/status run"""
    if user_role == "super_admin":
        done = await _status_projects([p["name"] for p in db.list_projects(active_only=True)], requested_by)
        if not done:
            return "当前没有活跃项目，未生成状态汇报。"
        return f"✓ 已完成项目状态汇报，共 {len(done)} 个项目：{'、'.join(done)}，结果已发送给各项目相关人员。"
    if not project:
        return "您当前未绑定项目，无法生成状态汇报。请先绑定项目或联系管理员。"
    if not await _status_projects([project], requested_by):
        return f"项目「{project}」没有在用的事项或待办，或状态汇报生成失败，请稍后重试。"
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
        await notify.push(
            open_id,
            f"🎉 你的注册申请已通过！\n角色：{role_zh}\n项目：{project}\n\n"
            f"现在可以直接 @Bot 与我对话了，发 /help 查看可用命令。",
            kind="account",
        )
        log.info("admin approved user %s name=%s role=%s project=%s", open_id, name, role, project)
        return f"✓ 已批准 {name} [{role_zh}·{project}]，已发送通知"

    else:  # reject
        if user.get("status") == "rejected":
            return f"{name} 的申请已是拒绝状态。"
        db.update_user(open_id, status="rejected")
        await notify.push(
            open_id,
            "很抱歉，你的注册申请已被拒绝。如有疑问请联系管理员。",
            kind="account",
        )
        log.info("admin rejected user %s name=%s", open_id, name)
        return f"✓ 已拒绝 {name} 的申请，已发送通知"


def _handle_admin_review(args: list[str], actor: str = "") -> str:
    sub = args[0].lower() if args else ""
    current = reports.mode()

    if sub in ("", "status"):
        return f"当前 AI 洗盘模式：{reports.mode_label(current)}\n\n{_ADMIN_REVIEW_HELP}"

    if sub == "mode":
        if len(args) < 2:
            return f"当前 AI 洗盘模式：{reports.mode_label(current)}"
        run_mode = reports.normalize_mode(args[1])
        if not run_mode:
            return "模式只能是 report/仅报告 或 direct/直接清洗"
        db.set_setting(reports.MODE.key, run_mode, actor=actor)
        return f"✓ 已设置 AI 洗盘模式：{reports.mode_label(run_mode)}"

    return _ADMIN_REVIEW_HELP


# ── 管理员命令 ────────────────────────────────────────────

def _handle_admin(text: str, sender_open_id: str = "",
                  project: str = "默认", chat_id: str = "") -> str:
    parts = text.split(None, 4)
    cmd = parts[1].lower() if len(parts) > 1 else ""
    admin_args = text.split()[2:] if len(parts) > 2 else []

    principal = _command_principal(db.get_user(sender_open_id) if sender_open_id else None, project,
                                   chat_id=chat_id)
    if (cmd == "list" or cmd == "add" and len(parts) >= 5
            or cmd in ("update", "disable", "enable", "delete") and len(parts) >= 3 + (cmd == "update")):
        return _handle_admin_block(cmd, parts, text, principal)

    if cmd == "fact":
        return _handle_admin_fact(admin_args, principal)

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
        return _handle_admin_review(admin_args, sender_open_id)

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


def _handle_schedule(args: list[str], principal: ops.Principal) -> str | dict:
    sub = args[0].lower() if args else "list"
    try:
        if sub == "list":
            status = "all" if len(args) > 1 and args[1].lower() == "all" else "active"
            found = ops.call("fact.query", {"type": "milestone", "status": status, "sort": "kind", "limit": 500},
                             principal)
            return feishu.build_milestone_list_card(found["items"])
        if sub == "show" and len(args) >= 2:
            if not args[1].isdigit():
                return "ID 必须是数字"
            found = ops.call("fact.show", {"id": int(args[1]), "kind": "milestone"}, principal)
            return feishu.build_milestone_show_card(found["item"], found["todos"])
    except ops.OpError as exc:
        return _refused(exc)
    return _SCHEDULE_HELP


_RISK_STATUS = {"open": "active", "closed": "resolved", "resolved": "resolved", "archived": "archived", "all": "all"}


def _handle_admin_risk(args: list[str], principal: ops.Principal) -> str | dict:
    sub = args[0].lower() if args else ""
    try:
        if sub == "list":
            asked = args[1] if len(args) > 1 else "open"
            found = ops.call("fact.query", {"dimension": "risk", "status": _RISK_STATUS.get(asked, asked),
                                            "sort": "kind", "limit": 500}, principal)
            return feishu.build_risk_list_card(found["items"], asked)

        if sub in ("show", "close", "reopen", "owner") and len(args) >= 2:
            if not args[1].isdigit():
                return "ID 必须是数字"
            rid = int(args[1])
            if sub == "show":
                found = ops.call("fact.show", {"id": rid, "kind": "risk"}, principal)
                return feishu.build_risk_show_card(found["item"], found["todos"])
            if sub == "owner" and len(args) < 3:
                return _RISK_HELP
            change = {"close": {"status": "resolved"}, "reopen": {"status": "active"},
                      "owner": {"owner": " ".join(args[2:])}}[sub]
            ops.call("fact.update", {"id": rid, "kind": "risk", **change}, principal)
            return {"close": f"✓ 已关闭 #{rid}", "reopen": f"✓ 已重新打开 #{rid}",
                    "owner": f"✓ 已设置 #{rid} 负责人为 {change.get('owner')}"}[sub]

        if sub == "add" and len(args) >= 4:
            # /risk add [type] [priority] [title] | [description]
            type_ = args[1] if args[1] in ("risk", "issue", "blocker", "dependency") else "risk"
            priority = args[2] if args[2] in ledger.PRIORITIES else "medium"
            title, _, desc = " ".join(args[3:]).partition("|")
            title = title.strip()
            made = ops.call("fact.add", {"type": type_, "priority": priority, "title": title,
                                         "body": desc.strip() or title}, principal)
            return f"✓ 已新增 {made['ref']} [{type_}·{priority}] {title}（{made['project']}）"
    except ops.OpError as exc:
        return _refused(exc)
    return _RISK_HELP


_FACT_STATUS_WORDS = {"open": "active", "closed": "resolved"}


def _handle_admin_fact(args: list[str], principal: ops.Principal) -> str:
    """/admin fact：管理员看、改全部项目的事项；新增写进管理员的当前项目。"""
    sub = args[0].lower() if args else ""
    every = ops.Principal(principal.user, principal.via, "p2p", None, principal.chat_id)  # 不限项目
    try:
        if sub == "list":
            query = {"status": "all", "sort": "kind", "limit": 500, "scope": "all"}
            if len(args) > 1 and args[1] != "all":
                query.update(type=args[1], status=_FACT_STATUS_WORDS.get(args[2], args[2]) if len(args) > 2 else "active")
            elif len(args) == 1:
                query["status"] = "active"
            rows = ops.call("fact.query", query, every)["items"]
            if not rows:
                return "无匹配条目"
            multi_project = len({r["project"] for r in rows if r["project"]}) > 1
            lines = []
            for r in rows:
                label = _TYPE_LABELS.get(r["type"], r["type"])
                status = _STATUS_LABELS.get(r["status"], r["status"])
                prio = f"·{_PRIO_LABELS[r['priority']]}" if r["priority"] in _PRIO_LABELS else ""
                owner = f"（{r['owner']}）" if r["owner"] else ""
                tag = f"[{r['project']}]" if multi_project and r["project"] else ""
                lines.append(f"#{r['id']} {tag}[{label}{prio}·{status}] {r['title']}{owner} [{r['updated_at'][:10]}]")
            return "\n".join(lines)

        if sub in ("show", "update", "archive", "delete") and len(args) >= 2:
            if not args[1].isdigit():
                return "ID 必须是数字"
            fid = int(args[1])
            if sub == "show":
                row = ops.call("fact.show", {"id": fid}, every)["item"]
                return "\n".join([
                    f"#{row['id']} [{_TYPE_LABELS.get(row['type'], row['type'])}·"
                    f"{_STATUS_LABELS.get(row['status'], row['status'])}] {row['title']}",
                    f"优先级：{_PRIO_LABELS.get(row['priority'], row['priority'] or '—')}",
                    f"负责人：{row['owner'] or '—'}",
                    f"截止：{row['due_date'] or '—'}",
                    f"来源：{row['source']}",
                    f"创建：{row['created_at'][:16]}  更新：{row['updated_at'][:16]}",
                    "---",
                    row["body"],
                ])
            if sub == "archive":
                ops.call("fact.update", {"id": fid, "status": "archived"}, every)
                return f"✓ 已归档 #{fid}"
            if sub == "delete":
                ops.call("fact.delete", {"id": fid}, every)
                return f"✓ 已删除 #{fid}"
            if len(args) < 4:
                return _ADMIN_FACT_HELP
            field, value = args[2].lower(), " ".join(args[3:])
            allowed = ("status", "owner", "priority", "due_date", "title", "body")
            if field not in allowed:
                return f"可更新字段：{', '.join(sorted(allowed))}"
            if field == "status":
                value = _FACT_STATUS_WORDS.get(value, value)
            ops.call("fact.update", {"id": fid, field: value}, every)
            return f"✓ 已更新 #{fid}.{field} = {value}"

        if sub == "add" and len(args) >= 3:
            title, _, body = " ".join(args[2:]).partition("|")
            title = title.strip()
            made = ops.call("fact.add", {"type": args[1], "title": title, "body": body.strip() or title}, principal)
            return f"✓ 已新增 {made['ref']} [{args[1]}] {title}（{made['project']}）"
    except ops.OpError as exc:
        return _refused(exc)
    return _ADMIN_FACT_HELP


def _handle_admin_block(cmd: str, parts: list[str], text: str, principal: ops.Principal) -> str:
    """旧的 /admin list|add|update|disable|enable|delete：条目就是事项，按 /admin fact 的对应写法执行。"""
    if cmd == "list":
        return _handle_admin_fact(["list", "all"], principal)
    if cmd == "add":
        _, _, category, title, content = text.split(None, 4)
        return _handle_admin_fact(["add", db.category_type(category, content), title, "|", content], principal)
    if not parts[2].isdigit():
        return "ID 必须是数字"
    if cmd == "update":
        return _handle_admin_fact(["update", parts[2], "body", parts[3] if len(parts) > 3 else ""], principal)
    if cmd == "disable":
        return _handle_admin_fact(["archive", parts[2]], principal)
    if cmd == "enable":
        return _handle_admin_fact(["update", parts[2], "status", "active"], principal)
    return _handle_admin_fact(["delete", parts[2]], principal)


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
        if scope == "project":
            return project_profile.BACKGROUND_MOVED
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
        row = db.get_assumption(aid)
        if not row:
            return f"找不到 #{aid}"
        if row["scope"] == "project" or (field == "scope" and value == "project"):
            return project_profile.BACKGROUND_MOVED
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
            bound = "（已绑群聊）" if r["name"] in bindings else ""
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
        db.end_session(chat_id, "rebind")
        db.clear_pending_clarify(chat_id)
        return f"✓ 当前群聊已绑定到项目「{proj_name}」\n本群的当前会话已结束，新对话不再带入旧项目的上下文。"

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
    "- `/review run [report|direct]` 立即洗盘。省略模式沿用当前设置。"
    "`report` 仅报告：报告里的台账改动进待审建议，由 PM 逐条入库；`direct` 直接清洗：改动直接入库，"
    "可在收件箱（/inbox）撤回。PM 执行当前项目，管理员执行所有活跃项目\n"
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
    "范围可用 `dept|client|global`（项目背景写在项目档案的「项目背景」栏）。"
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
    db.end_session(chat_id, "clear")
    db.clear_pending_clarify(chat_id)


_CLEARED = "当前会话已结束，接下来的对话从头开始。之前的会话存档在 /history，需要删除时发 /history delete。"
_SESSION_HELP = ("**会话**\n\n"
                 "- 私聊可直接发消息与 AI 对话；同一个聊天连续的对话是一个会话，空闲 12 小时（可在后台调整）自动结束\n"
                 "- `/clear` 结束当前会话，清掉待确认项和后台文件任务；消息留在存档里（待审建议不受影响，仍在 `/inbox`）\n"
                 "- `/history [YYYY-MM-DD] [YYYY-MM-DD]` 列出本聊天的会话存档，可按日期范围\n"
                 "- `/history search 关键词` 在存档里搜\n"
                 "- `/history show S12` 看一个会话的原文\n"
                 "- `/history delete S12` 删除一个会话；`/history delete all 确认` 删除本聊天全部存档（不能恢复；群里限本群 PM 和管理员）")


@commands.command("clear", level=commands.ACTIVE, takes_args=False, summary="结束当前会话", help=_SESSION_HELP)
async def _cmd_clear(inv: commands.Invocation):
    await asyncio.to_thread(_clear_chat, inv.chat_id)
    return _CLEARED


@commands.command("history", level=commands.ACTIVE, summary="会话存档：查看、搜索、删除", help=_SESSION_HELP,
                  subcommands=("search", "show", "delete"), free_text=True, uses_project=True)
async def _cmd_history(inv: commands.Invocation):
    return await asyncio.to_thread(_handle_history, inv.args, _inv_principal(inv))


def _handle_history(args: list[str], principal: ops.Principal) -> str:
    sub = args[0].lower() if args else ""
    try:
        if sub == "search":
            if len(args) < 2:
                return "用法：/history search 关键词"
            return _format_sessions(ops.call("conversation.search", {"keyword": " ".join(args[1:])}, principal),
                                    f"含「{' '.join(args[1:])}」的会话")
        if sub == "show":
            if len(args) < 2:
                return "用法：/history show S12"
            return _format_session(ops.call("conversation.read", {"id": args[1], "limit": 60}, principal))
        if sub == "delete":
            if len(args) < 2:
                return "用法：/history delete S12，或 /history delete all 确认"
            if args[1].lower() == "all" and (len(args) < 3 or args[2] != "确认"):
                return "这会删除本聊天的全部会话存档，不能恢复。确定的话发：/history delete all 确认"
            result = ops.call("conversation.delete", {"id": args[1]}, principal)
            return f"已删除 {result['deleted']} 个会话的存档。" if result["ref"] == "all" else f"已删除会话 {result['ref']}。"
        dates = [a for a in args if re.fullmatch(r"\d{4}-\d{2}-\d{2}", a)]
        if len(dates) != len(args):
            return "用法：/history [开始日期] [结束日期]，日期写 YYYY-MM-DD。发 /history help 查看全部用法。"
        query = {"limit": 20, "date_from": dates[0] if dates else "", "date_to": dates[1] if len(dates) > 1 else ""}
        return _format_sessions(ops.call("conversation.list", query, principal), "本聊天的会话存档")
    except ops.OpError as exc:
        return exc.message


@commands.command("memory", level=commands.ACTIVE, summary="个人记忆：查看、删除", help=memory.MEMORY_HELP,
                  subcommands=("delete",), free_text=True, uses_project=True)
async def _cmd_memory(inv: commands.Invocation):
    return await asyncio.to_thread(memory.command, inv.args, _inv_principal(inv))


@commands.command("me", level=commands.ACTIVE, takes_args=False, summary="我的档案", help=memory.MEMORY_HELP,
                  uses_project=True)
async def _cmd_me(inv: commands.Invocation):
    return await asyncio.to_thread(memory.me_command, _inv_principal(inv))


def _format_sessions(result: dict, heading: str) -> str:
    if not result["items"]:
        return f"{heading}：没有找到。"
    lines = [f"**{heading}**（共 {result['total']} 个）"]
    for item in result["items"]:
        when = item["started"][:16] + ("，进行中" if item["status"] == "进行中" else "")
        lines.append(f"- {item['ref']}｜{when}｜{item.get('title') or '（无标题）'}｜{item['messages']} 条")
        for hit in item.get("hits", []):
            lines.append(f"  - {hit['sent'][5:]} {'我' if hit['role'] == 'user' else 'AI'}：{hit['text']}")
    lines.append("看原文：/history show S编号")
    return "\n".join(lines)


def _format_session(result: dict) -> str:
    head = f"**会话 {result['ref']}**（{result['started']} 至 {result['ended']}，{result['status']}）"
    lines = [head]
    if result.get("summary"):
        lines.append(f"摘要：{result['summary']}")
    for item in result["items"]:
        lines.append(f"\n**{'我' if item['role'] == 'user' else 'AI'}** {item['sent'][5:]}\n{item['text']}")
    if result.get("hidden"):
        lines.append(f"\n另有 {result['hidden']} 条涉及你现在无权访问的项目，未显示。")
    if result.get("next_offset"):
        lines.append(f"\n还有更多消息，共 {result['total_messages']} 条。")
    return "\n".join(lines)


@commands.command("schedule", level=commands.ACTIVE, summary="查看里程碑", help=_SCHEDULE_HELP,
                  subcommands=("list", "show"), needs_bound_project=True)
async def _cmd_schedule(inv: commands.Invocation):
    return _handle_schedule(inv.args, _inv_principal(inv))


@commands.command("risk", level=commands.STAFF, summary="风险和问题：查看、新增、关闭", help=_RISK_HELP,
                  subcommands=("list", "show", "close", "reopen", "owner", "add"), needs_bound_project=True)
async def _cmd_risk(inv: commands.Invocation):
    return _handle_admin_risk(inv.args, _inv_principal(inv))


@commands.command("todo", level=commands.STAFF, summary="待办：查看、新建、更新、标记完成", help=_TODO_HELP,
                  subcommands=("list", "show", "update", "done", "cancel"), free_text=True,
                  needs_bound_project=True)
async def _cmd_todo(inv: commands.Invocation):
    return _handle_todo(inv.text, _inv_principal(inv))


@commands.command("review", level=commands.STAFF, summary="AI 洗盘", help=_REVIEW_HELP,
                  subcommands=("run",), needs_bound_project=True)
async def _cmd_review(inv: commands.Invocation):
    if inv.args[:1] and inv.args[0].lower() == "run":
        await feishu.send_reply(inv.chat_id, "开始 AI 洗盘，完成后会发送报告。", FEISHU_APP_ID, FEISHU_APP_SECRET)
        return await _handle_review_run(inv.text, project=inv.project, user_role=inv.role, requested_by=inv.open_id)
    return _REVIEW_HELP


@commands.command("status", level=commands.STAFF, summary="生成项目状态汇报", help=_STATUS_HELP,
                  subcommands=("run",), needs_bound_project=True)
async def _cmd_status(inv: commands.Invocation):
    if inv.args[:1] and inv.args[0].lower() == "run":
        await feishu.send_reply(inv.chat_id, "开始生成项目状态汇报，完成后会发送结果。", FEISHU_APP_ID, FEISHU_APP_SECRET)
        return await _handle_status_run(project=inv.project, user_role=inv.role, requested_by=inv.open_id)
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
        return await _handle_admin_review_run(inv.text, chat_id=inv.chat_id, requested_by=inv.open_id)
    if head in (["user", "approve"], ["user", "reject"]) and len(inv.args) > 2:
        return await _handle_admin_user_approve_reject(inv.text)
    return _handle_admin(inv.text, inv.open_id, inv.project, inv.chat_id)
