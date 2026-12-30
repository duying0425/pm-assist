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
import autonomy
import candidates
import db
import due_reminder
import intake
import ledger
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
    if row["op"] != "update" or row["target_type"] not in _LEDGER:
        return True
    item = (db.get_todo if row["target_type"] == "todo" else db.get_fact)(row["target_id"])
    return bool(item) and item["status"] in ("open", "active")


def _askable(row: dict, reader: Reader) -> bool:
    return (row["target_type"] in _LEDGER and not candidates._stale(row) and _live(row)
            and access.can_review(reader.user, row["project"], row["target_type"], row["payload"]))


def can_decide(user: dict, row: dict) -> bool:
    """这条还等着人定，而且归这个人定。"""
    return (row["status"] == "pending" and not candidates._stale(row) and _live(row)
            and access.can_review(user, row["project"], row["target_type"], row["payload"]))


def _find_new(reader: Reader) -> list[Found]:
    """新的事平时先记着不问，一周内到期、换了一天在别处又被提到的才问。已经记着的事有变化的（能关了、说法不一致、
    改日期、有进展）读到时已经发卡片问过（push_now），没回应的在这里再提。"""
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
    if item.get("chasing"):
        return 25, MUST
    if field_name in ("due_date", "owner"):
        return 32, NEW
    if candidates.updating(row):
        return (37 if field_name == "note" else 33), NEW
    if row["origin"] == "question" and row["op"] == "add":      # 按开工日期推算的里程碑：日期要本人核对
        return 34, NEW
    due = due_reminder.parse_day(item.get("due_date"))
    if row["op"] == "add" and due and day - timedelta(days=3) <= due <= day + timedelta(days=SOON_DAYS):
        return 35, NEW
    if row["op"] == "add" and item.get("again"):
        return 36, NEW
    return 0, ""


def _place(ref: str, day: str) -> str:
    when = f"（{day[5:]}）" if day else ""
    if re.fullmatch(r"M\d+", ref):
        return f"会议《{_clean((db.get_meeting(int(ref[1:])) or {}).get('title') or '未命名会议', 30)}》{when}"
    return f"《{_clean(PurePosixPath(ref).stem, 40)}》{when}"


def source_text(item: dict) -> str:
    """这件事从哪来，给人看的说法：会议名，或文件名加日期。说不清时为空。"""
    if action := item.get("meeting_action"):
        meeting = db.get_meeting(action["meeting_id"]) if action.get("meeting_id") else None
        if meeting:
            return f"会议《{_clean(meeting['title'] or '未命名会议', 30)}》（{(meeting['day'] or '')[5:] or '日期未明'}）"
    evidence = item.get("evidence") or {}
    if evidence.get("how") in ("sent", "got"):
        return f"微信「{_clean(evidence.get('to'), 20)}」里的《{_clean(evidence.get('quote'), 50)}》（{(evidence.get('date') or '')[5:]}）"
    if evidence.get("ref"):
        return _place(evidence["ref"], evidence.get("date") or "")
    reason = re.sub(r"\bM\d+\b", "", str(item.get("reason") or ""))
    return _clean(reason, 60) if quiet.plain(reason) else ""


def _noticed(evidence: dict) -> str:
    """工作区里看到了什么（tracking.py 对上的线索），和要问的话。"""
    name, chat, day = _clean(evidence.get("quote"), 50), _clean(evidence.get("to"), 20), (evidence.get("date") or "")[5:]
    return {"sent": f"{day} 你在微信「{chat}」里发了《{name}》。这件事可以关掉吗？",
            "got": f"{day} 微信「{chat}」里收到了《{name}》。这件事可以关掉吗？",
            "done": f"{day} 有了《{name}》，看起来已经做完了。可以关掉吗？",
            "draft": f"{day} 有了《{name}》，看起来已经写好了。发给对方了吗？"}.get(evidence.get("how") or "", "")


def _noun(row: dict) -> str:
    return wording.TYPE_LABELS.get(row["payload"].get("type", ""), "事项") if row["target_type"] == "fact" else "待办"


def _due(day: str) -> str:
    """到期日。离现在半年以上的带上年份，不然 2028 年的 12-31 看着像明天。"""
    try:
        far = abs((date.fromisoformat(day) - datetime.now(db.SHANGHAI).date()).days) > 180
    except ValueError:
        return day
    return day if far else day[5:]


