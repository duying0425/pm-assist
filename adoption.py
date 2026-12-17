"""冷启动 P5e「已有项目接入」：给早就在用的项目补上档案和干系人，查一遍漏，不重置台账、不重读历史资料。

``assess`` 只查库、不调模型：从台账、会议、资料和人的现状判断项目属于哪一类（``KINDS``，依次匹配），给出接入
做法和阶段猜测，``coverage.gaps`` 给出台账可能缺什么。接入只发一张卡（``adoption_cards.py``），随早报发：评估结果、
可能缺的、从台账和近几周会议起草的档案、认出的干系人、最多三个缺口问题。PM 提交后项目才进启动清单
（``onboarding_mode``），再按类型往下走：

- 台账薄的（A、D）接着走 ``bootstrap.py`` 的挑资料、起草、基线；
- 台账厚的（B、C）现有内容不动。台账多、新，都不代表全，所以卡上问一句要不要查漏（默认要）：同样走挑资料、
  PM 确认、起草、基线，只提台账里没有的（``results.filling``）。选不要的，接入时刻就是基线。过时的（B）另附一张
  台账体检卡；
- 要读资料但工作区还没接好的，接好以后自动接着做（``results.blocked``）；
- 收尾或不活跃的（E）不发卡，只在档案里记「收尾」。

一次接入就是 ``bootstrap_runs`` 的一行（阶段 ``adopt``），所有改动都是待审建议，origin_ref 同为 ``B编号``，后台可以
按批次列出、逐条撤回（``batches`` / ``candidates.undo``）。

项目级开关 ``onboarding_existing_mode``：off 什么都不做（默认）；shadow 只在后台「接入评估」页看结果；on 才发卡。
改回 off 立刻停止发卡和提问，也不再挡着资料吸收（``onboarding.register_hold``）。
设计见 Claude 文档《pm-assist 冷启动改善方案》「已有项目接入」。
"""
from __future__ import annotations

import asyncio
import logging
import threading
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta

import absorb
import access
import bootstrap
import bootstrap_draft as drafting
import candidates
import coverage
import db
import ledger
import meetings
import onboarding
import onboarding_steps
import people
import project_profile
import settings
import templates
import trust

log = logging.getLogger(__name__)

MODE = settings.define(
    "onboarding_existing_mode", group=onboarding.GROUP, label="已有项目接入", kind="choice", default="off",
    per_project=True, choices=(("off", "不接入"), ("shadow", "只评估"), ("on", "接入")),
    description="给启动清单上线前就有的项目用。只评估：在后台「项目」页的「接入评估」里看分类，不发卡、不提问。"
                "接入：随早报给项目 PM 发一张接入卡，确认后进启动清单。改回「不接入」立刻停止发卡和提问。新建的项目不受影响。")
THIN = settings.define(
    "existing_thin_items", group=onboarding.GROUP, label="台账少于几条算薄", kind="int", default=20, minimum=1,
    maximum=500, unit="条", description="接入评估用：在用事项加未完成待办少于这个数，先从资料补；不少于的，现有台账就是基线。")
MANY_DOCS = settings.define(
    "existing_many_docs", group=onboarding.GROUP, label="资料多于几份算多", kind="int", default=50, minimum=1,
    maximum=5000, unit="份", description="接入评估用：台账薄的项目，登记资料多于这个数时只挑当前在用的读。")
STALE_DAYS = settings.define(
    "existing_stale_days", group=onboarding.GROUP, label="几天没更新算旧", kind="int", default=30, minimum=7,
    maximum=365, unit="天", description="接入评估和台账体检用：待办这么多天没更新、也没被资料印证过，算久未更新。")
STALE_PERCENT = settings.define(
    "existing_stale_percent", group=onboarding.GROUP, label="过时待办占比", kind="int", default=50, minimum=1,
    maximum=100, unit="%", description="接入评估用：未完成待办里超期或久未更新的超过这个比例，先做台账体检。")
UNDATED_PERCENT = settings.define(
    "existing_undated_percent", group=onboarding.GROUP, label="缺日期里程碑占比", kind="int", default=50, minimum=1,
    maximum=100, unit="%", description="接入评估用：在用里程碑里没写日期的超过这个比例，先做台账体检。")
QUIET_DAYS = settings.define(
    "existing_quiet_days", group=onboarding.GROUP, label="几天没动静算不活跃", kind="int", default=60, minimum=14,
    maximum=730, unit="天", description="接入评估用：这么多天既没有会议也没有台账更新，按收尾处理，不发接入卡。")
