"""温故知新：待审队列（docs/项目自动化/温故知新.md 第 4 节）。界面上叫「待审建议」，入口 /inbox 叫「收件箱」。

AI-proposed ledger changes wait here until a person approves or ignores them. The queue exists only because
people review slowly: a card may be clicked days later, long after the 30-minute `pending_notes` would have
expired. After review only the row (with its fingerprint) stays, so an ignored change is not proposed again.

Two ways in, one way out:
- `submit`: proposals from a conversation turn become one batch and one card in that chat, right away.
- collectors (`register_collector`): background sources such as meeting action items return proposals for a
  project; `collect` queues new ones and `push` sends them to the project's reviewers on a schedule.
  Absorption (absorb.py) queues what it finds in project materials with `queue`, the same way.
- `review`: approve or ignore one change. Approving re-checks it through `ledger` and writes it in the same
  transaction that records the decision, so repeated or concurrent clicks write once.

Nothing here knows about a specific source or target type: sources only add a collector, targets only
register with `ledger`. Permissions come from `access`, SQL from `db`.
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Callable

import access
import autonomy
import db
import ledger
import notify
import quiet
import reconcile
import settings
import views
import wording
import workspace

log = logging.getLogger(__name__)

PAGE = 10
CHAT = "chat"
_STAMP = "%Y-%m-%d %H:%M:%S"  # same text form as SQLite CURRENT_TIMESTAMP (UTC)

PUSH_GAP = settings.define(
    "candidate_push_gap_hours", group="待审建议", label="推送间隔", kind="float", default=4, minimum=0.5,
    maximum=168, unit="小时",
    description="会议行动项等后台来源的待审建议，同一项目两次私聊推送的最短间隔；期间新来的并入下一张卡。")
QUIET_HOURS = settings.define(
    "candidate_quiet_hours", group="待审建议", label="免打扰时段", kind="text", default="21-8",
    check=settings.hour_range,
    description="北京时间整点「起-止」，此时段内不推送待审建议，如 21-8 表示 21:00 到次日 8:00；起止相同表示不设。")
TTL_DAYS = settings.define(
    "candidate_ttl_days", group="待审建议", label="有效期", kind="float", default=30, minimum=1, maximum=365,
    unit="天", description="待审建议多少天内可以入库；过期后标为已过期（每天 03:10 清理）。")

DIRECT = settings.define(
    "candidate_chat_direct", group="待审建议", label="对话里直接入库", kind="choice", default="off",
    choices=(("off", "都先发待审建议卡，点「入库」才写入（默认）"),
             ("new_todo", "PM 私聊里亲口要加的新待办直接入库，卡片上可撤回")),
    per_project=True,
    description="只对项目 PM 本人在私聊里明确说的改动生效；会议、资料等后台来源和其他类型的改动仍要在卡片上点「入库」。"
                "可在项目页按项目设置。打开了无感支持的项目不看这一项：本人亲口说的都直接记下。")
# 每个选项允许直接入库的改动：(目标类型, 操作)
_DIRECT_CHANGES = {"off": frozenset(), "new_todo": frozenset({("todo", "add")})}
# 无感支持的项目：本人亲口说的都直接记，能撤回。人员和组织归管理员定，定时任务仍要点一下确认
_SAID_CHANGES = frozenset({(kind, op) for kind in ("todo", "fact") for op in ("add", "update", "merge", "supersede", "link")}
                          | {("profile", "set"), ("project_person", "link")})


def direct_changes(project: str) -> frozenset:
    """这个项目里哪些改动在对话中可以不经卡片直接入库。"""
    if not project or access.is_unbound(project):
        return frozenset()
    if quiet.enabled(project):
        return _SAID_CHANGES
    return _DIRECT_CHANGES.get(DIRECT.get(project=project), frozenset())


def written_at_once(user: dict | None, project: str, target: tuple[str, str], payload: dict) -> bool:
    """本人亲口说的这一条能不能不点卡片就写入：项目允许这类改动，本人也有权确认它（新建人员的只有管理员能定）。"""
    return (target in direct_changes(project) and access.is_active_staff(user)
            and access.can_review(user, project, target[0], payload))


_collectors: dict[str, Callable[[str], list[dict]]] = {}


def register_collector(origin: str, collect_fn: Callable[[str], list[dict]]) -> None:
    """collect_fn(project) returns proposals (ledger shape) plus optional `origin_ref` and `reason`."""
    _collectors[origin] = collect_fn


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime(_STAMP)


def _parse(stamp: str) -> datetime:
    return datetime.strptime(stamp[:19], _STAMP).replace(tzinfo=timezone.utc)


def _ttl() -> timedelta:
    return timedelta(days=TTL_DAYS.get())


def _stale(candidate: dict, now: datetime | None = None) -> bool:
    seen = candidate["payload"].get("seen_at") or candidate["created_at"]      # 又被提到过的从那时重新算（reconcile.note_again）
    return candidate["status"] == "pending" and (now or _now()) - _parse(seen) > _ttl()


# ── 入队 ─────────────────────────────────────────────────────

def _shown(value, limit: int = 200) -> str:
    return " ".join(str(value or "").split())[:limit]


def _display(item: dict) -> dict:
    """Where a background change came from, kept for the card only (validation never reads it):
    `evidence` is the material passage, `conflict` the earlier statement it contradicts."""
    extra = {}
    evidence = item.get("evidence")
    if isinstance(evidence, dict) and evidence.get("ref"):
        extra["evidence"] = {key: _shown(evidence.get(key), 120 if key == "quote" else 200)
                             for key in ("ref", "locator", "date", "quote", "how", "to", "exact", "spoken") if evidence.get(key)}
    if item.get("chasing"):         # 对方在催（briefing.py 排进定时消息）
        extra["chasing"] = True
    conflict = item.get("conflict")
    if isinstance(conflict, dict):
        extra["conflict"] = {key: _shown(conflict.get(key)) for key in ("old", "basis", "note") if conflict.get(key)}
    return extra


UNDECIDED = reconcile.UNDECIDED   # 没有人做过决定的：重新起草时可以再提
_CLOSED = ("done", "cancelled", "resolved", "archived")


def closing(payload: dict) -> bool:
    """这条建议是不是「这件事可以关了」。"""
    return payload.get("field") == "status" and payload.get("value") in _CLOSED


def updating(row: dict) -> bool:
    """这条建议是不是要改已经记着的某件事（进展、日期、负责人、状态、被新的结论代替），不是新的事。"""
    return row["op"] in ("update", "supersede") and row["target_type"] in ("todo", "fact")


def _waiting_or_new(conn, project: str, change: ledger.Change, item: dict, fingerprint: str) -> tuple[dict | None, str]:
    """无感支持的项目里「可以关了」怎么算问过：同一件事一次只问一条；答过「还没完」以后，看到新的依据可以再问，
    同一处依据不再问。返回 (正在等回答的那条, 带上依据的指纹)。"""
    evidence = item.get("evidence") or {}
    waiting = next((row for row in db.list_candidates(projects=[project], background=True, conn=conn)
                    if row["target_type"] == change.target_type and row["target_id"] == change.payload["id"]
                    and closing(row["payload"])), None)
    seen = ledger.digest(item.get("origin_ref") or evidence["ref"], evidence.get("quote", ""))
    return waiting, f"{fingerprint}@{seen}"


def _insert(conn, project: str, origin: str, item: dict, *, requested_by: str = "", batch: str = "",
            origin_ref: str = "", revive: bool = False) -> tuple[int | None, dict | None]:
    """Returns (new id, None) or (None, the existing candidate it repeats). With `revive`, a repeated change that
    expired or failed without a decision goes back into the queue and counts as new."""
    change = ledger.from_proposal(item, project)
    fingerprint = ledger.fingerprint(change)
    # A chat card may repeat a change someone ignored before (the person is asking again); a background
    # source may not. Either way a change already waiting for review is not queued twice.
    existing = db.find_candidate(conn, project, fingerprint, statuses=("pending",) if batch else ())
    if not batch and closing(change.payload) and (item.get("evidence") or {}).get("ref") and quiet.enabled(project):
        waiting, fingerprint = _waiting_or_new(conn, project, change, item, fingerprint)
        existing = waiting or db.find_candidate(conn, project, fingerprint)
    if existing and not (revive and existing["status"] in UNDECIDED):
        return None, existing
    payload = {**change.payload, **_display(item)}
    similar = ledger.similar(change, project)
    if similar:
        payload["similar"] = similar
    if existing:
        db.revive_candidate(conn, existing["id"], origin=origin, origin_ref=item.get("origin_ref") or origin_ref,
                            payload=payload, reason=payload.get("reason", ""))
        return existing["id"], None
    candidate_id = db.insert_candidate(
        conn, project=project, origin=origin, origin_ref=item.get("origin_ref") or origin_ref, op=change.op,
        target_type=change.target_type, payload=payload, reason=payload.get("reason", ""),
        fingerprint=fingerprint, requested_by=requested_by, batch=batch,
        target_id=payload.get("id") if change.op != "add" else None,
    )
    return candidate_id, None


@dataclass
class Submitted:
    view: dict | None
    stored: int = 0    # 直接入库的条数
    pending: int = 0   # 还等人点「入库」的条数
    ids: list[int] = field(default_factory=list)


def submit(chat_id: str, project: str, requested_by: str, proposals: list[dict], *, origin: str = CHAT) -> dict | None:
    """Queue one turn's proposals as a batch for this chat; returns the review card (a view), or None if none was valid."""
    return submit_turn(chat_id, project, requested_by, proposals, origin=origin).view


