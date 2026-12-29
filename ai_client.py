from __future__ import annotations

from datetime import datetime
import json
import logging

from openai import AsyncOpenAI
import agent
import sessions
import settings
from config import OPENROUTER_API_KEY, OPENROUTER_BASE_URL, AI_MODEL, MAX_HISTORY

_log = logging.getLogger(__name__)

MODEL = settings.define(
    "ai_model", group="AI 模型", label="模型 ID", kind="text", default=AI_MODEL, check=settings.single_token,
    description="OpenRouter 兼容的模型 ID，对话、后台任务、洗盘、状态汇报和收件分拣共用。"
                "换模型时同步修改「对话与工具循环 · 模型上下文窗口」。")
CHAT_MAX_TOKENS = settings.define(
    "chat_max_tokens", group="AI 模型", label="单次输出上限", kind="int", default=8000, minimum=256,
    maximum=200000, unit="token", description="对话、后台任务和状态汇报每次模型请求的最大输出 token 数。")
CHAT_TIMEOUT = settings.define(
    "chat_timeout", group="AI 模型", label="单次请求超时", kind="float", default=90, minimum=10, maximum=900,
    unit="秒", description="对话和后台任务里每次模型请求的最长等待时间（整次答复的时长另见「每次答复最长时长」）。")
HISTORY = settings.define(
    "max_history", group="对话与工具循环", label="带入的历史消息条数", kind="int", default=MAX_HISTORY,
    minimum=2, maximum=200, unit="条", description="每轮对话带上的最近消息条数；更早的消息自动生成摘要。")
REVIEW_MAX_TOKENS = settings.define(
    "review_max_tokens", group="AI 洗盘", label="洗盘输出上限", kind="int", default=16000, minimum=1000,
    maximum=200000, unit="token", description="洗盘报告单次请求的最大输出 token 数（建议不低于 8000）。")
REVIEW_TIMEOUT = settings.define(
    "review_timeout", group="AI 洗盘", label="洗盘请求超时", kind="float", default=180, minimum=30, maximum=1800,
    unit="秒", description="洗盘请求的最长等待时间（建议不低于 120）。")


def _model() -> str:
    return MODEL.get()

def _chat_max_tokens() -> int:
    return CHAT_MAX_TOKENS.get()

def _chat_timeout() -> float:
    return CHAT_TIMEOUT.get()

def _review_max_tokens() -> int:
    return REVIEW_MAX_TOKENS.get()

def _review_timeout() -> float:
    return REVIEW_TIMEOUT.get()

_client = AsyncOpenAI(
    api_key=OPENROUTER_API_KEY,
    base_url=OPENROUTER_BASE_URL,
)

# 静态角色定义。工具使用规则、入库建议和澄清问题的约定见 agent.AGENT_RULES / LEDGER_RULES。
_ROLE = """你是东软睿驰自动驾驶团队的内部PM助手，帮助PM处理日常项目管理：协调团队、推进节点、客户沟通、风险管理、优先级梳理、解答公司流程。

回答风格：简洁实用，直接给可操作建议；多步骤用清单；涉及负责人时明确说名称。
回答格式：可用 **加粗**、## 标题、数字/短横线列表、| 表格 |、`代码块`；不用 *斜体*。

## 数据读写边界
台账（风险、待办、里程碑等）和项目文件中的内容才是事实，对话记录中出现的建议不代表用户已执行或已入库。不要用"已记录"、"已保存"等措辞。
仅当缺少关键信息会导致建议严重偏差时，才用 ask_user 提澄清问题。"""

_WEEKDAYS = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]


def _today_str() -> str:
    now = datetime.now()
    return f"{now.strftime('%Y-%m-%d')}（{_WEEKDAYS[now.weekday()]}）"


# 成员版角色说明（轻量，不涉及PM专属工作流）
_ROLE_MEMBER = """你是东软睿驰自动驾驶团队的内部助手。你可以回答关于团队、项目背景、工作流程的问题，提供一般性建议。
回答风格：简洁友好，聚焦团队和项目背景知识，不涉及PM内部工作细节。"""


def role_text(role: str) -> str:
    if role == "member":
        return _ROLE_MEMBER
    return _ROLE


async def converse(*, history: list[dict], user: dict, role: str, chat_id: str, chat_type: str,
                   project: str | None, sender_info: str, summary: str = "",
                   progress=None, budget: agent.Budget | None = None, continuation: dict | None = None,
                   question_id: int | None = None, ai_text: str = "") -> agent.Reply:
    """Every conversational entry (Feishu messages, clarify callbacks) runs the same agent loop."""
    return await agent.respond(history=history, user=user, role=role, chat_id=chat_id, chat_type=chat_type,
                               project=project, sender_info=sender_info, role_text=role_text(role),
                               create=_client.chat.completions.create, model=_model(),
                               max_tokens=_chat_max_tokens(), timeout=_chat_timeout(), summary=summary,
                               progress=progress, budget=budget, continuation=continuation,
                               question_id=question_id, ai_text=ai_text)