BACKLOG_LIMIT = settings.define(
    "existing_backlog_limit", group=onboarding.GROUP, label="收件箱超过几条先不发", kind="int", default=20, minimum=0,
    maximum=500, unit="条", description="PM 收件箱里的待审建议多于这个数时，接入卡先不发，清掉一些后的第二天再发。")

CLOSED = "收尾"            # 档案「当前阶段」里表示不再推进的一项
SOURCE = "adoption"        # 接入时系统写进档案的来源名
RECENT_DAYS = 30           # 会议活跃度看多少天
DRAFT_DAYS = 28            # 起草只看近四周的会议
QUESTIONS = 3              # 接入卡上除了项目类型，最多几个缺口问题
KIND_MARK = "~adopt_kind"  # 管理员在评估页改过的类型：state 是改成的类型

NOTIFY: Callable[[str, dict], Awaitable[None]] | None = None   # main 注入：私聊发卡 (open_id, card)
LOCK = threading.Lock()    # 接入和体检的提交逐个处理：重复点击只生效一次（单进程部署）

_now, _stamp, _day = bootstrap._now, onboarding._stamp, onboarding._day


# ── 评估：信号 ──────────────────────────────────────────────

@dataclass(frozen=True)
class Signals:
    """一个项目的现状，全部来自数据库。日期是 YYYY-MM-DD，没有时为空串。"""
    today: str
    created: str
    facts: int                  # 在用事项
    milestones: int
    undated: int                # 没写日期的在用里程碑
    todos: int                  # 未完成待办
    overdue: int
    stale: int                  # 久未更新
    outdated: int               # 超期或久未更新
    last_update: str            # 台账最近一次改动或印证
    meetings: int
    recent_meetings: int
    first_meeting: str
    last_meeting: str
    docs: int                   # 登记、现在能读的资料
    absorbed: int               # 读过的
    workspace: str              # 资料现在读不了的原因，能读时为空
    described: bool             # 写过项目描述
    background: int             # 档案「项目背景」的行数（原项目预设并入这里）
    missing: tuple[str, ...]    # 档案还缺的必填栏目
    phase: str                  # 人在档案里填的阶段
    members: int
    owners: int                 # 台账里写过几个负责人名字
    unmatched: tuple[str, ...]  # 其中和组织结构对不上的

    @property
    def thickness(self) -> int:
        """台账厚度：待办也是记忆，只看事项会把待办很多的项目当成新项目。"""
        return self.facts + self.todos

    @property
    def quiet_days(self) -> int:
        last = max(self.created, self.last_update, self.last_meeting)
        return (date.fromisoformat(self.today) - date.fromisoformat(last)).days if last else 0


def _ago(today: date, days: int) -> str:
    return (today - timedelta(days=days)).isoformat()


def signals(project: str, today: date) -> Signals:
    row = db.project_signals(project, today=today.isoformat(), recent_since=_ago(today, RECENT_DAYS),
                             stale_before=_ago(today, STALE_DAYS.get()))
    index, names = people.NameIndex.build(), _owners(project)
    phase = db.get_profile(project).get("phase") or {}
    return Signals(
        today=today.isoformat(), workspace=absorb.unreadable(project),
        described=bool((db.get_project_by_name(project) or {}).get("description", "").strip()),
        background=len(_background(project)[0]),
        missing=tuple(item.label for item in project_profile.missing(project)),
        phase="" if phase.get("source") == SOURCE else phase.get("value") or "",
        members=len(db.list_users(status="active", project=project)), owners=len(names),
        unmatched=tuple(name for name in names if index.resolve(name).status != "exact"),
        **{key: "" if value is None else value for key, value in row.items()})


def _background(project: str) -> tuple[list[str], str]:
    """档案「项目背景」的行和修改时间：接入评估把它当参考资料（原来读项目预设）。"""
    row = db.get_profile(project).get("background")
    return (list(row["value"]), row["updated_at"]) if row else ([], "")


def _owners(project: str) -> Counter:
    """在用事项和未完成待办的负责人 -> 几条；一格写了几个人的拆开。"""
    rows = [*db.list_todos(project=project), *db.list_facts(project=project)]
    return Counter(name for row in rows for name in onboarding_steps._names(row["owner"] or ""))


