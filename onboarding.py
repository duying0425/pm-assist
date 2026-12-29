"""冷启动 P5b「启动清单与问答建档」：新项目补档案、新用户上手的引擎。

清单项用 ``step(...)`` 声明一次（照 ``settings.define`` / ``project_profile.define`` 的写法），首版清单在
``onboarding_steps.py``；这里只管通用的部分：状态和就绪度、该问什么、回答 / 跳过 / 撤销、阶段、挂起和停滞、
定时推送、卡片、``/onboarding``。命令、卡片、后台、早报（``report_section``）和对话提示（``prompt_section``）
都读 ``overview`` / ``status`` 这一份结果，不各算一遍。

- 清单项完成与否每次由 ``check`` 查数据算，不存库。``onboarding_marks`` 只存人对某项的处理
  （skipped / later / na）和系统记号。项目的：``~enrolled`` 进入启动流程（updated_at 是停滞计时的起点，恢复挂起时
  重记）、``~start:<open_id>`` 已发启动卡、``~daily`` 最近一次发问题的日期、``~stall`` 已发停滞卡张数、``~suspend``
  挂起、``~recheck`` 停过之后待复核、``~help`` 请过管理员处理（asked 待转告 | sent 已转告）。用户的：``~enrolled``、``~welcome``、``~work_root``、``~nudge``、``~weekly``。
- 问题（``assistant_questions``）是缺口的快照：缺口没了，问题随之失效；同一对象同一 key 同时只有一个未答问题。
- 先问什么：必填的（``Step.essential``）没答完之前不问选填的；资料里可能有答案的先不问，这个阶段用不着的不问
  （``register_rule``，规则在 ``onboarding_steps.py``）。
- 什么时候发：项目建好后的第一组卡马上发；之后的每日问题、停滞提醒和周小结只在工作日 ``onboarding_ask_hour`` 点以后
  发。停滞提醒发两次还没推进就自动挂起一段时间，不一直催。阶段是「收尾」的项目不提问、不提醒。
- 走启动流程的项目：项目级设置 ``onboarding_mode`` 为 on 的。新建项目由 ``projects.on_created`` 钩子自动打开，
  已有项目全局默认 off，行为不变。走启动流程的用户：本版之后激活的（``on_user_activated``）。
- 写入边界：模型输出不直接写表。例外只有人对助手所提问题的回答（档案栏目、已有人员的干系人登记、本人别名），
  直接写并可撤销；里程碑和组织结构改动一律进待审建议。

设计见 Claude 文档《pm-assist 冷启动改善方案》「启动清单」「问答建档」「进度慢于预期时」。
"""
from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

import access
import candidates
import db
import projects
import quiet
import settings
import templates
import workspace

log = logging.getLogger(__name__)

GROUP = "项目启动"

MODE = settings.define(
    "onboarding_mode", group=GROUP, label="启动流程", kind="choice", default="off", per_project=True,
    choices=(("off", "不走启动流程"), ("on", "走启动流程")),
    description="走启动流程的项目会收到启动清单、建档问题和停滞提醒。新建的项目自动打开；"
                "已有项目沿用这里的全局值（默认不走，行为不变），可在「项目」页按项目打开。")
READY_PERCENT = settings.define(
    "onboarding_ready_percent", group=GROUP, label="就绪度阈值", kind="int", default=80, minimum=50, maximum=100,
    unit="%",
    description="启动清单达到这个比例算「已就绪」：早报不再显示启动段落，不再主动问缺口（只问档案复核题），"
                "不再发停滞提醒。"
                "默认 80：档案、干系人、工作区、起草与基线、关键日期都完成，其余四项再完成一项。")
CARD_QUESTIONS = settings.define(
    "onboarding_card_questions", group=GROUP, label="首张问答卡题数", kind="int", default=6, minimum=1, maximum=10,
    unit="题", description="项目启动时的第一张建档问答卡（以及 /onboarding ask）一次问几题。")
QUESTIONS_PER_DAY = settings.define(
    "onboarding_questions_per_day", group=GROUP, label="每天最多问几题", kind="int", default=3, minimum=0,
    maximum=10, unit="题", per_project=True,
    description="首张问答卡之后，每个项目每个工作日最多再主动问几题；问过还没答的不重复问，积着一张卡那么多没答时不再加，"
                "必填的没答完不问选填的。0 表示不再主动问，只保留停滞提醒。")
ASK_HOUR = settings.define(
    "onboarding_ask_hour", group=GROUP, label="每天几点起提问", kind="int", default=9, minimum=0, maximum=20, unit="点",
    description="每日问题、停滞提醒和新用户周小结只在工作日（周一至周五）的这个时间以后发，和早报凑在一起。"
                "新项目的第一张卡、资料起草的卡不受限制；免打扰时段照旧不发。")
STALL_DAYS = settings.define(
    "onboarding_stall_days", group=GROUP, label="几个工作日没推进算停滞", kind="int", default=5, minimum=1,
    maximum=30, unit="工作日", per_project=True,
    description="推进指回答启动问题、审建议、改档案、登记干系人、新里程碑或新会议。停滞后发提醒卡，"
                "仍没推进时隔同样天数再发一张，之后自动挂起，不再催。")
AUTO_SUSPEND_DAYS = settings.define(
    "onboarding_auto_suspend_days", group=GROUP, label="没人理时自动挂起几天", kind="int", default=30, minimum=0,
    maximum=180, unit="天", per_project=True,
    description="两张停滞提醒之后仍没有推进，启动清单自动挂起这么多天；有推进就提前恢复。0 表示不自动挂起，也不再提醒。")
EXPIRE_DAYS = settings.define(
    "question_expire_days", group=GROUP, label="问题过期天数", kind="int", default=14, minimum=1, maximum=90,
    unit="天", per_project=True, description="问出去多久没答就作废。缺口还在时会重新生成一道，不补问积压的旧题。")
REVIEW_DAYS = settings.define(
    "profile_review_days", group=GROUP, label="档案复核周期", kind="int", default=90, minimum=30, maximum=365,
    unit="天", description="档案必填栏目多久没更新就问一次「还对吗」。")
CORE_ROLES = settings.define(
    "onboarding_core_roles", group=GROUP, label="必须登记的干系人角色", kind="lines",
    default=("客户接口人", "技术负责人"), per_project=True,
    description="每行一个角色，每个角色至少登记一人，「关键干系人」才算完成。只认「项目角色选项」里有的角色。"
                "选了项目类型的项目按模板设自己的一份，可在项目页改。")
SUMMARY_WEEKS = settings.define(
    "onboarding_summary_weeks", group=GROUP, label="新用户周小结", kind="int", default=4, minimum=0, maximum=12,
    unit="周", description="新用户激活后最多发几周的小结；那一周没有活动、就绪度也没变化时不发。0 表示不发。")

OPEN = ("pending", "asked")
REST_DAYS = 7        # 跳过的题、答案还在等确认的题，几天内不再问；/onboarding later 的默认天数
STALL_CARDS = 2      # 停滞提醒最多发几张
HELP_DAYS = 3        # 请管理员处理后，几天内不重复转告
NUDGE_WORKDAYS = 2   # 激活几个工作日还没用过时提示一次
QUIET_REPORT_DAYS = 30   # 启动满这么多天后，早报里只在周一显示
EASE = {"choice": 1.0, "short": 0.7, "open": 0.4}   # 好答的先问
DRAFT_BONUS = 1.2
_STAMP = "%Y-%m-%d %H:%M:%S"
_LOCK = threading.Lock()   # 回答、跳过、撤销逐个处理：重复点击只生效一次（单进程部署）

NOTIFY: Callable[[str, dict], Awaitable[None]] | None = None   # main 注入：私聊发卡 (open_id, card)


# ── 时间：库里是 UTC 文本，「今天」「工作日」按北京时间 ──────────────

def _now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime(_STAMP)


def _parse(stamp: str) -> datetime:
    return datetime.strptime(stamp[:19], _STAMP).replace(tzinfo=timezone.utc)


def _day(moment: datetime) -> date:
    return moment.astimezone(db.SHANGHAI).date()


def workdays_between(start: date, end: date) -> int:
    """start（不含）到 end（含）之间的周一至周五天数；不排除节假日。"""
    return sum((start + timedelta(days=n)).weekday() < 5 for n in range(1, (end - start).days + 1))


def _working(now: datetime) -> bool:
    """现在能不能主动打扰：工作日（不认节假日）、过了提问时间。"""
    local = now.astimezone(db.SHANGHAI)
    return local.weekday() < 5 and local.hour >= ASK_HOUR.get()


# ── 时段：挂起、降级启动这类「从什么时候到什么时候」存在一条标记的 note 里，「开始/结束」（UTC）用分号隔开，
#    最后一段没有结束就是还在进行。试用期按它们扣掉不该算的时间和样本。──────────

PAUSED = "~paused"      # 项目挂起过的时段（~suspend 只管现在是不是挂起，恢复就删）
Span = tuple[datetime, datetime | None]