def submit_turn(chat_id: str, project: str, requested_by: str, proposals: list[dict], *, origin: str = CHAT,
                direct: bool = False) -> Submitted:
    """一轮对话的建议入队。`direct`：这些话是提建议的人亲口在私聊里说的；项目设置允许的改动（direct_changes）
    由本人直接入库，和点「入库」一样记录、一样能撤回，卡片上显示已入库和「撤回」。"""
    batch = uuid.uuid4().hex[:12]
    ids: list[int] = []
    with db.transaction(write=True) as conn:
        for item in proposals[:PAGE]:
            try:
                candidate_id, existing = _insert(conn, project or "", origin, item, requested_by=requested_by,
                                                 batch=batch, origin_ref=chat_id)
            except ValueError as exc:
                log.info("proposal dropped chat=%s kind=%s reason=%s", chat_id, item.get("kind"), exc)
                continue
            chosen = candidate_id or (existing or {}).get("id")
            if chosen and chosen not in ids:
                ids.append(chosen)
    if not ids:
        return Submitted(None)
    if direct:
        user = db.get_user(requested_by)
        for candidate in db.get_candidates(ids):
            if candidate["status"] == "pending" and written_at_once(
                    user, candidate["project"], (candidate["target_type"], candidate["op"]), candidate["payload"]):
                review(candidate["id"], requested_by, approve=True)
    rows = db.get_candidates(ids)
    return Submitted(view(rows), stored=sum(c["status"] == "approved" for c in rows),
                     pending=sum(c["status"] == "pending" for c in rows), ids=ids)


