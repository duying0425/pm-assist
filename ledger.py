"""Ledger write targets: the one place that checks and writes AI-proposed ledger changes.

A proposal has the shape the model tools produce: `kind` is new_fact, new_todo, update_fact, update_todo,
supersede_fact, merge_fact, merge_todo, link_todo, new_person, update_person, new_schedule, update_profile (project_profile.py) or link_person
(stakeholders.py). `from_proposal` turns it into a `Change` whose payload is the cleaned proposal (it keeps `kind`,
so cards can render it), and `apply` writes it inside the caller's transaction. Each target type registers
validate / apply / fingerprint / similar once. The chat tools, the review queue (candidates.py) and the older
suggestion cards all go through here, and so do the changes absorption (absorb.py) and the daily review (reports.py)
find.
See docs/项目自动化/温故知新.md sections 4.2 and 10.

Validation is idempotent: a payload that passed `from_proposal` passes again unchanged, so the queue re-checks
it against the current ledger right before writing.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Callable, NamedTuple

import access
import db
import fact_kinds
import similarity
import workspace

FACT_TYPES = ["risk", "issue", "blocker", "dependency", "milestone", "decision", "process",
              "knowledge", "team", "client", "org"]
PRIORITIES = ("high", "medium", "low")
UPDATE_FIELDS = ("owner", "priority", "due_date", "status", "note")  # note：在正文末尾追加一行带日期的进展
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
    # (op, payload, *, project, target_id, actor, conn): take back a written change, ValueError when it cannot be
    undo: Callable[..., None] | None = None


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


def can_undo(target_type: str, payload: dict) -> bool:
    return _TARGETS[target_type].undo is not None


def undo(change: Change, *, project: str, target_id: int | None, actor: str, conn) -> None:
    """Take back a change `apply` wrote, in `conn`'s transaction. What has been edited since stays: ValueError."""
    if not can_undo(change.target_type, change.payload):
        raise ValueError("这类改动不能自动撤回，请在后台改。")
    _TARGETS[change.target_type].undo(change.op, change.payload, project=project, target_id=target_id, actor=actor,
                                      conn=conn)


def target_of(kind: str) -> tuple[str, str]:
    """(target type, op) of a proposal kind."""
    return _KINDS[kind]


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


EDIT_FIELDS = {"todo": ("title", "body", "priority", "owner", "due_date", "status"),
               "fact": ("type", "title", "body", "priority", "owner", "due_date", "status")}


def clean_edit(target_type: str, data: dict, *, creating: bool = False) -> dict:
    """人手改台账（命令、后台）时的字段检查：比模型建议多了标题、正文和事项类型，其余规则相同。"""
    clean = {key: data[key] for key in EDIT_FIELDS[target_type] if key in data and data[key] is not None}
    for key in ("title", "body", "owner"):
        if key in clean:
            clean[key] = str(clean[key]).strip()
    if "title" in clean or creating:
        if not clean.get("title"):
            raise ValueError("标题不能为空。")
    if "type" in clean and clean["type"] not in FACT_TYPES:
        raise ValueError("类型只能是：" + "、".join(FACT_TYPES))
    if clean.get("priority") not in (None, "", *PRIORITIES):
        raise ValueError("priority 只能是 high、medium、low")
    if "status" in clean and clean["status"] not in STATUSES[target_type]:
        raise ValueError("status 只能是 " + "、".join(STATUSES[target_type]))
    if clean.get("due_date"):
        clean["due_date"] = _day(clean["due_date"], "due_date")
    return clean


def _existing(target_type: str, raw: dict, project: str) -> dict:
    """The fact or todo a change refers to; it must belong to the project."""
    text = str(raw.get("id") or "").strip().lstrip("#").upper()
    own, other = ("T", "F") if target_type == "todo" else ("F", "T")
    if text.startswith(other):   # #T 是待办、#F 是事项：用错了不能悄悄改到另一张表的同号条目
        raise ValueError(f"id={raw.get('id')} 是{'事项' if other == 'F' else '待办'}编号，"
                         f"这里要{'待办（T）' if own == 'T' else '事项'}编号")
    value = text.removeprefix(own)
    if not value:
        raise ValueError("缺少 id（先用查询工具确认）")
    if not value.isdecimal() or len(value) > 18:
        raise ValueError(f"id={raw.get('id')} 不是条目编号")
    record = scoped(target_type, int(value), project or None)
    if not record:
        raise ValueError(f"id={raw['id']} 在本项目不存在")
    return record


