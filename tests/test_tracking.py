"""事情跟到底（tracking.py）：对着工作区找做完了的事、当场问（briefing.push_now）、白天读资料，以及读资料时的配套规则。"""
import asyncio
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from support import bind, setup_world, write
import absorb
import ai_client
import briefing
import candidates
import db
import due_reminder
import notify
import quiet
import settings
import sources
import tracking
import views
import workspace

MONDAY = datetime(2026, 12, 28, 9, 0, tzinfo=db.SHANGHAI)
WEDNESDAY = datetime(2026, 12, 30, 14, 0, tzinfo=db.SHANGHAI)


class FakeModel:
    """按顺序答；没有准备答案时答「不相干」。"""

    def __init__(self, *replies):
        self.replies, self.calls, self.limits = list(replies), [], []

    async def __call__(self, messages, max_tokens):
        self.calls.append(messages)
        self.limits.append(max_tokens)
        reply = self.replies.pop(0) if self.replies else {"results": []}
        if isinstance(reply, Exception):
            raise reply
        return json.dumps(reply, ensure_ascii=False), {"prompt": 1000, "completion": 100}


def verdicts(*values):
    return {"results": [{"n": number, "verdict": value} for number, value in enumerate(values, 1)]}


def chat(*messages):
    """聊天导出：(谁, 时间, 正文)。"""
    return "# 聊天\n\n" + "\n\n".join(f"**{who}** {at}\n{text}" for who, at, text in messages) + "\n"


def sent(name):
    return f"[{name}](wxid_a_assets/files/{name})"


class TrackingCase(unittest.TestCase):
    def setUp(self):
        setup_world(self)
        bind(self)
        self.feishu = AsyncMock(return_value="om_1")
        self.enterContext(patch.dict(notify.CHANNELS, {"feishu": self.feishu}))
        settings.update("quiet_support", "1", "admin", project="719")
        settings.update("absorb_mode", "auto", "admin", project="719")
        self.at(MONDAY)

    def at(self, now):
        """把各模块看到的现在调到这个时间。"""
        self.now = now
        utc = now.astimezone(timezone.utc)
        for module in (absorb, sources, candidates):
            patcher = patch.object(module, "_now", return_value=utc)
            patcher.start()
            self.addCleanup(patcher.stop)

    def file(self, relative, text="内容", *, hours_ago=3.0):
        path = write(self, relative, text)
        stamp = self.now.timestamp() - hours_ago * 3600
        os.utime(path, (stamp, stamp))
        return path

    def todo(self, title, *, created="2026-12-28 08:00:00", **extra):
        number = db.add_todo(title, project="719", **{"owner": "杜莹芳", **extra})
        with db.get_conn() as conn:
            conn.execute("UPDATE todos SET created_at=?, updated_at=? WHERE id=?", (created, created, number))
        return number

    def look(self, now=None, *replies):
        if now:
            self.at(now)
        self.model = FakeModel(*replies)
        with patch.object(tracking, "_due", return_value=True):
            asyncio.run(tracking.tick(self.now, model_call=self.model))
        return db.list_candidates(projects=["719"], background=True)

    def ask(self, now=None):
        """跑一次「当场问」，返回这次发出的卡。"""
        before = self.feishu.await_count
        asyncio.run(briefing.push_now(now or self.now))
        return [call.args[1] for call in self.feishu.await_args_list[before:]]

    def texts(self, card):
        return [block["text"] for block in card["blocks"] if block["type"] == "text"]

    def press(self, card, label):
        button = next(b for b in views.buttons_of(card) if b["label"] == label)
        return briefing.handle_card(button["value"], "pm")