def spans(project: str, step_key: str) -> list[Span]:
    mark = db.get_onboarding_mark("project", project, step_key)
    parts = [part.partition("/") for part in (mark["note"] if mark else "").split(";") if part]
    return [(_parse(start), _parse(end) if end else None) for start, _, end in parts]


def open_span(project: str, step_key: str, now: datetime, actor: str = "") -> None:
    """记下一段开始（标记 state=on）；上一段还没结束时不重复记。"""
    known = spans(project, step_key)
    if not known or known[-1][1]:
        mark = db.get_onboarding_mark("project", project, step_key)
        db.set_onboarding_mark("project", project, step_key, actor=actor, at=_stamp(now),
                               note=(f"{mark['note']};" if mark else "") + f"{_stamp(now)}/")


def close_span(project: str, step_key: str, now: datetime) -> None:
    """记下这一段结束（标记 state=ended）；没有进行中的时什么也不做。"""
    known = spans(project, step_key)
    if known and not known[-1][1]:
        mark = db.get_onboarding_mark("project", project, step_key)
        db.set_onboarding_mark("project", project, step_key, "ended", actor=mark["actor"], at=_stamp(now),
                               note=mark["note"] + _stamp(now))


def within(moment: datetime, periods: Sequence[Span]) -> bool:
    return any(start <= moment and (end is None or moment < end) for start, end in periods)


def time_outside(start: datetime, end: datetime, periods: Sequence[Span]) -> timedelta:
    """start 到 end 之间不落在这些时段里的时间；时段重叠的只扣一次。"""
    left, at = timedelta(), start
    for begun, over in sorted(periods, key=lambda span: span[0]):
        if begun >= end:
            break
        left += max(begun - at, timedelta())
        at = max(at, min(over or end, end))
    return left + max(end - at, timedelta())


# ── 清单项声明 ──────────────────────────────────────────────

@dataclass(frozen=True)
class Status:
    done: bool
    detail: str = ""          # 给人看的一句：已填 / 还缺客户接口人 / 已绑定，未开启模型读取


@dataclass(frozen=True)
class Ask:
    key: str                  # 问题键；同一对象同一 key 同时只有一个未答问题
    text: str
    kind: str                 # choice（只能选）| short | open
    options: tuple[str, ...] = ()   # choice 题的选项；short / open 题的现成答案（这时必须同时有 na_option）
    reason: str = ""
    na_option: str = ""       # short / open 题的「不适用」按钮（如「没有固定例会」）：点它 = 本项标为不适用
    draft: bool = False       # 已有草稿可选（P5c 起草档案后），排序加分

    def __post_init__(self):
        if self.kind != "choice" and self.options and not self.na_option:
            raise ValueError(f"question {self.key}: quick answers need an na_option")   # 存的最后一个选项就是「不适用」


@dataclass(frozen=True)
class Answer:
    text: str                 # 给人看的结果，如「项目档案：当前阶段 = 开发」
    undo: dict | None = None  # {"type": 撤销类型, …}，类型用 undo_handler 登记；None = 不能撤销
    pending: bool = False     # 答案还没落到数据上（进了待审建议、等私聊补充）：缺口还在，但先不再问


@dataclass(frozen=True)
class Step:
    key: str
    subject: str                                   # project | user
    label: str
    weight: int                                    # 就绪度权重；0 = 只问，不计入就绪度，也不在清单里列出
    check: Callable[[str], Status]                 # 项目名或 open_id → 是否完成（只读）
    hint: Callable[[str], str]                     # 下一步怎么做，一句话
    questions: Callable[[str], list[Ask]] | None = None     # 现在还缺的问题
    answer: Callable[[str, str, str, str, str], Answer] | None = None
    """(项目名或 open_id, 问题键, 回答, 回答人, 来源编号) → Answer；答案不能用时抛 ValueError，问题保持未答。"""
    after: tuple[str, ...] = ()                    # 依赖的清单项没完成时先不问、不列进「下一步」
    templates: tuple[str, ...] = ()                # 只对这些模板的项目生效；空 = 全部
    roles: tuple[str, ...] = ()                    # 用户清单项只对这些角色生效；空 = 全部
    ask_weight: float = 0                          # 问题排序用的权重，默认同 weight
    review: bool = False                           # 复核已有内容的项：项目已就绪后只主动问这一类
    essential: bool = False                        # 必填：没答完之前不问别的，起草完和建档结果卡上会列出来
    admin: Callable[[str], list[str]] | None = None    # 只有管理员能做的项：还要发哪些命令（给管理员看）
    when: Callable[[str], bool] | None = None      # 只在此条件成立时才列这一项（如「接手过已有项目」）；None = 总是


_STEPS: dict[str, Step] = {}
_UNDO: dict[str, Callable[[str, dict, str], None]] = {}
_STAGES: list[tuple[str, Callable[[str, dict], bool], Callable[[str, datetime], str] | None]] = []


def step(key: str, *, subject: str, label: str, weight: int, check, hint, questions=None, answer=None,
         after=(), templates=(), roles=(), ask_weight: float = 0, review: bool = False, when=None,
         essential: bool = False, admin=None) -> Step:
    """登记一个清单项；声明有误或同键不同义在导入时报错。"""
    if subject not in ("project", "user") or weight < 0:
        raise ValueError(f"onboarding step {key}: bad subject or weight")
    if bool(questions) != bool(answer):
        raise ValueError(f"onboarding step {key}: questions and answer go together")
    item = Step(key, subject, label, weight, check, hint, questions, answer, tuple(after), tuple(templates),
                tuple(roles), ask_weight or weight, review=review, essential=essential, admin=admin, when=when)
    existing = _STEPS.get(key)
    if existing and (existing.subject, existing.label) != (subject, label):
        raise ValueError(f"onboarding step {key} is already declared differently")
    _STEPS[key] = item
    return item


def undo_handler(kind: str):
    """登记一种撤销：fn(项目名或 open_id, 回答里存的 undo, 操作人)；数据已被别人改过时抛 ValueError。"""
    def register(fn):
        _UNDO[kind] = fn
        return fn
    return register


def stage_def(name: str, done: Callable[[str, dict], bool],
              detail: Callable[[str, datetime], str] | None = None) -> None:
    """登记一个启动阶段，按登记顺序判断；done(项目名, {清单项键: status 行})，
    detail(项目名, 现在) 给出处在这一阶段时的一句进展（如「已审 12/20 条」）。"""
    _STAGES.append((name, done, detail))


Rule = Callable[[str, datetime], Callable[[Step, Ask], str]]
_RULES: list[Rule] = []


def register_rule(rule: Rule) -> Rule:
    """登记一条「这道题现在问不问」的规则：rule(项目名, 现在) 返回判断 (清单项, 问题) → 空串 照常问；"later" 先不问，
    但题还有效、答了照收（如资料里可能有答案）；"never" 现在用不着问，旧题作废。可当装饰器用。"""
    _RULES.append(rule)
    return rule


def steps(kind: str, subject: str) -> list[Step]:
    """对该对象生效的清单项，按声明顺序。"""
    if kind == "user":
        role = (db.get_user(subject) or {}).get("role")
        return [item for item in _STEPS.values()
                if item.subject == "user" and (not item.roles or role in item.roles)
                and (not item.when or item.when(subject))]
    template = getattr(templates.of(subject), "name", "")
    return [item for item in _STEPS.values()
            if item.subject == "project" and (not item.templates or template in item.templates)
            and (not item.when or item.when(subject))]


# ── 状态、就绪度 ─────────────────────────────────────────────

def status(kind: str, subject: str, *, now: datetime | None = None) -> list[dict]:
    """每个生效清单项一行。state：done 已完成 | na 不适用 | skipped 已跳过 | later 稍后（未到期）| open。"""
    now = _now(now)
    marks = {row["step"]: row for row in db.list_onboarding_marks(kind, subject)}
    rows = []
    for item in steps(kind, subject):
        checked, mark = item.check(subject), marks.get(item.key)
        state, until = "open", ""
        if checked.done:
            state = "done"
        elif mark and mark["state"] != "later":
            state = mark["state"]
        elif mark and _parse(mark["until"]) > now:
            state, until = "later", _day(_parse(mark["until"])).isoformat()
        rows.append({"key": item.key, "label": item.label, "weight": item.weight, "state": state,
                     "settled": state in ("done", "na", "skipped"), "marked": mark is not None,
                     "detail": checked.detail, "hint": "" if checked.done else item.hint(subject), "until": until})
    return rows


def readiness(kind: str, subject: str, *, rows: list[dict] | None = None) -> int:
    """完成、不适用或跳过的项的权重占比，0–100；没有计分项时为 100。"""
    rows = status(kind, subject) if rows is None else rows
    total = sum(row["weight"] for row in rows)
    return round(sum(row["weight"] for row in rows if row["settled"]) * 100 / total) if total else 100


def gaps(rows: list[dict]) -> list[dict]:
    """计分且还没处理的清单项（含「稍后」的），按清单顺序。"""
    return [row for row in rows if row["weight"] and not row["settled"]]