def _new_text(row: dict) -> tuple[str, str, str]:
    """(正文, 同意的按钮, 不同意的按钮)。"""
    item, source = row["payload"], source_text(row["payload"])
    title = f"**{_clean(item.get('title') or item.get('entity_title'))}**"
    quote = _clean((item.get("evidence") or {}).get("quote"), 60)
    basis = f"{source}{f'：「{quote}」' if quote else ''}" if source else ""
    later = item.get("later") or {}                 # 后来的资料里不一样的说法（recheck.py）
    but = f"。不过{_place(later['ref'], later['date'])}里说「{_clean(later['quote'], 80)}」" if later else ""
    conflict = item.get("conflict") or {}
    if candidates.closing(item):
        if said := _noticed(item.get("evidence") or {}):
            return f"{title}\n{said}", *(("发了，关掉", "还没发") if item["evidence"]["how"] == "draft" else ("关掉", "还没完"))
        return f"{title}\n看起来{_CLOSING[item['value']]}{f'，{basis}' if basis else ''}。可以关掉吗？", "关掉", "还没完"
    if conflict.get("old"):
        held = (_clean(wording.change_text(item)) if item.get("field") else         # conflict["old"] 带编号，是给核对用的，不拿来给人看
                f"原来记的是「{_clean(item.get('entity_title') or re.sub(r'#T?[0-9]+', '', conflict['old']), 60)}」")
        return f"{title}\n{held}，{basis or '新资料里的说法不一样'}。和原来说的不一样，以新的为准吗？", "以新的为准", "保持原样"
    if item.get("field") == "note":         # 正文里已经带了出处（candidates.queue）
        return f"{title}\n{'对方在催' if item.get('chasing') else '新进展'}：{_clean(item.get('value'), 200)}{but}。要记上吗？", "记上", "不用"
    if row["op"] == "supersede":
        old = _clean(item.get("entity_title"), 40)
        return f"{title}\n{f'{basis}。' if basis else ''}用它代替原来的「{old}」吗？", "换成新的", "保持原样"
    if item.get("field"):
        return f"{title}\n{_clean(wording.change_text(item))}{f'，{basis}' if basis else ''}{but}。要改吗？", "改过去", "不改"
    kind = _noun(row)
    more = item.get("again") or []
    said = f"{source}里提到" + (f"，{_place(more[-1]['ref'], more[-1]['date'])}里又说到" if more else "") if source else ""
    meta = "，".join(filter(None, [said, f"{_clean(item.get('owner'), 20)} 负责" if item.get("owner")
                                  else "", f"{_due(item['due_date'])} 到期" if item.get("due_date") else ""]))
    return f"{title}\n{meta or '新读到的'}{but}。要记成{kind}吗？", "记下来", "不用"


_NEW_DONE = {"ignored": "⏭ 知道了，不动", "expired": "已经过时，不用管了", "reverted": "↩️ 已撤回"}


def _show_new(entry: dict, change: dict | None, reader: Reader) -> Shown | None:
    row = next(iter(db.get_candidates([entry["id"]])), None)
    if not row or not access.can_review(reader.user, row["project"], row["target_type"], row["payload"]):
        return None
    text, yes, no = _new_text(row) if row["target_type"] in _LEDGER else [_change_text(row)[at] for at in (0, 2, 3)]
    if row["status"] == "pending" and not _live(row):
        return Shown(text.partition("\n")[0], "已经关了，不用管了")
    if row["status"] == "pending":
        return Shown(text, buttons=((yes, "yes", "primary", {}), (no, "no", "default", {})))
    if row["status"] == "approved":         # 写明改成了什么：同一件事有几处变化时分得清
        text, done, *_ = _change_text(row)
    else:
        text, done = text.partition("\n")[0], _NEW_DONE.get(row["status"], "这条没记成，原来的内容可能已经改过")
    undo = row["status"] == "approved" and row["reviewer"] in (reader.open_id, autonomy.ACTOR) and ledger.can_undo(row["target_type"], row["payload"])
    return Shown(text, done, (("撤回", "undo", "default", {}),) if undo else ())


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


# ── 对方在催的（1.38.0 以前自动记上的那些；现在读到的先问要不要记，见 _matters） ─────────────

