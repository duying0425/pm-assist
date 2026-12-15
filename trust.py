"""冷启动 P5d「渐进信任」：某项能力的表现够好就建议放手一档，变差就建议收回一档。

每项能力声明一次（``capability``）：对应哪个设置、怎么看表现、达标或不达标时建议改成什么。系统只发建议卡，
列出依据；项目的设置由该项目的 PM 或管理员决定，全局的设置只由管理员决定。决定过以后歇一段再看，样本从上次
决定或上次改设置之后重新算。新项目的第一次决定由试用期（trial.py）负责，这里管之后的。

问过和决定过记在标记 ``~trust:<能力>``（项目的记在项目上，全局的记在 system 上）：asked 卡发过了 | kept 保持不变 |
changed 按建议改了。没有项目走启动流程时什么都不发，已有项目的行为不变。
设计见 Claude 文档《pm-assist 冷启动改善方案》「渐进信任」。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import absorb
import access
import db
import onboarding
import routing
import settings
import trial
from intake_handlers import meetings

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
    mark = db.get_onboarding_mark("project", project, trial.STEP)
    return onboarding._parse(mark["updated_at"]) if mark and mark["state"] == "done" else None


@capability("absorb", label="资料吸收", setting=absorb.MODE, per_project=True, decided=_trial_decided)
def _absorb(project: str, since: datetime) -> Advice | None:
    mode = absorb.MODE.get(project=project)
    if mode == "off" or not trial.finished(project):
        return None
    counted = trial.tally(project, since)
    if counted.reviewed < trial.MIN_SAMPLES.get(project=project):
        return None
    facts = [f"最近审了 {counted.reviewed} 条资料吸收建议，入库 {len(counted.approved)} 条，采纳率 {counted.percent}%。"]
    if mode == "confirm" and counted.percent >= trial.UP_PERCENT.get(project=project):
        return Advice("auto", True, [*facts, "改了以后不再先发确认卡，提出的仍进待审建议，由你点「入库」。"])
    if mode == "auto" and counted.percent < trial.DOWN_PERCENT.get(project=project):
        return Advice("confirm", False, [*facts, *trial.ignored_lines(counted.ignored), "",
                                         "也可以先从源头改：", *trial.fix_hints(project)])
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
    if project and onboarding.suspended(project, now=now):
        return []
    plans = []
    for item in _CAPABILITIES.values():
        if item.per_project != bool(project):
            continue
        if advice := _advice(item, project, now):
            people = onboarding.leads(project) if project else [user["open_id"] for user in access.admins()]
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
    """trust_* 按钮（main 经 _answer_in_time 在线程里调）。"""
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