# ── 项目的启动情况 ───────────────────────────────────────────

_HOLDS: list[Callable[[str], bool]] = []


def register_hold(check: Callable[[str], bool]) -> Callable[[str], bool]:
    """登记一种「整个停下来」的情况：成立时当作没走启动流程，不发卡、不提问，数据都留着。"""
    _HOLDS.append(check)
    return check


def held(project: str) -> bool:
    return any(check(project) for check in _HOLDS)


def enrolled(project: str | None) -> bool:
    record = db.get_project_by_name(project) if project and not access.is_unbound(project) else None
    return bool(record and record["active"] and MODE.get(project=project) == "on" and not held(project))


def last_progress(project: str) -> datetime | None:
    """最近一次推进；还没有推进时从进入启动流程算起，挂起过的从恢复算起。"""
    mark = db.get_onboarding_mark("project", project, "~enrolled")
    stamps = [stamp for stamp in (db.last_onboarding_progress(project), mark and mark["updated_at"]) if stamp]
    return _parse(max(stamps)) if stamps else None


def suspended(project: str, *, now: datetime | None = None) -> str | None:
    """挂起中返回截止日（北京时间）。到期，或挂起之后又有推进，都算结束。"""
    mark = db.get_onboarding_mark("project", project, "~suspend")
    if not mark or _parse(mark["until"]) <= _now(now):
        return None
    moved = db.last_onboarding_progress(project)
    return None if moved and moved > mark["updated_at"] else _day(_parse(mark["until"])).isoformat()


def overview(project: str, *, now: datetime | None = None) -> dict:
    """一个项目的启动情况，一次算齐：清单、就绪度、阶段、挂起、停滞。各处展示都用它。"""
    now = _now(now)
    rows = status("project", project, now=now)
    percent = readiness("project", project, rows=rows)
    until, last = suspended(project, now=now), last_progress(project)
    ready = percent >= READY_PERCENT.get()
    by_key = {row["key"]: row for row in rows}
    unfinished, detail = next(((name, detail) for name, done, detail in _STAGES if not done(project, by_key)),
                              (None, None))
    phase = templates.phase_of(project)
    idle = workdays_between(_day(last), _day(now)) if last else 0
    stalled = (enrolled(project) and not until and not ready and not phase.closed
               and idle >= STALL_DAYS.get(project=project))
    paused = "挂起" if until else phase.name if phase.closed else ""
    return {"project": project, "enrolled": enrolled(project), "steps": rows, "readiness": percent, "ready": ready,
            "stage": paused or unfinished or ("已转正" if ready else "补全中"), "closed": phase.closed,
            "stage_detail": detail(project, now) if detail and not paused else "", "suspended_until": until,
            "last_progress": _day(last).isoformat() if last else "", "idle_workdays": idle, "stalled": stalled}


def suspend(project: str, until: date, actor: str, *, now: datetime | None = None) -> str:
    now = _now(now)
    if until < _day(now):
        raise ValueError("挂起的截止日期已经过了。")
    end = datetime.combine(until, time.max, tzinfo=db.SHANGHAI)
    db.set_onboarding_mark("project", project, "~suspend", until=_stamp(end), actor=actor, at=_stamp(now))
    open_span(project, PAUSED, now, actor)
    return f"「{project}」的启动清单已挂起到 {until.isoformat()}，期间不发问题和提醒；有推进或到期时自动恢复。"


def resume(project: str, *, now: datetime | None = None) -> str:
    """结束挂起（人工、到期或又有推进）：停滞从现在重新计时。"""
    now, paused = _now(now), db.get_onboarding_mark("project", project, "~suspend")
    if not paused:
        return f"「{project}」没有挂起。"
    db.delete_onboarding_mark("project", project, "~suspend")
    close_span(project, PAUSED, min(now, _parse(paused["until"])))
    begun = db.get_onboarding_mark("project", project, "~enrolled") or {"actor": ""}
    db.set_onboarding_mark("project", project, "~enrolled", actor=begun["actor"], at=_stamp(now))
    _moving_again(project, now)
    return f"「{project}」的启动清单已恢复。"


def _moving_again(project: str, now: datetime) -> None:
    """停过一段（挂起或停滞）又动起来：停滞卡重新计次；档案里已有内容的，出一道「有没有变化」的复核题。"""
    db.delete_onboarding_mark("project", project, "~stall")
    if db.get_profile(project):
        db.set_onboarding_mark("project", project, "~recheck", at=_stamp(now))


def find_step(ref: str, kind: str = "project") -> Step:
    """按键或名称找清单项。"""
    found = next((item for item in _STEPS.values() if item.subject == kind and ref in (item.key, item.label)), None)
    if not found:
        raise ValueError(f"没有清单项「{ref}」。可用："
                         + "、".join(item.label for item in _STEPS.values() if item.subject == kind and item.weight))
    return found


MARKS = {"skipped": "已跳过", "later": "稍后再说", "na": "不适用"}


def mark(project: str, ref: str, state: str, actor: str, *, days: int = REST_DAYS) -> str:
    """人工处理一个项目清单项：skipped / later / na，或 clear 撤销标记。命令和后台共用。"""
    item = find_step(ref)
    if state == "clear":
        done = db.delete_onboarding_mark("project", project, item.key)
        return f"已撤销「{item.label}」的标记。" if done else f"「{item.label}」没有标记。"
    if state not in MARKS:
        raise ValueError("标记只能是 " + "、".join((*MARKS, "clear")) + "。")
    if state != "later":
        db.set_onboarding_mark("project", project, item.key, state, actor=actor)
        return f"「{item.label}」已标为{MARKS[state]}。"
    if not 1 <= days <= 365:
        raise ValueError("天数应在 1 到 365 之间。")
    db.set_onboarding_mark("project", project, item.key, state, actor=actor,
                           until=_stamp(_now() + timedelta(days=days)))
    return f"「{item.label}」{days} 天内不再问。"


# ── 问题 ──────────────────────────────────────────────────

def _asks(kind: str, subject: str, now: datetime) -> list[tuple[Step, Ask, bool]]:
    """还有效的题，好答、重要的在前；第三项是现在问不问，规则说「先不问」的为 False（已经问出去的答了照收）。

    不含已处理的清单项、依赖没完成的、最近跳过或答案还在等确认的。"""
    rows = {row["key"]: row for row in status(kind, subject, now=now)}
    resting = {row["key"] for row in db.list_questions(kind, subject, statuses=("skipped", "answered"),
                                                       since=_stamp(now - timedelta(days=REST_DAYS)))
               if row["status"] == "skipped" or (row["answer"] or {}).get("pending")}
    rules = [rule(subject, now) for rule in _RULES] if kind == "project" else []
    found = []
    for item in steps(kind, subject):
        if not item.questions or rows[item.key]["state"] != "open" or not all(
                rows[dep]["settled"] for dep in item.after if dep in rows):
            continue
        for ask in item.questions(subject):
            verdicts = {judge(item, ask) for judge in rules}
            if ask.key not in resting and "never" not in verdicts:
                found.append((item, ask, "later" not in verdicts))
    return sorted(found, key=lambda row: -row[0].ask_weight * EASE[row[1].kind] * (DRAFT_BONUS if row[1].draft else 1))


def _live(kind: str, subject: str, now: datetime) -> set[str]:
    """还有效的题的键。"""
    return {ask.key for _, ask, _ in _asks(kind, subject, now)}


def essential_open(project: str, now: datetime | None = None) -> list[str]:
    """必填的题还有哪些没答（问题键），问没问过都算；先不问的、跳过的不算。"""
    return [ask.key for item, ask, due in _asks("project", project, _now(now)) if due and item.essential]


def essential_gaps(project: str) -> list[str]:
    """必填的还缺哪些（给人看）；标了跳过、不适用、稍后的不算。"""
    return [row["detail"].removeprefix("还缺") or row["label"] for row in status("project", project)
            if row["state"] == "open" and _STEPS[row["key"]].essential]


def _expire(kind: str, subject: str, now: datetime) -> None:
    days = EXPIRE_DAYS.get(project=subject if kind == "project" else None)
    db.expire_questions(kind, subject, _stamp(now - timedelta(days=days)))