class WorkspaceFileTests(TrackingCase):
    def test_finished_early_and_put_in_the_workspace_is_asked_the_same_day(self):
        """周一建、计划周五完成，周三把成品放进工作区：周三当场问，点一下就关。"""
        number = self.todo("编写温控接口协议说明", due_date="2027-01-01")
        self.assertEqual([], self.look())
        self.at(WEDNESDAY)
        self.file("交付/温控接口协议说明_已发客户.docx", hours_ago=0.3)
        row, = self.look(None, verdicts("done"))
        self.assertEqual(("todo", number, "done"), (row["target_type"], row["target_id"], row["payload"]["value"]))
        card, = self.ask()
        self.assertEqual("719 有 1 件事看起来可以关了", card["title"])
        self.assertIn("**编写温控接口协议说明**\n12-30 有了《温控接口协议说明_已发客户.docx》，看起来已经做完了。可以关掉吗？",
                      self.texts(card)[0])
        self.assertTrue(quiet.plain(views.plain(card, 5000)))
        done = self.press(card, "关掉")
        self.assertEqual("done", db.get_todo(number)["status"])
        self.assertIn("处理好了", done["card"]["data"]["title"])
        self.press(done["card"]["data"], "撤回")
        self.assertEqual("open", db.get_todo(number)["status"])

    def test_a_draft_is_asked_only_after_it_settles(self):
        self.todo("整理接口协议文档给郑老师")
        self.at(WEDNESDAY)
        path = self.file("草稿/接口协议.docx", hours_ago=0.5)
        self.assertEqual([], self.look(None, verdicts("draft")))
        later = WEDNESDAY + timedelta(hours=1)
        os.utime(path, (later.timestamp() - 1200,) * 2)             # 又改了一稿：重新等
        self.assertEqual([], self.look(later))
        row, = self.look(later + timedelta(hours=2))
        self.assertEqual("draft", row["payload"]["evidence"]["how"])
        card, = self.ask()
        self.assertIn("看起来已经写好了。发给对方了吗？", self.texts(card)[0])
        self.assertEqual({"发了，关掉", "还没发"}, {b["label"] for b in views.buttons_of(card)})

    def test_not_yet_is_not_asked_again_until_something_was_sent(self):
        number = self.todo("整理接口协议文档给郑老师")
        self.at(WEDNESDAY)
        self.file("草稿/接口协议v1.docx")
        self.look(None, verdicts("draft"))
        self.look()
        card, = self.ask()
        self.press(card, "还没发")
        self.assertEqual("open", db.get_todo(number)["status"])
        self.at(WEDNESDAY + timedelta(hours=4))
        self.file("草稿/接口协议v2.docx")
        self.assertEqual([], self.look(None, verdicts("draft")))      # 换个版本不再问
        self.assertEqual([], self.model.calls)
        self.file("聊天/郑明.md", chat(("我", "2026-12-30 17:30", sent("接口协议v2.docx")), ("郑明", "2026-12-30 17:31", "收到")))
        row, = self.look(WEDNESDAY + timedelta(hours=5))
        self.assertEqual("sent", row["payload"]["evidence"]["how"])
        card, = self.ask()
        self.assertIn("12-30 你在微信「郑明」里发了《接口协议v2.docx》。这件事可以关掉吗？", self.texts(card)[0])

    def test_the_conversation_model_knows_where_it_was_seen(self):
        number = self.todo("整理接口协议文档给郑老师")
        self.at(WEDNESDAY)
        self.file("聊天/郑明.md", chat(("我", "2026-12-30 11:30", sent("接口协议v2.docx")), ("郑明", "2026-12-30 11:31", "收到")))
        row, = self.look()
        shown = briefing.unconfirmed(row)
        self.assertEqual("微信「郑明」里的《接口协议v2.docx》（12-30）", shown["source"])
        self.assertEqual(db.get_todo(number)["title"], shown["title"])

    def test_files_older_than_the_matter_or_of_no_interest_are_left_out(self):
        self.todo("编写温控接口协议说明", created="2026-12-30 08:00:00")
        self.at(WEDNESDAY)
        self.file("旧/温控接口协议说明.docx", hours_ago=48)
        self.file("代码/温控接口协议.py")
        self.file("聊天/a_assets/files/温控接口协议.docx")
        self.file("别的/测试纲要.docx")
        self.assertEqual([], self.look())
        self.assertEqual([], self.model.calls)

    def test_a_file_copied_in_later_counts_from_when_it_showed_up(self):
        self.todo("编写温控接口协议说明", created="2026-12-28 08:00:00")
        self.file("占位.txt")
        self.look()
        self.at(WEDNESDAY)
        self.file("温控接口协议说明.docx", hours_ago=24 * 10)        # 早就写好的，今天才放进来
        self.assertEqual(1, len(self.look(None, verdicts("done"))))

    def test_a_meeting_action_counts_from_the_meeting(self):
        body = "来自会议 M21《微信_20261225_110055》（2026-12-25） 的行动项：编写温控接口协议说明"
        self.todo("编写温控接口协议说明", created="2026-12-30 08:00:00", body=body)
        self.assertEqual(("2026-12-25 11:00:55", ""), (tracking.matters("719")[0].since, tracking.matters("719")[0].body))
        self.at(WEDNESDAY)
        self.file("温控接口协议说明.docx", hours_ago=60)
        self.assertEqual(1, len(self.look(None, verdicts("done"))))

    def test_risks_are_followed_too(self):
        number = db.add_fact("dependency", "KB-12 接口资料待提供", "", project="719")
        with db.get_conn() as conn:
            conn.execute("UPDATE facts SET created_at='2026-12-28 08:00:00'")
        self.at(WEDNESDAY)
        self.file("收到/KB12接口资料_已提供.pdf")
        row, = self.look(None, verdicts("done"))
        self.assertEqual(("fact", number, "resolved"), (row["target_type"], row["target_id"], row["payload"]["value"]))
        card, = self.ask()
        self.press(card, "关掉")
        self.assertEqual("resolved", db.get_fact(number)["status"])


