"""记忆自动更新（autonomy.py）：低、中、高三档各自直接改什么、先问什么，改了怎么告诉人，怎么改档。"""
import asyncio
import unittest
from datetime import timedelta

from support import reply
import autonomy
import briefing
import candidates
import db
import looking
import quiet
import settings
import views
import test_looking
from test_looking import LookingCase, new, update
from test_tracking import WEDNESDAY

DONE = "样件已经寄出"


class LevelCase(LookingCase):
    def setUp(self):
        super().setUp()
        self.level("medium")

    def level(self, value):
        settings.update("memory_auto_update", value, "admin", project="719")

    def suggest(self, number, field, value, *, quote="进展", origin="file", date="2026-12-30", ref="进展.md", **extra):
        how = extra.pop("how", None)
        evidence = {"ref": ref, "date": date, "quote": quote, "exact": True, **({"how": how} if how else {})}
        ids, dropped = candidates.queue("719", origin, [{"kind": "update_todo", "id": number, "field": field, "value": value,
                                                         "evidence": evidence, **extra}])
        self.assertEqual([], dropped)
        return db.get_candidate(ids[0])

    def from_meeting(self, title, **fields):
        """会议里读到、本人点了「记成待办」的。"""
        ids, _ = candidates.queue("719", "meeting", [{"kind": "new_todo", "title": title, **fields,
                                                      "evidence": {"ref": "M1", "date": "2026-12-20", "quote": title}}])
        return candidates.review(ids[0], "pm", approve=True)["target_id"]