def questions_for(kind: str, subject: str, limit: int, *, now: datetime | None = None, unasked: bool = False,
                  only: Sequence[str] = (), ahead: bool = False) -> list[dict]:
    """取最该问的 limit 道题（没有未答问题的缺口就建一道），选择题排前。unasked 只取还没问过的；
    only 只取这几类清单项的题：essential 必填的，review 复核已有内容的；ahead 连「先不问」的也取（资料读完了，
    把里面没有的列给人填）。

    顺带清理：问了太久没答的过期；缺口已经补上或标记掉的，未答的旧题作废。"""
    now = _now(now)
    _expire(kind, subject, now)
    asks, waiting = _asks(kind, subject, now), {}
    live = {ask.key for _, ask, _ in asks}
    for row in db.list_questions(kind, subject, statuses=OPEN):
        if row["key"] in live:
            waiting[row["key"]] = row
        else:
            db.update_question(row["id"], only_if=OPEN, status="expired")
    chosen = []
    for item, ask, due in asks:
        if len(chosen) >= limit:
            break
        row = waiting.get(ask.key)
        if not (due or ahead) or (only and not any(getattr(item, flag) for flag in only)) or (row and unasked and row["status"] == "asked"):
            continue
        options = [*ask.options, *filter(None, (ask.na_option,))]
        if row and row["status"] == "pending" and (row["text"], row["options"]) != (ask.text, options):
            db.update_question(row["id"], only_if=OPEN, status="expired")     # 还没问出去，问法变了就换新的
            row = None
        chosen.append(row or db.add_question(kind, subject, item.key, ask.key, ask.text, kind=ask.kind, options=options,
                                             reason=ask.reason))
    return sorted(chosen, key=lambda row: row["kind"] != "choice")


def _which(project: str, ready: bool, now: datetime) -> tuple[str, ...]:
    """现在问哪几类清单项的题：基本齐了只复核，必填的没答完先问必填，之后都可以问（空）。"""
    return ("review",) if ready else ("review", "essential") if essential_open(project, now) else ()


def worth_asking(project: str, limit: int, *, now: datetime | None = None) -> list[dict]:
    """定时消息（briefing.py）里可以问的建档问题，最该问的在前，问过没答的也在里面。挂起、已结束的项目不问。"""
    now = _now(now)
    view = overview(project, now=now)
    if limit <= 0 or held(project) or view["suspended_until"] or view["closed"]:
        return []
    return questions_for("project", project, limit, now=now, only=_which(project, view["ready"], now))


def open_questions(user: dict) -> list[dict]:
    """本人现在可答的问题：关于本人的，和本人负责、正在启动或用无感支持的项目的。缺口已补上的不算。只读。"""
    if not access.is_active_user(user):
        return []
    subjects = [("user", user["open_id"])] + [
        ("project", name) for name in access.projects_of(user)
        if access.can_manage_project(user, name) and (enrolled(name) or quiet.enabled(name))]
    found = []
    for kind, subject in subjects:
        if rows := db.list_questions(kind, subject, statuses=OPEN):
            live = _live(kind, subject, _now())
            found += [row for row in reversed(rows) if row["key"] in live]
    return found


def _mark_asked(rows: Sequence[dict], now: datetime | None = None) -> None:
    for row in rows:
        db.update_question(row["id"], only_if=("pending",), status="asked", asked_at=_stamp(_now(now)))


class _Refused(Exception):
    """不能处理的回答 / 跳过 / 撤销，消息给人看。"""


def _question(question_id, actor: str, allowed: tuple[str, ...]) -> dict:
    """取出一道题并检查操作人和状态。"""
    question = db.get_question(question_id) if isinstance(question_id, int) else None
    if not question:
        raise _Refused("没有这道题。")
    user = db.get_user(actor) if actor else None
    if question["subject_kind"] == "user" and actor != question["subject"]:
        raise _Refused("这道题只能本人回答。")
    if question["subject_kind"] == "project" and not access.can_manage_project(user, question["subject"]):
        raise _Refused(f"只有「{question['subject']}」的 PM 和管理员可以操作。")
    if question["status"] not in allowed:
        raise _Refused({"answered": "这道题已经答过了。", "skipped": "这道题已经跳过了。",
                        "expired": "这道题已经不用答了。"}.get(question["status"], "这道题还没有回答。"))
    return question


def answer(question_id, value: str, actor: str) -> dict:
    """回答一道题（卡片按钮或对话工具 answer_question）：交给提出它的清单项写入。

    返回 {"ok", "text", "undo": 能否撤销, "pending"}；不能用的答案 ok=False、原因在 text，问题保持未答。"""
    try:
        with _LOCK:
            question = _question(question_id, actor, OPEN)
            kind, subject, value = question["subject_kind"], question["subject"], str(value or "").strip()
            item = _STEPS.get(question["step"])
            if not item or not item.answer:
                raise _Refused("这道题已经不用答了。")
            if question["kind"] == "choice" and value not in question["options"]:
                raise _Refused("请从选项里选：" + "、".join(question["options"]))
            if question["kind"] != "choice" and value in question["options"][-1:]:
                db.set_onboarding_mark(kind, subject, item.key, "na", actor=actor)
                result = Answer(f"{item.label}：{value}", {"type": "mark", "step": item.key})
            else:
                result = item.answer(subject, question["key"], value, actor, f"Q{question['id']}")
                db.delete_onboarding_mark(kind, subject, item.key)   # 有了真实回答，之前的「稍后」「不适用」作废
            db.update_question(question["id"], only_if=OPEN, status="answered", answered_at=_stamp(_now()),
                               answered_by=actor, answer={"value": value, "text": result.text, "undo": result.undo,
                                                          "pending": result.pending})
    except (_Refused, ValueError) as exc:
        return {"ok": False, "text": str(exc), "undo": False, "pending": False}
    return {"ok": True, "text": result.text, "undo": bool(result.undo), "pending": result.pending}


def form_row(row: dict, *, detail: bool = True, typed: str = "", problem: str = "") -> dict:
    """表单里的一道题（问答卡、档案草稿卡、接入卡共用），提交后用 submit 读回。

    选择题是下拉框 q<题号>；要打字的是输入框 q<题号>，有现成答案的另加下拉框 o<题号>。typed / problem：
    上次填了但用不了的内容和原因，放回去让人接着改。"""
    import feishu

    name, safe, grey = f"q{row['id']}", feishu.safe_text, "\n<font color='grey'>{}</font>"
    text = f"**Q{row['id']}** {safe(row['text'])}" + (grey.format(safe(row["reason"], 150))
                                                     if row["reason"] and detail else "")
    if problem:
        text += f"\n<font color='red'>{safe(problem, 200)}</font>"
    if row["kind"] == "choice":
        return {"text": text, "select": {"name": name, "value": typed if typed in row["options"] else feishu.FORM_NONE,
                                         "options": [(feishu.FORM_NONE, "先不答"), *((o, o) for o in row["options"])]}}
    ready = {"select": {"name": f"o{row['id']}", "value": feishu.FORM_NONE, "options": [
        (feishu.FORM_NONE, "在下面写，或先不答"), *((o, o) for o in row["options"])]}} if row["options"] else {}
    return {"text": text, **ready, "input": {"name": name, "value": typed, "lines": 1 if row["kind"] == "short" else 3,
                                             "max": feishu.FORM_INPUT_CHARS, "placeholder": "可以留空"}}


def filled(row: dict, form: dict) -> str:
    """表单里这道题填了什么；没填返回空串。打了字的以打的字为准。"""
    import feishu

    values = (str(form.get(f"{prefix}{row['id']}") or "").strip() for prefix in ("q", "o"))
    return next((value for value in values if value and value != feishu.FORM_NONE), "")


def submit(rows: Sequence[dict], form: dict, actor: str, *, together: bool = False) -> tuple[list[dict], dict[int, str]]:
    """把填了的题逐题交给各自的清单项写入，没填的不动。返回 (记下的结果, {题号: 没记下的原因})。

    together：要么都写要么都不写。有一题用不了就把前面写的撤回并抛 ValueError，整张卡改好再交。"""
    done, problems = [], {}
    for row in rows:
        if not (value := filled(row, form)):
            continue
        result = answer(row["id"], value, actor)
        if result["ok"]:
            done.append({**result, "q": row["id"]})
            continue
        if together:
            for item in reversed(done):
                if item["undo"]:
                    undo(item["q"], actor)
            raise ValueError(f"「{row['text'][:20]}」{result['text']}")
        problems[row["id"]] = result["text"]
    return done, problems


def skip(question_id, actor: str) -> dict:
    try:
        with _LOCK:
            question = _question(question_id, actor, OPEN)
            db.update_question(question["id"], only_if=OPEN, status="skipped", answered_at=_stamp(_now()),
                               answered_by=actor)
    except _Refused as exc:
        return {"ok": False, "text": str(exc)}
    return {"ok": True, "text": f"已跳过，{REST_DAYS} 天内不再问这一题。"}


def undo(question_id, actor: str) -> dict:
    """撤销一次回答，问题回到未答；写入之后又被改过的不撤。"""
    try:
        with _LOCK:
            question = _question(question_id, actor, ("answered",))
            info = (question["answer"] or {}).get("undo")
            if not info:
                raise _Refused("这个回答不能撤销；进了待审建议的，在待审建议卡上忽略即可。")
            _UNDO[info["type"]](question["subject"], info, actor)
            db.update_question(question["id"], only_if=("answered",), status="asked", answered_at=None,
                               answered_by="", answer=None)
    except (_Refused, ValueError) as exc:
        return {"ok": False, "text": str(exc)}
    return {"ok": True, "text": "已撤销，可以重新回答。"}


