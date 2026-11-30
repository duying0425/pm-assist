---
name: my-todos
description: 回答"我的待办""上周我有哪些事"，合并台账待办和材料中的行动项
---
1. 换算日期：上周 = 上周一到上周日；本周 = 本周一到今天。
2. 台账：query_todos(owner=当前用户姓名)。未完成用 status=open；"上周完成的"用 status=done 加 updated_from/updated_to；
   "本周到期"用 due_from/due_to。
3. 材料：用 find_files 按日期范围找同期的会议记录和沟通材料，按 action-items 方法提取属于当前用户的行动项。
4. 合并去重，按状态分组：未完成（标逾期）、已完成、材料中提到但未入库。每条给出处（#T ID 或文件路径）。
5. 未入库的事项，询问用户是否要记下来；用户同意时用 propose_ledger_changes 生成建议卡。
