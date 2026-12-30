"""台账列表卡片（待办、风险、里程碑）和上面的「上一页」「下一页」「详情」按钮，以及已经失效的老按钮。

列表由 list_card 查和画，命令、菜单、翻页共用。翻页时按点按钮的人现在的权限重新查一遍；详情给收到卡片的人看
（ops.Principal.viewer），不另查权限。处理函数由 actions.respond 在线程里调。
"""
from __future__ import annotations

import actions
import commands
import db
import feishu
import ops

_LISTS = {  # 哪种列表 -> (操作, 固定的查询条件, 卡片)
    "todo": ("todo.query", {}, feishu.build_todo_list_card),
    "risk": ("fact.query", {"dimension": "risk"}, feishu.build_risk_list_card),
    "milestone": ("fact.query", {"type": "milestone"}, feishu.build_milestone_list_card),
}
_LIST_FILTERS = ("status", "source_fact_id", "plan_id")     # 随翻页按钮带回来的查询条件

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


def list_card(kind: str, filters: dict, principal: ops.Principal, *, project: str = "", page: int = 0) -> dict:
    """一种列表的第 page 页（从 0 起）。project 留空表示调用者的当前项目；没有权限时抛 ops.OpError。"""
    name, fixed, build = _LISTS[kind]
    found = ops.call(name, {**fixed, **filters, "project": project, "sort": "kind", "limit": 500}, principal)
    again = {"list": kind, "project": project or principal.project or "", **filters}
    wording = {"status_filter": {"active": "open"}.get(filters["status"], filters["status"])} if kind == "risk" else {}
    return build(found["items"], page=page, again=again, **wording)


def turn_page(value: dict, actor: str, message_id: str, form: dict | None) -> dict:
    user = db.get_user(actor)
    if value.get("list") not in _LISTS or not user or not commands.is_active(user):
        return {"toast": {"type": "error", "content": "你没有权限看这份列表"}}
    filters = {"status": "", **{key: value[key] for key in _LIST_FILTERS if value.get(key)}}
    try:
        page = int(value.get("page") or 0)
        card = list_card(value["list"], filters, ops.Principal(user, "command"), project=value.get("project") or "",
                         page=page)
    except ops.OpError as exc:
        return {"toast": {"type": "error", "content": exc.message}}
    except (TypeError, ValueError):
        return {"toast": {"type": "error", "content": "这张卡片已失效，请重新查询"}}
    return {"card": {"type": "raw", "data": card}}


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


actions.register("list_page", turn_page)
for _action in _DETAIL_VIEWS:
    actions.register(_action, detail)
for _action in RETIRED:
    actions.register(_action, lambda value, actor, message_id, form: RETIRED_ANSWER)
