"""洗盘和状态汇报（docs/项目自动化/洗盘.md）。

Two kinds of run over one project, both written to `project_reports` (a run log, not ledger facts):
- review（洗盘）: the model reads the project's active facts and open todos and writes a report; the ledger changes
  it proposes go into the candidates queue (origin "review", origin_ref "report:<id>"). In 仅报告 mode a PM approves
  them one by one; in 直接清洗 mode they are approved at once under "system:review" and can be undone from the inbox.
  Against duplicates (洗盘.md 第 7 节): the input also lists likely-duplicate entries, changes still waiting for
  review and recently closed todos; new entries the model proposes are reconciled (reconcile.run) against the whole
  ledger and recent proposals before they are queued; existing duplicates are merged with merge_todo / merge_fact.
- status（状态汇报）: a few paragraphs on where the project stands, for the morning card.

Both read the same input (`build_input`), capped by `review_input_chars` so a big project cannot overflow the model.
This module decides nothing about who receives what: callers in main.py send cards, using `text` for the body.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone

import absorb
import ai_client
import candidates
import db
import project_profile
import reconcile
import settings
import similarity

log = logging.getLogger(__name__)

REVIEW, STATUS = "review", "status"
ORIGIN = "review"                 # candidates.origin of the changes a review proposes
SYSTEM_ACTOR = "system:review"    # who approved them in 直接清洗 mode
TIDY_DAYS = 7                     # 用无感支持的项目隔几天在后台整理一次

MODE_REPORT, MODE_DIRECT = "report_only", "direct_cleanup"
MODE = settings.define(
    "nightly_review_mode", group="AI 洗盘", label="洗盘模式", kind="choice", default=MODE_REPORT,
    choices=((MODE_REPORT, "仅报告（推荐）"), (MODE_DIRECT, "直接清洗")),
    description="仅报告：报告里的改动建议进待审建议，由 PM 逐条入库；直接清洗：建议自动入库（记在审核记录里，"
                "可在收件箱撤回）。飞书 /admin review mode 改的也是这一项。")
INPUT_CHARS = settings.define(
    "review_input_chars", group="AI 洗盘", label="洗盘输入上限", kind="int", default=30000, minimum=2000,
    maximum=400000, unit="字",
    description="洗盘和状态汇报带给模型的事项和待办总字数上限；超出时优先保留优先级高、最近更新的，报告里注明只看了多少条。")
MAX_CHANGES = settings.define(
    "review_max_changes", group="AI 洗盘", label="每次最多改动建议", kind="int", default=20, minimum=0, maximum=100,
    unit="条", description="一次洗盘最多提出多少条台账改动（进待审建议，或直接清洗时自动入库）。0 表示只写报告。")
KEEP_DAYS = settings.define(
    "report_keep_days", group="AI 洗盘", label="报告保留", kind="int", default=180, minimum=7, maximum=3650,
    unit="天", description="洗盘和状态汇报的运行记录保留多少天（每天备份时清理）。")

_MODE_ALIASES = {
    "report": MODE_REPORT, "report_only": MODE_REPORT, "only_report": MODE_REPORT, "仅报告": MODE_REPORT,
    "direct": MODE_DIRECT, "direct_cleanup": MODE_DIRECT, "cleanup": MODE_DIRECT, "直接清洗": MODE_DIRECT,
}
# 洗盘能提的改动：关闭、归档、补字段、合并、新待办、新风险。不改人员、定时任务和项目档案。
CHANGE_KINDS = ("update_fact", "update_todo", "merge_fact", "merge_todo", "new_todo", "new_fact")
_ADD_KINDS = ("new_todo", "new_fact")
_LIST_CAP = 20            # 疑似重复的组、待审的新增、近期关闭的待办：各最多列几行
_NEW_FACT_TYPES = ("risk", "issue")

_TYPE_ZH = {"risk": "风险", "issue": "问题", "blocker": "阻塞", "dependency": "依赖", "milestone": "里程碑",
            "decision": "决策", "team": "人员", "client": "客户", "org": "组织", "process": "流程", "knowledge": "知识"}
_PRIO_ZH = {"high": "高", "medium": "中", "low": "低"}
_BODY_CHARS = 200


def mode() -> str:
    return MODE.get()


def normalize_mode(value: str) -> str | None:
    return _MODE_ALIASES.get(str(value or "").strip().lower())


def mode_label(value: str) -> str:
    return "直接清洗" if value == MODE_DIRECT else "仅报告"


# ── 输入 ─────────────────────────────────────────────────────

@dataclass
class Input:
    text: str
    counts: str      # 给模型和报告看的一句话：共多少、列了多少
    meta: dict       # 记进 project_reports.input


def _fact_lines(row: dict) -> str:
    meta = [f"[{_TYPE_ZH.get(row['type'], row['type'])}]"]
    meta += [f"{label}:{value}" for label, value in (
        ("优先级", _PRIO_ZH.get(row["priority"], row["priority"])), ("负责人", row["owner"]),
        ("截止", row["due_date"]), ("更新", (row["updated_at"] or "")[:10])) if value]
    body = " ".join((row["body"] or "").split())[:_BODY_CHARS]
    return f"F{row['id']} {' '.join(meta)}\n  标题: {row['title']}" + (f"\n  正文: {body}" if body else "")


def _todo_lines(row: dict) -> str:
    meta = [f"{label}:{value}" for label, value in (
        ("优先级", _PRIO_ZH.get(row["priority"], row["priority"])), ("负责人", row["owner"]),
        ("截止", row["due_date"]), ("来源", f"F{row['source_fact_id']}" if row.get("source_fact_id") else ""),
        ("更新", (row["updated_at"] or "")[:10])) if value]
    body = " ".join((row["body"] or "").split())[:_BODY_CHARS]
    return f"T{row['id']} [待办] {' '.join(meta)}\n  标题: {row['title']}" + (f"\n  正文: {body}" if body else "")


def _take(blocks: list[str], budget: int) -> list[str]:
    taken, used = [], 0
    for block in blocks:
        if used + len(block) + 1 > budget:
            break
        taken.append(block)
        used += len(block) + 1
    return taken


def _duplicate_lines(todos: list[dict], facts: list[dict]) -> list[str]:
    """互相像的在用条目（similarity.groups，看全部，不受上面列出条数的限制），给模型合并用。"""
    lines = []
    for prefix, rows in (("T", todos), ("F", facts)):
        titles = {row["id"]: row["title"] for row in rows}
        for members in similarity.groups(list(titles.items()))[:_LIST_CAP]:
            lines.append("；".join(f"{prefix}{number}「{titles[number][:40]}」" for number in members))
    return lines


def _pending_lines(project: str) -> list[str]:
    """还在等人审的新增建议（任何来源）：模型不要换个说法再提一遍。"""
    rows = [row for row in db.list_candidates(projects=[project], status="pending")
            if row["payload"].get("kind") in _ADD_KINDS]
    return [f"[{'待办' if row['payload']['kind'] == 'new_todo' else '事项'}] {row['payload'].get('title', '')[:60]}"
            for row in rows[:_LIST_CAP]]


def _closed_lines(project: str, now: datetime) -> list[str]:
    since = reconcile.closed_since(now)
    if not since:
        return []
    return [f"T{row['id']} [{'已完成' if row['status'] == 'done' else '已作废'} {(row['updated_at'] or '')[:10]}]"
            f" {row['title'][:60]}" for row in db.closed_todos(project, since, limit=_LIST_CAP)]


def build_input(project: str, *, budget: int | None = None, now: datetime | None = None) -> Input | None:
    """项目档案（栏目声明给 report 用的），加上在用事项和进行中待办，按 db.review_rows 的顺序（重要的在前）
    排成文本；再附三段防重复的参考：疑似重复的在用条目、还在等审的新增建议、近期关闭的待办。
    事项和待办总长不超过 budget：参考段最多占八分之一，待办最多占四分之一，余下给事项；档案另有自己的上限。
    没有任何事项和待办时返回 None。"""
    facts, todos = db.review_rows(project)
    if not facts and not todos:
        return None
    budget = budget or INPUT_CHARS.get()
    now = now or datetime.now()
    open_todos = [dict(row) for row in db.list_todos(status="open", project=project)]
    extras = [(title, _take(lines, budget // 8 // 3)) for title, lines in (
        ("【疑似重复的在用条目（每行一组，同一件事请用 merge_todo / merge_fact 合并，不是同一件就不用管）】",
         _duplicate_lines(open_todos, facts)),
        ("【已提出、还在等人审的新增（不要再提，换个说法也不要）】", _pending_lines(project)),
        ("【近期已完成或作废的待办（不要再提成新待办，除非资料表明要重做）】", _closed_lines(project, now)))]
    extra_used = sum(len(line) + 1 for _, lines in extras for line in lines)
    todo_blocks = _take([_todo_lines(t) for t in todos], budget // 4)
    fact_blocks = _take([_fact_lines(f) for f in facts],
                        budget - extra_used - sum(len(b) + 1 for b in todo_blocks))
    profile = project_profile.for_consumer(project, "report", "pm")
    sections = [f"【项目档案】\n{profile}"] if profile else []
    if fact_blocks:
        sections.append("【在用事项】\n" + "\n".join(fact_blocks))
    if todo_blocks:
        sections.append("【进行中待办】\n" + "\n".join(todo_blocks))
    sections += [title + "\n" + "\n".join(lines) for title, lines in extras if lines]
    total_todos = len(open_todos)
    truncated = len(fact_blocks) < len(facts) or len(todo_blocks) < total_todos
    counts = f"共 {len(facts)} 条在用事项、{total_todos} 条进行中待办"
    if truncated:
        counts += (f"（篇幅所限只列出其中 {len(fact_blocks)} 条事项、{len(todo_blocks)} 条待办，"
                   "优先级高、最近更新的在前；没列出的不要下结论，新提的待办系统会再和全部台账对账去重）")
    meta = {"facts": len(facts), "todos": total_todos, "shown_facts": len(fact_blocks),
            "shown_todos": len(todo_blocks), "truncated": truncated, "profile": bool(profile),
            "duplicate_groups": len(extras[0][1]), "pending_adds": len(extras[1][1]), "closed_todos": len(extras[2][1]),
            "chars": sum(map(len, sections))}
    return Input("\n\n".join(sections), counts, meta)


# ── 运行 ─────────────────────────────────────────────────────

@dataclass
class Result:
    report_id: int
    status: str                  # ok / failed
    mode: str = ""
    body: str = ""
    error: str = ""
    queued: list[int] | None = None   # 进了待审建议的改动（直接清洗时已自动入库）
    applied: int = 0
    failed: list[str] | None = None   # 直接清洗时入库失败的原因
    dropped: list[str] | None = None  # 没进队列的原因（重复、编号不对等）
    repeats: int = 0                  # 新提的条目里和已有台账或之前的建议重复、没再提的条数


def _usable_changes(changes) -> list[dict]:
    usable = []
    for item in changes if isinstance(changes, list) else []:
        if not isinstance(item, dict) or item.get("kind") not in CHANGE_KINDS:
            continue
        if item["kind"] == "new_fact" and item.get("type") not in _NEW_FACT_TYPES:
            continue
        usable.append(item)
    return usable[:MAX_CHANGES.get()]


def _start(project: str, kind: str, *, trigger: str, requested_by: str, run_mode: str, inp: Input) -> int:
    return db.add_report(project=project, kind=kind, day=date.today().isoformat(), trigger=trigger,
                         requested_by=requested_by, mode=run_mode, input=inp.meta, status="running")


async def _dedupe(project: str, changes: list[dict], now: datetime) -> tuple[list[dict], list[str], list[dict]]:
    """新提的待办、事项先对账（reconcile.run，最多一次模型调用）：基本一样的不再提，像的由模型判断新增、并入已有
    （改成补充进展、日期、负责人）还是重复。改已有条目的原样放行。
    返回 (要送审的, 没再提的原因, 对账调用的用量)；和在用条目是同一件的，顺手刷新那条的核对时间。"""
    if not any(item.get("kind") in _ADD_KINDS for item in changes):
        return changes, [], []
    usages: list[dict] = []
    checked = await reconcile.run(project, changes, model_call=absorb.call_model, calls_left=1,
                                  record_call=usages.append, now=now)
    await asyncio.to_thread(reconcile.settle, checked, project, now)
    return checked.proposals, checked.repeats(), usages


def _tidying(changes: list[dict]) -> list[dict]:
    """每周整理只留合并重复和关闭、归档旧条目；不要它猜的日期、负责人、优先级，也不新建条目。"""
    return [item for item in changes if item["kind"].startswith("merge_") or item.get("field") == "status"]


async def tidy(project: str, *, now: datetime | None = None) -> Result | None:
    """用无感支持的项目：每周在后台整理一次，报告只留在后台。每天调一次，离上次成功不到一周就不跑，失败的第二天重试。"""
    now = now or datetime.now(timezone.utc)
    last = await asyncio.to_thread(latest, project, REVIEW)
    if last and (now.astimezone(db.SHANGHAI).date() - date.fromisoformat(last["day"])).days < TIDY_DAYS:
        return None
    return await run_review(project, run_mode=MODE_REPORT, keep=_tidying, now=now)


async def run_review(project: str, *, run_mode: str | None = None, trigger: str = "schedule", requested_by: str = "",
                     inp: Input | None = None, now: datetime | None = None,
                     keep: Callable[[list[dict]], list[dict]] = list) -> Result | None:
    """洗盘一个项目：写报告，把改动建议对账去重后放进待审建议；直接清洗模式下立即入库。不发卡片（见 deliver）。
    keep 挑出要留下的改动。项目没有在用条目时返回 None，不记运行。"""
    now = now or datetime.now(timezone.utc)
    inp = inp or await asyncio.to_thread(build_input, project)
    if not inp:
        return None
    run_mode = run_mode or mode()
    report_id = await asyncio.to_thread(_start, project, REVIEW, trigger=trigger, requested_by=requested_by,
                                        run_mode=run_mode, inp=inp)
    try:
        parsed, usage = await ai_client.review_project(project, inp.text, counts=inp.counts,
                                                       max_changes=MAX_CHANGES.get())
    except Exception as exc:
        log.exception("review failed project=%s", project)
        await asyncio.to_thread(db.update_report, report_id, status="failed", error=str(exc)[:500])
        return Result(report_id, "failed", run_mode, error=str(exc))
    changes, repeated, extra_usage = await _dedupe(project, keep(_usable_changes(parsed.get("changes"))), now)
    ids, dropped = await asyncio.to_thread(candidates.queue, project, ORIGIN, changes,
                                           origin_ref=f"report:{report_id}")
    result = Result(report_id, "ok", run_mode, body=str(parsed["report"]).strip(), queued=ids,
                    dropped=[*repeated, *dropped], failed=[], repeats=len(repeated))
    if run_mode == MODE_DIRECT and ids:
        for outcome in await asyncio.to_thread(candidates.auto_approve, ids, SYSTEM_ACTOR):
            if outcome.get("ok"):
                result.applied += 1
            else:
                result.failed.append(outcome.get("message", ""))
    if result.dropped:
        log.info("review project=%s report=%s dropped %d changes: %s", project, report_id, len(result.dropped),
                 result.dropped[:5])
    if extra_usage:
        usage = {**(usage or {}), "reconcile": extra_usage}
    await asyncio.to_thread(db.update_report, report_id, status="ok", body=result.body,
                            summary=str(parsed.get("summary") or "").strip()[:500], usage=usage,
                            input={**inp.meta, "repeats": len(repeated)})
    return result


async def run_status(project: str, *, trigger: str = "schedule", requested_by: str = "",
                     inp: Input | None = None) -> Result | None:
    """项目状态汇报。项目没有在用条目时返回 None。"""
    inp = inp or await asyncio.to_thread(build_input, project)
    if not inp:
        return None
    report_id = await asyncio.to_thread(_start, project, STATUS, trigger=trigger, requested_by=requested_by,
                                        run_mode="", inp=inp)
    try:
        body, usage = await ai_client.project_status(project, inp.text, counts=inp.counts)
    except Exception as exc:
        log.exception("status report failed project=%s", project)
        await asyncio.to_thread(db.update_report, report_id, status="failed", error=str(exc)[:500])
        return Result(report_id, "failed", error=str(exc))
    await asyncio.to_thread(db.update_report, report_id, status="ok", body=body, usage=usage)
    return Result(report_id, "ok", body=body)


async def deliver(results: list[Result]) -> int:
    """仅报告模式：把这些洗盘新提的改动立即发给各项目的审核人（不等推送节奏）。返回发出卡片的项目数。"""
    ids = [i for r in results if r and r.status == "ok" and r.mode != MODE_DIRECT for i in (r.queued or [])]
    return await candidates.deliver(ids) if ids else 0


# ── 展示 ─────────────────────────────────────────────────────

def latest(project: str, kind: str) -> dict | None:
    rows = db.list_reports(project, kind, limit=1)
    return rows[0] if rows else None


_STATE_LABELS = (("pending", "待审"), ("approved", "已入库"), ("ignored", "已忽略"), ("reverted", "已撤回"),
                 ("expired", "已过期"), ("failed", "未能入库"))


def changes_line(report: dict) -> str:
    """洗盘报告提的改动现在怎样了（从待审建议实时读）；没提改动时为空。"""
    rows = db.list_candidates(origin_ref=f"report:{report['id']}", status=None)
    if not rows:
        return ""
    by_status: dict[str, int] = {}
    for row in rows:
        by_status[row["status"]] = by_status.get(row["status"], 0) + 1
    parts = [f"{label} {by_status[key]}" for key, label in _STATE_LABELS if by_status.get(key)]
    how = "已自动入库，可在收件箱撤回" if report.get("mode") == MODE_DIRECT else "在收件箱（/inbox）逐条处理"
    return f"本次提出 {len(rows)} 条台账改动：{'、'.join(parts)}。{how}。"


def repeats_line(report: dict) -> str:
    """新提的条目里有几条和已有台账或之前的建议重复、没再提；没有时为空。"""
    repeats = (report.get("input") or {}).get("repeats")
    return f"另有 {repeats} 条新增和已有待办、事项或之前的建议重复，没有再提。" if repeats else ""


def text(report: dict | None) -> str | None:
    """报告正文；洗盘报告末尾加一行改动的处理情况，输入被截断时注明。"""
    if not report:
        return None
    lines = [report["body"]]
    meta = report.get("input") or {}
    if meta.get("truncated"):
        lines.append(f"（本次只看了 {meta.get('shown_facts')}/{meta.get('facts')} 条事项、"
                     f"{meta.get('shown_todos')}/{meta.get('todos')} 条待办）")
    if report["kind"] == REVIEW:
        lines += [changes_line(report), repeats_line(report)]
    return "\n\n".join(filter(None, lines))


def prune() -> int:
    return db.prune_reports(KEEP_DAYS.get())


def history(project: str, *, kind: str | None = None, limit: int = 10) -> list[dict]:
    """最近的运行记录（含失败的），给后台和查询工具用。"""
    return [{key: row[key] for key in ("id", "kind", "day", "trigger", "mode", "status", "summary", "error",
                                         "created_at")} | {"input": row["input"]}
            for row in db.list_reports(project, kind, status=None, limit=limit)]
