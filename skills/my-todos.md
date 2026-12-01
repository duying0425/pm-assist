---
name: my-todos
description: 回答我的待办，合并台账记录和同期会议行动项
---
1. 用当前用户的系统姓名作为 `owner`。上周取上周一至周日，本周取周一至今天。
2. 同一轮调用 `query_todos(owner=...)` 和 `find_meetings(owner=..., date_from=..., date_to=...)`。台账查未完成用 `status=open`，查完成用 `status=done` 和更新时间，查到期用截止日期。需要同时看已完成和未完成时用 `status=all`。
3. 按未完成、已完成、会议中提到但未入库分组。行动项 `todo` 有值时按 #T 编号与台账去重；即使台账筛选结果没有这条，也视为已入库。`todo=null` 的行动项放到「会议中提到、未入库」，引用 M 编号。
4. 按会议卡片回答，只有在卡片截断且缺少必要行动项时才补读行动项章节。负责人不明的事项单列，避免归到提问人名下。
5. 用户要求记为待办时，用 `propose_ledger_changes` 生成 `new_todo` 建议并带上 `meeting_item_id`，请用户点击卡片保存。