class ModelUseTests(TrackingCase):
    def test_each_pair_is_judged_once_within_the_daily_calls(self):
        settings.update("track_daily_calls", "1", "admin", project="719")
        self.todo("编写温控接口协议说明")
        self.at(WEDNESDAY)
        self.file("温控接口协议草图.docx")
        self.look(None, verdicts("no"))
        self.assertEqual(1, len(self.model.calls))
        self.look()
        self.assertEqual([], self.model.calls)          # 判断过的不再问模型
        self.file("温控接口协议二.docx")
        self.look()
        self.assertEqual([], self.model.calls)          # 今天的次数用完了
        self.look(WEDNESDAY + timedelta(days=1), verdicts("done"))
        self.assertEqual(1, len(self.model.calls))
        self.assertEqual(1, len(db.list_candidates(projects=["719"])))

    def test_only_names_and_times_are_sent(self):
        self.todo("编写温控接口协议说明", body="给东二区用")
        self.at(WEDNESDAY)
        self.file("温控接口协议.docx", "机密正文")
        self.file("聊天/郑明.md", chat(("我", "2026-12-30 10:00", "私下说的话"), ("郑明", "2026-12-30 10:01", "嗯")))
        self.look(None, verdicts("no"))
        said = json.dumps(self.model.calls, ensure_ascii=False)
        self.assertIn("温控接口协议.docx", said)
        for secret in ("机密正文", "私下说的话", "郑明"):
            self.assertNotIn(secret, said)

    def test_the_chat_record_itself_is_not_a_result(self):
        self.todo("和周启明确认门锁协同")
        self.at(WEDNESDAY)
        self.file("_微信聊天/周启明门锁协同.md", chat(("我", "2026-12-30 10:00", "在吗"), ("周启明", "2026-12-30 10:01", "嗯")))
        self.look(None, verdicts("no"))
        self.assertEqual([], self.model.calls)

    def test_a_batch_for_several_people_is_judged_together(self):
        self.todo("把门锁协同文档三份发两家供应商")
        self.at(WEDNESDAY)
        for folder in ("01_甲公司", "02_乙公司"):
            for name in ("门锁协同总述.docx", "对接说明.docx"):
                self.file(f"1230/发送用/To供应商/{folder}/{name}")
        self.file("1230/别的/无关.docx")
        self.look(None, verdicts("draft", "no"))
        asked = self.model.calls[0][1]["content"]
        self.assertIn("同一天放在附近的：01_甲公司/对接说明.docx、02_乙公司/对接说明.docx、02_乙公司/门锁协同总述.docx", asked)
        self.assertNotIn("无关", asked)

    def test_folders_kept_from_the_model_are_not_judged(self):
        workspace.command("admin", "/workspace model 719 on")
        workspace.set_absorb_skips(db.get_user("pm"), "719", "skip", "保密")
        self.todo("编写温控接口协议说明")
        self.at(WEDNESDAY)
        self.file("保密/温控接口协议.docx")
        self.look()
        self.assertEqual([], self.model.calls)

    def test_without_consent_to_read_automatically_only_rules_apply(self):
        settings.update("absorb_mode", "confirm", "admin", project="719")
        self.todo("编写温控接口协议说明发给郑老师")
        self.at(WEDNESDAY)
        self.file("温控接口协议.docx")
        self.assertEqual([], self.look())
        self.assertEqual([], self.model.calls)
        self.file("聊天/郑明.md", chat(("我", "2026-12-30 10:00", sent("温控接口协议.docx")), ("郑明", "2026-12-30 10:01", "好")))
        self.assertEqual(1, len(self.look()))

    def test_a_failed_call_is_retried_next_time(self):
        self.todo("编写温控接口协议说明")
        self.at(WEDNESDAY)
        self.file("温控接口协议.docx")
        self.assertEqual([], self.look(None, RuntimeError("网络")))
        self.assertEqual(1, len(self.look(None, verdicts("done"))))


class RoomToAnswerTests(TrackingCase):
    """读得多时答案写得完：输出上限放宽，零碎的段合起来送；没打开无感支持的项目一字不变。"""

    TALK = "# 讨论\n" + "\n".join(f"## 00:0{n}:00 {who}\n{text}\n" for n, (who, text) in enumerate(
        [("Speaker 1", "样件我下周三给你"), ("周启明", "我来催厂家"), ("Speaker 1", "好的"), ("周启明", "那先这样")], 1))

    def read(self, *replies):
        utc = self.now.astimezone(timezone.utc)
        sources.scan("719")
        run, model = absorb.request("719", queued=True, now=utc), FakeModel(*replies)
        db.update_absorb_run(run["id"], status="running")
        asyncio.run(absorb.execute(db.get_absorb_run(run["id"]), model_call=model, now=utc))
        return model, model.calls[0][1]["content"].partition("## 新资料")[2]

    def segments(self):
        item, = db.list_source_items("719")
        return len(item["segments"]), len(item["absorbed_segments"])

    def test_a_transcript_goes_as_one_passage_and_is_remembered_by_sentence(self):
        self.file("1228/讨论.md", self.TALK)
        change = {"op": "new_todo", "title": "催厂家给样件", "owner": "周启明",
                  "evidence": {"file": "1228/讨论.md", "locator": "L1-14", "quote": "我来催厂家"}}
        model, told = self.read({"changes": [change]})
        self.assertEqual(1, told.count("路径：1228/讨论.md"))
        self.assertIn("定位：L1-", told)
        self.assertIn("## 00:02:00 周启明\n我来催厂家", told)
        self.assertIn("里面的「我」指这个人，不是资料作者", model.calls[0][1]["content"])
        self.assertEqual([absorb.MAX_TOKENS.get() * quiet.ROOMIER], model.limits[:1])
        row, = db.list_candidates(projects=["719"])
        self.assertEqual(("周启明", "我来催厂家"), (row["payload"]["owner"], row["payload"]["evidence"]["quote"]))
        # 登记和「读过哪些」仍按一句一段：补一句只读那一句
        total, read = self.segments()
        self.assertEqual(total, read)
        self.assertGreaterEqual(total, 4)
        self.at(WEDNESDAY)
        self.file("1228/讨论.md", self.TALK + "## 00:09:00 周启明\n厂家说周五能到\n")
        _, told = self.read()
        self.assertIn("厂家说周五能到", told)
        self.assertNotIn("我来催厂家", told)

    def test_only_neighbours_of_one_document_are_joined(self):
        piece = lambda ref, lines, text, day="2026-12-28": absorb.Piece(ref, day, f"讨论 / {text} · L{lines}", text, text, 2)
        joined = absorb._joined([piece("a.md", "1-3", "甲"), piece("a.md", "4-6", "乙"), piece("a.md", "10-12", "丙"),
                                 piece("b.md", "1-3", "丁"), piece("b.md", "4-6", "戊", "2026-12-29"),
                                 piece("b.md", "7-9", "长" * sources.SEGMENT_CHARS, "2026-12-29")])
        self.assertEqual(["甲\n乙", "丙", "丁", "戊"], [one.text for one in joined[:4]])
        self.assertEqual(["L1-6", "讨论 / 丙 · L10-12"], [one.locator for one in joined[:2]])
        self.assertEqual(5, len(joined))

    def test_other_projects_are_asked_exactly_as_before(self):
        settings.update("quiet_support", "0", "admin", project="719")
        self.file("1228/讨论.md", self.TALK)
        model, told = self.read()
        self.assertEqual(self.segments()[0], told.count("路径：1228/讨论.md"))
        self.assertNotIn("录音转写", model.calls[0][1]["content"])
        self.assertEqual([absorb.MAX_TOKENS.get()], model.limits[:1])

    def test_the_weekly_tidy_up_gets_the_same_room_and_time(self):
        for on, limit, seconds in (("1", 48000, 540), ("0", 16000, 180)):
            settings.update("quiet_support", on, "admin", project="719")
            with patch.object(ai_client, "_ask", AsyncMock(return_value=('{"summary": "", "report": "好", "changes": []}', {}))) as ask:
                asyncio.run(ai_client.review_project("719", "台账", counts="", max_changes=5))
            self.assertEqual((limit, seconds), (ask.await_args.kwargs["max_tokens"], ask.await_args.kwargs["timeout"]))