def signal_lines(found: Signals) -> list[str]:
    """给人看的现状，接入卡和评估页共用。"""
    ledger_text = f"在用事项 {found.facts} 条，未完成待办 {found.todos} 条"
    if found.outdated:
        ledger_text += f"（超期 {found.overdue}，{STALE_DAYS.get()} 天没更新 {found.stale}）"
    if found.milestones:
        ledger_text += f"；里程碑 {found.milestones} 个" + (f"，{found.undated} 个没写日期" if found.undated else "")
    meeting_text = f"共 {found.meetings} 场，近 {RECENT_DAYS} 天 {found.recent_meetings} 场"
    if found.last_meeting:
        meeting_text += f"，第一场 {found.first_meeting}，最近一场 {found.last_meeting}"
    people_text = f"成员 {found.members} 人"
    if found.owners:
        people_text += f"；台账里有 {found.owners} 个负责人名字"
        people_text += f"，{len(found.unmatched)} 个和组织结构对不上" if found.unmatched else "，都对得上人"
    profile_text = f"还缺{'、'.join(found.missing)}" if found.missing else "必填的都有了"
    sources = [text for text, there in (("项目描述", found.described), (f"项目背景 {found.background} 条", found.background))
               if there]
    return [f"台账：{ledger_text}", f"会议：{meeting_text}",
            "资料：" + (found.workspace or f"登记 {found.docs} 份，读过 {found.absorbed} 份"), f"人：{people_text}",
            f"档案：{profile_text}" + (f"；可以参考的有{'、'.join(sources)}" if sources else ""),
            f"时间：项目 {found.created} 登记" if found.created else "时间：不明"]


# ── 评估：分类 ──────────────────────────────────────────────

@dataclass(frozen=True)
class Kind:
    """一种接入类型。match 符合时返回依据（给人看），不符合返回空串；其余是这一类接入时做什么。"""
    key: str
    label: str
    plan: str
    match: Callable[[Signals], str]
    offered: bool = True         # 发不发接入卡
    reads: bool = False          # 接着读资料补档案、建基线；台账已经用起来的由 PM 在卡上选要不要读几份查漏
    hint: str = ""               # 挑资料时附给模型的要求
    pausable: bool = False       # 卡上给不给「先暂停资料吸收」
    checkup: bool = False        # 另附台账体检卡


def _inactive(found: Signals) -> str:
    if found.phase == CLOSED:
        return f"档案里的阶段是「{CLOSED}」"
    if found.quiet_days > QUIET_DAYS.get():
        return f"{found.quiet_days} 天没有会议，也没有台账更新"
    return ""


def _thin(found: Signals, *, many: bool) -> str:
    if found.thickness >= THIN.get() or (found.docs > MANY_DOCS.get()) != many:
        return ""
    return f"台账只有 {found.thickness} 条，登记资料 {found.docs} 份"


def _outdated(found: Signals) -> str:
    if 100 * found.outdated > STALE_PERCENT.get() * found.todos:
        return f"{found.todos} 条未完成待办里，{found.outdated} 条超期或 {STALE_DAYS.get()} 天没更新"
    if 100 * found.undated > UNDATED_PERCENT.get() * found.milestones:
        return f"{found.milestones} 个在用里程碑里，{found.undated} 个没写日期"
    return ""


_ORDER = (       # 依次匹配，先符合的算；最后一类总是符合
    Kind("E", "收尾或不活跃", "不接入，只在档案里记为收尾；需要时由 PM 自己启动。", _inactive, offered=False),
    Kind("A", "台账少、资料多", "先起草档案，再读几份当前在用的方案、计划和近 4 周纪要补台账；历史资料不重读。",
         lambda found: _thin(found, many=True), reads=True, pausable=True,
         hint="这个项目已经跑了一段时间。只挑当前在用的方案、计划和近 4 周的纪要、周报；归档的、旧版本的、单项技术资料不挑。"),
    Kind("D", "台账少、资料也少", "先起草档案，再把资料读一遍，建台账基线。", lambda found: _thin(found, many=False),
         reads=True),
    Kind("B", "台账多、不少已过时", "档案从现有台账起草，另做一次台账体检，再读几份当前在用的资料查漏。", _outdated,
         checkup=True),
    Kind("C", "台账多、比较新", "现有台账不动，补档案和干系人，再读几份当前在用的资料查漏：在更新不代表都记全了。",
         lambda found: f"台账有 {found.thickness} 条，多数在更新"),
)
KINDS = {kind.key: kind for kind in _ORDER}


def classify(found: Signals, *, asked: bool = False) -> tuple[Kind, str]:
    """(类型, 依据)。asked：PM 自己要求接入，不按不活跃处理。"""
    for kind in _ORDER:
        if (kind.offered or not asked) and (reason := kind.match(found)):
            return kind, reason
    raise AssertionError("the last kind always matches")


# ── 评估：现在可能在哪个阶段 ─────────────────────────────────────

