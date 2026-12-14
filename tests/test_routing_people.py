"""按参会人分拣：资料里提到的人、项目人员画像、打分和分拣衔接。"""
import json
import time
from dataclasses import asdict
from datetime import date, timedelta

from support import db
from intake_support import IntakeTestCase, meeting_doc
import meetings
import people
import roster
import routing

PARTICIPANTS = (
    "participants:\n"
    "  - name: 张三\n    side: 我方\n    org: 东软睿驰\n    role: PM\n    speaker: S1\n"
    "  - name: 李四（客户）\n    side: 客户\n    org: null\n    role: null\n    speaker: null\n"
    "  - name: S3\n    side: null\n    org: null\n    role: null\n    speaker: S3\n"
)


def people_doc(**kwargs):
    kwargs.setdefault("actions", "- [ ] 李四 | 2026-12-05 | 提交报告\n- [ ] 赵六 | | 确认样件")
    kwargs.setdefault("transcript", "[00:00:12] 张三(S1)：今天确认交付。\n[00:00:20] S2：好的。\n"
                                    "[00:00:30] 王五：我补充一点。\n[00:00:40] 赵六(S4)：收到。")
    return meeting_doc(participants=False, **kwargs).replace("participants: null\n", PARTICIPANTS)


class MentionTests(IntakeTestCase):
    def test_parsed_original_and_stored_card_name_the_same_people(self):
        parsed = meetings.parse(people_doc())
        expected = [
            people.PersonMention("张三", "attendee", "我方", "东软睿驰"),
            people.PersonMention("李四（客户）", "attendee", "客户", ""),
            people.PersonMention("王五", "speaker"),
            people.PersonMention("赵六", "speaker"),  # also an owner: the stronger role wins
        ]
        self.assertEqual(expected, meetings.person_mentions(parsed))
        report = self.ingest(people_doc())
        card = meetings.card(int(report["item_id"][1:]))
        self.assertEqual([asdict(mention) for mention in expected], card["people"])
        self.assertEqual(["张三", "王五", "赵六"], card["speakers"])
        self.assertEqual(meetings.routing_input(parsed).people, meetings.routing_input(card).people)

    def test_merge_keeps_first_place_strongest_role_and_any_side(self):
        merged = people.merge_mentions([
            people.PersonMention("李四", "owner"),
            people.PersonMention("李 四（东软）", "speaker", org="东软"),
            people.PersonMention("说话人2", "speaker"),
            people.PersonMention("  ", "attendee"),
            people.PersonMention("王五", "owner"),
        ])
        self.assertEqual([people.PersonMention("李 四（东软）", "speaker", "", "东软"),
                          people.PersonMention("王五", "owner")], merged)

    def test_people_do_not_change_routing_yet(self):
        report = self.ingest(people_doc(title="周会", project_hint=None))
        stored = db.get_meeting(int(report["item_id"][1:]))
        self.assertEqual(("", "unassigned"), (stored["routed_by"], stored["status"]))



def ago(days):
    return (date.today() - timedelta(days=days)).isoformat() + "T10:00:00+08:00"


def attendees(*names):
    rows = "".join(f"  - name: {name}\n    side: null\n    org: null\n    role: null\n    speaker: null\n"
                   for name in names)
    return "participants:\n" + rows


def doc(*names, title="周会", project_hint=None, start=None, token=None, actions="", transcript=""):
    text = meeting_doc(participants=False, title=title, project_hint=project_hint, start=start or ago(1),
                       token=token or f"tok-{abs(hash((names, title, start, actions)))}",
                       actions=actions, transcript=transcript)
    return text.replace("participants: null\n", attendees(*names))