class ChatTests(TrackingCase):
    def one(self, title, name, *, who="我", chat_name="周启明 719", other="周启明 719", at="2026-12-29 10:00", **extra):
        self.todo(title, **extra)
        self.at(WEDNESDAY)
        self.file(f"_微信聊天/{chat_name}.md", chat(("系统", "2026-12-01 08:00", "加好友"), (other, "2026-12-02 08:00", "你好"),
                                               (who, at, sent(name))))
        return [row["payload"]["evidence"]["how"] for row in self.look()]

    def test_format_named_in_the_title(self):
        self.assertEqual(["sent"], self.one("把两张布局图重画为Visio发周启明", "图1.vsdx"))

    def test_honorific_for_the_recipient(self):
        self.assertEqual(["sent"], self.one("把测试纲要交周老师", "测试纲要_1229.docx"))

    def test_vague_title_matches_by_recipient_only_in_a_private_chat(self):
        self.assertEqual(["sent"], self.one("给周启明发关联文档", "样例.xlsx"))

    def test_unrelated_file_to_the_same_person(self):
        self.assertEqual([], self.one("基于上一版完成设计方案修订并交周启明", "报价单.xlsx"))

    def test_one_of_the_things_in_the_title_is_not_the_whole(self):
        self.assertEqual([], self.one("补充门锁系统与温控检测工具的定位说明文档", "温控检测工具方案_修改稿.docx"))

    def test_unsure_about_a_file_sent_in_a_chat_the_model_looks_at_its_name(self):
        self.todo("补充门锁系统与温控检测工具的定位说明文档")
        self.at(WEDNESDAY)
        self.file("_微信聊天/周启明.md", chat(("周启明", "2026-12-29 09:00", "私下说的话"),
                                       ("我", "2026-12-29 10:00", sent("温控检测工具方案.docx"))))
        row, = self.look(None, verdicts("done"))
        self.assertEqual("sent", row["payload"]["evidence"]["how"])
        self.assertIn("微信「周启明」里项目经理发出的文件：温控检测工具方案.docx（2026-12-29 10:00）", self.model.calls[0][1]["content"])
        self.assertNotIn("私下说的话", self.model.calls[0][1]["content"])

    def test_all_of_the_things_in_the_title(self):
        self.assertEqual(["sent"], self.one("编写门锁系统与温控检测工具对接说明", "门锁系统与温控检测工具对接说明_1229.docx"))

    def test_sent_before_the_matter_existed(self):
        self.assertEqual([], self.one("把测试纲要交周老师", "测试纲要.docx", at="2026-12-27 10:00"))

    def test_someone_elses_matter_is_not_closed_by_what_i_sent(self):
        self.assertEqual([], self.one("把测试纲要交周老师", "测试纲要.docx", owner="李四"))

    def test_what_the_owner_sent_back(self):
        self.assertEqual(["got"], self.one("出具冷却系统技术方案", "冷却系统技术方案.docx", who="滨海大学 林志远",
                                           chat_name="滨海大学 林志远", other="滨海大学 林志远", owner="林志远"))

    def test_plain_text_files_and_group_chats(self):
        text = chat(("甲方 李工", "2026-12-29 09:00", "[文件] 需求规格.docx"), ("我", "2026-12-29 09:05", "[文件] 测试纲要.docx"),
                    ("王小满", "2026-12-29 09:06", "收到"))
        one, two = tracking.parse_chat("聊天/测试验证.md", text)
        self.assertEqual(("需求规格.docx", False, False), (one.name, one.mine, one.private))
        self.assertEqual(("2026-12-29 09:05:00", True, {"王小满", "甲方", "李工"}), (two.at, two.mine, set(two.people)))
        self.assertEqual([], tracking.parse_chat("说明.md", "# 说明\n**重点** 2026-12-29 09:00\n一句话"))


