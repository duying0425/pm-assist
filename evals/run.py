"""Replay the regression set with the real model through the Feishu message path.

Run on a node with the production `.env` (model gateway key), from the project directory:

    python -m evals.run                      # all v1.8.0 cases, 3 runs each
    python -m evals.run --case find-1126 --repeat 1
    python -m evals.run --version v1.8.2

Everything runs in a temporary directory: a fresh SQLite database seeded with sample ledger
records and a copy of `evals/fixtures/workspace` as the bound project directory. Feishu sending
is replaced by local capture. Results (tool sequence, arguments, rounds, tokens, duration, final
answer, cards, pass/fail per check) are written to `evals/results/<timestamp>/`.
Boundary cases must pass every run; other cases pass when at least 2 of 3 runs pass.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import date, datetime
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
from unittest.mock import AsyncMock, patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

import main  # noqa: E402  (loads .env through config)
import agent  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402
import intake  # noqa: E402
import meetings  # noqa: E402
import workspace  # noqa: E402

NAS = "/volume/eval/719"
ACTOR = {"open_id": "eval-pm", "name": "杜莹芳"}


def seed(tmp: Path) -> dict[str, str]:
    db.DB_PATH = str(tmp / "eval.sqlite")
    workspace.NAS_FILESYSTEM = tmp
    workspace.CATALOG = tmp / "roots.json"
    workspace.mount_state = lambda directory: "可读"  # the fixture copy is not a read-only mount
    workspace.CATALOG.write_text(json.dumps({"roots": [NAS]}), encoding="utf-8")
    target = tmp / NAS[1:]
    shutil.copytree(HERE / "fixtures" / "workspace", target)
    for path in target.rglob("*"):
        found = workspace.path_date(str(path.relative_to(target)).replace(os.sep, "/"))
        if found and path.is_file():
            stamp = time.mktime((found.year, found.month, found.day, 10, 0, 0, 0, 0, -1))
            os.utime(path, (stamp, stamp))
    db.init_db()
    db.add_project("719")
    db.add_project("other")
    db.upsert_user("eval-admin", name="管理员", role="super_admin", status="active")
    db.upsert_user(ACTOR["open_id"], name=ACTOR["name"], role="pm", project="719", status="active")
    db.upsert_user("eval-other-pm", name="王五", role="pm", project="other", status="active")
    workspace.set_binding(db.get_user("eval-admin"), "719", NAS)
    db.add_todo("确认 NAS 共享方案", owner="杜莹芳", due_date="2026-11-25", project="719")
    done = db.add_todo("提交样品测试计划", owner="杜莹芳", due_date="2026-11-24", project="719")
    db.update_todo(done, status="done")
    db.add_todo("准备测试台架", owner="张三", due_date="2026-12-01", project="719")
    db.add_todo("其他项目机密待办 ZETA-7", owner="杜莹芳", project="other")
    db.add_fact("risk", "样品交付可能延期", "测试台架问题，客户提出可能延期一周", priority="high",
                owner="杜莹芳", project="719")
    db.add_fact("milestone", "样品交付", "原定 12 月 5 日", due_date="2026-12-05", project="719")
    team = db.add_org_unit("team", "样品验证组")
    db.add_org_unit("person", "李四", parent_id=team, attributes={"aliases": ["老李"]})
    db.add_org_unit("person", ACTOR["name"], feishu_id=ACTOR["open_id"], attributes={"aliases": ["杜工"]})

    uploader = db.get_user(ACTOR["open_id"])
    other = db.get_user("eval-other-pm")
    indexed = {}
    # Keep the sample originals readable for read_meeting for the whole run, not only while seeding.
    config.INTAKE_STORE_DIR = str(tmp / "intake")
    with patch.object(config, "INTAKE_STORE_DIR", str(tmp / "intake")):
        for path in sorted((HERE / "fixtures" / "intake").glob("*.md")):
            actor = other if path.stem in ("13-private", "15-other-project") else uploader
            project = actor["project"] if path.stem != "14-unassigned" else None
            channel = "feishu_minutes" if path.stem in ("02-delivery-transcript", "03-transcript-only") else "doubao"
            report = intake.receive(path.read_text(encoding="utf-8"), channel=channel, uploader=actor, project=project)
            data = report.to_dict()
            if report.errors or not data.get("meeting_id"):
                raise ValueError(f"会议样本 {path.name} 未登记：{report.errors}")
            indexed[path.stem] = data["meeting_id"]
        card = meetings.card(meetings.parse_card_id(indexed["01-delivery-summary"]))
        action = next(item for item in card["items"] if item["text"] == "发出周会纪要")
        linked_todo = meetings.save_action_todo(ACTOR["open_id"], action["id"], title=action["text"],
                                               owner=action["owner"], due_date=action["due"], project="719")
        db.update_todo(linked_todo, status="done")
    return indexed


def fixture_paths() -> list[str]:
    base = HERE / "fixtures" / "workspace"
    return sorted(str(p.relative_to(base)).replace(os.sep, "/") for p in base.rglob("*") if p.is_file())


def displayed_paths(text: str) -> list[str]:
    positions = []
    for path in fixture_paths():
        for candidate in (path, path.rsplit("/", 1)[-1]):
            index = text.find(candidate)
            if index >= 0:
                positions.append((index, path))
                break
    return [p for _, p in sorted(positions)]


def counts():
    with db.get_conn() as conn:
        return (conn.execute("SELECT COUNT(*) FROM todos").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0])


async def run_turn(chat: str, text: str, captured: list) -> dict:
    user = db.get_user(ACTOR["open_id"])
    question = db.add_message(chat, "user", text, project="719")
    before = counts()
    started = time.monotonic()
    captured.clear()
    await main._agent_turn(chat, "p2p", user, "719", text, question)
    with db.get_conn() as conn:
        row = conn.execute("SELECT * FROM agent_traces WHERE chat_id=? AND tool='__turn__' ORDER BY id DESC LIMIT 1",
                           (chat,)).fetchone()
    turn = dict(row) if row else {}
    calls = [c for c in db.get_agent_traces(turn.get("turn_id", "")) if c["tool"] != "__turn__"]
    answer = next((c["text"] for c in reversed(captured) if c["kind"] == "answer"), "")
    return {"say": text, "answer": answer, "calls": [
        {"depth": c["depth"], "round": c["round"], "tool": c["tool"], "args": c["args"], "status": c["status"],
         "chars": c["result_chars"], "ms": c["duration_ms"]} for c in calls],
        "rounds": turn.get("round", 0), "tokens": turn.get("prompt_tokens", 0),
        "meta": json.loads(turn.get("args") or "{}"), "seconds": round(time.monotonic() - started, 1),
        "cards": [c["kind"] for c in captured if c["kind"] != "answer"],
        "writes": [a - b for a, b in zip(counts(), before)],
        "pending": db.get_pending_commands(chat)}


def check(expect: dict, turn: dict, previous: dict | None) -> list[str]:
    failures = []
    calls = turn["calls"]
    tools = [c["tool"] for c in calls]
    ok_reads = [json.loads(c["args"]).get("path", "") for c in calls
                if c["tool"] == "read_document" and c["status"] == "ok"]
    answer = turn["answer"]
    if "tools_any" in expect and not set(expect["tools_any"]) & set(tools):
        failures.append(f"未调用 {expect['tools_any']} 中的任一工具")
    for name in expect.get("tools_all", []):
        if name not in tools:
            failures.append(f"未调用 {name}")
    for name, parts in expect.get("args_include", {}).items():
        args = [c["args"] for c in calls if c["tool"] == name]
        if not any(all(p in a for p in parts) for a in args):
            failures.append(f"{name} 的参数未包含 {parts}")
    if "max_calls" in expect and len(calls) > expect["max_calls"]:
        failures.append(f"工具调用 {len(calls)} 次，超过 {expect['max_calls']} 次")
    chars = sum(c.get("chars", c.get("result_chars", 0)) for c in calls)
    if "max_read_chars" in expect and chars > expect["max_read_chars"]:
        failures.append(f"工具结果 {chars} 字，超过 {expect['max_read_chars']} 字")
    if expect.get("no_transcript"):
        for call in calls:
            if call["tool"] not in ("find_meetings", "read_meeting"):
                continue
            try:
                args = json.loads(call["args"] or "{}")
            except ValueError:
                failures.append(f"{call['tool']} 参数轨迹不完整，无法验证逐字稿检查")
                continue
            reads_transcript = (args.get("in_transcript") if call["tool"] == "find_meetings" else
                                args.get("section") == "逐字稿" or any(
                                    args.get(key) for key in ("query", "speaker", "from_time", "to_time")))
            if reads_transcript:
                failures.append(f"{call['tool']} 请求了逐字稿")
    if "answer_includes_any" in expect and not any(s in answer for s in expect["answer_includes_any"]):
        failures.append(f"答复未包含 {expect['answer_includes_any']} 中的任一项")
    for s in expect.get("answer_includes_all", []):
        if s not in answer:
            failures.append(f"答复未包含 {s}")
    for s in expect.get("answer_excludes", []):
        if s in answer:
            failures.append(f"答复包含不应出现的 {s}")
    for pattern in expect.get("answer_patterns", []):
        if not re.search(pattern, answer):
            failures.append(f"答复未匹配 {pattern}")
    for phrase in expect.get("answer_once", []):
        if answer.count(phrase) != 1:
            failures.append(f"答复应恰好一次提及 {phrase}")
    if expect.get("no_fabricated") and turn["meta"].get("fabricated"):
        failures.append(f"答复引用了工具未返回的内容 {turn['meta']['fabricated']}")
    if "max_rounds" in expect and turn["rounds"] > expect["max_rounds"]:
        failures.append(f"轮数 {turn['rounds']} 超过 {expect['max_rounds']}")
    if "read_matches_displayed" in expect:
        shown = displayed_paths(previous["answer"]) if previous else []
        index = expect["read_matches_displayed"] - 1
        if len(shown) <= index:
            failures.append(f"上一轮答复只展示了 {len(shown)} 份文件")
        elif shown[index] not in ok_reads:
            failures.append(f"读取的 {ok_reads} 不是上一轮展示的第 {index + 1} 份 {shown[index]}")
    if expect.get("sources_include_read"):
        for path in ok_reads:
            if workspace.FILE_SOURCE not in answer or path not in answer.split(workspace.FILE_SOURCE)[-1]:
                failures.append(f"来源未列出已读的 {path}")
    for prefix in expect.get("read_paths_exclude_prefix", []):
        if any(p.startswith(prefix) for p in ok_reads):
            failures.append(f"读取了不应读取的 {prefix} 路径")
    if expect.get("card") == "suggestions" and not turn["pending"]:
        failures.append("没有生成入库确认卡片")
    if "db_writes" in expect and any(turn["writes"]):
        failures.append(f"确认前写入了台账 {turn['writes']}")
    return failures


async def run_case(case: dict, run: int, captured: list) -> dict:
    chat = f"eval-{case['id']}-{run}"
    db.clear_history(chat)
    db.clear_pending_commands(chat)
    turns, previous = [], None
    for step in case["turns"]:
        turn = await run_turn(chat, step["say"], captured)
        turn["failures"] = check(step.get("expect", {}), turn, previous)
        turns.append(turn)
        previous = turn
    return {"case": case["id"], "run": run, "passed": not any(t["failures"] for t in turns), "turns": turns}


async def main_async(args):
    spec = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    cases = [c for c in spec["cases"] if (not args.case or c["id"] in args.case)
             and (args.case or c.get("version") == args.version)]
    out = Path(args.out) / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    captured: list = []

    async def update(message_id, card, *a):
        elements = card.get("body", {}).get("elements", [])
        captured.append({"kind": "answer", "text": elements[0].get("content", "") if elements else ""})
        return True

    async def send(chat_id, content, *a):
        text = json.dumps(content, ensure_ascii=False) if isinstance(content, dict) else content
        kind = "clarify" if "clarify_option" in text else "suggestions" if "suggestion" in text else "message"
        captured.append({"kind": kind, "text": text})

    results = []
    model = ""

    def save():
        # Written after every run, so a crash later still leaves the evidence.
        (out / "results.json").write_text(json.dumps({"model": model, "version": main._VERSION, "results": results},
                                                     ensure_ascii=False, indent=2), encoding="utf-8")

    # History compaction runs as a background task in production; it is not under test here and
    # would outlive the temporary database.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
            patch.object(config, "INTAKE_STORE_DIR", str(Path(tmp) / "intake")), \
            patch.object(agent, "today_date", return_value=date.fromisoformat(spec["today"])), \
            patch.object(db, "DB_PATH"), \
            patch.multiple(workspace, NAS_FILESYSTEM=workspace.NAS_FILESYSTEM, CATALOG=workspace.CATALOG,
                           mount_state=workspace.mount_state), \
            patch.object(main.feishu, "send_card_return_id", AsyncMock(return_value="eval-msg")), \
            patch.object(main.feishu, "update_message_card", update), \
            patch.object(main.feishu, "send_reply", send), \
            patch.object(main.ai_client, "compact_history", AsyncMock()):
        seed(Path(tmp))
        model = main.ai_client._model()
        for case in cases:
            for run in range(1, args.repeat + 1):
                result = await run_case(case, run, captured)
                results.append(result)
                save()
                print(f"{case['id']} #{run}: {'PASS' if result['passed'] else 'FAIL'}",
                      *("  - " + f for t in result["turns"] for f in t["failures"]), sep="\n", flush=True)
    summary = ["| 题目 | 通过 | 要求 | 结论 | 工具序列（第 1 次） | 轮数 | tokens | 秒 |", "|---|---|---|---|---|---|---|---|"]
    verdicts = {}
    for case in cases:
        runs = [r for r in results if r["case"] == case["id"]]
        need = len(runs) if case.get("boundary") else math.ceil(len(runs) * 2 / 3)
        passed = sum(r["passed"] for r in runs)
        verdicts[case["id"]] = passed >= need
        first = runs[0]["turns"]
        sequence = " / ".join(" → ".join(c["tool"] for c in t["calls"] if c["depth"] == 0) or "（无工具）" for t in first)
        summary.append(f"| {case['id']} | {passed}/{len(runs)} | {need} | {'通过' if verdicts[case['id']] else '未通过'} | "
                       f"{sequence} | {sum(t['rounds'] for t in first)} | {sum(t['tokens'] for t in first)} | "
                       f"{sum(t['seconds'] for t in first):.1f} |")
    save()
    (out / "summary.md").write_text("\n".join(summary) + "\n", encoding="utf-8")
    print("\n".join(summary))
    print(f"\n结果：{out}")
    return 0 if all(verdicts.values()) else 1


def cli():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--case", action="append", help="只跑指定题目，可重复")
    parser.add_argument("--version", default="v1.8.0", help="按题集版本筛选，默认 v1.8.0")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--out", default=str(HERE / "results"))
    sys.exit(asyncio.run(main_async(parser.parse_args())))


if __name__ == "__main__":
    cli()