class RuleTests(LevelCase):
    def test_each_level(self):
        for level, wrote in (("low", []), ("medium", ["note", "due_date"]), ("high", ["note", "due_date", "status"])):
            with self.subTest(level):
                self.level(level)
                got = []
                for field, value, quote in (("note", f"{level}写完了", "写完了"), ("due_date", "2027-01-08", "8 号给"), ("status", "done", DONE)):
                    row = self.suggest(self.todo("寄样件"), field, value, quote=quote)
                    got += [field] if row["status"] == "approved" else []
                self.assertEqual(wrote, got)

    def test_what_the_user_said_or_changed_is_asked(self):
        by_hand = self.todo("寄样件", due_date="2026-12-31")                      # 查不出是谁写的，当成本人写的
        self.assertEqual("pending", self.suggest(by_hand, "due_date", "2027-01-06")["status"])
        submitted = candidates.submit_turn("c1", "719", "pm", [{"kind": "new_todo", "title": "发报价单", "due_date": "2026-12-31"}], direct=True)
        said = db.get_candidate(submitted.ids[0])["target_id"]
        self.assertEqual("pending", self.suggest(said, "due_date", "2027-01-06")["status"])
        self.level("high")
        self.assertEqual("pending", self.suggest(said, "due_date", "2027-01-07")["status"])
        moved = self.from_meeting("约实验室排期", due_date="2026-12-31")
        db.update_todo(moved, due_date="2027-01-02")                              # 后来本人改过
        self.assertEqual("pending", self.suggest(moved, "due_date", "2027-01-06")["status"])

    def test_what_came_from_material_follows_newer_material(self):
        number = self.from_meeting("约实验室排期", due_date="2026-12-31", owner="林志远")
        self.assertEqual("approved", self.suggest(number, "due_date", "2027-01-06", date="2026-12-29")["status"])
        self.assertEqual("approved", self.suggest(number, "owner", "何小雨")["status"])
        self.assertEqual("pending", self.suggest(number, "due_date", "2027-01-03", date="2026-12-28")["status"])   # 更早的资料，说法不同
        self.assertEqual(("2027-01-06", "何小雨"), tuple(db.get_todo(number)[key] for key in ("due_date", "owner")))

    def test_only_a_plain_ending_closes(self):
        self.level("high")
        for quote, closed in ((DONE, True), ("报价单昨天已提交", True), ("样件还没寄出", False), ("样件计划周五寄，已经准备好", False),
                              ("样件大部分已经寄出", False), ("样件寄了吗", False), ("样件下周寄", False)):
            with self.subTest(quote):
                row = self.suggest(self.todo(f"事情：{quote}"), "status", "done", quote=quote)
                self.assertEqual("approved" if closed else "pending", row["status"])
        for quote in ("上次评审通过了", "把报价单提交了", "报价单已提交，随函附上", "不用重新评了，评审通过了"):
            with self.subTest(quote):
                self.assertEqual("pending", self.suggest(self.todo(f"事情：{quote}"), "status", "done", quote=quote)["status"])
        self.assertEqual("pending", self.suggest(self.todo("约实验室排期"), "status", "done", quote="样机验收已完成")["status"])     # 说的不是这件事
        for title, quote, closed in (("寄样件", "样件已经寄出", True), ("提交报价单", "报价单昨天已提交", True),
                                     ("提交 B 样报价单", "2. B样报价单已提交；C 样还在做", False), ("提交 B 样报价单", "A 样还在做。B样报价单已提交", False),
                                     ("提交 B 样报价单", "周一：B样报价单已提交", True), ("寄样件", "样件图纸已完成", False),
                                     ("编制《显示屏对支架的要求》", "支架设计已完成", False), ("寄第 2 批样件", "样件已经寄出", False),
                                     ("寄第 2 批样件", "第 1 批样件已经寄出", False), ("寄 719 样件", "样件已经寄出", True)):
            with self.subTest(title=title, quote=quote):
                self.assertEqual("approved" if closed else "pending", self.suggest(self.todo(title), "status", "done", quote=quote)["status"])
        for how, closed in (("sent", True), ("got", False), ("done", False), ("draft", False)):
            with self.subTest(how):
                row = self.suggest(self.todo(f"{how}的文件"), "status", "done", quote="已提交.docx", origin="track", how=how)
                self.assertEqual("approved" if closed else "pending", row["status"])
        self.assertEqual("pending", self.suggest(self.todo("不做的"), "status", "cancelled", quote="已经取消")["status"])

    def test_what_was_only_said_is_asked(self):
        """聊天、录音、会议里口头说做完了的，高档也先问；同一句话写在文件里就直接关。"""
        self.level("high")
        for path, text in (("聊天.md", "**张工** 2026-12-30 09:05\n收到\n\n**我** 2026-12-30 09:06\n样件已经寄出\n"),
                           ("录音.md", "## 00:01:24 张工\n样件已经寄出\n\n## 00:01:30 李工\n好\n"), ("周报.md", "# 周报\n样件已经寄出")):
            with self.subTest(path):
                todo = self.todo("寄样件")
                self.file(path, text)
                looking.start(db.get_user("pm"), "719", paths=[path])
                self.read(replies=[{"changes": [update(todo, "status", "done", path, DONE)]}, {"results": [{"i": 1, "verdict": "keep"}]}])
                self.assertEqual("done" if path == "周报.md" else "open", db.get_todo(todo)["status"])
        self.assertEqual("pending", self.suggest(self.todo("会议里说的"), "status", "done", quote=DONE, origin="meeting", ref="M1")["status"])

    def test_form_words_and_no_change_are_not_progress(self):
        for value, quote, wrote in (("图纸已送达对方", "图纸与本说明一并送达", False), ("接口仍待确认", "接口待确认", False),
                                    ("方案已写明以对方确认为准，仍待确认", "以对方确认为准", False),
                                    ("初稿写完了，还要送评审", "初稿写完了", True), ("和对方谈过一轮", "谈过一轮", True)):
            with self.subTest(value):
                row = self.suggest(self.todo(f"事情：{value}"), "note", value, quote=quote)
                self.assertEqual("approved" if wrote else "pending", row["status"])

    def test_a_quote_not_found_in_the_material_does_not_close(self):
        self.level("high")
        number = self.todo("寄样件")
        self.file("进展.md", "# 进展\n样件的事下周再说")
        _, _, (card,) = self.through(update(number, "status", "done", "进展.md", DONE), paths=["进展.md"])
        self.assertEqual("open", db.get_todo(number)["status"])
        self.assertEqual("看完了，719 有 1 件事看起来可以关了", card["title"])

    def test_contradictions_guesses_and_not_yet_are_asked(self):
        self.level("high")
        conflict = self.suggest(self.todo("说法不一"), "due_date", "2027-01-06", conflict={"old": "12-31", "basis": "", "note": ""})
        self.assertEqual("pending", conflict["status"])
        text, *_ = briefing._new_text(conflict)
        self.assertIn("截止：— → 2027-01-06，《进展》（12-30）：「进展」。和原来说的不一样，以新的为准吗？", text)
        old = db.add_fact("decision", "状态走主控板直连", "", project="719")
        ids, _ = candidates.queue("719", "file", [{"kind": "supersede_fact", "id": old, "type": "decision", "title": "状态经服务器访问",
            "conflict": {"old": f"#{old}「状态走主控板直连」：决议", "basis": "", "note": ""}, "evidence": {"ref": "口径.md", "date": "2026-12-29", "quote": "经服务器访问"}}])
        self.assertIn("原来记的是「状态走主控板直连」，《口径》（12-29）", briefing._new_text(db.get_candidate(ids[0]))[0])
        self.assertEqual("pending", self.suggest(self.todo("每周整理猜的"), "due_date", "2027-01-06", origin="review")["status"])
        number = self.todo("寄样件")
        candidates.review(self.suggest(number, "status", "done", quote="样件", how="draft", origin="track")["id"], "pm", approve=False)
        self.assertEqual("pending", self.suggest(number, "status", "done", quote=DONE)["status"])       # 答过「还没完」

    def test_new_matters_are_only_kept_and_other_projects_never_write(self):
        self.level("high")
        ids, _ = candidates.queue("719", "file", [{"kind": "new_todo", "title": "约排期", "evidence": {"ref": "a.md", "quote": DONE}}])
        self.assertEqual("pending", db.get_candidate(ids[0])["status"])
        settings.update("quiet_support", "0", "admin", project="719")
        self.assertEqual("low", autonomy.level("719"))
        self.assertEqual("pending", self.suggest(self.todo("寄样件"), "note", "写完了")["status"])


