"""带着记忆看资料（looking.py）：对话里说「看一下」，后台对照已经记着的事读完，发一张卡片逐条问。"""
import asyncio
import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import support
from support import reply
import absorb
import activity
import briefing
import candidates
import chat
import db
import looking
import quiet
import settings
import sources
import views
from test_office import pdf, word
from test_tracking import WEDNESDAY, FakeModel, TrackingCase


def update(number, field, value, ref, quote, **extra):
    return {"op": "update", "id": f"T{number}", "field": field, "value": value, "evidence": {"file": ref, "quote": quote}, **extra}


def new(title, ref, quote):
    return {"op": "new_todo", "title": title, "evidence": {"file": ref, "quote": quote}}


class LookingCase(TrackingCase):
    def setUp(self):
        super().setUp()
        settings.update("memory_auto_update", "low", "admin", project="719")         # 每条都先问；直接改的见 test_autonomy.py
        self.at(WEDNESDAY)
        clock = patch.object(briefing, "datetime", wraps=datetime)
        clock.start().now.side_effect = lambda tz=None: self.now.astimezone(tz)
        self.addCleanup(clock.stop)

    def word(self, relative, *paragraphs, hours_ago=3.0):
        path = self.file(relative, "占位")
        path.write_bytes(word(*paragraphs))
        stamp = self.now.timestamp() - hours_ago * 3600
        os.utime(path, (stamp, stamp))
        return path

    def through(self, *changes, who="pm", **scope):
        """让它看，再把后台的读完。返回 (挑出来的, 排上的那次, 发出的卡片)。"""
        picked, run = looking.start(db.get_user(who), "719", paths=scope.pop("paths", []), **scope)
        return picked, run, self.read(*changes)

    def read(self, *changes, replies=None):
        before = self.feishu.await_count
        self.model = FakeModel(*(replies or [{"changes": list(changes)}]))
        while asyncio.run(absorb.run_next(model_call=self.model)):
            pass
        return [call.args[1] for call in self.feishu.await_args_list[before:]]

    def words(self, card):
        return views.plain(card, 6000) if "blocks" in card else str(card)