def scoped(target_type: str, item_id: int, project: str | None) -> dict | None:
    """按编号取事项（fact）或待办（todo），只在属于本项目时返回（access.in_project）。

    模型建议、命令、卡片和洗盘按编号改台账前都经这里，保证一个项目里改不到别的项目。"""
    getter = db.get_fact if target_type == "fact" else db.get_todo
    record = getter(item_id)
    record = dict(record) if record else None
    return record if access.in_project(record, project) else None


def _update(target_type: str, raw: dict, project: str) -> dict:
    record = _existing(target_type, raw, project)
    field = raw.get("field")
    if field not in UPDATE_FIELDS:
        raise ValueError("field 只能是 " + "、".join(UPDATE_FIELDS))
    if field == "note":
        note = str(raw.get("value") or "").strip()
        if not note:
            raise ValueError("note 需要在 value 里写进展内容")
        return {"id": record["id"], "field": field, "value": note[:300], "entity_title": record.get("title", ""),
                "old_value": "—"}
    value = str(raw.get("value") or "")
    if field == "priority" and value not in PRIORITIES:
        raise ValueError("priority 只能是 high、medium、low")
    if field == "status" and value not in STATUSES[target_type]:
        raise ValueError("status 只能是 " + "、".join(STATUSES[target_type]))
    if field == "due_date":
        value = _day(value, "value")
    return {"id": record["id"], "field": field, "value": value,
            "entity_title": record.get("title", ""), "old_value": record.get(field) or "—"}


def _apply_update(table: str, payload: dict, conn) -> int:
    if payload["field"] == "note":
        db.append_note(table, payload["id"], payload["value"], conn=conn)
    else:
        (db.update_fact if table == "facts" else db.update_todo)(
            payload["id"], conn=conn, **{payload["field"]: payload["value"]})
    return payload["id"]


def _update_fingerprint(target_type: str, payload: dict) -> str:
    return f"{target_type}:update:{payload['id']}:{payload['field']}:{normalize(payload['value'])}"


def _unchanged(target_type: str, payload: dict) -> dict | None:
    prefix = "#T" if target_type == "todo" else "#"
    if str(payload.get("old_value")) == str(payload.get("value")):
        return {"ref": f"{prefix}{payload['id']}", "note": "当前已是这个值"}
    return None


# ── 撤回：恢复到写入之前；写入以后又被改过的不动 ─────────────────────────────

CHANGED_SINCE = "入库之后又改过，没有撤回。需要时请直接修改。"
_LEDGER_ROWS = {"todo": (db.get_todo, db.update_todo, "open", "cancelled"),       # 读、改、新建时的状态、撤回后的状态
                "fact": (db.get_fact, db.update_fact, "active", "archived")}


def _undo_entry(target_type: str) -> Callable[..., None]:
    """改过一个字段的改回原值；追加的进展去掉那一行；新增的作废（待办）或归档（事项），被替代的旧事项恢复在用。"""
    read, write, created, withdrawn = _LEDGER_ROWS[target_type]

    def undo_entry(op: str, payload: dict, *, project: str, target_id: int | None, actor: str, conn) -> None:
        if payload.get("field") == "note":
            if not db.remove_note({"todo": "todos", "fact": "facts"}[target_type], target_id, payload["value"], conn=conn):
                raise ValueError(CHANGED_SINCE)
            return
        wrote = ({payload["field"]: payload["value"]} if op == "update" else
                 {"status": created, **{key: payload[key] for key in ("title", "owner", "due_date", "priority")
                                        if payload.get(key)}})
        row = read(target_id, conn=conn)
        if not row or any(str(row.get(key) or "") != str(value) for key, value in wrote.items()):
            raise ValueError(CHANGED_SINCE)
        if op == "update":
            old = payload.get("old_value")
            write(target_id, conn=conn, **{payload["field"]: "" if old in (None, "—") else old})
            return
        write(target_id, conn=conn, status=withdrawn)
        if op == "supersede":
            write(payload["id"], conn=conn, status=created)

    return undo_entry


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


def _link_validate(raw: dict, project: str) -> dict:
    """关联：会议行动项说的就是这条已有待办，把会议记为它的出处，不新建、不改待办。"""
    action = _meeting_action(raw)
    if not action:
        raise ValueError("link_todo 要带 meeting_action 或 meeting_item_id（会议行动项）")
    todo = _existing("todo", raw, project)
    label = f"M{action['meeting_id']}"
    return {"id": todo["id"], "meeting_action": action, "entity_title": todo["title"],
            "headline": f"关联到 #T{todo['id']} {todo['title'][:30]}",
            "detail": f"会议 {label} 的行动项「{action['text'][:40]}」就是这条待办，记为它的出处，不新建",
            "section": "merge"}