def queue(project: str, origin: str, proposals: list[dict], *, revive: bool = False,
          origin_ref: str = "", hold: bool = False) -> tuple[list[int], list[str]]:
    """Queue a background source's proposals for a project now (absorption calls this after reading).

    Returns (new candidate ids, reasons for the ones not queued). A change seen before in any state is not
    queued again, so an ignored change stays quiet until the material says something different. `revive` is for
    a run somebody asked for: changes that expired or failed before anyone decided are proposed again.

    New todos and facts are reconciled first (reconcile.screen): one that repeats a live entry only refreshes its
    check time, one that repeats a recently closed entry or an earlier suggestion is not queued.

    `hold`: nothing is applied yet; the caller checks the lot first and then calls apply_quietly (recheck.py)."""
    screened = reconcile.screen(project, proposals, revive=revive)
    ids, dropped, silent = [], screened.repeats(), quiet.enabled(project)
    for item in screened.proposals:
        if silent and item.get("field") == "note" and (item.get("evidence") or {}).get("ref"):      # 进展里注明出处
            item = {**item, "value": f"{str(item.get('value') or '')[:240].rstrip('。')}（{evidence_name(item['evidence'])}）"}
        try:
            with db.transaction(write=True) as conn:
                candidate_id, _ = _insert(conn, project, origin, item, revive=revive, origin_ref=origin_ref)
        except ValueError as exc:
            dropped.append(str(exc))
            continue
        if candidate_id:
            ids.append(candidate_id)
            if silent and not hold:
                apply_quietly([candidate_id])
    return ids, dropped


def apply_quietly(ids: list[int]) -> None:
    """按「记忆自动更新」选的档，能不问就改的直接改好。"""
    for candidate_id in ids:
        if autonomy.by_itself(db.get_candidate(candidate_id)):
            auto_approve([candidate_id], autonomy.ACTOR)


def evidence_name(evidence: dict) -> str:
    """依据的说法，给人看：会议名或文件名，加日期。"""
    ref = str(evidence.get("ref") or "")
    if re.fullmatch(r"M\d+", ref):
        meeting = db.get_meeting(int(ref[1:])) or {}
        name, day = f"会议《{_shown(meeting.get('title') or '未命名会议', 30)}》", meeting.get("day") or ""
    else:
        name, day = f"《{_shown(PurePosixPath(ref).stem, 40)}》", ""
    day = evidence.get("date") or day
    return f"{name}{day[5:10]}" if day else name


