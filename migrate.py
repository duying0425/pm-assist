"""表结构迁移的命令行（db.MIGRATIONS）。服务启动时 db.init_db 自动执行没做过的迁移；这里只用来查看和回滚。

    python migrate.py list            列出迁移和是否已执行
    python migrate.py down <名字>      撤回这个迁移和它之后的迁移（回滚到旧版本前，在停服状态下执行）

在服务的工作目录下执行（db.DB_PATH，即 pm_assist.db）。撤回前请先备份数据库文件。
"""
from __future__ import annotations

import sys

import db


def main(argv: list[str]) -> int:
    if argv[:1] == ["list"] or not argv:
        done = set(db.applied_migrations())
        for name, *_ in db.MIGRATIONS:
            print(f"{'✓' if name in done else ' '} {name}")
        return 0
    if argv[0] == "down" and len(argv) == 2:
        try:
            db.revert_migration(argv[1])
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        print(f"已撤回 {argv[1]} 及之后的迁移")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