def _todo_validate(op: str, raw: dict, project: str) -> dict:
    if op == "update":
        return _update("todo", raw, project)
    if op == "merge":
        return _merge_validate("todo", raw, project)
    if op == "link":
        return _link_validate(raw, project)
    clean = _new_entry(raw, default_priority="medium")
    for link in ("source_fact_id", "plan_id"):
        if raw.get(link):
            number = str(raw[link]).strip().lstrip("#").upper().removeprefix("F")     # 模型有时照着清单写成 F12
            if not number.isdecimal() or len(number) > 18:
                raise ValueError(f"{link}={raw[link]} 不是事项编号")
            fact = db.get_fact(int(number))
            if not fact or (project and fact["project"] != project):
                raise ValueError(f"{link}={raw[link]} 不是本项目的事项")
            clean[link] = int(number)
    if fact_kinds.on(project) and not ("source_fact_id" in clean or "plan_id" in clean):
        said = clean["title"], clean["body"]     # 正文没提编号时看理由：洗盘在理由里写依据的编号
        clean.update(fact_kinds.link_from_text(project, *(said if fact_kinds.mentioned(*said) else (raw.get("reason"),))))
    action = _meeting_action(raw)
    if action:
        clean["meeting_action"] = action
    return clean


_TODO_FIELDS = ("title", "body", "priority", "owner", "due_date", "source_fact_id", "plan_id")


def _todo_apply(op: str, payload: dict, *, project: str, actor: str, conn) -> int:
    if op == "update":
        return _apply_update("todos", payload, conn)
    if op == "merge":
        return _merge_apply("todo", payload, conn)
    if op == "link":
        import meetings
        return meetings.link_action_todo(actor, payload["meeting_action"], payload["id"], project=project, conn=conn)
    fields = {key: payload[key] for key in _TODO_FIELDS if payload.get(key) not in (None, "")}
    fields["source"] = "ai"
    if payload.get("meeting_action"):
        import meetings
        return meetings.save_action_todo(actor, payload["meeting_action"], project=project, conn=conn, **fields)
    return db.add_todo(project=project, conn=conn, **fields)


def meeting_action_fingerprint(action: dict) -> str:
    return f"meeting:{action['meeting_id']}:{digest(action['owner'], action['due'], action['text'])}"


def link_fingerprint(action: dict, todo_id: int) -> str:
    """关联建议带上待办编号：关联到这条被忽略了，换一条相近的还能再提。"""
    return f"{meeting_action_fingerprint(action)}:link:T{todo_id}"


def _todo_fingerprint(op: str, payload: dict) -> str:
    if op == "update":
        return _update_fingerprint("todo", payload)
    if op == "merge":
        return _merge_fingerprint("todo", payload)
    if op == "link":
        return link_fingerprint(payload["meeting_action"], payload["id"])
    if payload.get("meeting_action"):
        return meeting_action_fingerprint(payload["meeting_action"])
    return f"todo:add:{digest(payload['title'])}"


def _todo_similar(op: str, payload: dict, project: str) -> dict | None:
    if op == "update":
        return _unchanged("todo", payload)
    if op in ("merge", "link"):
        return None
    return near("todo", payload["title"], project)


def near(target_type: str, title: str, project: str, *, fact_type: str = "") -> dict | None:
    """要新建的条目和本项目在用的哪条像：{"ref", "note"} 或 None。人手建条目、外部接口用它提个醒，不拦。"""
    rows = (db.list_todos(status="open", project=project) if target_type == "todo"
            else [row for type_ in fact_kinds.alike(fact_type, project)
                  for row in db.list_facts(type_, status="active", project=project)])
    return _near_entry(target_type, title, rows)


def _near_entry(target_type: str, title: str, rows) -> dict | None:
    """新增的条目和本项目在用的哪条像（similarity 的口径）：给待审卡提示「可能重复」，不拦着入库。"""
    rule = _MERGE[target_type]
    rows = {row["id"]: dict(row) for row in rows}
    hit = similarity.closest(title, [(number, row["title"]) for number, row in rows.items()])
    if not hit:
        return None
    other = rows[hit.key]["title"]
    if normalize(other) == normalize(title):
        note = f"已有同名的未完成{rule.noun}" if target_type == "todo" else f"已有同名的在用{rule.noun}"
    elif hit.same:
        note = f"和在用{rule.noun}「{other[:20]}」几乎一样"
    else:
        note = f"和在用{rule.noun}「{other[:20]}」相近，确认不是同一件"
    return {"ref": f"{rule.prefix}{hit.key}", "note": note}


