"""记忆自动更新（v1.39.0）：资料、会议里读到已经记着的事有变化时，哪些直接改、哪些先发卡片问。只对打开了无感支持的项目生效。

三档（设置 ``memory_auto_update``，按项目选，对话里也能改）：

* 低：每条都先问。
* 中：进展、日期、负责人、优先级直接改；关闭、解除先问。
* 高：文件里明说这件事已经完成、已经解除的，也直接关；只有几个词一样、批次对不上的先问（_about）。聊天、录音、会议里口头说的不算：「先把样件给寄了」多半是打算。

不分档都守的：说法矛盾的、被新结论取代的先问；日期、负责人、优先级现在的值是本人亲口说的、亲手改的，资料说法不同时先问，
查不出是谁写的也当成本人写的；本人答过「还没完」的先问；每周整理猜的（origin=review）不自动写；新提到的事不归这里管，照旧先记着。
直接改的记在 ``ACTOR`` 名下，和点了同意的一样留记录、能撤回，看完资料的卡片和早上那条消息里会列出来（briefing.py）。
"""
from __future__ import annotations

import re

import db
import ledger
import quiet
import settings
import similarity

ACTOR = "system:quiet"
LOW, MEDIUM, HIGH = "low", "medium", "high"
NAMES = {LOW: "低", MEDIUM: "中", HIGH: "高"}
MEANS = {
    LOW: "每条更新都先发卡片问你，点了才改",
    MEDIUM: "有新进展、改日期、换负责人、改优先级的直接改；关闭待办、解除风险先问你",
    HIGH: "中档直接改的都直接改；文件里明说这件事已经完成、已经解除，或者微信里已经把文件发给对方的，也直接关掉；聊天和录音里口头说的、拿不准的先问你",
}
ALWAYS = ("三档都一样：直接改了什么都会告诉你，每条都能撤回；你亲口说过、亲手改过的日期、负责人和优先级，资料里说法不同时先问你；"
          "说法互相矛盾的先问你；新提到的事先记着，关键时才问。")
LEVEL = settings.define(
    "memory_auto_update", group=quiet.GROUP, label="记忆自动更新", kind="choice", default=MEDIUM, per_project=True,
    choices=tuple((level, f"{NAMES[level]}：{MEANS[level]}") for level in NAMES),
    description=f"读资料、会议时发现已经记着的事有变化，哪些直接改、哪些先问。{ALWAYS}在对话里说「记忆自动更新调到高」也能改。"
                "只对打开了无感支持的项目生效。")

ABOUT = 0.7                                 # 标题的字词有几成在那句话里，才算说的就是这件事
FROM = ("file", "meeting", "track")         # 资料、会议、对照工作区文件；每周整理的不算
VALUES = ("due_date", "owner", "priority")
_OVER = re.compile(r"已经?(?:[发交寄]|提交|交付|完成|解决|解除|消除|关闭|验收|签|定稿|到货)|(?:发出|寄出|提交|交付|完成|解决|解除|消除|关闭|搞定)了|"
                   r"通过(?:了|评审|验收)|闭环了")
_NOT_YET = re.compile(r"[没未尚待若如]|还[在要差有]|计划|准备|打算|预计|争取|将|会[在于]|快要?|差不多|基本|大概|大部分|部分|可能|应该|之后|以后再|"
                      r"[吗么呢吧把?？]|才能|要求|需要|除了|只有|初步|第一[版批稿]|\d+%|重新|再次|上次|以为|听说|据说|失败|回滚|是否|能否|可否|有没有|不[用再算]")
_FORM = re.compile(r"一并(?:送达|提交|提供|交付|附)|随(?:函|附|本|文|件|货)|详见|见附|附后|附上")      # 文件里的格式话，不说明真的发了
_STILL = re.compile(r"(?:仍|尚|依然)(?:待|未|没|在|需)|待(?:确认|定|反馈|回复)|未(?:定|确认)|还没[定有]|没有(?:变化|进展)")


def level(project: str) -> str:
    return LEVEL.get(project=project) if quiet.enabled(project) else LOW


def by_itself(row: dict) -> bool:
    """这条建议能不能不问就改。"""
    item, chosen = row["payload"], level(row["project"])
    if (chosen == LOW or row["status"] != "pending" or row["batch"] or row["origin"] not in FROM or row["op"] != "update"
            or row["target_type"] not in ("todo", "fact") or item.get("conflict") or not (item.get("evidence") or {}).get("ref")):
        return False
    record = (db.get_todo if row["target_type"] == "todo" else db.get_fact)(row["target_id"])
    if not record or record["status"] not in ("open", "active"):
        return False
    if item["field"] == "note":
        return bool(item.get("chasing")) or _moved_on(str(item["value"]), str(item["evidence"].get("quote") or ""))
    if item["field"] in VALUES:
        return _not_the_users(row, str(record.get(item["field"]) or ""))
    return (chosen == HIGH and item["value"] in ("done", "resolved") and row["origin"] != "meeting" and _plainly_over(item["evidence"], record["title"], row["project"])
            and not _said_not_yet(row))


def _not_the_users(row: dict, current: str) -> bool:
    """现在的值空着，或者查得到是从资料、会议里来的，而且那份依据不比这份新。"""
    if not current:
        return True
    field = row["payload"]["field"]
    for old in db.decided_on(row["target_type"], row["target_id"]):
        payload = old["payload"]
        value = payload.get("value") if payload.get("field") == field else payload.get(field) if old["op"] != "update" else None
        if old["status"] != "approved" or value in (None, ""):
            continue
        return (not old["batch"] and ledger.normalize(str(value)) == ledger.normalize(current)
                and str((payload.get("evidence") or {}).get("date") or "") <= str(row["payload"]["evidence"].get("date") or ""))
    return False


def _moved_on(value: str, quote: str) -> bool:
    """真有进展。依据只是文件里的格式话，或者说的是还没变（「仍待确认」），就问一句。"""
    return not _FORM.search(quote) and not _STILL.search(value)


def _about(title: str, said: str, project: str = "") -> bool:
    """这句话说的就是标题这件事：标题的字词大半都在里面，批次、型号也对得上。只有一两个词一样的不算，「样件图纸已完成」
    不是「寄样件」做完了。"""
    title = title.replace(project, "") if project else title
    whole, common = set(similarity.grams(title)), similarity.grams(said)
    return (bool(whole) and sum(gram in common for gram in whole) >= ABOUT * len(whole)
            and similarity.marks(title) <= similarity.marks(said))


def _plainly_over(evidence: dict, title: str, project: str = "") -> bool:
    """微信里把文件发给了对方；或者文件里找得到这句话，说的就是这件事、已经完了，不是口头话、格式话。"""
    quote = str(evidence.get("quote") or "")
    return evidence.get("how") == "sent" or bool(
        evidence.get("exact") and not evidence.get("spoken") and not evidence.get("how")
        and not _NOT_YET.search(quote) and not _FORM.search(quote)
        and any(_OVER.search(said) and _about(title, said, project) for said in re.split(r"[。；;！!\n]", quote)))


def _said_not_yet(row: dict) -> bool:
    return any(old["status"] == "ignored" and old["payload"].get("field") == "status"
               for old in db.decided_on(row["target_type"], row["target_id"]))