# 阶段 -> 里程碑和会议标题里的说法。只用来给 PM 一个默认选项，由 PM 点选确认。
PHASE_CLUES = {
    "立项": ("立项", "启动会", "项目启动", "kickoff"), "需求": ("需求",), "设计": ("设计", "架构", "方案评审"),
    "开发": ("开发", "编码", "a样", "软件集成"), "联调测试": ("联调", "测试", "标定", "路试", "b样"),
    "验收": ("验收", "c样"), "量产维护": ("量产", "sop", "运维", "维护"), CLOSED: ("收尾", "结项", "复盘"),
}
NEXT_MILESTONE, PAST_MILESTONE, MEETING = 3, 2, 1      # 快到的里程碑最能说明现在在做什么
NEAR_DAYS = 60                                         # 更远的里程碑说明不了现在


def guess_phase(project: str, today: date) -> tuple[str, str]:
    """(阶段, 依据)；看不出来时都是空串。"""
    dated = sorted((row["due_date"], row["title"]) for row in db.list_facts("milestone", project=project)
                   if _is_day(row["due_date"]))
    horizon = (today + timedelta(days=NEAR_DAYS)).isoformat()
    coming = [row for row in dated if today.isoformat() <= row[0] <= horizon]
    passed = [row for row in dated if row[0] < today.isoformat()]
    clues = [(NEXT_MILESTONE, f"里程碑「{title}」{day}", title) for day, title in coming[:1]]
    clues += [(PAST_MILESTONE, f"里程碑「{title}」{day}", title) for day, title in passed[-1:]]
    clues += [(MEETING, f"会议《{row['title']}》{row['day']}", row["title"])
              for row in meetings.recent_people(project, _ago(today, DRAFT_DAYS), today.isoformat())]
    score, basis = Counter(), {}
    for weight, shown, title in clues:
        text = "".join(title.casefold().split())
        for phase, words in PHASE_CLUES.items():
            if any(word in text for word in words):
                score[phase] += weight
                basis.setdefault(phase, shown)
    best = max(score, key=score.get, default="")
    return best, basis.get(best, "")


def _is_day(text) -> bool:
    try:
        return bool(date.fromisoformat(str(text or "")))
    except ValueError:
        return False


# ── 评估结果 ───────────────────────────────────────────────

@dataclass(frozen=True)
class Assessment:
    project: str
    kind: str
    reason: str
    automatic: str             # 自动判定的类型，和 kind 不同说明管理员改过
    signals: Signals
    gaps: tuple[str, ...]      # 台账可能缺什么
    phase: str                 # 猜的阶段
    phase_reason: str

    def stored(self) -> dict:
        """存进执行记录的部分：当时按什么接入的。"""
        return {"kind": self.kind, "reason": self.reason, "automatic": self.automatic,
                "lines": signal_lines(self.signals), "gaps": list(self.gaps), "signals": asdict(self.signals)}


def assess(project: str, now: datetime | None = None, *, asked: bool = False) -> Assessment:
    """只读评估，不调模型、不写任何东西。"""
    today = _day(now or _now())
    found = signals(project, today)
    kind, reason = classify(found, asked=asked)
    mark = db.get_onboarding_mark("project", project, KIND_MARK)
    chosen = KINDS.get(mark["state"], kind) if mark else kind
    if asked and not chosen.offered:
        chosen = kind
    if chosen is not kind:
        reason = f"管理员改过；自动判定是 {kind.key}：{reason}"
    return Assessment(project, chosen.key, reason, kind.key, found, tuple(coverage.gaps(project, today)),
                      *guess_phase(project, today))


def set_kind(project: str, key: str, actor: str) -> None:
    """评估页上改类型；空串恢复自动判定。接入卡还没确认时一起换掉。"""
    if key and key not in KINDS:
        raise ValueError("类型只能是 " + "、".join(KINDS))
    if started(project):
        raise ValueError(f"「{project}」已经接入，改类型不再有作用。")
    if key:
        db.set_onboarding_mark("project", project, KIND_MARK, key, actor=actor)
    else:
        db.delete_onboarding_mark("project", project, KIND_MARK)
    if run := waiting(project):
        view = assess(project)
        if KINDS[view.kind].offered:
            db.update_bootstrap_run(run["id"], results={**run["results"], "assessment": view.stored()})
        else:
            call_off(run, actor, _now())


# ── 哪些项目、到哪一步 ─────────────────────────────────────────

def _runs(project: str) -> list[dict]:
    return [run for run in db.list_bootstrap_runs(project=project) if "assessment" in run["results"]]


def waiting(project: str) -> dict | None:
    """等 PM 确认的接入。"""
    return next((run for run in _runs(project) if (run["phase"], run["status"]) == ("adopt", "waiting")), None)


def started(project: str) -> dict | None:
    """已经确认接入的那一次。"""
    return next((run for run in _runs(project) if run["phase"] != "adopt" or run["status"] == "done"), None)