@undo_handler("mark")
def _undo_mark(subject: str, info: dict, actor: str) -> None:
    kind = _STEPS[info["step"]].subject
    current = db.get_onboarding_mark(kind, subject, info["step"])
    if not current or current["state"] != "na":
        raise ValueError("这一项的标记已被改过。")
    db.delete_onboarding_mark(kind, subject, info["step"])


# ── 钩子 ──────────────────────────────────────────────────

@projects.on_created
def on_project_created(record: dict) -> None:
    """新建的项目进入启动流程；卡片由下一次 push 发，不拖慢建项目。"""
    creator = record.get("created_by") or ""
    settings.update(MODE.key, "on", creator, project=record["name"])
    db.set_onboarding_mark("project", record["name"], "~enrolled", actor=creator)


_ACTIVATED: list[Callable[[str], None]] = []


def on_activated(hook: Callable[[str], None]) -> Callable[[str], None]:
    """登记「新用户已激活」钩子，参数是 open_id；角色和项目这时已经写好。可当装饰器用。"""
    _ACTIVATED.append(hook)
    return hook


def on_user_activated(open_id: str) -> None:
    """新用户激活；重复激活不重来。"""
    if db.get_onboarding_mark("user", open_id, "~enrolled"):
        return
    db.set_onboarding_mark("user", open_id, "~enrolled")
    for hook in _ACTIVATED:
        try:
            hook(open_id)
        except Exception:
            log.exception("user activated hook failed open_id=%s hook=%s", open_id, hook.__name__)


# ── 定时推送 ────────────────────────────────────────────────

@dataclass(frozen=True)
class Delivery:
    kind: str                    # 统计用：start | questions | stall | welcome | work_root | nudge | weekly | …
    recipients: list[str]
    card: dict
    record: Callable[[], None]   # 发完记一笔。个别人发送失败只记日志、不重发，缺的可用 /onboarding 再看


Planner = Callable[[str, datetime], list[Delivery]]
_PLANNERS: list[tuple[Callable[[], list[str]], Planner]] = []


def register_planner(subjects: Callable[[], list[str]], plan: Planner) -> None:
    """登记一类定时卡片：每次推送对 subjects() 里的每个对象调 plan(对象, 现在)，发出它返回的卡。按登记顺序发。"""
    _PLANNERS.append((subjects, plan))


async def push(now: datetime | None = None) -> dict[str, int]:
    """main 每 2 分钟调一次：先在线程里算出该发什么，再逐张发。免打扰时段只处理挂起到期。"""
    now = _now(now)
    sent: dict[str, int] = {}
    await asyncio.to_thread(_end_suspensions, now)
    if NOTIFY is None or await asyncio.to_thread(candidates.quiet_now, now):
        return sent
    for plan, subject in await asyncio.to_thread(_targets):
        try:
            for item in await asyncio.to_thread(plan, subject, now):
                for open_id in item.recipients:
                    try:
                        await NOTIFY(open_id, item.card)
                        sent[item.kind] = sent.get(item.kind, 0) + 1
                    except Exception:
                        log.exception("onboarding card failed kind=%s recipient=%s", item.kind, open_id)
                await asyncio.to_thread(item.record)
        except Exception:
            log.exception("onboarding push failed subject=%s", subject)
    if sent:
        log.info("onboarding pushed %s", sent)
    return sent


def _end_suspensions(now: datetime) -> None:
    for row in db.list_onboarding_marks("project", step="~suspend"):
        if not suspended(row["subject"], now=now):
            resume(row["subject"], now=now)


def _targets() -> list[tuple[Planner, str]]:
    return [(plan, subject) for subjects, plan in _PLANNERS for subject in subjects()]


def started() -> list[str]:
    """正在走启动流程的项目。"""
    return [row["name"] for row in db.list_projects(active_only=True) if enrolled(row["name"])]


def _newcomers() -> list[str]:
    return [row["subject"] for row in db.list_onboarding_marks("user", step="~enrolled")
            if access.is_active_user(db.get_user(row["subject"]))]


def leads(project: str) -> list[str]:
    """启动相关的卡发给谁：项目的 PM 和加入了项目的管理员；一个都没有时给建项目的管理员。"""
    begun = db.get_onboarding_mark("project", project, "~enrolled") or {"actor": ""}
    creator = db.get_user(begun["actor"]) if begun["actor"] else None
    return [user["open_id"] for user in access.project_reviewers(project)
            or ([creator] if access.is_active_admin(creator) else [])]


def _plan_project(project: str, now: datetime) -> list[Delivery]:
    """启动卡、首张问答卡、每日问题、停滞卡。收件人是项目的 PM 和管理员，没有时发给建项目的管理员。

    用无感支持的项目不发这些卡：建档问题由定时消息挑着问（worth_asking）。"""
    if quiet.enabled(project):
        return []
    marks = {row["step"]: row for row in db.list_onboarding_marks("project", project)}
    if "~enrolled" not in marks:   # 在后台手动打开的已有项目：从现在起算，不按以前的推进判停滞
        db.set_onboarding_mark("project", project, "~enrolled", at=_stamp(now))
    moved = db.last_onboarding_progress(project)
    if "~stall" in marks and moved and moved > marks["~stall"]["updated_at"]:
        _moving_again(project, now)
        del marks["~stall"]
    _expire("project", project, now)
    view = overview(project, now=now)
    recipients = leads(project)
    if view["suspended_until"] or view["closed"] or not recipients:
        return []

    def note(step_key: str, **values) -> None:
        db.set_onboarding_mark("project", project, step_key, at=_stamp(now), **values)

    def ask(rows: list[dict], to: list[str]) -> Delivery:
        return Delivery("questions", to, question_card(rows), lambda: (
            _mark_asked(rows, now), note("~daily", note=_day(now).isoformat())))

    plan = []
    started = "~daily" in marks                     # 首张问答卡发过了
    asked_today = started and marks["~daily"]["note"] == _day(now).isoformat()
    only = _which(project, view["ready"], now)
    newcomers = [open_id for open_id in recipients if f"~start:{open_id}" not in marks]
    if newcomers and view["stage"] == _STAGES[0][0]:   # 后加入的 PM 只在还处于第一阶段时补发
        plan.append(Delivery("start", newcomers, start_card(view),
                             lambda: [note(f"~start:{open_id}") for open_id in newcomers]))
        if started and (rows := questions_for("project", project, CARD_QUESTIONS.get(), now=now, only=only)):
            plan.append(ask(rows, newcomers))
            asked_today = True
    if view["stalled"]:
        sent, waited = 0, STALL_DAYS.get(project=project)
        if last := marks.get("~stall"):
            sent, waited = last["count"], workdays_between(_day(_parse(last["updated_at"])), _day(now))
        if waited >= STALL_DAYS.get(project=project):      # 上一张之后又等了这么多个工作日
            if sent < STALL_CARDS and _working(now):
                plan.append(Delivery("stall", recipients, stall_card(view, last=sent + 1 == STALL_CARDS),
                                     lambda: note("~stall", count=sent + 1)))
            elif sent >= STALL_CARDS and (days := AUTO_SUSPEND_DAYS.get(project=project)):
                suspend(project, _day(now) + timedelta(days=days), "", now=now)
                log.info("onboarding suspended, nobody answered project=%s days=%s", project, days)
    elif not started:
        if rows := questions_for("project", project, CARD_QUESTIONS.get(), now=now, only=only):
            plan.append(ask(rows, recipients))
    elif not asked_today and _working(now):
        midnight, live = datetime.combine(_day(now), time.min, tzinfo=db.SHANGHAI), _live("project", project, now)
        unanswered = sum(row["key"] in live for row in db.list_questions("project", project, statuses=("asked",)))
        left = min(QUESTIONS_PER_DAY.get(project=project) - db.count_questions_asked("project", project, _stamp(midnight)),
                   CARD_QUESTIONS.get() - unanswered)      # 积着一张卡那么多没答的，先不加新的
        if left > 0 and (rows := questions_for("project", project, left, now=now, unasked=True, only=only)):
            plan.append(ask(rows, recipients))
    return plan


# ── 请管理员处理：PM 自己做不了的清单项（如绑定工作区） ─────────────────────

def admin_gaps(project: str) -> list[dict]:
    """卡在管理员那里的清单项。"""
    return [row for row in gaps(status("project", project)) if row["state"] == "open" and _STEPS[row["key"]].admin]


def ask_admin(project: str, actor: str, *, now: datetime | None = None) -> str:
    """记下要转告管理员，下一次 push 发出去；返回给点按钮的人看的一句。"""
    now, stuck = _now(now), admin_gaps(project)
    if not stuck:
        return "现在没有要管理员处理的了。"
    if access.is_active_admin(db.get_user(actor)):
        return "你就是管理员，" + "；".join(row["hint"].removeprefix("请管理员") for row in stuck)
    asked = db.get_onboarding_mark("project", project, "~help")
    if asked and now - _parse(asked["updated_at"]) < timedelta(days=HELP_DAYS):
        return f"{_day(_parse(asked['updated_at'])).isoformat()} 已经转告过管理员，还在等处理。"
    db.set_onboarding_mark("project", project, "~help", "asked", actor=actor, at=_stamp(now))
    return "好，我去告诉管理员。接好以后我会接着往下做，有要你确认的再发卡给你。"