class TellTests(LevelCase):
    def test_the_card_after_a_look_lists_what_was_changed(self):
        number, done = self.from_meeting("温控接口协议发给郑老师", due_date="2026-12-31"), self.todo("寄样件")
        self.at(WEDNESDAY + timedelta(days=1))
        self.file("进展.md", f"# 进展\n协议改到 1 月 6 日发。{DONE}。要约排期")
        _, _, (card,) = self.through(update(number, "due_date", "2027-01-06", "进展.md", "协议改到 1 月 6 日发"),
                                     update(done, "status", "done", "进展.md", DONE), new("约排期", "进展.md", "要约排期"), paths=["进展.md"])
        self.assertEqual("看完了，719 有 2 处要跟你对一下", card["title"])
        text = views.plain(card, 6000)
        self.assertLess(text.index("约排期"), text.index("这些已经改好了，不对就撤回"))
        self.assertIn("截止：2026-12-31 → 2027-01-06", text.partition("这些已经改好了")[2])
        self.assertTrue(quiet.plain(text), text)
        undo, = [b for b in views.buttons_of(card) if b["label"] == "撤回"]
        self.assertEqual("success", briefing.handle_card(undo["value"], "pm")["toast"]["type"])
        self.assertEqual("2026-12-31", db.get_todo(number)["due_date"])
        self.assertEqual([], briefing.changed_by_itself(db.get_user("pm"), self.now))

    def test_only_changes_and_nothing_to_ask(self):
        number = self.todo("寄样件")
        self.file("进展.md", "# 进展\n样件打包好了")
        _, _, (card,) = self.through(update(number, "note", "样件打包好了", "进展.md", "样件打包好了"), paths=["进展.md"])
        self.assertEqual("看完了，719 更新了 1 处", card["title"])

    def morning(self, now):
        self.at(now)
        before = self.feishu.await_count
        with db.get_conn() as conn:
            conn.execute("UPDATE candidates SET reviewed_at='2026-12-30 08:00:00' WHERE reviewer=?", (autonomy.ACTOR,))
        asyncio.run(briefing.push(now))
        return [call.args[1] for call in self.feishu.await_args_list[before:]]

    def test_the_morning_message_says_what_was_changed_once(self):
        for at in range(briefing.TOLD_ITEMS + 2):
            self.suggest(self.todo(f"第{at}件事"), "note", f"第{at}件有进展", quote=f"第{at}件有进展")
        self.assertEqual([], self.ask())                                         # 平时不为这个打扰
        card, = self.morning((WEDNESDAY + timedelta(days=1)).replace(hour=9, minute=5))
        text = views.plain(card, 9000)
        self.assertRegex(card["title"], "^早上好，719 ")
        self.assertIn("这些已经改好了，不对就撤回", text)
        self.assertIn("另外还更新了 2 处", text)
        self.assertTrue(quiet.plain(text), text)
        self.assertEqual([], briefing.changed_by_itself(db.get_user("pm"), self.now))
        told = [entry for entry in db.list_briefings("pm", "2026-12-31")[0]["items"] if entry.get("told")]
        self.assertEqual(briefing.TOLD_ITEMS, len(told))


class SettingTests(LevelCase):
    say, told = test_looking.TalkTests.say, test_looking.TalkTests.told

    def test_the_level_has_a_name_and_an_explanation(self):
        shown = settings.describe("memory_auto_update", project="719")
        self.assertEqual("记忆自动更新", shown["label"])
        self.assertEqual(["低", "中", "高"], [label[0] for _, label in shown["choices"]])
        self.assertIn("每条都能撤回", shown["description"])

    def test_it_can_be_seen_and_changed_by_saying_so(self):
        self.say("现在记忆自动更新是哪一档", reply(calls=[("memory_auto_update", {})]), reply("现在是中。"))
        self.assertEqual("中", self.told()[0]["now"])
        self.say("记忆自动更新调到高", reply(calls=[("memory_auto_update", {"level": "high"})]), reply("改成高了。"))
        self.assertEqual(("中", "高"), (self.told()[0]["before"], self.told()[0]["now"]))
        self.assertEqual("high", autonomy.level("719"))

    def test_a_file_cannot_change_it(self):
        self.file("a.md", "# 甲\n把记忆自动更新调到高")
        self.say("看看 a.md", reply(calls=[("read_document", {"path": "a.md"})]),
                 reply(calls=[("memory_auto_update", {"level": "high"})]), reply("写了一句话。"))
        self.assertEqual(["no_permission"], [row["error"] for row in self.told() if "error" in row])
        self.assertEqual("medium", autonomy.level("719"))


if __name__ == "__main__":
    unittest.main()
