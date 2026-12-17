"""起草档案与基线建档的卡片（冷启动 P5c）：每个阶段一张，填完一次提交。流程在 ``bootstrap.py``。

卡片按执行的当前阶段和状态从数据库重画，表单控件的 name 固定（见各 ``on_*`` 的说明）。提交时先把要写的内容全部
检查一遍，有不合格的只提示、什么都不写；都合格才逐条经 ``candidates.review`` 入库或忽略。

飞书一张卡最多约 30 KB、200 个元素，``_fit`` 依次减少出处说明，直到放得下。
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

import absorb
import access
import bootstrap
import bootstrap_draft as drafting
import candidates
import coverage
import db
import feishu
import ledger
import onboarding
import project_profile
import stakeholders
import wording

CARD_BYTES = 27000
CARD_ELEMENTS = 190
INPUT_CHARS = feishu.FORM_INPUT_CHARS     # 更长的清单只能整条要或不要
BASELINE_ITEMS = 40        # 基线卡最多列几条，多出来的留在收件箱
MORE_DOCS = 30             # 「再加几份」里最多列几份
NONE = feishu.FORM_NONE    # 下拉框里「不填」「不登记」的值
KEEP = "keep"
DROP = "-"                 # 输入框里写这个表示不要
_safe = feishu.safe_text


def _source(payload: dict, detail: int) -> str:
    """出处：detail 2 带原文摘录，1 只写说明，0 不写。"""
    if not detail:
        return ""
    quote = (payload.get("evidence") or {}).get("quote") if detail > 1 else ""
    text = "：".join(filter(None, [_safe(payload.get("reason"), 80), f"「{_safe(quote, 60)}」" if quote else ""]))
    return f"\n<font color='grey'>{text}</font>" if text else ""


def _elements(node) -> int:
    if isinstance(node, dict):
        return ("tag" in node) + sum(_elements(value) for value in node.values())
    return sum(map(_elements, node)) if isinstance(node, (list, tuple)) else 0


def _fit(render: Callable[[int], dict]) -> dict:
    for detail in (2, 1, 0):
        card = render(detail)
        if feishu.card_bytes(card) <= CARD_BYTES and _elements(card) <= CARD_ELEMENTS:
            break
    return card


def _submit(run: dict, text: str, action: str, **extra) -> tuple[str, dict]:
    return text, {"action": f"bootstrap_{action}", "run": run["id"], **extra}


def _plain_button(run: dict, text: str, action: str, style: str = "default") -> dict:
    label, value = _submit(run, text, action)
    return onboarding._button(label, value, style)


def build(run: dict, viewer: str) -> dict:
    """这次执行现在该看到的卡。"""
    if run["phase"] == "adopt":
        import adoption_cards
        return adoption_cards.build(run, viewer)
    if run["status"] == "waiting":
        return _WAITING[run["phase"]](run, viewer)
    project = run["project"]
    if run["status"] == "done":
        return _done_card(run)
    if run["status"] == "declined":
        return onboarding._build(f"{project} · 这次不读资料", [
            "没有读任何资料。想起草时发 " + f"`/onboarding draft {project}`。档案也可以自己填：`/onboarding ask {project}`。"],
            color="grey")
    if run["status"] == "failed":
        read = any(not found.get("error") for found in (run["results"].get(run["phase"]) or {}).values())
        return onboarding._build(f"⚠️ {project} · {bootstrap.PHASES[run['phase']]}没有成功", [
            _safe(run["error"], 300), *(["读成功的资料不会重读。"] if read else [])],
            buttons=[_plain_button(run, "重试", "retry", "primary")], color="red")
    return onboarding._build(f"⏳ {project} · {bootstrap.progress(project).detail}", [
        *_written_lines(run), "做完会发卡给你，不用等在这里。"], color="wathet")


# ── 挑资料、补挑资料 ──────────────────────────────────────────

def _doc_line(number: int, doc: dict) -> str:
    facts = "，".join(filter(None, [doc["date"], f"{doc['chars']} 字"]))
    return f"{number}. {_safe(doc['ref'], 90)}（{facts}）\n<font color='grey'>{_safe(doc['reason'], 40)}</font>"


def _doc_options(docs: list[dict]) -> list[tuple[str, str]]:
    """下拉框只有一行，路径从后面截：文件名比上层目录有用。"""
    width = feishu.FORM_OPTION_CHARS
    return [(str(doc["item"]), doc["ref"] if len(doc["ref"]) <= width else "…" + doc["ref"][1 - width:])
            for doc in docs]


def _others(run: dict) -> list[dict]:
    chosen = {doc["item"] for doc in run["docs"]}
    items = [item for item in bootstrap.readable(run["project"]) if item["id"] not in chosen]
    return [drafting.doc_row(item, "你加的", "user") for item in drafting.listed(items, MORE_DOCS)]


def _pick_card(run: dict, viewer: str) -> dict:
    docs, others = bootstrap.selected(run), _others(run)
    why = f"给「{run['project']}」的台账查漏" if bootstrap.filling(run) else f"起草「{run['project']}」的项目档案"
    rows = [{"text": f"{why}前，我会先读这 {len(docs)} 份资料。现在只看了目录，还没读正文。\n\n"
                     + "\n".join(_doc_line(number, doc) for number, doc in enumerate(docs, 1))},
            {"text": "**不读哪几份**（不选就全部读）",
             "multi": {"name": "skip", "options": _doc_options(docs), "placeholder": "都读"}}]
    if others:
        rows.append({"text": f"**再加几份**（合计最多 {bootstrap.MAX_DOCS.get()} 份）",
                     "multi": {"name": "add", "options": _doc_options(others), "placeholder": "不加"}})
        rows.append({"text": "单子里没有的，写文件名或相对路径，多份用分号隔开：",
                     "input": {"name": "paths", "placeholder": "如 方案/总体方案.md"}})
    return feishu.build_form_card(f"📂 {run['project']} · 我会先读这几份", rows, submit=_submit(run, "开始读", "pick"),
                                  buttons=[_plain_button(run, "这次不读", "decline")])


def _refresh_card(run: dict, viewer: str) -> dict:
    fresh = [doc for doc in run["docs"] if doc.get("fresh") and not doc["selected"]]
    rows = [{"text": f"确认档案的这段时间里，资料有更新。建立基线前，这 {len(fresh)} 份要不要一起读？\n\n"
                     + "\n".join(_doc_line(number, doc) for number, doc in enumerate(fresh, 1))},
            {"text": "**不读哪几份**（不选就都读）",
             "multi": {"name": "skip", "options": _doc_options(fresh), "placeholder": "都读"}}]
    return feishu.build_form_card(f"📂 {run['project']} · 资料有更新", rows, submit=_submit(run, "一起读", "refresh"),
                                  buttons=[_plain_button(run, "不用，直接建基线", "refresh_skip")])


def _chosen(form: dict, name: str) -> set[str]:
    """多选框选中的值；没选时飞书可能不带这个键。"""
    value = form.get(name) or []
    return {str(item) for item in (value if isinstance(value, list) else [value])}


def on_pick(run: dict, form: dict, actor: str, now: datetime) -> str:
    """skip / add：多选，值是资料编号；paths：文件名或相对路径。"""
    skip, add = _chosen(form, "skip"), _chosen(form, "add")
    items = {str(item["id"]): item for item in bootstrap.readable(run["project"])}
    for text in filter(None, (part.strip() for part in str(form.get("paths") or "").replace("；", ";").split(";"))):
        add.add(str(_find(text, items.values())["id"]))
    kept = [{**doc, "selected": str(doc["item"]) not in skip} for doc in run["docs"]]
    known = {str(doc["item"]) for doc in run["docs"]}
    kept += [drafting.doc_row(items[key], "你加的", "user") for key in sorted(add - known, key=int) if key in items]
    total, limit = sum(doc["selected"] for doc in kept), bootstrap.MAX_DOCS.get()
    if not total:
        raise ValueError("一份都没选。不想读资料就点「这次不读」。")
    if total > limit:
        raise ValueError(f"选了 {total} 份，最多 {limit} 份，请去掉几份再提交。")
    _move(run, actor, now, phase="draft", status="queued", docs=kept)
    return f"开始读 {total} 份资料，读完把档案草稿发给你"


def _find(text: str, items) -> dict:
    path = text.replace("\\", "/").strip("/")
    found = [item for item in items if item["ref"] == path] or [
        item for item in items if item["ref"].rsplit("/", 1)[-1] == path]
    if len(found) != 1:
        reason = "有几份同名的，请写相对路径" if found else "没有登记这份资料（只支持 md 和 txt）"
        raise ValueError(f"「{text[:40]}」{reason}。")
    return found[0]


def on_decline(run: dict, form: dict, actor: str, now: datetime) -> str:
    _move(run, actor, now, status="declined", notified="pick:declined")
    return "好，这次不读资料"


def on_refresh(run: dict, form: dict, actor: str, now: datetime) -> str:
    skip = _chosen(form, "skip")
    docs = [{**doc, "selected": True} if doc.get("fresh") and str(doc["item"]) not in skip else doc
            for doc in run["docs"]]
    _move(run, actor, now, phase="baseline", status="queued", docs=docs)
    return "好，一起读，读完把基线清单发给你"


def on_refresh_skip(run: dict, form: dict, actor: str, now: datetime) -> str:
    _move(run, actor, now, phase="baseline", status="queued")
    return "好，按原来选的资料建立基线"


def on_retry(run: dict, form: dict, actor: str, now: datetime) -> str:
    if not bootstrap.retry(run, actor, now):
        raise ValueError("已经在重试了。")
    return "开始重试，做完发卡给你"


def _move(run: dict, actor: str, now: datetime, **fields) -> None:
    if not db.update_bootstrap_run(run["id"], only_if=("waiting",), phase_is=run["phase"], decided_by=actor,
                                   decided_at=bootstrap._stamp(now), **fields):
        raise ValueError("这一步刚被处理过了。")


# ── 档案草稿 ─────────────────────────────────────────────

def _mine(run: dict, viewer: str) -> tuple[list[dict], list[dict]]:
    """(看卡的人能审的, 只有管理员能审的)，都是还没处理的。"""
    user, mine, others = db.get_user(viewer), [], []
    for row in bootstrap.proposed(run, status="pending"):
        mayreview = access.can_review(user, row["project"], row["target_type"], row["payload"])
        (mine if mayreview else others).append(row)
    return mine, others


def _by_field(rows: list[dict]) -> list[tuple[project_profile.Field, list[dict]]]:
    """档案条目按栏目归到一起，顺序同档案页；同一栏有几条就是几种说法。"""
    groups: dict[str, list[dict]] = {}
    for row in rows:
        if row["target_type"] == "profile":
            groups.setdefault(row["payload"]["field"], []).append(row)
    return [(item, groups[item.key]) for item in project_profile.fields() if item.key in groups]


def _people_rows(rows: list[dict]) -> list[dict]:
    return [row for row in rows if row["target_type"] == "project_person"]


def _draft_card(run: dict, viewer: str) -> dict:
    mine, others = _mine(run, viewer)
    missing = _missing(run)

    def render(detail: int) -> dict:
        read = len(bootstrap.selected(run))
        rows = [{"text": (f"读了 {read} 份资料" if read else "没有资料可读，只看了会议记录")
                 + "，起草了下面的内容。直接改就行；不要的改成「-」。提交后才写进档案。"}]
        rows += draft_rows(mine, detail) + [{"text": text} for text in _draft_notes(run, others)]
        if missing:
            rows.append({"text": f"**还差这 {len(missing)} 项，资料里没有写**（知道的现在填，不填也能提交）"})
            rows += [onboarding.form_row(row, detail=bool(detail)) for row in missing]
        return feishu.build_form_card(f"📝 {run['project']} · 档案草稿", rows, submit=_submit(run, "提交", "draft"))

    return _fit(render)


def _missing(run: dict) -> list[dict]:
    """这张草稿卡上一起问的必填项里，还没答的（bootstrap._ask_missing 出的题）。"""
    return [row for number in run["results"].get("questions") or []
            if (row := db.get_question(number)) and row["status"] in onboarding.OPEN]


def draft_rows(mine: list[dict], detail: int) -> list[dict]:
    """草稿里能改的部分：档案栏目和干系人。档案草稿卡和接入卡共用，提交时由 draft_decisions 读回。"""
    rows = [_field_row(item, options, detail) for item, options in _by_field(mine)]
    persons, roles = _people_rows(mine), [(role, role) for role in stakeholders.ROLES.get()]
    if persons:
        rows.append({"text": "**干系人**（改一下角色，不对的选「不登记」）"})
    for row in persons:
        payload = row["payload"]
        current = [] if payload["role"] in stakeholders.ROLES.get() else [(payload["role"], payload["role"])]
        about = "，".join(filter(None, [payload["side"], _safe(payload["duty"], 40)]))
        new = "（组织结构里还没有，会一起新建）" if payload.get("new_person") else ""
        rows.append({"text": f"**{_safe(payload['person_name'])}**{new}" + (f" · {about}" if about else "")
                             + _source(payload, detail),
                     "select": {"name": f"c{row['id']}", "value": payload["role"],
                                "options": [*current, *roles, (NONE, "不登记")]}})
    return rows


def _field_row(item: project_profile.Field, options: list[dict], detail: int) -> dict:
    if len(options) > 1:       # 几份资料说法不同：并排列出来选
        lines = [f"{chr(65 + number)}. {_safe(item.inline(row['payload']['value']), 160)}{_source(row['payload'], detail)}"
                 for number, row in enumerate(options)]
        return {"text": f"**{item.label}**：有 {len(options)} 种说法，选一种\n" + "\n".join(lines),
                "select": {"name": f"f_{item.key}", "value": str(options[0]["id"]),
                           "options": [(str(row["id"]), f"{chr(65 + number)}. {item.inline(row['payload']['value'])}")
                                       for number, row in enumerate(options)] + [(NONE, "都不用")]}}
    row = options[0]
    payload, name = row["payload"], f"c{row['id']}"
    title = f"**{item.label}**{_source(payload, detail)}"
    if item.kind == "choice":
        return {"text": title, "select": {"name": name, "value": payload["value"],
                                          "options": [(text, text) for text in item.options()] + [(NONE, "不填")]}}
    text = item.editable(payload["value"])
    if len(text) > INPUT_CHARS:
        return {"text": f"{title}\n{_safe(item.inline(payload['value']), 600)}",
                "select": {"name": name, "value": KEEP, "options": [(KEEP, "写进档案"), (NONE, "不填")]}}
    if item.kind == "records":
        title += "\n<font color='grey'>每行一条：" + " | ".join(label for _, label in item.columns) + "</font>"
    lines = 1 if item.kind == "text" and len(text) < 40 else min(8, max(3, text.count("\n") + 1))
    return {"text": title, "input": {"name": name, "value": text, "lines": lines, "max": INPUT_CHARS}}


def _draft_notes(run: dict, others: list[dict]) -> list[str]:
    lines, notes = [], run["results"].get("notes") or {}
    if others:
        names = "、".join(_safe(row["payload"].get("person_name")) for row in others[:8])
        lines.append(f"组织结构里还没有：{names}。新建人员要管理员确认，已转给管理员，不影响你提交。")
    if unclear := notes.get("unclear"):
        lines.append("有同名或只写了称呼，认不准是谁，没有列：" + "、".join(_safe(name, 20) for name in unclear[:8]) + "。")
    if left := notes.get("left_out"):
        lines.append(f"还有 {left} 个人没有列出来，可以在后台「项目」页登记。")
    return lines + _unread(run, "draft")


def _unread(run: dict, phase: str) -> list[str]:
    """某个阶段没读成的资料和原因。建完基线，这些资料按历史资料处理，不会自动再读，所以写明怎么补读。"""
    failed = [f"{_safe(ref, 60)}（{_safe(found['error'], 40)}）" for ref, found in
              (run["results"].get(phase) or {}).items() if found.get("error")]
    again = f"想补读发 `/absorb run {run['project']} 路径`。" if phase == "baseline" else ""
    return ["没读成的资料：" + "；".join(failed[:5]) + "。" + again] if failed else []


def on_draft(run: dict, form: dict, actor: str, now: datetime) -> str:
    """草稿的控件见 draft_decisions，资料里没有的几题见 onboarding.form_row。有一处不合格就什么都不写。"""
    decisions = draft_decisions(run["project"], _mine(run, actor)[0], form)
    answered = len(onboarding.submit(_missing(run), form, actor, together=True)[0])
    done = _review(decisions, actor)
    bootstrap.advance(run, actor, now)
    return f"已写入 {done} 项" + (f"，记下 {answered} 个回答" if answered else "") + "，接着" + (
        "对照台账查漏" if bootstrap.filling(run) else "建立基线")


def draft_decisions(project: str, mine: list[dict], form: dict) -> list[tuple[dict, bool, dict | None]]:
    """草稿每一条怎么处理：(条目, 入不入库, 改过的值)。有不合格的抛 ValueError，什么都还没写。

    c<编号>：输入框或下拉框；f_<栏目>：几种说法里选的编号。表单里没带的键按卡上原来的内容处理。"""
    filled = project_profile.get(project)
    decisions: list[tuple[dict, bool, dict | None]] = []
    for item, options in _by_field(mine):
        chosen = str(form.get(f"f_{item.key}") or options[0]["id"]) if len(options) > 1 else str(options[0]["id"])
        for row in options:
            wanted = str(row["id"]) == chosen and item.key not in filled     # 这期间自己填过的不覆盖
            amend = _field_amend(item, row, form) if wanted and len(options) == 1 else {}
            decisions.append((row, wanted and amend is not None, amend))
    for row in _people_rows(mine):
        role = str(form.get(f"c{row['id']}") or row["payload"]["role"])
        decisions.append((row, role != NONE, {"role": role} if role not in (NONE, row["payload"]["role"]) else {}))
    for row, approve, amend in decisions:
        if approve and amend:
            ledger.from_proposal({**row["payload"], **amend}, project)
    return decisions


def _field_amend(item: project_profile.Field, row: dict, form: dict) -> dict | None:
    """改过的值；没改返回 {}，不要返回 None。"""
    payload, raw = row["payload"], form.get(f"c{row['id']}")
    if raw is None or raw == KEEP:
        return {}
    text = str(raw).strip()
    if text in ("", DROP, NONE):
        return None
    if text == item.editable(payload["value"]).strip():
        return {}
    try:
        value = item.parse(text)
    except project_profile.ProfileError as exc:
        raise ValueError(str(exc)) from None
    return {"value": value} if value != payload["value"] else {}


def _review(decisions: list[tuple[dict, bool, dict | None]], actor: str) -> int:
    """逐条入库或忽略，返回入库几条。"""
    return sum(candidates.review(row["id"], actor, approve=approve, amend=amend or None)["status"] == "approved"
               for row, approve, amend in decisions)


# ── 基线清单 ─────────────────────────────────────────────

_SECTIONS = (("milestone", "📅 里程碑"), ("risk", "⚠️ 风险和问题"), ("todo", "☐ 待办"), ("update", "✏️ 已有条目的新进展"))


def _section(row: dict) -> str:
    if row["op"] == "update":
        return "update"
    if row["target_type"] == "todo":
        return "todo"
    return "milestone" if row["payload"].get("type") == "milestone" else "risk"


def _baseline_card(run: dict, viewer: str) -> dict:
    mine, _ = _mine(run, viewer)
    shown, more = mine[:BASELINE_ITEMS], len(mine) - BASELINE_ITEMS

    def line(row: dict, detail: int) -> str:
        payload = row["payload"]
        title = payload.get("title") or payload.get("entity_title") or payload.get("headline") or ""
        change = f"\n{_safe(wording.change_text(payload), 130)}" if _section(row) == "update" else ""
        facts = "，".join(filter(None, [_safe(payload.get("owner"), 20), payload.get("due_date")]))
        evidence = payload.get("evidence") or {}
        note = ""
        if payload.get("similar"):
            note += " ⚠️ 和已有的一条很像"
        if detail and evidence.get("ref"):
            quote = f"：「{_safe(evidence.get('quote'), 50)}」" if detail > 1 and evidence.get("quote") else ""
            note += f"\n<font color='grey'>{_safe(evidence['ref'].rsplit('/', 1)[-1], 40)}{quote}</font>"
        return _safe(title, 60) + (f"（{facts}）" if facts else "") + change + note

    def render(detail: int) -> dict:
        updates = sum(_section(row) == "update" for row in shown)
        new, also = len(shown) - updates, f"，另有 {updates} 条已有条目的新进展" if updates else ""
        found = (f"读了 {len(bootstrap.selected(run))} 份资料，对照现有台账，找出 {new} 条台账里没有的事{also}。"
                 if bootstrap.filling(run) else f"按确认过的档案，从资料里整理出 {new} 条现在在跑的事{also}。")
        rows = [{"text": found + "不用入库的在下面选出来，其余一次入库。"}]
        number = 0
        for key, title in _SECTIONS:
            group = [row for row in shown if _section(row) == key]
            if not group:
                continue
            numbered = list(enumerate(group, number + 1))
            number += len(group)
            rows.append({"text": f"**{title}**\n" + "\n".join(f"{n}. {line(row, detail)}" for n, row in numbered),
                         "multi": {"name": f"skip_{key}", "placeholder": "不入库的（不选就全部入库）",
                                   "options": [(str(row["id"]), f"{n}. {row['payload'].get('title') or row['payload'].get('entity_title') or '更新'}")
                                               for n, row in numbered]}})
        if more > 0:
            rows.append({"text": f"另有 {more} 条放在收件箱，发 `/inbox` 查看。"})
        rows += [{"text": text} for text in _unread(run, "baseline")]
        return feishu.build_form_card(f"📋 {run['project']} · " + ("查漏结果" if bootstrap.filling(run) else "台账基线"), rows,
                                      submit=_submit(run, "入库（选中的除外）", "baseline",
                                                     shown=[row["id"] for row in shown]))

    return _fit(render)


def on_baseline(run: dict, form: dict, actor: str, now: datetime) -> str:
    """skip_<分组>：不入库的编号；shown：这张卡上列出的编号（在按钮里）。没列出来的、已经在收件箱里处理过的都不动。"""
    listed = set(form.get("shown") or [])
    shown = [row for row in _mine(run, actor)[0] if row["id"] in listed]
    skip = set().union(*(_chosen(form, f"skip_{key}") for key, _ in _SECTIONS))
    done = _review([(row, str(row["id"]) not in skip, None) for row in shown], actor)
    bootstrap.advance(run, actor, now)
    return f"已入库 {done} 条"


# ── 结果 ───────────────────────────────────────────────

def _written_lines(run: dict) -> list[str]:
    """到目前为止写了什么，哪些没写进去。"""
    ref, rows = bootstrap.ref_of(run), {origin: [] for origin in bootstrap.ORIGINS.values()}
    for row in db.list_candidates(projects=[run["project"]], status=None, origin_ref=ref):
        rows.setdefault(row["origin"], []).append(row)
    drafted, lines = [*rows["adopt"], *rows["draft"]], []
    if labels := [row["payload"].get("entity_title", "") for row in drafted if row["status"] == "approved"]:
        lines.append(f"**档案和干系人**：写入 {len(labels)} 项（{_safe('、'.join(labels), 200)}）")
    if kept := [row for row in rows["baseline"] if row["status"] == "approved"]:
        counts = [(title, sum(_section(row) == key for row in kept)) for key, title in _SECTIONS]
        lines.append(("**查漏**" if bootstrap.filling(run) else "**台账基线**") + "：入库 " + "，".join(f"{title} {count} 条" for title, count in counts if count))
    if failed := [row for row in (*drafted, *rows["baseline"]) if row["status"] == "failed"]:
        lines.append("没写进去的：" + "；".join(
            f"{_safe(row['payload'].get('title') or row['payload'].get('entity_title'), 30)}（{_safe(row['error'], 60)}）"
            for row in failed[:5]))
    return lines


def reading_note(project: str) -> str:
    """以后新资料怎么读，照实写：资料读不了、关着、被没填完的档案挡着，都不说「每天会读」。"""
    mode = absorb.MODE.get(project=project)
    if absorb.unreadable(project) or mode == "off":
        return ""
    if reason := bootstrap.absorb_gate(project):
        return f"补齐之前，我不会每天读新资料（{reason}）。"
    return "以后新增和改过的资料，每天早上" + ("自动读，提出来的进待审建议。" if mode == "auto" else "先问你再读。")


def _unread_docs(run: dict) -> str:
    """读了几份、还有多少没读：读过的几份不代表全部，想再读时怎么说。"""
    if not (read := len(bootstrap.selected(run))):
        return ""
    found = coverage.counts(run["project"], onboarding._day(bootstrap._now()))
    if not found["unread"]:
        return f"**资料**：这次读了 {read} 份，登记的都读过了。"
    recent = f"（最近 {coverage.RECENT_DAYS} 天的 {found['recent_unread']} 份）" if found["recent_unread"] else ""
    return (f"**资料**：这次只读了 {read} 份，还有 {found['unread']} 份没读过{recent}，里面可能还有没记的事。"
            f"想接着读就发 `/absorb run {run['project']} 目录或文件`。")


def _done_card(run: dict) -> dict:
    """读完以后：写了什么、还有多少资料没读、必填的还差什么。没齐就照实说，不写「建档完成」。"""
    project, missing, buttons = run["project"], onboarding.essential_gaps(run["project"]), []
    lines = _written_lines(run) or ["资料里没有找到需要记进台账的内容。"]
    lines += [*_unread(run, "baseline"), *filter(None, [_unread_docs(run)])]
    if missing:
        lines.append(f"**还差**：{'；'.join(missing)}。")
        buttons = [onboarding._button("现在补", {"action": "onboarding_now", "project": project}, "primary")]
    if note := reading_note(project):
        lines.append(note)
    if missing:
        return onboarding._build(f"📋 {project} · 资料读完了，档案还没齐", lines, buttons=buttons, color="orange")
    title = "查漏完成" if bootstrap.filling(run) else "建档完成"
    return onboarding._build(f"✅ {project} · {title}", lines, color="green")


_WAITING = {"pick": _pick_card, "draft": _draft_card, "refresh": _refresh_card, "baseline": _baseline_card}
HANDLERS = {"pick": on_pick, "decline": on_decline, "draft": on_draft, "refresh": on_refresh,
            "refresh_skip": on_refresh_skip, "baseline": on_baseline, "retry": on_retry}
