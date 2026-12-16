"""已有项目接入的卡片（冷启动 P5e）：接入卡、台账体检卡和提交处理。评估和流程在 ``adoption.py``。

草稿部分（档案栏目、干系人）的画法和读法与档案草稿卡共用 ``bootstrap_cards.draft_rows`` / ``draft_decisions``。
和那边一样，提交时先全部检查，有不合格的只提示、什么都不写。
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

import absorb
import adoption
import bootstrap
import bootstrap_cards as shared
import candidates
import db
import feishu
import ledger
import onboarding
import onboarding_steps
from bootstrap_cards import _safe

CHECKUP_ROWS = 15          # 体检卡一页几条
PAUSE, CONTINUE = "pause", "continue"
FILL, AS_IS = "fill", "as_is"


def _action(run: dict, action: str, **extra) -> dict:
    return {"action": f"adopt_{action}", "run": run["id"], **extra}


def _grey(text: str) -> str:
    return f"<font color='grey'>{text}</font>"


def build(run: dict, viewer: str) -> dict:
    """这次接入现在该看到的卡。"""
    if run["status"] == "waiting":
        return _offer_card(run, viewer)
    if run["phase"] == "adopt" and run["status"] == "declined":
        return onboarding._build(f"{run['project']} · 先不接入", [
            f"什么都没有改，也不会再问。以后想接入时发 `/onboarding adopt {run['project']}`。"], color="grey")
    return _accepted_card(run)


# ── 接入卡 ──────────────────────────────────────────────────

def _offer_card(run: dict, viewer: str) -> dict:
    project, kind = run["project"], adoption.kind_of(run)
    assessment = run["results"]["assessment"]
    mine, others = shared._mine(run, viewer)
    gap, gaps = onboarding_steps._workspace_gap(project)[0], assessment.get("gaps") or []

    def render(detail: int) -> dict:
        intro = [f"「{project}」已经在用了，这次补上项目档案和干系人，再看看台账漏了什么。**现有台账不会被直接改动。**", "",
                 f"**我看到的现状**：{kind.label}。{_safe(assessment['reason'], 120)}",
                 *(f"- {_safe(line, 200)}" for line in assessment["lines"])]
        if gaps:
            intro += ["", "**可能缺的**（不一定真缺，你看一眼）", *(f"- {_safe(line, 200)}" for line in gaps)]
        intro += ["", f"**接入以后**：{kind.plan}" + ("体检另发一张卡，什么时候看都行。" if kind.checkup else "")]
        if gap:
            intro.append(f"**资料工作区**：{gap}，要管理员处理，点下面的「请管理员处理」我去说。接好之前资料读不了。")
        rows = [{"text": "\n".join(intro)}]
        if not kind.reads:
            rows.append({"text": f"**查漏**\n{_grey('先给你确认读哪几份，确认后才读正文；提出来的也要你点入库。')}",
                         "select": {"name": "fill", "value": FILL, "options": [
                             (FILL, ("资料接好后，" if gap else "") + "读几份当前在用的资料，只补台账里没有的"),
                             (AS_IS, "这次不查，先用现在的台账")]}})
        if mine:
            rows.append({"text": f"**档案草稿**：从台账、项目预设和近 {adoption.DRAFT_DAYS // 7} 周会议整理的。"
                                 "直接改就行，不要的改成「-」。"})
            rows += shared.draft_rows(mine, detail)
        rows += [{"text": text} for text in shared._draft_notes(run, others)]
        if questions := _questions(run):
            rows.append({"text": "**还差这几项**（不答也能提交，读资料时会顺便找）"})
            rows += [onboarding.form_row(row, detail=bool(detail)) for row in questions]
        if _can_pause(run):
            rows.append({"text": f"**每天的资料吸收**\n{_grey('这个项目已经在吸收资料。档案确认以后再吸收，提得会准一些。')}",
                         "select": {"name": "absorb", "value": PAUSE, "options": [
                             (PAUSE, "先停一下，档案和基线做完自动恢复"), (CONTINUE, "照常，不停")]}})
        return feishu.build_form_card(f"🧭 {project} · 接入启动清单", rows, submit=("确认并接入", _action(run, "go")),
                                      buttons=[*onboarding.help_button(project),
                                               onboarding._button("这个项目先不接入", _action(run, "decline"))])

    return shared._fit(render)


def _questions(run: dict) -> list[dict]:
    return [row for number in run["results"]["questions"]
            if (row := db.get_question(number)) and row["status"] in onboarding.OPEN]


def _can_pause(run: dict) -> bool:
    """正在每天吸收、还没要求先有档案的，才问要不要停。"""
    project = run["project"]
    return (adoption.kind_of(run).pausable and not absorb.unreadable(project)
            and absorb.MODE.get(project=project) != "off" and not bootstrap.REQUIRES_PROFILE.get(project=project))


def on_go(run: dict, form: dict, actor: str, now: datetime) -> tuple[str, dict]:
    """草稿的控件见 bootstrap_cards.draft_decisions，缺口问题的见 onboarding.form_row；absorb：停不停吸收；fill：查不查漏。"""
    if (run["phase"], run["status"]) != ("adopt", "waiting"):
        return "这张卡已经处理过了", build(run, actor)
    mine, _ = shared._mine(run, actor)
    decisions = shared.draft_decisions(run["project"], mine, form)
    answered = len(onboarding.submit(_questions(run), form, actor, together=True)[0])
    written = shared._review(decisions, actor)
    run = adoption.accept(run, actor, now, pause=_can_pause(run) and form.get("absorb", PAUSE) == PAUSE,
                          fill=not adoption.kind_of(run).reads and form.get("fill", FILL) == FILL)
    done = "，".join(filter(None, [f"写入 {written} 项" if written else "", f"记下 {answered} 个回答" if answered else ""]))
    return "已接入" + (f"：{done}" if done else ""), build(run, actor)


def on_decline(run: dict, form: dict, actor: str, now: datetime) -> tuple[str, dict]:
    if (run["phase"], run["status"]) != ("adopt", "waiting"):
        return "这张卡已经处理过了", build(run, actor)
    adoption.call_off(run, actor, now)
    return "好，先不接入", build(db.get_bootstrap_run(run["id"]), actor)


# ── 接入之后 ────────────────────────────────────────────────

def _accepted_card(run: dict) -> dict:
    project, reason, buttons = run["project"], absorb.unreadable(run["project"]), []
    lines = shared._written_lines(run) or ["档案没有改动。"]
    if run["status"] in bootstrap.ACTIVE:
        lines.append("接着读资料" + ("查漏" if bootstrap.filling(run) else "") + "：我先挑几份给你确认，确认后才读正文。")
    elif run["results"].get("blocked"):
        lines.append(f"资料还读不了：{_safe(reason, 100).rstrip('。')}。接好以后我自动接着做：先挑几份给你确认，再读。")
        buttons += onboarding.help_button(project)
    elif run["phase"] != "adopt":
        lines.append(f"想让我读资料、建基线时发 `/onboarding draft {project}`。")
    else:
        lines.append("现在的台账就是基线，以前的资料不重读。" + shared.reading_note(project))
        lines.append(f"以后想查漏，发 `/onboarding draft {project}`，我先挑几份资料给你确认。")
    if left := adoption.checkup_left(run):
        lines.append(f"**台账体检**：还有 {len(left)} 条可能过时的没看。")
        buttons.append(onboarding._button("看看可能过时的", _action(run, "checkup"), "primary"))
    if summary := adoption.checkup_summary(run):
        lines.append(f"**体检**：{summary}")
    lines.append(f"还差什么、到哪一步了，发 `/onboarding {project}` 看清单。")
    return onboarding._build(f"✅ {project} · 已接入", lines, buttons=buttons, color="green")


# ── 台账体检卡 ────────────────────────────────────────────────

LATER = "later"
_MILESTONE_LABELS = {"date": "补上日期"}


def checkup_card(run: dict, viewer: str = "") -> dict | None:
    """一页可能过时的待办和里程碑，逐条选；没有要看的时返回 None。"""
    today = adoption._day(adoption._now())
    rows = adoption.checkup_left(run)
    if not rows:
        return None
    shown, summary = rows[:CHECKUP_ROWS], adoption.checkup_summary(run)
    intro = (f"「{run['project']}」有 {len(rows)} 条可能过时：超期，{adoption.STALE_DAYS.get()} 天没更新，"
             "或里程碑没写日期。**选了就直接改台账**；例外的单独选，其余的在最后一次选定。")
    form = [{"text": intro + (f"\n{_grey('已经' + summary)}" if summary else "")}]
    for number, row in enumerate(shown, 1):
        milestone, name = row["table"] == "facts", row["key"].replace(":", "_")
        labels = {**adoption.CHECKUP, **(_MILESTONE_LABELS if milestone else {})}
        form.append({"text": f"**{number}. {'📅 ' if milestone else ''}{_safe(row['title'], 80)}**\n"
                             + _grey(_safe(_why(row, today), 120)),
                     "select": {"name": f"s_{name}", "value": LATER,
                                "options": [(LATER, "先不处理"), *labels.items()]},
                     "input": {"name": f"d_{name}", "max": 10, "placeholder": "新日期，如 2027-01-15；改期才填"}})
    more = f"提交后接着看剩下的 {len(rows) - len(shown)} 条。" if len(rows) > len(shown) else ""
    form.append({"text": f"**其余没单独选的，都按**\n{_grey(f'只管这一页的 {len(shown)} 条。' + more)}",
                 "select": {"name": "rest", "value": LATER, "options": [
                     (LATER, "先不处理"), *((key, label) for key, label in adoption.CHECKUP.items() if key != "date")]}})
    return feishu.build_form_card(
        f"🩺 {run['project']} · 台账体检", form,
        submit=("提交", _action(run, "check", shown=[row["key"] for row in shown])),
        buttons=[onboarding._button("先到这里", _action(run, "check_stop"))])


def _why(row: dict, today) -> str:
    """为什么列出来：负责人、截止和多久没更新。"""
    parts = [f"负责人 {row['owner']}" if row["owner"] else "没有负责人"]
    if row["due_date"]:
        over = row["due_date"] < today.isoformat()
        parts.append(f"截止 {row['due_date']}" + ("，已超期" if over else ""))
    elif row["table"] == "facts":
        parts.append("没写日期")
    if row["touched"]:
        parts.append(f"最后更新 {row['touched']}")
    return "，".join(parts)


def on_checkup(run: dict, form: dict, actor: str, now: datetime) -> tuple[str, dict]:
    """打开体检卡（已接入卡上的按钮）。"""
    card = checkup_card(run, actor)
    return ("逐条选一下", card) if card else ("都看过了", build(run, actor))


def on_check(run: dict, form: dict, actor: str, now: datetime) -> tuple[str, dict]:
    """s_<表>_<编号>：怎么处理；d_<表>_<编号>：新日期（填了日期、没选处理方式的当作改期）；rest：这一页没单独选的怎么处理。"""
    project, picks, listed = run["project"], [], set(form.get("shown") or [])
    rest = str(form.get("rest") or LATER)
    for row in adoption.checkup_left(run, now):
        name = row["key"].replace(":", "_")
        choice, day = str(form.get(f"s_{name}") or LATER), str(form.get(f"d_{name}") or "").strip()
        if choice == LATER:
            choice = "date" if day else rest
        if row["key"] not in listed or choice == LATER:
            continue
        title = row["title"][:20]
        if choice not in adoption.CHECKUP:
            raise ValueError(f"「{title}」的选择不认识，请重新打开这张卡。")
        if choice == "date" and not day:
            raise ValueError(f"「{title}」要改期，请填上新日期。")
        change = adoption.checkup_change(row, choice, day)
        try:
            if change:
                ledger.from_proposal(change, project)
        except ValueError as exc:
            raise ValueError(f"「{title}」{exc}") from None
        picks.append((row, choice, change))
    if not picks:
        raise ValueError("一条都没有选。不想现在看就点「先到这里」。")
    done, failed = {}, []
    for row, choice, change in picks:
        if change:
            result = candidates.decide(project, "checkup", {**change, "origin_ref": bootstrap.ref_of(run)}, actor)
            if result["status"] != "approved":
                failed.append(result["message"])
                continue
        else:
            db.mark_verified(row["table"], [row["id"]], onboarding._stamp(now))
        done[row["key"]] = choice
    run = _save(run, checkup={**(run["results"].get("checkup") or {}), **done})
    text = f"处理了 {len(done)} 条" + (f"，{len(failed)} 条没成：{failed[0]}" if failed else "")
    return text, checkup_card(run, actor) or _checked_card(run)


def on_check_stop(run: dict, form: dict, actor: str, now: datetime) -> tuple[str, dict]:
    return "好，先到这里", _checked_card(run)


def _save(run: dict, **fields) -> dict:
    db.update_bootstrap_run(run["id"], results={**db.get_bootstrap_run(run["id"])["results"], **fields})
    return db.get_bootstrap_run(run["id"])


def _checked_card(run: dict) -> dict:
    left, buttons = len(adoption.checkup_left(run)), []
    lines = [adoption.checkup_summary(run) or "这次没有处理。"]
    if left:
        lines.append(f"还有 {left} 条没看，想接着看就点下面的按钮，或发 `/onboarding adopt {run['project']}`。")
        buttons = [onboarding._button("接着看", _action(run, "checkup"))]
    lines.append("改错了的，可以在后台「项目」页的「接入和建档记录」里逐条撤回。")
    return onboarding._build(f"🩺 {run['project']} · 台账体检", lines, buttons=buttons, color="green")


HANDLERS: dict[str, Callable[[dict, dict, str, datetime], tuple[str, dict]]] = {
    "go": on_go, "decline": on_decline, "checkup": on_checkup, "check": on_check, "check_stop": on_check_stop}
