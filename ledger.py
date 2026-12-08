"""Ledger write targets: the one place that checks and writes AI-proposed ledger changes.

A proposal has the shape the model tools produce: `kind` is new_fact, new_todo, update_fact, update_todo or
new_schedule. `from_proposal` turns it into a `Change` whose payload is the cleaned proposal (it keeps `kind`,
so cards can render it), and `apply` writes it inside the caller's transaction. Each target type registers
validate / apply / fingerprint / similar once. The chat tools, the review queue (candidates.py) and the older
suggestion cards all go through here. See docs/项目自动化/温故知新.md section 4.2.

Validation is idempotent: a payload that passed `from_proposal` passes again unchanged, so the queue re-checks
it against the current ledger right before writing.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Callable, NamedTuple

import db
import workspace

FACT_TYPES = ["risk", "issue", "blocker", "dependency", "milestone", "decision", "process",
              "knowledge", "team", "client", "org"]
PRIORITIES = ("high", "medium", "low")
UPDATE_FIELDS = ("owner", "priority", "due_date", "status")
STATUSES = {"fact": ("active", "resolved", "archived"), "todo": ("open", "done", "cancelled")}


class Change(NamedTuple):
    target_type: str
    op: str
    payload: dict


@dataclass(frozen=True)
class Target:
    name: str
    kinds: dict[str, str]                                   # proposal kind -> op
    validate: Callable[[str, dict, str], dict]              # (op, raw, project) -> clean payload
    apply: Callable[..., int | None]                        # (op, payload, *, project, actor, conn) -> id
    fingerprint: Callable[[str, dict], str]                 # stable identity of the change
    similar: Callable[[str, dict, str], dict | None] = lambda op, payload, project: None
    needs_project: bool = True                              # ledger entries always belong to a project


_TARGETS: dict[str, Target] = {}
_KINDS: dict[str, tuple[str, str]] = {}


def register(target: Target) -> None:
    _TARGETS[target.name] = target
    for kind, op in target.kinds.items():
        _KINDS[kind] = (target.name, op)


def kinds() -> tuple[str, ...]:
    return tuple(_KINDS)


def from_proposal(item, project: str) -> Change:
    """Check one proposal against the current ledger. ValueError messages say how to fix the item."""
    if not isinstance(item, dict):
        raise ValueError("应为对象")
    kind = item.get("kind")
    if kind not in _KINDS:
        raise ValueError("kind 只能是 " + "、".join(_KINDS))
    target_type, op = _KINDS[kind]
    if _TARGETS[target_type].needs_project and not project:
        raise ValueError("请指定这条建议属于哪个项目。")
    try:
        payload = _TARGETS[target_type].validate(op, item, project)
    except workspace.WorkspaceError as exc:
        raise ValueError(str(exc)) from exc
    payload["kind"] = kind
    if item.get("reason"):
        payload["reason"] = str(item["reason"])[:200]
    return Change(target_type, op, payload)


def apply(change: Change, *, project: str, actor: str, conn) -> int | None:
    """Write a checked change in `conn`'s transaction and return the written entry's id."""
    return _TARGETS[change.target_type].apply(change.op, change.payload, project=project, actor=actor, conn=conn)


def fingerprint(change: Change) -> str:
    return _TARGETS[change.target_type].fingerprint(change.op, change.payload)


def similar(change: Change, project: str) -> dict | None:
    """An entry already in the ledger that this change seems to repeat: {"ref", "note"} or None."""
    return _TARGETS[change.target_type].similar(change.op, change.payload, project)


def normalize(text) -> str:
    """For fingerprints: full-width to half-width, whitespace collapsed, case folded."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(text or ""))).strip().casefold()


def digest(*parts) -> str:
    return hashlib.sha1("\x1f".join(normalize(p) for p in parts).encode("utf-8")).hexdigest()[:16]


# ── shared field checks ─────────────────────────────────────────

def _day(value, field: str) -> str:
    found = workspace.parse_day(value, field)
    return found.isoformat() if found else ""


def _priority(value, default: str) -> str:
    priority = value or default
    if priority not in ("", *PRIORITIES):
        raise ValueError("priority 只能是 high、medium、low")
    return priority


