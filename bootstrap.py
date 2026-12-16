"""冷启动 P5c「起草档案与基线建档」：接好资料后，先起草项目档案给 PM 确认，再带着档案建台账基线。

形状固定，在这里编排，不进对话工具循环。一次执行是 ``bootstrap_runs`` 的一行，阶段依次为：

    pick 挑资料 → draft 起草档案 → （确认得太晚时 refresh 补挑新资料）→ baseline 基线建档

已有项目接入（``adoption.py``）在最前面多一个 adopt 阶段，由它自己发卡和推进。

每个阶段先排队（queued），``run_next`` 逐个执行，做完等人确认（waiting）；PM 在卡上确认后进下一阶段。没有东西要
确认的阶段直接往下走。每读完一份资料就存一次，当天额度用完就停在原地、第二天接着读，服务重启也不重来。

- 读正文之前一定先发「我会先读这几份」给 PM 确认；挑资料只给模型看目录。
- 先读后问：快要读、正在读的时候只问项目类型和当前阶段（``FIRST_QUESTIONS``，挑资料要用），别的等读完，资料里没有的
  列在草稿卡上给 PM 填（``awaited`` / ``_ask_missing``）。类型和阶段问了一天没答就不等了。
- 起草的档案、干系人和基线条目都是普通的待审建议（``candidates``，来源 ``draft`` / ``baseline``，origin_ref 为
  ``B执行编号``），``/inbox`` 里也能处理；这里的卡只是把同一批放在一张表单里，一次确认。
- 基线开始读的时间（``db.bootstrap_baseline``）是增量吸收的起点：之前就有、没挑中的资料按历史资料处理，
  读过的段落记为已吸收。
- 档案没齐、基线没做完之前，项目不自动吸收（``absorb_requires_profile``，新建项目自动打开）。停住太久时 PM 可以在
  停滞卡上选「先开始吸收」：只提重要性高的，档案补齐后自动恢复正常（``degrade`` / ``_restore``）。

规则和提示在 ``bootstrap_draft.py``，卡片在 ``bootstrap_cards.py``。设计见 Claude 文档《pm-assist 冷启动改善方案》
「起草档案与基线建档」「进度慢于预期时」。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

import absorb
import access
import bootstrap_draft as drafting
import candidates
import db
import gates
import onboarding
import people
import project_profile
import projects
import reconcile
import settings
import sources
import templates
import workspace

log = logging.getLogger(__name__)

MAX_DOCS = settings.define(
    "bootstrap_max_docs", group=onboarding.GROUP, label="起草时最多读几份", kind="int", default=8, minimum=1, maximum=20,
    unit="份", description="起草档案和建基线时，助手最多挑几份资料请 PM 确认；PM 增删后的总数也不超过这个数。")
DOC_CHARS = settings.define(
    "bootstrap_doc_chars", group=onboarding.GROUP, label="每份最多读多少字", kind="int", default=30000, minimum=2000,
    maximum=100000, unit="字", description="起草和基线建档时一份资料最多读多少字；基线没读到的部分留给日常吸收。")
DAILY_CALLS = settings.define(
    "bootstrap_daily_calls", group=onboarding.GROUP, label="起草每天最多调用几次", kind="int", default=20, minimum=1,
    maximum=100, unit="次",
    description="每个项目每天用于挑资料、起草和基线建档的模型调用上限；用完当天停下，第二天接着做。")
MIN_IMPORTANCE = settings.define(
    "bootstrap_min_importance", group=onboarding.GROUP, label="基线重要性下限", kind="int", default=4, minimum=1,
    maximum=5, description="基线只收重要性不低于这个分的条目（5 影响交付或承诺，4 影响近期计划或关键人，3 日常推进）。"
                           "档案没齐就先开始吸收的项目也按这个分。")
REFRESH_DAYS = settings.define(
    "bootstrap_refresh_days", group=onboarding.GROUP, label="几天没确认要补挑资料", kind="int", default=7, minimum=1,
    maximum=90, unit="天", per_project=True,
    description="从挑好资料到确认档案超过这么多天时，建基线前先看看期间新增和改过的资料，问要不要一起读。")
REQUIRES_PROFILE = settings.define(
    "absorb_requires_profile", group=onboarding.GROUP, label="档案齐了才自动吸收", kind="bool", default=False,
    per_project=True,
    description="打开后，项目档案的必填栏目和基线建档没完成之前，不自动吸收资料（/absorb run 不受影响）。"
                "新建的项目自动打开；已有项目默认不打开，行为不变。")

ACTIVE = ("queued", "running", "waiting")
PHASES = {"adopt": "接入", "pick": "挑资料", "draft": "起草档案", "refresh": "补挑新资料", "baseline": "建立基线"}
ORIGINS = {"adopt": "adopt", "draft": "draft", "baseline": "baseline"}     # 阶段 -> 待审建议的来源
MAX_CHANGES = 10                # 基线每份资料最多几条
RESCAN_HOURS = 1                # 登记资料早于这么久，挑资料前先扫一遍
ACTIVE_MINUTES = 30             # 刚点过卡的人还在，免打扰时段也把下一张卡发出去
FIRST_QUESTIONS = ("profile:template", "profile:phase")     # 读资料之前就问的题
FIRST_HOURS = 24                # 上面两题问了这么久没答，就不等了，直接挑资料
AWAIT_DAYS = 2                  # 卡发出去这么多天没人确认，就不等资料了，照常提问
MISSING_QUESTIONS = 8           # 草稿卡上最多列几道资料里没有的必填题

NOTIFY: Callable[[str, dict], Awaitable[None]] | None = None   # main 注入：私聊发卡 (open_id, card)

_stamp, _parse, _day = onboarding._stamp, onboarding._parse, onboarding._day


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── 一次执行 ────────────────────────────────────────────────

def ref_of(run: dict) -> str:
    return f"B{run['id']}"


def selected(run: dict) -> list[dict]:
    return [doc for doc in run["docs"] if doc["selected"]]


def filling(run: dict) -> bool:
    """这次是给已经用起来的台账查漏（见 adoption.py），不是从头建基线。"""
    return bool(run["results"].get("filling"))


def latest(project: str) -> dict | None:
    return next(iter(db.list_bootstrap_runs(project=project, limit=1)), None)


def proposed(run: dict, *, status: str | None = None) -> list[dict]:
    """这次执行在当前阶段提出的待审建议，按提出的先后。"""
    origin = ORIGINS[run["phase"]]
    return [row for row in db.list_candidates(projects=[run["project"]], status=status, origin_ref=ref_of(run))
            if row["origin"] == origin]


def for_leads(candidate: dict) -> bool:
    """项目负责人能审的；带新建人员的只有管理员能审，走管理员的待审建议卡，不卡住流程。"""
    return not access.needs_admin(candidate["target_type"], candidate["payload"])


def calls_left(project: str, now: datetime) -> int:
    return max(0, DAILY_CALLS.get() - db.bootstrap_usage(project, _day(now).isoformat()))


def readable(project: str) -> list[dict]:
    """登记过、现在能读的资料。"""
    return [item for item in db.list_source_items(project)
            if item["status"] == "active" and sources.reader_for(item["ref"]) and item["segments"]]


def start(project: str, actor: str = "", *, now: datetime | None = None) -> dict:
    """开始一次起草（自动或 PM 发起）；已有没做完的就返回那一次。没有资料可读、会议里也认不出人时抛 ValueError。"""
    run = latest(project)
    if run and run["status"] in ACTIVE:
        return run
    reason = absorb.unreadable(project)
    if reason and not _meetings_help(project, now or _now()):
        raise ValueError(f"还不能起草：{reason}")
    with db.transaction(write=True) as conn:
        if open_runs := db.list_bootstrap_runs(project=project, statuses=ACTIVE, conn=conn):
            return open_runs[0]
        again = bool(db.list_bootstrap_runs(project=project, statuses=("done",), conn=conn))   # 已经有基线：再来一次是查漏
        run_id = db.add_bootstrap_run(project, requested_by=actor, results={"filling": again}, conn=conn)
    log.info("bootstrap started project=%s run=%s by=%s", project, run_id, actor or "auto")
    return db.get_bootstrap_run(run_id)


def retry(run: dict, actor: str, now: datetime) -> bool:
    """失败的执行从出错的那一步接着做：读成功的不重读。"""
    results = {key: {ref: found for ref, found in value.items() if not found.get("error")} if key in PHASES else value
               for key, value in run["results"].items()}
    return db.update_bootstrap_run(run["id"], only_if=("failed",), status="queued", results=results, error="",
                                   decided_by=actor, decided_at=_stamp(now))


def _meetings_help(project: str, now: datetime) -> bool:
    """会议里有没有认得出来的常到会的人或例会（没有资料时也值得起草）。"""
    facts = drafting.from_meetings(project, people.NameIndex.build(), _day(now))
    return bool(facts.series) or any(times >= drafting.PERSON_MEETINGS for times in facts.attended.values())


# ── 执行一步 ────────────────────────────────────────────────

class _OutOfCalls(Exception):
    """今天的调用次数用完了：停在原地，明天接着做。"""


class _Session:
    """执行一步时的共用部分：调用模型并立即记账、逐份读资料并存下读出的内容。"""

    def __init__(self, run: dict, model_call: absorb.ModelCall, now: datetime):
        self.run, self.model_call, self.now = run, model_call, now
        self.project, self.today = run["project"], _day(now)

    def left(self) -> int:
        return calls_left(self.project, self.now)

    def record(self, usage: dict, chars: int = 0) -> None:
        day = self.run["usage"].setdefault(self.today.isoformat(),
                                           {"calls": 0, "chars": 0, "prompt": 0, "completion": 0})
        for key, value in (("calls", 1), ("chars", chars), ("prompt", usage.get("prompt")),
                           ("completion", usage.get("completion"))):
            day[key] += int(value or 0)
        db.update_bootstrap_run(self.run["id"], usage=self.run["usage"])

    async def ask(self, messages: list[dict], *keys: str, chars: int = 0) -> dict:
        """一次调用，返回解析出的 JSON；输出被截断时取 keys 各清单里已经完整的部分。"""
        if await asyncio.to_thread(self.left) <= 0:
            raise _OutOfCalls
        usage, content = {}, ""
        try:
            content, usage = await self.model_call(messages, absorb.MAX_TOKENS.get())
            return absorb.parse_json(content)
        except absorb.AbsorbModelError as exc:
            usage = exc.usage or usage
            rescued = {key: absorb.salvage(exc.content or content, key) for key in keys}
            if not any(rescued.values()):
                raise
            return rescued
        finally:
            await asyncio.to_thread(self.record, usage, chars)

    async def each_doc(self, read: Callable[[dict, absorb.Material, list[absorb.Piece]], Awaitable[dict]]) -> dict:
        """逐份读选定的资料，读完一份存一份；返回 {资料: 内容 或 {"error": 原因}}。以前读过的不重读。"""
        found = self.run["results"].setdefault(self.run["phase"], {})
        scope, items = None, {}
        for doc in selected(self.run):
            if doc["ref"] in found:
                continue
            if scope is None:
                scope = await asyncio.to_thread(workspace.service_scope, self.project)
                items = {item["ref"]: item for item in await asyncio.to_thread(readable, self.project)}
            try:
                if doc["ref"] not in items:
                    raise workspace.WorkspaceError("已经不在工作区里，或被排除了")
                material = await asyncio.to_thread(absorb.read_material, scope, items[doc["ref"]], everything=True)
                found[doc["ref"]] = await read(doc, material, _within_limit(material.pieces))
            except workspace.WorkspaceError as exc:
                found[doc["ref"]] = {"error": str(exc)}
            except _OutOfCalls:
                raise
            except Exception as exc:
                log.exception("bootstrap read failed run=%s phase=%s", self.run["id"], self.run["phase"])
                found[doc["ref"]] = {"error": f"模型没有给出可用的结果（{type(exc).__name__}）"}
            await asyncio.to_thread(db.update_bootstrap_run, self.run["id"], results=self.run["results"])
        return found


def _within_limit(pieces: list[absorb.Piece]) -> list[absorb.Piece]:
    """开头的若干段，合计不超过每份字数上限（至少一段）。"""
    kept, total, limit = [], 0, DOC_CHARS.get()
    for piece in pieces:
        total += len(piece.text)
        if kept and total > limit:
            break
        kept.append(piece)
    return kept


def _all_failed(found: dict) -> str:
    errors = [row["error"] for row in found.values() if row.get("error")]
    return errors[0] if errors and len(errors) == len(found) else ""


async def _rescan(project: str, now: datetime, *, max_age_hours: float) -> None:
    """登记太旧时先扫一遍工作区。没绑定工作区（只靠会议起草）时跳过。"""
    last = await asyncio.to_thread(db.last_source_scan, project)
    if last and last["finished_at"] and now - _parse(last["finished_at"]) < timedelta(hours=max_age_hours):
        return
    if not await asyncio.to_thread(absorb.unreadable, project):
        await asyncio.to_thread(sources.scan, project, triggered_by="bootstrap")


async def _choose(session: _Session, items: list[dict], limit: int) -> list[dict]:
    """从这些资料里挑最多 limit 份，按重要程度排列；本来就不多时全选，不调模型，先立的在前（目标和范围多写在早期资料里）。"""
    if len(items) <= limit:
        return [drafting.doc_row(item, "资料不多，全部读", "all")
                for item in sorted(items, key=lambda item: (item["source_date"], item["ref"]))]
    shown = drafting.listed(items)
    hint = (await asyncio.to_thread(drafting.fill_hint, session.project, session.today) if filling(session.run)
            else session.run["results"].get("pick_hint", ""))
    messages = await asyncio.to_thread(drafting.pick_messages, session.project, shown, limit, session.today, hint)
    return drafting.read_pick(await session.ask(messages, "docs"), shown, limit)


async def _pick(session: _Session) -> None:
    """盘点登记的资料，挑出要读的几份，发卡请 PM 确认。"""
    project, run = session.project, session.run
    await _rescan(project, session.now, max_age_hours=RESCAN_HOURS)
    items = await asyncio.to_thread(readable, project)
    if not items:          # 只有会议
        await asyncio.to_thread(db.update_bootstrap_run, run["id"], phase="draft", status="queued")
        return
    trusted = project_profile.get(project).get("authoritative_docs") or ()
    docs = [drafting.doc_row(item, "档案里的权威资料", "profile") for item in items if item["ref"] in trusted]
    docs = docs[:MAX_DOCS.get()]
    if room := MAX_DOCS.get() - len(docs):
        docs += await _choose(session, [item for item in items if item["ref"] not in trusted], room)
    if not docs:
        raise ValueError("没有挑出能说明项目情况的资料。在档案里写上「权威资料」再重试")
    await asyncio.to_thread(db.update_bootstrap_run, run["id"], status="waiting", docs=docs,
                            picked_at=_stamp(session.now))


async def _draft(session: _Session) -> None:
    """逐份读选定的资料，合上会议里认出的人和例会，出一张档案草稿。"""
    run, project = session.run, session.project

    async def read(doc: dict, material: absorb.Material, pieces: list[absorb.Piece]) -> dict:
        text = "\n\n".join(piece.text for piece in pieces)
        messages = await asyncio.to_thread(drafting.draft_messages, project, doc, text, session.today)
        data = await session.ask(messages, "profile", "people", chars=len(text))
        return await asyncio.to_thread(drafting.read_draft, project, data, doc["ref"], text)

    found = await session.each_doc(read)
    draft = await asyncio.to_thread(drafting.build, project, selected(run), found, session.today)
    run["results"]["notes"] = {"unclear": draft.unclear, "left_out": draft.left_out}
    await asyncio.to_thread(db.update_bootstrap_run, run["id"], results=run["results"])
    await asyncio.to_thread(_submit, run, draft.proposals, session.now)
    if await asyncio.to_thread(_open, run):
        await asyncio.to_thread(db.update_bootstrap_run, run["id"], status="waiting")
        await asyncio.to_thread(_ask_missing, run, session.now)
    elif problem := _all_failed(found):
        raise ValueError(f"选的资料都没读成：{problem}")
    else:
        await asyncio.to_thread(_after_draft, run, session.now)


def _submit(run: dict, proposals: list[dict], now: datetime) -> None:
    """送审，并标为已推送：这些条目由本模块的卡片发，不再走每几小时一张的推送。只有管理员能审的照常推送。"""
    ids, dropped = candidates.queue(run["project"], ORIGINS[run["phase"]],
                                    [{**item, "origin_ref": ref_of(run)} for item in proposals], revive=True)
    if dropped:
        log.info("bootstrap proposals dropped run=%s count=%d first=%s", run["id"], len(dropped), dropped[0])
    db.mark_candidates_pushed([row["id"] for row in db.get_candidates(ids) if for_leads(row)], _stamp(now))


def _ask_missing(run: dict, now: datetime) -> None:
    """资料里没有的必填项：出成问题列在草稿卡上，一次填完。要在草稿等确认之后调，草稿里有的才不会重复问。"""
    rows = onboarding.questions_for("project", run["project"], MISSING_QUESTIONS, now=now, only=("essential",), ahead=True)
    run["results"]["questions"] = [row["id"] for row in rows]
    db.update_bootstrap_run(run["id"], results=run["results"])
    onboarding._mark_asked(rows, now)


def _open(run: dict) -> list[dict]:
    """还等着项目负责人处理的。"""
    return [row for row in proposed(run, status="pending") if for_leads(row)]


def _after_draft(run: dict, now: datetime) -> None:
    """档案确认之后：从挑资料到现在隔太久了先补挑一轮，否则直接建基线。"""
    days = REFRESH_DAYS.get(project=run["project"])
    late = run["picked_at"] and now - _parse(run["picked_at"]) > timedelta(days=days)
    db.update_bootstrap_run(run["id"], phase="refresh" if late else "baseline", status="queued")


async def _refresh(session: _Session) -> None:
    """挑好资料后过了很久才确认：看看期间新增和改过的资料，挑中的问一句要不要一起读。只补挑一轮。"""
    run, project = session.run, session.project
    await _rescan(project, session.now, max_age_hours=0)
    chosen = {doc["ref"] for doc in selected(run)}
    changed = [item for item in await asyncio.to_thread(readable, project)
               if item["ref"] not in chosen and item["changed_at"] > run["picked_at"]]
    fresh = await _choose(session, changed, max(2, MAX_DOCS.get() - len(chosen))) if changed else []
    if not fresh:
        await asyncio.to_thread(db.update_bootstrap_run, run["id"], phase="baseline", status="queued")
        return
    again = {doc["ref"] for doc in fresh}
    docs = [doc for doc in run["docs"] if doc["ref"] not in again]
    docs += [{**doc, "selected": False, "fresh": True} for doc in fresh]
    await asyncio.to_thread(db.update_bootstrap_run, run["id"], status="waiting", docs=docs)


async def _baseline(session: _Session) -> None:
    """带着确认过的档案重读同一批资料，提出眼下在跑的事；过门槛、对账后出一张基线清单。"""
    run, project, today = session.run, session.project, session.today
    floor = MIN_IMPORTANCE.get()
    system = drafting.baseline_system(floor, MAX_CHANGES, filling=filling(run))
    ops = drafting.FILL_OPS if filling(run) else drafting.BASELINE_OPS
    if selected(run) and not run["baseline_at"]:
        run["baseline_at"] = _stamp(session.now)
        await asyncio.to_thread(db.update_bootstrap_run, run["id"], baseline_at=run["baseline_at"])

    async def read(doc: dict, material: absorb.Material, pieces: list[absorb.Piece]) -> dict:
        text = "\n".join(piece.text for piece in pieces)
        memory = await asyncio.to_thread(absorb.memory_context, project, text, today=today)
        messages = await asyncio.to_thread(absorb.extract_messages, project, memory, pieces, today, system=system)
        data = await session.ask(messages, "changes", chars=len(text))
        changes = [row for row in data.get("changes") or [] if isinstance(row, dict)
                   and row.get("op") in ops
                   and (row["op"] != "new_fact" or row.get("type") in drafting.BASELINE_TYPES)]
        judged = await asyncio.to_thread(absorb.judge, project, changes, memory, {doc["ref"]: doc["date"]}, today)
        context = gates.Context({doc["ref"]: text}, floor)
        kept = [item for item in judged.proposals if not gates.run(item, context)]
        kept = drafting.current_only(kept, doc, today, sources.RECENT_DAYS.get())
        material.done |= {piece.sha for piece in pieces}
        await asyncio.to_thread(absorb.save_absorbed, project, material, session.now)
        return {"proposals": kept, "verified": judged.verified}

    found = await session.each_doc(read)
    if problem := _all_failed(found):
        raise ValueError(f"选的资料都没读成：{problem}")
    proposals = [item for row in found.values() for item in row.get("proposals") or []]
    checked = await reconcile.run(project, proposals, model_call=session.model_call,
                                  calls_left=await asyncio.to_thread(session.left),
                                  record_call=session.record, now=session.now)
    checked.proposals.sort(key=lambda item: -gates.importance_of(item.get("importance")))
    await asyncio.to_thread(_submit, run, checked.proposals, session.now)
    verified = [checked.verified, *(row["verified"] for row in found.values() if row.get("verified"))]
    for table in ("facts", "todos"):
        if ids := sorted({number for row in verified for number in row[table]}):
            await asyncio.to_thread(db.mark_verified, table, ids, _stamp(session.now))
    waiting = await asyncio.to_thread(_open, run)
    await asyncio.to_thread(db.update_bootstrap_run, run["id"], status="waiting" if waiting else "done")


_WORK = {"pick": _pick, "draft": _draft, "refresh": _refresh, "baseline": _baseline}


def _claim(now: datetime) -> dict | None:
    """取最早排队的一次；今天的调用次数用完、又还有没读的，留到明天。"""
    for run in reversed(db.list_bootstrap_runs(statuses=("queued",))):
        read = run["results"].get(run["phase"], {})
        unread = run["phase"] in ("pick", "refresh") or any(doc["ref"] not in read for doc in selected(run))
        if (unread and calls_left(run["project"], now) <= 0) or onboarding.held(run["project"]):
            continue
        if db.update_bootstrap_run(run["id"], only_if=("queued",), status="running", error=""):
            return db.get_bootstrap_run(run["id"])
    return None


async def run_next(*, model_call: absorb.ModelCall | None = None, now: datetime | None = None) -> dict | None:
    """main 每 20 秒调一次：执行一步，再把该发的卡发出去。返回执行过的那一次（没有时为 None）。"""
    now = now or _now()
    run = await asyncio.to_thread(_claim, now)
    if run:
        try:
            await _WORK[run["phase"]](_Session(run, model_call or absorb.call_model, now))
        except _OutOfCalls:
            await asyncio.to_thread(db.update_bootstrap_run, run["id"], status="queued")
        except Exception as exc:
            reason = str(exc)
            if not isinstance(exc, (ValueError, absorb.AbsorbModelError)):   # 这两类的说明可以直接给人看
                log.exception("bootstrap step failed run=%s phase=%s", run["id"], run["phase"])
                reason = f"内部错误（{type(exc).__name__}）"
            await asyncio.to_thread(db.update_bootstrap_run, run["id"], status="failed", error=reason[:300])
    await push(now)
    return await asyncio.to_thread(db.get_bootstrap_run, run["id"]) if run else None


def recover() -> int:
    """启动时：被重启打断的回到排队，读过的资料不重读。"""
    return sum(db.update_bootstrap_run(run["id"], only_if=("running",), status="queued")
               for run in db.list_bootstrap_runs(statuses=("running",)))


# ── 发卡 ──────────────────────────────────────────────────

async def push(now: datetime | None = None) -> int:
    """等确认、做完或出错的，每一步给负责人发一张卡；免打扰时段和挂起期间只发给刚操作过的项目。"""
    if NOTIFY is None:
        return 0
    now, sent = now or _now(), 0
    for run in await asyncio.to_thread(db.list_bootstrap_runs, statuses=("waiting", "done", "failed")):
        state = f"{run['phase']}:{run['status']}"
        if run["notified"] == state or await asyncio.to_thread(onboarding.held, run["project"]):
            continue
        at_work = run["decided_at"] and now - _parse(run["decided_at"]) < timedelta(minutes=ACTIVE_MINUTES)
        if not at_work and (await asyncio.to_thread(candidates.quiet_now, now)
                            or await asyncio.to_thread(onboarding.suspended, run["project"], now=now)):
            continue
        if not await asyncio.to_thread(db.update_bootstrap_run, run["id"], only_if=(run["status"],),
                                       phase_is=run["phase"], notified=state):
            continue        # 刚被人处理掉
        for open_id in await asyncio.to_thread(onboarding.leads, run["project"]):
            try:
                await NOTIFY(open_id, await asyncio.to_thread(card, run, open_id))
                sent += 1
            except Exception:
                log.exception("bootstrap card failed run=%s recipient=%s", run["id"], open_id)
    return sent


def card(run: dict, viewer: str) -> dict:
    import bootstrap_cards
    return bootstrap_cards.build(run, viewer)


# ── 自动推进 ───────────────────────────────────────────────

def tick(now: datetime | None = None) -> None:
    """main 每 5 分钟调一次：该开始的自动开始、在收件箱里处理完的往下走、档案补齐的结束降级。"""
    now = now or _now()
    for run in db.list_bootstrap_runs(statuses=("waiting",)):
        try:
            _settle(run, now)
        except Exception:
            log.exception("bootstrap settle failed run=%s", run["id"])
    for row in db.list_projects(active_only=True):
        name = row["name"]
        try:
            _restore(name, now)
            if onboarding.enrolled(name):
                if _due(name, now):
                    start(name, now=now)
                _unblock(name, now)
        except Exception:
            log.exception("bootstrap tick failed project=%s", name)


def _unblock(project: str, now: datetime) -> None:
    """确认接入时资料还读不了的（``results.blocked``）：接好以后自动接着挑资料。"""
    run = latest(project)
    if run and run["status"] == "declined" and run["results"].get("blocked") and not absorb.unreadable(project) \
            and not onboarding.suspended(project, now=now):
        db.update_bootstrap_run(run["id"], only_if=("declined",), status="queued",
                                results={**run["results"], "blocked": False})


def _due(project: str, now: datetime) -> bool:
    return _can_read(project, now, scan=True) and _first_settled(project, now)


def _can_read(project: str, now: datetime, *, scan: bool = False) -> bool:
    """从没起草过、没挂起、没收尾、清单项没跳过、工作区接好了（或标了不适用、跳过），而且有资料或会议可用。
    工作区还没扫过时，scan 先扫一遍；不扫就当作有资料。"""
    if latest(project) or onboarding.suspended(project, now=now) or templates.phase_of(project).closed:
        return False
    rows = {row["key"]: row for row in onboarding.status("project", project, now=now)}
    if rows["bootstrap"]["state"] != "open" or not rows["workspace"]["settled"]:
        return False
    if not absorb.unreadable(project):
        if not db.last_source_scan(project):
            if not scan:
                return True
            sources.scan(project, triggered_by="bootstrap")
        if readable(project):
            return True
    return _meetings_help(project, now)


def _first_settled(project: str, now: datetime) -> bool:
    """项目类型和当前阶段答了（或跳过了），或者问了一天还没答。"""
    filled, asked = db.get_profile(project), {}
    for row in db.list_questions("project", project, statuses=(*onboarding.OPEN, "answered", "skipped", "expired")):
        asked.setdefault(row["key"], row)                # 新的在前，每题只看最近一次
    waiting = [asked.get(key) for key in FIRST_QUESTIONS if key.removeprefix("profile:") not in filled
               and (key not in asked or asked[key]["status"] in onboarding.OPEN)]
    if not waiting:
        return True
    enrolled = db.get_onboarding_mark("project", project, "~enrolled")
    stamps = [row["asked_at"] for row in waiting if row and row["asked_at"]] or (
        [enrolled["updated_at"]] if enrolled else [])
    return bool(stamps) and now - _parse(max(stamps)) >= timedelta(hours=FIRST_HOURS)


def awaited(project: str, now: datetime | None = None) -> set[str]:
    """马上能从资料里读出来、所以先不问人的内容：profile 档案和干系人，ledger 里程碑这些在跑的事。"""
    now, run = now or _now(), latest(project)
    if not run:
        return {"profile", "ledger"} if onboarding.enrolled(project) and _can_read(project, now) else set()
    since = _parse(run["decided_at"] or run["picked_at"] or run["created_at"])
    if run["status"] not in ACTIVE or run["phase"] == "adopt" or now - since > timedelta(days=AWAIT_DAYS):
        return set()
    return {"profile", "ledger"} if run["phase"] in ("pick", "draft") else {"ledger"}


def waiting(project: str) -> bool:
    """有没有一张卡正等着负责人确认。"""
    run = latest(project)
    return bool(run and run["status"] == "waiting")


def _settle(run: dict, now: datetime) -> None:
    """草稿或基线清单里的条目在收件箱里都处理完了：当作已确认，往下走。没人处理就过期的，停下来等人重新发起。"""
    if run["phase"] not in ("draft", "baseline") or _open(run):     # 接入不接入要 PM 在接入卡上定
        return
    rows = [row for row in proposed(run) if for_leads(row)]
    if any(row["status"] != "expired" for row in rows):
        advance(run, "", now)
    else:
        db.update_bootstrap_run(run["id"], only_if=("waiting",), phase_is=run["phase"], status="failed",
                                error=f"{PHASES[run['phase']]}的内容太久没有确认，已经过期")


def advance(run: dict, actor: str, now: datetime) -> None:
    """草稿确认后去建基线；基线处理完就结束。actor 为空表示在收件箱里处理完的。"""
    decided = {"decided_by": actor, "decided_at": _stamp(now)} if actor else {}
    if run["phase"] == "draft":
        if db.update_bootstrap_run(run["id"], only_if=("waiting",), phase_is="draft", status="running", **decided):
            _after_draft(run, now)
    else:
        db.update_bootstrap_run(run["id"], only_if=("waiting",), phase_is=run["phase"], status="done",
                                notified=f"{run['phase']}:done", **decided)


# ── 清单项和吸收的前置条件 ─────────────────────────────────────────

_WAITING = {"adopt": "接入卡等你确认", "pick": "等你确认要读哪几份资料", "draft": "档案草稿等你确认", "refresh": "等你确认要不要补读新资料",
            "baseline": "基线清单等你确认"}


def finished(project: str) -> bool:
    return any(run["status"] == "done" for run in db.list_bootstrap_runs(project=project))


def progress(project: str, now: datetime | None = None) -> onboarding.Status:
    """启动清单里「起草与基线」的状态。做完一次就算完成，之后重做不影响。"""
    run, done = latest(project), finished(project)
    if not run:
        return onboarding.Status(False, "还没开始")
    if run["status"] == "done":
        return onboarding.Status(True, "已完成")
    if run["status"] == "waiting":
        text = _WAITING[run["phase"]]
    elif run["status"] == "declined":
        text = ("上次选了先不接入" if run["phase"] == "adopt" else "等资料接好，接好后我自动接着做"
                if run["results"].get("blocked") else "还没读过资料")
    elif run["status"] == "failed":
        text = f"{PHASES[run['phase']]}没成功：{run['error']}"
    else:
        text = f"正在{PHASES[run['phase']]}"
        if calls_left(project, now or _now()) <= 0:
            text += "（今天的调用次数用完了，明天继续）"
    return onboarding.Status(done, f"已完成；重做：{text}" if done else text)


def hint(project: str) -> str:
    run, command_text = latest(project), f"`/onboarding draft {project}`"
    if run and run["status"] == "waiting":
        return f"在卡片上确认；找不到卡片就发 {command_text}"
    if run and run["status"] in ("queued", "running"):
        return "不用操作，做完会发卡给你"
    if run and run["results"].get("blocked"):
        return "不用操作，资料接好后我先挑几份给你确认"
    if run or absorb.unreadable(project):
        return f"发 {command_text}，我先挑几份资料给你确认，再起草档案、建立基线"
    return "不用操作：资料接好后我先挑几份给你确认，再起草档案、建立基线"


def drafted(project: str) -> set[str]:
    """正等着在草稿卡上确认的内容，写成问题键（profile:栏目、people:角色）：问答卡先不重复问。"""
    run = latest(project)
    if not run or run["status"] != "waiting" or run["phase"] not in ("adopt", "draft"):
        return set()
    return {f"profile:{row['payload']['field']}" if row["target_type"] == "profile" else f"people:{row['payload']['role']}"
            for row in _open(run)}


def docs_read(project: str) -> list[str]:
    """最近一次做完的起草读了哪些资料。"""
    runs = db.list_bootstrap_runs(project=project, statuses=("done",), limit=1)
    return [doc["ref"] for doc in selected(runs[0])] if runs else []


def draft_confirmed(project: str) -> bool:
    """档案草稿这一步过了没有（阶段显示用）。"""
    return any(run["status"] == "done" or run["phase"] in ("refresh", "baseline")
               for run in db.list_bootstrap_runs(project=project))


def _core_missing(project: str) -> list[str]:
    """还没填的必填栏目；人标了跳过、不适用的不算。"""
    row = next(row for row in onboarding.status("project", project) if row["key"] == "profile_core")
    return [] if row["settled"] else [item.label for item in project_profile.missing(project)]


@absorb.register_guard
def absorb_gate(project: str) -> str:
    """现在还不自动吸收的原因；可以吸收时为空。"""
    if not REQUIRES_PROFILE.get(project=project) or onboarding.held(project):
        return ""
    if missing := _core_missing(project):
        return "项目档案还缺" + "、".join(missing)
    row = next(row for row in onboarding.status("project", project) if row["key"] == "bootstrap")
    run = latest(project)
    started = db.get_onboarding_mark("project", project, DEGRADED)     # 降级时已经吸收过的，不因为基线再停下来
    if not row["settled"] and not started and not (run and run["status"] in ("declined", "failed")):
        return "起草与基线还没做完"
    return ""


@projects.on_created
def _require_profile(record: dict) -> None:
    """新建的项目：档案和基线做完才开始自动吸收。"""
    settings.update(REQUIRES_PROFILE.key, True, record.get("created_by") or "", project=record["name"])


# ── 降级启动：档案没齐，先开始吸收 ─────────────────────────────────────

DEGRADED = "~degraded"     # 记号：state on 进行中 | ended 已结束；各段时间见 onboarding.spans，试用期不算这些时间和样本


def degraded(project: str) -> bool:
    mark = db.get_onboarding_mark("project", project, DEGRADED)
    return bool(mark and mark["state"] == "on")


def can_degrade(project: str) -> bool:
    """停滞卡上给不给「先开始吸收」：正被档案或基线挡着，而且工作区能读。"""
    return bool(absorb_gate(project)) and not absorb.unreadable(project)


def degrade(project: str, actor: str, now: datetime | None = None) -> str:
    """不等档案，先按重要性下限开始吸收；档案补齐后由 _restore 恢复。"""
    if not can_degrade(project):
        raise ValueError("资料吸收现在没有被挡着，不用这样开始。")
    mode = absorb.MODE.get(project=project)
    settings.update(REQUIRES_PROFILE.key, False, actor, project=project)
    settings.update(absorb.MIN_IMPORTANCE.key, MIN_IMPORTANCE.get(), actor, project=project)
    onboarding.open_span(project, DEGRADED, now or _now(), actor)
    if mode != "off":
        absorb.request(project, queued=mode == "auto", now=now)   # 不等第二天早上
    return (f"「{project}」先开始吸收资料：只提重要性 {MIN_IMPORTANCE.get()} 分以上的"
            + ("，读之前照常先问你" if mode == "confirm" else "") + "。档案补齐后自动恢复正常。")


def _restore(project: str, now: datetime) -> None:
    """降级中的项目档案补齐了：取消重要性下限，重新要求档案和基线。"""
    if not degraded(project) or _core_missing(project):
        return
    settings.reset(absorb.MIN_IMPORTANCE.key, "", project=project)
    settings.update(REQUIRES_PROFILE.key, True, "", project=project)
    onboarding.close_span(project, DEGRADED, now)
    log.info("degraded absorption ended project=%s", project)


@absorb.register_note
def _degraded_note(project: str) -> str:
    if not degraded(project):
        return ""
    return (f"⚠️ 档案未齐（还缺{'、'.join(_core_missing(project)) or '基线'}）：只提重要性 {MIN_IMPORTANCE.get()} 分以上的，"
            f"轻重可能判断不准。补档案：`/onboarding ask {project}`")


# ── 命令和卡片 ──────────────────────────────────────────────

def command(user: dict, project: str) -> str | dict:
    """/onboarding draft 项目：开始、重做，或把等确认的卡再发一次。权限由 onboarding.command 检查。"""
    run = latest(project)
    if run and run["status"] == "waiting":
        return card(run, user["open_id"])
    if run and run["status"] in ("queued", "running"):
        return f"「{project}」{progress(project).detail}。做完会发卡给你。"
    try:
        start(project, user["open_id"])
    except ValueError as exc:
        return str(exc)
    return f"开始给「{project}」起草档案。我先看看有哪些资料，挑好后发卡请你确认，确认后才读正文。"


# 按钮 -> 哪个阶段、什么状态时有效；None = 当前阶段
_BUTTONS = {"pick": ("pick", "waiting"), "decline": ("pick", "waiting"), "draft": ("draft", "waiting"),
            "refresh": ("refresh", "waiting"), "refresh_skip": ("refresh", "waiting"),
            "baseline": ("baseline", "waiting"), "retry": (None, "failed")}


def handle_card(value: dict, form: dict | None, actor: str) -> dict:
    """bootstrap_* 按钮（main 经 _answer_in_time 在线程里调）。form 是表单里填的和选的。"""
    import bootstrap_cards

    action = str(value.get("action") or "").removeprefix("bootstrap_")
    run = db.get_bootstrap_run(onboarding._number(value.get("run"))) if action in _BUTTONS else None
    project = run["project"] if run else str(value.get("project") or "")
    if not access.can_manage_project(db.get_user(actor) if actor else None, project):
        return onboarding._toast("只有项目的 PM 和管理员可以操作。", False)
    try:
        if action == "degrade":
            text = degrade(project, actor)
            return onboarding._toast("已开始", True, onboarding._build(f"▶️ {project} 先开始吸收", [text]))
        if action == "open":          # 停滞卡上的「调出等我确认的卡」
            current = latest(project)
            return (onboarding._toast("这张等你确认", True, card(current, actor)) if waiting(project)
                    else onboarding._toast("现在没有等你确认的卡。", True))
        if not run:
            return onboarding._toast("未知操作。", False)
        phase, status = _BUTTONS[action]
        if run["status"] != status or (phase and run["phase"] != phase):
            return onboarding._toast("这一步已经处理过了。", True, card(run, actor))
        text = bootstrap_cards.HANDLERS[action](run, {**(form or {}), "shown": value.get("shown")}, actor, _now())
    except ValueError as exc:     # 填的内容有问题：只提示，不动卡片，改完可以再提交
        return onboarding._toast(str(exc), False)
    return onboarding._toast(text, True, card(db.get_bootstrap_run(run["id"]), actor))
