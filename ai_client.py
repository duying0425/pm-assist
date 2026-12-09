from __future__ import annotations

from datetime import datetime
import json
import logging

from openai import AsyncOpenAI
import db as _db
import agent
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
REVIEW_MODE = settings.define(
    "nightly_review_mode", group="AI 洗盘", label="洗盘模式", kind="choice", default="report_only",
    choices=(("report_only", "仅报告（推荐）"), ("direct_cleanup", "直接清洗")),
    description="仅报告：发报告并弹确认卡片，人工决定；直接清洗：自动关闭、归档、完成或取消建议的条目。"
                "飞书 /admin review mode 改的也是这一项。")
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


async def compact_history(chat_id: str, limit: int):
    try:
        await agent.compact_history(chat_id, limit, create=_client.chat.completions.create, model=_model())
    except Exception:
        _log.exception("history compaction failed chat=%s", chat_id)


_REVIEW_PROMPT_TPL = """你是项目数据管家。今天是 {today}，请分析以下项目信息库的所有 active facts，从杂乱信息中提炼仍然有用的项目状态，帮助 PM 掌握全局。

分析原则：
1. facts 是项目记忆库；判断哪些仍有用、哪些可合并、哪些暗含风险或需要跟进待办。
2. 基础档案（人员/组织/客户/流程/知识）生命周期长，不因未更新就建议归档。
3. 状态/里程碑/依赖/客户反馈——关注久未更新、缺 owner、缺下一步行动。
4. risk/issue/blocker——关注超期、无负责人、长期无进展、是否可以关闭。
5. decision——固化保存，只在明确缺失关键字段时提示。

---
按以下结构输出（## 开头，共六节，每节都必须输出，没有内容时写"无"）：

## 一、建议归档或关闭
逐条说明：条目ID、标题、归档/关闭原因。只列明确重复、已完成且失效、或明显不再相关的条目。

## 二、建议合并
找出表达同一件事的多条条目，说明保留哪条（ID）、合入哪些（ID）、以及建议追加的补充内容。

## 三、状态与字段更新建议
找出缺 owner、缺截止、描述严重过时的条目，逐条说明建议更新的内容（自然语言，不写命令）。

## 四、潜在风险
从状态/里程碑/依赖/客户反馈中推导出尚未记录为风险的隐患，说明来源 #ID、风险原因和建议跟进方向。

## 五、建议新增待办
从风险/状态缺口中提炼下一步可执行行动，每条说明：行动内容、建议负责人、建议截止。

## 六、数据健康总结
2-3 句话：整体质量评估（优/良/待改善）、主要问题点、最需要 PM 关注的一件事。

---
以下两节为机器可读区，供系统自动处理，无论有无内容都必须输出完整格式，空时用空数组 []：

## 七、机器可读合并建议
===MERGE_CANDIDATES_JSON===
{{"merge_candidates":[{{"keep_id":12,"merge_ids":[18,21],"reason":"描述同一件事，#12 信息更完整","append_text":"#18/#21 补充内容"}}]}}
===END_MERGE_CANDIDATES_JSON===

## 八、机器可读动作建议
===ACTION_CANDIDATES_JSON===
{{"action_candidates":[{{"kind":"risk","id":12,"action":"close","reason":"风险已解决"}},{{"kind":"fact","id":18,"action":"archive","reason":"信息已过期"}},{{"kind":"todo","id":7,"action":"done","reason":"待办已完成"}},{{"kind":"todo","id":8,"action":"cancel","reason":"不再需要"}},{{"kind":"new_todo","action":"add","title":"联系华阳确认BSP完成时间","body":"","priority":"medium","owner":"规控团队","due_date":"2026-06-01","reason":"风险#12缺乏跟进行动"}}]}}
===END_ACTION_CANDIDATES_JSON===

---
项目信息库（共 {count} 条 active 条目）：
{facts_text}
"""


_PROJECT_STATUS_PROMPT_TPL = """你是项目管理助手。今天是 {today}，请基于以下项目数据，用 3-5 段自然语言汇报「{project}」项目的当前整体状态。

要求：
- 总长不超过 300 字，语言简洁直接，适合早报阅读
- 涵盖：进展与里程碑状态、主要风险与阻塞、需要关注的核心问题
- 客观陈述，有具体细节（引用条目名或人员名），不作空洞鼓励
- 仅输出状态汇报正文，不输出待办建议，不输出 JSON

---
项目数据（共 {count} 条活跃条目）：
{facts_text}
"""


async def generate_project_status(project: str) -> str:
    import db as _db
    facts_text = _db.get_all_facts_for_review(project)
    if not facts_text:
        return f"「{project}」项目暂无活跃数据。"
    count = facts_text.count("\n  标题:")
    today = _today_str()
    prompt = _PROJECT_STATUS_PROMPT_TPL.format(
        today=today, project=project, count=count, facts_text=facts_text
    )
    response = await _client.chat.completions.create(
        model=_model(),
        max_tokens=_chat_max_tokens(),
        timeout=_chat_timeout(),
        messages=[{"role": "user", "content": prompt}],
    )
    return (response.choices[0].message.content or "").strip()


async def nightly_review(facts_text: str) -> str:
    count = facts_text.count("\n  标题:")
    today = _today_str()
    prompt = _REVIEW_PROMPT_TPL.format(today=today, count=count, facts_text=facts_text)
    try:
        response = await _client.chat.completions.create(
            model=_model(),
            max_tokens=_review_max_tokens(),
            timeout=_review_timeout(),
            messages=[{"role": "user", "content": prompt}],
        )
        content = response.choices[0].message.content or ""
        if content.strip():
            return content

        retry_prompt = (
            prompt
            + "\n\n重要：上一次模型返回了空正文。请不要展开推理，直接输出最终报告；"
              "必须包含全部十节（含末尾机器可读区），无内容的节写【无】，空数组也要输出。"
        )
        response = await _client.chat.completions.create(
            model=_model(),
            max_tokens=_review_max_tokens(),
            timeout=_review_timeout(),
            messages=[{"role": "user", "content": retry_prompt}],
        )
        content = response.choices[0].message.content or ""
        if content.strip():
            return content
        return "AI洗盘分析失败：模型返回空内容，请重试。"
    except Exception as e:
        return f"AI洗盘分析失败：{e}"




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
    import json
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


