"""Assess every project on a copy of a backup database, to check the adoption types against what people think.

    python -m evals.adoption <备份库.db>              # 每个启用项目：类型、依据、现状、阶段猜测、从台账能起草哪些栏目
    python -m evals.adoption <备份库.db> --today 2026-12-16   # 按某一天评估（备份较旧时用）

No model is called. The database is copied into a temporary directory first; the backup and production are never
written. Workspaces are not mounted here, so "资料" counts what was registered when the backup was made.
The output holds real names and titles: keep it local.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import access  # noqa: E402
import adoption  # noqa: E402
import db  # noqa: E402
import project_profile  # noqa: E402


def report(now: datetime) -> list[str]:
    lines = []
    for record in db.list_projects(active_only=True):
        project = record["name"]
        if access.is_unbound(project):
            continue
        view = adoption.assess(project, now)
        draft = adoption.ledger_draft(project, view, now)
        fields = [project_profile.lookup(item["field"]).label for item in draft.proposals
                  if item["kind"] == "update_profile"]
        lines += [f"## {project}：{view.kind} {adoption.KINDS[view.kind].label}", f"依据：{view.reason}",
                  *(f"- {line}" for line in adoption.signal_lines(view.signals)),
                  *(f"- 可能缺：{line}" for line in view.gaps),
                  f"阶段猜测：{view.phase or '看不出来'}" + (f"（{view.phase_reason}）" if view.phase else ""),
                  f"能起草：{'、'.join(fields) or '没有档案栏目'}；干系人 {len(draft.proposals) - len(fields)} 位",
                  f"做法：{adoption.KINDS[view.kind].plan}", ""]
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("database", type=Path)
    parser.add_argument("--today", help="YYYY-MM-DD，默认今天")
    args = parser.parse_args()
    now = (datetime.strptime(args.today, "%Y-%m-%d").replace(hour=4, tzinfo=timezone.utc) if args.today
           else datetime.now(timezone.utc))
    if not args.database.is_file():
        parser.error(f"找不到备份库：{args.database}")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        db.DB_PATH = str(Path(folder) / "replay.db")
        shutil.copyfile(args.database, db.DB_PATH)
        db.init_db()
        print("\n".join(report(now)))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