def kind_of(run: dict) -> Kind:
    return KINDS[run["results"]["assessment"]["kind"]]


def is_existing(project: str) -> bool:
    """启动清单上线前就有的项目：没走过新建流程，也没在后台手动打开过启动清单；或者是经这里接入的。"""
    record = db.get_project_by_name(project) if project and not access.is_unbound(project) else None
    if not record or not record["active"]:
        return False
    return bool(_runs(project)) or not (db.get_onboarding_mark("project", project, "~enrolled")
                                        or onboarding.enrolled(project))


@onboarding.register_hold
def _switched_off(project: str) -> bool:
    """接入之后又把开关关掉的：不再发卡和提问。"""
    return MODE.get(project=project) != "on" and started(project) is not None


# ── 从台账起草（不调模型） ─────────────────────────────────────────

# 档案栏目 -> 项目预设、知识和决策条目的标题里出现哪些词时，把内容当作这一栏的草稿
_FIELD_CLUES = {"goals": ("目标", "验收标准"), "deliverables": ("交付物", "交付内容", "交付清单"),
                "scope_out": ("不做", "范围外", "不包含"), "glossary": ("术语", "简称", "缩写")}
_FIELD_TYPES = ("knowledge", "decision", "process")


def ledger_draft(project: str, view: Assessment, now: datetime) -> drafting.Draft:
    """从项目描述、台账、预设和近四周会议起草档案和干系人；合并、认人、去重的规则和读资料起草是同一套。"""
    today, record = _day(now), db.get_project_by_name(project)
    fields = {item.key: item for item in drafting.draftable(project)}
    docs, results = [], {}

    def add(source: str, day: str, *, profile=(), persons=()) -> None:
        rows = [{"field": key, "value": value, "quote": quote} for key, raw, quote in profile
                if key in fields and (value := drafting._usable(fields[key], raw)) is not None]
        if rows or persons:
            source = source.replace("/", "／")          # 出处只显示最后一个斜杠后面的部分
            docs.append({"ref": source, "date": str(day or "")[:10]})
            results[source] = {"profile": rows, "people": list(persons)}

    add("项目描述", record["updated_at"], profile=[("summary", record["description"], "")])
    for fact in db.list_facts("client", project=project):
        add(f"台账 #{fact['id']}", fact["updated_at"], profile=[("client", fact["title"], fact["title"])])
    if view.phase:
        add("里程碑和会议", today.isoformat(), profile=[("phase", view.phase, view.phase_reason)])
    known = [(f"台账 #{row['id']}", row) for kind in _FIELD_TYPES for row in db.list_facts(kind, project=project)]
    lines, updated = _background(project)
    for number, line in enumerate(lines, 1):
        title, _, body = line.partition("：")
        known.append((f"项目背景第 {number} 行", {"title": title, "body": body or title, "updated_at": updated}))
    for source, row in known:
        lines = [line.strip(" -•*·\t") for line in (row["body"] or row["title"]).splitlines()]
        add(source, row["updated_at"], profile=[
            (key, [line for line in lines if line], row["title"]) for key, words in _FIELD_CLUES.items()
            if any(word in row["title"] for word in words)])
    index = people.NameIndex.build()      # 对不上组织结构的负责人不提，免得把「软件组」之类建成人
    add("台账负责人", today.isoformat(), persons=[
        {"name": name, "role": "", "side": "", "duty": "", "quote": f"负责 {count} 条"}
        for name, count in _owners(project).most_common() if index.resolve(name).status == "exact"])
    docs.sort(key=lambda doc: doc["date"], reverse=True)      # 台账条目分不出轻重，新的在前
    return drafting.build(project, docs, results, today, days=DRAFT_DAYS)


# ── 出卡 ──────────────────────────────────────────────────

def prepare(project: str, view: Assessment, now: datetime, actor: str = "") -> dict | None:
    """建好接入卡要用的这次执行（评估、草稿、问题），返回它；项目正在起草档案时返回 None。"""
    if (db.get_profile(project).get("phase") or {}).get("source") == SOURCE:
        project_profile.clear(project, "phase", source=SOURCE)      # 以前按不活跃记的「收尾」，又动起来了
    draft = ledger_draft(project, view, now)        # 先起草再建行：中途出错时什么都不留，下次重来
    results = {"assessment": view.stored(), "sent": [], "questions": [],
               "notes": {"unclear": draft.unclear, "left_out": draft.left_out}}
    with db.transaction(write=True) as conn:
        if db.list_bootstrap_runs(project=project, statuses=bootstrap.ACTIVE, conn=conn):
            return None
        run_id = db.add_bootstrap_run(project, phase="adopt", status="waiting", notified="adopt:waiting",
                                      requested_by=actor, results=results, conn=conn)
    bootstrap._submit(db.get_bootstrap_run(run_id), draft.proposals, now)
    questions = _questions(project, now)
    db.update_bootstrap_run(run_id, results={**results, "questions": [row["id"] for row in questions]})
    log.info("adoption prepared project=%s run=%s kind=%s", project, run_id, view.kind)
    return db.get_bootstrap_run(run_id)


