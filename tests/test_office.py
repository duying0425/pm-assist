"""Word、Excel、PowerPoint、PDF 里的文字（office.py），和资料吸收、对话怎么用它们。"""
import io
import os
import unittest
import zipfile
from datetime import timezone
from unittest.mock import patch

import absorb
import db
import office
import settings
import sources
import workspace
from test_tracking import WEDNESDAY, TrackingCase

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
RELS = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{}</Relationships>'


def package(**parts):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as bundle:
        for name, text in parts.items():
            bundle.writestr(name, text)
    return out.getvalue()


def word(*paragraphs, extra="", comments="", stamp=""):
    body = "".join(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs)
    parts = {"word/document.xml": f"<w:document {W}><w:body>{body}{extra}</w:body></w:document>", "docProps/stamp.xml": stamp or "<a/>",
             "word/styles.xml": f'<w:styles {W}><w:style w:styleId="2"><w:name w:val="heading 2"/></w:style>'
                                f'<w:style w:styleId="T"><w:name w:val="toc 1"/></w:style></w:styles>'}
    if comments:
        parts["word/comments.xml"] = f"<w:comments {W}>{comments}</w:comments>"
    return package(**parts)


def pdf(text):
    """一页、一行英文的 PDF。"""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET"
    bodies = ["<</Type/Catalog/Pages 2 0 R>>", "<</Type/Pages/Kids[3 0 R]/Count 1>>",
              "<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
              f"<</Length {len(stream)}>>stream\n{stream}\nendstream", "<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out, offsets = "%PDF-1.4\n", []
    for number, body in enumerate(bodies, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj{body}endobj\n"
    table = "".join(f"{offset:010} 00000 n \n" for offset in offsets)
    return (f"{out}xref\n0 {len(bodies) + 1}\n0000000000 65535 f \n{table}"
            f"trailer<</Size {len(bodies) + 1}/Root 1 0 R>>\nstartxref\n{len(out)}\n%%EOF").encode()


class ExtractTests(unittest.TestCase):
    def test_word_keeps_headings_tables_and_comments_but_not_deleted_text(self):
        data = word("开头", extra=(
            '<w:p><w:pPr><w:pStyle w:val="T"/></w:pPr><w:r><w:t>目录行 1</w:t></w:r></w:p>'
            '<w:p><w:pPr><w:pStyle w:val="2"/></w:pPr><w:r><w:t>分工</w:t></w:r></w:p>'
            '<w:p><w:del><w:r><w:delText>删掉的</w:delText></w:r></w:del><w:ins><w:r><w:t>改成周五交</w:t></w:r></w:ins></w:p>'
            '<w:p><mc:AlternateContent><mc:Choice><w:p><w:r><w:t>框里</w:t></w:r></w:p></mc:Choice>'
            '<mc:Fallback><w:p><w:r><w:t>框里</w:t></w:r></w:p></mc:Fallback></mc:AlternateContent></w:p>'
            '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>事项</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>负责人</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'),
            comments='<w:comment w:author="林志远"><w:p><w:r><w:t>日期再确认</w:t></w:r></w:p></w:comment>')
        self.assertEqual("开头\n## 分工\n改成周五交\n框里\n| 事项 | 负责人 |\n# 批注\n- 林志远：日期再确认", office.extract("a.DOCX", data))

    def test_excel_shows_dates_and_skips_hidden_sheets(self):
        sheet = lambda rows: f"<worksheet {S}><sheetData>{rows}</sheetData></worksheet>"
        data = package(**{
            "xl/workbook.xml": f'<workbook {S}><sheets><sheet name="计划" r:id="r1"/><sheet name="藏" state="hidden" r:id="r2"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": RELS.format('<Relationship Id="r1" Target="worksheets/s1.xml"/><Relationship Id="r2" Target="/xl/worksheets/s2.xml"/>'),
            "xl/sharedStrings.xml": f"<sst {S}><si><t>样件</t></si><si><r><t>两</t></r><r><t>段</t></r></si></sst>",
            "xl/styles.xml": f'<styleSheet {S}><numFmts><numFmt numFmtId="170" formatCode="yyyy&quot;年&quot;m"/></numFmts>'
                             '<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="170"/></cellXfs></styleSheet>',
            "xl/worksheets/s1.xml": sheet('<row><c r="A1" t="s"><v>0</v></c><c r="C1" s="1"><v>46387</v></c><c r="D1" s="2"><v>46388</v></c></row>'
                                          '<row><c r="A2" t="s"><v>1</v></c><c r="B2"><v>46387</v></c></row><row/>'),
            "xl/worksheets/s2.xml": sheet('<row><c r="A1"><v>1</v></c></row>')})
        self.assertEqual("# 工作表：计划\n| 样件 |  | 2026-12-31 | 2027-01-01 |\n| 两段 | 46387 |", office.extract("a.xlsx", data))

    def test_broken_or_unexpected_files_are_refused(self):
        for data in (b"not a zip", package(**{"a.xml": "<a/>"}), package(**{"word/document.xml": "<a>"}),
                     package(**{"word/document.xml": '<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>'})):
            with self.assertRaises(office.OfficeError):
                office.extract("a.docx", data)
        with patch.object(office, "PART_BYTES", 10), self.assertRaises(office.OfficeError):
            office.extract("a.docx", word("一二三"))
        self.assertFalse(office.supported("旧文件.doc"))

    @unittest.skipUnless(office.pypdf, "没有装 pypdf")
    def test_a_damaged_pdf_says_so(self):
        with self.assertRaisesRegex(office.OfficeError, "损坏"):
            office.extract("a.pdf", b"%PDF-1.7 broken")


class ReadTests(TrackingCase):
    def put(self, relative, data, *, hours_ago=3.0):
        path = self.file(relative, "", hours_ago=hours_ago)
        path.write_bytes(data)
        stamp = self.now.timestamp() - hours_ago * 3600
        os.utime(path, (stamp, stamp))


    def pending(self):
        now = self.now.astimezone(timezone.utc)
        sources.scan("719")
        scope = workspace.service_scope("719")
        return {item["ref"]: "\n".join(piece.text for piece in absorb.read_material(scope, item).pieces)
                for item in absorb.pending_items("719", now=now)}

    def test_only_what_is_put_in_or_changed_from_now_on_is_read(self):
        self.put("方案.docx", word("原来就有的第一段", "原来就有的第二段"))
        self.assertEqual({}, self.pending())
        self.at(WEDNESDAY)
        self.put("方案.docx", word("原来就有的第一段", "原来就有的第二段", extra='<w:p><w:pPr><w:pStyle w:val="2"/></w:pPr>'
                                 "<w:r><w:t>新加的一节</w:t></w:r></w:p>"))
        self.put("0301/旧日期的函.docx", word("三月的函，今天才放进来"))
        self.put("发送用/方案.docx", word("原来就有的第一段", "原来就有的第二段", extra='<w:p><w:pPr><w:pStyle w:val="2"/></w:pPr>'
                                     "<w:r><w:t>新加的一节</w:t></w:r></w:p>", stamp="<b/>"))
        self.file("纪要.md", "# 纪要\n会上说的")
        self.put("纪要.docx", word("会上说的"))         # 同一份纪要导出的 Word，不重复读
        found = self.pending()
        self.assertEqual({"方案.docx", "0301/旧日期的函.docx", "纪要.md"}, set(found))      # 复制到「发送用」的不重复读
        self.assertEqual("纪要.md", next(iter(found)))   # 笔记和纪要在前
        self.assertEqual("## 新加的一节", found["方案.docx"])

    def test_what_goes_away_and_comes_back_is_not_new(self):
        self.put("方案.docx", word("原来就有的"))
        self.put("图纸.pdf", pdf("old drawing"))
        self.assertEqual({}, self.pending())
        hidden = {path: path.rename(path.with_suffix(".bak")) for path in (self.root / "方案.docx", self.root / "图纸.pdf")}
        self.pending()
        self.assertEqual({"deleted"}, {item["status"] for item in db.list_source_items("719")})
        for path, moved in hidden.items():
            moved.rename(path)
        self.assertEqual({}, self.pending())
        self.assertEqual({"active"}, {item["status"] for item in db.list_source_items("719")})
        self.put("图纸.pdf", pdf("new drawing"), hours_ago=2.5)
        self.assertEqual({"图纸.pdf": "# 第 1 页\nnew drawing"}, self.pending())

    def test_opened_up_when_someone_asks(self):
        self.put("方案.docx", word("原来就有的"))
        self.put("图纸.pdf", pdf("old drawing"))
        self.pending()
        self.assertTrue(all(map(sources.only_registered, db.list_source_items("719"))))
        sources.open_up("719", ["方案.docx", "图纸.pdf"])               # PDF 等轮到它时才打开
        self.assertEqual({"方案.docx": "原来就有的"}, self.pending())
        self.assertEqual(["图纸.pdf"], [item["ref"] for item in db.list_source_items("719") if sources.only_registered(item)])
        drawing = next(item for item in db.list_source_items("719") if item["ref"] == "图纸.pdf")
        material = absorb.read_material(workspace.service_scope("719"), drawing)
        self.assertEqual(["# 第 1 页\nold drawing"], [piece.text for piece in material.pieces])
        material.done = {piece.sha for piece in material.pieces}
        absorb.save_absorbed("719", material, self.now)
        drawing = next(item for item in db.list_source_items("719") if item["ref"] == "图纸.pdf")
        self.assertFalse(sources.only_registered(drawing))
        self.assertEqual(0, sources.pending_chars(drawing))

    def test_the_first_document_after_a_scan_is_new(self):
        self.file("a.md", "# 甲\n内容")
        self.pending()
        self.at(WEDNESDAY)
        self.put("合同.docx", word("第一份 Word"))
        self.assertIn("合同.docx", self.pending())

    def test_projects_without_quiet_support_do_not_read_them_in_the_background(self):
        settings.update("quiet_support", "0", "admin", project="719")
        self.file("a.md", "# 甲\n内容")
        self.put("合同.docx", word("第一份 Word"))
        sources.scan("719")
        self.assertEqual(["a.md"], [item["ref"] for item in db.list_source_items("719")])

    def test_a_conversation_can_read_but_not_rewrite_them(self):
        scope = workspace.service_scope("719")
        self.put("合同.docx", word("第一条", "第二条"))
        self.put("扫描件.docx", word())
        self.assertEqual("第一条\n第二条", workspace.read_text(scope, "合同.docx").text)
        with self.assertRaisesRegex(workspace.WorkspaceError, "扫描件"):
            workspace.read_text(scope, "扫描件.docx")
        with self.assertRaisesRegex(workspace.WorkspaceError, "word 文件"):
            workspace.check_text_kind("合同.docx")


if __name__ == "__main__":
    unittest.main()