def _with_later(payload: dict) -> dict:
    """要记的话后来有了不一样的说法（recheck.py）：点了记下来，把后来的说法一起写进去，不只留旧的。"""
    later = payload.get("later")
    if not later or not (payload["kind"].startswith("new_") or payload.get("field") == "note"):
        return {}
    said = f"后来{evidence_name(later)}里说「{later['quote']}」"
    if payload.get("field") == "note":
        return {"value": f"{str(payload['value'])[:190]}；{said}"}
    return {"body": "\n".join(filter(None, (payload.get("body"), said)))}


def collect() -> int:
    """Run every collector for every active project; returns how many new changes were queued."""
    added = 0
    for project in db.list_projects(active_only=True):
        name = project["name"]
        if access.is_unbound(name):
            continue
        for origin, collect_fn in _collectors.items():
            try:
                proposals = collect_fn(name)
            except Exception:
                log.exception("candidate collector failed origin=%s project=%s", origin, name)
                continue
            screened = reconcile.screen(name, proposals)
            if screened.dropped:   # 每轮都会再收一遍，不刷日志
                log.debug("candidate collector origin=%s project=%s repeats: %s", origin, name, screened.dropped[:5])
            for item in screened.proposals:
                try:
                    with db.transaction(write=True) as conn:
                        candidate_id, _ = _insert(conn, name, origin, item)
                except ValueError as exc:
                    log.warning("candidate skipped origin=%s project=%s ref=%s reason=%s",
                                origin, name, item.get("origin_ref", ""), exc)
                    continue
                added += candidate_id is not None
    if added:
        log.info("candidates collected: %d new", added)
    return added


# ── 审核 ─────────────────────────────────────────────────────

def _label(candidate: dict) -> str:
    """How a change is named in toasts and lists: its title, not its internal number."""
    payload = candidate["payload"]
    title = (payload.get("title") or payload.get("entity_title") or payload.get("name") or payload.get("when_text")
             or "这条建议")
    return f"「{title[:20]}」"


def _done_text(candidate: dict) -> str:
    return {"approved": "已入库", "ignored": "已忽略", "expired": "已过期，未入库", "reverted": "已撤回",
            "failed": f"未入库：{candidate.get('error', '')}"}.get(candidate["status"], "已处理")


def review(candidate_id: int, actor: str, *, approve: bool, amend: dict | None = None) -> dict:
    """Approve or ignore one change. Returns {"ok", "message", "status"}; repeated clicks are harmless.

    `amend` holds payload values the reviewer changed on the card; the result is validated like any proposal."""
    user = db.get_user(actor) if actor else None
    return _decide(candidate_id, actor, approve=approve, amend=amend,
                   allowed=lambda c: access.can_review(user, c["project"], c["target_type"], c["payload"]))


def auto_approve(ids: list[int], actor: str) -> list[dict]:
    """Approve changes a scheduled job decided by itself (the daily review in 直接清洗 mode), recorded under `actor`
    (e.g. "system:review"). Same checks, record and undo as a person's approval; only the permission check differs."""
    return [_decide(candidate_id, actor, approve=True, allowed=lambda c: True) for candidate_id in ids]


def _decide(candidate_id: int, actor: str, *, approve: bool, allowed: Callable[[dict], bool],
            amend: dict | None = None) -> dict:
    try:
        with db.transaction(write=True) as conn:
            candidate = db.get_candidate(candidate_id, conn=conn)
            if not candidate:
                return {"ok": False, "status": "", "message": "找不到这条建议，可能已被删除"}
            if not allowed(candidate):
                return {"ok": False, "status": candidate["status"],
                        "message": f"无权限：你不能处理项目「{candidate['project'] or '本会话'}」的这条建议"}
            if _stale(candidate):
                db.finish_candidate(conn, candidate_id, "expired", reviewer="")
                return {"ok": False, "status": "expired", "message": f"{_label(candidate)}已过期，未入库"}
            if candidate["status"] != "pending":
                return {"ok": True, "status": candidate["status"], "already": True,
                        "message": f"{_label(candidate)}{_done_text(candidate)}"}
            if not approve:
                db.finish_candidate(conn, candidate_id, "ignored", reviewer=actor)
                return {"ok": True, "status": "ignored", "message": f"已忽略{_label(candidate)}"}
            conn.execute("SAVEPOINT candidate_apply")
            try:
                amend = {**_with_later(candidate["payload"]), **(amend or {})}
                change = ledger.from_proposal({**candidate["payload"], **amend}, candidate["project"])
                target_id = ledger.apply(change, project=candidate["project"], actor=actor, conn=conn)
            except (ValueError, workspace.WorkspaceError) as exc:
                conn.execute("ROLLBACK TO candidate_apply")
                conn.execute("RELEASE candidate_apply")
                db.finish_candidate(conn, candidate_id, "failed", reviewer=actor, error=str(exc))
                return {"ok": False, "status": "failed", "message": f"{_label(candidate)}未入库：{exc}"}
            conn.execute("RELEASE candidate_apply")
            if amend or change.payload.get("old_value") != candidate["payload"].get("old_value"):
                # Keep what was written and what it replaced: `undo` restores exactly that.
                db.amend_candidate(conn, candidate_id, {**change.payload, **_display(candidate["payload"])})
            db.finish_candidate(conn, candidate_id, "approved", reviewer=actor, target_id=target_id)
            return {"ok": True, "status": "approved", "target_id": target_id, "message": f"已入库{_label(candidate)}"}
    except Exception:
        # Nothing was written: the whole transaction rolled back and the change is still pending.
        log.exception("candidate review failed id=%s", candidate_id)
        return {"ok": False, "status": "pending", "message": "保存失败，请稍后重试。"}