def _questions(project: str, now: datetime) -> list[dict]:
    """卡上问什么：项目类型（决定后面怎么问、怎么提取），另加最多 QUESTIONS 个缺口，必填的没齐时只问必填的；
    起草出来的栏目不问。"""
    only = ("essential",) if onboarding.essential_open(project, now) else ()
    rows = onboarding.questions_for("project", project, QUESTIONS + 1, now=now, only=only)
    kind = [row for row in rows if row["step"] == templates.FIELD]
    return kind + [row for row in rows if row not in kind][:QUESTIONS]


def _close(project: str) -> None:
    """不活跃的：档案里还没写阶段时记为收尾，只记一次；人改掉以后不再写。"""
    if "phase" in project_profile.get(project) or any(
            row["source"] == SOURCE for row in db.list_profile_changes(project, "phase")):
        return
    project_profile.save(project, "phase", CLOSED, source=SOURCE)
    log.info("adoption: inactive project closed project=%s", project)


def backlog(open_id: str, run: dict | None = None) -> int:
    """此人收件箱里别的待审建议还有几条（接入卡自己的不算）。"""
    own = bootstrap.ref_of(run) if run else None
    return sum(row["origin_ref"] != own and not candidates._stale(row)
               for row in candidates.reviewable(db.get_user(open_id)))


def _due(project: str, now: datetime) -> tuple[dict, list[str]] | None:
    """(接入, 今天早上发给谁)：每人只发一次，收件箱积压太多的先不发；不活跃的只在档案里记一笔。"""
    if MODE.get(project=project) != "on" or not is_existing(project) or started(project):
        return None
    run, view = waiting(project), None
    if not run:
        if _runs(project):         # 选过「先不接入」，等 PM 自己来要
            return None
        view = assess(project, now)
        if not KINDS[view.kind].offered:
            _close(project)
            return None
    sent = run["results"]["sent"] if run else []
    ready = [open_id for open_id in onboarding.leads(project)
             if open_id not in sent and backlog(open_id, run) <= BACKLOG_LIMIT.get()]
    if not ready:
        return None
    run = run or prepare(project, view, now)
    return (run, ready) if run else None


async def deliver(project: str, now: datetime | None = None) -> int:
    """随早报发接入卡，要体检的再附一张体检卡；返回发给了几个人。出错只记日志，不影响早报。"""
    if NOTIFY is None:
        return 0
    import adoption_cards

    sent, now = 0, now or _now()
    try:
        run, recipients = await asyncio.to_thread(_due, project, now) or (None, [])
        for open_id in recipients:
            for build in (adoption_cards.build, adoption_cards.checkup_card):
                if card := await asyncio.to_thread(build, run, open_id):
                    await NOTIFY(open_id, card)
            await asyncio.to_thread(mark_sent, run["id"], open_id, now)
            sent += 1
    except Exception:
        log.exception("adoption card failed project=%s", project)
    return sent


def mark_sent(run_id: int, open_id: str, now: datetime) -> None:
    with LOCK:
        results = db.get_bootstrap_run(run_id)["results"]
        if open_id not in results["sent"]:
            db.update_bootstrap_run(run_id, results={**results, "sent": [*results["sent"], open_id]})
        onboarding._mark_asked([row for number in results["questions"] if (row := db.get_question(number))], now)


# ── 确认之后 ────────────────────────────────────────────────

