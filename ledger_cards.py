"""台账列表卡片上的「详情」按钮，和已经失效的老按钮。

详情给收到卡片的人看（ops.Principal.viewer），不另查权限。处理函数由 actions.respond 在线程里调。
"""
from __future__ import annotations

import actions
import feishu
import ops

_DETAIL_VIEWS = {  # action -> (操作, 参数里的 kind, 卡片, 名称, 编号前缀)
    "view_risk_detail": ("fact.show", "risk", lambda r: feishu.build_risk_show_card(r["item"], r["todos"]), "", "#"),
    "view_milestone_detail": ("fact.show", "milestone",
                              lambda r: feishu.build_milestone_show_card(r["item"], r["todos"]), "里程碑 ", "#"),
    "view_fact_detail": ("fact.show", "", lambda r: feishu.build_fact_show_card(r["item"]), "", "#"),
    "view_todo_detail": ("todo.show", "",
                         lambda r: feishu.build_todo_show_card(r["item"], r["source_fact"], r["plan"]), "", "#T"),
}

# 1.13 以前的洗盘建议卡（pending_commands）和更早的合并、清洗确认卡的按钮：洗盘改动现在进待审建议。
RETIRED = (
    "merge_one", "merge_all", "skip_merges", "review_action_one", "review_action_all", "skip_review_actions",
    "suggestion_save_one", "suggestion_skip_one", "suggestion_save_all", "suggestion_skip_all",
    "suggestion_view_detail", "suggestion_back_to_list",
)
RETIRED_ANSWER = {"toast": {"type": "info", "content": "这张卡片已失效：洗盘建议现在在收件箱（/inbox）里逐条处理"}}


def detail(value: dict, actor: str, message_id: str, form: dict | None) -> dict:
    name, kind, build, label, prefix = _DETAIL_VIEWS[value.get("action")]
    try:
        found = ops.call(name, {"id": value.get("id", 0), **({"kind": kind} if kind else {})},
                         ops.Principal({}, "card"))
    except ops.OpError as exc:
        return {"toast": {"type": "error", "content": exc.message},
                "card": {"type": "raw", "data": feishu.build_md_card(exc.message)}}
    return {"toast": {"type": "info", "content": f"已加载{label}{prefix}{found['item']['id']} 详情"},
            "card": {"type": "raw", "data": build(found)}}


for _action in _DETAIL_VIEWS:
    actions.register(_action, detail)
for _action in RETIRED:
    actions.register(_action, lambda value, actor, message_id, form: RETIRED_ANSWER)