class LookTests(LookingCase):
    def test_what_changed_this_week_is_read_with_the_ledger_and_asked_item_by_item(self):
        number, done = self.todo("温控接口协议发给郑老师", due_date="2026-12-31"), self.todo("寄样件")
        self.word("旧/去年的.docx", "样件说明", hours_ago=24 * 40)
        self.word("进展/本周.docx", "温控接口协议初稿写完了，改到 1 月 6 日发", "样件已经寄出", "要约实验室排期", hours_ago=30)
        sources.scan("719")                         # 第一次登记：早就有的 Word 只记下段落
        self.assertEqual([], absorb.pending_items("719"))
        picked, run, cards = self.through(
            update(number, "due_date", "2027-01-06", "进展/本周.docx", "改到 1 月 6 日发"),
            update(number, "note", "初稿写完了", "进展/本周.docx", "温控接口协议初稿写完了"),
            update(done, "status", "done", "进展/本周.docx", "样件已经寄出"),
            new("约实验室排期", "进展/本周.docx", "要约实验室排期"), date_from="2026-12-24")
        self.assertEqual((["进展/本周.docx"], []), (picked["read"], picked["seen"]))
        self.assertIn("温控接口协议发给郑老师", str(self.model.calls[0]))         # 读的时候带着台账
        card, = cards
        self.assertEqual("看完了，719 有 4 处要跟你对一下", card["title"])
        text = self.words(card)
        self.assertLess(text.index("寄样件"), text.index("2027-01-06"))
        self.assertLess(text.index("初稿写完了"), text.index("约实验室排期"))
        self.assertIn("看了 1 份：《本周》。", text)
        self.assertTrue(quiet.plain(text), text)
        self.assertEqual("2026-12-31", db.get_todo(number)["due_date"])         # 没点之前什么都没改
        self.assertNotIn("初稿写完了", db.get_todo(number)["body"])
        self.assertEqual([], self.ask(WEDNESDAY + timedelta(hours=1)))           # 看完的卡片问过了，不再另发

    def test_take_all_leaves_the_closing_question(self):
        number, done = self.todo("温控接口协议发给郑老师", due_date="2026-12-31"), self.todo("寄样件")
        self.file("进展.md", "# 进展\n协议改到 1 月 6 日发，初稿写完了。样件已经寄出")
        _, _, (card,) = self.through(
            update(number, "due_date", "2027-01-06", "进展.md", "协议改到 1 月 6 日发"),
            update(number, "note", "初稿写完了", "进展.md", "初稿写完了"),
            update(done, "status", "done", "进展.md", "样件已经寄出"), paths=["进展.md"])
        button = next(b for b in views.buttons_of(card) if "都记下来" in b["label"])
        self.assertEqual("进展和改动都记下来（2 处）", button["label"])
        self.assertEqual("error", briefing.handle_card(button["value"], "other-pm")["toast"]["type"])
        after = briefing.handle_card(button["value"], "pm")
        self.assertEqual("记下了 2 处，点错可以撤回", after["toast"]["content"])
        self.assertEqual(("2027-01-06", "open"), (db.get_todo(number)["due_date"], db.get_todo(done)["status"]))
        self.assertIn("初稿写完了", db.get_todo(number)["body"])
        after = after["card"]["data"]
        self.assertEqual("看完了，719 有 1 件事看起来可以关了", after["title"])
        text = self.words(after)
        self.assertIn("截止：2026-12-31 → 2027-01-06", text)          # 点过以后写明改了什么
        self.assertIn("记上进展了", text)
        undo = [b for b in views.buttons_of(after) if b["label"] == "撤回"]
        self.assertEqual(2, len(undo))
        briefing.handle_card(undo[0]["value"], "pm")
        self.assertEqual("2026-12-31", db.get_todo(number)["due_date"])
        self.assertEqual("都处理过了", briefing.handle_card({**button["value"], "b": self.finished(card)}, "pm")["toast"]["content"])

    def finished(self, card):
        """把这张卡上剩下的都答掉，返回卡片编号。"""
        briefing_id = views.buttons_of(card)[0]["value"]["b"]
        for entry in db.get_briefing(briefing_id)["items"]:
            if entry["kind"] == "new":
                candidates.review(entry["id"], "pm", approve=False)
        return briefing_id

    def test_nothing_to_change_is_said_too(self):
        self.file("随笔.md", "# 随笔\n今天天气不错")
        _, _, (card,) = self.through(paths=["随笔.md"])
        self.assertEqual("看完了，没有要更新的", card["title"])
        self.assertIn("看了 1 份：《随笔》。", self.words(card))
        seen = [entry for entry in activity.overview("719", 60)["entries"] if entry["what"] == "看完资料问"]
        self.assertEqual([], seen)

    def test_read_before_is_not_read_again_but_what_is_open_is_shown(self):
        number = self.todo("温控接口协议发给郑老师")
        self.file("进展.md", "# 进展\n初稿写完了")
        self.through(update(number, "note", "初稿写完了", "进展.md", "初稿写完了"), paths=["进展.md"])
        picked, run, (card,) = self.through(paths=["进展.md"])
        self.assertEqual(([], ["进展.md"], []), (picked["read"], picked["seen"], self.model.calls))
        self.assertIn("初稿写完了", self.words(card))
        self.assertIn("1 份之前就看过，没有新内容，没有重看。", self.words(card))
        picked, _, _ = self.through(paths=["进展.md"], again=True)
        self.assertEqual((["进展.md"], 1), (picked["read"], len(self.model.calls)))

    def test_what_cannot_be_read_is_said(self):
        self.file("资料/老协议.doc", "旧格式")
        self.file("资料/进展.md", "# 进展\n写了一些")
        self.look()                                 # 平时每 10 分钟对一次文件名，旧格式的从那里知道
        for run in db.list_absorb_runs(project="719", statuses=("queued",)):
            db.update_absorb_run(run["id"], status="declined")
        picked, _, (card,) = self.through(paths=["资料", "没有的.md"])
        self.assertEqual((["资料/老协议.doc"], ["没有的.md"]), (picked["cannot"], picked["missing"]))
        self.assertIn("打不开或者读不出字的 1 份：《老协议》。", self.words(card))
        self.assertIsNone(looking.start(db.get_user("pm"), "719", paths=["没有的.md"])[1])

    def test_a_big_workspace_just_checked_is_not_walked_again(self):
        self.file("旧.md", "# 旧\n早就有")
        self.look()
        db.save_track_state("719", seconds=60)
        self.file("进展.md", "# 进展\n刚放进来的", hours_ago=0)
        walk = AssertionError("对话里不该走一遍大工作区")
        with patch.object(sources, "scan") as scan, patch.object(looking.workspace, "walk_files", side_effect=walk):
            picked, run = looking.start(db.get_user("pm"), "719", paths=["进展.md"])
            self.assertEqual((["进展.md"], []), (picked["read"], picked["missing"]))
            self.assertEqual((["进展.md"], 0), (looking.prepare(run)["refs"], scan.call_count))
            self.at(WEDNESDAY + timedelta(minutes=20))
            _, run = looking.start(db.get_user("pm"), "719", paths=["进展.md"])
            self.assertEqual(0, scan.call_count)
            looking.prepare(run)
            self.assertEqual(1, scan.call_count)
            _, run = looking.start(db.get_user("pm"), "719", paths=["刚放的目录"])       # 上次对的时候还没有：后台再找一遍
            self.assertIsNotNone(run)
            self.assertEqual(["刚放的目录"], looking.choose("719", paths=["刚放的目录"])["missing"])

    def test_out_of_calls_goes_on_the_next_day(self):
        number = self.todo("温控接口协议发给郑老师")
        self.file("进展.md", "# 进展\n初稿写完了")
        settings.update("absorb_daily_calls", "1", "admin", project="719")
        db.add_absorb_run("719", refs=[], status="done", calls=1, day="2026-12-30")
        _, run = looking.start(db.get_user("pm"), "719", paths=["进展.md"])
        self.assertEqual("later", run["status"])
        self.assertEqual([], self.read())
        self.at(WEDNESDAY + timedelta(hours=11))                     # 过了零点，还在免打扰
        self.assertEqual([], self.read())
        self.at(WEDNESDAY + timedelta(hours=19))
        card, = self.read(update(number, "note", "初稿写完了", "进展.md", "初稿写完了"))
        self.assertEqual("看完了，719 有 1 处要跟你对一下", card["title"])

    def test_half_way_out_of_calls_says_so_and_goes_on(self):
        for name in ("甲", "乙"):
            self.file(f"{name}.md", f"# {name}\n" + "写了一些。" * 3000)
        settings.update("absorb_daily_calls", "1", "admin", project="719")
        with patch.object(absorb, "batch_size", return_value=16000):
            _, _, (card,) = self.through(paths=["甲.md", "乙.md"])
            self.assertEqual("先看了一部分，还没有要更新的", card["title"])
            self.assertIn("还有 1 份今天看不完，明天接着看，看完告诉你。", self.words(card))
            later, = db.list_absorb_runs(project="719", statuses=("later",))
            self.assertEqual(1, len(later["refs"]))
            self.at(WEDNESDAY + timedelta(hours=19))
            card, = self.read({})
        self.assertIn("看了 1 份", self.words(card))
        self.assertEqual([], db.list_absorb_runs(project="719", statuses=("later", "queued")))

    def test_old_files_registered_late_are_not_this_weeks(self):
        """Word 这类 12-30 才第一次登记：登记时间在这一周里，文件其实是以前的。"""
        self.file("笔记/本周.md", "# 本周\n写了一些", hours_ago=30)
        self.file("笔记/旧的.md", "# 旧的\n写了一些", hours_ago=24 * 60)
        self.word("成品/一月的.docx", "一月的方案", hours_ago=24 * 300)
        self.word("成品/本周改的.docx", "本周的方案", hours_ago=30)
        sources.scan("719")
        with db.get_conn() as conn:
            conn.execute("UPDATE source_items SET first_seen_at='2026-12-01 00:00:00' WHERE ref LIKE '%.md'")
        picked, run, _ = self.through(date_from="2026-12-24")
        self.assertEqual({"笔记/本周.md", "成品/本周改的.docx"}, set(picked["read"]))
        self.assertEqual(["笔记/本周.md", "成品/本周改的.docx"], db.get_absorb_run(run["id"])["refs"])      # 先看笔记
        self.through(paths=["成品/一月的.docx"])                                  # 点名看过以后也还是旧文件
        self.assertNotIn("成品/一月的.docx", looking.choose("719", paths=[], date_from="2026-12-24")["seen"])
        self.at(WEDNESDAY + timedelta(days=1))
        self.word("成品/二月的函.docx", "以前写的，今天才放进来", hours_ago=24 * 300)
        self.assertEqual(["成品/二月的函.docx"], looking.start(db.get_user("pm"), "719", paths=[], date_from="2026-12-24")[0]["read"])

    def test_nothing_is_opened_while_the_person_waits(self):
        self.file("进展.md", "# 进展\n写了一些")
        self.word("成品/方案.docx", "方案")
        (self.root / "图纸.pdf").write_bytes(pdf("new drawing"))
        with patch.object(looking.workspace, "read_bytes", side_effect=AssertionError("对话里不该打开文件")):
            picked, run = looking.start(db.get_user("pm"), "719", paths=[], date_from="2026-12-24")
        self.assertEqual({"进展.md", "成品/方案.docx", "图纸.pdf"}, set(picked["read"]))
        card, = self.read({})
        self.assertIn("看了 3 份：《", self.words(card))
        self.assertIn("new drawing", str(self.model.calls[0]))

    def test_a_scan_without_words_is_said_and_not_opened_again(self):
        (self.root / "扫描件.pdf").write_bytes(pdf(""))
        self.file("进展.md", "# 进展\n写了一些")
        sources.scan("719")
        _, _, (card,) = self.through(paths=["扫描件.pdf", "进展.md"])
        self.assertIn("看了 1 份：《进展》。", self.words(card))
        self.assertIn("打不开或者读不出字的 1 份：《扫描件》。", self.words(card))
        self.assertEqual((["扫描件.pdf"], []), tuple(looking.choose("719", paths=["扫描件.pdf"])[key] for key in ("cannot", "read")))

    def big(self):
        """一批一天看不完的：聊天、平常的目录、成批导出的目录。一天 8 次，留 5 次判断做没做完，每次读一份。"""
        self.file("聊天.md", "# 聊天\n" + "说了一些。" * 500, hours_ago=100)
        self.word("平常/方案.docx", "方案写了一些。" * 350, hours_ago=90)
        for number in range(6):
            self.word(f"成批/{number}.docx", f"第 {number} 份导出。" * 300, hours_ago=30)
        settings.update("absorb_daily_calls", "10", "admin", project="719")
        for name, value in (("BIG_BATCH", 2500), ("LOOK_SPARE", 2)):
            patcher = patch.object(absorb, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(absorb, "batch_size", return_value=2500)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_too_much_for_a_day_starts_with_what_people_wrote(self):
        self.big()
        sources.scan("719")
        opened, read = [], absorb.read_material
        with patch.object(absorb, "read_material", side_effect=lambda scope, item, **kw: opened.append(item["ref"]) or read(scope, item, **kw)):
            _, run, (card,) = self.through(date_from="2026-12-24")
        self.assertEqual(["聊天.md", "平常/方案.docx"], opened[:2])
        self.assertLess(len(opened), 6)                                     # 今天轮不到的不打开
        self.assertEqual("先看了一部分，还没有要更新的", card["title"])
        self.assertIn("明天接着看", self.words(card))
        self.assertTrue(quiet.plain(self.words(card)))
        self.assertEqual(2, absorb.usage_left("719")["calls"])                 # 给当天别的事留的
        number = self.todo("寄样件")
        self.file("样件.md", "# 样件\n样件已经寄出")
        _, _, (card,) = self.through(update(number, "status", "done", "样件.md", "样件已经寄出"), paths=["样件.md"])
        self.assertEqual("看完了，719 有 1 件事看起来可以关了", card["title"])
        later, = db.list_absorb_runs(project="719", statuses=("later",))
        self.assertTrue(all(ref.startswith("成批/") for ref in later["refs"]), later["refs"])
        self.at(WEDNESDAY + timedelta(hours=19))
        while db.list_absorb_runs(project="719", statuses=("later",)):
            card = self.read({}, {})[-1]
            self.at(self.now + timedelta(days=1))
        self.assertEqual("看完了，没有要更新的", card["title"])
        self.assertEqual([], looking.choose("719", paths=[], date_from="2026-12-24")["read"])

    def test_stop_when_told(self):
        self.big()
        user = db.get_user("pm")
        self.through(date_from="2026-12-24")
        self.assertEqual(1, looking.stop(user, "719"))
        self.assertEqual([], db.list_absorb_runs(project="719", statuses=("later", "queued")))
        self.assertEqual(0, looking.stop(user, "719"))
        self.at(WEDNESDAY + timedelta(days=1))
        _, run = looking.start(user, "719", paths=["成批"])
        real = absorb.read_batch

        async def told_to_stop(*args, **kwargs):
            looking.stop(user, "719")
            return await real(*args, **kwargs)
        with patch.object(absorb, "read_batch", side_effect=told_to_stop) as batches:
            card, = self.read({})
        self.assertEqual(1, batches.call_count)
        self.assertIn("份按你说的不看了。", self.words(card))
        self.assertEqual([], db.list_absorb_runs(project="719", statuses=("later", "queued")))

    def test_no_calls_left_the_next_morning_waits_quietly(self):
        self.big()
        self.through(date_from="2026-12-24")
        self.at(WEDNESDAY + timedelta(hours=19))
        db.add_absorb_run("719", refs=[], status="done", calls=10, day="2026-12-31")
        self.assertEqual([], self.read({}))
        self.assertEqual(1, len(db.list_absorb_runs(project="719", statuses=("later",))))

    def test_people_and_replaced_decisions_are_asked_too(self):
        old = db.add_fact("decision", "样件用钢制外壳", "", project="719")
        with db.get_conn() as conn:
            conn.execute("UPDATE facts SET created_at='2026-12-01 00:00:00', updated_at='2026-12-01 00:00:00'")
        self.file("纪要.md", "# 纪要\n样件外壳改为铝合金。何小雨负责结构")
        evidence = {"file": "纪要.md", "quote": "样件外壳改为铝合金"}
        _, _, (card,) = self.through(
            {"op": "supersede", "id": f"F{old}", "type": "decision", "title": "样件外壳改为铝合金", "body": "", "evidence": evidence},
            {"op": "new_person", "name": "何小雨", "title": "结构", "evidence": {**evidence, "quote": "何小雨负责结构"}},
            paths=["纪要.md"], who="admin")             # 人员归管理员定，别人的卡片上不列
        text = self.words(card)
        self.assertIn("用它代替原来的「样件用钢制外壳」吗？", text)
        self.assertIn("何小雨", text)
        self.assertTrue(quiet.plain(text), text)
        after = briefing.handle_card(next(b["value"] for b in views.buttons_of(card) if b["label"] == "都记下来"), "admin")
        self.assertEqual("记下了 2 处，点错可以撤回", after["toast"]["content"])
        self.assertEqual("✅ 719 处理好了", after["card"]["data"]["title"])
        self.assertNotEqual("active", db.get_fact(old)["status"])
        self.assertTrue(quiet.plain(self.words(after["card"]["data"])))
        for button in [b for b in views.buttons_of(after["card"]["data"]) if b["label"] == "撤回"]:
            self.assertEqual("success", briefing.handle_card(button["value"], "admin")["toast"]["type"])
        self.assertEqual("active", db.get_fact(old)["status"])

    def test_what_was_refused_or_decided_before_is_shown_to_the_model(self):
        ids, _ = candidates.queue("719", "file", [{"kind": "new_todo", "title": "整理旧图纸目录", "evidence": {"ref": "旧.md", "date": "2026-12-20", "quote": "整理"}}])
        candidates.review(ids[0], "pm", approve=False)
        with patch.object(db, "meeting_decisions", return_value=[{"day": "2026-12-28", "text": "样件外壳用铝合金"}]):
            self.file("进展.md", "# 进展\n整理旧图纸目录，样件外壳用铝合金")
            self.through(paths=["进展.md"])
        asked = str(self.model.calls[0])
        self.assertIn("用户说过不要记的（换个说法也不要再提）", asked)
        self.assertIn("- 整理旧图纸目录", asked)
        self.assertIn("- 2026-12-28 样件外壳用铝合金", asked)
        settings.update("quiet_support", "0", "admin", project="719")
        self.assertNotIn("用户说过不要记的", absorb.memory_context("719", "整理旧图纸目录").text)

    def test_what_was_waiting_before_is_said_so(self):
        number = self.todo("温控接口协议发给郑老师")
        self.file("进展.md", "# 进展\n初稿写完了")
        self.through(update(number, "note", "初稿写完了", "进展.md", "初稿写完了"), paths=["进展.md"])
        self.file("进展.md", "# 进展\n初稿写完了\n\n# 又一节\n样件寄了一半", hours_ago=1)
        _, _, (card,) = self.through(update(number, "note", "样件寄了一半", "进展.md", "样件寄了一半"), paths=["进展.md"])
        self.assertIn("上面有 1 处是之前就读出来、还没定的，这次一起列上。", self.words(card))

    def test_a_failed_read_is_said_plainly(self):
        self.file("进展.md", "# 进展\n初稿写完了")
        looking.start(db.get_user("pm"), "719", paths=["进展.md"])
        card, = self.read(replies=[absorb.AbsorbModelError("模型返回空内容")] * 3)
        self.assertIn("1 份没读成，过一会儿再跟我说一次「看一下」。", self.words(card))
        self.assertTrue(quiet.plain(self.words(card)))

    def test_a_restart_in_the_middle_starts_it_over_once(self):
        self.file("进展.md", "# 进展\n初稿写完了")
        _, run = looking.start(db.get_user("pm"), "719", paths=["进展.md"])
        db.update_absorb_run(run["id"], status="running")
        self.assertEqual(1, absorb.recover())
        self.assertEqual("queued", db.get_absorb_run(run["id"])["status"])
        db.update_absorb_run(run["id"], status="running")
        absorb.recover()
        self.assertEqual("failed", db.get_absorb_run(run["id"])["status"])

    def test_more_than_one_card_holds_comes_after_this_one(self):
        numbers = [self.todo(f"{word}样件要寄{word}") for word in "甲乙丙丁戊己庚辛壬癸子丑"]
        self.file("进展.md", "# 进展\n" + "\n".join(f"{n}号有进展" for n in numbers))
        _, _, (card,) = self.through(*[update(n, "note", f"{n}号有进展", "进展.md", f"{n}号有进展") for n in numbers], paths=["进展.md"])
        self.assertEqual("看完了，719 有 10 处要跟你对一下", card["title"])
        with db.get_conn() as conn:
            conn.execute("UPDATE candidates SET created_at='2026-12-30 05:00:00'")
        self.assertEqual([], self.ask(WEDNESDAY + timedelta(hours=1)))           # 这张还没点完
        briefing.handle_card(next(b["value"] for b in views.buttons_of(card) if "都记下来" in b["label"]), "pm")
        card, = self.ask(WEDNESDAY + timedelta(hours=1))
        self.assertEqual("读了新资料，719 有 2 处要跟你对一下", card["title"])


class TalkTests(LookingCase):
    def say(self, text, *script, who="pm"):
        api = AsyncMock(side_effect=script)

        async def turn():
            result = await chat.ask("c1", db.get_user(who), text, chat_type="p2p")
            await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))
            return result
        with patch.object(support.ai_client._client.chat.completions, "create", api), \
                patch.object(support.ai_client, "compact_history", AsyncMock()):
            result = asyncio.run(turn())
        self.api = api
        return result

    def told(self):
        return list(support.tool_messages(self.api.await_args_list[-1].kwargs["messages"]).values())

    def offered(self):
        return {tool["function"]["name"] for tool in self.api.await_args_list[0].kwargs["tools"]}

    def test_look_through_starts_and_answers_at_once(self):
        self.file("本周/进展.md", "# 进展\n初稿写完了", hours_ago=30)
        turn = self.say("看一下一周内更新的文档", reply(calls=[("look_through", {"date_from": "2026-12-24"})]), reply("在看了，看完发卡片问你。"))
        self.assertEqual("在看了，看完发卡片问你。", turn.reply)
        told, = self.told()
        self.assertEqual((1, ["本周/进展.md"], 0), (told["reading"], told["files"], told["already_read"]))
        self.assertIn("看完系统发卡片", told["note"])
        self.file("另一份.md", "# 另一份\n写了一些")
        self.say("再看看另一份", reply(calls=[("look_through", {"paths": ["另一份.md"]})]), reply("好，排在后面看。"))
        self.assertIn("前面还有一批在看", self.told()[-1]["note"])
        self.assertEqual(2, len(self.read({}, {})))

    def test_a_lot_to_read_says_how_long_and_can_be_stopped(self):
        LookTests.big(self)
        self.say("看一下一周内更新的文档", reply(calls=[("look_through", {"date_from": "2026-12-24"})]), reply("约 8 份，要看几天。"))
        told, = self.told()
        self.assertEqual((8, "成批", 6), (told["reading"], told["folders"][0]["path"], told["folders"][0]["files"]))
        self.assertGreater(told["days"], 1)
        self.assertIn(f"大约要 {told['days']} 天看完", told["note"])
        self.say("不用看了", reply(calls=[("look_through", {"stop": True})]), reply("好，不看了。"))
        self.assertEqual(1, self.told()[-1]["stopped"])
        self.assertEqual([], self.read())

    def test_look_through_needs_a_scope_and_something_in_it(self):
        self.say("看一下", reply(calls=[("look_through", {}), ("look_through", {"paths": ["没有"]})]), reply("要看哪些？"))
        self.assertEqual(["invalid_argument", "not_found"], [row["error"] for row in self.told()])

    def test_a_file_read_to_answer_is_checked_against_the_ledger_afterwards(self):
        number = self.todo("温控接口协议发给郑老师")
        self.file("进展.md", "# 进展\n温控接口协议发给郑老师这件事，初稿写完了")
        self.say("进展.md 写了什么", reply(calls=[("read_document", {"path": "进展.md"})]), reply("写了初稿的进展。"))
        told, = self.told()
        self.assertIn("温控接口协议发给郑老师", told["related"][0])
        run, = db.list_absorb_runs(project="719", statuses=("queued",))
        self.assertEqual((["进展.md"], {"ask": 0}, "pm"), (run["refs"], {"ask": run["look"]["ask"]}, run["requested_by"]))
        card, = self.read(update(number, "note", "初稿写完了", "进展.md", "初稿写完了"), new("约排期", "进展.md", "初稿写完了"))
        self.assertEqual("看完了，719 有 1 处要跟你对一下", card["title"])           # 新读到的先记着，不在这里问
        self.assertIn("刚才看《进展》的时候对出来的。", self.words(card))
        self.say("再说一遍", reply(calls=[("read_document", {"path": "进展.md"})]), reply("同上。"))
        self.assertEqual([], db.list_absorb_runs(project="719", statuses=("queued",)))      # 没改过，不再读

    def test_nothing_to_change_stays_silent_after_an_answer(self):
        self.file("随笔.md", "# 随笔\n天气不错")
        self.say("随笔写了什么", reply(calls=[("read_document", {"path": "随笔.md"})]), reply("写了天气。"))
        self.assertEqual([], self.read())

    def test_other_projects_stay_as_they_were(self):
        settings.update("quiet_support", "0", "admin", project="719")
        self.todo("温控接口协议发给郑老师")
        self.file("进展.md", "# 进展\n温控接口协议发给郑老师，初稿写完了")
        self.say("进展.md 写了什么", reply(calls=[("read_document", {"path": "进展.md"})]), reply("写了初稿的进展。"))
        self.assertNotIn("look_through", self.offered())
        self.assertNotIn("related", self.told()[0])
        self.assertEqual([], db.list_absorb_runs(project="719"))


if __name__ == "__main__":
    unittest.main()
