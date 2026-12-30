"""渠道无关的卡片（视图）：业务模块只描述「卡上有什么」，各渠道自己画。

一张视图是普通的 dict，能原样存进发件箱、经 JSON 给网页端::

    {"view": 1, "title": "💡 待审建议 · 719（3 项待确认）", "tone": "blue", "share": False,
     "blocks": [{"type": "heading", "text": "⚠️ 风险问题 / 依赖"},
                {"type": "item", "text": "**…**\\n…", "actions": [{"label": "入库", "style": "primary",
                                                                   "value": {"action": "candidate_approve", "id": 7}}]},
                {"type": "divider"},
                {"type": "text", "text": "点「入库」后才写进台账。"},
                {"type": "actions", "actions": [...]}]}

* ``text`` 是有限 Markdown（加粗、换行、列表），各渠道都能显示；``code`` 原样显示（文件差异）；``item`` 是一行内容加行尾按钮。
* 按钮的 ``value`` 就是点了以后交给业务模块的参数（飞书卡片回调、网页端动作接口共用），只放编号，
  状态每次从库里读出后重画。
* 飞书画法在 ``feishu.render``；网页端直接拿 JSON 画；``plain`` 给通知摘要和不会画卡片的渠道。
"""
from __future__ import annotations

TONES = ("blue", "wathet", "turquoise", "green", "yellow", "orange", "red", "purple", "grey")
STYLES = ("primary", "default", "danger")


def card(title: str, blocks, *, tone: str = "blue", share: bool = False) -> dict:
    """一张视图。空块丢掉，分隔线不出现在开头、结尾或连着两条。"""
    if tone not in TONES:
        raise ValueError(f"tone {tone!r}")
    tidy: list[dict] = []
    for block in blocks:
        if not block:
            continue
        if block["type"] == "divider" and (not tidy or tidy[-1]["type"] == "divider"):
            continue
        tidy.append(block)
    while tidy and tidy[-1]["type"] == "divider":
        tidy.pop()
    return {"view": 1, "title": title, "tone": tone, "share": share, "blocks": tidy}


def text(markdown: str) -> dict | None:
    return {"type": "text", "text": markdown} if markdown else None


def code(content: str) -> dict | None:
    """原样显示的一段文字（文件差异这类），不当 Markdown 解析。"""
    return {"type": "code", "text": content} if content else None


def fence(diff: str) -> str:
    """文件差异的 Markdown 代码块。内容里的 ``` 用零宽空格隔开，免得提前结束。"""
    return "```diff\n" + diff.replace("```", "`\u200b`\u200b`").rstrip("\n") + "\n```"


def heading(title: str) -> dict:
    return {"type": "heading", "text": title}


def item(markdown: str, actions=()) -> dict:
    return {"type": "item", "text": markdown, "actions": [a for a in actions if a]}


def divider() -> dict:
    return {"type": "divider"}


def actions(buttons) -> dict | None:
    buttons = [b for b in buttons if b]
    return {"type": "actions", "actions": buttons} if buttons else None


def button(label: str, value: dict, style: str = "default") -> dict:
    if style not in STYLES:
        raise ValueError(f"style {style!r}")
    return {"label": label, "style": style, "value": dict(value)}


def is_view(content) -> bool:
    return isinstance(content, dict) and content.get("view") == 1


def buttons_of(view: dict) -> list[dict]:
    """卡上所有按钮（网页端只接受当前视图上真有的动作）。"""
    found = []
    for block in view.get("blocks", []):
        found.extend(block.get("actions", []))
    return found


def plain(view: dict, limit: int = 500) -> str:
    """纯文字：标题和各块文字，去掉加粗记号；按钮不列。"""
    parts = [view.get("title", "")]
    for block in view.get("blocks", []):
        if block.get("text"):
            parts.append(block["text"])
    out = "\n".join(p.replace("**", "").strip() for p in parts if p and p.strip())
    return out if len(out) <= limit else out[:limit - 1] + "…"