def accept(run: dict, actor: str, now: datetime, *, pause: bool = False, fill: bool = False) -> dict:
    """PM 确认接入：进启动清单，不再发启动卡和首张问答卡；然后读资料，或把现在当作基线。

    fill：台账已经用起来的项目，也读几份资料查漏。项目级设置都保持现值，只有 PM 在卡上选了暂停时才改资料吸收的
    前置条件。"""
    project, kind = run["project"], kind_of(run)
    settings.update(onboarding.MODE.key, "on", actor, project=project)
    notes = {"~enrolled": "", "~daily": _day(now).isoformat(),
             **{f"~start:{open_id}": "" for open_id in onboarding.leads(project)}}
    for step, note in notes.items():
        db.set_onboarding_mark("project", project, step, note=note, actor=actor, at=_stamp(now))
    if pause:
        settings.update(bootstrap.REQUIRES_PROFILE.key, True, actor, project=project)
    trust.from_history(project, actor, now)
    if not kind.reads and not fill:
        fields = {"status": "done", "baseline_at": _stamp(now), "notified": "adopt:done"}
    else:
        blocked = bool(absorb.unreadable(project))      # 资料还没接好：接好以后自动接着做（bootstrap._unblock）
        fields = {"phase": "pick", "status": "declined" if blocked else "queued",
                  "results": {**run["results"], "pick_hint": kind.hint, "filling": not kind.reads, "blocked": blocked}}
    db.update_bootstrap_run(run["id"], decided_by=actor, decided_at=_stamp(now), **fields)
    log.info("project adopted project=%s run=%s kind=%s by=%s", project, run["id"], kind.key, actor)
    return db.get_bootstrap_run(run["id"])


def call_off(run: dict, actor: str, now: datetime) -> None:
    """这个项目先不接入：草稿和问题都收回，以后要接入时重新起草。"""
    if not db.update_bootstrap_run(run["id"], only_if=("waiting",), phase_is="adopt", status="declined",
                                   notified="adopt:declined", decided_by=actor, decided_at=_stamp(now)):
        return
    candidates.withdraw([row["id"] for row in bootstrap.proposed(run, status="pending")])
    for number in run["results"]["questions"]:
        db.update_question(number, only_if=onboarding.OPEN, status="expired")


# ── 台账体检 ────────────────────────────────────────────────

CHECKUP = {"done": "已完成", "date": "改期", "drop": "作废", "keep": "仍有效"}
_CHECKUP_STATUS = {("todos", "done"): "done", ("todos", "drop"): "cancelled",
                   ("facts", "done"): "resolved", ("facts", "drop"): "archived"}


def checkup_left(run: dict, now: datetime | None = None) -> list[dict]:
    """还没看过的：超期或久未更新的待办、没写日期的里程碑。每行另带 key（表:编号）。"""
    if not kind_of(run).checkup or (run["phase"], run["status"]) == ("adopt", "declined"):
        return []
    today, seen = _day(now or _now()), run["results"].get("checkup") or {}
    rows = db.list_outdated(run["project"], today=today.isoformat(), stale_before=_ago(today, STALE_DAYS.get()))
    return [{**row, "key": key} for row in rows if (key := f"{row['table']}:{row['id']}") not in seen]


def checkup_change(row: dict, choice: str, day: str) -> dict | None:
    """一行的选择对应哪条台账改动；仍有效的不用改，返回 None。"""
    if choice == "keep":
        return None
    field, value = ("due_date", day) if choice == "date" else ("status", _CHECKUP_STATUS[row["table"], choice])
    return {"kind": "update_todo" if row["table"] == "todos" else "update_fact", "id": row["id"], "field": field,
            "value": value, "reason": f"台账体检：{CHECKUP[choice]}"}


def checkup_summary(run: dict) -> str:
    """「看了 12 条：已完成 5，改期 3，作废 2，仍有效 2；其中 83% 确实要改」；没看过时为空。"""
    picks = Counter((run["results"].get("checkup") or {}).values())
    if not picks:
        return ""
    total = sum(picks.values())
    return (f"看了 {total} 条：" + "，".join(f"{label} {picks[key]}" for key, label in CHECKUP.items() if picks[key])
            + f"；其中 {round(100 * (total - picks['keep']) / total)}% 确实要改")


# ── 命令和按钮 ───────────────────────────────────────────────

def command(user: dict, project: str) -> str | dict:
    """/onboarding adopt 项目：调出接入卡或没看完的体检卡；选过「先不接入」的重新开始。权限由 onboarding.command 检查。"""
    import adoption_cards

    if not is_existing(project):
        return f"「{project}」不用接入，它已经在走启动流程。发 `/onboarding {project}` 看清单。"
    if MODE.get(project=project) != "on":
        return f"「{project}」的接入还没有打开。在后台「项目」页的「本项目设置」里把「{MODE.label}」改为「接入」，再发一次。"
    if run := started(project):
        return adoption_cards.checkup_card(run, user["open_id"]) or (
            f"「{project}」已经接入了。发 `/onboarding {project}` 看清单。")
    now = _now()
    run = waiting(project) or prepare(project, assess(project, now, asked=True), now, user["open_id"])
    if not run:
        return f"「{project}」正在起草档案，做完会发卡给你。"
    mark_sent(run["id"], user["open_id"], now)
    return adoption_cards.build(run, user["open_id"])


