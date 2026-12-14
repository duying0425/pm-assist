"""Replay routing by participants on a copy of a backup database, to choose the thresholds.

    python -m evals.routing <备份库.db>            # 规则回放：覆盖率、准确率、错归清单、阈值对照、姓名统计
    python -m evals.routing <备份库.db> --names    # 另列出现 3 场以上但未登记的叫法（真实姓名，输出只留在本地）
    python -m evals.routing <备份库.db> --model    # 另对规则定不下来的会议各跑一次带线索、不带线索的真实模型分拣

The database is copied into a temporary directory first; the backup and production are never written.
Gold answers are meetings filed for a reliable reason (调用方指定、名称命中、人工分拣、/meeting move). They are
replayed in start order, each against profiles built from the people on record and the members and ledger
owners as they are now, and from meetings held on earlier days only, so a meeting never counts as its own
evidence. --model needs the production `.env` (model gateway key); it sets routing_people_mode to hint on the
copy so the clues are computed.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
import os
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import access  # noqa: E402
import db  # noqa: E402
import meetings  # noqa: E402  (registers meetings as a history source for roster)
import people  # noqa: E402
import roster  # noqa: E402
import routing  # noqa: E402

GOLD = frozenset({"explicit", "name", "manual", meetings.MOVE_COMMAND})
GRID = [(score, margin, size) for score in (1.0, 1.5, 2.0, 3.0) for margin in (1.5, 2.0, 3.0) for size in (1, 2)]
FREQUENT = 3  # a name in at least this many meetings, not on record, is worth registering


@dataclass
class Case:
    meeting_id: int
    project: str          # the gold answer
    uploader: str
    scope: list[str]
    item: routing.RoutingInput
    before: date          # profiles use history up to this day
    scored: roster.PeopleScore


def _day(card: dict) -> date:
    raw = card.get("day") or (card.get("start") or card.get("created_at") or "")[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return date.today()


def load() -> tuple[list[dict], list[Case]]:
    """Every meeting card, and the gold cases scored against history before each meeting."""
    with db.meeting_transaction() as conn:
        ids, _ = db.meeting_ids_and_source_count(conn)
    cards = [card for card in (meetings.card(meeting_id) for meeting_id in ids) if card]
    index = people.NameIndex.build()
    cases = []
    for card in sorted(cards, key=lambda c: (c.get("start") or "", c["id"])):
        if card["status"] != "active" or card["visibility"] != "project" or card["routed_by"] not in GOLD:
            continue
        uploader = db.get_user(card["uploader"]) if card.get("uploader") else None
        scope = access.intake_projects(uploader) if uploader else []
        item = meetings.routing_input(card)
        before = _day(card) - timedelta(days=1)
        board = roster.build(scope, uploader=card.get("uploader") or "", index=index, today=before,
                             days=routing.PEOPLE_LOOKBACK.get())
        cases.append(Case(card["id"], card["project"], card.get("uploader") or "", scope, item, before,
                          board.score(item.people)))
    return cards, cases


def thresholds() -> tuple[float, float, int]:
    return routing.PEOPLE_MIN_SCORE.get(), routing.PEOPLE_MARGIN.get(), routing.PEOPLE_MIN_PEOPLE.get()


def judge(cases: list[Case], limits: tuple[float, float, int]) -> dict:
    decided = [(case, choice) for case in cases if (choice := case.scored.decide(*limits))]
    wrong = [{"meeting": f"M{case.meeting_id}", "gold": case.project, "rule": choice,
              "reason": case.scored.summary(choice)} for case, choice in decided if choice != case.project]
    return {"thresholds": limits, "cases": len(cases), "decided": len(decided),
            "correct": len(decided) - len(wrong), "wrong": wrong}


def name_stats(cards: list[dict]) -> dict:
    """How the names in all meetings resolve, and the frequent ones that are not on record."""
    index = people.NameIndex.build()
    statuses, seen, shown = Counter(), defaultdict(set), {}
    for card in cards:
        for mention in people.merge_mentions(people.PersonMention(**row) for row in card["people"]):
            resolved = index.resolve(mention.name)
            if resolved.status == "none":
                continue
            statuses[resolved.status] += 1
            if resolved.status in ("unknown", "title"):
                key = people.normalize_name(mention.name).text
                seen[key].add(card["id"])
                shown.setdefault(key, (mention.name, resolved.status))
    frequent = sorted(((*shown[key], len(ids)) for key, ids in seen.items() if len(ids) >= FREQUENT),
                      key=lambda row: -row[2])
    return {"statuses": dict(statuses), "total": sum(statuses.values()), "frequent": frequent}


async def compare_model(cases: list[Case], limits: tuple[float, float, int], *, model_call=None) -> dict:
    """Real routing model on the cases the rule leaves open: without and with the people clues."""
    db.set_setting("routing_people_mode", "hint")  # on the copy: people_view computes clues only in hint/on
    projects = db.list_projects()
    open_cases = [case for case in cases if not case.scored.decide(*limits) and case.scope and case.item.people]
    result = {"cases": len(open_cases), "plain": Counter(), "clues": Counter()}
    for case in open_cases:
        offered = [p for p in projects if p["name"] in case.scope]
        view = routing.people_view(case.item, case.scope, case.uploader, today=case.before)
        for variant, clues in (("plain", None), ("clues", view)):
            route = await routing.classify_with_model(case.item, offered, model_call=model_call, view=clues)
            result[variant]["high"] += route.routed_by == "model"
            result[variant]["correct"] += route.routed_by == "model" and route.project == case.project
    return result


def _pct(part: int, whole: int) -> str:
    return f"{part}/{whole}（{100 * part / whole:.0f}%）" if whole else f"{part}/0"


def report(cards: list[dict], cases: list[Case], *, names: bool = False, model: dict | None = None) -> str:
    limits = thresholds()
    default = judge(cases, limits)
    with_people = sum(1 for case in cases if case.item.people)
    leading = [case.scored.ranked()[0][0] for case in cases if case.scored.ranked()]
    right = sum(project == case.project for project, case in
                zip(leading, (case for case in cases if case.scored.ranked())))
    lines = [
        f"会议 {len(cards)} 场；可作标准答案的 {len(cases)} 场（其中有提到人的 {with_people} 场）",
        f"有项目得分的 {_pct(len(leading), len(cases))}；得分第一的项目正确 {_pct(right, len(leading))}"
        "（不论阈值，即交给模型的线索有多准）",
        "",
        f"== 当前阈值：最低得分 {limits[0]}、领先倍数 {limits[1]}、专属人数 {limits[2]}",
        f"覆盖率 {_pct(default['decided'], len(cases))}，准确率 {_pct(default['correct'], default['decided'])}",
    ]
    if default["wrong"]:
        lines.append("错归：")
        lines += [f"  {row['meeting']}  正确 {row['gold']}  规则 {row['rule']}  依据：{row['reason']}"
                  for row in default["wrong"]]
    lines += ["", "== 阈值对照（最低得分 / 领先倍数 / 专属人数 → 覆盖率、准确率）"]
    for limit in GRID:
        row = judge(cases, limit)
        mark = "  ← 当前" if limit == limits else ""
        lines.append(f"  {limit[0]:>4} / {limit[1]:>3} / {limit[2]}   覆盖 {_pct(row['decided'], len(cases))}"
                     f"   准确 {_pct(row['correct'], row['decided'])}{mark}")
    stats = name_stats(cards)
    total = stats["total"]
    counts = stats["statuses"]
    lines += ["", f"== 姓名（每场去重后 {total} 人次）",
              f"  已登记 {_pct(counts.get('exact', 0), total)}，同名 {_pct(counts.get('ambiguous', 0), total)}，"
              f"称谓 {_pct(counts.get('title', 0), total)}，未登记 {_pct(counts.get('unknown', 0), total)}",
              f"  出现 {FREQUENT} 场以上、未能唯一对上人员的叫法：{len(stats['frequent'])} 个"
              + ("" if names else "（加 --names 列出）")]
    if names:
        lines += [f"    {count} 场  {name}（{'称谓' if status == 'title' else '未登记'}）"
                  for name, status, count in stats["frequent"]]
    if model is not None:
        n = model["cases"]
        lines += ["", f"== 模型（规则定不下来的 {n} 场）"]
        for variant, label in (("plain", "不带线索"), ("clues", "带线索")):
            row = model[variant]
            lines.append(f"  {label}：高把握 {_pct(row['high'], n)}，其中正确 {_pct(row['correct'], row['high'])}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("database", help="备份库路径（会先拷贝，不改原文件）")
    parser.add_argument("--names", action="store_true", help="列出出现 3 场以上但未登记的叫法")
    parser.add_argument("--model", action="store_true", help="对规则定不下来的会议跑真实模型（需要生产 .env）")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        copy = Path(tmp) / "replay.db"
        shutil.copyfile(args.database, copy)
        db.DB_PATH = str(copy)
        db.init_db()
        cards, cases = load()
        model = None
        if args.model:
            os.chdir(ROOT)
            model = asyncio.run(compare_model(cases, thresholds()))
        print(report(cards, cases, names=args.names, model=model))


if __name__ == "__main__":
    main()