def decide(project: str, origin: str, item: dict, actor: str) -> dict:
    """A decision someone just made on a form of ours (not a suggestion from a model): queue the change and approve
    it under their name, so it is checked, recorded and undoable like any other. Returns what `review` returns."""
    with db.transaction(write=True) as conn:
        candidate_id, existing = _insert(conn, project, origin, item, requested_by=actor, batch=uuid.uuid4().hex[:12])
    return {**review(candidate_id or existing["id"], actor, approve=True), "candidate_id": candidate_id or existing["id"]}


def undo(candidate_id: int, actor: str) -> dict:
    """Take back one approved change, if what it wrote is still as it left it. Returns {"ok", "message", "status"}."""
    user = db.get_user(actor) if actor else None
    try:
        with db.transaction(write=True) as conn:
            candidate = db.get_candidate(candidate_id, conn=conn)
            if not candidate:
                return {"ok": False, "status": "", "message": "找不到这条建议，可能已被删除"}
            if not access.can_review(user, candidate["project"], candidate["target_type"], candidate["payload"]):
                return {"ok": False, "status": candidate["status"], "message": "无权限：你不能处理这条改动"}
            if candidate["status"] != "approved":
                return {"ok": False, "status": candidate["status"],
                        "message": f"{_label(candidate)}{_done_text(candidate)}，没有可撤回的"}
            ledger.undo(ledger.Change(candidate["target_type"], candidate["op"], candidate["payload"]),
                        project=candidate["project"], target_id=candidate["target_id"], actor=actor, conn=conn)
            db.finish_candidate(conn, candidate_id, "reverted", reviewer=actor)
    except ValueError as exc:       # nothing was written: the transaction rolled back
        return {"ok": False, "status": "approved", "message": f"{_label(candidate)}{exc}"}
    return {"ok": True, "status": "reverted", "message": f"已撤回{_label(candidate)}"}


def withdraw(ids: list[int]) -> None:
    """Close pending changes nobody decided on (the run that proposed them was called off). Like expired ones, they
    can be proposed again when somebody asks for a new run."""
    with db.transaction(write=True) as conn:
        for candidate in db.get_candidates(ids, conn=conn):
            if candidate["status"] == "pending":
                db.finish_candidate(conn, candidate["id"], "expired", reviewer="")


def withdraw_from(origin: str, origin_ref: str, *, keep_project: str = "", conn=None) -> int:
    """资料换了归属（会议改到别的项目、被忽略）：它在其他项目里还没人审的建议收回（记为过期）。
    keep_project 里的保留。返回收回的条数。"""
    with nullcontext(conn) if conn is not None else db.transaction(write=True) as conn:
        stale = [c["id"] for c in db.pending_candidates_from(conn, origin, origin_ref)
                 if not keep_project or c["project"] != keep_project]
        for candidate_id in stale:
            db.finish_candidate(conn, candidate_id, "expired", reviewer="")
    return len(stale)


def handle_card(value: dict, actor: str) -> dict:
    """Feishu callback for the review card. The card carries candidate ids only; state comes from the DB."""
    ids = [int(i) for i in value.get("ids") or [] if str(i).isdecimal()][:PAGE]
    result = _handle_card(value, actor, ids)
    if _plain(db.get_candidates(ids or [int(value.get("id", 0))])):
        result["toast"]["content"] = quiet.soften(result["toast"]["content"])
    return result


