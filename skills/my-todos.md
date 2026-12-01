---
name: my-todos
description: 回答我的待办，合并台账记录和同期会议行动项
---
1. 用当前用户的系统姓名作为 `owner`（别名由工具自动匹配，不必先查 `query_people`）。上周取上周一至周日，本周取周一至今天。
2. 同一轮并行调用 `query_todos(owner=..., status=all)` 和 `find_meetings(owner=..., date_from=..., date_to=...)`。只问未完成时用 `status=open`，问到期用截止日期。不要再不带 owner 查一遍会议。
3. `find_meetings` 返回 `transcript_only` 时，这些会议只有逐字稿、行动项尚未提取。对每场调用一次 `read_meeting(id, speaker=当前用户姓名)`，只读当前用户的发言，从中找出他本人承诺要做的事，带时间戳引用。不要读整份逐字稿。
4. 按三组回答：台账待办（未完成标逾期、已完成）；会议中提到、未入库（行动项 `todo=null`，引用 M 编号）；会上原话提到、未入库（来自第 3 步，引用 M 编号和时间戳）。行动项 `todo` 有 #T 编号时视为已入库，与台账去重，不重复列出。
5. 别人的行动项不要列入，也不必逐条说明不计入的理由；负责人不明的事项单列一行提示。
6. 用户要求记为待办时，用 `propose_ledger_changes` 生成 `new_todo` 建议，会议行动项带 `meeting_item_id`，请用户点击卡片保存。
