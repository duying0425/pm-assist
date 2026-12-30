"""卡片和通知共用的用词：事项类型、优先级、字段名，以及待审建议每一行怎么写。

只产出文字（有限 Markdown），不管画在哪里：飞书卡片（feishu.py）、网页端、通知摘要都从这里取。
"""
from __future__ import annotations

TYPE_LABELS = {
    "risk": "风险",
    "issue": "问题",
    "blocker": "阻塞",
    "dependency": "依赖",
    "milestone": "里程碑",
    "decision": "决策",
    "team": "人员",
    "client": "客户",
    "org": "组织",
    "process": "流程",
    "knowledge": "知识",
}
RISK_TYPES = ("risk", "issue", "blocker", "dependency")
PRIO_ICON = {"high": "🔴", "medium": "🟡", "low": "🟢"}
FIELD_LABELS = {"owner": "负责人", "priority": "优先级", "due_date": "截止", "status": "状态", "note": "追加进展"}
STATUS_LABELS = {"open": "未完成", "done": "已完成", "cancelled": "已取消", "active": "在用", "resolved": "已解决",
                  "archived": "已归档", "high": "高", "medium": "中", "low": "低"}
PERSON_FIELD_LABELS = {"alias": "别名", "title": "职务", "parent": "所属"}


def change_text(item: dict) -> str:
    """改已有待办、事项的一条建议改什么：「追加进展：……」或「截止：原值 → 新值」。"""
    label = FIELD_LABELS.get(item.get("field", ""), item.get("field", ""))
    old, new = item.get("old_value", "—"), item.get("value", "")
    if item.get("field") == "note":
        return f"{label}：{new}"
    return f"{label}：{STATUS_LABELS.get(old, old)} → {STATUS_LABELS.get(new, new)}"


PRIO_ZH = {"high": "高", "medium": "中", "low": "低"}
TYPE_TAG = {
    "risk": "风险", "issue": "问题", "blocker": "阻塞", "dependency": "依赖",
    "milestone": "里程碑", "decision": "决策", "knowledge": "知识",
}


# ── 待审建议的分组和每行文字 ──────────

SUGGESTION_SECTIONS = [
    ("risk_fact",    "⚠️ 风险 / 问题"),
    ("schedule_fact","📅 里程碑"),
    ("other_fact",   "📋 知识 / 决策 / 信息"),
    ("todo",         "☐ 新增待办"),
    ("schedule",     "⏰ 定时任务"),
    ("conflict",     "⚖️ 说法不一致"),
    ("update",       "✏️ 更新建议"),
    ("person",       "👤 人员与组织"),
    ("profile",      "🗂 项目档案与干系人"),
    ("merge",        "🔀 合并建议"),
]

SECTION_KEYS = {key for key, _ in SUGGESTION_SECTIONS}


def suggestion_group(item: dict) -> str:
    kind = item.get("kind", "")
    if item.get("conflict"):
        return "conflict"
    if item.get("section") in SECTION_KEYS:  # 目标自己说明放在哪组（新目标类型不用改这里）
        return item["section"]
    if kind == "new_todo":
        return "todo"
    if kind == "new_schedule":
        return "schedule"
    if kind in ("update_fact", "update_todo", "supersede_fact"):
        return "update"
    if kind in ("new_person", "update_person"):
        return "person"
    ftype = item.get("type", "knowledge")
    if ftype in RISK_TYPES:
        return "risk_fact"
    if ftype == "milestone":
        return "schedule_fact"
    return "other_fact"


def suggestion_group_label(item: dict) -> str:
    """一条建议在审核卡上属于哪一组，不带图标；统计和小结用。"""
    return dict(SUGGESTION_SECTIONS)[suggestion_group(item)].partition(" ")[2]


