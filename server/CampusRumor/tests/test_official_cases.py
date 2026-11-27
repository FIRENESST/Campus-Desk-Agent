import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

try:
    from app.analysis import assessment
except ModuleNotFoundError as exc:
    if exc.name != "app":
        raise
    raise unittest.SkipTest("optional CampusRumor delivery package is not installed") from exc
from app.core import config, db
from server.CampusRumor import official_cases, student


class ArchivedNoticeTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        data = Path(temporary)
        self.enterContext(patch.object(config, "DATA_DIR", data))
        self.enterContext(patch.object(config, "now", return_value=datetime(2026, 11, 23, 12)))
        self.enterContext(patch.object(db, "DB_PATH", data / "test.db"))
        db.init()
        self.index = data / "dataset" / "index.json"
        self.url = "https://its.cuc.edu.cn/2026/1029/c123a456/page.htm"
        self.row = {"label": "0", "judge_source": "human（凭据：官方通知全文）", "event": "校园网收费",
                    "case_dir": "billing", "url": self.url}
        self.file = self.index.parent / "billing" / "text" / "official_notice.txt"
        self.file.parent.mkdir(parents=True)
        self.body = ("关于校园网恢复计量计费的通知\n发布时间：2026-10-29\n来源：" + self.url
                     + "\n\n本测试通知说明校园网收费。测试期间访问校内资源不计费。")
        self.file.write_text(self.body, encoding="utf-8")
        self.write_index(self.row)

    def write_index(self, *rows):
        self.index.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")

    def lookup(self, question, day="2026-11-23"):
        return official_cases.lookup(question, day, assessment.assess(question, day))

    def test_public_card_and_natural_question_use_the_same_notice(self):
        self.write_index(self.row, self.row)
        card, = student.student_feed()["confirmed"]
        self.assertEqual(card["verdict"], "official_notice")
        self.assertEqual(card["published_on"], "2026-10-29")
        self.assertNotIn("reviewed_on", card)
        notices, matches = self.lookup("听说校园网收费，是真的吗？")
        self.assertEqual(notices, card["sources"])
        self.assertEqual(matches[0]["key"], assessment.assess("校园网收费")["claims"][0]["key"])
        self.assertEqual(matches[0]["status"], "supported")
        self.assertEqual(matches[0]["evidence"][0]["url"], self.url)
        self.assertEqual(self.lookup("校园网的官方澄清是什么？"), (notices, []))

    def test_topic_does_not_confirm_other_claims_or_other_schools(self):
        for question in ("听说校园网翻倍收费了", "听说明天校园网开始收费", "大家都必须交校园网费吗？"):
            with self.subTest(question=question):
                notices, matches = self.lookup(question)
                self.assertTrue(notices)
                self.assertFalse(matches)
        for question in ("明天校园网要断网吗？", "北京大学校园网收费是真的吗？", "怎样核对通知来源？"):
            self.assertEqual(self.lookup(question), ([], []))
        self.assertEqual(self.lookup("校园网收费是真的吗？", "2026-10-28"), ([], []))

    def test_withdrawn_missing_and_untrusted_sources_do_not_appear(self):
        self.write_index(dict(self.row, label="-1"), dict(self.row, judge_source="AI"),
                         dict(self.row, case_dir="../outside"), dict(self.row, url="https://example.com/notice"))
        self.assertFalse(student.student_feed()["confirmed"])
        self.write_index(self.row)
        self.file.write_text(self.body.replace("2026-10-29", "2025-10-29"), encoding="utf-8")
        self.assertEqual(self.lookup("校园网收费是真的吗？"), ([], []))
        self.file.write_text(self.body, encoding="utf-8")
        self.assertTrue(student.student_feed()["confirmed"])
        self.write_index()
        self.assertFalse(student.student_feed()["confirmed"])
