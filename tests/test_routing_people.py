"""按参会人分拣：资料里提到的人、项目人员画像、打分和分拣衔接。"""
from dataclasses import asdict

from support import db
from intake_support import IntakeTestCase, meeting_doc
import meetings
import people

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