def suggestion_row_text(item: dict) -> str:
    kind = item.get("kind", "")
    status = item.get("status", "pending")
    status_tag = " ✅" if status == "saved" else (" ⏭" if status == "skipped" else "")

    if item.get("headline"):  # 目标校验时已写好标题和一行说明（新目标类型不用改这里）
        return f"**{item['headline']}**{status_tag}" + (f"\n{item['detail']}" if item.get("detail") else "")

    if kind == "new_fact":
        type_label = TYPE_LABELS.get(item.get("type", ""), item.get("type", ""))
        prio_icon = PRIO_ICON.get(item.get("priority", ""), "")
        prio_label = PRIO_ZH.get(item.get("priority", ""), "")
        parts = []
        if prio_label:
            parts.append(f"{prio_icon} {prio_label}")
        if item.get("owner"):
            parts.append(f"负责人：{item['owner']}")
        if item.get("due_date"):
            parts.append(f"截止：{item['due_date']}")
        meta = "  ".join(parts) if parts else "待填写"
        return f"**[{type_label}] {item.get('title', '')}**{status_tag}\n{meta}"

    if kind == "new_todo":
        prio_icon = PRIO_ICON.get(item.get("priority", ""), "")
        prio_label = PRIO_ZH.get(item.get("priority", ""), "")
        parts = []
        if prio_label:
            parts.append(f"{prio_icon} {prio_label}")
        if item.get("owner"):
            parts.append(f"负责人：{item['owner']}")
        if item.get("due_date"):
            parts.append(f"截止：{item['due_date']}")
        meta = "  ".join(parts) if parts else "待填写"
        return f"**{item.get('title', '')}**{status_tag}\n{meta}"

    if kind == "new_schedule":
        return f"**{item.get('when_text', '')}**{status_tag}\n{item.get('title', '')}\n首次：{item.get('first_run', '')}"

    if kind == "supersede_fact":
        type_label = TYPE_LABELS.get(item.get("type", ""), item.get("type", ""))
        return (f"**替代 #{item.get('id', '')} {item.get('entity_title', '')}**{status_tag}\n"
                f"→ [{type_label}] {item.get('title', '')}，原条目归档")

    if kind == "new_person":
        meta = "  ".join(filter(None, [
            item.get("parent") and f"所属：{item['parent']}", item.get("title") and f"职务：{item['title']}",
            item.get("aliases") and f"别名：{'、'.join(item['aliases'])}"]))
        note = f"\n{item['parent_note']}" if item.get("parent_note") else ""
        return f"**新增人员 {item.get('name', '')}**{status_tag}\n{meta or '未归属'}{note}"

    if kind == "update_person":
        label = PERSON_FIELD_LABELS.get(item.get("field", ""), item.get("field", ""))
        change = (f"+ {item.get('value', '')}" if item.get("field") == "alias"
                  else f"{item.get('old_value', '—')} → {item.get('value', '')}")
        return f"**{item.get('entity_title', '')}**{status_tag}\n{label}：{change}"

    # update_fact / update_todo
    prefix = "#T" if kind == "update_todo" else "#"
    reason = "" if item.get("field") == "note" else f"  {item.get('reason', '')[:30]}"
    return f"**{prefix}{item.get('id', '')} {item.get('entity_title', '')}**{status_tag}\n{change_text(item)}{reason}"


CANDIDATE_DONE = {"approved": "saved", "ignored": "skipped", "reverted": "skipped"}


def candidate_row_text(candidate: dict, *, show_project: bool = False) -> str:
    """One queued change: the proposal as the suggestion card renders it, plus where it came from and its result.

    No internal numbers: a chat change is shown in the conversation it came from, a background change says
    where it came from in words (its reason). The project is named only on a card that mixes projects.
    """
    payload = {**candidate["payload"], "status": CANDIDATE_DONE.get(candidate["status"], "pending")}
    lines = [suggestion_row_text(payload)]
    meta = [f"项目：{candidate['project']}" if show_project and candidate.get("project") else ""]
    if candidate["payload"].get("reason") and candidate.get("origin") != "chat":
        meta.append(candidate["payload"]["reason"][:60])
    if any(meta):
        lines.append(" · ".join(filter(None, meta)))
    conflict = candidate["payload"].get("conflict") or {}
    if conflict.get("old"):
        lines.append(f"原说法：{conflict['old'][:80]}" + (f"（依据：{conflict['basis'][:80]}）" if conflict.get("basis")
                                                       else "（资料里没找到依据）"))
    evidence = candidate["payload"].get("evidence") or {}
    if evidence.get("ref"):
        where = evidence["ref"] if len(evidence["ref"]) <= 40 else "…" + evidence["ref"][-39:]
        date = f"（{evidence['date'][5:]}）" if evidence.get("date") else ""
        quote = f"：「{evidence['quote'][:80]}」" if evidence.get("quote") else ""
        lines.append(f"{'新说法' if conflict else '出处'}：{where}{date}{quote}")
    if conflict.get("note"):
        lines.append(f"核对意见：{conflict['note'][:100]}")
    similar = candidate["payload"].get("similar")
    if similar and candidate["status"] == "pending":
        lines.append(f"⚠️ {similar.get('note', '可能重复')}：{similar.get('ref', '')}")
    status = candidate["status"]
    if status == "approved" and candidate["payload"].get("done_label"):
        lines.append(f"✅ 已入库：{candidate['payload']['done_label']}")
    elif status == "approved":
        prefix = {"todo": "待办 #T", "fact": "事项 #", "schedule": "定时任务 ", "person": "人员 #"}.get(
            candidate["target_type"], "#")
        lines.append(f"✅ 已入库：{prefix}{candidate.get('target_id') or ''}".rstrip())
    elif status == "ignored":
        lines.append("⏭ 已忽略")
    elif status == "expired":
        lines.append("⌛ 已过期，未入库")
    elif status == "reverted":
        lines.append("↩️ 入库后已撤回")
    elif status == "failed":
        lines.append(f"⚠️ 未入库：{candidate.get('error', '')[:80]}")
    return "\n".join(lines)