def _help_wanted() -> list[str]:
    return [row["subject"] for row in db.list_onboarding_marks("project", step="~help") if row["state"] == "asked"]


def _plan_help(project: str, now: datetime) -> list[Delivery]:
    asked, stuck = db.get_onboarding_mark("project", project, "~help"), admin_gaps(project)
    return [Delivery("help", [user["open_id"] for user in access.admins()] if stuck else [],
                     help_card(project, asked["actor"], stuck),
                     lambda: db.set_onboarding_mark("project", project, "~help", "sent", actor=asked["actor"],
                                                    at=asked["updated_at"]))]


def _plan_user(open_id: str, now: datetime) -> list[Delivery]:
    """欢迎卡和关于本人的问题、给管理员的工作目录提醒、首次使用提示、周小结。"""
    user = db.get_user(open_id)
    _expire("user", open_id, now)
    marks = {row["step"]: row for row in db.list_onboarding_marks("user", open_id)}
    rows = {row["key"]: row for row in status("user", open_id, now=now)}
    activated = _parse(marks["~enrolled"]["created_at"])   # 「首次活跃」没有可靠记录，从激活算起
    plan = []

    def note(step_key: str, **values) -> None:
        db.set_onboarding_mark("user", open_id, step_key, at=_stamp(now), **values)

    def is_open(key: str) -> bool:
        return key in rows and rows[key]["state"] == "open"

    if "~welcome" not in marks:
        digest = _digest(user)
        plan.append(Delivery("welcome", [open_id], welcome_card(user),
                             lambda: (note("~welcome"), note("~weekly", note=digest))))
        if asked := questions_for("user", open_id, CARD_QUESTIONS.get(), now=now):
            plan.append(Delivery("questions", [open_id], question_card(asked), lambda: _mark_asked(asked, now)))
    if "~work_root" not in marks and is_open("work_root"):
        plan.append(Delivery("work_root", [admin["open_id"] for admin in access.admins()], work_root_card(user),
                             lambda: note("~work_root")))
    if quiet.person(open_id):         # 首次使用提示和周小结不发，要紧的事在定时消息里说
        return plan
    if "~nudge" not in marks and is_open("first_value") and _working(now) \
            and workdays_between(_day(activated), _day(now)) >= NUDGE_WORKDAYS:
        plan.append(Delivery("nudge", [open_id], nudge_card(user, rows["first_value"]), lambda: note("~nudge")))
    week, last = (now - activated).days // 7, marks.get("~weekly") or {"count": 0, "note": ""}
    if last["count"] < week <= SUMMARY_WEEKS.get() and _working(now):
        digest, activity = _digest(user), db.user_activity(open_id, _stamp(now - timedelta(days=7)))
        worth = any(activity.values()) or digest != last["note"]
        plan.append(Delivery("weekly", [open_id] if worth else [], weekly_card(user, activity),
                             lambda: note("~weekly", count=week, note=digest)))
    return plan


register_planner(_newcomers, _plan_user)     # 新 PM 先看到欢迎卡，再看到项目的启动卡
register_planner(started, _plan_project)
register_planner(_help_wanted, _plan_help)


def _own_started(user: dict) -> list[str]:
    return [name for name in access.projects_of(user) if enrolled(name) and access.can_manage_project(user, name)]


def _digest(user: dict) -> str:
    """本人清单和本人项目的就绪度；和上次一样且没有活动的那一周不发小结。"""
    return "|".join([str(readiness("user", user["open_id"])),
                     *(f"{name}:{readiness('project', name)}" for name in _own_started(user))])


# ── 卡片（文字在这里，样式在 feishu.build_onboarding_card） ─────────

_ICON = {"done": "✅", "na": "➖", "skipped": "⏭", "later": "⏳", "open": "⬜"}


def _checklist(rows: list[dict]) -> list[str]:
    return [f"- {_ICON[row['state']]} {row['label']}" + (f"：{row['detail']}" if row["detail"] else "")
            + (f"（{row['until']} 前不问）" if row["until"] else "") for row in rows if row["weight"]]


def _next_steps(rows: list[dict]) -> list[str]:
    """按清单顺序前三个可以做的：还没处理、依赖已完成。"""
    by_key = {row["key"]: row for row in rows}
    ready = [row for row in gaps(rows) if row["state"] == "open"
             and all(by_key[dep]["settled"] for dep in _STEPS[row["key"]].after if dep in by_key)]
    return [f"{number}. {row['label']}：{row['hint']}" for number, row in enumerate(ready[:3], 1)]


def _build(title: str, lines: Sequence[str] = (), **kwargs) -> dict:
    import feishu
    return feishu.build_onboarding_card(title, "\n".join(lines), **kwargs)


def _button(text: str, value: dict, style: str = "default") -> dict:
    return {"tag": "button", "type": style, "text": {"tag": "plain_text", "content": text}, "value": value}


def _stage(view: dict) -> str:
    return view["stage"] + (f"：{view['stage_detail']}" if view["stage_detail"] else "")


def help_button(project: str) -> list[dict]:
    """「请管理员处理」：有卡在管理员那里的清单项时才有。"""
    return [_button("请管理员处理", {"action": "onboarding_help", "project": project})] if admin_gaps(project) else []


def start_card(view: dict) -> dict:
    import bootstrap

    project = view["project"]
    if "profile" in bootstrap.awaited(project):
        after = ["**下一步**：工作区里已经有资料，先只问项目类型和当前阶段。选好以后我挑几份资料给你确认，从里面起草档案；"
                 "资料里没有的再问你。"]
    else:
        after = ["**三件下一步**", *_next_steps(view["steps"]), "", "下面是建档问题，填几题算几题，也可以在私聊里直接回答。"]
    return _build(f"🚀 项目启动 · {project}", [
        f"**就绪度 {view['readiness']}% · {_stage(view)}**", *_checklist(view["steps"]), "", *after],
        buttons=help_button(project))


def help_card(project: str, asker: str, stuck: list[dict]) -> dict:
    name = (db.get_user(asker) or {}).get("name") or "项目经理"
    todo = [line for row in stuck for line in _STEPS[row["key"]].admin(project)]
    return _build(f"🙋 {project} 在等你处理", [
        f"{name}在做「{project}」的启动清单，有一步只有管理员能做：", "",
        *(f"- **{row['label']}**：{row['detail']}" for row in stuck), "",
        "**私聊依次发给我**", *(f"{number}. {line}" for number, line in enumerate(todo, 1)), "",
        "做完不用回复，我会接着往下走。"], color="orange")


def question_card(rows: Sequence[dict], retry: dict[int, tuple[str, str]] | None = None) -> dict:
    """一组问题；也用来在回答、跳过、撤销后按当前状态重画。

    没答的全是选择题时点按钮就算答；有要打字的就都放进一张表单，一次提交。retry：{题号: (上次填的, 用不了的原因)}。"""
    about = dict.fromkeys(row["subject"] if row["subject_kind"] == "project" else "你" for row in rows)
    title, qids = "📝 建档问题 · " + "、".join(about), [row["id"] for row in rows]
    waiting = [row for row in rows if row["status"] in OPEN]
    if not waiting:
        projects_named = dict.fromkeys(row["subject"] for row in rows if row["subject_kind"] == "project")
        return _build(title, [line for name in projects_named if (line := _afterwards(name))], questions=rows)
    if all(row["kind"] == "choice" for row in waiting):
        return _build(title, questions=rows)
    retry = retry or {}
    form = [form_row(row, typed=retry.get(row["id"], ("", ""))[0], problem=retry.get(row["id"], ("", ""))[1])
            for row in waiting]
    return _build(title, ["填几题算几题，填完点一次「提交」。也可以在私聊里直接告诉我。"],
                  questions=[row for row in rows if row not in waiting], qids=qids,
                  form=(form, ("提交", {"action": "onboarding_submit", "qs": qids})),
                  buttons=[_button("剩下的先跳过", {"action": "onboarding_pass", "qs": qids})])


def _afterwards(project: str) -> str:
    """一张问答卡答完以后会发生什么。"""
    import bootstrap

    view = overview(project)
    if not view["enrolled"] or view["suspended_until"]:
        return ""
    if view["closed"]:
        return f"「{project}」在{view['stage']}阶段，不再提问和提醒。阶段变了在私聊里告诉我，清单会接着走。"
    if "profile" in bootstrap.awaited(project):
        return "这张卡答完了。我去挑几份资料，几分钟后发卡给你确认，确认后才读正文。"
    if view["ready"]:
        return f"这张卡答完了。就绪度 {view['readiness']}%，启动清单基本齐了。"
    return (f"这张卡答完了。就绪度 {view['readiness']}%，其余的每个工作日问几题；"
            f"想一次答完发 `/onboarding ask {project}`。")


