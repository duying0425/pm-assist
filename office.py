"""Word、Excel、PowerPoint、PDF 里的文字：转成带标题和表格的纯文本，资料吸收和对话读文件共用（v1.37.0）。

.docx/.xlsx/.pptx 本质是装着 XML 的 zip，用标准库解析；PDF 用 pypdf（没装时不读 PDF）。只取文字，不取图片；
修订里删掉的字、目录、隐藏的工作表不要，Word 批注放在最后。旧版 .doc/.xls/.ppt 读不了。
文件是别人写的：解压后太大的、带 DTD 的一律拒绝。
"""
from __future__ import annotations

from datetime import date, timedelta
import io
import logging
import posixpath
import re
import time
from xml.etree import ElementTree
import zipfile

try:
    import pypdf
except ImportError:         # 没装就只是不读 PDF
    pypdf = None

PART_BYTES = 80_000_000     # 一个 XML 部件解压后的上限
TEXT_CHARS = 600_000        # 一份文件最多取多少字
PDF_PAGES = 200
PDF_SECONDS = 40            # pypdf 是纯 Python，复杂的页面很慢

logging.getLogger("pypdf").setLevel(logging.ERROR)


class OfficeError(ValueError):
    """读不出文字，原因可以直接给人看。"""


def _local(node) -> str:
    return node.tag.rpartition("}")[2] if isinstance(node.tag, str) else ""


def _attr(node, name: str) -> str:
    return next((value for key, value in node.attrib.items() if key.rpartition("}")[2] == name), "") if node is not None else ""


def _child(node, name: str):
    return next((child for child in node if _local(child) == name), None) if node is not None else None


class _Package:
    def __init__(self, data: bytes):
        try:
            self.zip = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as exc:
            raise OfficeError("文件打不开，可能加了密码、损坏，或者是改了扩展名的旧格式。") from exc
        self.names = set(self.zip.namelist())

    def xml(self, name: str):
        """一个部件的根节点；没有这个部件时为 None。"""
        if name not in self.names:
            return None
        if self.zip.getinfo(name).file_size > PART_BYTES:
            raise OfficeError("文件内容太大，读不了。")
        try:
            data = self.zip.read(name)
            if b"<!DOCTYPE" in data[:2000]:
                raise OfficeError("文件里带有不该有的内容，没有读。")
            return ElementTree.fromstring(data)
        except (ElementTree.ParseError, zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, OSError) as exc:
            raise OfficeError("文件损坏，读不出文字。") from exc

    def links(self, name: str) -> dict[str, str]:
        """这个部件引用的其他部件：{编号: 路径}。"""
        folder, base = posixpath.split(name)
        root = self.xml(f"{folder}/_rels/{base}.rels")
        return {} if root is None else {
            _attr(item, "Id"): posixpath.normpath(posixpath.join(folder, _attr(item, "Target"))).lstrip("/")
            if not _attr(item, "Target").startswith("/") else _attr(item, "Target").lstrip("/") for item in root}


def _row(cells: list[str]) -> str:
    cells = [" ".join(cell.split()) for cell in cells]
    while cells and not cells[-1]:
        cells.pop()
    return "| " + " | ".join(cells) + " |" if any(cells) else ""


# ── Word ─────────────────────────────────────────────────────

_SKIP = {"del", "moveFrom", "instrText", "Fallback", "pPr", "rPr"}
_HEADING_NAME = re.compile(r"^(?:heading|标题)\s*(\d)$", re.I)


def _styles(package: _Package) -> tuple[dict[str, int], set[str]]:
    """({样式编号: 标题级别}, 目录用的样式)。"""
    levels, contents = {}, set()
    for style in package.xml("word/styles.xml") if "word/styles.xml" in package.names else ():
        name, number = _attr(_child(style, "name"), "val"), _attr(style, "styleId")
        outline = _attr(_child(_child(style, "pPr"), "outlineLvl"), "val")
        if match := _HEADING_NAME.match(name):
            levels[number] = int(match[1])
        elif outline.isdecimal() and int(outline) < 9:
            levels[number] = int(outline) + 1
        if re.match(r"toc\b|toc\s*\d|目录", name, re.I):
            contents.add(number)
    return levels, contents


def _inline(node) -> str:
    out = []
    for child in node:
        name = _local(child)
        if name in _SKIP:
            continue
        if name == "t":
            out.append(child.text or "")
        elif name in ("tab", "br", "cr"):
            out.append(" ")
        elif name == "p":       # 文本框里的段落
            out.append(" " + _inline(child) + " ")
        else:
            out.append(_inline(child))
    return "".join(out)


def _docx(data: bytes) -> list[str]:
    package = _Package(data)
    root = package.xml("word/document.xml")
    if root is None:
        raise OfficeError("不是有效的 Word 文件。")
    levels, contents = _styles(package)
    out: list[str] = []

    def walk(node):
        for child in node:
            name = _local(child)
            if name == "p":
                style = _attr(_child(_child(child, "pPr"), "pStyle"), "val")
                text = " ".join(_inline(child).split())
                if text and style not in contents:
                    out.append(f"{'#' * min(levels[style], 6)} {text}" if style in levels else text)
            elif name == "tbl":
                for row in child:
                    if _local(row) == "tr" and (line := _row([_inline(cell) for cell in row if _local(cell) == "tc"])):
                        out.append(line)
            elif name not in _SKIP and name != "sectPr":
                walk(child)

    walk(root)
    comments = package.xml("word/comments.xml")
    notes = [] if comments is None else [
        f"- {_attr(note, 'author') or '未署名'}：{text}" for note in comments if (text := " ".join(_inline(note).split()))]
    return out + (["# 批注", *notes] if notes else [])


# ── Excel ────────────────────────────────────────────────────

