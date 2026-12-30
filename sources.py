"""温故知新第 2 阶段（2a）：资料登记、每日扫描和读取器注册表（docs/项目自动化/温故知新.md 第 2、5、6 节）。

不调模型。每天扫一遍已绑定且允许模型读取的项目工作区，把 Markdown 和 txt 登记进 `source_items`：
每份资料按读取器切成章节或段落，记下每段的指纹和字数。指纹忽略空白、标点和符号，所以只改排版
不算改动。2b 吸收后把当时的指纹写进 `absorbed_segments`；当前指纹不在其中的段落就是待吸收的新增
或改动内容，长期追加的文件只读新增部分。

读到哪些文件仍由 workspace 决定（路径校验、系统目录、敏感排除）；`absorb_skips` 只把资料留在吸收
之外，对话里照样能读。扫描在线程里运行，写库按批提交。

无感支持的项目（v1.36.0，「只要放进工作区就读」）：聊天导出按每条消息自己的日期切段，只登记最近 absorb_recent_days 天的；
第一次扫描以后放进来的资料，不管写的是哪天的都读，换个位置或复制一份不算新的。Word、Excel、PowerPoint、PDF（office.py，
v1.37.0）第一次登记时已有的只记下段落、不补读，以后新放进来的和改过的段落才读；同目录有同名 Markdown 的不登记，那是同一份。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import logging
from pathlib import PurePosixPath
import posixpath
import re
from types import SimpleNamespace
from typing import Callable
import unicodedata

import access
import db
import office
import people
import quiet
import settings
import workspace

log = logging.getLogger(__name__)

SCAN_SECONDS = settings.define(
    "source_scan_seconds", group="资料与收件", label="资料扫描时长上限", kind="float", default=120, minimum=10,
    maximum=3600, unit="秒", description="每个项目一次资料扫描（每天 06:30 和 /absorb scan）的最长时长；"
                                         "超时本次算不完整，不会把没扫到的文件标为删除。")
SCAN_ENTRIES = settings.define(
    "source_scan_entries", group="资料与收件", label="资料扫描条目上限", kind="int", default=200000, minimum=1000,
    maximum=5000000, unit="条", description="一次扫描最多检查的文件和目录条数，超出同样算不完整。")

RECENT_DAYS = settings.define(
    "absorb_recent_days", group="资料吸收", label="首次建档天数", kind="int", default=30, minimum=1, maximum=3650,
    unit="天", description="从没吸收过的资料，只自动吸收资料日期在最近这些天内的；更早的算历史资料，"
                          "用 /absorb run 项目 目录 点名时才读。")

FILE = "file"
SEGMENT_CHARS = 3000            # 一段的上限；长章节和 txt 按内容切分，局部改动只影响附近一两段
_SEGMENT_MIN = 500
_BATCH = 200                    # 每个写事务登记的文件数（NAS 上每次提交都要落盘）
_STAMP = "%Y-%m-%d %H:%M:%S"    # 与 SQLite CURRENT_TIMESTAMP 相同（UTC）


# ── 读取器注册表 ───────────────────────────────────────────────

@dataclass(frozen=True)
class Segment:
    locator: str  # 标题路径和行号，2b 引用出处用
    text: str
    day: str = ""  # 这一段自己的日期（聊天按消息的日期）；空的按整份资料的日期


_readers: dict[str, Callable[[str], list[Segment]]] = {}


def register_reader(suffixes: tuple[str, ...], read: Callable[[str], list[Segment]]) -> None:
    """A material type adds one reader (text → segments with locators); the scan and absorption stay the same."""
    for suffix in suffixes:
        _readers[suffix.casefold()] = read


def reader_for(relative: str) -> Callable[[str], list[Segment]] | None:
    return _readers.get(PurePosixPath(relative).suffix.casefold())


def readable(project: str, relative: str) -> bool:
    """这个项目读不读这种文件：Word 这类只有无感支持的项目读。"""
    return reader_for(relative) is not None and (not office.supported(relative) or quiet.enabled(project))


def _chunks(lines: list[tuple[int, str]], label: str) -> list[Segment]:
    """Content-defined cuts: a segment ends after a line whose hash picks it (once past the minimum) or at the
    size limit, so inserting text only changes the segments around it, not every later one."""
    out, current, size = [], [], 0

    def flush():
        if current:
            body = "\n".join(text for _, text in current).strip()
            if body:
                where = f"L{current[0][0]}-{current[-1][0]}"
                out.append(Segment(f"{label} · {where}" if label else where, body))
            current.clear()

    for number, text in lines:
        current.append((number, text))
        size += len(text) + 1
        picked = size >= _SEGMENT_MIN and hashlib.sha1(text.encode()).digest()[0] % 8 == 0
        if picked or size >= SEGMENT_CHARS:
            flush()
            size = 0
    flush()
    return out


_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


def markdown_segments(text: str) -> list[Segment]:
    """One segment per heading section (the heading line included); long sections are cut by content."""
    sections, path, lines, fenced = [], [], [], False
    for number, line in enumerate(text.splitlines(), 1):
        if _FENCE.match(line):
            fenced = not fenced
        heading = None if fenced else _HEADING.match(line)
        if heading:
            sections.append((path, lines))
            level = len(heading[1])
            path = [(lv, title) for lv, title in path if lv < level] + [(level, heading[2])]
            lines = []
        lines.append((number, line))
    sections.append((path, lines))
    out = []
    for path, lines in sections:
        out.extend(_chunks(lines, " / ".join(title for _, title in path) or "开头"))
    return out


# 微信导出：「**张三** 2026-12-29 09:05」一行，下面是这条消息
CHAT_HEAD = re.compile(r"^\*\*(?P<who>[^*\n]{1,60})\*\* (?P<at>\d{4}-\d{2}-\d{2} \d{1,2}:\d{2})(?::\d{2})?\s*$", re.M)
CHAT_SYSTEM = "系统"
_CHAT_ASSET = re.compile(r"\]\([^)\n]*_assets/[^)\n]*\)")       # 附件链接只留名字


def chat_segments(text: str) -> list[Segment]:
    """聊天导出按天切段，一条消息一行「张三 09:05：……」；不是聊天导出时为空。"""
    heads, number, last = list(CHAT_HEAD.finditer(text)), 1, 0
    if len(heads) < 2:
        return []
    days: dict[str, list[tuple[int, str]]] = {}
    for head, following in zip(heads, [*heads[1:], None]):
        number, last = number + text.count("\n", last, head.start()), head.start()
        body = " ".join(_CHAT_ASSET.sub("]", text[head.end():following.start() if following else len(text)]).split())
        if body and head["who"].strip() != CHAT_SYSTEM:
            day, clock = head["at"].split(" ")
            days.setdefault(day, []).append((number, f"{head['who'].strip()} {clock}：{body}"))
    return [Segment(f"{day} · {piece.locator}", piece.text, day) for day, lines in days.items() for piece in _chunks(lines, "")]


# 录音转写：「## 00:01:24 张三」一行，下面是这个人说的话
SPOKEN_HEAD = re.compile(r"^#{1,6} \d{1,2}:\d{2}(?::\d{2})? \S", re.M)


def text_segments(text: str) -> list[Segment]:
    return _chunks(list(enumerate(text.splitlines(), 1)), "")


register_reader((".md", ".markdown"), markdown_segments)
register_reader((".txt",), text_segments)
register_reader(office.SUFFIXES, markdown_segments)


def read_segments(project: str, relative: str, text: str, *, everything: bool = False) -> list[Segment]:
    """一份资料的段落。聊天里太早的消息不要，免得把几个月前说的当成新事（everything 时全要）。"""
    chat = chat_segments(text) if quiet.enabled(project) and relative.casefold().endswith((".md", ".markdown", ".txt")) else []
    if not chat:
        return reader_for(relative)(text)
    cutoff = (_now().astimezone(db.SHANGHAI).date() - timedelta(days=RECENT_DAYS.get())).isoformat()
    return [piece for piece in chat if everything or piece.day >= cutoff]


def fingerprint(text: str) -> tuple[str, int]:
    """(指纹, 有效字数)。忽略空白、标点、符号和大小写：只改排版不算改动。"""
    kept = "".join(ch for ch in unicodedata.normalize("NFKC", text).casefold()
                   if unicodedata.category(ch)[0] not in "PSZC")
    return (hashlib.sha1(kept.encode()).hexdigest()[:12], len(kept)) if kept else ("", 0)


# ── 资料日期 ───────────────────────────────────────────────────

_TEXT_DATE = re.compile(r"(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")


def material_date(relative: str, text: str, mtime: float, today: date) -> date:
    """路径里写的日期优先，其次正文开头的日期，最后才用修改时间。"""
    found = workspace.path_date(posixpath.splitext(relative)[0], today)  # 「周报/1126.md」也认得出 11-26
    if found:
        return found
    for match in _TEXT_DATE.finditer(text[:500]):
        try:
            found = date(int(match[1]), int(match[2]), int(match[3]))
        except ValueError:
            continue
        if found <= today + timedelta(days=31):
            return found
    return datetime.fromtimestamp(mtime, db.SHANGHAI).date()


# ── 扫描 ───────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime(_STAMP)


def _default_owner(project: str) -> str:
    """未指定资料作者时：项目只有一位 PM 或管理员，就算这个人写的；否则不认定（资料里的「我」留空）。"""
    staff = access.project_staff(project)
    return staff[0]["open_id"] if len(staff) == 1 else ""


def _read(scope, relative: str, info, today: date) -> dict:
    fields = {"size": info.st_size, "mtime": info.st_mtime, "error": "", "status": "active"}
    try:
        data = workspace.read_bytes(scope, relative)
        text = workspace.extract_text(relative, data)
    except workspace.WorkspaceError as exc:
        return {**fields, "status": "error", "error": str(exc)[:200], "hash": "", "segments": []}
    found = read_segments(scope.project["name"], relative, text)
    pieces = [fingerprint(piece.text) for piece in found]
    latest = max((piece.day for piece in found), default="")
    return {**fields, "hash": content_hash(relative, data, text), "segments": [[sha, n] for sha, n in pieces if sha],
            "source_date": latest or material_date(relative, text, info.st_mtime, today).isoformat()}


def only_registered(item: dict) -> bool:
    """第一次登记时就有的 Word 这类：只记下了段落（PDF 连段落也没取），没有真的读过。"""
    return (item["status"] == "active" and office.supported(item["ref"]) and not item["extractor_version"]
            and bool(item["absorbed_segments"] or not item["segments"] and not item["hash"]))


def same_version(item: dict | None, size: int, mtime: float) -> bool:
    """登记的还是这个版本。两种取时间的办法，末位可能差一点点。"""
    return bool(item) and item["size"] == size and abs(item["mtime"] - mtime) < 0.001


def refresh(project: str, refs: list[str]) -> None:
    """只登记这几份（刚放进来、刚改过，还没轮到下一次扫描的），不走一遍整个工作区。"""
    scope, known = workspace.service_scope(project), {item["ref"]: item for item in db.list_source_items(project)}
    if any(map(office.supported, refs)) and not any(map(office.supported, known)):
        scan(project)           # 还没登记过 Word 这类：先整个登记一遍，分得清哪些是早就有的
        return
    now, owner = _now(), scope.owner or _default_owner(project)
    for ref in refs:
        item = known.get(ref)
        if not readable(project, ref) or workspace.is_excluded(ref, scope.absorb_skips):
            continue
        try:
            identity = workspace.file_identity(scope, ref)
        except workspace.WorkspaceError:
            continue
        info = SimpleNamespace(st_size=identity[3], st_mtime=identity[2] / 1e9)
        if item and item["status"] in ("active", "error") and same_version(item, info.st_size, info.st_mtime):
            continue
        fields = _read(scope, ref, info, now.astimezone(db.SHANGHAI).date())
        fields.update(scanned_at=_stamp(now), changed_at=_stamp(now), author=owner)
        with db.transaction(write=True) as conn:
            db.save_source_item(conn, project, FILE, ref, **fields, **({} if item else {"first_seen_at": _stamp(now)}))


def open_up(project: str, refs: list[str], *, again: bool = False) -> None:
    """有人点名要看的：没真的读过的（only_registered），去掉「读过」的记号，从头读。again：读过的也重读。
    只改登记，不打开文件，几百份也很快；没取过文字的 PDF 等轮到它时再打开（absorb.read_material）。"""
    wanted = set(refs)
    marked = [item["ref"] for item in db.list_source_items(project) if item["ref"] in wanted and item["status"] == "active"
              and item["absorbed_segments"] and (again or only_registered(item))]
    if marked:
        with db.transaction(write=True) as conn:
            for ref in marked:
                db.save_source_item(conn, project, FILE, ref, absorbed_segments=[], extractor_version="")


def content_hash(relative: str, data: bytes, text: str) -> str:
    """同样的内容同一个值。Word 这类每导出一次字节都不同，按里面的文字算。"""
    return hashlib.sha256(text.encode() if office.supported(relative) and text else data).hexdigest()


def scan(project_name: str, *, triggered_by: str = "schedule", walked=None) -> dict:
    """Register the project's materials; returns this scan's counts. Raises WorkspaceError when the project
    has no readable workspace or the model may not read it. `walked` is a walk_files result the caller already has."""
    started = _now()
    scope = workspace.service_scope(project_name)
    files, complete, reason = walked or workspace.walk_files(
        scope, seconds=SCAN_SECONDS.get(), entries=SCAN_ENTRIES.get())
    known = {item["ref"]: item for item in db.list_source_items(project_name)}
    owner = scope.owner or _default_owner(project_name)
    today = started.astimezone(db.SHANGHAI).date()
    stamp = _stamp(started)
    counts = {"seen": 0, "added": 0, "changed": 0, "removed": 0, "changed_chars": 0}
    seen: set[str] = set()
    pending: list[tuple[str, dict]] = []
    paths = {relative for relative, _ in files}
    # 第一次登记 Word 这类：上次扫描以前就在的只记下段落，不补读（PDF 连段落也不取，太慢；以后换了新版再读）
    last = db.last_source_scan(project_name) if not any(office.supported(ref) for ref in known) else None
    opened = datetime.strptime(last["started_at"], _STAMP).replace(tzinfo=timezone.utc).timestamp() if last else 0

    def flush():
        with db.transaction(write=True) as conn:
            for ref, fields in pending:
                db.save_source_item(conn, project_name, FILE, ref, **fields)
        pending.clear()

    for relative, info in files:
        if not readable(project_name, relative) or (
                office.supported(relative) and posixpath.splitext(relative)[0] + ".md" in paths):
            continue
        seen.add(relative)
        counts["seen"] += 1
        item = known.get(relative)
        if workspace.is_excluded(relative, scope.absorb_skips):
            if not item or item["status"] != "skipped":
                pending.append((relative, {"status": "skipped", "scanned_at": stamp, "author": owner}))
        elif item and item["status"] in ("active", "error") and (item["size"], item["mtime"]) == (
                info.st_size, info.st_mtime):
            continue  # 大小和修改时间都没变：不读
        elif item and item["status"] == "deleted" and item["source_date"] and (item["size"], item["mtime"]) == (
                info.st_size, info.st_mtime):      # 没了又回来，还是原来那份：接着用原来的登记，读过的不重读
            pending.append((relative, {"status": "error" if item["error"] else "active", "scanned_at": stamp}))
        else:
            old = not item and office.supported(relative) and (not known or max(info.st_mtime, info.st_ctime) < opened)
            if old and relative.casefold().endswith(".pdf"):
                fields = {"size": info.st_size, "mtime": info.st_mtime, "error": "", "status": "active", "segments": [],
                          "source_date": material_date(relative, "", info.st_mtime, today).isoformat()}
            else:
                fields = _read(scope, relative, info, today)
            fields.update(scanned_at=stamp, author=owner)
            before = {sha for sha, _ in item["segments"]} if item and item["status"] == "active" else set()
            delta = sum(n for sha, n in fields["segments"] if sha not in before)
            if not item:
                counts["added"] += 1
                fields["first_seen_at"] = stamp
                if old:
                    fields["absorbed_segments"] = fields["segments"]
            elif delta or item["status"] != fields["status"]:
                counts["changed"] += 1
            if not item or delta or item["status"] != fields["status"]:
                fields["changed_at"] = stamp
                counts["changed_chars"] += delta
            pending.append((relative, fields))
        if len(pending) >= _BATCH:
            flush()
    if pending:
        flush()

    gone = [item for ref, item in known.items() if ref not in seen and item["status"] not in ("deleted", "excluded")]
    excluded = [item["id"] for item in gone if workspace.is_excluded(item["ref"], scope.excludes)]
    deleted = [item["id"] for item in gone if item["id"] not in excluded] if complete else []
    if excluded or deleted:
        with db.transaction(write=True) as conn:
            db.set_source_status(conn, excluded, "excluded", at=stamp)  # 新加的排除规则：以后不再读
            db.set_source_status(conn, deleted, "deleted", at=stamp)    # 只有完整扫完才认定删除
    counts["removed"] = len(deleted)
    db.add_source_scan(project_name, started_at=stamp, finished_at=_stamp(_now()), complete=int(complete),
                       note="" if complete else reason, triggered_by=triggered_by, **counts)
    log.info("source scan project=%s %s complete=%s", project_name, counts, complete)
    return {**counts, "project": project_name, "complete": complete, "reason": reason}


def scan_all() -> list[dict]:
    """每日定时：扫描每个绑定了工作区且允许模型读取的项目。"""
    results = []
    for project in db.list_projects(active_only=True):
        if access.is_unbound(project["name"]) or project["id"] not in workspace.bindings():
            continue
        try:
            results.append(scan(project["name"]))
        except workspace.WorkspaceError as exc:
            log.info("source scan skipped project=%s reason=%s", project["name"], exc)
        except Exception:
            log.exception("source scan failed project=%s", project["name"])
    return results


# ── 查看与命令 ─────────────────────────────────────────────────

def pending_chars(item: dict) -> int:
    """当前版本里还没吸收过的段落字数。"""
    absorbed = {sha for sha, _ in item["absorbed_segments"]}
    return sum(n for sha, n in item["segments"] if sha not in absorbed)


def arrivals(project: str, items: list[dict]) -> list[dict]:
    """标出第一次扫描以后才放进来的资料（arrived）：无感支持的项目，这些不管写的是哪天的都读。

    内容一样的早就有一份，说明只是换了位置或复制，沿用那一份的日期、登记时间和读过的段落，整理目录不会引起重读。"""
    if not quiet.enabled(project) or not items:
        return items
    opened, first = min(item["first_seen_at"] for item in items), {}
    for item in sorted(items, key=lambda item: item["first_seen_at"]):
        if item["hash"]:
            first.setdefault(item["hash"], item)
    out = []
    for item in items:
        origin = first.get(item["hash"], item)
        out.append({**item, "absorbed_segments": item["absorbed_segments"] or origin["absorbed_segments"],
                    "source_date": origin["source_date"], "arrived": origin["first_seen_at"] > opened,
                    "copied": origin is not item and origin["status"] == "active"})     # 原来那份还在：读那一份就够
    return out


def is_historic(item: dict, today: date, baseline: str = "") -> bool:
    """首次建档不自动吸收的旧资料：一段都没吸收过，且资料日期在最近 absorb_recent_days 天之前，或者在基线建档
    （baseline，db.bootstrap_baseline）之前就登记、之后没改过（基线挑资料时没选它）。后来放进来的（arrivals）不看日期。"""
    if item["absorbed_segments"]:
        return False
    if item.get("arrived"):
        return item["changed_at"] <= baseline
    cutoff = (today - timedelta(days=RECENT_DAYS.get())).isoformat()
    return (bool(item["source_date"]) and item["source_date"] < cutoff) or item["changed_at"] <= baseline


def _wan(chars: int) -> str:
    return f"{chars / 10000:.1f} 万字" if chars >= 10000 else f"{chars} 字"


def _local(stamp: str) -> str:
    moment = datetime.strptime(stamp, _STAMP).replace(tzinfo=timezone.utc).astimezone(db.SHANGHAI)
    return moment.strftime("%m-%d %H:%M")


def project_status(project: str, *, today: date | None = None, limit: int = 10) -> str:
    today = today or _now().astimezone(db.SHANGHAI).date()
    items = arrivals(project, db.list_source_items(project))
    by_status: dict[str, list[dict]] = {}
    for item in items:
        by_status.setdefault(item["status"], []).append(item)
    waiting = [(item, chars) for item in by_status.get("active", []) if (chars := pending_chars(item))]
    old, recent, baseline = [], [], db.bootstrap_baseline(project)
    for item, chars in waiting:
        (old if is_historic(item, today, baseline) else recent).append((item, chars))
    scans = db.list_source_scans(project, _stamp(_now() - timedelta(days=7)))
    owner_id = project_owner(project)
    owner = db.get_user(owner_id) if owner_id else None
    last = db.last_source_scan(project)
    head = f"**{project}** · 资料作者：{(owner or {}).get('name') or '未指定'}"
    head += (f" · 上次扫描 {_local(last['finished_at'])}" + ("" if last["complete"] else f"（未扫完：{last['note']}）")
             if last else " · 还没有扫描过")
    new = sum(1 for i, _ in recent if not i["absorbed_segments"])
    lines = [head, f"登记 {len(items)} 份资料；待吸收 {len(recent)} 份，约 {_wan(sum(n for _, n in recent))}"
                   f"（新增 {new}、改过 {len(recent) - new}）"]
    if old:
        lines.append(f"另有 {len(old)} 份资料日期在 {RECENT_DAYS.get()} 天前{'或基线建档前' if baseline else ''}"
                     f"（约 {_wan(sum(n for _, n in old))}），首次建档不吸收，需要时用 /absorb run 项目 目录 点名吸收。")
    extra = [f"{label} {len(by_status[key])}" for key, label in (
        ("deleted", "已删除"), ("skipped", "不吸收"), ("excluded", "已排除"), ("error", "读取失败")) if by_status.get(key)]
    if extra:
        lines.append("，".join(extra))
    days: dict[str, list[int]] = {}
    for record in scans:
        day = _local(record["started_at"])[:5]
        files, chars = days.get(day, [0, 0])
        days[day] = [files + record["added"] + record["changed"], chars + record["changed_chars"]]
    if days:
        lines.append("最近 7 天新增或改动：" + "；".join(
            f"{day} {files} 份 {_wan(chars)}" for day, (files, chars) in sorted(days.items(), reverse=True)))
    if recent:
        lines.append(f"待吸收（最近 {min(limit, len(recent))} 份）：")
        recent.sort(key=lambda pair: (pair[0]["source_date"], pair[0]["changed_at"]), reverse=True)
        for item, chars in recent[:limit]:
            state = "新增" if not item["absorbed_segments"] else "改过"
            lines.append(f"- {item['ref']} · {item['source_date'][5:]} · 约 {_wan(chars)} · {state}")
    return "\n".join(lines)


def project_owner(project: str) -> str:
    record = db.get_project_by_name(project)
    binding = workspace.bindings().get(record["id"]) if record else None
    return (binding or {}).get("owner") or _default_owner(project)


HELP = (
    "**资料吸收（温故知新）**\n\n"
    "- `/absorb` 查看本人项目工作区里待吸收的资料（新增或改过的）、今日 AI 用量余量和台账缺口\n"
    "- `/absorb scan [项目]` 立即扫描一次（每天 06:30 自动扫描）\n"
    "- `/absorb run 项目 [目录或文件]` 发确认卡，点「开始吸收」后让 AI 读改动的资料、对照台账提出待审建议；"
    "点名目录时连历史资料一起读\n"
    "- `/absorb skip|unskip 项目 模式` 让某些目录或文件不被吸收（对话里仍可读），只发 `/absorb skip 项目` 查看清单\n"
    "- `/absorb owner 项目 姓名|-` 管理员设置资料作者（资料里的「我」按此人理解）"
)


def command(user: dict, text: str) -> str | dict:
    """/absorb 系列。同步执行（扫描会读 NAS），调用方放在线程里。/absorb run 返回确认卡。"""
    if not access.is_active_staff(user):
        return "此命令仅限项目经理PM和管理员使用。"
    parts = text.split(maxsplit=3)
    sub = parts[1].lower() if len(parts) > 1 else ""
    try:
        if sub == "":
            return _status(user)
        if sub == "scan":
            return _scan_command(user, parts[2] if len(parts) > 2 else user.get("project") or "")
        if sub == "run":
            import absorb
            return absorb.command_run(user, parts[2] if len(parts) > 2 else user.get("project") or "",
                                      parts[3] if len(parts) > 3 else "")
        if sub in ("skip", "unskip") and len(parts) >= 3:
            return workspace.set_absorb_skips(user, parts[2], sub if len(parts) > 3 else "show",
                                              parts[3] if len(parts) > 3 else "")
        if sub == "owner" and len(parts) == 4:
            if not access.is_active_admin(user):
                return "仅管理员可以设置资料作者。"
            if parts[3].strip() == "-":
                return workspace.set_owner(user, parts[2], None)
            owner, hint = people.find_user(parts[3])
            return workspace.set_owner(user, parts[2], owner) if owner else hint
    except workspace.WorkspaceError as exc:
        return str(exc) + (f"\n{exc.hint}" if exc.hint else "")
    return HELP


def _status(user: dict) -> str:
    projects = access.review_projects(user)  # 与审核卡相同：本人项目；未绑定项目的管理员看全部
    if not projects:
        return "你还没有绑定项目。发 /start 查看项目并申请加入。"
    bindings = workspace.bindings()
    blocks = []
    for name in projects:
        record = db.get_project_by_name(name)
        binding = bindings.get(record["id"]) if record else None
        if not binding:
            blocks.append(f"**{name}** · 未绑定工作区，不扫描")
        elif not binding["model_read"]:
            blocks.append(f"**{name}** · 未开启模型读取，不扫描")
        else:
            import absorb
            blocks.append("\n".join([project_status(name), *absorb.status_lines(name)]))
    return "\n\n".join(blocks)


def _scan_command(user: dict, project: str) -> str:
    if not project or not access.can_manage_absorb(user, project):
        return "只能扫描你负责的项目：/absorb scan 项目名"
    result = scan(project, triggered_by=user.get("open_id", ""))
    note = "" if result["complete"] else f"\n本次未扫完（{result['reason']}），未发现的文件暂不认定为删除，下次继续。"
    return (f"✓ {project} 扫描完成：共 {result['seen']} 份资料，新增 {result['added']}、改过 {result['changed']}、"
            f"删除 {result['removed']}，新增或改动约 {_wan(result['changed_chars'])}。{note}\n\n"
            + project_status(project))