def answered_card(items: Sequence[dict]) -> dict:
    """对话里用 answer_question 记下的回答，附撤销按钮。"""
    return _build("✅ 已记下", questions=[db.get_question(item["q"]) for item in items])


def stall_card(view: dict, *, last: bool = False) -> dict:
    """停滞提醒。有卡等着确认时可以直接调出来；资料吸收正被没做完的档案或基线挡着时，多一个「先开始吸收」。
    last：这是最后一张，之后再没推进就自动挂起。"""
    import bootstrap

    project, rest = view["project"], AUTO_SUSPEND_DAYS.get(project=view["project"])
    start_anyway = [_button("先开始吸收资料", {"action": "bootstrap_degrade", "project": project})
                    ] if bootstrap.can_degrade(project) else []
    reopen = [_button("调出等我确认的卡", {"action": "bootstrap_open", "project": project})
              ] if bootstrap.waiting(project) else []
    missing = [f"- {row['label']}：{row['detail'] or row['hint']}"
               for row in sorted(gaps(view["steps"]), key=lambda row: -row["weight"])[:2]]
    return _build(f"⏸ {project} 的启动停住了", [
        f"已有 **{view['idle_workdays']} 个工作日**没有推进（上次 {view['last_progress']}），"
        f"就绪度 {view['readiness']}%。", "", "**还缺最关键的两项**", *missing,
        *(["", "档案没齐也可以先开始吸收资料：只提重要的，读之前照常先问你。"] if start_anyway else []),
        *(["", f"这是最后一次提醒。再过 {STALL_DAYS.get(project=project)} 个工作日没有推进，"
               + (f"我就把启动清单挂起 {rest} 天，期间不打扰；有推进就自动恢复。" if rest else "我就不再提醒了。")]
          if last else [])],
        color="orange", buttons=[
            *reopen, _button("现在答几题", {"action": "onboarding_now", "project": project}, "primary"),
            *help_button(project), *start_anyway,
            _button("挂起 2 周", {"action": "onboarding_suspend", "project": project, "days": 14}),
            _button("挂起 1 个月", {"action": "onboarding_suspend", "project": project, "days": 30})])


def welcome_card(user: dict) -> dict:
    """资料边界、能做什么、台账口径、项目里有谁、三件下一步。"""
    import stakeholders

    project = user.get("project") or ""
    known = stakeholders.render(project, access.profile_viewer(user, project)) if project else []
    if access.is_active_staff(user):
        able = ["问项目问题：台账、会议、工作区资料", "转发会议纪要给我：建索引、提行动项",
                "按时提醒，如「每周五 17:00 提醒我发周报」", "读工作区资料，提出待审建议", "生成项目状态汇报，做洗盘"]
        todo = ["回答下面关于你的问题", "转发一份最近的会议纪要", "问我一个项目问题"]
    else:
        able = ["问项目问题：里程碑、人员、相关方和项目知识", "查公司组织结构里的人"]
        todo = ["问我一个项目问题", "发 /schedule list 看里程碑", "发 /help 看全部命令"]
    return _build("👋 欢迎使用 PM 助手", [
        f"你好，{user.get('name') or ''}。", "",
        "**我能看到什么**：项目开放的工作区、发给我的会议资料（pm-meeting/1 格式的 .md）和我们的对话；个人和私人目录默认排除。",
        "**什么会记下来**：我提的建议，只有点「入库」才写进台账；你回答我的建档问题会直接记下，可以撤销。", "",
        "**我能做的事**", *(f"- {line}" for line in able), "",
        "**台账只记**：要做的事、决定、风险、关键日期、相关的人。", "",
        f"**{project or '项目'}里有谁**", *(known[:8] or ["还没有登记，项目的 PM 可以在后台「项目」页登记。"]), "",
        "**三件下一步**", *(f"{number}. {line}" for number, line in enumerate(todo, 1))])


def work_root_card(user: dict) -> dict:
    names = "、".join(access.projects_of(user)) or "还没有项目"
    return _build("🛠 新 PM 还没有资料目录", [
        f"{user.get('name') or user['open_id']}（{names}）已激活，负责的项目都还没有绑定工作区。", "",
        "资料目录没有开放过的，先在 NAS 上做两处配置再重建 business：",
        "- `workspaces/roots.json` 加一行 TA 的 work 目录，如 `/volume2/homes/<NAS 用户名>/work`",
        "- compose 的 business volumes 加同一目录，只读挂载到同路径", "",
        "然后私聊发 `/workspace bind 项目 目录` 绑定。"], color="orange")


def nudge_card(user: dict, row: dict) -> dict:
    return _build("💡 从一个问题开始", [f"{user.get('name') or '你好'}，还没见你用过我。", "", row["hint"] + "。",
                                  "例：「这个项目最近的里程碑是什么？」"])


def weekly_card(user: dict, activity: dict) -> dict:
    rows = status("user", user["open_id"])
    missing = "、".join(row["label"] for row in gaps(rows))
    lines = [f"- 你的上手清单：{readiness('user', user['open_id'], rows=rows)}%"
             + (f"，还缺{missing}" if missing else "，都齐了")]
    for name in _own_started(user):
        view = overview(name)
        missing = "、".join(row["label"] for row in gaps(view["steps"])[:3])
        lines.append(f"- 「{name}」启动清单：{view['readiness']}%（{_stage(view)}）" + (f"，还缺{missing}" if missing else ""))
    return _build("📊 启动周小结", [*lines, "", f"最近 7 天：对话 {activity['turns']} 轮，上传纪要 {activity['uploads']} 份，"
                                           f"审了 {activity['reviews']} 条建议。"])


def _rows(numbers) -> list[dict]:
    """这张卡上的题，按现在的状态。缺口已经在别处补上的，顺手作废。"""
    rows = [row for row in (db.get_question(_number(number)) for number in numbers) if row]
    for kind, subject in {(row["subject_kind"], row["subject"]) for row in rows if row["status"] in OPEN}:
        live = _live(kind, subject, _now())
        for row in rows:
            if (row["subject_kind"], row["subject"]) == (kind, subject) and row["status"] in OPEN \
                    and row["key"] not in live:
                db.update_question(row["id"], only_if=OPEN, status="expired")
                row["status"] = "expired"
    return rows


def handle_card(value: dict, form: dict | None, actor: str) -> dict:
    """onboarding_* 按钮（actions.respond 在线程里调）。处理后按当前状态重画原卡。"""
    action = str(value.get("action") or "").removeprefix("onboarding_")
    if action in ("answer", "skip", "undo"):
        question_id = _number(value.get("q"))
        numbers = value.get("qs") or [question_id]
        _rows(numbers)
        result = {"answer": lambda: answer(question_id, value.get("answer"), actor),
                  "skip": lambda: skip(question_id, actor), "undo": lambda: undo(question_id, actor)}[action]()
        rows = _rows(numbers)
        return _toast(result["text"], result["ok"], question_card(rows) if rows else None)
    if action in ("submit", "pass"):
        numbers = value.get("qs") or []
        waiting = [row for row in _rows(numbers) if row["status"] in OPEN]
        if action == "pass":
            results = [skip(row["id"], actor) for row in waiting]
            done, problems = [item for item in results if item["ok"]], [item["text"] for item in results if not item["ok"]]
            text, retry = f"跳过了 {len(done)} 题，{REST_DAYS} 天内不再问。", {}
        else:
            if waiting and not any(filled(row, form or {}) for row in waiting):
                return _toast("还没有填。现在不想答就点「剩下的先跳过」。", False)
            done, failed = submit(waiting, form or {}, actor)
            problems = list(failed.values())
            retry = {row["id"]: (filled(row, form or {}), failed[row["id"]]) for row in waiting if row["id"] in failed}
            text = f"记下了 {len(done)} 题" + (f"，{len(failed)} 题要改一下" if failed else "")
        if not done:
            return _toast(problems[0] if problems else "这张卡上的题都处理过了。", not problems,
                          question_card(_rows(numbers), retry) if retry or not problems else None)
        return _toast(text, True, question_card(_rows(numbers), retry))
    project = str(value.get("project") or "")
    if not access.can_manage_project(db.get_user(actor) if actor else None, project):
        return _toast(f"只有「{project}」的 PM 和管理员可以操作。", False)
    if action == "help":
        return _toast(ask_admin(project, actor), True)
    if action == "suspend":
        text = suspend(project, _day(_now()) + timedelta(days=_number(value.get("days")) or 14), actor)
        return _toast("已挂起", True, _build(f"⏸ {project} 的启动已挂起", [text, f"提前恢复：`/onboarding resume {project}`"]))
    if action == "now":       # 必填的没答完时先把它们列全，否则挑几题
        only = ("essential",) if essential_open(project) else ()
        rows = questions_for("project", project, CARD_QUESTIONS.get() if only else 2, only=only)
        if not rows:
            return _toast("现在没有要问的题。", True, _build(f"📝 建档问题 · {project}", [
                "现在没有要问的题。剩下的清单项：", *_checklist(gaps(status("project", project)))],
                buttons=help_button(project)))
        _mark_asked(rows)
        return _toast("填几题算几题。", True, question_card(rows))
    return _toast("未知操作。", False)