async def compact_history(chat_id: str, limit: int, project: str | None = None):
    try:
        await agent.compact_history(chat_id, limit, project, create=_client.chat.completions.create, model=_model())
    except Exception:
        _log.exception("history compaction failed chat=%s", chat_id)


async def summarize_sessions():
    """给已结束的会话补标题和摘要（sessions.summarize_ended），定时任务每 30 分钟跑一次。"""
    try:
        await sessions.summarize_ended(create=_client.chat.completions.create, model=_model())
    except Exception:
        _log.exception("session summaries failed")


_REVIEW_PROMPT_TPL = """你是项目数据管家。今天是 {today}。下面是「{project}」项目的在用事项（F 编号）和进行中待办（T 编号），{counts}；后面附有疑似重复的条目、还在等审的新增和近期关闭的待办，供去重参考。
请从中提炼仍然有用的项目状态，找出可合并、可关闭、缺字段和暗含风险的条目，帮助 PM 掌握全局。

分析原则：
1. 事项是项目记忆库；判断哪些仍有用、哪些可合并、哪些暗含风险或需要跟进待办。
2. 基础档案（人员/组织/客户/流程/知识）生命周期长，不因未更新就建议归档。
3. 状态/里程碑/依赖/客户反馈——关注久未更新、缺负责人、缺下一步行动。
4. 风险/问题/阻塞——关注超期、无负责人、长期无进展、是否可以关闭。
5. 决策——固化保存，只在明确缺失关键字段时提示。
6. 待办——关注超期、无负责人、和事项重复，以及正文已写明完成或不再需要的。待办之间说的是同一件事的，用 merge_todo 合并（保留信息最全的那条）。
7. 新增待办前先对照【进行中待办】【已提出、还在等人审的新增】【近期已完成或作废的待办】：同一件事不要再提，换个说法也不要；已有的待办缺负责人、日期或有新进展，用 update_todo 补，不要另建。

只返回一个 JSON 对象，不要其他内容：
{{"summary": "2-3 句：整体质量（优/良/待改善）、主要问题、最需要 PM 关注的一件事",
 "report": "Markdown 报告正文，按六节写（## 一、建议归档或关闭 / ## 二、建议合并（事项和待办） / ## 三、状态与字段更新建议 / ## 四、潜在风险 / ## 五、建议新增待办 / ## 六、数据健康总结），没有内容的节写「无」；引用条目时写编号和标题",
 "changes": []}}

changes 是报告里能落地的台账改动，交给 PM 审核后入库。每项一条，只能用下面几种 kind；编号只用清单里出现的，事项写 F 编号，待办写 T 编号：
- 关闭风险或问题、归档过期事项：{{"kind":"update_fact","id":"F12","field":"status","value":"resolved 或 archived","reason":"..."}}
- 补负责人、截止、优先级：{{"kind":"update_fact 或 update_todo","id":"F12 或 T7","field":"owner、due_date 或 priority","value":"...","reason":"..."}}
- 待办已完成或不再需要：{{"kind":"update_todo","id":"T7","field":"status","value":"done 或 cancelled","reason":"..."}}
- 合并重复事项：{{"kind":"merge_fact","keep_id":"F12","merge_ids":["F18","F21"],"append_text":"被合入条目里要保留的补充","reason":"..."}}
- 合并重复待办（被合入的作废，保留的那条追加说明）：{{"kind":"merge_todo","keep_id":"T7","merge_ids":["T9"],"append_text":"被合入条目里要保留的补充","reason":"..."}}
- 待办补一句进展：{{"kind":"update_todo","id":"T7","field":"note","value":"...","reason":"..."}}
- 新增待办：{{"kind":"new_todo","title":"...","body":"","priority":"high、medium 或 low","owner":"","due_date":"YYYY-MM-DD 或空","reason":"..."}}
- 新发现的潜在风险：{{"kind":"new_fact","type":"risk","title":"...","body":"...","priority":"medium","reason":"..."}}
最多 {max_changes} 条，只提有把握的；没有就给 []。reason 写一句依据，引用相关编号。

---
{input_text}
"""


