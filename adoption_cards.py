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
from bootstrap_cards import NONE, _safe

CHECKUP_ROWS = 15          # 体检卡一页几条
PAUSE, CONTINUE = "pause", "continue"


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
    gap, how = onboarding_steps._workspace_gap(project)

    def render(detail: int) -> dict:
        intro = [f"「{project}」已经在用了，这次只补上项目档案和干系人。**现有台账不会被直接改动。**", "",
                 f"**我看到的现状**：{kind.label}。{_safe(assessment['reason'], 120)}",
                 *(f"- {_safe(line, 200)}" for line in assessment["lines"]), "",
                 f"**接入以后**：{kind.plan}" + ("体检另发一张卡，什么时候看都行。" if kind.checkup else "")]
        if gap:
            intro.append(f"**资料工作区**：{gap}。{how}。")
        rows = [{"text": "\n".join(intro)}]
        if mine:
            rows.append({"text": f"**档案草稿**：从台账、项目预设和近 {adoption.DRAFT_DAYS // 7} 周会议整理的。"
                                 "直接改就行，不要的改成「-」。"})
            rows += shared.draft_rows(mine, detail)
        rows += [{"text": text} for text in shared._draft_notes(run, others)]
        if questions := _questions(run):
            rows.append({"text": "**还差这几项**（不答也能提交" + ("，读资料时会顺便找" if kind.reads else "") + "）"})
            rows += [_question_row(row, detail) for row in questions]
        if _can_pause(run):
            rows.append({"text": f"**每天的资料吸收**\n{_grey('这个项目已经在吸收资料。档案确认以后再吸收，提得会准一些。')}",
                         "select": {"name": "absorb", "value": PAUSE, "options": [
                             (PAUSE, "先停一下，档案和基线做完自动恢复"), (CONTINUE, "照常，不停")]}})
        return feishu.build_form_card(f"🧭 {project} · 接入启动清单", rows, submit=("确认并接入", _action(run, "go")),
                                      buttons=[onboarding._button("这个项目先不接入", _action(run, "decline"))])

    return shared._fit(render)


def _questions(run: dict) -> list[dict]:
    return [row for number in run["results"]["questions"]
            if (row := db.get_question(number)) and row["status"] in onboarding.OPEN]


def _question_row(row: dict, detail: int) -> dict:
    name = f"q{row['id']}"
    text = f"**{_safe(row['text'])}**" + (f"\n{_grey(_safe(row['reason'], 150))}" if row["reason"] and detail else "")
    if row["kind"] == "choice":
        return {"text": text, "select": {"name": name, "value": NONE,
                                         "options": [(NONE, "先不答"), *((value, value) for value in row["options"])]}}
    return {"text": text, "input": {"name": name, "lines": 1 if row["kind"] == "short" else 3, "max": shared.INPUT_CHARS,
                                    "placeholder": f"可以留空；没有就写「{row['options'][-1]}」" if row["options"]
                                    else "可以留空"}}


def _can_pause(run: dict) -> bool:
    """正在每天吸收、还没要求先有档案的，才问要不要停。"""
    project = run["project"]
    return (adoption.kind_of(run).pausable and not absorb.unreadable(project)
            and absorb.MODE.get(project=project) != "off" and not bootstrap.REQUIRES_PROFILE.get(project=project))


def on_go(run: dict, form: dict, actor: str, now: datetime) -> tuple[str, dict]:
    """草稿的控件见 bootstrap_cards.draft_decisions；q<题号>：缺口问题，空着或「先不答」就留着；absorb：停不停吸收。"""
    if (run["phase"], run["status"]) != ("adopt", "waiting"):
        return "这张卡已经处理过了", build(run, actor)
    mine, _ = shared._mine(run, actor)
    decisions = shared.draft_decisions(run["project"], mine, form)
    answered = _answer(_questions(run), form, actor)
    written = shared._review(decisions, actor)
    run = adoption.accept(run, actor, now, pause=_can_pause(run) and form.get("absorb", PAUSE) == PAUSE)
    done = "，".join(filter(None, [f"写入 {written} 项" if written else "", f"记下 {answered} 个回答" if answered else ""]))
    return "已接入" + (f"：{done}" if done else ""), build(run, actor)


def _answer(questions: list[dict], form: dict, actor: str) -> int:
    """把填了的题交给各自的清单项写入。有一题不能用就把前面写的撤回并提示，整张卡改好再交。"""
    written, count = [], 0
    for row in questions:
        value = str(form.get(f"q{row['id']}") or "").strip()
        if not value or (row["kind"] == "choice" and value == NONE):
            continue
        result = onboarding.answer(row["id"], value, actor)
        if not result["ok"]:
            for number in reversed(written):
                onboarding.undo(number, actor)
            raise ValueError(f"「{row['text'][:20]}」{result['text']}")
        written += [row["id"]] if result["undo"] else []
        count += 1
    return count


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
        lines.append("接着读资料：我先挑几份给你确认，确认后才读正文。")
    elif run["phase"] != "adopt":
        lines.append(f"资料还读不了：{_safe(reason, 100)}。接好以后发 `/onboarding draft {project}`，我再读资料、建基线。"
                     if reason else f"想让我读资料、建基线时发 `/onboarding draft {project}`。")
    else:
        lines.append("现在的台账就是基线，以前的资料不重读。" + (
            "" if reason or absorb.MODE.get(project=project) != "confirm" else "以后新增和改过的资料，每天早上先问你再读。"))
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
             "或里程碑没写日期。逐条选一下，**选了就直接改台账**；不确定的不用管。")
    form = [{"text": intro + (f"\n{_grey('已经' + summary)}" if summary else "")}]
    for number, row in enumerate(shown, 1):
        milestone, name = row["table"] == "facts", row["key"].replace(":", "_")
        labels = {**adoption.CHECKUP, **(_MILESTONE_LABELS if milestone else {})}
        form.append({"text": f"**{number}. {'📅 ' if milestone else ''}{_safe(row['title'], 80)}**\n"
                             + _grey(_safe(_why(row, today), 120)),
                     "select": {"name": f"s_{name}", "value": LATER,
                                "options": [(LATER, "先不处理"), *labels.items()]},
                     "input": {"name": f"d_{name}", "max": 10, "placeholder": "新日期，如 2027-01-15；改期才填"}})
    if len(rows) > len(shown):
        form.append({"text": f"提交后接着看剩下的 {len(rows) - len(shown)} 条。"})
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
    """s_<表>_<编号>：怎么处理；d_<表>_<编号>：新日期（填了日期、没选处理方式的当作改期）。"""
    project, picks, listed = run["project"], [], set(form.get("shown") or [])
    for row in adoption.checkup_left(run, now):
        name = row["key"].replace(":", "_")
        choice, day = str(form.get(f"s_{name}") or LATER), str(form.get(f"d_{name}") or "").strip()
        if row["key"] not in listed or (choice == LATER and not day):
            continue
        choice, title = "date" if choice == LATER else choice, row["title"][:20]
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