def _handle_card(value: dict, actor: str, ids: list[int]) -> dict:
    action = value.get("action", "")
    if action == "candidate_undo":
        result = undo(int(value.get("id", 0)), actor)
        toast = {"type": "success" if result["ok"] else "error", "content": result["message"][:60]}
        shown = ids or [int(value.get("id", 0))]
        return {"toast": toast, "card": {"type": "raw", "data": view(db.get_candidates(shown))}}
    if action == "candidate_more":
        card = inbox_card(db.get_user(actor) if actor else None, exclude=ids)
        if not card:
            return {"toast": {"type": "info", "content": "没有更多待审建议"}}
        return {"toast": {"type": "info", "content": "已加载下一批"}, "card": {"type": "raw", "data": card}}
    bulk = action in ("candidate_approve_all", "candidate_ignore_all")
    handled_before = 0
    if action in ("candidate_approve", "candidate_ignore"):
        targets = [int(value.get("id", 0))]
    elif bulk:
        rows = db.get_candidates(ids)
        targets = [c["id"] for c in rows if c["status"] == "pending"]
        handled_before = len(rows) - len(targets)
    else:
        return {"toast": {"type": "info", "content": "该按钮已失效"}}
    approve = action.startswith("candidate_approve")
    verb = "入库" if approve else "忽略"
    results = [review(candidate_id, actor, approve=approve) for candidate_id in targets]
    failed = [r for r in results if not r["ok"]]
    if not bulk:
        toast = {"type": "success" if results[0]["ok"] else "error", "content": results[0]["message"][:60]}
    elif not results:
        # 本页已没有待审的（比如卡片还没刷新又点了一次）：说清楚，不报「已忽略 0 项」
        toast = {"type": "info", "content": f"这一页的 {handled_before} 项都处理过了，没有要{verb}的"}
    else:
        done = len(results) - len(failed)
        content = f"已{verb} {done} 项" + (f"，另外 {handled_before} 项之前已处理" if handled_before else "")
        content += f"，{len(failed)} 项未处理：{failed[0]['message'][:30]}" if failed else ""
        toast = {"type": "error" if failed else "success", "content": content}
    shown = ids or targets
    remaining = None
    if value.get("inbox"):
        user = db.get_user(actor) if actor else None
        remaining = sum(1 for c in reviewable(user) if c["id"] not in set(shown) and not _stale(c))
    card = view(db.get_candidates(shown), remaining=remaining)
    return {"toast": toast, "card": {"type": "raw", "data": card}}


def chat_batch(chat_id: str) -> list[dict]:
    """The candidates of the newest card sent in this chat."""
    batch = db.latest_candidate_batch(chat_id)
    return db.list_candidates(batch=batch, status=None) if batch else []


def confirm_text(chat_id: str, actor: str, *, approve: bool) -> tuple[int, int] | None:
    """Typed 「保存」/「跳过」: act on the pending changes of the chat's newest card. None if there are none."""
    pending = [c for c in chat_batch(chat_id) if c["status"] == "pending"]
    if not pending:
        return None
    results = [review(c["id"], actor, approve=approve) for c in pending]
    done = sum(1 for r in results if r["ok"])
    return done, len(results) - done


# ── 推送、查看与过期 ─────────────────────────────────────────

def quiet_now(now: datetime | None = None) -> bool:
    """Inside the do-not-disturb hours (candidate_quiet_hours, Beijing time)? Other pushes use it too."""
    return _quiet((now or _now()).astimezone(db.SHANGHAI).hour)


def _quiet(hour: int) -> bool:
    start, _, end = QUIET_HOURS.get().partition("-")  # 格式已由 settings.hour_range 保证
    start_hour, end_hour = int(start), int(end)
    if start_hour == end_hour:
        return False
    return start_hour <= hour or hour < end_hour if start_hour > end_hour else start_hour <= hour < end_hour


async def push(now: datetime | None = None) -> int:
    """Send background changes nobody has seen yet to each project's reviewers, one card per reviewer;
    returns how many projects had changes delivered.

    A project gets at most one push per `candidate_push_gap_hours` (default 4), none in quiet hours
    (`candidate_quiet_hours`, default 21-8 Beijing time); what arrives meanwhile goes into the next card.
    Projects on quiet support get no such cards: their changes stay unconfirmed and briefing.py asks when it matters.
    """
    now = now or _now()
    if quiet_now(now):
        return 0
    gap = timedelta(hours=PUSH_GAP.get())
    due: dict[str, list[dict]] = {}
    for project in db.projects_with_unpushed_candidates():
        if quiet.enabled(project):
            continue
        last = db.last_candidate_push(project)
        if last and now - _parse(last) < gap:
            continue
        fresh = [c for c in db.list_candidates(projects=[project], background=True, unpushed=True)
                 if not _stale(c, now)]
        if fresh:
            due[project] = fresh
    return await _send_to_reviewers(due, now)


