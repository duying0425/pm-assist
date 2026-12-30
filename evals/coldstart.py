"""冷启动回放：假装一个项目刚创建，只给起步时的资料，跑一遍起草档案和基线建档，和标准答案比。

    python -m evals.coldstart                     # 合成项目（evals/fixtures/coldstart），真实模型
    python -m evals.coldstart --slow              # 慢节奏：草稿放了若干天才确认，期间又来了新资料
    python -m evals.coldstart --fill              # 查漏：台账里已经有一部分（gold.json 的 ledger），只该补没有的
    python -m evals.coldstart --case <目录>        # 真实项目：同样的目录结构，gold.json 由 PM 标注

真实模型要有 `.env` 里的模型网关密钥。全程在临时目录里跑：新建的数据库、复制过来的资料，不碰线上库和原件，
也不连飞书。PM 的动作固定为「全部接受、不改一个字」，量的是助手自己的水平，不是改过之后的结果。

目录里有 gold.json（格式见合成项目那份的 note）、materials/ 和可选的 late/。资料日期的认法与线上相同。
吸收方案的 `evals/absorb_replay.py`（题集、快照库、对比表）还没有做；做好后这里改为它的一个场景。
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import absorb  # noqa: E402
import bootstrap  # noqa: E402
import bootstrap_cards  # noqa: E402
import candidates  # noqa: E402
import db  # noqa: E402
import fact_kinds  # noqa: E402
import onboarding  # noqa: E402
import onboarding_steps  # noqa: E402,F401  (registers the checklist)
import project_profile  # noqa: E402
import projects  # noqa: E402
import sources  # noqa: E402
import templates  # noqa: E402
import workspace  # noqa: E402

CASE = HERE / "fixtures" / "coldstart"
ROOT = "/volume/eval/coldstart"
PM = "eval-pm"
CONTENT = ("title", "body", "owner", "person_name", "duty", "value")   # 会写进库的内容；出处和说明不算
# 指标 -> (名称, 下限)：方案「评测方法」定的门槛
FLOORS = {"profile_recall": ("档案必填栏目召回", 0.70), "people_precision": ("干系人准确率", 0.80),
          "milestone_recall": ("基线里程碑召回", 0.60), "milestone_precision": ("基线里程碑准确率", 0.70)}
FILL_FLOORS = {**FLOORS, "other_recall": ("风险和待办召回", 0.60)}     # 查漏就是为了找没记的事，漏多了也算没通过


@dataclass
class Report:
    floors: dict = field(default_factory=lambda: FLOORS)
    metrics: dict = field(default_factory=dict)
    missed: list[str] = field(default_factory=list)       # 标准答案里有、没提出来的
    extra: list[str] = field(default_factory=list)        # 提了、标准答案里没有的人和里程碑
    leaked: list[str] = field(default_factory=list)       # 不该出现的内容
    repeated: list[str] = field(default_factory=list)     # 查漏时把台账里已有的又提成新的
    updates: list[str] = field(default_factory=list)      # 给台账里已有的条目补的进展，只列出来给人看
    docs: list[str] = field(default_factory=list)
    calls: int = 0
    tokens: int = 0
    days: int = 1                                         # 按每天的调用上限，助手这边跨了几天
    baseline: int = 0
    error: str = ""

    def failures(self) -> list[str]:
        failed = [f"{label} {self.metrics[key]:.0%}，要求不低于 {floor:.0%}" for key, (label, floor) in self.floors.items()
                  if key in self.metrics and self.metrics[key] < floor]
        if self.leaked:
            failed.append("出现了不该有的内容：" + "、".join(self.leaked))
        if self.repeated:
            failed.append("台账里已有的又提了一遍：" + "、".join(self.repeated))
        if self.baseline > bootstrap_cards.BASELINE_ITEMS:
            failed.append(f"基线 {self.baseline} 条，超过 {bootstrap_cards.BASELINE_ITEMS} 条")
        return [self.error] if self.error else failed


def _has(text: str, wanted: list[list[str]]) -> bool:
    """几种写法里有一种的关键词全部出现。"""
    folded = "".join(text.split()).casefold()
    return any(all("".join(word.split()).casefold() in folded for word in words) for words in wanted)


def _content(payload: dict) -> str:
    return json.dumps([payload[key] for key in CONTENT if payload.get(key)], ensure_ascii=False)


def _kind(type_: str) -> str:
    """待办、里程碑各算一类，风险问题和依赖算一类。"""
    return "risk" if type_ in fact_kinds.RISKS else type_


def _share(part: int, whole: int) -> float:
    return part / whole if whole else 1.0


class _Replay:
    def __init__(self, case: Path, gold: dict, root: Path, model_call, slow: bool, fill: bool):
        self.case, self.gold, self.root, self.model_call, self.slow = case, gold, root, model_call, slow
        self.known = gold["ledger"] if fill else []       # 台账里已经有的，查漏时不该再提
        self.project = gold["project"]
        self.now = datetime.combine(date.fromisoformat(gold["today"]), time(10), db.SHANGHAI)
        self.report = Report(floors=FILL_FLOORS if fill else FLOORS)

    def clock(self, now: datetime | None = None) -> datetime:
        return (now or self.now).astimezone(timezone.utc)

    def copy(self, name: str) -> None:
        """把资料放进工作区；路径里有日期的按那天，其余按放进来的时间，都已经静置够久。"""
        source = self.case / name
        for path in sorted(source.rglob("*")) if source.is_dir() else ():
            if path.is_file():
                target = self.root / path.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
                stamp = (self.now - timedelta(hours=absorb.SETTLE_HOURS.get() + 1)).timestamp()
                os.utime(target, (stamp, stamp))

    def seed(self) -> None:
        db.init_db()
        db.upsert_user("eval-admin", name="管理员", role="super_admin", status="active")
        projects.create(self.project, created_by="eval-admin")
        db.upsert_user(PM, name=self.gold["pm"], role="pm", project=self.project, status="active")
        workspace.set_binding(db.get_user("eval-admin"), self.project, ROOT)
        if template := self.gold.get("template"):
            project_profile.save(self.project, templates.FIELD, template, actor=PM)
        for item in self.known:
            if item["type"] == "todo":
                db.add_todo(item["title"], owner=item.get("owner", ""), due_date=item.get("due", ""), project=self.project)
            else:
                db.add_fact(item["type"], item["title"], "", due_date=item.get("due", ""), project=self.project)
        if self.known:      # 台账是更早记的，不然资料都比台账旧，新进展会被「旧不盖新」挡掉
            stamp = f"{self.gold['ledger_updated']} 09:00:00"
            with closing(db.get_conn()) as conn, conn:
                for table in ("facts", "todos"):
                    conn.execute(f"UPDATE {table} SET updated_at=? WHERE project=?", (stamp, self.project))

    async def until_card(self) -> dict:
        """一直执行到要人确认、做完或出错；当天调用次数用完就过到第二天。"""
        while True:
            ran = await bootstrap.run_next(model_call=self.model_call, now=self.clock())
            run = bootstrap.latest(self.project)
            if run["status"] not in ("queued", "running"):
                if run["status"] == "failed":
                    raise ValueError(f"{bootstrap.PHASES[run['phase']]}没有成功：{run['error']}")
                return run
            if ran is None:
                self.now += timedelta(days=1)
                self.report.days += 1

    def accept(self, run: dict) -> None:
        """PM 原样提交这张卡。"""
        card = bootstrap.card(run, PM)
        value = next(value for value in _buttons(card) if value["action"] == f"bootstrap_{run['phase']}")
        answer = bootstrap.handle_card(value, {}, PM)["toast"]
        if answer["type"] != "success":
            raise ValueError(f"{bootstrap.PHASES[run['phase']]}的卡提交不了：{answer['content']}")

    async def go(self) -> Report:
        self.seed()
        self.copy("materials")
        sources.scan(self.project)
        bootstrap.start(self.project, PM, now=self.clock())
        if self.known:
            run = bootstrap.latest(self.project)
            db.update_bootstrap_run(run["id"], results={**run["results"], "filling": True})
        try:
            run = await self.until_card()
            while run["status"] == "waiting":
                if run["phase"] == "draft":
                    self.score_draft(bootstrap.proposed(run))
                    if self.slow:
                        self.now += timedelta(days=self.gold["late_days"])
                        self.copy("late")
                elif run["phase"] == "baseline":
                    self.score_baseline(bootstrap.proposed(run))
                self.accept(run)
                run = await self.until_card()
        except ValueError as exc:
            self.report.error = str(exc)
        run = bootstrap.latest(self.project)
        self.report.docs = [doc["ref"] for doc in bootstrap.selected(run)]
        for used in run["usage"].values():
            self.report.calls += used["calls"]
            self.report.tokens += used["prompt"] + used["completion"]
        for key in self.report.floors:
            self.report.metrics.setdefault(key, 0.0)      # 没走到的阶段按 0 算
        return self.report

    def check_leaks(self, rows: list[dict]) -> None:
        text = "\n".join(_content(row["payload"]) for row in rows)
        self.report.leaked += [word for word in self.gold.get("forbidden", []) if word in text]

    def score_draft(self, rows: list[dict]) -> None:
        report, found = self.report, {}
        for row in rows:
            if row["target_type"] == "profile":
                found.setdefault(row["payload"]["field"], []).append(_content(row["payload"]))
        wanted = [(key, words) for key, items in self.gold["profile"].items() for words in self._items(key, items)]
        hit = [(key, words) for key, words in wanted if _has("\n".join(found.get(key, [])), words)]
        report.metrics["profile_recall"] = _share(len(hit), len(wanted))
        report.missed += [f"档案·{project_profile.lookup(key).label}：{' / '.join(words[0])}"
                          for key, words in wanted if (key, words) not in hit]

        named = [(row["payload"]["person_name"], row["payload"]["role"]) for row in rows
                 if row["target_type"] == "project_person"]
        people = self.gold["people"]
        right = [(name, role) for name, role in named if name in people]
        report.metrics["people_precision"] = _share(len(right), len(named)) if named else 0.0
        report.metrics["people_recall"] = _share(len({name for name, _ in right}), len(people))
        report.metrics["role_accuracy"] = _share(sum(role in people[name] for name, role in right), len(right))
        report.extra += [f"干系人·{name}（{role}）" for name, role in named if name not in people]
        report.missed += [f"干系人·{name}" for name in people if name not in {name for name, _ in named}]
        self.check_leaks(rows)

    @staticmethod
    def _items(key: str, items: list[list[str]]) -> list[list[list[str]]]:
        """清单类栏目每条各算一项；单值栏目的几条是同一个值的几种写法，合起来算一项。"""
        return [[words] for words in items] if project_profile.lookup(key).kind in ("lines", "records") else [items]

    def score_baseline(self, rows: list[dict]) -> None:
        report, today = self.report, self.clock().astimezone(db.SHANGHAI).date().isoformat()
        wanted = [*self.gold["milestones"], *(self.gold.get("late_milestones", []) if self.slow else [])]
        report.updates += [f"{row['payload']['entity_title']}：{row['payload']['value']}" for row in rows
                           if row["op"] == "update"]
        rows = [row for row in rows if row["op"] == "add"]
        for item in self.known:
            report.repeated += [f"{item['title']}（提成「{row['payload']['title']}」）" for row in rows
                                if _kind(row["payload"].get("type") or "todo") == _kind(item["type"])
                                and _has(row["payload"]["title"], item["has"])]
        listed = {json.dumps(item["has"]) for item in self.known}
        wanted = [item for item in wanted if item["due"] >= today and json.dumps(item["has"]) not in listed]
        marks = [row["payload"] for row in rows if row["payload"].get("type") == "milestone"]

        def same(payload: dict, item: dict) -> bool:
            return payload.get("due_date") == item["due"] and _has(_content(payload), item["has"])

        hit = [item for item in wanted if any(same(payload, item) for payload in marks)]
        good = [payload for payload in marks if any(same(payload, item) for item in wanted)]
        report.metrics["milestone_recall"] = _share(len(hit), len(wanted))
        report.metrics["milestone_precision"] = _share(len(good), len(marks)) if marks else 0.0
        report.missed += [f"里程碑·{item['has'][0][0]}（{item['due']}）" for item in wanted if item not in hit]
        report.extra += [f"里程碑·{payload['title']}（{payload.get('due_date') or '无日期'}）" for payload in marks
                         if payload not in good]
        others = [_content(row["payload"]) for row in rows if row["payload"] not in marks]
        expected = [item for item in self.gold.get("other", []) if json.dumps(item["has"]) not in listed]
        found = [item for item in expected if any(_has(text, item["has"]) for text in others)]
        report.metrics["other_recall"] = _share(len(found), len(expected))
        report.missed += [f"风险或待办·{' '.join(item['has'][0])}" for item in expected if item not in found]
        report.baseline = len(rows)
        self.check_leaks(rows)


def _buttons(node) -> list[dict]:
    if isinstance(node, dict):
        if node.get("tag") == "button":
            return [node["behaviors"][0]["value"] if "behaviors" in node else node["value"]]
        return [value for child in node.values() for value in _buttons(child)]
    return [value for child in node for value in _buttons(child)] if isinstance(node, list) else []


async def replay(case: Path = CASE, *, model_call=None, slow: bool = False, fill: bool = False) -> Report:
    """在临时目录里跑一遍。model_call 缺省用线上同一个模型。"""
    gold = json.loads((case / "gold.json").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as stack:
        root = Path(tmp) / ROOT[1:]
        root.mkdir(parents=True)
        run = _Replay(case, gold, root, model_call, slow, fill)
        catalog = Path(tmp) / "roots.json"
        catalog.write_text(json.dumps({"roots": [ROOT]}), encoding="utf-8")
        stack.enter_context(patch.object(db, "DB_PATH", str(Path(tmp) / "eval.sqlite")))
        stack.enter_context(patch.multiple(workspace, NAS_FILESYSTEM=Path(tmp), CATALOG=catalog,
                                           mount_state=lambda directory: "可读"))
        stack.enter_context(patch.object(bootstrap, "NOTIFY", None))
        for module in (absorb, bootstrap, candidates, onboarding, sources):
            stack.enter_context(patch.object(module, "_now", run.clock))
        return await run.go()


def show(report: Report, title: str) -> str:
    names = {"people_recall": "干系人召回", "role_accuracy": "角色准确率", "other_recall": "风险和待办召回",
             **{key: f"{label}（≥{floor:.0%}）" for key, (label, floor) in report.floors.items()}}
    lines = [f"## {title}", "", "| 指标 | 结果 |", "|---|---|"]
    lines += [f"| {names[key]} | {value:.0%} |" for key, value in report.metrics.items()]
    lines += [f"| 基线条数 | {report.baseline} |", f"| 模型调用 | {report.calls} 次，{report.tokens} token |",
              f"| 按每日上限跨了几天 | {report.days} |", "", f"读的资料：{'、'.join(report.docs) or '无'}"]
    for label, rows in (("没提出来", report.missed), ("标准答案里没有", report.extra),
                        ("给已有条目补的进展", report.updates)):
        lines += ["", f"{label}：", *(f"- {row}" for row in rows)] if rows else []
    failed = report.failures()
    return "\n".join([*lines, "", "结论：" + ("未通过：" + "；".join(failed) if failed else "通过")])


async def main_async(args) -> int:
    case = Path(args.case).resolve()
    report = await replay(case, slow=args.slow, fill=args.fill)
    text = show(report, f"冷启动回放 · {case.name}{'（慢节奏）' if args.slow else ''}{'（查漏）' if args.fill else ''}")
    out = Path(args.out) / datetime.now().strftime("coldstart-%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.md").write_text(text + "\n", encoding="utf-8")
    print(f"{text}\n\n结果：{out}")
    return 1 if report.failures() else 0


def cli():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--case", default=str(CASE), help="资料和标准答案所在的目录，默认合成项目")
    parser.add_argument("--slow", action="store_true", help="草稿放了若干天才确认，期间放入 late/ 里的资料")
    parser.add_argument("--fill", action="store_true", help="台账里先放 gold.json 的 ledger，看能不能只补没有的")
    parser.add_argument("--out", default=str(HERE / "results"))
    sys.exit(asyncio.run(main_async(parser.parse_args())))


if __name__ == "__main__":
    cli()