def _number(value) -> int:
    return int(value) if str(value or "").isdecimal() else 0


def _toast(text: str, ok: bool, card: dict | None = None) -> dict:
    result = {"toast": {"type": "success" if ok else "error", "content": text[:200]}}
    return {**result, "card": {"type": "raw", "data": card}} if card else result


# ── 早报、对话提示 ─────────────────────────────────────────────

def report_section(project: str | None, today: date | None = None) -> str:
    """早报里的一行启动进度；已就绪、挂起、收尾、没走启动流程的不显示，启动满 30 天后只在周一显示。"""
    import bootstrap

    if not enrolled(project):
        return ""
    today = today or _day(_now())
    begun = db.get_onboarding_mark("project", project, "~enrolled")
    if begun and (today - _day(_parse(begun["created_at"]))).days >= QUIET_REPORT_DAYS and today.weekday() != 0:
        return ""
    view = overview(project)
    if view["ready"] or view["suspended_until"] or view["closed"]:
        return ""
    missing = "、".join(row["label"] for row in gaps(view["steps"])[:3])
    held_up = "；补齐后我才开始每天读新资料" if bootstrap.can_degrade(project) else ""
    return (f"🚀 启动清单 {view['readiness']}%（{_stage(view)}）：还缺{missing}{held_up}"
            f" · 私聊发 /onboarding {project} 查看")


def prompt_section(user: dict, project: str | None, chat_type: str) -> str:
    """系统提示的「启动清单」一节：当前项目的缺口（只给项目的 PM 和管理员）和本人可答的待答问题。只在私聊给。"""
    if chat_type != "p2p":
        return ""
    parts, rules = [], []
    if access.profile_viewer(user, project, chat_type) == "pm" and enrolled(project):
        view = overview(project)
        if not view["ready"] and not view["suspended_until"] and not view["closed"]:
            parts.append(f"「{project}」正在启动（就绪度 {view['readiness']}%），还缺：\n" + "\n".join(
                f"- {row['label']}：{row['detail']}" for row in gaps(view["steps"])[:3]))
            rules.append("只在和本轮话题有关时，在答复末尾顺带问一个缺口；不要为了补清单打断用户的正事。")
    if questions := open_questions(user)[:6]:
        parts.append("待答问题：\n" + "\n".join(
            f"- Q{row['id']}（{row['subject'] if row['subject_kind'] == 'project' else '关于用户本人'}）：{row['text']}"
            + (f" 选项：{'、'.join(row['options'])}" if row["options"] else "") for row in questions))
        rules.append("用户的话回答了某个待答问题时，用 answer_question 交回，并在答复里说明记下了什么。")
    return "## 启动清单\n" + "\n".join([*parts, *rules]) if parts else ""


# ── /onboarding 命令（私聊） ─────────────────────────────────────

HELP = (
    "**项目启动**\n\n"
    "- `/onboarding [项目]` 你的上手清单；项目的 PM 和管理员另看项目启动清单和待答问题\n"
    "- `/onboarding ask [项目]` 现在发一张问答卡；不写项目时问关于你的和当前项目的\n"
    "- `/onboarding draft 项目` 读几份资料起草项目档案和台账基线；读之前先给你看清单，写入前都要你确认\n"
    "- `/onboarding adopt 项目` 把已经在用的项目接进来：调出接入卡，或没看完的台账体检卡\n"
    "- `/onboarding trial 项目` 看资料吸收的试用期到哪了，调出试用期小结\n"
    "- `/onboarding skip 项目 清单项` 跳过一项\n"
    "- `/onboarding na 项目 清单项` 标为不适用，如 `/onboarding na 项目 例会`\n"
    "- `/onboarding later 项目 清单项 [天数]` 过几天再问（默认 7 天）\n"
    "- `/onboarding restore 项目 清单项` 撤销上面的标记\n"
    "- `/onboarding suspend 项目 日期或天数` 挂起启动清单，期间不发问题和提醒\n"
    "- `/onboarding resume 项目` 提前恢复\n\n"
    "直接回复待答问题也可以，如「Q12：张三」。新建的项目自动走启动流程；已有项目由管理员在后台「项目」页打开接入。"
)
SUBCOMMANDS = ("ask", "draft", "adopt", "trial", "skip", "later", "na", "restore", "suspend", "resume")
_COMMAND_MARKS = {"skip": "skipped", "later": "later", "na": "na", "restore": "clear"}


def command(user: dict, text: str) -> dict | str:
    args = text.split()[1:]
    action = args.pop(0).lower() if args and args[0].lower() in SUBCOMMANDS else ""
    project = args[0] if args else ""
    if project or action not in ("", "ask"):
        if not project:
            return HELP
        if not access.can_manage_project(user, project):
            return f"只有「{project}」的 PM 和管理员可以查看和操作它的启动清单。"
        if action == "adopt":          # 还没走启动流程的项目才要接入
            import adoption
            return adoption.command(user, project)
        if not enrolled(project):
            return f"「{project}」没有走启动流程，可在后台「项目」页的「本项目设置」里打开。"
    try:
        if action == "ask":
            return _ask_now(user, project)
        if action == "draft":
            import bootstrap
            return bootstrap.command(user, project)
        if action == "trial":
            import trust
            return trust.trial_command(project)
        if action == "suspend" and len(args) == 2:
            until = (_day(_now()) + timedelta(days=int(args[1])) if args[1].isdecimal() and len(args[1]) <= 3
                     else workspace.parse_day(args[1], "日期"))
            return suspend(project, until, user["open_id"])
        if action == "resume":
            return resume(project)
        if action in _COMMAND_MARKS and len(args) > 1:
            days = int(args.pop()) if action == "later" and len(args) > 2 and args[-1].isdecimal() else REST_DAYS
            return mark(project, " ".join(args[1:]), _COMMAND_MARKS[action], user["open_id"], days=days)
    except (ValueError, workspace.WorkspaceError) as exc:
        return str(exc)
    return HELP if action else _show(user, project)


def _ask_now(user: dict, project: str) -> dict | str:
    """马上发一张问答卡：点名项目时问该项目；否则先关于本人的，再当前项目的。"""
    import bootstrap

    limit, current = CARD_QUESTIONS.get(), project or next(iter(_own_started(user)), "")
    rows = [] if project else questions_for("user", user["open_id"], limit)
    if current and len(rows) < limit:
        rows += questions_for("project", current, limit - len(rows))
    _mark_asked(rows)
    if rows:
        return question_card(rows)
    return "现在没有要问的题。" + (f"「{current}」的资料读完以后，里面没有的我再问你。"
                          if current and bootstrap.awaited(current) else "")


def _show(user: dict, project: str) -> str:
    rows = status("user", user["open_id"])
    lines = [] if project else [f"**你的上手清单 {readiness('user', user['open_id'], rows=rows)}%**",
                                *_checklist(rows)]
    for name in [project] if project else _own_started(user):
        view = overview(name)
        lines += ["", f"**「{name}」启动清单 {view['readiness']}%（{_stage(view)}）**", *_checklist(view["steps"])]
        if view["suspended_until"]:
            lines.append(f"挂起到 {view['suspended_until']}，`/onboarding resume {name}` 提前恢复")
        elif view["stalled"]:
            lines.append(f"已有 {view['idle_workdays']} 个工作日没有推进（上次 {view['last_progress']}）")
    if waiting := [row for row in open_questions(user) if not project or row["subject"] == project]:
        lines += ["", "**待答问题**（直接回复，或发 `/onboarding ask` 调出问答卡）",
                  *(f"- Q{row['id']} {row['text']}" for row in waiting[:10])]
    return "\n".join(lines).strip()


# ── 后台（权限由 web_admin 检查） ─────────────────────────────────

def admin_view(project: str) -> dict:
    """项目页「启动清单」区块。"""
    questions = (db.list_questions("project", project, statuses=OPEN)
                 + db.list_questions("project", project, statuses=("answered", "skipped", "expired"), limit=20))
    return {**overview(project), "ready_percent": READY_PERCENT.get(), "questions": [
        {"id": row["id"], "text": row["text"], "status": row["status"], "asked_at": row["asked_at"],
         "answer": (row["answer"] or {}).get("text", "")} for row in questions]}


def started_projects() -> list[dict]:
    """管理员看的全部启动中项目，停滞的在前。"""
    views = [overview(name) for name in started()]
    return [{key: view[key] for key in ("project", "stage", "readiness", "last_progress", "idle_workdays", "stalled")}
            for view in sorted(views, key=lambda view: (not view["stalled"], view["readiness"]))]


import onboarding_steps  # noqa: E402,F401  首版清单；放在最后，它要用上面的声明函数