class AskTests(TrackingCase):
    def closing(self, title, quote="已经发给客户了", origin="meeting", ref="周报/1230.md"):
        number = self.todo(title)
        ids, dropped = candidates.queue("719", origin, [{
            "kind": "update_todo", "id": number, "field": "status", "value": "done",
            "evidence": {"ref": ref, "date": "2026-12-30", "quote": quote}}])
        self.assertEqual([], dropped)
        with db.get_conn() as conn:
            conn.execute("UPDATE candidates SET created_at='2026-12-30 05:00:00'")
        return number, ids[0]

    def test_what_a_meeting_said_is_asked_right_away(self):
        self.at(WEDNESDAY)
        self.closing("寄样品")
        card, = self.ask()
        self.assertIn("看起来做完了，《1230》（12-30）：「已经发给客户了」。可以关掉吗？", self.texts(card)[0])
        self.assertEqual([], self.ask(WEDNESDAY + timedelta(hours=1)))          # 只问一次

    def test_one_message_with_a_few_and_the_rest_in_the_morning(self):
        self.at(WEDNESDAY)
        for number in range(briefing.NOW_ITEMS + 2):
            self.closing(f"第{number}件要办的事{'甲乙丙丁戊己庚辛壬癸子丑'[number] * 3}")
        card, = self.ask()
        self.assertEqual(f"719 有 {briefing.NOW_ITEMS} 件事看起来可以关了", card["title"])
        self.assertNotIn("都记下来", str(card))         # 能不能关的要一件件答
        reader = briefing.Reader(db.get_user("pm"), WEDNESDAY.date(), ["719"], [], 6)
        items, _ = briefing.pick(reader, 6, db.list_briefings("pm", "2026-12-01"))
        self.assertEqual(2, len([item for item in items if item["kind"] == "new"]))
        card, = self.ask(WEDNESDAY + timedelta(hours=2))        # 多出来的没人问过，下一张接着问
        self.assertEqual("719 有 2 件事看起来可以关了", card["title"])
        self.assertEqual([], self.ask(WEDNESDAY + timedelta(hours=4)))

    def test_nights_and_bursts_wait(self):
        night = WEDNESDAY.replace(hour=22)
        self.at(night)
        self.closing("寄样品")
        self.assertEqual([], self.ask())
        morning = night + timedelta(hours=10, minutes=1)
        self.assertEqual(1, len(self.ask(morning)))
        self.closing("交图纸")
        self.assertEqual([], self.ask(morning + timedelta(minutes=10)))
        self.assertEqual(1, len(self.ask(morning + timedelta(minutes=31))))

    def test_closed_meanwhile_or_only_a_weekly_guess_is_not_asked(self):
        self.at(WEDNESDAY)
        number, _ = self.closing("寄样品")
        db.update_todo(number, status="done")
        self.closing("交图纸", origin="review")
        self.assertEqual([], self.ask())

    def test_not_yet_is_asked_again_only_on_new_evidence(self):
        self.at(WEDNESDAY)
        number, first = self.closing("寄样品")
        change = {"kind": "update_todo", "id": number, "field": "status", "value": "done"}
        again = lambda quote: candidates.queue("719", "file", [{**change, "evidence": {
            "ref": "周报/1230.md", "date": "2026-12-30", "quote": quote}}])[0]
        self.assertEqual([], again("客户签收了"))          # 正在问，不重复
        candidates.review(first, "pm", approve=False)
        self.assertEqual([], again("已经发给客户了"))        # 同一句话不再问
        self.assertEqual(1, len(again("客户签收了")))

    def test_projects_without_quiet_support_keep_the_old_rule(self):
        settings.update("quiet_support", "0", "admin", project="719")
        self.at(WEDNESDAY)
        number, first = self.closing("寄样品")
        candidates.review(first, "pm", approve=False)
        self.assertEqual([], candidates.queue("719", "file", [{
            "kind": "update_todo", "id": number, "field": "status", "value": "done",
            "evidence": {"ref": "别的.md", "quote": "寄了"}}])[0])
        self.assertEqual([], self.ask())
        self.assertEqual([], self.look())

    def test_the_due_reminder_gives_way_to_the_closing_question(self):
        self.at(WEDNESDAY)
        number, _ = self.closing("寄样品")
        db.update_todo(number, due_date="2026-12-30")
        reader = briefing.Reader(db.get_user("pm"), WEDNESDAY.date(), ["719"], [], 6)
        items, more = briefing.pick(reader, 6, [])
        self.assertEqual((["new"], 0), ([item["kind"] for item in items], more))

    def test_view_latest_shows_the_scheduled_message(self):
        self.at(WEDNESDAY)
        self.closing("寄样品")
        self.ask()
        self.assertIsNone(briefing.latest_card("pm"))