# ── fact ───────────────────────────────────────────────────────

def _fact_validate(op: str, raw: dict, project: str) -> dict:
    if op == "update":
        return _update("fact", raw, project)
    if op == "merge":
        return _merge_validate("fact", raw, project)
    clean = _new_entry(raw, default_priority="")
    if raw.get("type") not in FACT_TYPES:
        raise ValueError("type 取值：" + "、".join(FACT_TYPES))
    clean["type"] = fact_kinds.entry_type(raw["type"], project)
    if op == "supersede":
        # 替代不覆盖：新条目引用旧编号，旧条目归档（温故知新.md 第 3 节）
        old = _existing("fact", raw, project)
        if old["status"] != "active":
            raise ValueError(f"#{old['id']} 已不在用，不能再被替代")
        clean.update(id=old["id"], entity_title=old["title"], old_type=old["type"])
    return clean


def _fact_apply(op: str, payload: dict, *, project: str, actor: str, conn) -> int:
    if op == "update":
        return _apply_update("facts", payload, conn)
    if op == "merge":
        return _merge_apply("fact", payload, conn)
    body = payload.get("body", "")
    if op == "supersede":
        body = (body + "\n" if body else "") + f"（替代 #{payload['id']}「{payload['entity_title']}」）"
    new_id = db.add_fact(payload["type"], payload["title"], body,
                         priority=payload.get("priority", ""), owner=payload.get("owner", ""),
                         due_date=payload.get("due_date", ""), source="ai", project=project, conn=conn)
    if op == "supersede":
        db.update_fact(payload["id"], status="archived", conn=conn)
        db.append_note("facts", payload["id"], f"已被 #{new_id}「{payload['title']}」替代", conn=conn)
    return new_id


def _fact_fingerprint(op: str, payload: dict) -> str:
    if op == "update":
        return _update_fingerprint("fact", payload)
    if op == "merge":
        return _merge_fingerprint("fact", payload)
    if op == "supersede":
        return f"fact:supersede:{payload['id']}:{digest(payload['title'])}"
    return f"fact:add:{payload['type']}:{digest(payload['title'])}"


def _fact_similar(op: str, payload: dict, project: str) -> dict | None:
    if op == "update":
        return _unchanged("fact", payload)
    if op in ("supersede", "merge"):
        return None
    return near("fact", payload["title"], project, fact_type=payload["type"])


# 合并：同一件事记成了几条（事项或待办）。保留一条（keep_id），其余退出使用（事项归档、待办作废）并注明合到哪条；
# 保留条目末尾追加来源和补充内容。撤回时被合入的恢复在用，追加的说明留着。两种条目共用一套，只差下面这张表。

class _MergeRule(NamedTuple):
    table: str
    live: str        # 能参与合并的状态
    retired: str     # 被合入的改成这个状态
    prefix: str      # 卡片上的编号写法
    noun: str


_MERGE = {"fact": _MergeRule("facts", "active", "archived", "#", "事项"),
          "todo": _MergeRule("todos", "open", "cancelled", "#T", "待办")}


def _merge_validate(target_type: str, raw: dict, project: str) -> dict:
    rule = _MERGE[target_type]
    keep = _existing(target_type, {"id": raw.get("keep_id") or raw.get("id")}, project)
    if keep["status"] != rule.live:
        raise ValueError(f"{rule.prefix}{keep['id']} 已不在用，不能作为保留条目")
    merged, titles = [], []
    for value in raw.get("merge_ids") or []:
        row = _existing(target_type, {"id": value}, project)
        if row["id"] != keep["id"] and row["id"] not in merged and row["status"] == rule.live:
            merged.append(row["id"])
            titles.append(row["title"])
    if not merged:
        raise ValueError(f"merge_ids 里没有本项目在用、可以合并的{rule.noun}")
    append = str(raw.get("append_text") or "").strip()[:1000]
    sources = "、".join(f"{rule.prefix}{m}" for m in merged)
    retired = "归档" if target_type == "fact" else "作废"
    return {"id": keep["id"], "keep_id": keep["id"], "merge_ids": merged, "entity_title": keep["title"],
            "merged_titles": titles, "append_text": append,
            "headline": f"合并到 {rule.prefix}{keep['id']} {keep['title'][:30]}",
            "detail": f"合入 {sources}，被合入的{retired}" + (f"；补充：{append[:60]}" if append else ""),
            "section": "merge"}


