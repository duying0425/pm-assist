"""冷启动 P5d「试用期」：新项目开始每日吸收资料后，先看建议提得准不准，再由 PM 决定要不要改为自动提取。

按样本结束，不按日历：审过的建议和天数都够了才出结论卡；不够就自动顺延，阶段说明里写着还差几条；过了最长时间
仍不够，发一张卡让人选。挂起和降级启动的时间不算，降级期间提的建议也不算采纳率。系统只给依据和建议，改不改
设置由项目的 PM 或管理员点按钮决定。

状态存在项目标记 ``~trial``：on 正在试用 | asked 结论卡发过了，等决定 | done 已结束。note 是本轮开始时间（UTC），
count 是第几轮。设计见 Claude 文档《pm-assist 冷启动改善方案》「渐进信任」「进度慢于预期时」。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import absorb
import access
import bootstrap
import db
import feishu
import onboarding
import settings

STEP = "~trial"
ORIGIN = "file"       # 样本：每日资料吸收提的建议（对话和会议来的不算）
WEEK = timedelta(days=7)
LISTED = 3            # 忽略分布各列前几名

MIN_SAMPLES = settings.define(
    "trial_min_samples", group=onboarding.GROUP, label="试用期最少审几条", kind="int", default=20, minimum=5,
    maximum=200, unit="条", per_project=True,
    description="新项目开始吸收资料后进入试用期：审过的资料吸收建议够这么多条、也满最少天数，才给出要不要改为自动提取"
                "的建议。不够时自动顺延。")
MIN_DAYS = settings.define(
    "trial_min_days", group=onboarding.GROUP, label="试用期最少几天", kind="int", default=7, minimum=1, maximum=60,
    unit="天", per_project=True, description="挂起和降级启动的时间不算。")
MAX_WEEKS = settings.define(
    "trial_max_weeks", group=onboarding.GROUP, label="试用期最长几周", kind="int", default=8, minimum=1, maximum=52,
    unit="周", per_project=True, description="过了这么久审过的建议还不够，就发卡请 PM 选择：保持确认模式，或按现有样本决定。")
UP_PERCENT = settings.define(
    "trust_up_percent", group=onboarding.GROUP, label="放手的采纳率", kind="int", default=60, minimum=30, maximum=100,
    unit="%", per_project=True, description="入库的占审过的比例达到这个数，建议把资料吸收改为自动提取。")
DOWN_PERCENT = settings.define(
    "trust_down_percent", group=onboarding.GROUP, label="收紧的采纳率", kind="int", default=40, minimum=0, maximum=90,
    unit="%", per_project=True,
    description="采纳率低于这个数：试用期里列出忽略最多的几类，请 PM 补档案或排除规则；已经自动提取的，建议改回每天确认。")


# ── 样本和采纳率 ─────────────────────────────────────────────

@dataclass(frozen=True)
class Tally:
    approved: list[dict]
    ignored: list[dict]

    @property
    def reviewed(self) -> int:
        return len(self.approved) + len(self.ignored)

    @property
    def percent(self) -> int:
        return round(100 * len(self.approved) / self.reviewed) if self.reviewed else 0


def tally(project: str, since: datetime, *, reviewed_since: datetime | None = None) -> Tally:
    """since 之后提出、已经审过的资料吸收建议；降级期间提的另算，不计在内。"""
    degraded = onboarding.spans(project, bootstrap.DEGRADED)
    rows = [row for row in db.list_candidates(
        projects=[project], status=None, origin=ORIGIN, created_since=onboarding._stamp(since),
        reviewed_since=onboarding._stamp(reviewed_since) if reviewed_since else None)
        if not onboarding.within(onboarding._parse(row["created_at"]), degraded)]
    return Tally(*([row for row in rows if row["status"] == status] for status in ("approved", "ignored")))


def ignored_lines(rows: list[dict]) -> list[str]:
    """忽略的建议按类别和资料目录的分布。"""
    def top(values) -> str:
        return "、".join(f"{value} {count} 条" for value, count in Counter(values).most_common(LISTED))

    places = [(row["payload"].get("evidence") or {}).get("ref", "") for row in rows]
    lines = [f"- 忽略最多的类别：{top(feishu.suggestion_group_label(row['payload']) for row in rows)}"] if rows else []
    if places := [place.rpartition("/")[0] or "项目根目录" for place in places if place]:
        lines.append(f"- 忽略最多的目录：{top(places)}")
    return lines


def fix_hints(project: str) -> list[str]:
    """采纳率低时能做什么。"""
    return [f"- 补档案，让我知道什么重要：`/onboarding ask {project}`",
            "- 整类都不想要的：后台「项目」页「本项目设置」里的「提取范围：不该提的」加一行",
            f"- 整个目录都不用读的：`/absorb skip {project} 目录名`"]


# ── 状态 ──────────────────────────────────────────────────

@dataclass(frozen=True)
class State:
    """一个项目试用期的进展。"""
    project: str
    mark: dict
    tally: Tally
    elapsed: timedelta          # 扣掉挂起和降级之后的时间

    @property
    def days(self) -> int:
        return self.elapsed.days

    @property
    def enough(self) -> bool:
        return (self.tally.reviewed >= MIN_SAMPLES.get(project=self.project)
                and self.days >= MIN_DAYS.get(project=self.project))

    @property
    def overdue(self) -> bool:
        return self.days >= 7 * MAX_WEEKS.get(project=self.project)


def running(project: str) -> bool:
    mark = db.get_onboarding_mark("project", project, STEP)
    return bool(mark and mark["state"] != "done" and absorb.MODE.get(project=project) == "confirm")


def finished(project: str, steps: dict | None = None) -> bool:
    """试用期过了，或用不着：吸收方式已经不是「每天确认」，或项目没有工作区可读。steps 是清单项状态（有现成的就传）。"""
    mark = db.get_onboarding_mark("project", project, STEP)
    if (mark and mark["state"] == "done") or absorb.MODE.get(project=project) != "confirm":
        return True
    row = (steps or {}).get("workspace")
    return bool(row and row["state"] in ("na", "skipped"))


def state(project: str, now: datetime) -> State:
    mark = db.get_onboarding_mark("project", project, STEP)
    since = onboarding._parse(mark["note"])
    off = onboarding.spans(project, onboarding.PAUSED) + onboarding.spans(project, bootstrap.DEGRADED)
    return State(project, mark, tally(project, since), onboarding.time_outside(since, now, off))


def _detail(project: str, now: datetime) -> str:
    """阶段后面的一句：审了几条、还差多少。"""
    if not running(project):
        return "还没开始吸收资料"
    current, samples, days = state(project, now), MIN_SAMPLES.get(project=project), MIN_DAYS.get(project=project)
    if current.mark["state"] == "asked":
        return f"等你决定，`/onboarding trial {project}` 调出小结"
    left = [f"还差 {samples - current.tally.reviewed} 条" if current.tally.reviewed < samples else "",
            f"还差 {days - current.days} 天" if current.days < days else ""]
    return f"已审 {current.tally.reviewed}/{samples} 条，" + "、".join(filter(None, left) if any(left) else ["够了"])


onboarding.stage_def("试用期", finished, _detail)


@absorb.register_note
def _confirm_note(project: str) -> str:
    """资料吸收确认卡上的一行：试用期到哪了，本周采纳率多少。"""
    if not onboarding.enrolled(project) or not running(project):
        return ""
    now = onboarding._now()
    week = tally(project, onboarding._parse(db.get_onboarding_mark("project", project, STEP)["note"]),
                 reviewed_since=now - WEEK)
    return (f"🎓 试用期：{_detail(project, now)}。"
            + (f"近 7 天审了 {week.reviewed} 条，采纳率 {week.percent}%" if week.reviewed else "近 7 天还没审过资料吸收的建议"))


# ── 推送：该开始的开始，该出结论的出卡，每轮一张 ───────────────────────────

def _start(project: str, actor: str, now: datetime, count: int = 1) -> None:
    db.set_onboarding_mark("project", project, STEP, "on", note=onboarding._stamp(now), count=count, actor=actor,
                           at=onboarding._stamp(now))


def from_history(project: str, actor: str, now: datetime) -> None:
    """已有项目接入：以前审过的资料吸收建议够多时从第一条算起，直接按历史采纳率判断；不够的照常从头攒。"""
    if db.get_onboarding_mark("project", project, STEP) or absorb.MODE.get(project=project) != "confirm":
        return
    counted = tally(project, datetime.fromtimestamp(0, timezone.utc))
    if counted.reviewed >= MIN_SAMPLES.get(project=project):
        first = min(row["created_at"] for row in (*counted.approved, *counted.ignored))
        db.set_onboarding_mark("project", project, STEP, "on", note=first, count=1, actor=actor,
                               at=onboarding._stamp(now))


def _plan(project: str, now: datetime) -> list[onboarding.Delivery]:
    if onboarding.suspended(project, now=now) or bootstrap.degraded(project):
        return []
    mark = db.get_onboarding_mark("project", project, STEP)
    if not mark:
        if absorb.MODE.get(project=project) == "confirm" and not bootstrap.absorb_gate(project) \
                and not absorb.unreadable(project):
            _start(project, "", now)       # 档案和基线做完、资料能读了：每日吸收从这时开始
        return []
    if mark["state"] != "on" or not running(project):
        return []
    current = state(project, now)
    if not current.enough and not current.overdue:
        return []
    return [onboarding.Delivery("trial", onboarding.leads(project), card(current), lambda: db.set_onboarding_mark(
        "project", project, STEP, "asked", note=mark["note"], count=mark["count"], actor=mark["actor"],
        at=onboarding._stamp(now)))]


onboarding.register_planner(onboarding.started, _plan)


# ── 结论卡 ─────────────────────────────────────────────────

def _choices(project: str, best: str, offered: dict[str, str]) -> list[dict]:
    return [onboarding._button(text, {"action": f"trial_{key}", "project": project},
                               "primary" if key == best else "default") for key, text in offered.items()]


def card(current: State, *, decide: bool = False) -> dict:
    """结论和选择。decide：样本不够也按现有的给结论（点了「按现有样本决定」）。"""
    project, counted = current.project, current.tally
    total = (f"试用期审了 {counted.reviewed} 条资料吸收建议，入库 {len(counted.approved)} 条，忽略 {len(counted.ignored)} 条，"
             f"**采纳率 {counted.percent}%**（{current.days} 天，挂起和降级的时间不算）。")
    title = f"🎓 试用期小结 · {project}"
    if not current.enough and not (decide and counted.reviewed):
        needed = MIN_SAMPLES.get(project=project)
        return onboarding._build(title, [
            f"过去 {current.days} 天只审过 {counted.reviewed} 条资料吸收建议（要 {needed} 条才好判断）。"
            if current.overdue else f"还没到下结论的时候：{_detail(project, onboarding._now())}。",
            "", "保持确认模式：每天照常先发确认卡，以后建议够多了再来问你。"],
            buttons=_choices(project, "keep", {
                "keep": "保持确认模式", **({"now": "按现有样本决定"} if counted.reviewed else {})}))
    if counted.percent >= UP_PERCENT.get(project=project):
        best, advice = "auto", ["提得比较准，可以改为每天自动提取：不再先发确认卡，提出的仍进待审建议，由你点「入库」。"]
    elif counted.percent < DOWN_PERCENT.get(project=project):
        best, advice = "again", ["忽略的偏多，先不要放手。看看是哪里不合适：", *ignored_lines(counted.ignored), "",
                                 "可以这样改：", *fix_hints(project), "", "改完点「再试一轮」，重新计数。"]
    else:
        best, advice = "keep", ["还说不上准，建议先保持每天确认。", *ignored_lines(counted.ignored)]
    return onboarding._build(title, [total, "", *advice], buttons=_choices(project, best, {
        "auto": "改为自动提取", "keep": "保持确认模式", "again": "再试一轮"}))


def command(project: str) -> dict | str:
    """/onboarding trial 项目：看进展，或重新调出结论卡。权限由 onboarding.command 检查。"""
    if finished(project, {row["key"]: row for row in onboarding.status("project", project)}):
        return f"「{project}」的试用期已经结束，或用不着试用。资料吸收现在是：{absorb.MODE.label_of(absorb.MODE.get(project=project))}。"
    if not running(project):
        return f"「{project}」还没开始每天吸收资料，试用期从那时算起。"
    return card(state(project, onboarding._now()))


_ENDINGS = {"auto": "资料吸收已改为每天自动提取。提出的仍进待审建议，由你点「入库」。想改回来：后台「项目」页的「本项目设置」。",
            "keep": "保持每天先确认再提取。",
            "again": "重新开始计数，够了再给你小结。"}


def handle_card(value: dict, actor: str) -> dict:
    """trial_* 按钮（main 经 _answer_in_time 在线程里调）。"""
    action, project = str(value.get("action") or "").removeprefix("trial_"), str(value.get("project") or "")
    if not access.can_manage_project(db.get_user(actor) if actor else None, project):
        return onboarding._toast("只有项目的 PM 和管理员可以操作。", False)
    title = f"🎓 试用期 · {project}"
    if not running(project):
        return onboarding._toast("试用期已经结束了。", True, onboarding._build(title, [command(project)]))
    now = onboarding._now()
    if action == "now":
        return onboarding._toast("按现有样本看", True, card(state(project, now), decide=True))
    if action not in _ENDINGS:
        return onboarding._toast("未知操作。", False)
    mark = db.get_onboarding_mark("project", project, STEP)
    if action == "again":
        _start(project, actor, now, mark["count"] + 1)
    else:
        if action == "auto":
            settings.update(absorb.MODE.key, "auto", actor, project=project)
        db.set_onboarding_mark("project", project, STEP, "done", note=mark["note"], count=mark["count"], actor=actor,
                               at=onboarding._stamp(now))
    return onboarding._toast("已处理", True, onboarding._build(title, [_ENDINGS[action]]))
