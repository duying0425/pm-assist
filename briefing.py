"""定时消息：用无感支持的人，工作日早上（档案还不齐时下午再一条）只收到一条，说今天要紧的事。

* 各功能不再自己发卡，而是把「想问的事」交到这里（``register``）：到期的待办、拿不准的新事、还没归项目的会议、
  建档问题。这里按要紧程度排序、限量，合成一条。没有要紧的不发。
* 每天最多问几件、发几条随项目档案的成熟度变（quiet.py）；负责几个项目的合成一条，按最不齐的那个项目算。
* 同一件事连问两次没有回应，改为一周提一次；没列出来的只说还有几件。
* 发没发过、问了哪几件记在 ``briefings``，不靠整点定时：``push`` 每 5 分钟跑一次，服务晚起来当天照样补发。
  周末和免打扰时段不发（不认节假日）。
* 消息是视图（views.py），飞书和网页都能点。按钮只带「哪条消息的第几件」，状态每次从库里读出后重画；
  改动走各自原来的写入口（todo.update、candidates.review……），权限、审计、撤回都照旧。
* 文字里不出现内部用词和编号（quiet.JARGON）：PM 不需要知道后台是怎么分工的。
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import PurePosixPath

import access
import candidates
import db
import due_reminder
import intake
import notify
import onboarding
import ops
import quiet
import routing
import views
import wording

log = logging.getLogger(__name__)

AM, PM = "am", "pm"
ASK_TWICE = 2          # 连问几次没有回应以后放慢
REST_DAYS = 7          # 放慢以后几天提一次
HISTORY_DAYS = 60      # 往回看多久的消息判断问过几次
SOON_DAYS = 7          # 新事几天内到期才值得问
MEETING_DAYS = 14      # 多久以内的会议还问归哪个项目
BUTTONS_PER_ROW = 3
MUST, NEW, ASK = "must", "new", "ask"     # 要紧的 / 拿不准的新事 / 建档问题


# ── 各功能把想问的事交到这里 ────────────────────────────────────

@dataclass(frozen=True)
class Found:
    """一件想问的事。entry 存进 briefings.items（带 kind），rank 小的在前，key 相同算同一件（判断问过几次）。
    about：说的是哪条待办（todo:编号）；同一条待办的到期提醒就不再另列。"""
    entry: dict
    key: str
    rank: tuple
    pool: str = MUST
    about: str = ""


@dataclass(frozen=True)
class Shown:
    """这件事现在怎么写。done：已经处理了；buttons：(文字, 动作, 样式, 附带参数)。"""
    text: str
    done: str = ""
    buttons: tuple = ()
    more: tuple = ()          # 点了「换个日子」这类以后展开的第二排


@dataclass(frozen=True)
class Kind:
    find: Callable[["Reader"], list[Found]]
    show: Callable[[dict, dict | None, "Reader"], Shown | None]          # (entry, 这张卡上做过的改动, 谁在看)
    act: Callable[[dict, dict | None, "Reader", str, dict], tuple[str, dict | None]]   # 返回 (提示, 要记的改动)


@dataclass
class Reader:
    """收消息的人，和算消息时要用到的东西。"""
    user: dict
    day: date
    projects: list[str] = field(default_factory=list)       # 打开了无感支持的项目
    asking: list[str] = field(default_factory=list)         # 其中档案还不齐、要补的
    limit: int = 0

    @property
    def open_id(self) -> str:
        return self.user["open_id"]


_KINDS: dict[str, Kind] = {}


def register(name: str, kind: Kind) -> None:
    _KINDS[name] = kind


class Refused(Exception):
    """这一下不能处理，消息给人看。"""


def _clean(text, limit: int = 80) -> str:
    """会议和资料里来的文字放进卡片前：压成一行，不能被当成 @ 或标签。"""
    text = " ".join(str(text or "").split()).replace("<", "＜")
    return text if len(text) <= limit else text[:limit - 1] + "…"


# ── 到期的待办（规则和写法同 due_reminder.py） ─────────────────────────

def _find_due(reader: Reader) -> list[Found]:
    """本人的逾期和今天到期最要紧，下一个工作日到期的靠后，别人负责的只提逾期和今天的。

    没用无感支持、但打开了到期提醒的项目也算上：这个人只收一条消息。"""
    names = [name for name in access.projects_of(reader.user)
             if name in reader.projects or due_reminder.MODE.get(project=name)]
    items, _ = due_reminder.due_items(reader.user, names, reader.day) if names else ([], 0)
    found = []
    for order, item in enumerate(items):
        due = date.fromisoformat(item["due"])
        late, ahead = due < reader.day, due > reader.day
        if ahead and not item["mine"]:
            continue
        rank = 40 if ahead else 20 if item["mine"] else 50
        found.append(Found({"kind": "todo", **item}, f"todo:{item['id']}:{'late' if late else 'soon'}", (rank, order)))
    return found


def _show_todo(entry: dict, change: dict | None, reader: Reader) -> Shown | None:
    todo = db.get_todo(entry["id"])
    if not todo or not access.can_use_project(reader.user, todo["project"]):
        return None
    owner = _clean(todo["owner"], 40)
    text = f"**{due_reminder.title_of(todo)}**"
    if state := due_reminder.settled(entry, todo):
        undo = due_reminder.untouched(change, todo)
        return Shown(text, state, (("撤回", "undo", "default", {}),) if undo else ())
    parts = [due_reminder.when(date.fromisoformat(entry["due"]), reader.day),
             "" if entry["mine"] and owner else f"{owner} 负责，要不要催一下" if owner else "还没有人负责"]
    today = datetime.now(db.SHANGHAI).date()
    days = tuple((due_reminder.day_label(to, today), "move", "default", {"day": to.isoformat()})
                 for to in due_reminder.move_days(today))
    return Shown(f"{text}\n{'，'.join(filter(None, parts))}",
                 buttons=(("做完了", "done", "primary", {}), ("换个日子", "open", "default", {})),
                 more=(*days, ("不用做了", "drop", "danger", {}), ("收起", "close", "default", {})))


def _act_todo(entry: dict, change: dict | None, reader: Reader, verb: str, value: dict) -> tuple[str, dict | None]:
    if verb not in ("done", "drop", "move", "undo"):
        raise Refused("这个按钮已经失效。")
    return due_reminder.change_todo(entry, change, reader.user, verb, str(value.get("day") or ""))


register("todo", Kind(_find_due, _show_todo, _act_todo))


# ── 拿不准的新事（candidates 里还没确认的） ────────────────────────────

_CLOSING = {"done": "做完了", "resolved": "已经解除", "cancelled": "不用做了", "archived": "已经过时"}
_LEDGER = ("todo", "fact")


def _live(row: dict) -> bool:
    """改动针对的那条还没关。已经关了的不用再问。"""
    if row["op"] != "update":
        return True
    item = (db.get_todo if row["target_type"] == "todo" else db.get_fact)(row["target_id"])
    return bool(item) and item["status"] in ("open", "active")


def _askable(row: dict, reader: Reader) -> bool:
    return (row["target_type"] in _LEDGER and not candidates._stale(row) and _live(row)
            and access.can_review(reader.user, row["project"], row["target_type"], row["payload"]))


def _find_new(reader: Reader) -> list[Found]:
    """平时先记着不问。只有这几种现在问：看起来可以关了、和已记的说法不一致、要改日期或负责人、一周内到期。"""
    found, day = [], reader.day
    for row in db.list_candidates(projects=reader.projects, background=True) if reader.projects else []:
        if not _askable(row, reader):
            continue
        rank, pool = _matters(row, row["payload"], day)
        if rank:
            about = f"todo:{row['target_id']}" if row["target_type"] == "todo" and candidates.closing(row["payload"]) else ""
            found.append(Found({"kind": "new", "id": row["id"]}, f"new:{row['id']}", (rank, -row["id"]), pool, about))
    return found


def _matters(row: dict, item: dict, day: date) -> tuple[int, str]:
    field_name = item.get("field") if str(item.get("kind") or "").startswith("update_") else ""
    if candidates.closing(item):
        return 10, MUST
    if row["origin"] == "review":             # 每周整理只看能不能关；它猜的日期、负责人不拿来问人
        return 0, ""
    if item.get("conflict"):
        return 30, NEW
    if field_name in ("due_date", "owner"):
        return 32, NEW
    due = due_reminder.parse_day(item.get("due_date"))
    if row["op"] == "add" and due and day - timedelta(days=3) <= due <= day + timedelta(days=SOON_DAYS):
        return 35, NEW
    return 0, ""


def source_text(item: dict) -> str:
    """这件事从哪来，给人看的说法：会议名，或文件名加日期。说不清时为空。"""
    if action := item.get("meeting_action"):
        meeting = db.get_meeting(action["meeting_id"]) if action.get("meeting_id") else None
        if meeting:
            return f"会议《{_clean(meeting['title'] or '未命名会议', 30)}》（{(meeting['day'] or '')[5:] or '日期未明'}）"
    evidence = item.get("evidence") or {}
    if ref := evidence.get("ref"):
        when = f"（{evidence['date'][5:]}）" if evidence.get("date") else ""
        if re.fullmatch(r"M\d+", ref):
            return f"会议《{_clean((db.get_meeting(int(ref[1:])) or {}).get('title') or '未命名会议', 30)}》{when}"
        return f"《{_clean(PurePosixPath(ref).stem, 40)}》{when}"
    reason = re.sub(r"\bM\d+\b", "", str(item.get("reason") or ""))
    return _clean(reason, 60) if quiet.plain(reason) else ""


def _noticed(evidence: dict) -> str:
    """工作区里看到了什么（tracking.py 对上的线索），和要问的话。"""
    name, chat, day = _clean(evidence.get("quote"), 50), _clean(evidence.get("to"), 20), (evidence.get("date") or "")[5:]
    return {"sent": f"{day} 你在微信「{chat}」里发了《{name}》。这件事可以关掉吗？",
            "got": f"{day} 微信「{chat}」里收到了《{name}》。这件事可以关掉吗？",
            "done": f"{day} 有了《{name}》，看起来已经做完了。可以关掉吗？",
            "draft": f"{day} 有了《{name}》，看起来已经写好了。发给对方了吗？"}.get(evidence.get("how") or "", "")


def _new_text(row: dict) -> tuple[str, str, str]:
    """(正文, 同意的按钮, 不同意的按钮)。"""
    item, source = row["payload"], source_text(row["payload"])
    title = f"**{_clean(item.get('title') or item.get('entity_title'))}**"
    quote = _clean((item.get("evidence") or {}).get("quote"), 60)
    basis = f"{source}{f'：「{quote}」' if quote else ''}" if source else ""
    conflict = item.get("conflict") or {}
    if candidates.closing(item):
        if said := _noticed(item.get("evidence") or {}):
            return f"{title}\n{said}", *(("发了，关掉", "还没发") if item["evidence"]["how"] == "draft" else ("关掉", "还没完"))
        return f"{title}\n看起来{_CLOSING[item['value']]}{f'，{basis}' if basis else ''}。可以关掉吗？", "关掉", "还没完"
    if conflict.get("old"):
        return (f"{title}\n原来记的是「{_clean(conflict['old'], 60)}」，{basis or '新资料里的说法不一样'}。以新的为准吗？",
                "以新的为准", "保持原样")
    if item.get("field"):
        return f"{title}\n{_clean(wording.change_text(item))}{f'，{basis}' if basis else ''}。要改吗？", "改过去", "不改"
    kind = wording.TYPE_LABELS.get(item.get("type", ""), "事项") if row["target_type"] == "fact" else "待办"
    meta = "，".join(filter(None, [f"{source}里提到" if source else "", f"{_clean(item.get('owner'), 20)} 负责" if item.get("owner")
                                  else "", f"{item['due_date'][5:]} 到期" if item.get("due_date") else ""]))
    return f"{title}\n{meta or '新读到的'}。要记成{kind}吗？", "记下来", "不用"


_NEW_DONE = {"approved": "✅ 好了", "ignored": "⏭ 知道了，不动", "expired": "已经过时，不用管了", "reverted": "↩️ 已撤回"}


def _show_new(entry: dict, change: dict | None, reader: Reader) -> Shown | None:
    row = next(iter(db.get_candidates([entry["id"]])), None)
    if not row or not access.can_review(reader.user, row["project"], row["target_type"], row["payload"]):
        return None
    text, yes, no = _new_text(row)
    if row["status"] == "pending" and not _live(row):
        return Shown(text.partition("\n")[0], "已经关了，不用管了")
    if row["status"] == "pending":
        return Shown(text, buttons=((yes, "yes", "primary", {}), (no, "no", "default", {})))
    head = text.partition("\n")[0]
    undo = row["status"] == "approved" and row["reviewer"] == reader.open_id
    return Shown(head, _NEW_DONE.get(row["status"], "这条没记成，原来的内容可能已经改过"),
                 (("撤回", "undo", "default", {}),) if undo else ())


def _act_new(entry: dict, change: dict | None, reader: Reader, verb: str, value: dict) -> tuple[str, dict | None]:
    if verb == "undo":
        result, said = candidates.undo(entry["id"], reader.open_id), "已撤回"
    elif verb in ("yes", "no"):
        result = candidates.review(entry["id"], reader.open_id, approve=verb == "yes")
        said = "好了，点错可以撤回" if verb == "yes" else "知道了"
    else:
        raise Refused("这个按钮已经失效。")
    if not result["ok"]:
        raise Refused(result["message"] if quiet.plain(result["message"]) else "没有处理成，这件事可能已经改过了。")
    return said, None


register("new", Kind(_find_new, _show_new, _act_new))


# ── 对方在催的（资料、会议里读到，进展已经自动记上） ───────────────────────

CHASE_DAYS = 3


def _find_chased(reader: Reader) -> list[Found]:
    since = (datetime.now(timezone.utc) - timedelta(days=CHASE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    rows = db.list_candidates(projects=reader.projects, status="approved", created_since=since) if reader.projects else []
    latest = {row["target_id"]: row for row in rows if row["target_type"] == "todo" and row["payload"].get("chasing")
              and _live(row)}
    return [Found({"kind": "chase", "id": row["id"]}, f"chase:{row['id']}", (25, order), about=f"todo:{number}")
            for order, (number, row) in enumerate(latest.items())]


def _show_chased(entry: dict, change: dict | None, reader: Reader) -> Shown | None:
    row = next(iter(db.get_candidates([entry["id"]])), None)
    todo = db.get_todo(row["target_id"]) if row else None
    if not todo or not access.can_use_project(reader.user, todo["project"]):
        return None
    text = f"**{due_reminder.title_of(todo)}**"
    if state := due_reminder.settled({"due": todo["due_date"]}, todo):
        undo = change and "field" in change and due_reminder.untouched(change, todo)
        return Shown(text, state, (("撤回", "undo", "default", {}),) if undo else ())
    if change and change.get("known"):
        return Shown(text, "知道了")
    return Shown(f"{text}\n对方在催：{_clean(row['payload'].get('value'), 120)}",
                 buttons=(("做完了", "done", "primary", {}), ("知道了", "known", "default", {})))


def _act_chased(entry: dict, change: dict | None, reader: Reader, verb: str, value: dict) -> tuple[str, dict | None]:
    row = next(iter(db.get_candidates([entry["id"]])), None)
    if not row or verb not in ("done", "known", "undo"):
        raise Refused("这个按钮已经失效。")
    if verb == "known":
        return "知道了", {"known": True}
    item = {"id": row["target_id"], "due": (db.get_todo(row["target_id"]) or {}).get("due_date") or ""}
    return due_reminder.change_todo(item, change, reader.user, verb, "")


register("chase", Kind(_find_chased, _show_chased, _act_chased))


# ── 还没归到项目的会议 ──────────────────────────────────────────

def _find_meetings(reader: Reader) -> list[Found]:
    since = (datetime.combine(reader.day, datetime.min.time()) - timedelta(days=MEETING_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    return [Found({"kind": "meeting", "id": number}, f"meeting:{number}", (15, order))
            for order, number in enumerate(db.unsorted_meetings(reader.open_id, since))]


def _show_meeting(entry: dict, change: dict | None, reader: Reader) -> Shown | None:
    item = intake.handler_for("meeting").card(entry["id"])
    if not item or item["uploader"] != reader.open_id:
        return None
    text = f"**会议《{_clean(item.get('title') or '未命名会议', 50)}》**（{(item.get('start') or item.get('day') or '')[5:16] or '日期未明'}）"
    if not routing.is_pending(item):
        return Shown(text, "⏭ 不用管了" if item["status"] == "archived" else f"✅ 归到 {item['project']} 了"
                     if item["visibility"] != "personal" else "✅ 当作私人的会")
    projects, _ = routing.sorting_scope(item)
    people = "、".join(filter(None, (_clean(p.get("name"), 20) for p in item.get("participants") or [])))
    return Shown(f"{text}\n{f'参加的有{_clean(people, 60)}。' if people else ''}是哪个项目的？", buttons=(
        *((p["name"], "sort", "primary", {"target": p["name"]}) for p in projects),
        ("不用管", "sort", "default", {"target": "忽略"})))


def _act_meeting(entry: dict, change: dict | None, reader: Reader, verb: str, value: dict) -> tuple[str, dict | None]:
    result = routing.handle_assign({"kind": "meeting", "id": entry["id"], "target": value.get("target")}, reader.open_id)
    toast = result["toast"]
    if toast["type"] == "error":
        raise Refused(toast["content"])
    return "不用管了" if value.get("target") == "忽略" else f"归到 {value.get('target')} 了", None


register("meeting", Kind(_find_meetings, _show_meeting, _act_meeting))


# ── 建档问题 ─────────────────────────────────────────────────

def _find_questions(reader: Reader) -> list[Found]:
    return [Found({"kind": "ask", "id": row["id"]}, f"ask:{project}:{row['key']}", (60, order), ASK)
            for project in reader.asking
            for order, row in enumerate(onboarding.worth_asking(project, reader.limit * 2))]


def _show_question(entry: dict, change: dict | None, reader: Reader) -> Shown | None:
    row = db.get_question(entry["id"])
    if not row or not access.can_manage_project(reader.user, row["subject"]):
        return None
    text = f"**{_clean(row['text'], 200)}**"
    if row["status"] == "answered":
        answer = row["answer"] or {}
        said = answer.get("text") or ""
        return Shown(text, f"✅ {_clean(said, 100) if said and quiet.plain(said) else '记下了'}",
                     (("撤回", "undo", "default", {}),) if answer.get("undo") else ())
    if row["status"] == "skipped":
        return Shown(text, "⏭ 先不答，过几天再说")
    if row["status"] not in onboarding.OPEN:
        return Shown(text, "已经不用答了")
    note = _clean(row["reason"], 100) if row["reason"] and quiet.plain(row["reason"]) else ""
    choices = tuple((option, "answer", "default", {"answer": option}) for option in row["options"])
    if row["kind"] != "choice":
        note = "，".join(filter(None, [note.rstrip("。"), "直接回我一句就行"]))
    return Shown("\n".join(filter(None, [text, note])), buttons=(*choices, ("先不答", "skip", "default", {})))


def _act_question(entry: dict, change: dict | None, reader: Reader, verb: str, value: dict) -> tuple[str, dict | None]:
    run = {"answer": lambda: onboarding.answer(entry["id"], value.get("answer"), reader.open_id),
           "skip": lambda: onboarding.skip(entry["id"], reader.open_id),
           "undo": lambda: onboarding.undo(entry["id"], reader.open_id)}.get(verb)
    result = run() if run else {"ok": False, "text": "这个按钮已经失效。"}
    if not result["ok"]:
        raise Refused(result["text"])
    return {"answer": "记下了", "skip": "先不答", "undo": "已撤回"}[verb], None


register("ask", Kind(_find_questions, _show_question, _act_question))


# ── 挑哪几件 ─────────────────────────────────────────────────

def reader_of(user: dict, day: date) -> Reader:
    """这个人今天该看哪些项目、最多问几件：负责几个项目的，按档案最不齐的那个算。"""
    names = quiet.projects_of(user)
    ready = {name: onboarding.overview(name)["readiness"] for name in names}
    return Reader(user, day, names, [name for name in names if quiet.stage(ready[name]) != "steady"],
                  max((quiet.daily_items(name, ready[name]) for name in names), default=0))


def _stage(reader: Reader) -> str:
    return min((quiet.stage(onboarding.overview(name)["readiness"]) for name in reader.projects),
               key=("building", "filling", "steady").index, default="steady")


def _resting(key: str, history: list[dict], day: date) -> bool:
    """问过两次没有回应的，一周只提一次。"""
    asked = [row["day"] for row in history if any(entry.get("key") == key for entry in row["items"])]
    return len(asked) >= ASK_TWICE and (day - date.fromisoformat(asked[-1])).days < REST_DAYS


def pick(reader: Reader, limit: int, history: list[dict]) -> tuple[list[dict], int]:
    """这一条问哪几件，和没列出来的到期待办还有几件。"""
    today = {entry.get("key") for row in history if row["day"] == reader.day.isoformat() for entry in row["items"]}
    pools: dict[str, list[Found]] = {MUST: [], NEW: [], ASK: []}
    for name, kind in _KINDS.items():
        try:
            rows = kind.find(reader)
        except Exception:            # 一类查不出来，不影响其他的照常提醒
            log.exception("briefing source failed kind=%s recipient=%s", name, reader.open_id)
            continue
        for row in rows:
            pools[row.pool].append(row)
    rows = [row for pool in pools.values() for row in pool]
    awake = {row.key for row in rows if not _resting(row.key, history, reader.day)}
    told = {row.about for row in rows if row.about and row.key in awake | today}      # 已经在问能不能关、对方在催的待办
    waiting = {row.key for row in pools[MUST] if row.entry["kind"] == "todo" and f"todo:{row.entry['id']}" not in told} - today
    for name, rows in pools.items():
        pools[name] = sorted((row for row in rows if row.key in awake - today and not (
            row.entry["kind"] == "todo" and f"todo:{row.entry['id']}" in told)), key=lambda row: row.rank)
    stage = _stage(reader)
    reserved = {"building": {ASK: -(-limit // 2), NEW: 0}, "filling": {ASK: min(1, limit // 3), NEW: min(1, limit // 3)},
                "steady": {ASK: 0, NEW: 0}}[stage]
    chosen = [row for name, count in reserved.items() for row in pools[name][:count]]
    keys = {row.key for row in chosen}
    rest = sorted((row for rows in pools.values() for row in rows if row.key not in keys), key=lambda row: row.rank)
    chosen = sorted((chosen + rest)[:limit], key=lambda row: row.rank)
    return ([{**row.entry, "key": row.key} for row in chosen],
            len(waiting - {row.key for row in chosen}))


# ── 定时发 ───────────────────────────────────────────────────

def _slot(now: datetime, reader: Reader, rows: dict[str, dict]) -> tuple[str, int] | None:
    """现在该发哪一条、最多问几件；不该发返回 None。早上没发成的（服务晚起），当天只补一条。"""
    afternoon, steady = quiet.AFTERNOON_HOUR.get(), _stage(reader) == "steady"
    if AM not in rows:
        whole = steady or now.hour >= afternoon
        return AM, reader.limit if whole else reader.limit - reader.limit // 3
    if steady or now.hour < afternoon or PM in rows or int(rows[AM]["created_at"][11:13]) >= afternoon:
        return None
    left = reader.limit - len(rows[AM]["items"])
    return (PM, left) if left > 0 else None


def people() -> list[dict]:
    """用无感支持的人。"""
    found = {user["open_id"]: user for project in db.list_projects(active_only=True) if quiet.enabled(project["name"])
             for user in access.project_staff(project["name"]) if user["open_id"]}
    return list(found.values())


def plan(user: dict, now: datetime) -> tuple[str, list[dict], int] | None:
    """这个人现在该收到哪一条：(时段, 哪几件, 没列出来的件数)；不该发返回 None，没有要紧的事时第二项为空。"""
    day = now.date()
    reader = reader_of(user, day)
    history = db.list_briefings(user["open_id"], (day - timedelta(days=HISTORY_DAYS)).isoformat())
    slot = _slot(now, reader, {row["slot"]: row for row in history if row["day"] == day.isoformat()})
    return (slot[0], *pick(reader, slot[1], history)) if slot else None


async def push(now: datetime | None = None) -> int:
    """定时任务，每 5 分钟一次：到点以后给今天还没收到的人各发一条。返回发出的条数。"""
    now = (now or datetime.now(timezone.utc)).astimezone(db.SHANGHAI)
    if now.weekday() >= 5 or now.hour < due_reminder.HOUR.get() or await asyncio.to_thread(candidates.quiet_now, now):
        return 0
    sent = 0
    for user in await asyncio.to_thread(people):
        open_id = user["open_id"]
        try:
            due = await asyncio.to_thread(plan, user, now)
            if not due:
                continue
            slot, items, more = due
            briefing_id = await asyncio.to_thread(db.add_briefing, open_id, now.date().isoformat(), slot, items, more,
                                                  now.strftime("%Y-%m-%d %H:%M:%S"))
            if not briefing_id or not items:        # 没有要紧的事也记一笔，这个时段不再查
                continue
            try:
                row = await asyncio.to_thread(db.get_briefing, briefing_id)
                await notify.push(open_id, await asyncio.to_thread(card, row), kind="briefing")
                sent += 1
            except Exception:
                await asyncio.to_thread(db.delete_briefing, briefing_id)     # 没记进发件箱：下一轮重来
                raise
            asked = [row for entry in items if entry["kind"] == "ask" and (row := db.get_question(entry["id"]))]
            await asyncio.to_thread(onboarding._mark_asked, asked, now)
        except Exception:
            log.exception("briefing failed recipient=%s", open_id)
    if sent:
        log.info("briefings pushed: %d", sent)
    return sent


# ── 当场问 ──────────────────────────────────────────────────

NOW = "now"                        # 当场问的那条，时段记成 now 加时间
NOW_GAP = timedelta(minutes=30)    # 两条之间至少隔多久
NOW_ITEMS = 5                      # 一条最多几件，多出来的进下一条定时消息


async def push_now(now: datetime | None = None) -> int:
    """定时任务，每 5 分钟一次：看到某件事做完了、风险解除了，当场问能不能关，不等早上那条，也不占每天的件数。
    免打扰时段里看到的，过了再问。后台每周整理时想到的（origin=review）没有新依据，留给定时消息。返回发出的条数。"""
    now = (now or datetime.now(timezone.utc)).astimezone(db.SHANGHAI)
    if await asyncio.to_thread(candidates.quiet_now, now):
        return 0
    sent, handled = 0, set()
    for user in await asyncio.to_thread(people):
        try:
            rows = await asyncio.to_thread(_fresh_closings, user, now)
            if not rows:
                continue
            items = [{"kind": "new", "id": row["id"], "key": f"new:{row['id']}"} for row in rows[:NOW_ITEMS]]
            briefing_id = await asyncio.to_thread(db.add_briefing, user["open_id"], now.date().isoformat(),
                                                  f"{NOW}{now:%H%M}", items, 0, now.strftime("%Y-%m-%d %H:%M:%S"))
            if not briefing_id:
                continue
            try:
                await notify.push(user["open_id"], await asyncio.to_thread(card, db.get_briefing(briefing_id)), kind="briefing")
            except Exception:
                await asyncio.to_thread(db.delete_briefing, briefing_id)
                raise
            sent += 1
            handled.update(row["id"] for row in rows)
        except Exception:
            log.exception("instant briefing failed recipient=%s", user["open_id"])
    if handled:
        await asyncio.to_thread(db.mark_candidates_pushed, sorted(handled), now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    return sent


def _fresh_closings(user: dict, now: datetime) -> list[dict]:
    """这个人还没被问过的「可以关了」，依据越实的越前。刚发过一条的先等等。"""
    day = now.date()
    today = [row for row in db.list_briefings(user["open_id"], day.isoformat())]
    last = max((row["created_at"] for row in today if row["slot"].startswith(NOW)), default="")
    if last and now - datetime.strptime(last, "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.SHANGHAI) < NOW_GAP:
        return []
    asked, reader = {entry.get("key") for row in today for entry in row["items"]}, Reader(user, day, quiet.projects_of(user))
    rows = [row for row in db.list_candidates(projects=reader.projects, background=True, unpushed=True)
            if row["origin"] != "review" and candidates.closing(row["payload"]) and f"new:{row['id']}" not in asked
            and _askable(row, reader)] if reader.projects else []
    order = ("sent", "got", "", "done", "draft")
    return sorted(rows, key=lambda row: order.index((row["payload"].get("evidence") or {}).get("how") or ""))


# ── 卡片 ────────────────────────────────────────────────────

def _project_of(entry: dict) -> str:
    """一条消息里混着几个项目时，写明这件是哪个项目的。"""
    if entry["kind"] == "todo":
        return (db.get_todo(entry["id"]) or {}).get("project") or ""
    if entry["kind"] == "ask":
        return (db.get_question(entry["id"]) or {}).get("subject") or ""
    if entry["kind"] in ("new", "chase"):
        return next((row["project"] for row in db.get_candidates([entry["id"]])), "")
    return entry.get("project") or ""


def card(row: dict, *, opened: int | None = None) -> dict:
    """一条定时消息，按库里现在的状态画。opened：点了「换个日子」、要展开的那件。"""
    reader = Reader(db.get_user(row["open_id"]) or {"open_id": row["open_id"]}, date.fromisoformat(row["day"]))
    named = [_project_of(entry) for entry in row["items"]]
    mixed, blocks, left = len(set(filter(None, named))) > 1, [], 0
    for index, entry in enumerate(row["items"]):
        kind = _KINDS.get(entry["kind"])
        shown = kind.show(entry, row["changes"].get(str(index)), reader) if kind else None
        if not shown:
            blocks += [views.text(f"{index + 1}. 这件事已经不用你管了"), views.divider()]
            continue
        left += not shown.done
        text = "\n".join(filter(None, [f"{index + 1}. {shown.text}", shown.done]))
        if mixed and named[index]:
            text = text.replace("\n", f"（{named[index]}）\n", 1) if "\n" in text else f"{text}（{named[index]}）"
        rows = [shown.buttons, *([shown.more] if opened == index else [])]
        blocks.append(views.text(text))
        for buttons in rows:
            made = [views.button(label, {"action": f"brief_{verb}", "b": row["id"], "i": index, **extra}, style)
                    for label, verb, style, extra in buttons]
            blocks += [views.actions(made[at:at + BUTTONS_PER_ROW]) for at in range(0, len(made), BUTTONS_PER_ROW)]
        blocks.append(views.divider())
    if row["more"]:
        blocks.append(views.text(f"另外还有 {row['more']} 件到期或逾期的没列。想看就问我「还有哪些到期了」。"))
    projects = list(dict.fromkeys(filter(None, named)))
    about = f"{projects[0]} " if len(projects) == 1 else ""
    if row["slot"].startswith(NOW):
        title = f"{about}有 {left} 件事看起来可以关了" if left else f"✅ {about}处理好了"
        return views.card(title, blocks, tone="blue" if left else "green")
    if not left:
        return views.card(f"✅ {about}{'今早' if row['slot'] == AM else '下午'}说的事都处理好了", blocks, tone="green")
    hello = "早上好" if int(row["created_at"][11:13]) < 12 else "下午好"
    return views.card(f"{hello}，{about}有 {left} 件事", blocks, tone="blue")


def latest_card(open_id: str) -> dict | None:
    """最近一条有内容的定时消息（菜单「查看早报」），按现在的状态重画。"""
    since = (datetime.now(db.SHANGHAI).date() - timedelta(days=HISTORY_DAYS)).isoformat()
    row = next((row for row in reversed(db.list_briefings(open_id, since)) if row["items"] and row["slot"] in (AM, PM)), None)
    return card(row) if row else None


# ── 按钮 ────────────────────────────────────────────────────

def _toast(kind: str, text: str, row: dict | None = None, opened: int | None = None) -> dict:
    return {**({"toast": {"type": kind, "content": text[:60]}} if text else {}),
            **({"card": {"type": "raw", "data": card(row, opened=opened)}} if row else {})}


def handle_card(value: dict, actor: str) -> dict:
    """卡片按钮（actions.py，前缀 brief_）。消息是发给本人的，只有本人能点；每件事的权限由各自的写入口再查一遍。"""
    row, index = db.get_briefing(value["b"]) if isinstance(value.get("b"), int) else None, value.get("i")
    if not row or not isinstance(index, int) or not 0 <= index < len(row["items"]):
        return _toast("info", "这条消息已经失效")
    user = db.get_user(actor) if actor else None
    if row["open_id"] != actor or not access.is_active_staff(user):
        return _toast("error", "只有收到这条消息的人能处理")
    verb = str(value.get("action") or "").removeprefix("brief_")
    if verb in ("open", "close"):
        return _toast("", "", row, index if verb == "open" else None)
    entry = row["items"][index]
    try:
        text, change = _KINDS[entry["kind"]].act(entry, row["changes"].get(str(index)),
                                                 Reader(user, date.fromisoformat(row["day"])), verb, value)
    except (Refused, ValueError) as exc:
        return _toast("error", str(exc), row)
    except ops.OpError as exc:
        return _toast("error", exc.message, row)
    db.note_briefing_change(row["id"], index, change)
    return _toast("success", text, db.get_briefing(row["id"]))


# ── 对话里用 ──────────────────────────────────────────────────

def unconfirmed(row: dict) -> dict:
    """一条还没确认的事，给对话模型看：说了什么、谁负责、什么时候、出自哪里。"""
    item = row["payload"]
    evidence, conflict = item.get("evidence") or {}, item.get("conflict") or {}
    from_chat = evidence.get("how") in ("sent", "got")       # 微信里对上的：聊天名、聊天里的文件名不给模型（tracking.py）
    kind = "待办" if row["target_type"] == "todo" else wording.TYPE_LABELS.get(item.get("type", ""), "事项")
    about = f"对已有{kind}「{_clean(item.get('entity_title'))}」的改动" if row["op"] != "add" else f"新{kind}"
    shown = {"what": about, "title": _clean(item.get("title") or item.get("entity_title")),
             "change": _clean(wording.change_text(item), 200) if item.get("field") else "",
             "body": _clean(item.get("body"), 200), "owner": item.get("owner") or "", "due_date": item.get("due_date") or "",
             "earlier": _clean(conflict.get("old"), 200),
             "source": f"微信收发文件的记录（{(evidence.get('date') or '')[5:]}）" if from_chat else source_text(item),
             "file": "" if from_chat else evidence.get("ref") or "",
             "quote": "" if from_chat else _clean(evidence.get("quote"), 120), "project": row["project"], "read_at": row["created_at"][:10]}
    return {key: value for key, value in shown.items() if value}


def _spoken(entry: dict) -> str:
    """消息里的一件事，写给对话模型看：带编号，方便它直接去查、去改。"""
    if entry["kind"] == "todo" and (todo := db.get_todo(entry["id"])):
        return f"待办 #T{todo['id']} {_clean(todo['title'])}"
    if entry["kind"] == "ask" and (row := db.get_question(entry["id"])):
        return f"待答问题 Q{row['id']}：{_clean(row['text'], 120)}"
    if entry["kind"] in ("new", "chase") and (row := next(iter(db.get_candidates([entry["id"]])), None)):
        name = _clean(row["payload"].get("title") or row["payload"].get("entity_title"))
        if entry["kind"] == "chase" or row["target_type"] == "todo" and candidates.closing(row["payload"]):
            return f"待办 #T{row['target_id']} {name}：{'对方在催' if entry['kind'] == 'chase' else '问用户是不是做完了、能不能关'}"
        return f"还没确认的事：{name}"
    if entry["kind"] == "meeting":
        return f"会议 M{entry['id']} 归哪个项目"
    return ""


def prompt_section(user: dict, chat_type: str) -> str:
    """系统提示里的一节：最近一条定时消息列了什么（用户会说「第 2 件」），以及怎么跟这个人说话。只在私聊给。"""
    names = quiet.projects_of(user) if chat_type == "p2p" else []
    if not names:
        return ""
    parts = []
    since = (datetime.now(db.SHANGHAI).date() - timedelta(days=3)).isoformat()
    if row := next((row for row in reversed(db.list_briefings(user["open_id"], since)) if row["items"]), None):
        lines = [f"{number}. {text}" for number, entry in enumerate(row["items"], 1) if (text := _spoken(entry))]
        parts.append(f"{row['day']} 发给用户的消息，用户说「第 2 件」「早上那条」时指的是它：\n" + "\n".join(lines))
    waiting = len(db.list_candidates(projects=names, background=True))
    if waiting:
        parts.append(f"会议和资料里读到、用户还没确认的事有 {waiting} 条，不在待办和事项里。答待办、风险、进展、"
                     "谁负责什么这类问题时，一并用 query_unconfirmed 查；用到的要写明出处，并说明还没有跟用户确认过。")
    parts.append(f"跟用户只说事情本身，不要提这些内部说法：{'、'.join(quiet.JARGON)}。")
    return "## 定时消息和说话方式\n" + "\n".join(parts)