def _merge_apply(target_type: str, payload: dict, conn) -> int:
    rule = _MERGE[target_type]
    write = db.update_fact if target_type == "fact" else db.update_todo
    keep_id = payload["id"]
    note = f"合并自 {'、'.join(f'{rule.prefix}{m}' for m in payload['merge_ids'])}"
    if payload.get("reason"):
        note += f"；原因：{payload['reason']}"
    if payload.get("append_text"):
        note += f"；补充：{payload['append_text']}"
    db.append_note(rule.table, keep_id, note, conn=conn)
    for merged_id in payload["merge_ids"]:
        write(merged_id, status=rule.retired, conn=conn)
        db.append_note(rule.table, merged_id, f"已合并到 {rule.prefix}{keep_id}「{payload['entity_title']}」", conn=conn)
    return keep_id


def _undo_merge(target_type: str, payload: dict, conn) -> None:
    rule = _MERGE[target_type]
    read, write = (db.get_fact, db.update_fact) if target_type == "fact" else (db.get_todo, db.update_todo)
    rows = [read(m, conn=conn) for m in payload["merge_ids"]]
    if any(not row or row["status"] != rule.retired for row in rows):
        raise ValueError(CHANGED_SINCE)
    for merged_id in payload["merge_ids"]:   # 追加的说明留着，只把被合入的恢复在用
        write(merged_id, status=rule.live, conn=conn)


def _merge_fingerprint(target_type: str, payload: dict) -> str:
    return f"{target_type}:merge:{payload['id']}:{','.join(map(str, sorted(payload['merge_ids'])))}"


def _with_merge_undo(target_type: str) -> Callable[..., None]:
    plain = _undo_entry(target_type)

    def undo(op: str, payload: dict, *, project: str, target_id: int | None, actor: str, conn) -> None:
        if op == "merge":
            return _undo_merge(target_type, payload, conn)
        if op == "link":
            import meetings
            return meetings.unlink_action_todo(payload["meeting_action"], payload["id"], conn=conn)
        return plain(op, payload, project=project, target_id=target_id, actor=actor, conn=conn)

    return undo


# ── person（组织结构里的人员；只由管理员确认，见 access.can_review）──────────

PERSON_FIELDS = ("alias", "title", "parent")  # 加一个别名、职务、所属单位或部门


def _person_number(value) -> int:
    text = str(value or "").strip().lstrip("#").upper().removeprefix("P")
    if not text.isdecimal() or len(text) > 18:
        raise ValueError(f"id={value} 不是人员编号")
    return int(text)


def _group_node(org, ref: str, node_id=None) -> dict | None:
    """A 单位 / 部门 / 团队 by its id (a checked payload keeps it), name or #编号; None when unknown,
    ambiguous or a person."""
    import people
    if isinstance(node_id, int) and node_id in org.nodes:
        node = org.nodes[node_id]
    else:
        try:
            node = people.find_node(org, ref)
        except ValueError:
            return None
    return None if node["type"] == "person" else node


def _person_names(org, node: dict) -> set[str]:
    aliases = db.org_attributes(node).get("aliases")
    names = {node["name"]} | {a for a in aliases if isinstance(a, str)} if isinstance(aliases, list) else {node["name"]}
    return {normalize(name) for name in names if name}


