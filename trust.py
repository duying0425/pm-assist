"""冷启动 P5d「渐进信任」：先试用，再按表现建议放手或收回一档。

两段，同一套样本和门槛（采纳率 ``UP_PERCENT`` / ``DOWN_PERCENT``）：

- **试用期**（项目标记 ``~trial``）：新项目开始每日吸收资料后，先看建议提得准不准，再由 PM 决定要不要改为自动
  提取。按样本结束，不按日历：审过的建议和天数都够了才出结论卡；不够就自动顺延，阶段说明里写着还差几条；过了最长
  时间仍不够，发一张卡让人选。挂起和降级启动的时间不算，降级期间提的建议也不算采纳率。状态：on 正在试用 |
  asked 结论卡发过了，等决定 | done 已结束；note 是本轮开始时间（UTC），count 是第几轮。
- **之后**（标记 ``~trust:<能力>``，项目的记在项目上，全局的记在 system 上）：每项能力声明一次（``capability``），
  表现够好就建议放手一档，变差就建议收回一档。决定过以后歇一段再看，样本从上次决定或上次改设置之后重新算。
  asked 卡发过了 | kept 保持不变 | changed 按建议改了。

系统只给依据和建议卡；项目的设置由该项目的 PM 或管理员决定，全局的设置只由管理员决定。没有项目走启动流程时
什么都不发，已有项目的行为不变。设计见 Claude 文档《pm-assist 冷启动改善方案》「渐进信任」「进度慢于预期时」。
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import absorb
import access
import bootstrap
import db
import onboarding
import quiet
import routing
import settings
import wording
from intake_handlers import meetings


def _verdict(project: str, counted: "Tally") -> str:
    """按采纳率：auto 可以放手 | again 偏低，先改源头再试 | keep 说不上准。试用期结论和之后的建议共用。"""
    if counted.percent >= UP_PERCENT.get(project=project):
        return "auto"
    return "again" if counted.percent < DOWN_PERCENT.get(project=project) else "keep"


# ══ 试用期 ══════════════════════════════════════════════════

TRIAL_STEP = "~trial"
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
    lines = [f"- 忽略最多的类别：{top(wording.suggestion_group_label(row['payload']) for row in rows)}"] if rows else []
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
class TrialState:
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


def trial_running(project: str) -> bool:
    mark = db.get_onboarding_mark("project", project, TRIAL_STEP)
    return bool(mark and mark["state"] != "done" and absorb.MODE.get(project=project) == "confirm")


def trial_finished(project: str, steps: dict | None = None) -> bool:
    """试用期过了，或用不着：吸收方式已经不是「每天确认」，或项目没有工作区可读。steps 是清单项状态（有现成的就传）。"""
    mark = db.get_onboarding_mark("project", project, TRIAL_STEP)
    if (mark and mark["state"] == "done") or absorb.MODE.get(project=project) != "confirm":
        return True
    row = (steps or {}).get("workspace")
    return bool(row and row["state"] in ("na", "skipped"))


def trial_state(project: str, now: datetime) -> TrialState:
    mark = db.get_onboarding_mark("project", project, TRIAL_STEP)
    since = onboarding._parse(mark["note"])
    off = onboarding.spans(project, onboarding.PAUSED) + onboarding.spans(project, bootstrap.DEGRADED)
    return TrialState(project, mark, tally(project, since), onboarding.time_outside(since, now, off))


def _trial_detail(project: str, now: datetime) -> str:
    """阶段后面的一句：审了几条、还差多少。"""
    if not trial_running(project):
        return "还没开始吸收资料"
    current, samples, days = trial_state(project, now), MIN_SAMPLES.get(project=project), MIN_DAYS.get(project=project)
    if current.mark["state"] == "asked":
        return f"等你决定，`/onboarding trial {project}` 调出小结"
    left = [f"还差 {samples - current.tally.reviewed} 条" if current.tally.reviewed < samples else "",
            f"还差 {days - current.days} 天" if current.days < days else ""]
    return f"已审 {current.tally.reviewed}/{samples} 条，" + "、".join(filter(None, left) if any(left) else ["够了"])


onboarding.stage_def("试用期", trial_finished, _trial_detail)


@absorb.register_note
def _confirm_note(project: str) -> str:
    """资料吸收确认卡上的一行：试用期到哪了，本周采纳率多少。"""
    if not onboarding.enrolled(project) or not trial_running(project):
        return ""
    now = onboarding._now()
    week = tally(project, onboarding._parse(db.get_onboarding_mark("project", project, TRIAL_STEP)["note"]),
                 reviewed_since=now - WEEK)
    return (f"🎓 试用期：{_trial_detail(project, now)}。"
            + (f"近 7 天审了 {week.reviewed} 条，采纳率 {week.percent}%" if week.reviewed else "近 7 天还没审过资料吸收的建议"))


# ── 推送：该开始的开始，该出结论的出卡，每轮一张 ───────────────────────────

def _trial_start(project: str, actor: str, now: datetime, count: int = 1) -> None:
    db.set_onboarding_mark("project", project, TRIAL_STEP, "on", note=onboarding._stamp(now), count=count, actor=actor,
                           at=onboarding._stamp(now))


def from_history(project: str, actor: str, now: datetime) -> None:
    """已有项目接入：以前审过的资料吸收建议够多时从第一条算起，直接按历史采纳率判断；不够的照常从头攒。"""
    if db.get_onboarding_mark("project", project, TRIAL_STEP) or absorb.MODE.get(project=project) != "confirm":
        return
    counted = tally(project, datetime.fromtimestamp(0, timezone.utc))
    if counted.reviewed >= MIN_SAMPLES.get(project=project):
        first = min(row["created_at"] for row in (*counted.approved, *counted.ignored))
        db.set_onboarding_mark("project", project, TRIAL_STEP, "on", note=first, count=1, actor=actor,
                               at=onboarding._stamp(now))


def _trial_plan(project: str, now: datetime) -> list[onboarding.Delivery]:
    if onboarding.suspended(project, now=now) or bootstrap.degraded(project):
        return []
    mark = db.get_onboarding_mark("project", project, TRIAL_STEP)
    if not mark:
        if absorb.MODE.get(project=project) == "confirm" and not bootstrap.absorb_gate(project) \
                and not absorb.unreadable(project):
            _trial_start(project, "", now)       # 档案和基线做完、资料能读了：每日吸收从这时开始
        return []
    if mark["state"] != "on" or not trial_running(project):
        return []
    current = trial_state(project, now)
    if not current.enough and not current.overdue or quiet.enabled(project):    # 无感支持的项目不拿小结打扰，要看发命令
        return []
    return [onboarding.Delivery("trial", onboarding.leads(project), trial_card(current), lambda: db.set_onboarding_mark(
        "project", project, TRIAL_STEP, "asked", note=mark["note"], count=mark["count"], actor=mark["actor"],
        at=onboarding._stamp(now)))]


onboarding.register_planner(onboarding.started, _trial_plan)


# ── 结论卡 ─────────────────────────────────────────────────

def _trial_choices(project: str, best: str, offered: dict[str, str]) -> list[dict]:
    return [onboarding._button(text, {"action": f"trial_{key}", "project": project},
                               "primary" if key == best else "default") for key, text in offered.items()]


def trial_card(current: TrialState, *, decide: bool = False) -> dict:
    """结论和选择。decide：样本不够也按现有的给结论（点了「按现有样本决定」）。"""
    project, counted = current.project, current.tally
    total = (f"试用期审了 {counted.reviewed} 条资料吸收建议，入库 {len(counted.approved)} 条，忽略 {len(counted.ignored)} 条，"
             f"**采纳率 {counted.percent}%**（{current.days} 天，挂起和降级的时间不算）。")
    title = f"🎓 试用期小结 · {project}"
    if not current.enough and not (decide and counted.reviewed):
        needed = MIN_SAMPLES.get(project=project)
        return onboarding._build(title, [
            f"过去 {current.days} 天只审过 {counted.reviewed} 条资料吸收建议（要 {needed} 条才好判断）。"
            if current.overdue else f"还没到下结论的时候：{_trial_detail(project, onboarding._now())}。",
            "", "保持确认模式：每天照常先发确认卡，以后建议够多了再来问你。"],
            buttons=_trial_choices(project, "keep", {
                "keep": "保持确认模式", **({"now": "按现有样本决定"} if counted.reviewed else {})}))
    best = _verdict(project, counted)
    if best == "auto":
        advice = ["提得比较准，可以改为每天自动提取：不再先发确认卡，提出的仍进待审建议，由你点「入库」。"]
    elif best == "again":
        advice = ["忽略的偏多，先不要放手。看看是哪里不合适：", *ignored_lines(counted.ignored), "",
                  "可以这样改：", *fix_hints(project), "", "改完点「再试一轮」，重新计数。"]
    else:
        advice = ["还说不上准，建议先保持每天确认。", *ignored_lines(counted.ignored)]
    return onboarding._build(title, [total, "", *advice], buttons=_trial_choices(project, best, {
        "auto": "改为自动提取", "keep": "保持确认模式", "again": "再试一轮"}))


def trial_command(project: str) -> dict | str:
    """/onboarding trial 项目：看进展，或重新调出结论卡。权限由 onboarding.command 检查。"""
    if trial_finished(project, {row["key"]: row for row in onboarding.status("project", project)}):
        return f"「{project}」的试用期已经结束，或用不着试用。资料吸收现在是：{absorb.MODE.label_of(absorb.MODE.get(project=project))}。"
    if not trial_running(project):
        return f"「{project}」还没开始每天吸收资料，试用期从那时算起。"
    return trial_card(trial_state(project, onboarding._now()))


_TRIAL_ENDINGS = {"auto": "资料吸收已改为每天自动提取。提出的仍进待审建议，由你点「入库」。想改回来：后台「项目」页的「本项目设置」。",
            "keep": "保持每天先确认再提取。",
            "again": "重新开始计数，够了再给你小结。"}


def handle_trial_card(value: dict, actor: str) -> dict:
    """trial_* 按钮（actions.respond 在线程里调）。"""
    action, project = str(value.get("action") or "").removeprefix("trial_"), str(value.get("project") or "")
    if not access.can_manage_project(db.get_user(actor) if actor else None, project):
        return onboarding._toast("只有项目的 PM 和管理员可以操作。", False)
    title = f"🎓 试用期 · {project}"
    if not trial_running(project):
        return onboarding._toast("试用期已经结束了。", True, onboarding._build(title, [trial_command(project)]))
    now = onboarding._now()
    if action == "now":
        return onboarding._toast("按现有样本看", True, trial_card(trial_state(project, now), decide=True))
    if action not in _TRIAL_ENDINGS:
        return onboarding._toast("未知操作。", False)
    mark = db.get_onboarding_mark("project", project, TRIAL_STEP)
    if action == "again":
        _trial_start(project, actor, now, mark["count"] + 1)
    else:
        if action == "auto":
            settings.update(absorb.MODE.key, "auto", actor, project=project)
        db.set_onboarding_mark("project", project, TRIAL_STEP, "done", note=mark["note"], count=mark["count"], actor=actor,
                               at=onboarding._stamp(now))
    return onboarding._toast("已处理", True, onboarding._build(title, [_TRIAL_ENDINGS[action]]))


# ══ 试用期之后：按表现建议放手或收回 ══════════════════════════════

STEP = "~trust:"
WRONG_LIMIT = 2       # 已经直接归入时，分错几场就建议收回
WINDOW = timedelta(days=90)     # 最多看最近这么久的样本，免得很早以前的表现盖住现在的

REST_DAYS = settings.define(
    "trust_rest_days", group=onboarding.GROUP, label="信任建议的间隔", kind="int", default=30, minimum=7, maximum=180,
    unit="天", description="「改为自动」「改回确认」这类建议卡，处理过或问过之后多久才再看一次。")
ROUTING_SAMPLES = settings.define(
    "trust_routing_samples", group=onboarding.GROUP, label="参会人分拣：对照几场才建议放手", kind="int", default=20,
    minimum=5, maximum=200, unit="场",
    description="「按参会人分拣」的判断和会议最后归属对照过这么多场、没有一场不同，才建议升一档。"
                "只算按名称、上传人指定或人工确定归属的会议。")


@dataclass(frozen=True)
class Advice:
    value: str            # 建议改成的设置值
    better: bool          # True 放手一档，False 收回一档
    lines: list[str]      # 依据


@dataclass(frozen=True)
class Capability:
    key: str
    label: str
    setting: settings.Setting
    advise: Callable[[str, datetime], Advice | None]   # (项目名或空, 样本从什么时候算起) -> 建议；没到时候返回 None
    per_project: bool
    decided: Callable[[str], datetime | None] = lambda project: None     # 别处做过的决定（如试用期），也要歇一段


_CAPABILITIES: dict[str, Capability] = {}


def capability(key: str, *, label: str, setting: settings.Setting, per_project: bool, decided=None):
    """登记一项能力，装饰它的 advise 函数。"""
    if key in _CAPABILITIES:
        raise ValueError(f"能力 {key} 重复登记")

    def register(advise):
        extra = {"decided": decided} if decided else {}
        _CAPABILITIES[key] = Capability(key, label, setting, advise, per_project, **extra)
        return advise
    return register


# ── 各项能力 ────────────────────────────────────────────────

def _trial_decided(project: str) -> datetime | None:
    mark = db.get_onboarding_mark("project", project, TRIAL_STEP)
    return onboarding._parse(mark["updated_at"]) if mark and mark["state"] == "done" else None


@capability("absorb", label="资料吸收", setting=absorb.MODE, per_project=True, decided=_trial_decided)
def _absorb(project: str, since: datetime) -> Advice | None:
    mode = absorb.MODE.get(project=project)
    if mode == "off" or not trial_finished(project):
        return None
    counted = tally(project, since)
    if counted.reviewed < MIN_SAMPLES.get(project=project):
        return None
    facts = [f"最近审了 {counted.reviewed} 条资料吸收建议，入库 {len(counted.approved)} 条，采纳率 {counted.percent}%。"]
    verdict = _verdict(project, counted)
    if mode == "confirm" and verdict == "auto":
        return Advice("auto", True, [*facts, "改了以后不再先发确认卡，提出的仍进待审建议，由你点「入库」。"])
    if mode == "auto" and verdict == "again":
        return Advice("confirm", False, [*facts, *ignored_lines(counted.ignored), "",
                                         "也可以先从源头改：", *fix_hints(project)])
    return None


_NEXT = {"shadow": "hint", "hint": "on"}


@capability("routing", label="会议按参会人分拣", setting=routing.PEOPLE_MODE, per_project=False)
def _routing(_subject: str, since: datetime) -> Advice | None:
    mode = routing.PEOPLE_MODE.get()
    if mode == "off":
        return None
    compared = meetings.people_comparisons(since)
    wrong = [row for row in compared if row["guess"] != row["project"]]
    listed = [f"- M{row['id']}：参会人指向「{row['guess']}」，最后归到「{row['project']}」" for row in wrong[:5]]
    if mode == "on":
        return Advice("hint", False, [f"最近有 {len(wrong)} 场会议按参会人分得不对：", *listed]) \
            if len(wrong) >= WRONG_LIMIT else None
    if len(compared) < ROUTING_SAMPLES.get() or wrong:
        return None
    return Advice(_NEXT[mode], True, [f"最近 {len(compared)} 场会议，按参会人的判断和最后的归属全部一致。"])


# ── 什么时候看、发给谁 ─────────────────────────────────────────

def _kind(item: Capability) -> str:
    return "project" if item.per_project else "system"


def _current(item: Capability, project: str) -> str:
    return item.setting.get(project=project) if item.per_project else item.setting.get()


def _advice(item: Capability, project: str, now: datetime) -> Advice | None:
    """现在该不该提；上次问过、决定过或改过设置之后还没歇够，或样本不够时不提。"""
    mark = db.get_onboarding_mark(_kind(item), project, STEP + item.key)
    decided = [moment for moment in (onboarding._parse(mark["updated_at"]) if mark else None, item.decided(project))
               if moment]
    if decided and now - max(decided) < timedelta(days=REST_DAYS.get()):
        return None
    # 样本只算上次决定之后、现在这一档设置下的
    scopes = dict.fromkeys([project, ""] if item.per_project else [""])
    changed = [onboarding._parse(row["created_at"]) for scope in scopes
               for row in db.list_setting_changes(item.setting.key, 1, project=scope)]
    return item.advise(project, max([now - WINDOW, *decided, *changed]))


def _plan(project: str, now: datetime) -> list[onboarding.Delivery]:
    """project 为空时看全局的能力。"""
    if project and (quiet.enabled(project) or onboarding.suspended(project, now=now)):
        return []
    plans = []
    for item in _CAPABILITIES.values():
        if item.per_project != bool(project):
            continue
        if advice := _advice(item, project, now):
            people = onboarding.leads(project) if project else [
                user["open_id"] for user in access.admins() if not quiet.person(user["open_id"])]
            if not people:       # 只剩用无感支持的管理员：先不问，记成问过会漏掉这条建议
                continue
            plans.append(onboarding.Delivery("trust", people, card(item, project, advice),
                                             lambda item=item, advice=advice: _mark(item, project, "asked", advice.value, now)))
    return plans


def _mark(item: Capability, project: str, state: str, value: str, now: datetime, actor: str = "") -> None:
    db.set_onboarding_mark(_kind(item), project, STEP + item.key, state, note=value, actor=actor,
                           at=onboarding._stamp(now))


def _subjects() -> list[str]:
    started = onboarding.started()
    return [*started, ""] if started else []


onboarding.register_planner(_subjects, _plan)


# ── 建议卡 ─────────────────────────────────────────────────

def _title(item: Capability, project: str) -> str:
    return f"🎚 {item.label}" + (f" · {project}" if project else "")


def card(item: Capability, project: str, advice: Advice) -> dict:
    label, now = item.setting.label_of(advice.value), _current(item, project)
    value = {"key": item.key, "project": project, "from": now, "to": advice.value}
    return onboarding._build(_title(item, project), [
        f"**{'可以放手一档' if advice.better else '建议收回一档'}：改为「{label}」**",
        f"现在是「{item.setting.label_of(now)}」。", "", *advice.lines, "",
        "不改也行，过一段时间再看。"], buttons=[
        onboarding._button(f"改为「{label}」"[:30], {"action": "trust_accept", **value}, "primary"),
        onboarding._button("保持不变", {"action": "trust_keep", **value})],
        color="blue" if advice.better else "orange")


def handle_card(value: dict, actor: str) -> dict:
    """trust_* 按钮（actions.respond 在线程里调）。"""
    item, project = _CAPABILITIES.get(str(value.get("key") or "")), str(value.get("project") or "")
    user = db.get_user(actor) if actor else None
    if not item or item.per_project != bool(project):
        return onboarding._toast("未知操作。", False)
    if not (access.can_manage_project(user, project) if project else access.is_active_admin(user)):
        return onboarding._toast("只有项目的 PM 和管理员可以操作。" if project else "只有管理员可以操作。", False)
    action, target, now = value.get("action"), str(value.get("to") or ""), onboarding._now()
    if _current(item, project) != value.get("from"):
        text = f"设置已经改过了，现在是「{item.setting.label_of(_current(item, project))}」，这张卡不再生效。"
        return onboarding._toast("设置已经改过了。", True, onboarding._build(_title(item, project), [text]))
    if action == "trust_keep":
        _mark(item, project, "kept", target, now, actor)
        text = f"保持「{item.setting.label_of(_current(item, project))}」。"
    elif action == "trust_accept":
        settings.update(item.setting.key, target, actor, project=project or None)
        _mark(item, project, "changed", target, now, actor)
        text = (f"已改为「{item.setting.label_of(target)}」。想改回来：后台"
                + ("「项目」页的「本项目设置」。" if project else "「配置」页。"))
    else:
        return onboarding._toast("未知操作。", False)
    return onboarding._toast("已处理", True, onboarding._build(_title(item, project), [text]))