async def deliver(ids: list[int]) -> int:
    """Send these queued changes to their reviewers now, outside the push rhythm (a run that has just finished,
    like the morning review); marks them pushed. Returns how many projects got cards."""
    now = _now()
    by_project: dict[str, list[dict]] = {}
    for candidate in await asyncio.to_thread(db.get_candidates, ids):
        if candidate["status"] == "pending" and not _stale(candidate, now) and not quiet.enabled(candidate["project"]):
            by_project.setdefault(candidate["project"], []).append(candidate)
    return await _send_to_reviewers(by_project, now)


async def _send_to_reviewers(by_project: dict[str, list[dict]], now: datetime) -> int:
    """One card per reviewer with the changes they may approve, across all the given projects (someone who
    reviews several projects gets one card): project changes go to the project's staff, organization changes
    (people) to the admins. Marks what was delivered as pushed; returns how many projects had something delivered."""
    recipients: dict[str, tuple[dict, list[dict]]] = {}
    for project, fresh in by_project.items():
        reached = False
        for candidate in fresh:
            for user in access.reviewers(project, candidate["target_type"], candidate["payload"]):
                if access.can_review(user, project, candidate["target_type"], candidate["payload"]):
                    recipients.setdefault(user["open_id"], (user, []))[1].append(candidate)
                    reached = True
        if not reached:
            log.warning("candidates waiting but project has no reviewer project=%s", project)
    delivered: set[int] = set()
    for open_id, (user, items) in recipients.items():
        shown = items[:PAGE]
        shown_ids = {c["id"] for c in shown}
        others = sum(1 for c in reviewable(user) if c["id"] not in shown_ids and not _stale(c, now))
        projects = {c["project"] for c in items}
        await notify.push(open_id, view(shown, remaining=others), kind="candidates", project=projects.pop() if len(projects) == 1 else "")
        delivered.update(c["id"] for c in items)  # 记进发件箱就算交付，发送失败由发件箱重试
    if delivered:
        db.mark_candidates_pushed(sorted(delivered), _stamp(now))
    return len({c["project"] for items in by_project.values() for c in items if c["id"] in delivered})


async def send_to(open_id: str, ids: list[int]) -> bool:
    """Send one person the changes they asked for right away (an absorption they started), outside the push
    rhythm; marks them pushed so the regular push does not repeat them. Returns whether a card went out."""

    def reviewable() -> list[dict]:
        user = db.get_user(open_id)
        return [c for c in db.get_candidates(ids) if c["status"] == "pending"
                and access.can_review(user, c["project"], c["target_type"], c["payload"])]

    items = await asyncio.to_thread(reviewable)  # 同步读写库放进线程，不卡事件循环
    if not items:
        return False
    shown = items[:PAGE]
    await notify.push(open_id, view(shown, remaining=len(items) - len(shown)), kind="candidates")
    await asyncio.to_thread(db.mark_candidates_pushed, [c["id"] for c in items], _stamp(_now()))
    return True


async def collect_and_push() -> None:
    """Scheduled every few minutes: collectors are cheap SQL, so new meeting items reach reviewers promptly."""
    try:
        await asyncio.to_thread(collect)
        await push()
    except Exception:
        log.exception("collect_and_push failed")


def expire(now: datetime | None = None) -> int:
    count = db.expire_candidates(_stamp((now or _now()) - _ttl()))
    if count:
        log.info("candidates expired: %d", count)
    return count


def reviewable(user: dict | None, project: str | None = None) -> list[dict]:
    """Pending changes this user may act on: their projects' changes, and for admins the organization
    changes from every project."""
    rows = {c["id"]: c for c in db.list_candidates(projects=access.review_projects(user))}
    if access.is_active_admin(user):
        rows.update({c["id"]: c for c in db.list_candidates() if access.needs_admin(c["target_type"], c["payload"])})
    return [c for _, c in sorted(rows.items())
            if (project is None or c["project"] == project)
            and access.can_review(user, c["project"], c["target_type"], c["payload"])]


def inbox_card(user: dict | None, *, exclude: list[int] | None = None) -> dict | None:
    """The user's reviewable pending changes, first page, as a view; None when there are none."""
    pending = [c for c in reviewable(user) if c["id"] not in set(exclude or ()) and not _stale(c)]
    if not pending:
        return None
    return view(pending[:PAGE], remaining=len(pending) - PAGE)


