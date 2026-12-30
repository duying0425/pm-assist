"""带着记忆看资料（v1.38.0）：PM 只说「看一下」，读的时候始终对照已经记着的待办、风险、分工，要更新的发卡片逐条问。

* ``start``：对话里让看一批（某天以后更新的、某个目录、点名的几份）。当场只按文件名和时间数一数有多少，不打开文件；
  动手前（``prepare``）再把刚放进来的登记上、排好先后，逐份读（absorb.py，和每天自动读是同一套：
  带着台账提取、注明出处、旧不盖新、去重），读完发一张卡：要更新的、新读到的逐条问，看了哪些、没看完哪些写在下面。
* 太多、一天看不完的（absorb.look_days）：先看聊天和笔记，再看 Word 这类，成批的目录排最后；每天看完一部分发一次卡片，
  留几次给当天别的事。说不用看了就停（``stop``）。
* ``follow``：对话里为了答问题读过的文件，答完以后也这样对一遍。对出要更新的才发卡片，没有就不打扰。
* 后台只登记、没真的读过的 Word 这类（sources.only_registered），点名看时从头读；读过又没改过的不重读，
  但当时读出来、还没点的一并列上。
* 和自动读共用每天的次数。用完了的排到第二天接着看（absorb_runs.status = later），看完再说。

这里不写台账：读出来的都进 candidates，点了才写（briefing.py 的按钮）。
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
import logging
from pathlib import PurePosixPath

import absorb
import access
import autonomy
import briefing
import candidates
import db
import office
import quiet
import sources
import workspace

log = logging.getLogger(__name__)

OLD_OFFICE = (".doc", ".xls", ".ppt", ".wps", ".et", ".dps", ".rtf")     # 读不了的旧格式：看的时候说一声
NAMED = 5           # 卡片上最多写几个文件名
SLOW_WALK = 20      # 走一遍工作区要这么多秒以上的，刚对过文件就不再走一遍
RECENT = timedelta(minutes=15)
GUESS = 5000        # 还没打开过、不知道有多少字的，按这么多算


def _under(ref: str, paths: list[str]) -> bool:
    return not paths or any(path in (".", ref) or ref.startswith(f"{path}/") for path in paths)


def _since(date_from: str) -> tuple[float, str]:
    """这一天零点（北京时间）：时间戳，和库里登记时间的写法。"""
    if not date_from:
        return 0.0, ""
    start = datetime.strptime(date_from, "%Y-%m-%d").replace(tzinfo=db.SHANGHAI)
    return start.timestamp(), absorb._stamp(start)


def choose(project: str, *, paths: list[str], date_from: str = "", again: bool = False, files: dict | None = None) -> dict:
    """这个范围里要读的（read）、早就读过的（seen）、读不了的（cannot）、不让读的有几份（kept）、没找到的路径（missing），
    和要读的各有多少字（sizes，没打开过的是估的）。files：{路径: (大小, 修改时间)}，刚看到、可能还没登记的。"""
    cutoff, stamp = _since(date_from)
    items = sources.arrivals(project, db.list_source_items(project))
    originals = {item["hash"]: item for item in items if item["hash"] and item["status"] == "active" and not item.get("copied")}
    # Word 这类是后来才一次登记上的：那时就有的旧文件，登记的时间不是放进来的时间，只看修改时间
    began = min((item["first_seen_at"] for item in items if office.supported(item["ref"])), default="")
    picked, cannot, kept, found = {}, [], 0, set()
    for item in items:
        ref = item["ref"]
        if item["status"] in ("deleted", "excluded") or not _under(ref, paths):
            continue
        stood = (office.supported(ref) and item["first_seen_at"] <= began
                 and (sources.only_registered(item) or bool(item["extractor_version"])))
        if cutoff and item["mtime"] < cutoff and (stood or not item.get("arrived") or item["first_seen_at"] < stamp):
            continue
        found.add(ref)
        if item["status"] == "skipped":
            kept += 1
        elif item["status"] == "error" or office.supported(ref) and item["hash"] and not item["segments"]:
            cannot.append(ref)
        else:
            item = originals.get(item["hash"], item) if item.get("copied") else item
            picked[item["ref"]] = item
    sizes = {ref: sum(n for _, n in item["segments"]) if again or sources.only_registered(item) else sources.pending_chars(item)
             for ref, item in picked.items() if again or sources.pending_chars(item) or sources.only_registered(item)}
    registered = {item["ref"] for item in items}
    for ref in _unregistered(project, items, files) if files else ():
        new = ref not in registered and bool(began if office.supported(ref) else registered)      # 刚放进来的，不管写的是哪天
        if _under(ref, paths) and (new or files[ref][1] >= cutoff):
            found.add(ref)
            sizes.setdefault(ref, 0)
    known = files or {ref: (size, mtime) for ref, (size, mtime, _) in db.workspace_files(project).items()}
    for ref, (_, mtime) in known.items():
        if PurePosixPath(ref).suffix.casefold() in OLD_OFFICE and _under(ref, paths) and mtime >= cutoff:
            found.add(ref)
            cannot.append(ref)
    return {"read": list(sizes), "sizes": {ref: size or GUESS for ref, size in sizes.items()},
            "seen": [ref for ref in picked if ref not in sizes], "cannot": [ref for ref in dict.fromkeys(cannot) if ref not in sizes],
            "kept": kept, "missing": [path for path in paths if not any(_under(ref, [path]) for ref in found)]}


def _unregistered(project: str, items: list[dict], files: dict) -> list[str]:
    """工作区里有、还没登记的，或者登记以后又改过的。"""
    skips = workspace.service_scope(project).absorb_skips
    known = {item["ref"]: item for item in items if item["status"] in ("active", "error", "skipped")}
    return [ref for ref, version in files.items() if sources.readable(project, ref) and not sources.same_version(known.get(ref), *version)
            and not workspace.is_excluded(ref, skips) and not (office.supported(ref) and str(PurePosixPath(ref).with_suffix(".md")) in files)]


def _checked(project: str) -> tuple[bool, bool]:
    """(走一遍工作区慢不慢, 刚才是不是对过)。白天每 10 分钟对一次文件名和时间（tracking.py）。"""
    state = db.track_state(project)
    checked = datetime.strptime(state["checked_at"], absorb._STAMP).replace(tzinfo=db.SHANGHAI) if state["checked_at"] else None
    return bool(checked) and state["seconds"] > SLOW_WALK, bool(checked) and absorb._now() - checked < RECENT


def _listing(project: str, paths: list[str]) -> tuple[dict, bool]:
    """工作区里现在有哪些文件，只看名字和时间。返回 (文件, 是不是刚看的)。大工作区走一遍很慢，用上次对过的，点名的几份另看一眼。"""
    scope, (slow, recent) = workspace.service_scope(project), _checked(project)
    if not slow:
        files, complete, _ = workspace.walk_files(scope, seconds=SLOW_WALK, entries=sources.SCAN_ENTRIES.get())
        return {ref: (info.st_size, info.st_mtime) for ref, info in files}, complete
    files = {ref: (size, mtime) for ref, (size, mtime, _) in db.workspace_files(project).items()}
    for path in paths:
        try:
            identity = workspace.file_identity(scope, path)
        except workspace.WorkspaceError:        # 是目录，或者没有
            recent = recent and any(_under(ref, [path]) for ref in files)
        else:
            files[path] = (identity[3], identity[2] / 1e9)
    return files, recent


def _catch_up(project: str, paths: list[str]) -> None:
    """动手前把刚放进来的登记上。刚对过一遍的大工作区不再走一遍，只看点名的这几份。"""
    slow, recent = _checked(project)
    if slow and recent and all(PurePosixPath(path).suffix for path in paths):
        sources.refresh(project, paths)
    else:
        sources.scan(project, triggered_by="look")


def _folder(ref: str) -> str:
    return PurePosixPath(ref).parts[0] if "/" in ref else ""


def _in_order(project: str, sizes: dict[str, int]) -> list[str]:
    """先看什么：聊天、笔记、纪要，再看 Word 这类；Word 这类里，字数少的目录在前，成批导出的目录排最后。同样的先看新的。"""
    items = [item for item in db.list_source_items(project) if item["ref"] in sizes]
    load = Counter()
    for item in items:
        if office.supported(item["ref"]):
            load[_folder(item["ref"])] += sizes[item["ref"]]
    items.sort(key=lambda item: (item["source_date"], item["mtime"]), reverse=True)
    items.sort(key=lambda item: load[_folder(item["ref"])] if office.supported(item["ref"]) else -1)
    return [item["ref"] for item in items]


def _request(project: str, open_id: str, sizes: dict[str, int], look: dict) -> dict:
    """排上一次。今天的次数用完了，排到明天。"""
    late = bool(sizes) and not absorb.usage_left(project)["calls"]
    run_id = db.add_absorb_run(
        project, refs=list(sizes), planned_files=len(sizes), planned_chars=sum(sizes.values()), include_history=1,
        requested_by=open_id, status="later" if late else "queued", decided_at=absorb._stamp(absorb._now()),
        day=absorb._today().isoformat(), look=look)
    return db.get_absorb_run(run_id)


def start(user: dict, project: str, *, paths: list[str], date_from: str = "", again: bool = False) -> tuple[dict, dict | None]:
    """对话里让看的：数一数有多少，排上，马上返回，不打开文件。返回 (挑出来的, 排上的那次)；范围里什么都没有时后一项为空。"""
    files, sure = _listing(project, paths)
    scope = {"paths": paths, "date_from": date_from, "again": again}
    picked = choose(project, **scope, files=files)
    if sure and not picked["read"] and not picked["seen"]:
        return picked, None
    return picked, _request(project, user["open_id"], picked["sizes"],
                            {"ask": 1, "seen": picked["seen"], "cannot": picked["cannot"], "scope": scope})


def prepare(run: dict) -> dict:
    """后台轮到这一次时先做：把刚放进来的登记上，照原来说的范围重新挑一遍，排好先后。接着看昨天那批的，已经挑好了。"""
    if not (scope := run["look"].get("scope")):
        return run
    project = run["project"]
    _catch_up(project, scope["paths"])
    picked = choose(project, **scope)
    sources.open_up(project, picked["read"], again=scope["again"])
    refs = _in_order(project, picked["sizes"])
    look = {key: value for key, value in db.get_absorb_run(run["id"])["look"].items() if key != "scope"}
    db.update_absorb_run(run["id"], refs=refs, planned_files=len(refs), planned_chars=sum(picked["sizes"].values()),
                         look={**look, "seen": picked["seen"], "cannot": picked["cannot"]})
    return db.get_absorb_run(run["id"])


def folders(sizes: dict[str, int]) -> list[dict]:
    """要看的都在哪些目录，量大的在前，好告诉人大头在哪。"""
    count, chars = Counter(map(_folder, sizes)), Counter()
    for ref, size in sizes.items():
        chars[_folder(ref)] += size
    return [{"path": folder or "（最外层）", "files": count[folder], "chars": size} for folder, size in chars.most_common(5)]


def stop(user: dict, project: str) -> int:
    """说了不用再看：还没看的不看了。正在看的看完手上这一批就停。返回停了几次。"""
    count = 0
    for run in db.list_absorb_runs(project=project, statuses=("queued", "later", "running")):
        if run["look"].get("ask") and run["requested_by"] == user["open_id"]:
            count += (db.update_absorb_run(run["id"], status="declined", only_if=("queued", "later")) or
                      db.update_absorb_run(run["id"], look={**run["look"], "stop": 1}, only_if=("running",)))
    return count


def ahead(run: dict) -> bool:
    """前面还有没有在读、在排队的（一次只读一批）。"""
    return any(other["id"] < run["id"] for other in db.list_absorb_runs(statuses=("running", "queued")))


def _open_refs(project: str) -> set[str]:
    return {ref for run in db.list_absorb_runs(project=project, statuses=("queued", "running", "later")) for ref in run["refs"]}


def follow(user: dict, reads: list[tuple[str, str]]) -> int:
    """对话里读过的文件，再带着记忆对一遍。没改过、早就读过的不用。返回排上了几次。"""
    count, by_project = 0, {}
    for project, ref in reads:
        by_project.setdefault(project, []).append(ref)
    for project, refs in by_project.items():
        if (not quiet.enabled(project) or not access.can_manage_absorb(user, project)
                or absorb.MODE.get(project=project) != "auto" or absorb.blocked(project)):
            continue
        waiting = _open_refs(project)
        sources.refresh(project, refs)
        sizes = {ref: size for ref, size in choose(project, paths=refs)["sizes"].items() if ref not in waiting}
        if sizes:
            sources.open_up(project, list(sizes))
            _request(project, user["open_id"], sizes, {"ask": 0})
            count += 1
    return count


# ── 看完了 ───────────────────────────────────────────────────

def _names(refs: list[str]) -> str:
    said = "".join(f"《{briefing._clean(PurePosixPath(ref).stem, 40)}》" for ref in refs[:NAMED])
    return f"{said}等" if len(refs) > NAMED else said


def _order(row: dict) -> tuple[int, int]:
    """要定的事怎么排：能关的、说法不一致的、改日期负责人的、进展、新的事。"""
    item = row["payload"]
    rank = (0 if candidates.closing(item) else 1 if item.get("conflict") else 4 if not candidates.updating(row) else
            3 if item.get("field") == "note" else 2)
    return rank, row["id"]


def _changed(user: dict, result: dict) -> list[dict]:
    """这次自己改好的（autonomy.py）。"""
    return [row for row in db.get_candidates(result.get("ids") or []) if row["status"] == "approved" and row["reviewer"] == autonomy.ACTOR
            and access.can_review(user, row["project"], row["target_type"], row["payload"])]


def _found(user: dict, run: dict, result: dict) -> list[dict]:
    """这次读出来的，加上（让看的那种）同一批资料以前读出来、还没点的。"""
    rows = {row["id"]: row for row in db.get_candidates(result.get("ids") or [])}
    if run["look"].get("ask"):
        refs = {*run["refs"], *run["look"].get("seen", ())}
        rows.update({row["id"]: row for row in db.list_candidates(projects=[run["project"]], background=True) if row["origin_ref"] in refs})
    return sorted((row for row in rows.values() if briefing.can_decide(user, row)), key=_order)


def report(run: dict, result: dict, left: int, before: int = 0) -> str:
    """看了哪些、没看完哪些，写在卡片最后。left：新读到、没列出来的有几件；before：列出来的里有几件是以前就读出来的。"""
    look, unread, blank = run["look"], result.get("unread") or [], result.get("blank") or []
    failed = result.get("error") and not result.get("out_of_calls")
    done = [ref for ref in run["refs"] if ref not in {*unread, *blank}] if "unread" in result else []
    seen, cannot = look.get("seen") or [], [*(look.get("cannot") or []), *blank]
    lines = [f"上面有 {before} 处是之前就读出来、还没定的，这次一起列上。" if before else "",
             f"看了 {len(done)} 份：{_names(done)}。" if done else "",
             f"{len(seen)} 份之前就看过，没有新内容，没有重看。" if seen else "",
             "这个范围里没有找到能读的文件。" if not (run["refs"] or seen or cannot or failed) else "",
             f"{len(unread) or len(run['refs'])} 份没读成，过一会儿再跟我说一次「看一下」。" if failed else
             f"剩下的 {len(unread)} 份按你说的不看了。" if unread and look.get("stop") else
             f"还有 {len(unread)} 份今天看不完，明天接着看，看完告诉你。不用看了就跟我说一声。" if unread else "",
             f"打不开或者读不出字的 {len(cannot)} 份：{_names(cannot)}。" if cannot else "",
             f"另外新读到 {left} 件事，先记着，想看就问我「新读到了什么」。" if left > 0 else ""]
    return "\n".join(filter(None, lines))


async def finish(run: dict, result: dict) -> None:
    """absorb.run_next 读完以后调用。"""
    user = db.get_user(run["requested_by"])
    if not access.is_active_staff(user):
        return
    more = [ref for ref in result.get("unread") or [] if ref not in _open_refs(run["project"])]
    if result.get("out_of_calls") and more and not run["look"].get("stop"):
        db.add_absorb_run(run["project"], refs=more, planned_files=len(more), include_history=1,
                          planned_chars=max(run["planned_chars"] - result.get("chars", 0), 1),
                          requested_by=run["requested_by"], status="later", day=absorb._today().isoformat(),
                          look={"ask": run["look"].get("ask", 0)})
        if not result.get("calls"):         # 今天的次数早就用完了，一份也没看：明天看了再说
            return
    rows, told, ask = _found(user, run, result), _changed(user, result), run["look"].get("ask")
    if not ask:
        rows = [row for row in rows if candidates.updating(row)]
        if rows or told:
            await briefing.send_look(user, run["id"], rows[:briefing.NOW_ITEMS], f"刚才看{_names(run['refs'])}的时候对出来的。", told)
        return
    shown = rows[:briefing.NOW_ITEMS]
    fresh = sum(not candidates.updating(row) for row in rows[briefing.NOW_ITEMS:])
    before = sum(row["id"] not in set(result.get("ids") or []) for row in shown)
    await briefing.send_look(user, run["id"], shown, report(run, result, fresh, before), told, part=bool(result.get("unread")))


absorb.BEFORE_LOOK, absorb.AFTER_LOOK = prepare, finish