_PROJECT_STATUS_PROMPT_TPL = """你是项目管理助手。今天是 {today}，请基于以下项目数据，用 3-5 段自然语言汇报「{project}」项目的当前整体状态。

要求：
- 总长不超过 300 字，语言简洁直接，适合早报阅读
- 涵盖：进展与里程碑状态、主要风险与阻塞、需要关注的核心问题
- 客观陈述，有具体细节（引用条目名或人员名），不作空洞鼓励
- 仅输出状态汇报正文，不输出待办建议，不输出 JSON

---
项目数据（{counts}）：
{input_text}
"""


class ReportModelError(Exception):
    """The model gave no usable answer for a review or status report."""


def _usage(response) -> dict:
    usage = getattr(response, "usage", None)
    return {key: getattr(usage, key, 0) or 0 for key in ("prompt_tokens", "completion_tokens")} if usage else {}


async def _ask(prompt: str, *, max_tokens: int, timeout: float, retry_note: str) -> tuple[str, dict]:
    """One prompt, retried once when the model returns an empty answer. Returns (text, usage)."""
    response = await _client.chat.completions.create(model=_model(), max_tokens=max_tokens, timeout=timeout,
                                                     messages=[{"role": "user", "content": prompt}])
    content = (response.choices[0].message.content or "").strip()
    if not content:
        response = await _client.chat.completions.create(
            model=_model(), max_tokens=max_tokens, timeout=timeout,
            messages=[{"role": "user", "content": prompt + "\n\n" + retry_note}])
        content = (response.choices[0].message.content or "").strip()
    if not content:
        raise ReportModelError("模型返回空内容，请重试")
    return content, _usage(response)


async def project_status(project: str, input_text: str, *, counts: str) -> tuple[str, dict]:
    """早报里的项目状态汇报：几段自然语言。Returns (text, usage)."""
    prompt = _PROJECT_STATUS_PROMPT_TPL.format(today=_today_str(), project=project, counts=counts,
                                               input_text=input_text)
    return await _ask(prompt, max_tokens=_chat_max_tokens(), timeout=_chat_timeout(),
                      retry_note="重要：上一次模型返回了空正文。请直接输出状态汇报。")


async def review_project(project: str, input_text: str, *, counts: str, max_changes: int) -> tuple[dict, dict]:
    """洗盘：返回 ({"summary", "report", "changes"}, usage)。答复不是 JSON 时重问一次。"""
    import absorb
    import quiet

    limit = quiet.output_limit(project, _review_max_tokens())
    prompt = _REVIEW_PROMPT_TPL.format(today=_today_str(), project=project, counts=counts, input_text=input_text,
                                       max_changes=max_changes)
    retry_note = "重要：上一次没有返回可解析的 JSON。不要展开推理，直接输出那个 JSON 对象。"
    usage: dict = {}
    for attempt in range(2):
        content, usage = await _ask(prompt if attempt == 0 else prompt + "\n\n" + retry_note,
                                    max_tokens=limit, timeout=_review_timeout() * limit / _review_max_tokens(),
                                    retry_note=retry_note)
        try:
            parsed = absorb.parse_json(content)
        except Exception as exc:
            error = exc
            continue
        if isinstance(parsed.get("report"), str) and parsed["report"].strip():
            return parsed, usage
        error = ReportModelError("JSON 里缺少 report")
    raise ReportModelError(f"洗盘结果无法解析：{error}")


_DECOMPOSE_PROMPT_TPL = """你是项目管理专家。今天是 {today}，将以下风险/问题分解为2-6条具体可执行的待办事项。

要求：
- 每条必须是一个具体行动（动词开头），不是风险描述的重复
- priority 只能是 high / medium / low
- owner 留空，除非原始信息有明确提及具体姓名
- body 写执行说明或注意事项，无特殊要求可留空

返回格式（仅 JSON，不要其他内容）：
{{"todos": [{{"title": "...", "body": "...", "priority": "medium", "owner": ""}}]}}

风险/问题：
"""


async def decompose_risk(fact: dict) -> list[dict]:
    """用 AI 将一个 risk/issue/blocker 条目分解为可执行 todo 列表。"""
    _PRIO_ZH = {"high": "高", "medium": "中", "low": "低"}
    fact_text = (
        f"#{fact['id']} [{fact['type']}] {fact['title']}\n"
        f"优先级：{_PRIO_ZH.get(fact.get('priority', ''), '—')}\n"
        f"负责人：{fact.get('owner', '') or '—'}\n"
        f"正文：{fact['body']}"
    )
    today = _today_str()
    prompt = _DECOMPOSE_PROMPT_TPL.format(today=today) + fact_text
    try:
        response = await _client.chat.completions.create(
            model=_model(),
            max_tokens=2000,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = response.choices[0].message.content.strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1].lstrip("json").strip()
        result = json.loads(raw)
        return result.get("todos", [])
    except Exception:
        return []


