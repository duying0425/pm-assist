"""渠道无关的一轮对话：用户一句话 → Agent 循环 → 答复、历史、待审建议、追问和「继续查」。

飞书（main._agent_turn）和网页端（web_app）都调这里：渠道只管「思考中」怎么显示、答复和
后续卡片怎么送到人。后续卡片尽量是视图（views.py），各渠道自己画；启动问题的「已记下」卡
仍是飞书卡片，网页端退回文字（feishu.card_text）。
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import access
import agent
import ai_client
import briefing
import candidates
import claims
import db
import looking
import marks
import memory
import onboarding
import people
import quiet
import views

log = logging.getLogger(__name__)

NOTHING_DONE = "这一轮没有提交任何改动，也没有发卡片；答复里说这次记下了、改好了或发了卡片的，都没有发生"

Progress = Callable[[str], Awaitable[None]]

CONTINUATION_ACTIONS = ("agent_continue", "agent_decline")
CLARIFY_ACTION = "clarify_option"


@dataclass
class Turn:
    reply: str = ""
    private: bool = False          # 答复用到了项目资料：不可转发
    followups: list[dict] = field(default_factory=list)   # 答复之后要发的卡：视图，或（启动问题）飞书卡片
    ok: bool = False               # 模型真的答了（超时、出错时为 False）


def history_limit() -> int:
    return ai_client.HISTORY.get()


def sender_info(user: dict, project: str | None = None, chat_type: str = "p2p") -> str:
    """注入 AI 的说话人描述（memory.sender_line：身份一行，私聊再加「我的档案」里的别名、职务和上级）。"""
    return memory.sender_line(user, project, chat_type)


def web_chat(user: dict) -> str:
    """网页端用的聊天编号：和本人的飞书私聊是同一个会话（历史、/clear、会话存档都共用），
    从没在飞书私聊过的人用 web:账号编号。"""
    key = user.get("open_id", "")
    return db.private_chat(key) or f"web:{key}"


# ── 模型正文里的旧格式块（兼容：模型仍可能写 ===CLARIFY=== / ===SUGGESTIONS===） ──

def _block(text: str, name: str) -> tuple[str, str | None]:
    start, end = text.find(f"==={name}==="), text.find(f"===END_{name}===")
    if start < 0 or end <= start:
        return text, None
    raw = text[start + len(name) + 6:end].strip()
    return (text[:start] + text[end + len(name) + 10:]).strip(), raw


def extract_clarify(text: str) -> dict | None:
    """从 AI 回复中解析 ===CLARIFY=== 块，返回 {q, opts} 或 None。"""
    raw = _block(text, "CLARIFY")[1]
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except Exception:
        log.warning("failed to parse CLARIFY JSON: %r", raw[:200])
        return None


def strip_clarify(text: str) -> str:
    return _block(text, "CLARIFY")[0]


def extract_suggestions(text: str) -> list[dict] | None:
    """从 AI 回复中解析 ===SUGGESTIONS=== 块，返回 items 或 None。"""
    raw = _block(text, "SUGGESTIONS")[1]
    if raw is None:
        return None
    try:
        items = json.loads(raw).get("items", [])
        return items if isinstance(items, list) else None
    except Exception:
        log.warning("failed to parse SUGGESTIONS JSON: %r", raw[:200])
        return None


def strip_suggestions(text: str) -> str:
    return _block(text, "SUGGESTIONS")[0]


def sanitize_execution_claims(text: str, will_send_card: bool = False, *, plain: bool = False,
                              nothing: bool = False, some_written: bool = False) -> str:
    """模型说「已记录」但其实没写库时，在答复前面说清楚台账没改。plain：用平常的说法（无感支持的项目）。
    nothing：这一轮什么都没做、也没有卡片要发，说「发了卡片」的也要说清楚。
    some_written：有的已经直接写入，有的还等人点卡片。"""
    if not (claims.written(text, plain=plain) or nothing and claims.carded(text)):
        return text
    if plain:
        if will_send_card and some_written:
            return "**提示：** 只记下了一部分，其余的点一下卡片才会记下来。\n\n" + text
        return ("**提示：** 下面说到的还没有记，点一下卡片才会记下来。\n\n" if will_send_card else
                "**提示：** 这次什么都没有改，也没有发新的卡片。"
                + ("下面说记下了、改好了或发了卡片的，都没有做成。" if claims.this_turn(text) else "")
                + "要记的话，直接跟我说「记一下……」。\n\n") + text
    if will_send_card:
        return "**提示：** 下面提到的内容还没入库，已作为待审建议发卡片，点「入库」后才会写进台账。\n\n" + text
    return ("**提示：** AI 提及了可记录的信息，但本次没有生成待审建议，台账未改动。"
            "如需保存，请用 `/note`、`/risk add` 或 `/todo` 命令手动记录。\n\n" + text)


# ── 后续卡片（视图） ──

def continuation_view(id: str, calls: int, rounds: int, seconds: int, uncovered: str) -> dict:
    return views.card("是否继续查询", [
        views.text(f"本次查询已用完额度：工具调用 {calls} 次、{rounds} 轮、约 {seconds} 秒。"),
        views.text(f"未覆盖范围：{uncovered}" if uncovered else ""),
        views.actions([views.button("继续查", {"action": "agent_continue", "continuation_id": id}, "primary"),
                       views.button("到此为止", {"action": "agent_decline", "continuation_id": id})]),
        views.text("仅提问人可操作，30 分钟内有效。"),
    ], tone="yellow")


def clarify_view(question: str, opts: list[str], chat_id: str, sender: str, chat_type: str) -> dict:
    buttons = [views.button(opt, {"action": CLARIFY_ACTION, "text": opt, "chat_id": chat_id,
                                  "sender_open_id": sender, "chat_type": chat_type})
               for opt in [str(o) for o in opts if o][:4]]
    return views.card("需要确认一些信息", [
        views.text(f"**❓ {question}**"), views.divider(), views.actions(buttons), views.divider(),
        views.text("💬 也可以直接发送文字回复，我会根据你的回复继续作答。"),
    ], tone="yellow")


CONTINUATION_STATUS = {
    "running": "已开始继续查询。", "declined": "本次查询已结束。",
    "forbidden": "只有提问人可以操作，继续查询需要账号可用。",
    "expired": "这张卡片已过期，请重新提问。", "handled": "这张卡片已处理。",
}


# ── 一轮对话 ──

def with_pending_clarify(chat_id: str, ai_text: str) -> str:
    """有待回答的追问时，把这句话当作对它的补充，清掉追问。"""
    pending = db.get_pending_clarify(chat_id)
    if not pending:
        return ai_text
    db.clear_pending_clarify(chat_id)
    context = pending.get("context", "")
    return f"[补充信息：{ai_text}]（关于之前的问题：{context}）" if context else ai_text


async def run(chat_id: str, chat_type: str, user: dict, project: str | None, ai_text: str,
              question_id: int | None, *, continuation: dict | None = None,
              progress: Progress | None = None) -> Turn:
    """跑一轮 Agent：答复写进历史，待审建议进收件箱，追问记下；返回要给人看的东西。"""
    role = user.get("role", "member")
    history, summary = ([], "") if continuation else agent.history_messages(chat_id, user, history_limit(), project)
    result = None
    try:
        budget = agent.Budget.from_settings()
        result = await asyncio.wait_for(ai_client.converse(
            history=history, user=user, role=role, chat_id=chat_id, chat_type=chat_type,
            project=project, sender_info=sender_info(user, project, chat_type), summary=summary, progress=progress,
            budget=budget, continuation=continuation, question_id=question_id, ai_text=ai_text), budget.seconds + 30)
        reply = result.text
    except agent.ContinuationUnavailable as exc:
        reply = str(exc)
    except asyncio.TimeoutError:
        reply = "AI 响应超时，请稍后重试，或把问题拆小一些。"
        log.warning("AI chat timeout chat_id=%s", chat_id)
    except Exception:
        reply = "AI 响应出错，请稍后重试。"
        log.exception("AI chat error chat_id=%s", chat_id)

    clarify = (result.clarify if result else None) or extract_clarify(reply)
    clean = strip_clarify(reply)
    if result and result.proposals:
        suggestions = list(result.proposals)
    else:
        suggestions = [item for item in (extract_suggestions(clean) or [])
                       if isinstance(item, dict) and "meeting_item_id" not in item]
    clean = strip_suggestions(clean)
    if quiet.enabled(project):
        clean = await asyncio.to_thread(people.without_numbers, clean)
    if result and result.memory_notes:
        clean = clean.rstrip() + "\n\n" + marks.MEMORY + "\n" + "\n".join(result.memory_notes)
    staff = role in ("pm", "super_admin")

    # 这一轮什么都没做、没提、也没有卡片要发。续跑接着上一段答复，说的可能是上一段发的卡片，不算
    nothing = staff and bool(result) and not (continuation or result.acted or suggestions or clarify)
    # 历史保存用户看到的答复和工具轨迹（不含工具正文）；/clear 之后迟到的答复不写入
    if result:
        if continuation:
            db.add_message(chat_id, "user", "继续查", project=project or "", after_id=question_id)
        # 说了记下、发了卡片却什么都没做的，在轨迹里注明：不然下一轮它会把自己这句话当真
        trace = "\n".join(filter(None, [result.trace, NOTHING_DONE])) if nothing and claims.this_turn(clean) else result.trace
        db.add_message(chat_id, "assistant", clean, project=result.project, uses_files=result.used_files,
                       trace=trace, after_id=question_id)
        log.info("agent turn=%s chat=%s rounds_trace=%d proposals=%d clarify=%s",
                 result.turn_id, chat_id, len(result.trace.splitlines()), len(suggestions), bool(clarify))
    submitted = candidates.Submitted(None)
    if suggestions and staff:
        suggestion_project = (result.proposal_project if result and result.proposals else None) or project
        submitted = await asyncio.to_thread(
            candidates.submit_turn, chat_id, suggestion_project or "", user.get("open_id", ""), suggestions,
            direct=bool(result and result.from_user and not result.material) and chat_type == "p2p")
        log.info("queued suggestions chat_id=%s raw=%d card=%s stored=%d", chat_id, len(suggestions),
                 bool(submitted.view), submitted.stored)
    settled = result.settled if result else []
    if settled:      # 这一轮里对「还没确认的事」表了态的，和新记下的画在同一张卡上
        submitted.view = await asyncio.to_thread(lambda: candidates.view(db.get_candidates([*settled, *submitted.ids])))
    # 全部直接入库时答复说"已加入"是真的；还有待审的才提醒没入库
    plain = chat_type == "p2p" and quiet.enabled(project)
    wrote = submitted.stored or settled or plain and result and (result.answered or result.memory_notes)
    reply_text = clean if wrote and not submitted.pending else sanitize_execution_claims(
        clean, will_send_card=bool(submitted.pending), plain=plain, some_written=bool(wrote),
        nothing=nothing or bool(suggestions and staff and not submitted.ids and not (settled or clarify)))
    turn = Turn(reply=reply_text, private=bool(result and result.used_files), ok=bool(result))

    if result and result.continuation:
        turn.followups.append(continuation_view(**result.continuation))
    if submitted.view:
        turn.followups.append(submitted.view)
    if result and result.shown:
        turn.followups.append(await asyncio.to_thread(lambda: briefing.changes_card(
            db.get_candidates(result.shown), title="最近改过的，点错了可以撤回")))
    if clarify and staff and clarify.get("q"):
        db.save_pending_clarify(chat_id, clarify["q"], context=ai_text)
        turn.followups.append(clarify_view(clarify["q"], clarify.get("opts") or [], chat_id,
                                           user.get("open_id", ""), chat_type))
    # 本轮用 answer_question 记下的启动问题：答复后发带「撤销」的卡片
    if result and result.answered:
        turn.followups.append(await asyncio.to_thread(onboarding.answered_card, result.answered))
    if result:
        asyncio.create_task(ai_client.compact_history(chat_id, history_limit(), project))
        if staff and chat_type == "p2p" and result.reads:
            asyncio.create_task(_look_again(user, result.reads))
    return turn


async def _look_again(user: dict, reads: list[tuple[str, str]]) -> None:
    """这一轮读过的文件，答复以后带着已经记着的事再对一遍（looking.follow）。"""
    try:
        await asyncio.to_thread(looking.follow, user, reads)
    except Exception:
        log.exception("follow-up look failed user=%s", user.get("open_id"))


async def ask(chat_id: str, user: dict, text: str, *, chat_type: str = "p2p",
              project: str | None = None, progress: Progress | None = None) -> Turn:
    """一句新消息：接上待回答的追问，写进历史，跑一轮。project 不给时按单聊算（跟着人走）。"""
    if project is None and chat_type == "p2p":
        project = access.private_project(user)
    ai_text = with_pending_clarify(chat_id, text)
    question_id = db.add_message(chat_id, "user", ai_text, project=project or "")
    return await run(chat_id, chat_type, user, project, ai_text, question_id, progress=progress)


async def resume(saved: dict, *, progress: Progress | None = None) -> Turn:
    """点了「继续查」：用存下的进度接着查（只给提问人本人，账号要可用）。"""
    try:
        user = db.get_user(saved["open_id"])
        if not access.is_active_user(user):
            return Turn(reply="当前账号已停用，无法继续查询。")
        state = json.loads(saved["context"])
        return await run(saved["chat_id"], saved["chat_type"], user, saved["project"], state["ai_text"],
                         state["question_id"], continuation=saved, progress=progress)
    finally:
        db.finish_agent_continuation(saved["id"])