def _person_validate(op: str, raw: dict, project: str) -> dict:
    import people
    org = people.Org()
    if op == "add":
        name = str(raw.get("name") or "").strip()[:40]
        if not name:
            raise ValueError("缺少 name")
        for node in org.nodes.values():
            if node["type"] == "person" and normalize(name) in _person_names(org, node):
                raise ValueError(f"组织结构里已有人员「{node['name']}」（P{node['id']}），请改用 update_person。")
        aliases = raw.get("aliases") if isinstance(raw.get("aliases"), list) else []
        aliases = list(dict.fromkeys(str(a).strip()[:20] for a in aliases
                                     if str(a).strip() and normalize(a) != normalize(name)))[:5]
        clean = {"name": name, "aliases": aliases, "title": str(raw.get("title") or "").strip()[:40]}
        parent = str(raw.get("parent") or "").strip()
        if parent:
            node = _group_node(org, parent, raw.get("parent_id"))
            if node:
                clean.update(parent_id=node["id"], parent=org.path(node["id"], inclusive=True))
            else:
                clean["parent_note"] = f"所属「{parent[:30]}」不在组织结构里，入库后为未归属"
        return clean
    person_id = _person_number(raw.get("id"))
    node = org.nodes.get(person_id)
    if not node or node["type"] != "person":
        raise ValueError(f"id={raw.get('id')} 不是组织结构里的人员")
    field = raw.get("field")
    if field not in PERSON_FIELDS:
        raise ValueError("field 只能是 " + "、".join(PERSON_FIELDS))
    value = str(raw.get("value") or "").strip()[:40]
    if not value:
        raise ValueError("缺少 value")
    attributes = db.org_attributes(node)
    clean = {"id": person_id, "field": field, "value": value, "entity_title": node["name"]}
    if field == "alias":
        if normalize(value) in _person_names(org, node):
            raise ValueError(f"{node['name']} 已有这个名字或别名")
        aliases = attributes.get("aliases") if isinstance(attributes.get("aliases"), list) else []
        clean["old_value"] = "、".join(aliases) or "—"
    elif field == "title":
        clean["old_value"] = attributes.get("role") or "—"
    else:
        parent = _group_node(org, value, raw.get("parent_id"))
        if not parent:
            raise ValueError(f"「{value}」不是组织结构里的单位或部门（同名时写 #编号）")
        clean.update(parent_id=parent["id"], value=org.path(parent["id"], inclusive=True),
                     old_value=org.path(person_id) or "未归属")
    return clean


def _person_apply(op: str, payload: dict, *, project: str, actor: str, conn) -> int:
    if op == "add":
        attributes = {key: value for key, value in (("aliases", payload.get("aliases")),
                                                    ("role", payload.get("title"))) if value}
        return db.add_org_unit("person", payload["name"], parent_id=payload.get("parent_id"),
                               attributes=attributes, conn=conn)
    node = db.get_org_unit(payload["id"], conn=conn)
    if payload["field"] == "parent":
        db.update_org_unit(payload["id"], parent_id=payload["parent_id"], conn=conn)
        return payload["id"]
    attributes = db.org_attributes(node)
    if payload["field"] == "title":
        attributes["role"] = payload["value"]
    else:
        aliases = attributes.get("aliases") if isinstance(attributes.get("aliases"), list) else []
        attributes["aliases"] = list(dict.fromkeys([*aliases, payload["value"]]))
    db.update_org_unit(payload["id"], attributes=attributes, conn=conn)
    return payload["id"]


def _person_fingerprint(op: str, payload: dict) -> str:
    if op == "add":
        return f"person:add:{digest(payload['name'])}"
    return f"person:update:{payload['id']}:{payload['field']}:{normalize(payload['value'])}"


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


register(Target("todo", {"new_todo": "add", "update_todo": "update", "merge_todo": "merge", "link_todo": "link"},
                _todo_validate, _todo_apply, _todo_fingerprint, _todo_similar, undo=_with_merge_undo("todo")))
register(Target("fact", {"new_fact": "add", "update_fact": "update", "supersede_fact": "supersede",
                         "merge_fact": "merge"},
                _fact_validate, _fact_apply, _fact_fingerprint, _fact_similar, undo=_with_merge_undo("fact")))
register(Target("person", {"new_person": "add", "update_person": "update"},
                _person_validate, _person_apply, _person_fingerprint, needs_project=False))
register(Target("schedule", {"new_schedule": "add"}, _schedule_validate, _schedule_apply, _schedule_fingerprint,
                needs_project=False))


# ── 冷启动（P5a）：项目档案栏目、项目干系人。校验和写入在各自模块，这里只登记。 ─────────

def _delegate(module: str, name: str) -> Callable:
    """延迟导入：这些模块要用 ledger 的 digest、new_person，导入时不能反过来依赖。"""
    def call(*args, **kwargs):
        return getattr(importlib.import_module(module), name)(*args, **kwargs)
    return call


register(Target("profile", {"update_profile": "set"}, _delegate("project_profile", "validate_change"),
                _delegate("project_profile", "apply_change"), _delegate("project_profile", "change_fingerprint"),
                undo=_delegate("project_profile", "undo_change")))
register(Target("project_person", {"link_person": "link"}, _delegate("stakeholders", "validate_change"),
                _delegate("stakeholders", "apply_change"), _delegate("stakeholders", "change_fingerprint"),
                undo=_delegate("stakeholders", "undo_change")))