def _new_entry(raw: dict, *, default_priority: str) -> dict:
    title = str(raw.get("title") or "").strip()
    if not title:
        raise ValueError("缺少 title")
    clean = {"title": title[:80], "body": str(raw.get("body") or "")[:2000],
             "owner": str(raw.get("owner") or "")[:40],
             "priority": _priority(raw.get("priority"), default_priority)}
    if raw.get("due_date"):
        clean["due_date"] = _day(raw["due_date"], "due_date")
    return clean


def _update(target_type: str, raw: dict, project: str) -> dict:
    if not raw.get("id"):
        raise ValueError("缺少 id（先用查询工具确认）")
    getter = db.get_fact if target_type == "fact" else db.get_todo
    record = getter(int(raw["id"]))
    if not record or (project and record["project"] != project):
        raise ValueError(f"id={raw['id']} 在本项目不存在")
    field = raw.get("field")
    if field not in UPDATE_FIELDS:
        raise ValueError("field 只能是 " + "、".join(UPDATE_FIELDS))
    value = str(raw.get("value") or "")
    if field == "priority" and value not in PRIORITIES:
        raise ValueError("priority 只能是 high、medium、low")
    if field == "status" and value not in STATUSES[target_type]:
        raise ValueError("status 只能是 " + "、".join(STATUSES[target_type]))
    if field == "due_date":
        value = _day(value, "value")
    return {"id": int(raw["id"]), "field": field, "value": value,
            "entity_title": record.get("title", ""), "old_value": record.get(field) or "—"}


def _update_fingerprint(target_type: str, payload: dict) -> str:
    return f"{target_type}:update:{payload['id']}:{payload['field']}:{normalize(payload['value'])}"


def _unchanged(target_type: str, payload: dict) -> dict | None:
    prefix = "#T" if target_type == "todo" else "#"
    if str(payload.get("old_value")) == str(payload.get("value")):
        return {"ref": f"{prefix}{payload['id']}", "note": "当前已是这个值"}
    return None


# ── todo ───────────────────────────────────────────────────────

def _meeting_action(raw: dict) -> dict | None:
    """A todo linked to a meeting action item. Item ids change when a meeting is re-indexed, so the link is kept
    as the meeting plus the item's owner, due date and text; `item_id` is only a hint."""
    if raw.get("meeting_action"):
        action = raw["meeting_action"]
        return {"meeting_id": int(action["meeting_id"]), "owner": str(action.get("owner") or ""),
                "due": str(action.get("due") or ""), "text": str(action["text"]),
                "item_id": action.get("item_id")}
    if raw.get("meeting_item_id") is None:
        return None
    value = str(raw["meeting_item_id"])
    item = db.get_meeting_item(int(value)) if value.isdecimal() and len(value) <= 18 else None
    if not item or item["kind"] != "action":
        raise ValueError("meeting_item_id 请填写 find_meetings 返回的行动项数字编号。")
    return {"meeting_id": item["meeting_id"], "owner": item["owner"], "due": item["due"], "text": item["text"],
            "item_id": item["id"]}


def _todo_validate(op: str, raw: dict, project: str) -> dict:
    if op == "update":
        return _update("todo", raw, project)
    clean = _new_entry(raw, default_priority="medium")
    for link in ("source_fact_id", "plan_id"):
        if raw.get(link):
            fact = db.get_fact(int(raw[link]))
            if not fact or (project and fact["project"] != project):
                raise ValueError(f"{link}={raw[link]} 不是本项目的事项")
            clean[link] = int(raw[link])
    action = _meeting_action(raw)
    if action:
        clean["meeting_action"] = action
    return clean


_TODO_FIELDS = ("title", "body", "priority", "owner", "due_date", "source_fact_id", "plan_id")


def _todo_apply(op: str, payload: dict, *, project: str, actor: str, conn) -> int:
    if op == "update":
        db.update_todo(payload["id"], conn=conn, **{payload["field"]: payload["value"]})
        return payload["id"]
    fields = {key: payload[key] for key in _TODO_FIELDS if payload.get(key) not in (None, "")}
    fields["source"] = "ai"
    if payload.get("meeting_action"):
        import meetings
        return meetings.save_action_todo(actor, payload["meeting_action"], project=project, conn=conn, **fields)
    return db.add_todo(project=project, conn=conn, **fields)