class PeopleRoutingTests(IntakeTestCase):
    """杜莹芳（pm）负责 719、本田、雅迪；other 是王五的项目，她无权归入。"""

    def setUp(self):
        super().setUp()
        for name in ("本田", "雅迪"):  # init_db seeds 雅迪
            if not db.get_project_by_name(name):
                db.add_project(name)
            db.add_user_project("pm", name)
        for open_id, name, project, more in (
                ("liu", "刘一", "719", ()), ("chen", "陈二", "719", ()),
                ("sun", "孙七", "本田", ()), ("zhou", "周八", "本田", ()),
                ("qian", "钱总监", "719", ("本田", "雅迪")),
                ("wu", "吴九", "other", ()), ("zheng", "郑十", "other", ())):
            db.upsert_user(open_id, name=name, role="member", project=project, status="active")
            for extra in more:
                db.add_user_project(open_id, extra)
        db.set_setting("routing_people_mode", "on")

    def route(self, text, **kwargs):
        report = self.ingest(text, **kwargs)
        meeting = db.get_meeting(int(report["item_id"][1:]))
        return report, meeting, meeting["routing_history"][-1].get("detail", {}).get("people")

    def test_two_project_members_route_by_participants(self):
        report, meeting, detail = self.route(doc("刘一", "陈二", "杜莹芳"))
        self.assertEqual(("719", "participants"), (meeting["project"], meeting["routed_by"]))
        self.assertIn("刘一（项目成员）", meeting["routing_reason"])
        self.assertIn("陈二（项目成员）", meeting["routing_reason"])
        self.assertTrue(meeting["routing_reason"].startswith("参会人匹配："))
        self.assertEqual("719", detail["choice"])
        self.assertNotIn("杜莹芳", [row["name"] for row in detail["people"]])  # the uploader is left out
        self.assertEqual("participants", report["routing"]["routed_by"])

    def test_someone_in_every_project_does_not_decide(self):
        _, meeting, detail = self.route(doc("钱总监", "刘一"))
        self.assertEqual(("", "unassigned"), (meeting["project"], meeting["status"]))
        self.assertEqual("", detail["choice"])
        self.assertEqual("719", detail["hints"][0]["project"])
        self.assertIn("钱总监：项目成员（也在其他项目）", detail["hints"][0]["evidence"])

    def test_names_hitting_two_projects_are_settled_by_people_among_them_only(self):
        _, meeting, _ = self.route(doc("刘一", "陈二", title="719 与本田联合评审"))
        self.assertEqual(("719", "participants"), (meeting["project"], meeting["routed_by"]))
        self.assertIn("名称同时命中 719、本田", meeting["routing_reason"])
        db.upsert_user("yadi1", name="雅一", role="member", project="雅迪", status="active")
        db.upsert_user("yadi2", name="雅二", role="member", project="雅迪", status="active")
        _, meeting, detail = self.route(doc("雅一", "雅二", title="719 与本田联合评审", token="t2"))
        self.assertEqual("unassigned", meeting["status"])
        self.assertEqual({}, detail["scores"])

    def test_a_unique_name_still_wins_with_a_warning(self):
        report, meeting, detail = self.route(doc("孙七", "周八", title="719 周会"))
        self.assertEqual(("719", "name"), (meeting["project"], meeting["routed_by"]))
        self.assertEqual("本田", detail["choice"])
        self.assertTrue(any("参会人更像项目 本田" in w and "/meeting move" in w for w in report["warnings"]))

    def test_linked_personal_and_explicit_are_untouched(self):
        _, first, _ = self.route(doc("孙七", "周八", token="same"))
        self.assertEqual("本田", first["project"])
        report, merged, _ = self.route(doc("刘一", "陈二", token="same", start=ago(1)), channel="feishu_minutes")
        self.assertEqual(("本田", "linked"), (merged["project"], report["routing"]["routed_by"]))
        self.assertEqual(first["id"], merged["id"])  # merged into the 本田 meeting, its route kept
        _, personal, detail = self.route(doc("刘一", "陈二").replace("visibility: project", "visibility: personal"))
        self.assertEqual(("personal", None), (personal["visibility"], detail))
        _, explicit, detail = self.route(doc("刘一", "陈二", token="x3"), project="本田")
        self.assertEqual(("本田", "explicit", None), (explicit["project"], explicit["routed_by"], detail))

    def test_other_pms_projects_are_never_candidates(self):
        _, meeting, detail = self.route(doc("吴九", "郑十", "王五"))
        self.assertEqual("unassigned", meeting["status"])
        self.assertNotIn("other", json.dumps(detail, ensure_ascii=False))

    def test_history_scope_and_weight(self):
        for token, days in (("h1", 3), ("h2", 4), ("h3", 400)):
            self.route(doc("外部甲", token=token, start=ago(days)), project="本田")
        board = roster.build(["本田", "719"], uploader="pm")
        index = board.index
        stranger = index.resolve("外部甲").identities[0]
        self.assertEqual(("history", 2), (board.signals[stranger]["本田"].kind, board.signals[stranger]["本田"].count))
        self.assertAlmostEqual(0.6, board.signals[stranger]["本田"].weight)  # 0.4 + 0.2, the 400-day-old one is out
        meeting_id = db.get_meeting(1)["id"]
        for status, visibility in (("unassigned", "project"), ("archived", "project"), ("active", "personal")):
            db.set_meeting_route(meeting_id, project="本田", visibility=visibility, status=status,
                                 routed_by="manual", reason="测试")
            self.assertEqual(1, roster.build(["本田"], uploader="pm").signals[stranger]["本田"].count)
        db.set_meeting_route(meeting_id, project="本田", status="active", routed_by="model", reason="测试")
        self.assertAlmostEqual(0.5, roster.build(["本田"], uploader="pm").signals[stranger]["本田"].weight)  # 0.4×1 + 0.2×0.5

    def test_title_forms_count_only_with_one_candidate(self):
        db.add_org_unit("person", "吕建国")
        self.route(doc("吕建国", token="lv1", start=ago(2)), project="本田")
        board = roster.build(["719", "本田"], uploader="pm")
        self.assertEqual("title", board.score([people.PersonMention("吕总")]).people[0]["status"])
        self.assertAlmostEqual(0.2, board.score([people.PersonMention("吕总")]).scores["本田"])  # 0.4 × 0.5
        db.add_org_unit("person", "吕方")
        self.route(doc("吕方", token="lv2", start=ago(2)), project="719")
        self.assertEqual({}, roster.build(["719", "本田"], uploader="pm").score([people.PersonMention("吕总")]).scores)

    def test_modes(self):
        db.set_setting("routing_people_mode", "off")
        _, meeting, detail = self.route(doc("刘一", "陈二", token="m1"))
        self.assertEqual(("unassigned", None), (meeting["status"], detail))
        db.set_setting("routing_people_mode", "shadow")
        _, meeting, detail = self.route(doc("刘一", "陈二", token="m2"))
        self.assertEqual(("unassigned", "719", True), (meeting["status"], detail["choice"], detail["shadow"]))
        db.set_setting("routing_people_mode", "hint")
        _, meeting, detail = self.route(doc("刘一", "陈二", token="m3"))
        self.assertEqual(("unassigned", "719"), (meeting["status"], detail["choice"]))
        self.assertNotIn("shadow", detail)

    def test_query_count_does_not_grow_with_history(self):
        def count(token):
            statements = []
            with db.meeting_transaction() as conn:
                conn.set_trace_callback(statements.append)
                started = time.perf_counter()
                routing.route(meetings.routing_input(meetings.parse(doc("刘一", "陈二", token=token))),
                              db.get_user("pm"), conn=conn)
                return len(statements), time.perf_counter() - started
        for index in range(3):
            self.route(doc("孙七", "外部乙", token=f"a{index}", start=ago(index + 1)), project="本田")
        few, _ = count("q1")
        for index in range(30):
            self.route(doc("孙七", "外部乙", token=f"b{index}", start=ago(index + 1)), project="本田")
        many, seconds = count("q2")
        self.assertEqual(few, many)
        self.assertLess(seconds, 0.5)
