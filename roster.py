"""项目人员画像：谁和哪个项目有关、关系多强，并按一份资料里提到的人给各项目打分。

只认 people.PersonMention 和项目名，不认识资料类型。项目成员和台账负责人直接读台账；历史资料由各资料类型
用 register_source 登记（会议是第一个），聊天记录等以后接入时登记自己的来源即可。只读，不写库，不调模型；
分数怎么用（直接归入、交给模型、只记录）由 routing.py 决定。

打分：每个人 x 对项目 p 的贡献 = 画像权重 w(x,p) × 1/k(x) × 角色系数 × 解析置信度，k(x) 是 x 有关的项目数。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable, Iterable

import db
import people

# ── 画像信号的权重与打分系数。评测稳定后再决定是否进后台 ──
MEMBER = 1.0          # 项目成员，含另外加入该项目的人
STAKEHOLDER = 1.0     # 登记为该项目干系人（project_people），包括客户和供应商
LEDGER_OWNER = 0.6    # 该项目未关闭待办、启用事项的负责人
HISTORY_FIRST = 0.4   # 出现在该项目的一份历史资料里
HISTORY_EACH = 0.2    # 每多出现一份再加
HISTORY_MAX = 1.0
HISTORY_OWNER = 0.5   # 只在该项目的历史资料里当过负责人
WEAK_ROUTE = 0.5      # 由模型或参会人规则归入的历史资料只按这个比例计，免得误归自我强化
WEAK_ROUTES = frozenset({"model", "participants"})
RELATED = 0.3         # 画像权重不低于它才算和该项目有关（区分度 k 的门槛）
EXCLUSIVE = 0.6       # 只和一个项目有关、且权重不低于它：该项目的专属人员
ROLE = {"attendee": 1.0, "speaker": 1.0, "owner": 0.6}
CONFIDENCE = {"exact": 1.0, "ambiguous": 0.5, "title": 0.5, "unknown": 0.7}
HISTORY_LIMIT = 500   # 最多读多少份历史资料，新的优先
HINT_EVIDENCE = 5     # 每个项目最多列几条依据
SUMMARY_NAMES = 3     # 理由里最多点名几位专属人员
NAME_CHARS = 32       # 理由和线索里每个名字最多几个字


@dataclass(frozen=True)
class Appearance:
    """An earlier item filed under a project, and the people named in it."""
    project: str
    routed_by: str
    people: tuple[people.PersonMention, ...]


@dataclass(frozen=True)
class Source:
    label: str   # 资料叫什么，如「会议」
    unit: str    # 量词，如「场」
    fetch: Callable[..., list[Appearance]]  # fetch(conn, projects, since, until, limit)，新的在前


_SOURCES: dict[str, Source] = {}


def register_source(kind: str, *, label: str, unit: str, fetch: Callable[..., list[Appearance]]) -> None:
    """A material type offers its filed items as history. Re-registering a kind replaces it."""
    _SOURCES[kind] = Source(label, unit, fetch)


@dataclass(frozen=True)
class Signal:
    weight: float
    kind: str                  # member | stakeholder | ledger | history | history_owner
    count: int = 0             # history: how many items
    source: Source | None = None

    def text(self, days: int) -> str:
        if self.kind == "member":
            return "项目成员"
        if self.kind == "stakeholder":
            return "项目干系人"
        if self.kind == "ledger":
            return "台账负责人"
        if self.kind == "history":
            return f"近 {days} 天 {self.count} {self.source.unit}该项目{self.source.label}"
        return f"该项目{self.source.label}里的负责人"


@dataclass(frozen=True)
class Evidence:
    name: str
    identity: str
    signal: Signal
    share: float
    shared: bool    # also related to another project

    def text(self, days: int) -> str:
        return self.signal.text(days) + ("（也在其他项目）" if self.shared else "")


@dataclass
class PeopleScore:
    days: int
    scores: dict[str, float] = field(default_factory=dict)
    exclusive: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    evidence: dict[str, list[Evidence]] = field(default_factory=lambda: defaultdict(list))
    people: list[dict] = field(default_factory=list)   # every person scored: name, role, side, status, related
    unresolved: list[str] = field(default_factory=list)  # named, but tied to none of the projects

    def ranked(self) -> list[tuple[str, float]]:
        return sorted(((p, s) for p, s in self.scores.items() if s > 0), key=lambda item: -item[1])

    def runner_up(self, project: str) -> float:
        return max((s for p, s in self.scores.items() if p != project), default=0.0)

    def decide(self, min_score: float, margin: float, min_people: int) -> str:
        """The leading project, only when it scores enough, leads by enough and has enough people of its own."""
        ranked = self.ranked()
        if not ranked:
            return ""
        top, best = ranked[0]
        runner = self.runner_up(top)
        if best < min_score or (runner > 0 and best < margin * runner) or len(self.exclusive[top]) < min_people:
            return ""
        return top

    def summary(self, project: str) -> str:
        """「李四（项目成员）、王五（近 180 天 3 场该项目会议）指向 719；其余项目最高 0.3 分」"""
        own = self.exclusive[project]
        named = {row.name: row for row in self.evidence[project]}
        shown = "、".join(f"{name[:NAME_CHARS]}（{named[name].text(self.days)}）" for name in own[:SUMMARY_NAMES])
        if len(own) > SUMMARY_NAMES:
            shown += f"等 {len(own)} 人"
        return f"{shown}指向 {project}；其余项目最高 {self.runner_up(project):.1f} 分"

    def hints(self, limit: int = 3) -> list[dict]:
        """The leading projects with their strongest reasons, for a model to weigh."""
        return [{"project": project, "score": round(score, 1),
                 "evidence": [f"{row.name[:NAME_CHARS]}：{row.text(self.days)}" for row in
                              sorted(self.evidence[project], key=lambda row: -row.share)[:HINT_EVIDENCE]]}
                for project, score in self.ranked()[:limit]]

    def detail(self) -> dict:
        """What the scoring saw, for the routing history (names only from the item itself)."""
        return {"scores": {p: round(s, 2) for p, s in self.ranked()},
                "exclusive": {p: names for p, names in self.exclusive.items() if names},
                "people": self.people, "unresolved": self.unresolved}


class Roster:
    """Who is related to which of the given projects, and how strongly (the best signal per person and project)."""

    def __init__(self, projects: Iterable[str], index: people.NameIndex, *, exclude: Iterable[str] = (),
                 days: int = 180):
        self.projects = list(dict.fromkeys(projects))
        self.index = index
        self.exclude = set(exclude)
        self.days = days
        self.signals: dict[str, dict[str, Signal]] = defaultdict(dict)  # identity -> project -> best signal

    def add(self, identity: str, project: str, signal: Signal) -> None:
        best = self.signals[identity].get(project)
        if best is None or signal.weight > best.weight:
            self.signals[identity][project] = signal

    def _add_history(self, source: Source, appearances: Iterable[Appearance]) -> None:
        attended, items, owned = defaultdict(float), defaultdict(int), defaultdict(float)
        for item in appearances:
            factor = WEAK_ROUTE if item.routed_by in WEAK_ROUTES else 1.0
            present: dict[str, bool] = {}
            for mention in people.merge_mentions(item.people):
                resolved = self.index.resolve(mention.name)
                if resolved.status in ("exact", "unknown"):  # no guessing between namesakes in history
                    identity = resolved.identities[0]
                    present[identity] = present.get(identity, False) or mention.presence != "owner"
            for identity, took_part in present.items():
                key = (identity, item.project)
                if took_part:
                    attended[key] += factor
                    items[key] += 1
                else:
                    owned[key] = max(owned[key], HISTORY_OWNER * factor)
        for (identity, project), count in attended.items():
            weight = min(HISTORY_MAX, HISTORY_FIRST * min(count, 1) + HISTORY_EACH * max(count - 1, 0))
            self.add(identity, project, Signal(weight, "history", items[(identity, project)], source))
        for (identity, project), weight in owned.items():
            self.add(identity, project, Signal(weight, "history_owner", 0, source))

    def score(self, mentions: Iterable[people.PersonMention]) -> PeopleScore:
        result = PeopleScore(self.days)
        for mention in people.merge_mentions(mentions):
            resolved = self.index.resolve(mention.name)
            candidates = [identity for identity in resolved.identities if identity not in self.exclude]
            if resolved.status == "none" or not candidates:
                continue  # no usable name, or the uploader
            if resolved.status in ("exact", "unknown"):
                identity = candidates[0]
            else:  # namesakes or a title form: count only when exactly one candidate is tied to these projects
                related = [candidate for candidate in candidates if self.signals.get(candidate)]
                identity = related[0] if len(related) == 1 else ""
            signals = self.signals.get(identity, {}) if identity else {}
            result.people.append({"name": mention.name, "role": mention.presence, "side": mention.side,
                                  "status": resolved.status, "related": bool(signals)})
            if not signals:
                result.unresolved.append(mention.name)
                continue
            k = max(1, sum(signal.weight >= RELATED for signal in signals.values()))
            factor = ROLE.get(mention.presence, ROLE["owner"]) * CONFIDENCE[resolved.status] / k
            for project, signal in signals.items():
                share = signal.weight * factor
                result.scores[project] = result.scores.get(project, 0.0) + share
                result.evidence[project].append(Evidence(mention.name, identity, signal, share, k > 1))
                if k == 1 and signal.weight >= EXCLUSIVE:
                    result.exclusive[project].append(mention.name)
        return result


def build(projects: Iterable[str], *, uploader: str = "", conn=None, index: people.NameIndex | None = None,
          today: date | None = None, days: int = 180) -> Roster:
    """Profiles of the given projects only: members, ledger owners, and people in their recent filed items.

    The uploader is left out of scoring, so «I attend all my meetings» decides nothing.
    """
    index = index or people.NameIndex.build(conn=conn)
    roster = Roster(projects, index, exclude={index.user_identity(uploader)} if uploader else (), days=days)
    if not roster.projects:
        return roster
    for project in roster.projects:
        for user in db.list_users(status="active", project=project, conn=conn):
            roster.add(index.user_identity(user["open_id"]), project, Signal(MEMBER, "member"))
        for row in db.list_project_people(project, conn=conn):
            if row["person_active"]:
                roster.add(f"p:{row['person_id']}", project, Signal(STAKEHOLDER, "stakeholder"))
    for row in db.project_owner_names(conn, roster.projects):
        resolved = index.resolve(row["owner"])
        if resolved.status == "exact":
            roster.add(resolved.identities[0], row["project"], Signal(LEDGER_OWNER, "ledger"))
    today = today or date.today()
    since = (today - timedelta(days=days)).isoformat()
    for source in _SOURCES.values():
        roster._add_history(source, source.fetch(conn, roster.projects, since, today.isoformat(), HISTORY_LIMIT))
    return roster