def meeting_action_fingerprint(action: dict) -> str:
    return f"meeting:{action['meeting_id']}:{digest(action['owner'], action['due'], action['text'])}"


def _todo_fingerprint(op: str, payload: dict) -> str:
    if op == "update":
        return _update_fingerprint("todo", payload)
    if payload.get("meeting_action"):
        return meeting_action_fingerprint(payload["meeting_action"])
    return f"todo:add:{digest(payload['title'])}"


def _todo_similar(op: str, payload: dict, project: str) -> dict | None:
    if op == "update":
        return _unchanged("todo", payload)
    found = db.find_open_todo_by_title(project, payload["title"])
    return {"ref": f"#T{found['id']}", "note": "已有同名的未完成待办"} if found else None


# ── fact ───────────────────────────────────────────────────────

def _fact_validate(op: str, raw: dict, project: str) -> dict:
    if op == "update":
        return _update("fact", raw, project)
    clean = _new_entry(raw, default_priority="")
    if raw.get("type") not in FACT_TYPES:
        raise ValueError("type 取值：" + "、".join(FACT_TYPES))
    clean["type"] = raw["type"]
    return clean


def _fact_apply(op: str, payload: dict, *, project: str, actor: str, conn) -> int:
    if op == "update":
        db.update_fact(payload["id"], conn=conn, **{payload["field"]: payload["value"]})
        return payload["id"]
    return db.add_fact(payload["type"], payload["title"], payload.get("body", ""),
                       priority=payload.get("priority", ""), owner=payload.get("owner", ""),
                       due_date=payload.get("due_date", ""), source="ai", project=project, conn=conn)


def _fact_fingerprint(op: str, payload: dict) -> str:
    if op == "update":
        return _update_fingerprint("fact", payload)
    return f"fact:add:{payload['type']}:{digest(payload['title'])}"


def _fact_similar(op: str, payload: dict, project: str) -> dict | None:
    if op == "update":
        return _unchanged("fact", payload)
    found = db.find_active_fact_by_title(project, payload["type"], payload["title"])
    return {"ref": f"#{found['id']}", "note": "已有同名的在用事项"} if found else None


# ── schedule（确认后生效的定时任务）──────────────────────────────────

def _schedule_validate(op: str, raw: dict, project: str) -> dict:
    import agent_work

    prompt = str(raw.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("缺少 prompt")
    if not raw.get("chat_id") or not raw.get("open_id"):
        raise ValueError("定时任务缺少会话或发起人")
    rule = agent_work.parse_rule(raw.get("rule") or raw.get("when"))
    first = agent_work.next_run(rule, agent_work._now())
    if not first:
        raise ValueError("执行时间已经过去。按今天的日期重新换算时间。")
    return {"title": str(raw.get("title") or prompt)[:60], "prompt": prompt[:500], "rule": rule,
            "when_text": agent_work.describe_rule(rule), "first_run": first.strftime("%Y-%m-%d %H:%M"),
            "chat_id": raw["chat_id"], "open_id": raw["open_id"], "project": project or ""}


def _schedule_apply(op: str, payload: dict, *, project: str, actor: str, conn) -> int:
    import agent_work
    return agent_work.add_schedule(payload, conn=conn)


def _schedule_fingerprint(op: str, payload: dict) -> str:
    return f"schedule:{payload['open_id']}:{digest(payload['prompt'], json.dumps(payload['rule'], sort_keys=True))}"


register(Target("todo", {"new_todo": "add", "update_todo": "update"},
                _todo_validate, _todo_apply, _todo_fingerprint, _todo_similar))
register(Target("fact", {"new_fact": "add", "update_fact": "update"},
                _fact_validate, _fact_apply, _fact_fingerprint, _fact_similar))
register(Target("schedule", {"new_schedule": "add"}, _schedule_validate, _schedule_apply, _schedule_fingerprint,
                needs_project=False))