CHASE_DAYS = 3


def _find_chased(reader: Reader) -> list[Found]:
    since = (datetime.now(timezone.utc) - timedelta(days=CHASE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    rows = db.list_candidates(projects=reader.projects, status="approved", created_since=since) if reader.projects else []
    latest = {row["target_id"]: row for row in rows if row["target_type"] == "todo" and row["payload"].get("chasing")
              and str(row["reviewer"]).startswith("system:") and _live(row)}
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
    left = reader.limit - sum(asks(entry) for entry in rows[AM]["items"])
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
            told = await asyncio.to_thread(changed_by_itself, user, now)
            chased = {entry["id"] for entry in items if entry["kind"] == "chase"}      # 「对方在催」已经单列一件
            items = [*items, *_told([row for row in told if row["id"] not in chased])]
            briefing_id = await asyncio.to_thread(db.add_briefing, open_id, now.date().isoformat(), slot, items, more,
                                                  now.strftime("%Y-%m-%d %H:%M:%S"))
            if not briefing_id or not items:        # 没有要紧的事也记一笔，这个时段不再查
                continue
            try:
                row = await asyncio.to_thread(db.get_briefing, briefing_id)
                await notify.push(open_id, await asyncio.to_thread(card, row), kind="briefing")
                await asyncio.to_thread(db.mark_candidates_pushed, [row["id"] for row in told],
                                        now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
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

NOW, LOOK = "now", "look"          # 当场问的、对话里让看资料看完发的，时段记成 now 加时间、look 加编号
SAYS = "says"                      # 消息里只是说明的一段，不用点
NOW_GAP = timedelta(minutes=30)    # 两条之间至少隔多久
LEFT_OUT = 25                      # 没单独列出来的到期待办，最多写几件的名字
TOLD_ITEMS, TOLD_DAYS = 10, 7      # 自己改好的一条消息最多列几处、往回看几天
READ_WAIT = timedelta(minutes=30)  # 正在读资料时最多等多久
NOW_ITEMS = 10                     # 一条最多几件，多出来的等这一张点完再发


async def push_now(now: datetime | None = None) -> int:
    """定时任务，每 5 分钟一次：读资料、会议时看到已经记着的事有变化（做完了、解除了、改期、有进展、说法不一致），
    发卡片问，点了才改，不等早上那条，也不占每天的件数。免打扰时段里看到的，过了再问。
    后台每周整理时想到的（origin=review）没有新依据，留给定时消息。返回发出的条数。"""
    now = (now or datetime.now(timezone.utc)).astimezone(db.SHANGHAI)
    if await asyncio.to_thread(candidates.quiet_now, now):
        return 0
    sent, handled = 0, set()
    for user in await asyncio.to_thread(people):
        try:
            rows = (await asyncio.to_thread(_fresh, user, now))[:NOW_ITEMS]
            if rows and await _send(user["open_id"], f"{NOW}{now:%H%M}", _entries(rows), now):
                sent += 1
                handled.update(row["id"] for row in rows)
        except Exception:
            log.exception("instant briefing failed recipient=%s", user["open_id"])
    if handled:
        await asyncio.to_thread(db.mark_candidates_pushed, sorted(handled), now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    return sent


def _entries(rows: list[dict], **extra) -> list[dict]:
    return [{"kind": "new", "id": row["id"], "key": f"new:{row['id']}", **extra} for row in rows]


def _told(rows: list[dict]) -> list[dict]:
    """系统自己改好的（autonomy.py）：列在要问的后面，只是告诉一声，可以撤回。"""
    more = len(rows) - TOLD_ITEMS
    return _entries(rows[:TOLD_ITEMS], told=1) + (
        [{"kind": SAYS, "text": f"另外还更新了 {more} 处。问我「你最近替我改了什么」，可以逐条看、逐条撤回。"}] if more > 0 else [])


def changed_by_itself(user: dict, now: datetime) -> list[dict]:
    """系统自己改的、还没告诉过这个人的。"""
    since = (now - timedelta(days=TOLD_DAYS)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return [row for row in db.told_nobody(quiet.projects_of(user), since)
            if access.can_review(user, row["project"], row["target_type"], row["payload"])]


async def _send(open_id: str, slot: str, items: list[dict], now: datetime) -> bool:
    """记下并发出一条不定时的消息；这个时段已经有了、没发成的不算。"""
    briefing_id = await asyncio.to_thread(db.add_briefing, open_id, now.date().isoformat(), slot, items, 0,
                                          now.strftime("%Y-%m-%d %H:%M:%S"))
    if not briefing_id:
        return False
    try:
        await notify.push(open_id, await asyncio.to_thread(card, db.get_briefing(briefing_id)), kind="briefing")
    except Exception:
        await asyncio.to_thread(db.delete_briefing, briefing_id)
        raise
    return True


async def send_look(user: dict, run_id: int, rows: list[dict], said: str, told: list[dict] = (), part: bool = False) -> bool:
    """对话里让看的资料看完了（looking.py）：要定的逐条列出来，再列自己改好的（told），看了哪些写在最后。part：还没看完。
    本人在等，不避开免打扰时段。"""
    now = datetime.now(timezone.utc).astimezone(db.SHANGHAI)
    sent = await _send(user["open_id"], f"{LOOK}{run_id}", [*_entries(rows), *_told(told),
                                                            {"kind": SAYS, "text": said, **({"part": 1} if part else {})}], now)
    await asyncio.to_thread(db.mark_candidates_pushed, [row["id"] for row in (*rows, *told)], now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    return sent


def _unanswered(entry: dict) -> bool:
    row = next(iter(db.get_candidates([entry["id"]])), None) if entry["kind"] == "new" else None
    return bool(row) and row["status"] == "pending" and _live(row)


def _fresh(user: dict, now: datetime) -> list[dict]:
    """这个人还没被问过的、已经记着的事的变化：能关的在前，依据越实的越前。刚发过一条的先等等；别的变化等这个项目的资料读完一起问；
    上一张还有没点的，只加问能不能关的。"""
    day, recent = now.date(), (now - READ_WAIT).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    today = [row for row in db.list_briefings(user["open_id"], day.isoformat())]
    last = max((row["created_at"] for row in today if row["slot"].startswith(NOW)), default="")
    if last and now - datetime.strptime(last, "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.SHANGHAI) < NOW_GAP:
        return []
    asked, reader = {entry.get("key") for row in today for entry in row["items"]}, Reader(user, day, quiet.projects_of(user))
    reading = {run["project"] for run in db.list_absorb_runs(statuses=("queued", "running")) if run["created_at"] >= recent}
    waiting = any(_unanswered(entry) for row in today if row["slot"].startswith((NOW, LOOK)) for entry in row["items"])
    rows = [row for row in db.list_candidates(projects=reader.projects, background=True, unpushed=True)
            if row["origin"] != "review" and f"new:{row['id']}" not in asked and _askable(row, reader)
            and (candidates.closing(row["payload"]) or candidates.updating(row) and not waiting and row["project"] not in reading)
            ] if reader.projects else []
    order = ("sent", "got", "", "done", "draft")
    return sorted(rows, key=lambda row: (not candidates.closing(row["payload"]), row["payload"].get("field") == "note",
                                         order.index((row["payload"].get("evidence") or {}).get("how") or "")))


# ── 卡片 ────────────────────────────────────────────────────

def asks(entry: dict) -> bool:
    """这一项是要人定的，不是说明，也不是告诉一声。"""
    return entry["kind"] != SAYS and not entry.get("told")


def _project_of(entry: dict) -> str:
    """一条消息里混着几个项目时，写明这件是哪个项目的。"""
    if entry["kind"] == "todo":
        return (db.get_todo(entry["id"]) or {}).get("project") or ""
    if entry["kind"] == "ask":
        return (db.get_question(entry["id"]) or {}).get("subject") or ""
    if entry["kind"] in ("new", "chase"):
        return next((row["project"] for row in db.get_candidates([entry["id"]])), "")
    return entry.get("project") or ""


def _filed(row: dict) -> str:
    """上一条定时消息以后，系统自己归到项目的会议：顺带说一句，归错了好纠正。"""
    since = (date.fromisoformat(row["day"]) - timedelta(days=MEETING_DAYS)).isoformat()
    earlier = max((old["created_at"] for old in db.list_briefings(row["open_id"], since)
                   if old["slot"] in (AM, PM) and old["items"] and old["created_at"] < row["created_at"]), default=since)
    found: dict[str, list[str]] = {}
    for meeting in db.filed_meetings(row["open_id"], sorted(routing.CORRECTABLE), earlier, row["created_at"]):
        found.setdefault(meeting["project"], []).append(f"《{_clean(meeting['title'] or '未命名会议', 30)}》")
    if not found:
        return ""
    said = "；".join(f"{''.join(names[:3])}{f'等 {len(names)} 场会议' if len(names) > 3 else ''}记到 {project} 了"
                    for project, names in found.items())
    return f"顺带说一声：会议{said}。不对就直接跟我说。"


def _left_out(row: dict, reader: Reader) -> str:
    """件数有限、没单独列出来的到期待办：逾期的、今天到期的写出名字，后面几天的只说几件。按现在的状态算，处理过的不再提。"""
    reader.projects = reader.projects or quiet.projects_of(reader.user)
    shown = {entry["id"] for entry in row["items"] if entry["kind"] == "todo"} | {
        found["target_id"] for found in db.get_candidates([entry["id"] for entry in row["items"] if entry["kind"] in ("new", "chase")])
        if found["target_type"] == "todo"}
    groups: dict[str, list[str]] = {}
    for found in _find_due(reader):
        if found.entry["id"] not in shown and (todo := db.get_todo(found.entry["id"])):
            due = date.fromisoformat(found.entry["due"])
            said = "已经逾期" if due < reader.day else due_reminder.when(due, reader.day)
            groups.setdefault(said, []).append(_clean(todo["title"], 40) + (f"（{todo['due_date'][5:]}）" if due < reader.day else ""))
    now = {said: titles for said, titles in groups.items() if said in ("已经逾期", "今天到期")}
    lines = [f"另外 {len(titles)} 件{said}：\n" + "\n".join(f"· {title}" for title in titles[:LEFT_OUT])
             + (f"\n还有 {len(titles) - LEFT_OUT} 件" if len(titles) > LEFT_OUT else "") for said, titles in now.items()]
    lines += [f"另外还有 {len(titles)} 件{said}。" for said, titles in groups.items() if said not in now]
    return "\n".join([*lines, "哪件做完了、要改到哪天，直接跟我说就行。"]) if lines else ""


def card(row: dict, *, opened: int | None = None) -> dict:
    """一条定时消息，按库里现在的状态画。opened：点了「换个日子」、要展开的那件。"""
    reader = Reader(db.get_user(row["open_id"]) or {"open_id": row["open_id"]}, date.fromisoformat(row["day"]))
    named = [_project_of(entry) for entry in row["items"]]
    mixed, blocks, left, easy = len(set(filter(None, named))) > 1, [], 0, 0
    for index, entry in enumerate(row["items"]):
        if entry["kind"] == SAYS:
            blocks.append(views.text(entry["text"]))
            continue
        kind = _KINDS.get(entry["kind"])
        shown = kind.show(entry, row["changes"].get(str(index)), reader) if kind else None
        if not shown:
            blocks += [views.text(f"{index + 1}. 这件事已经不用你管了"), views.divider()]
            continue
        left += not shown.done
        easy += not shown.done and _easy(entry)
        text = "\n".join(filter(None, [f"{index + 1}. {shown.text}", shown.done]))
        if mixed and named[index]:
            text = text.replace("\n", f"（{named[index]}）\n", 1) if "\n" in text else f"{text}（{named[index]}）"
        rows = [shown.buttons, *([shown.more] if opened == index else [])]
        if entry.get("told") and not (index and row["items"][index - 1].get("told")):
            blocks.append(views.text("**这些已经改好了，不对就撤回：**"))
        blocks.append(views.text(text))
        for buttons in rows:
            made = [views.button(label, {"action": f"brief_{verb}", "b": row["id"], "i": index, **extra}, style)
                    for label, verb, style, extra in buttons]
            blocks += [views.actions(made[at:at + BUTTONS_PER_ROW]) for at in range(0, len(made), BUTTONS_PER_ROW)]
        blocks.append(views.divider())
    if row["more"] and (left_out := _left_out(row, reader)):
        blocks.append(views.text(left_out))
    if not row["slot"].startswith(NOW) and (filed := _filed(row)):
        blocks.append(views.text(filed))
    projects, told = list(dict.fromkeys(filter(None, named))), sum(bool(entry.get("told")) for entry in row["items"])
    hello = "早上好" if int(row["created_at"][11:13]) < 12 else "下午好"
    about = f"{projects[0]} " if len(projects) == 1 else ""
    if row["slot"].startswith((NOW, LOOK)):
        if easy > 1:
            blocks.append(views.actions([views.button("都记下来" if easy == left else f"进展和改动都记下来（{easy} 处）",
                                                      {"action": "brief_all", "b": row["id"], "i": 0}, "primary")]))
        looked, asked = row["slot"].startswith(LOOK), any(map(asks, row["items"]))
        part = any(entry.get("part") for entry in row["items"])
        seen = "先看了一部分" if part else "看完了"
        title = (f"{f'{seen}，' if looked else ''}{about}有 {left} 件事看起来可以关了" if left and not easy else
                 f"{seen if looked else '读了新资料'}，{about}有 {left} 处要跟你对一下" if left else
                 f"✅ {about}处理好了" if asked else f"{seen}，{about}更新了 {told} 处" if told else
                 f"{seen}，{'还' if part else ''}没有要更新的")
        return views.card(title, blocks, tone="blue" if left else "green")
    if not left and told and not any(map(asks, row["items"])):
        return views.card(f"{hello}，{about}更新了 {told} 处", blocks, tone="blue")
    if not left:
        return views.card(f"✅ {about}{'今早' if row['slot'] == AM else '下午'}说的事都处理好了", blocks, tone="green")
    return views.card(f"{hello}，{about}有 {left} 件事", blocks, tone="blue")


def latest_card(open_id: str) -> dict | None:
    """最近一条有内容的定时消息（菜单「查看早报」），按现在的状态重画。"""
    since = (datetime.now(db.SHANGHAI).date() - timedelta(days=HISTORY_DAYS)).isoformat()
    row = next((row for row in reversed(db.list_briefings(open_id, since)) if row["items"] and row["slot"] in (AM, PM)), None)
    return card(row) if row else None


# ── 按钮 ────────────────────────────────────────────────────

def _easy(entry: dict) -> bool:
    """可以和别的一起记下来的：进展、改动、新的事。能不能关的要一件件答。"""
    row = next(iter(db.get_candidates([entry["id"]])), None) if entry["kind"] == "new" else None
    return bool(row) and not candidates.closing(row["payload"])


def _take_all(row: dict, reader: Reader) -> dict:
    done, failed = 0, 0
    for entry in row["items"]:
        if entry["kind"] == "new" and _unanswered(entry) and _easy(entry):
            result = candidates.review(entry["id"], reader.open_id, approve=True)
            done, failed = done + result["ok"], failed + (not result["ok"])
    return _toast("error" if failed else "success", f"记下了 {done} 处，点错可以撤回" + (f"；{failed} 处没记成" if failed else "") if done or failed
                  else "都处理过了", db.get_briefing(row["id"]))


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
    if verb == "all":
        return _take_all(row, Reader(user, date.fromisoformat(row["day"])))
    if entry["kind"] not in _KINDS:
        return _toast("info", "这个按钮已经失效")
    try:
        text, change = _KINDS[entry["kind"]].act(entry, row["changes"].get(str(index)),
                                                 Reader(user, date.fromisoformat(row["day"])), verb, value)
    except (Refused, ValueError) as exc:
        return _toast("error", str(exc), row)
    except ops.OpError as exc:
        return _toast("error", exc.message, row)
    db.note_briefing_change(row["id"], index, change)
    return _toast("success", text, db.get_briefing(row["id"]))


# ── 对话里改了什么（candidates.view 在无感支持的项目里用这个画法） ────────────────────

def _change_text(row: dict) -> tuple[str, str, str, str]:
    """(说的是什么, 记下以后怎么说, 同意的按钮, 不同意的按钮)。不带编号，不用内部说法。"""
    item, kind = row["payload"], str(row["payload"].get("kind") or "")
    if row["status"] == "pending" and not row.get("batch") and row["target_type"] in _LEDGER and row["op"] in ("add", "update"):
        text, yes, no = _new_text(row)          # 会议和资料里读到的：带出处，问法和定时消息里一样
        return text, "", yes, no
    name = _clean(item.get("title") or item.get("entity_title") or item.get("name"))
    if row["op"] == "merge":
        titles = "、".join(f"「{_clean(title, 30)}」" for title in item.get("merged_titles") or [])
        return f"**{_clean(item.get('entity_title'))}**\n{titles}并到这一条", "✅ 并好了", "并起来", "不用"
    if row["op"] == "link":
        source = source_text(item)
        return f"**{name}**\n就是{source or '会议'}里说的那件事", "✅ 记下出处了", "对", "不是"
    if candidates.closing(item):
        return f"**{name}**", {"done": "✅ 做完了，关掉了", "resolved": "✅ 解除了，关掉了"}.get(item["value"], "✅ 关掉了"), "关掉", "不用"
    if item.get("field") == "note":
        return f"**{name}**\n{_clean(item.get('value'), 200)}", "✅ 记上进展了", "记下来", "不用"
    if kind in ("update_todo", "update_fact"):
        return f"**{name}**\n{_clean(wording.change_text(item))}", "✅ 改好了", "改过去", "不改"
    if kind == "new_schedule":
        return (f"**{_clean(item.get('when_text'))}**\n{name}\n第一次：{item.get('first_run', '')}", "✅ 定好了，到时候提醒你", "定下来", "不用")
    if row["target_type"] in _LEDGER:
        meta = "，".join(filter(None, [
            _noun(row), f"{_clean(item.get('owner'), 20)} 负责" if item.get("owner") else "",
            f"{_due(item['due_date'])} 到期" if item.get("due_date") else "",
            f"代替原来的「{_clean(item.get('entity_title'), 30)}」" if row["op"] == "supersede" else ""]))
        return f"**{name}**\n{meta}", "✅ 记下了", "记下来", "不用"
    head, _, detail = wording.suggestion_row_text(item).partition("\n")
    return "\n".join(filter(None, [quiet.soften(head), _clean(quiet.soften(detail), 200)])), "✅ 记下了", "记下来", "不用"


def change_line(row: dict) -> str:
    """一条已经改过的，写成一行：说的是什么、改成了什么。"""
    text, done, *_ = _change_text({**row, "status": "approved"})
    return "，".join(filter(None, [text.replace("**", "").replace("\n", "，"), done.removeprefix("✅ ")]))


def changes_card(items: list[dict], *, remaining: int | None = None, title: str = "") -> dict:
    """对话里记下的、要本人点一下的改动，和主动来看的「还没确认的事」。按钮和 candidates.view 是同一套，状态每次从库里读。"""
    base = {"ids": [c["id"] for c in items], **({"inbox": 1} if remaining is not None else {})}
    mixed, blocks = len({c["project"] for c in items}) > 1, []
    for row in items:
        text, done, yes, no = _change_text(row)
        if mixed:
            text = text.replace("\n", f"（{row['project']}）\n", 1) if "\n" in text else f"{text}（{row['project']}）"
        similar, buttons = row["payload"].get("similar"), []
        if row["status"] == "pending":
            if similar and row["op"] == "add":
                text += f"\n和已有的有点像：{_clean(quiet.soften(similar.get('note', '')), 80)}"
            buttons = [views.button(yes, {"action": "candidate_approve", "id": row["id"], **base}, "primary"),
                       views.button(no, {"action": "candidate_ignore", "id": row["id"], **base})]
        else:
            state = {"approved": done, "ignored": "⏭ 没有动", "expired": "已经过时，没有记", "reverted": "↩️ 已撤回"}.get(
                row["status"], f"没记成：{_clean(quiet.soften(row.get('error') or '原来的内容可能已经改过'), 100)}")
            source = "" if row.get("batch") or row["op"] == "link" else source_text(row["payload"])
            text += "\n".join(["", *([f"出自{source}"] if source else []), state])
            if row["status"] == "approved" and row["reviewer"] and ledger.can_undo(row["target_type"], row["payload"]):
                buttons = [views.button("撤回", {"action": "candidate_undo", "id": row["id"], **base})]
        blocks += [views.item(text, buttons), views.divider()]
    waiting, done = (sum(c["status"] == status for c in items) for status in ("pending", "approved"))
    foot = []
    if waiting > 1:
        foot += [views.button("都记下来", {"action": "candidate_approve_all", **base}, "primary"),
                 views.button("都不用", {"action": "candidate_ignore_all", **base})]
    if (remaining or 0) > 0:
        blocks.append(views.text(f"后面还有 {remaining} 件。"))
        foot.append(views.button("看下一批", {"action": "candidate_more", **base}))
    if foot:
        blocks.append(views.actions(foot))
    title = title or (f"还有 {waiting} 件等你说一声" if waiting and done else f"这 {waiting} 件要记吗？" if waiting > 1 else "这件事要记吗？"
             if waiting else f"✅ 记下了{f' {done} 件' if done > 1 else ''}" if done else "处理好了")
    return views.card(title, blocks, tone="blue" if waiting else "green")


# ── 对话里用 ──────────────────────────────────────────────────

def unconfirmed(row: dict) -> dict:
    """一条还没确认的事，给对话模型看：说了什么、谁负责、什么时候、出自哪里。"""
    item = row["payload"]
    evidence, conflict = item.get("evidence") or {}, item.get("conflict") or {}
    kind = "待办" if row["target_type"] == "todo" else wording.TYPE_LABELS.get(item.get("type", ""), "事项")
    about = f"对已有{kind}「{_clean(item.get('entity_title'))}」的改动" if row["op"] != "add" else f"新{kind}"
    shown = {"id": f"N{row['id']}", "what": about, "title": _clean(item.get("title") or item.get("entity_title")),
             "change": _clean(wording.change_text(item), 200) if item.get("field") else "",
             "body": _clean(item.get("body"), 200), "owner": item.get("owner") or "", "due_date": item.get("due_date") or "",
             "earlier": _clean(conflict.get("old"), 200), "source": source_text(item), "file": evidence.get("ref") or "",
             "quote": _clean(evidence.get("quote"), 120), "project": row["project"], "read_at": row["created_at"][:10],
             "later_material": f"{_place(later['ref'], later['date'])}：{_clean(later['quote'], 120)}" if (later := item.get("later")) else "",
             "mentioned_again": "、".join(_place(more["ref"], more["date"]) for more in item.get("again") or [])}
    return {key: value for key, value in shown.items() if value}


def _spoken(entry: dict) -> str:
    """消息里的一件事，写给对话模型看：带编号，方便它直接去查、去改。"""
    if entry["kind"] == "todo" and (todo := db.get_todo(entry["id"])):
        return f"待办 #T{todo['id']} {_clean(todo['title'])}"
    if entry["kind"] == "ask" and (row := db.get_question(entry["id"])):
        return f"待答问题 Q{row['id']}：{_clean(row['text'], 120)}"
    if entry["kind"] in ("new", "chase") and (row := next(iter(db.get_candidates([entry["id"]])), None)):
        name = _clean(row["payload"].get("title") or row["payload"].get("entity_title"))
        if entry["kind"] == "chase":
            return f"待办 #T{row['target_id']} {name}：对方在催"
        if candidates.closing(row["payload"]):
            return f"N{row['id']} {name}：问用户是不是做完了、能不能关"
        return f"N{row['id']} 还没确认的事：{name}"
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
    if row := next((row for row in reversed(db.list_briefings(user["open_id"], since))
                    if any(entry["kind"] != SAYS for entry in row["items"])), None):
        lines = [f"{number}. {text}{'（已经改好，只是告诉用户一声）' if entry.get('told') else ''}"
                 for number, entry in enumerate(row["items"], 1) if (text := _spoken(entry))]
        parts.append(f"{row['day']} 发给用户的消息，用户说「第 2 件」「早上那条」时指的是它：\n" + "\n".join(lines))
    waiting = len(db.list_candidates(projects=names, background=True))
    if waiting:
        parts.append(f"会议和资料里读到、用户还没确认的事有 {waiting} 条，不在待办和事项里。答待办、风险、进展、"
                     "谁负责什么这类问题时，一并用 query_unconfirmed 查；用到的要写明出处，并说明还没有跟用户确认过。")
    parts.append("用户对 N 开头的某件事表了态（「记下来」「关掉吧」「第 2 件发了」「不用管」「还没完」），用 answer_unconfirmed 交上去，"
                 "不要另提一条新的；说会议是哪个项目的，用 file_meeting。N 编号只给工具用，不写进答复。")
    parts.append(f"跟用户只说事情本身，不要提这些内部说法：{'、'.join(quiet.JARGON)}。")
    return "## 定时消息和说话方式\n" + "\n".join(parts)