def command(user: dict, text: str) -> dict | str:
    """/inbox [all] (收件箱): pending changes as a review card; `all` also lists what was handled in the last 7 days."""
    if not access.is_active_staff(user):
        return "此命令仅限项目经理PM和管理员使用。"
    projects = access.review_projects(user)
    if not projects:
        return "你还没有绑定项目，收件箱里没有可审的待审建议。发 /start 查看项目并申请加入。"
    if text.split()[1:2] == ["all"]:
        since = _stamp(_now() - timedelta(days=7))
        done = db.list_candidates(projects=projects, status=None, reviewed_since=since)
        lines = [f"收件箱：待审建议 {len(reviewable(user))} 条。最近 7 天处理 {len(done)} 条："]
        for c in done[-20:]:
            title = c["payload"].get("title") or c["payload"].get("entity_title") or c["payload"].get("name") or ""
            target = (f"（#{'T' if c['target_type'] == 'todo' else ''}{c['target_id']}）"
                      if c.get("target_id") and not c["payload"].get("done_label") else "")
            lines.append(f"- {c['project']} {title[:30]}：{_done_text(c)}{target}")
        return "\n".join(lines)
    return inbox_card(user) or ("现在没有等你确认的事。" if all(map(quiet.enabled, projects)) else "没有待审建议。")


# ── 待审建议卡（视图）──────────────────────────────────────────

def _undoable(candidate: dict) -> bool:
    """对话里由提建议的人自己入库的（包括直接入库的），卡片上留「撤回」。"""
    return (candidate["status"] == "approved" and candidate.get("origin") == CHAT
            and bool(candidate.get("reviewer")) and candidate.get("reviewer") == candidate.get("requested_by"))


def _plain(items: list[dict]) -> bool:
    """这些改动都属于无感支持的项目：卡片用平常的说法，不出现内部用词和编号。"""
    return bool(items) and all(quiet.enabled(c.get("project")) for c in items)


def view(items: list[dict], *, remaining: int | None = None) -> dict:
    """待审建议卡（温故知新统一审核卡），所有来源共用，渠道无关（views.py）。按钮只带内部编号，状态每次从库里读出后重画。

    remaining 不是 None 的是收件箱式的卡（私聊推送、/inbox、吸收后发给点开始的人）：按钮带上 inbox，
    点完后重画时重新数收件箱里还有多少，「下一批」一直在；对话里的卡不带，群里也不显示收件箱数量。"""
    if _plain(items):
        import briefing   # briefing 引用本模块
        return briefing.changes_card(items, remaining=remaining)
    base = {"ids": [c["id"] for c in items], **({"inbox": 1} if remaining is not None else {})}
    mixed = len({c.get("project") or "" for c in items}) > 1
    groups: dict[str, list[dict]] = {key: [] for key, _ in wording.SUGGESTION_SECTIONS}
    for candidate in items:
        groups[wording.suggestion_group(candidate["payload"])].append(candidate)

    blocks: list = []
    for key, title in wording.SUGGESTION_SECTIONS:
        if not groups[key]:
            continue
        blocks.append(views.heading(title))
        for candidate in groups[key]:
            pending = candidate["status"] == "pending"
            if pending:
                buttons_row = [
                    views.button("入库", {"action": "candidate_approve", "id": candidate["id"], **base}, "primary"),
                    views.button("忽略", {"action": "candidate_ignore", "id": candidate["id"], **base})]
            elif _undoable(candidate):
                buttons_row = [views.button("撤回", {"action": "candidate_undo", "id": candidate["id"], **base})]
            else:
                buttons_row = []
            blocks.append(views.item(wording.candidate_row_text(candidate, show_project=mixed), buttons_row))
        blocks.append(views.divider())

    pending = sum(1 for c in items if c["status"] == "pending")
    projects = "、".join(sorted({c["project"] for c in items if c.get("project")}))
    label = f"待审建议 · {projects}" if projects else "待审建议"
    if items and not pending:
        title, tone = f"✅ {label}（已处理 {len(items)} 项）", "green"
    else:
        title, tone = f"💡 {label}（{pending} 项待确认）", "blue"
    buttons, notes = [], []
    if pending:
        # 待审建议还不是待办：入库前不在 /todo list 里（用词约定见 CLAUDE.md「界面用词」）
        new_todo = any(c["status"] == "pending" and c.get("target_type") == "todo" and c.get("op") == "add"
                       for c in items)
        notes.append("点「入库」后才写进台账" + ("，新增待办入库后才会出现在 /todo list。" if new_todo else "。"))
        buttons += [views.button("本页全部入库", {"action": "candidate_approve_all", **base}, "primary"),
                    views.button("本页全部忽略", {"action": "candidate_ignore_all", **base}, "danger")]
    if (remaining or 0) > 0:
        notes.append(f"收件箱里还有 {remaining} 条待审建议，可随时私聊发 /inbox 查看。")
        buttons.append(views.button("下一批", {"action": "candidate_more", **base}))
    if notes:
        blocks += [views.divider(), views.text("\n".join(notes))]
    if buttons:
        blocks += [views.divider(), views.actions(buttons)]
    return views.card(title, blocks, tone=tone)

