"""带着记忆看资料（v1.38.0）：PM 只说「看一下」，读的时候始终对照已经记着的待办、风险、分工，要更新的发卡片逐条问。

* ``start``：对话里让看一批（某天以后更新的、某个目录、点名的几份）。后台逐份读（absorb.py，和每天自动读是同一套：
  带着台账提取、注明出处、旧不盖新、去重），读完发一张卡：要更新的、新读到的逐条问，看了哪些、没看完哪些写在下面。
* ``follow``：对话里为了答问题读过的文件，答完以后也这样对一遍。对出要更新的才发卡片，没有就不打扰。
* 后台只登记、没真的读过的 Word 这类（sources.only_registered），点名看时从头读；读过又没改过的不重读，
  但当时读出来、还没点的一并列上。
* 和自动读共用每天的次数。用完了的排到第二天接着看（absorb_runs.status = later），看完再说。

这里不写台账：读出来的都进 candidates，点了才写（briefing.py 的按钮）。
"""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
from pathlib import PurePosixPath

import absorb
import access
import autonomy
import briefing
import candidates
import db
import quiet
import sources

log = logging.getLogger(__name__)

OLD_OFFICE = (".doc", ".xls", ".ppt", ".wps", ".et", ".dps", ".rtf")     # 读不了的旧格式：看的时候说一声
NAMED = 5           # 卡片上最多写几个文件名
SLOW_WALK = 20      # 走一遍工作区要这么多秒以上的，刚对过文件就不再走一遍
RECENT = timedelta(minutes=15)


def _under(ref: str, paths: list[str]) -> bool:
    return not paths or any(path in (".", ref) or ref.startswith(f"{path}/") for path in paths)


def _since(date_from: str) -> tuple[float, str]:
    """这一天零点（北京时间）：时间戳，和库里登记时间的写法。"""
    if not date_from:
        return 0.0, ""
    start = datetime.strptime(date_from, "%Y-%m-%d").replace(tzinfo=db.SHANGHAI)
    return start.timestamp(), absorb._stamp(start)


def choose(project: str, *, paths: list[str], date_from: str = "", again: bool = False) -> dict:
    """这个范围里要读的（read）、早就读过的（seen）、读不了的（cannot）、不让读的有几份（kept）、没找到的路径（missing）。"""
    cutoff, stamp = _since(date_from)
    items = sources.arrivals(project, db.list_source_items(project))
    originals = {item["hash"]: item for item in items if item["hash"] and item["status"] == "active" and not item.get("copied")}
    picked, cannot, kept, found = {}, [], 0, set()
    for item in items:
        if item["status"] in ("deleted", "excluded") or not _under(item["ref"], paths):
            continue
        if cutoff and item["mtime"] < cutoff and not (item.get("arrived") and item["first_seen_at"] >= stamp):
            continue
        found.add(item["ref"])
        if item["status"] == "skipped":
            kept += 1
        elif item["status"] == "error":
            cannot.append(item["ref"])
        else:
            item = originals.get(item["hash"], item) if item.get("copied") else item
            picked[item["ref"]] = item
    for ref, (_, mtime, _) in db.workspace_files(project).items():
        if PurePosixPath(ref).suffix.casefold() in OLD_OFFICE and _under(ref, paths) and mtime >= cutoff:
            found.add(ref)
            cannot.append(ref)
    read = [ref for ref, item in picked.items() if again or sources.pending_chars(item) or sources.only_registered(item)]
    return {"read": read, "seen": [ref for ref in picked if ref not in set(read)], "cannot": cannot, "kept": kept,
            "missing": [path for path in paths if not any(_under(ref, [path]) for ref in found)]}


def _catch_up(project: str, paths: list[str]) -> None:
    """刚放进来的也要算上。大工作区走一遍很慢，白天又每 10 分钟对过一次文件：刚对过的，只再看点名的这几份。"""
    state = db.track_state(project)
    checked = datetime.strptime(state["checked_at"], absorb._STAMP).replace(tzinfo=db.SHANGHAI) if state["checked_at"] else None
    if checked and state["seconds"] > SLOW_WALK and absorb._now() - checked < RECENT:
        sources.refresh(project, paths)
    else:
        sources.scan(project, triggered_by="look")


