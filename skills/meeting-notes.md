---
name: meeting-notes
description: 在私聊查会议卡片，按需读取决议、行动项或发言原话
---
1. 用 `find_meetings` 按日期、项目、会议名或人员筛选。卡片含摘要、决议和行动项，够用时直接回答并引用 M 编号。结果受条数或字数限制时，按日期或关键词缩小范围。
2. 卡片有截断，或用户要完整决议和行动项时，用 `read_meeting(id, section=...)` 精读。只选需要的章节。
3. 定位发言用 `find_meetings(keyword="样品 延期", in_transcript=true)`。按命中行的说话人和时间戳引用。需要上下文时，用 `read_meeting(id, query=...)`，也可以按说话人、时间段和来源读取。发言人标为推断时，在答复中保留这个说明。
4. 索引没有命中时，说明查过的日期、项目和筛选范围。没有文件头的旧记录用 `find_files` 和 `search_text` 查找，再按需读取。
