"""发件箱：所有主动推送（审批结果、洗盘和状态汇报、待审建议、资料分拣、定时任务提醒、服务通知……）
都经这里发出。

每条先记进 outbox（收件人、类别、项目、内容），再交给渠道发送：

* 飞书：现在唯一会主动推的渠道。发送失败按 RETRY_DELAYS 退避重试，最后一次失败记为 failed；
  超过 RETRY_WITHIN 的旧消息不再补发，免得过时的提醒半天后才冒出来。
* 网页：不主动推，网页端按收件人列通知（notice.list）、标已读，发送失败的也照样能看到。
  没绑定飞书的中性账号（accounts.py）只走这个渠道。

调用方只管 push，记下就算交付：不再自己捕获发送异常、也不用为失败重推（重推会和这里的重试重复）。
渠道可以替换或新增（CHANNELS），测试里也可以换成假的。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

import access
import accounts
import db
import ops
import views

log = logging.getLogger(__name__)

# 推送类别：网页通知列表按它分组；新增推送时在这里登记
KINDS = {
    "account": "账号与项目申请",
    "approval": "待审批",
    "report": "洗盘与状态汇报",
    "candidates": "待审建议",
    "absorb": "资料吸收",
    "intake": "资料分拣",
    "onboarding": "项目启动",
    "schedule": "定时任务",
    "due": "到期提醒",
    "briefing": "今天的事",
    "files": "项目文件改动",
    "service": "服务通知",
    "card_update": "卡片改写",            # notify.replace：改已发的卡片，不列在通知里
}

RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=30))
RETRY_WITHIN = timedelta(hours=12)
KEEP_DAYS = 30
PARALLEL = 8


async def _feishu(open_id: str, content: str | dict) -> str:
    import config
    import feishu
    target = accounts.feishu_id(open_id)
    if not target:
        raise RuntimeError("账号没有绑定飞书")
    ref = await feishu.send_reply_to_user(target, content, config.FEISHU_APP_ID, config.FEISHU_APP_SECRET)
    return ref if isinstance(ref, str) else ""


async def _web(open_id: str, content: str | dict) -> str:
    """网页端不主动推：记在发件箱里就是送达，本人在网页通知列表里看。"""
    return ""


CHANNELS = {"feishu": _feishu, "web": _web}
DEFAULT_CHANNEL = "feishu"


def channel_for(open_id: str) -> str:
    """绑定了飞书（含老账号）走飞书，只有网页登录的中性账号走网页。"""
    return DEFAULT_CHANNEL if accounts.feishu_id(open_id) else "web"


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _now() -> datetime:
    return datetime.now()


def _pack(content: str | dict) -> dict:
    if views.is_view(content):
        return {"view": content}
    if isinstance(content, dict):
        return {"card": content}
    return {"text": str(content)}


def _unpack(stored: dict) -> str | dict:
    for key in ("view", "card"):
        if key in stored:
            return stored[key]
    return stored.get("text", "")


def preview(content: str | dict, limit: int = 500) -> str:
    """纯文本摘要。"""
    if views.is_view(content):
        return views.plain(content, limit)
    if isinstance(content, dict):
        import feishu
        return feishu.card_text(content, limit)
    text = str(content).strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


async def _deliver(row: dict) -> str:
    """按记录发一次：普通推送交给渠道发新消息；notify.replace 的记录（content 带 replace）改那条已发的消息。
    返回渠道给的消息引用；失败抛异常。"""
    target = (row.get("content") or {}).get("replace")
    if target:
        change = UPDATERS.get(row["channel"])
        if change is None:
            raise LookupError(f"渠道 {row['channel']} 不能改已发的消息")
        if not await change(target, _unpack(row["content"])):
            raise RuntimeError("渠道没有改成")
        return target
    send = CHANNELS.get(row["channel"])
    if send is None:
        raise LookupError(f"没有渠道 {row['channel']}")
    return await send(row["open_id"], _unpack(row["content"]))


async def _attempt(row: dict) -> bool:
    """发一次；成功记 sent，失败安排下一次重试或记 failed（渠道不存在时直接 failed）。返回是否发出。"""
    attempts = row["attempts"] + 1
    try:
        ref = await _deliver(row)
    except LookupError as exc:
        await asyncio.to_thread(db.update_outbox, row["id"], status="failed", attempts=attempts, error=str(exc))
        return False
    except Exception as exc:
        now = _now()
        created = datetime.strptime(row["created_at"], "%Y-%m-%d %H:%M:%S") if row.get("created_at") else now
        later = now + RETRY_DELAYS[attempts - 1] if attempts <= len(RETRY_DELAYS) else None
        give_up = later is None or later - created > RETRY_WITHIN
        log.warning("outbox %s to %s failed (attempt %d%s): %s", row["id"], row["open_id"], attempts,
                    ", giving up" if give_up else "", exc)
        await asyncio.to_thread(db.update_outbox, row["id"], status="failed" if give_up else "retry",
                                attempts=attempts, error=str(exc)[:300], next_at="" if give_up else _stamp(later))
        return False
    await asyncio.to_thread(db.update_outbox, row["id"], status="sent", attempts=attempts, error="", next_at="",
                            ref=ref or "", sent_at=_stamp(_now()))
    return True


async def push(open_id: str, content: str | dict, *, kind: str, project: str = "",
               channel: str | None = None) -> int | None:
    """记一条并马上发一次。返回发件箱编号（没有收件人时 None）。发送失败不抛，由 retry_due 补发。"""
    if not open_id:
        return None
    if kind not in KINDS:
        raise ValueError(f"未登记的推送类别：{kind}")
    outbox_id = await asyncio.to_thread(db.add_outbox, open_id, _pack(content), kind=kind, project=project or "",
                                        preview=preview(content), channel=channel or channel_for(open_id),
                                        created_at=_stamp(_now()))
    await _attempt(await asyncio.to_thread(db.get_outbox, outbox_id))
    return outbox_id


async def push_many(open_ids, content: str | dict, *, kind: str, project: str = "",
                    channel: str | None = None) -> list[int]:
    """同一内容发给多人（去重，最多 PARALLEL 个并发）。"""
    slots = asyncio.Semaphore(PARALLEL)

    async def one(open_id):
        async with slots:
            return await push(open_id, content, kind=kind, project=project, channel=channel)

    targets = list(dict.fromkeys(filter(None, open_ids)))
    return [i for i in await asyncio.gather(*(one(o) for o in targets)) if i]


async def _feishu_update(ref: str, content: str | dict) -> bool:
    import config
    import feishu
    if not isinstance(content, dict):
        return False                       # 文字消息不能改，只能另发
    return await feishu.update_message_card(ref, content, config.FEISHU_APP_ID, config.FEISHU_APP_SECRET)


async def _web_update(ref: str, content: str | dict) -> bool:
    return True                            # 网页通知列表读的就是发件箱里的内容


UPDATERS = {"feishu": _feishu_update, "web": _web_update}


async def update(outbox_id: int | None, content: str | dict) -> int | None:
    """把已推送的一条换成新内容（比如回执在分拣完成后改写）。

    渠道能原地改就改；改不了（消息已撤回、文字消息、渠道不支持）就把新内容作为新的一条推送。
    还没发出去的直接换内容，等重试时发新的。返回现在显示新内容的发件箱编号。"""
    row = await asyncio.to_thread(db.get_outbox, outbox_id) if outbox_id else None
    if row is None:
        return None
    await asyncio.to_thread(db.replace_outbox_content, outbox_id, _pack(content), preview(content))
    if row["status"] != "sent":
        return outbox_id
    change = UPDATERS.get(row["channel"])
    try:
        changed = bool(change and await change(row["ref"], content)) if row["ref"] or row["channel"] == "web" else False
    except Exception:
        log.exception("outbox %s update failed", outbox_id)
        changed = False
    if changed:
        return outbox_id
    log.warning("outbox %s not updated in place, sending the new content again", outbox_id)
    return await push(row["open_id"], content, kind=row["kind"], project=row["project"], channel=row["channel"])


async def replace(open_id: str, ref: str, content: str | dict, *, channel: str = DEFAULT_CHANNEL,
                  project: str = "") -> int | None:
    """把已发出的一条消息（渠道的消息引用 ref，比如飞书卡片的 message_id）改成新内容。

    和 push 一样先记进发件箱再改；改失败（网络、飞书报错）按 RETRY_DELAYS 重试。
    卡片按钮处理超时后的结果（actions.py）走这里。open_id 是触发它的人，只用来记账。"""
    if not ref:
        return None
    stored = {**_pack(content), "replace": ref}
    outbox_id = await asyncio.to_thread(db.add_outbox, open_id or "-", stored, kind="card_update",
                                        project=project or "", preview=preview(content), channel=channel,
                                        created_at=_stamp(_now()))
    await _attempt(await asyncio.to_thread(db.get_outbox, outbox_id))
    return outbox_id


async def retry_due() -> int:
    """定时任务：补发到了时间的失败推送。返回补发成功的条数。"""
    rows = await asyncio.to_thread(db.due_outbox, _stamp(_now()))
    sent = 0
    for row in rows:
        sent += await _attempt(row)
    return sent


def _reader(principal) -> str:
    if not principal.open_id or not access.is_active_user(principal.user):
        raise ops.OpError("no_permission", "只有已启用的账号有通知。")
    return principal.open_id


def _notice(row: dict) -> dict:
    return {"id": row["id"], "kind": row["kind"], "kind_name": KINDS.get(row["kind"], row["kind"]),
            "project": row["project"], "preview": row["preview"], "status": row["status"],
            "created_at": row["created_at"], "read": bool(row["read_at"]),
            **({"view": row["content"]["view"]} if "view" in (row.get("content") or {}) else {})}


@ops.op("notice.list", "本人收到的通知（审批结果、汇报、待审建议等主动推送），新的在前，带未读数。", {
    "unread": {"type": "boolean", "description": "只看未读"},
    "before_id": {"type": "integer", "description": "翻页：只看编号小于它的"},
    "limit": {"type": "integer", "description": "条数，默认 20，最多 100"}})
def inbox(args, principal):
    open_id = _reader(principal)
    rows = db.list_outbox(open_id, unread=bool(args.get("unread")), before_id=args.get("before_id") or None,
                          limit=max(1, min(int(args.get("limit") or 20), 100)))
    return {"items": [_notice(r) for r in rows], "unread": db.count_unread_outbox(open_id)}


@ops.op("notice.read", "把本人的通知标为已读；不给编号时全部标为已读。", {
    "ids": {"type": "array", "items": {"type": "integer"}, "description": "通知编号"}}, mode="action")
def mark_read(args, principal):
    ids = args.get("ids")
    return {"marked": db.mark_outbox_read(_reader(principal), list(ids) if ids else None)}


def prune() -> int:
    return db.prune_outbox(KEEP_DAYS)