def _request(project: str, open_id: str, refs: list[str], look: dict) -> dict:
    """排上一次。今天的次数用完了，排到明天。"""
    items = absorb.pending_items(project, refs=refs, include_history=True, settle=False)
    blank = [ref for ref in refs if ref not in {item["ref"] for item in items}]
    late = bool(items) and not absorb.usage_left(project)["calls"]
    run_id = db.add_absorb_run(
        project, refs=[item["ref"] for item in items], planned_files=len(items), planned_chars=sum(item["pending"] for item in items),
        include_history=1, requested_by=open_id, status="later" if late else "queued", decided_at=absorb._stamp(absorb._now()),
        day=absorb._today().isoformat(), look={**look, "cannot": [*look.get("cannot", ()), *blank]})
    return db.get_absorb_run(run_id)


def start(user: dict, project: str, *, paths: list[str], date_from: str = "", again: bool = False) -> tuple[dict, dict | None]:
    """对话里让看的。返回 (挑出来的, 排上的那次)；范围里什么都没有时后一项为空。"""
    _catch_up(project, paths)
    picked = choose(project, paths=paths, date_from=date_from, again=again)
    if not picked["read"] and not picked["seen"]:
        return picked, None
    sources.open_up(project, picked["read"], again=again)
    return picked, _request(project, user["open_id"], picked["read"],
                            {"ask": 1, "seen": picked["seen"], "cannot": picked["cannot"]})


def follow(user: dict, reads: list[tuple[str, str]]) -> int:
    """对话里读过的文件，再带着记忆对一遍。没改过、早就读过的不用。返回排上了几次。"""
    count, by_project = 0, {}
    for project, ref in reads:
        by_project.setdefault(project, []).append(ref)
    for project, refs in by_project.items():
        if (not quiet.enabled(project) or not access.can_manage_absorb(user, project)
                or absorb.MODE.get(project=project) != "auto" or absorb.blocked(project)):
            continue
        waiting = {ref for run in db.list_absorb_runs(project=project, statuses=("queued", "running", "later")) for ref in run["refs"]}
        sources.refresh(project, refs)
        read = [ref for ref in choose(project, paths=refs)["read"] if ref not in waiting]
        if read:
            sources.open_up(project, read)
            if absorb.pending_items(project, refs=read, include_history=True, settle=False):
                _request(project, user["open_id"], read, {"ask": 0})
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


def report(run: dict, result: dict, left: int) -> str:
    """看了哪些、没看完哪些，写在卡片最后。left：新读到、没列出来的有几件。"""
    look, unread = run["look"], result.get("unread") or []
    failed = result.get("error") and not result.get("out_of_calls")
    done = [ref for ref in run["refs"] if ref not in set(unread)] if "unread" in result else []
    seen, cannot = look.get("seen") or [], look.get("cannot") or []
    lines = [f"看了 {len(done)} 份：{_names(done)}。" if done else "",
             f"{len(seen)} 份之前就看过，没有新内容，没有重看。" if seen else "",
             f"{len(unread) or len(run['refs'])} 份没读成，过一会儿再跟我说一次「看一下」。" if failed else
             f"还有 {len(unread)} 份今天看不完，明天接着看，看完告诉你。" if unread else "",
             f"读不出字的 {len(cannot)} 份：{_names(cannot)}。" if cannot else "",
             f"另外新读到 {left} 件事，先记着，想看就问我「新读到了什么」。" if left > 0 else ""]
    return "\n".join(filter(None, lines))


async def finish(run: dict, result: dict) -> None:
    """absorb.run_next 读完以后调用。"""
    user = db.get_user(run["requested_by"])
    if not access.is_active_staff(user):
        return
    if result.get("out_of_calls") and result.get("unread"):
        db.add_absorb_run(run["project"], refs=result["unread"], planned_files=len(result["unread"]), include_history=1,
                          requested_by=run["requested_by"], status="later", day=absorb._today().isoformat(),
                          look={"ask": run["look"].get("ask", 0)})
    rows, told, ask = _found(user, run, result), _changed(user, result), run["look"].get("ask")
    if not ask:
        rows = [row for row in rows if candidates.updating(row)]
        if rows or told:
            await briefing.send_look(user, run["id"], rows[:briefing.NOW_ITEMS], f"刚才看{_names(run['refs'])}的时候对出来的。", told)
        return
    shown = rows[:briefing.NOW_ITEMS]
    fresh = sum(not candidates.updating(row) for row in rows[briefing.NOW_ITEMS:])
    await briefing.send_look(user, run["id"], shown, report(run, result, fresh), told)


absorb.AFTER_LOOK = finish