def handle_card(value: dict, form: dict | None, actor: str) -> dict:
    """adopt_* 按钮（main 经 _answer_in_time 在线程里调）。"""
    import adoption_cards

    run = db.get_bootstrap_run(onboarding._number(value.get("run")))
    if not run or "assessment" not in run["results"]:
        return onboarding._toast("找不到这次接入。", False)
    project = run["project"]
    if not access.can_manage_project(db.get_user(actor) if actor else None, project):
        return onboarding._toast("只有项目的 PM 和管理员可以操作。", False)
    if MODE.get(project=project) != "on":
        return onboarding._toast(f"「{project}」的接入已经关掉了，没有改动任何内容。", False)
    handler = adoption_cards.HANDLERS.get(str(value.get("action") or "").removeprefix("adopt_"))
    if not handler:
        return onboarding._toast("未知操作。", False)
    try:
        with LOCK:
            text, card = handler(db.get_bootstrap_run(run["id"]), {**(form or {}), "shown": value.get("shown") or []},
                                 actor, _now())
    except ValueError as exc:     # 填的内容有问题：只提示，不动卡片，改完可以再提交
        return onboarding._toast(str(exc), False)
    return onboarding._toast(text, True, card)


# ── 后台（权限由 web_admin 检查） ─────────────────────────────────

def _local_day(stamp: str) -> str:
    return settings._local(stamp)[:10]


def _state(project: str) -> str:
    if started(project):
        return "已接入"
    run = next(iter(_runs(project)), None)
    if run and run["status"] == "declined":
        by = (db.get_user(run["decided_by"]) or {}).get("name") or "管理员"
        return f"先不接入（{by} {_local_day(run['decided_at'])}）"
    if run:
        return "等 PM 确认" if run["results"]["sent"] else "接入卡待发"
    return "还没发接入卡"


def evaluations(now: datetime | None = None) -> list[dict]:
    """「接入评估」页：每个已有项目一行。关着的只列开关，不评估；已经接入的给当时的评估。"""
    rows = []
    for record in db.list_projects(active_only=True):
        project = record["name"]
        if not is_existing(project):
            continue
        mode, run, shown = MODE.get(project=project), started(project), {}
        if run:
            shown = run["results"]["assessment"]
        elif mode != "off":
            view = assess(project, now)
            shown = {**view.stored(), "phase": view.phase, "phase_reason": view.phase_reason,
                     "readiness": onboarding.readiness("project", project)}
        kind = KINDS.get(shown.get("kind"))
        rows.append({"project": project, "mode": mode, "mode_label": MODE.label_of(mode), "state": _state(project),
                     "adopted": bool(run), **{key: value for key, value in shown.items() if key != "signals"},
                     **({"kind_label": kind.label, "plan": kind.plan} if kind else {})})
    return rows


def batches(project: str) -> list[dict]:
    """这个项目每次接入、起草、建基线写了什么，新的在前；能撤回的带 undoable。只列人审过的。"""
    result, names = [], {}
    for run in db.list_bootstrap_runs(project=project):
        rows = [row for row in db.list_candidates(projects=[project], status=None, origin_ref=bootstrap.ref_of(run))
                if row["status"] in ("approved", "reverted")]
        for open_id in {row["reviewer"] for row in rows} - set(names):
            names[open_id] = (db.get_user(open_id) or {}).get("name") or open_id
        checkup = checkup_summary(run) if "assessment" in run["results"] else ""
        if rows or checkup:
            result.append({
                "ref": bootstrap.ref_of(run), "created_at": settings._local(run["created_at"]), "checkup": checkup,
                "adoption": "assessment" in run["results"], "entries": [{
                    "id": row["id"], "status": row["status"], "text": _entry_text(row), "reviewer": names[row["reviewer"]],
                    "reviewed_at": settings._local(row["reviewed_at"]),
                    "undoable": row["status"] == "approved" and ledger.can_undo(row["target_type"], row["payload"]),
                } for row in rows]})
    return result


def undo(project: str, candidate_id: int, actor: str) -> str:
    """撤回某个批次里的一条；没撤成抛 ValueError，原因给人看。"""
    row = db.get_candidate(candidate_id)
    refs = {bootstrap.ref_of(run) for run in db.list_bootstrap_runs(project=project)}
    if not row or row["project"] != project or row["origin_ref"] not in refs:
        raise ValueError("这个项目的批次里没有这一条。")
    result = candidates.undo(candidate_id, actor)
    if not result["ok"]:
        raise ValueError(result["message"])
    return result["message"]


def _entry_text(row: dict) -> str:
    """一行说明，和待审建议卡上的写法相同，去掉 Markdown。"""
    import feishu

    return " ".join(feishu._suggestion_row_text(row["payload"]).replace("**", "").split())