class ReadingTests(TrackingCase):
    def test_a_sentence_that_ends_something_is_read_at_once(self):
        self.todo("温控接口协议发给郑老师")
        self.file("占位.md", "# 开始\n第一次登记")
        self.look()
        db.update_absorb_run(db.list_absorb_runs(project="719")[0]["id"], status="done") if db.list_absorb_runs(
            project="719") else None
        with db.get_conn() as conn:
            conn.execute("UPDATE absorb_runs SET created_at='2026-12-30 05:00:00'")       # 13:00 刚读过一次
        self.at(WEDNESDAY)
        self.file("记录/1230.md", "# 今天\n别的事\n温控接口协议已经发给郑老师了", hours_ago=0.3)
        self.file("记录/别的.md", "# 别的\n随便写写", hours_ago=0.3)
        db.add_absorb_run("719", refs=["x"], planned_files=1, planned_chars=1, status="done")
        with db.get_conn() as conn:
            conn.execute("UPDATE absorb_runs SET created_at='2026-12-30 05:00:00'")
        self.look()
        run, = db.list_absorb_runs(project="719", statuses=("queued",))
        self.assertEqual((["记录/1230.md"], tracking.ORIGIN), (run["refs"], run["requested_by"]))
        model = FakeModel({"changes": [{"op": "update", "id": "T1", "field": "status", "value": "done", "evidence": {
            "file": "记录/1230.md", "quote": "温控接口协议已经发给郑老师了"}}]})
        asyncio.run(absorb.run_next(model_call=model))
        self.assertIn("chasing", model.calls[0][0]["content"])
        card, = self.ask()
        self.assertIn("温控接口协议发给郑老师", self.texts(card)[0])

    def test_ordinary_changes_are_read_every_few_hours(self):
        self.at(WEDNESDAY)
        self.file("记录/1230.md", "# 今天\n随便写写")
        self.look()
        sources.scan("719")
        self.look()
        run, = db.list_absorb_runs(project="719", statuses=("queued",))
        db.update_absorb_run(run["id"], status="done")
        with db.get_conn() as conn:
            conn.execute("UPDATE absorb_runs SET created_at='2026-12-30 05:00:00'")
        self.look(WEDNESDAY + timedelta(hours=1))
        self.assertEqual([], db.list_absorb_runs(project="719", statuses=("queued",)))
        self.look(WEDNESDAY + timedelta(hours=3))
        self.assertEqual(1, len(db.list_absorb_runs(project="719", statuses=("queued",))))

    def test_progress_is_asked_and_noted_once_agreed(self):
        settings.update("memory_auto_update", "low", "admin", project="719")
        number = self.todo("温控接口协议发给郑老师")
        self.at(WEDNESDAY)
        ids, _ = candidates.queue("719", "file", [{"kind": "update_todo", "id": number, "field": "note", "value": "初稿写完了。",
                                                   "evidence": {"ref": "记录/进展.md", "date": "2026-12-30", "quote": "初稿写完了"}}])
        self.assertNotIn("初稿写完了", db.get_todo(number)["body"])
        self.assertEqual("pending", db.get_candidate(ids[0])["status"])
        with db.get_conn() as conn:
            conn.execute("UPDATE candidates SET created_at='2026-12-30 05:00:00'")
        card, = self.ask()
        self.assertEqual("读了新资料，719 有 1 处要跟你对一下", card["title"])
        self.assertIn("温控接口协议发给郑老师\n新进展：初稿写完了（《进展》12-30）。要记上吗？", self.texts(card)[0].replace("*", ""))
        self.press(card, "记上")
        self.assertIn("初稿写完了（《进展》12-30）", db.get_todo(number)["body"])

    def test_chasing_noted_before_still_reaches_the_message(self):
        number = self.todo("温控接口协议发给郑老师")
        self.at(WEDNESDAY)
        ids, _ = candidates.queue("719", "file", [{"kind": "update_todo", "id": number, "field": "note", "chasing": True,
                                                   "value": "郑老师 12-30 又问什么时候给。",
                                                   "evidence": {"ref": "记录/沟通.md", "date": "2026-12-30", "quote": "什么时候给"}}])
        row = db.get_candidate(ids[0])
        self.assertEqual((25, briefing.MUST), briefing._matters(row, row["payload"], WEDNESDAY.date()))      # 现在先问
        candidates.auto_approve(ids, "system:quiet")            # 1.38.0 以前自动记上的
        self.assertIn("郑老师 12-30 又问什么时候给（《沟通》12-30）", db.get_todo(number)["body"])
        with patch.object(briefing, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda tz=None: WEDNESDAY.astimezone(tz)
            with db.get_conn() as conn:
                conn.execute("UPDATE candidates SET created_at='2026-12-30 05:00:00'")
            reader = briefing.Reader(db.get_user("pm"), WEDNESDAY.date(), ["719"], [], 6)
            item, = briefing.pick(reader, 6, [])[0]
            self.assertEqual("chase", item["kind"])
            shown = briefing._show_chased(item, None, reader)
            self.assertIn("对方在催：郑老师 12-30 又问什么时候给", shown.text)
            said, change = briefing._act_chased(item, None, reader, "done", {})
            self.assertEqual("done", db.get_todo(number)["status"])
            self.assertTrue(briefing._show_chased(item, change, reader).buttons)
            briefing._act_chased(item, change, reader, "undo", {})
            self.assertEqual("open", db.get_todo(number)["status"])

    def test_calls_are_reserved_and_batches_grow_with_the_backlog(self):
        settings.update("absorb_daily_calls", "20", "admin", project="719")
        self.assertEqual(15, absorb.usage_left("719")["calls"])
        piece = lambda chars: absorb.Material({}, "", 0, 0, [], [absorb.Piece("a.md", "", "", "", str(n), 1000)
                                                                 for n in range(chars // 1000)])
        self.assertEqual(20000, absorb.batch_size("719", [piece(50_000)], 15))
        self.assertEqual(50000, absorb.batch_size("719", [piece(500_000)], 15))
        self.assertEqual(absorb.BIG_BATCH, absorb.batch_size("719", [piece(3_000_000)], 15))
        settings.update("quiet_support", "0", "admin", project="719")
        self.assertEqual((20, 20000), (absorb.usage_left("719")["calls"], absorb.batch_size("719", [piece(500_000)], 15)))
        self.assertNotIn("chasing", absorb.extract_system("719"))

    def test_a_date_change_in_between_does_not_hide_the_ending(self):
        number = self.todo("寄样品")
        db.update_todo(number, due_date="2027-01-05")       # 改过日期，更新时间是今天
        memory = absorb.memory_context("719", "寄样品")
        change = {"op": "update", "id": f"T{number}", "field": "status", "value": "done",
                  "evidence": {"file": "a.md", "quote": "样品寄了"}}
        judged = absorb.judge("719", [change], memory, {"a.md": "2026-12-28"}, WEDNESDAY.date())
        self.assertEqual(1, len(judged.proposals))


class ScheduleTests(TrackingCase):
    def test_rests_at_night_and_in_proportion_to_how_long_it_takes(self):
        self.assertEqual(0, asyncio.run(tracking.tick(WEDNESDAY.replace(hour=22))))
        db.save_track_state("719", checked_at="2026-12-30 14:00:00", seconds=5)
        self.assertFalse(tracking._due("719", WEDNESDAY + timedelta(minutes=5)))
        self.assertTrue(tracking._due("719", WEDNESDAY + timedelta(minutes=10)))
        db.save_track_state("719", seconds=60)
        self.assertFalse(tracking._due("719", WEDNESDAY + timedelta(minutes=15)))
        self.assertTrue(tracking._due("719", WEDNESDAY + timedelta(minutes=20)))

    def test_off_projects_are_never_walked(self):
        settings.update("quiet_support", "0", "admin", project="719")
        with patch.object(workspace, "walk_files") as walk:
            self.assertEqual(0, asyncio.run(tracking.tick(WEDNESDAY)))
        walk.assert_not_called()

    def test_removed_files_leave_the_register_only_after_a_full_walk(self):
        path = self.file("a.docx")
        self.look()
        path.unlink()
        scope = workspace.service_scope("719")
        tracking.register("719", ([], False, "超时"), MONDAY)
        self.assertEqual(["a.docx"], list(db.workspace_files("719")))
        tracking.register("719", workspace.walk_files(scope, seconds=10, entries=100), MONDAY)
        self.assertEqual([], list(db.workspace_files("719")))


    def test_tidying_folders_or_a_mount_hiccup_does_not_make_old_files_new(self):
        self.todo("编写温控接口协议说明")
        self.at(WEDNESDAY)
        old = self.file("a/温控接口协议.docx", hours_ago=24 * 10)
        self.look()
        (self.root / "归档").mkdir()
        old.rename(self.root / "归档" / old.name)
        self.assertEqual([], self.look(None, verdicts("done")))
        self.assertEqual([], self.model.calls)
        many = [(f"f{n}.docx", os.stat_result((0,) * 6 + (1, 0, 1, 0))) for n in range(100)]
        tracking.register("719", (many, True, ""), WEDNESDAY)
        tracking.register("719", (many[:10], True, ""), WEDNESDAY)
        self.assertGreaterEqual(len(db.workspace_files("719")), 100)

    def test_a_first_walk_cut_short_registers_nothing(self):
        self.file("a.docx")
        walked = workspace.walk_files(workspace.service_scope("719"), seconds=10, entries=100)
        tracking.register("719", (walked[0], False, "超时"), WEDNESDAY)
        self.assertEqual({}, db.workspace_files("719"))



class ReadsAllTests(TrackingCase):
    """「只要放进工作区就读」：聊天按每条消息的日期读，后来放进来的不管写的是哪天的都读。"""

    def pending(self):
        with patch.object(sources, "_now", return_value=self.now.astimezone(timezone.utc)):
            sources.scan("719")
        return {item["ref"]: item["pending"] for item in absorb.pending_items("719", now=self.now.astimezone(timezone.utc))}

    def read(self, *replies):
        """读一次，返回模型收到的资料部分。"""
        model, run = FakeModel(*replies), absorb.request("719", queued=True, now=self.now.astimezone(timezone.utc))
        db.update_absorb_run(run["id"], status="running")
        asyncio.run(absorb.execute(db.get_absorb_run(run["id"]), model_call=model, now=self.now.astimezone(timezone.utc)))
        return model.calls[0][1]["content"].partition("## 新资料")[2], model.calls[0][1]["content"]

    def messages(self, *more):
        return chat(("系统", "2026-06-01 08:00", "加好友"), ("周启明", "2026-06-02 09:00", "半年前说的老事"),
                    ("周启明", "2026-12-28 09:00", "报价单什么时候给我"), ("我", "2026-12-28 09:30", "周四前发你"), *more)

    def test_a_chat_is_read_by_the_day_of_each_message(self):
        self.file("_微信聊天/周启明.md", self.messages())
        self.pending()
        change = {"op": "new_todo", "title": "周四前给周启明发报价单",
                  "evidence": {"file": "_微信聊天/周启明.md", "locator": "", "quote": "周四前发你"}}
        told, whole = self.read({"changes": [change]})
        self.assertNotIn("半年前", told)
        self.assertNotIn("加好友", told)
        self.assertIn("资料日期：2026-12-28 · 定位：2026-12-28", told)
        self.assertIn("周启明 09:00：报价单什么时候给我\n我 09:30：周四前发你", told)
        self.assertIn("别人消息里的「我」指说话的那个人", whole)
        row, = db.list_candidates(projects=["719"])
        self.assertEqual("2026-12-28", row["payload"]["evidence"]["date"])
        self.assertEqual({}, self.pending())
        # 又来了新消息：只读有新消息的那一天
        self.at(WEDNESDAY)
        self.file("_微信聊天/周启明.md", self.messages(("我", "2026-12-30 09:00", "报价单发你了")))
        self.pending()
        told, _ = self.read()
        self.assertIn("报价单发你了", told)
        self.assertNotIn("周四前发你", told)

    def test_each_quote_is_dated_by_its_own_message(self):
        pieces = [absorb.Piece("a.md", day, f"{day} · L1", text, day, 9, chat=True)
                  for day, text in (("2026-12-01", "先定周三"), ("2026-12-29", "改到周五"))]
        dated = [absorb._evidence({"evidence": {"file": "a.md", "quote": quote}}, {"a.md": "2026-12-29"}, pieces)["date"]
                 for quote in ("改到周五", "先定周三", "找不到的话")]
        self.assertEqual(["2026-12-29", "2026-12-01", "2026-12-01"], dated)

    def test_a_long_day_goes_as_one_passage_and_keeps_its_date(self):
        """一天的消息切成几小段，合起来送；定位对不上、引的话跨了两小段，都还能认出是哪天说的。"""
        lines = [("2026-12-27", 3, "先定周三"), ("2026-12-28", 9, "我 09:00：改到周五"), ("2026-12-28", 30, "周启明 09:30：好的，周五给你")]
        pieces = [absorb.Piece("a.md", day, f"{day} · L{line}-{line + 2}", text, text, 9, chat=True) for day, line, text in lines]
        first, second = absorb._joined(pieces)
        self.assertEqual(("2026-12-28", "2026-12-28 · L9-32", 2), (second.date, second.locator, len(second.text.split("\n"))))
        dated = [absorb._evidence({"evidence": {"file": "a.md", "locator": where, "quote": quote}}, {"a.md": "2026-12-28"}, pieces)["date"]
                 for where, quote in (("L9-32", "改到周五"), ("", "改到周五\n周启明 09:30：好的"), ("", "先定周三"))]
        self.assertEqual(["2026-12-28", "2026-12-28", "2026-12-27"], dated)

    def test_a_shortened_quote_or_the_day_in_the_locator_still_gives_the_date(self):
        pieces = [absorb.Piece("a.md", day, f"{day} · L1-1", text, day, 9, chat=True)
                  for day, text in (("2026-12-01", "样件先放一放"), ("2026-12-20", "样件下周给，运费我们出"))]
        dated = [absorb._evidence({"evidence": {"file": "a.md", "locator": where, "quote": quote}}, {"a.md": "2026-12-20"}, pieces)["date"]
                 for where, quote in (("", "样件下周给…我们出"), ("2026-12-20", "说好了下周给样件"), ("", "说好了下周给样件"))]
        self.assertEqual(["2026-12-20", "2026-12-20", "2026-12-01"], dated)

    def test_a_path_copied_with_an_underscore_for_a_space_is_the_same_document(self):
        cited = {"evidence": {"file": "1228/微信某校_周启明_1228.md", "quote": "报价单"}}
        dates = {"1228/微信某校 周启明_1228.md": "2026-12-28", "1229/微信某校 周启明_1229.md": "2026-12-29"}
        self.assertEqual("1228/微信某校 周启明_1228.md", absorb._evidence(cited, dates, [], loose=True)["ref"])
        self.assertIsNone(absorb._evidence(cited, dates, []))

    def test_put_in_later_is_read_whatever_date_it_carries(self):
        self.file("0301/老说明.md", "# 说明\n三月写的老说明")
        self.assertEqual({}, self.pending())                    # 第一次看时已有的旧资料照旧不读
        self.at(WEDNESDAY)
        self.file("0315/老纪要.md", "# 纪要\n三月开会的纪要，今天才放进来")
        os.makedirs(self.root / "归档")
        os.rename(self.root / "0301/老说明.md", self.root / "归档/0301老说明.md")
        self.assertEqual(["0315/老纪要.md"], list(self.pending()))    # 换位置的不算新放进来
        settings.update("quiet_support", "0", "admin", project="719")
        self.assertNotIn("0315/老纪要.md", self.pending())

    def test_ordinary_documents_are_split_as_before(self):
        text = "# 会议\n**结论** 2026-12-29 09:00\n一句话\n## 二\n内容"
        self.assertEqual(sources.markdown_segments(text), sources.read_segments("719", "a.md", text))
        settings.update("quiet_support", "0", "admin", project="719")
        self.assertEqual(sources.markdown_segments(self.messages()), sources.read_segments("719", "a.md", self.messages()))

if __name__ == "__main__":
    unittest.main()