_DATE_FORMATS = {*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59)}
_CELL = re.compile(r"([A-Z]+)\d+")


def _date_styles(package: _Package) -> set[int]:
    """单元格样式里哪些是日期。"""
    root = package.xml("xl/styles.xml")
    if root is None:
        return set()
    custom = {int(_attr(item, "numFmtId")) for item in root.iter() if _local(item) == "numFmt"
              and re.search(r"[ymd]", re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", _attr(item, "formatCode")), re.I)}
    formats = _child(root, "cellXfs")
    return {number for number, item in enumerate(formats if formats is not None else ())
            if int(_attr(item, "numFmtId") or 0) in _DATE_FORMATS | custom}


def _column(ref: str) -> int:
    match = _CELL.match(ref)
    number = 0
    for letter in match[1] if match else "A":
        number = number * 26 + ord(letter) - 64
    return number - 1


def _xlsx(data: bytes) -> list[str]:
    package = _Package(data)
    book = package.xml("xl/workbook.xml")
    if book is None:
        raise OfficeError("不是有效的 Excel 文件。")
    shared_root = package.xml("xl/sharedStrings.xml")
    shared = [] if shared_root is None else [
        "".join(node.text or "" for node in item.iter() if _local(node) == "t") for item in shared_root]
    links, dates, out, size = package.links("xl/workbook.xml"), _date_styles(package), [], 0
    settings = _child(book, "workbookPr")
    epoch = date(1904, 1, 1) if _attr(settings, "date1904") in ("1", "true") else date(1899, 12, 30)

    def value(cell) -> str:
        kind, node = _attr(cell, "t"), _child(cell, "v")
        if kind == "inlineStr":
            return "".join(item.text or "" for item in cell.iter() if _local(item) == "t")
        text = node.text or "" if node is not None else ""
        if kind == "s":
            return shared[int(text)] if text.isdecimal() and int(text) < len(shared) else ""
        if kind in ("", "n") and int(_attr(cell, "s") or 0) in dates:
            try:
                if 1 <= float(text) < 200000:
                    return (epoch + timedelta(days=int(float(text)))).isoformat()
            except ValueError:
                pass
        return text

    for sheet in _child(book, "sheets") if _child(book, "sheets") is not None else ():
        root = package.xml(links.get(_attr(sheet, "id"), ""))
        rows = _child(root, "sheetData")
        if rows is None or _attr(sheet, "state") in ("hidden", "veryHidden"):
            continue
        out.append(f"# 工作表：{_attr(sheet, 'name')}")
        for row in rows:
            cells: list[str] = []
            for cell in row:
                position = _column(_attr(cell, "r")) if _attr(cell, "r") else len(cells)
                if position < 200:
                    cells += [""] * (position - len(cells)) + [value(cell)]
            if line := _row(cells):
                out.append(line)
                size += len(line)
            if size > TEXT_CHARS:
                return out
    return out


# ── PowerPoint ───────────────────────────────────────────────

def _slide_lines(root) -> list[str]:
    out = []

    def walk(node):
        for child in node:
            name = _local(child)
            if name == "tr":
                out.append(_row(["".join(item.text or "" for item in cell.iter() if _local(item) == "t")
                                 for cell in child if _local(cell) == "tc"]))
            elif name == "p":
                out.append(" ".join("".join(item.text or "" for item in child.iter() if _local(item) == "t").split()))
            elif name != "Fallback":
                walk(child)

    walk(root)
    return [line for line in out if line]


def _pptx(data: bytes) -> list[str]:
    package = _Package(data)
    deck = package.xml("ppt/presentation.xml")
    if deck is None:
        raise OfficeError("不是有效的 PowerPoint 文件。")
    links, slides, out = package.links("ppt/presentation.xml"), _child(deck, "sldIdLst"), []
    for number, item in enumerate(slides if slides is not None else (), 1):
        rel = next((value for key, value in item.attrib.items() if key.endswith("}id")), "")
        path = links.get(rel, "")
        root = package.xml(path)
        if root is None:
            continue
        out += [f"# 第 {number} 页", *_slide_lines(root)]
        notes = next((target for target in package.links(path).values() if "notesSlide" in target), "")
        said = [line for line in _slide_lines(package.xml(notes)) if not line.isdecimal()] if notes in package.names else []
        out += [f"备注：{line}" for line in said]
    return out


# ── PDF ──────────────────────────────────────────────────────

def _pdf(data: bytes) -> list[str]:
    out, deadline = [], time.monotonic() + PDF_SECONDS
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise OfficeError("PDF 加了密码，读不了。")
        for number, page in enumerate(reader.pages, 1):
            if number > PDF_PAGES or time.monotonic() > deadline:
                out.append(f"（后面还有，只读了前 {number - 1} 页）")
                break
            if lines := [line.strip() for line in (page.extract_text() or "").splitlines() if line.strip()]:
                out += [f"# 第 {number} 页", *lines]
    except OfficeError:
        raise
    except Exception as exc:        # 坏掉的 PDF 会抛各种错
        raise OfficeError("PDF 损坏，读不出文字。") from exc
    return out


_READERS = {".docx": _docx, ".xlsx": _xlsx, ".pptx": _pptx, **({".pdf": _pdf} if pypdf else {})}
SUFFIXES = tuple(_READERS)


def supported(name: str) -> bool:
    return posixpath.splitext(name)[1].casefold() in _READERS


def extract(name: str, data: bytes) -> str:
    """文件里的文字；一个字都没有时（扫描件）为空。读不了抛 OfficeError。"""
    lines = _READERS[posixpath.splitext(name)[1].casefold()](data)
    text = "\n".join(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", line) for line in lines)
    return text if len(text) <= TEXT_CHARS else text[:TEXT_CHARS] + "\n（太长，后面的没有读）"
