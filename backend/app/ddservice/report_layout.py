"""Deterministic layout pass for generated bank due-diligence reports."""

from __future__ import annotations

import re

from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor


PROFILE = "bank_polished_v1"

NAVY = "25456B"
BLUE = "3A6EA5"
PALE_BLUE = "EAF2F8"
PALEST_BLUE = "F5F8FB"
INK = "24313F"
MUTED = "667788"
LINE = "B8C5D1"
LIGHT_LINE = "D9E1E8"
WHITE = "FFFFFF"

MAJOR = re.compile(r"^[一二三四五六七八九十]+、")
MINOR = re.compile(r"^（[一二三四五六七八九十]+）")
PHOTO_LABEL = re.compile(r"^[一二三四五六七八九十0-9]+[、.]\s*(?:生产环境|仓储环境|厂区概览)")

LABELS = {
    "申请人名称", "统一社会信用代码", "申请产品", "申请授信额度", "利率", "期限", "担保方式",
    "信用等级", "集团限额", "授信用途", "是否首贷户", "法人代表", "实际控制人", "成立时间",
    "注册资本", "经营证照情况", "特殊证照情况", "经营范围", "经营地址", "主要股东", "股权比例",
    "公司章程审查", "借款人征信逾期情况", "借款人涉诉情况", "姓名", "身份证号", "年龄", "婚况",
    "联系方式", "从事本行业年限", "主要家庭成员", "家庭地址", "履历背景情况", "不良嗜好情况",
    "主要产品", "前五大客户稳定性", "员工人数", "经营模式", "行业分析", "财务制度说明",
    "财务情况分析", "主要财务科目", "主要结算情况", "资金需求测算及还款来源分析",
    "本次授信用途", "风险分析", "风险防控措施", "授信金额", "还款方式",
}


def _unique_cells(row):
    seen = set()
    result = []
    for cell in row.cells:
        key = id(cell._tc)
        if key not in seen:
            seen.add(key)
            result.append(cell)
    return result


def _set_font(run, font: str, size: float, color: str = INK, bold: bool = False) -> None:
    run.font.name = font
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = RGBColor.from_string(color)
    rpr = run._element.get_or_add_rPr()
    fonts = rpr.rFonts
    if fonts is None:
        fonts = OxmlElement("w:rFonts")
        rpr.insert(0, fonts)
    for attr in ("ascii", "hAnsi", "eastAsia", "cs"):
        fonts.set(qn(f"w:{attr}"), font)


def _style_paragraph(paragraph, *, size=9.0, color=INK, bold=False, align=None,
                     before=0, after=0, line=1.12, font="Songti SC") -> None:
    if align is not None:
        paragraph.alignment = align
    fmt = paragraph.paragraph_format
    fmt.space_before = Pt(before)
    fmt.space_after = Pt(after)
    fmt.line_spacing = line
    fmt.keep_with_next = False
    fmt.keep_together = False
    for run in paragraph.runs:
        _set_font(run, font, size, color, bold)


def _shade(cell, fill: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    node = tc_pr.find(qn("w:shd"))
    if node is None:
        node = OxmlElement("w:shd")
        tc_pr.append(node)
    node.set(qn("w:val"), "clear")
    node.set(qn("w:fill"), fill)


def _cell_margins(cell, top=55, start=80, bottom=55, end=80) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    tc_mar = tc_pr.first_child_found_in("w:tcMar")
    if tc_mar is None:
        tc_mar = OxmlElement("w:tcMar")
        tc_pr.append(tc_mar)
    for name, value in (("top", top), ("start", start), ("bottom", bottom), ("end", end)):
        node = tc_mar.find(qn(f"w:{name}"))
        if node is None:
            node = OxmlElement(f"w:{name}")
            tc_mar.append(node)
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")


def _cell_borders(cell, color=LIGHT_LINE, size="3") -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    borders = tc_pr.find(qn("w:tcBorders"))
    if borders is None:
        borders = OxmlElement("w:tcBorders")
        tc_pr.append(borders)
    for edge in ("top", "left", "bottom", "right"):
        node = borders.find(qn(f"w:{edge}"))
        if node is None:
            node = OxmlElement(f"w:{edge}")
            borders.append(node)
        node.set(qn("w:val"), "single")
        node.set(qn("w:sz"), size)
        node.set(qn("w:space"), "0")
        node.set(qn("w:color"), color)


def _table_borders(table, color=LIGHT_LINE, size="3") -> None:
    tbl_pr = table._tbl.tblPr
    borders = tbl_pr.find(qn("w:tblBorders"))
    if borders is None:
        borders = OxmlElement("w:tblBorders")
        tbl_pr.append(borders)
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        node = borders.find(qn(f"w:{edge}"))
        if node is None:
            node = OxmlElement(f"w:{edge}")
            borders.append(node)
        node.set(qn("w:val"), "single")
        node.set(qn("w:sz"), size)
        node.set(qn("w:space"), "0")
        node.set(qn("w:color"), color)


def _set_row_split(row, allow: bool) -> None:
    tr_pr = row._tr.get_or_add_trPr()
    cant_split = tr_pr.find(qn("w:cantSplit"))
    if allow and cant_split is not None:
        tr_pr.remove(cant_split)
    elif not allow and cant_split is None:
        tr_pr.append(OxmlElement("w:cantSplit"))


def _remove_exact_height(row) -> None:
    tr_pr = row._tr.get_or_add_trPr()
    for height in list(tr_pr.findall(qn("w:trHeight"))):
        tr_pr.remove(height)


def _set_exact_height(row, twips: int) -> None:
    _remove_exact_height(row)
    height = OxmlElement("w:trHeight")
    height.set(qn("w:val"), str(twips))
    height.set(qn("w:hRule"), "exact")
    row._tr.get_or_add_trPr().append(height)


def _row_kind(text: str) -> str:
    compact = text.strip()
    if MAJOR.match(compact):
        return "major"
    if MINOR.match(compact):
        return "minor"
    if compact in {"资产负债表", "损益表"}:
        return "title"
    if compact.startswith("注：") or compact == "详见担保能力分析表格":
        return "note"
    if PHOTO_LABEL.match(compact):
        return "photo_label"
    return "normal"


def _style_table(table) -> None:
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = True
    _table_borders(table)
    financial_table = len(table.columns) >= 6 and any(
        any(key in cell.text for key in ("上期金额", "本期金额", "总资产", "总负债"))
        for row in table.rows for cell in _unique_cells(row)
    )

    for row in table.rows:
        _remove_exact_height(row)
        cells = _unique_cells(row)
        row_text = "".join(cell.text.strip() for cell in cells)
        kind = _row_kind(row_text)
        is_blank = not row_text
        if financial_table and is_blank:
            _set_exact_height(row, 28)
        _set_row_split(row, allow=kind == "normal" and not PHOTO_LABEL.match(row_text))

        for cell in cells:
            text = cell.text.strip()
            compact_financial = financial_table and kind == "normal"
            _cell_margins(
                cell,
                top=18 if compact_financial else (55 if kind == "major" else 40),
                start=45 if compact_financial else 80,
                bottom=18 if compact_financial else (55 if kind == "major" else 40),
                end=45 if compact_financial else 80,
            )
            _cell_borders(cell, LINE if kind == "major" else LIGHT_LINE,
                          "5" if kind == "major" else "3")
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER

            if kind == "major":
                _shade(cell, NAVY)
            elif kind == "minor":
                _shade(cell, PALE_BLUE)
            elif kind == "title":
                _shade(cell, "DCE8F2")
            elif kind in {"note", "photo_label"}:
                _shade(cell, PALEST_BLUE)
            elif text in LABELS or (len(cells) >= 3 and len(text) <= 12 and not re.search(r"\d", text)):
                _shade(cell, PALE_BLUE)
            else:
                _shade(cell, WHITE)

            for paragraph in cell.paragraphs:
                if kind == "major":
                    _style_paragraph(paragraph, size=11.2, color=WHITE, bold=True,
                                     align=WD_ALIGN_PARAGRAPH.LEFT, line=1.0,
                                     font="Hiragino Sans GB")
                elif kind == "minor":
                    _style_paragraph(paragraph, size=10.1, color=NAVY, bold=True,
                                     align=WD_ALIGN_PARAGRAPH.LEFT, line=1.02,
                                     font="Hiragino Sans GB")
                elif kind == "title":
                    _style_paragraph(paragraph, size=10.2, color=NAVY, bold=True,
                                     align=WD_ALIGN_PARAGRAPH.CENTER, line=1.0,
                                     font="Hiragino Sans GB")
                elif kind == "note":
                    _style_paragraph(paragraph, size=8.3, color=MUTED,
                                     align=WD_ALIGN_PARAGRAPH.LEFT, line=1.05)
                elif kind == "photo_label":
                    _style_paragraph(paragraph, size=9.5, color=NAVY, bold=True,
                                     align=WD_ALIGN_PARAGRAPH.LEFT, line=1.0,
                                     font="Hiragino Sans GB")
                elif text in LABELS:
                    _style_paragraph(paragraph, size=8.6, color=NAVY, bold=True,
                                     align=WD_ALIGN_PARAGRAPH.CENTER, line=1.02,
                                     font="Hiragino Sans GB")
                else:
                    align = WD_ALIGN_PARAGRAPH.CENTER if text and len(text) <= 16 else WD_ALIGN_PARAGRAPH.LEFT
                    _style_paragraph(paragraph, size=7.2 if compact_financial else 8.8,
                                     color=INK, align=align,
                                     line=1.0 if compact_financial else 1.1)

            if cell.tables:
                for paragraph in cell.paragraphs:
                    if not paragraph.text.strip():
                        paragraph.paragraph_format.space_before = Pt(0)
                        paragraph.paragraph_format.space_after = Pt(0)
                        paragraph.paragraph_format.line_spacing_rule = WD_LINE_SPACING.EXACTLY
                        paragraph.paragraph_format.line_spacing = Pt(1)
                for nested in cell.tables:
                    _style_table(nested)


def _compact_blank_paragraph(paragraph, height=1) -> None:
    fmt = paragraph.paragraph_format
    fmt.space_before = Pt(0)
    fmt.space_after = Pt(0)
    fmt.line_spacing_rule = WD_LINE_SPACING.EXACTLY
    fmt.line_spacing = Pt(height)


def apply_report_layout(doc, template_code: str) -> str:
    """Apply the approved readable layout without changing business values."""
    section = doc.sections[0]
    section.top_margin = Cm(1.7)
    section.bottom_margin = Cm(1.6)
    section.left_margin = Cm(1.7)
    section.right_margin = Cm(1.7)
    section.header_distance = Cm(0.7)
    section.footer_distance = Cm(0.7)

    normal = doc.styles["Normal"]
    normal.font.name = "Songti SC"
    normal.font.size = Pt(10.5)
    normal.font.color.rgb = RGBColor.from_string(INK)
    normal._element.rPr.rFonts.set(qn("w:eastAsia"), "Songti SC")

    paragraphs = doc.paragraphs
    title_index = next((i for i, p in enumerate(paragraphs) if "贷款调查报告" in p.text), None)
    toc_index = next((i for i, p in enumerate(paragraphs) if "目录" in p.text), None)
    statement_index = next((i for i, p in enumerate(paragraphs) if p.text.strip().startswith("郑重声明")), None)
    signature_index = next((i for i, p in enumerate(paragraphs) if p.text.strip().startswith("声明人")), None)

    if title_index is not None:
        _style_paragraph(paragraphs[title_index], size=24, color=NAVY, bold=True,
                         align=WD_ALIGN_PARAGRAPH.CENTER, before=10, after=8,
                         line=1.05, font="Hiragino Sans GB")
        if title_index + 1 < len(paragraphs):
            _style_paragraph(paragraphs[title_index + 1], size=13, color=BLUE, bold=True,
                             align=WD_ALIGN_PARAGRAPH.CENTER, after=10,
                             font="Hiragino Sans GB")
        if title_index + 2 < len(paragraphs):
            _style_paragraph(paragraphs[title_index + 2], size=9.5, color=MUTED,
                             align=WD_ALIGN_PARAGRAPH.CENTER, after=16,
                             font="Hiragino Sans GB")

    if toc_index is not None:
        for index in range((title_index or 0) + 4, toc_index):
            paragraph = paragraphs[index]
            if not paragraph.text.strip():
                _compact_blank_paragraph(paragraph, 2)
                continue
            paragraph.paragraph_format.left_indent = Cm(3.3)
            paragraph.paragraph_format.right_indent = Cm(2.4)
            _style_paragraph(paragraph, size=10.8, color=INK, before=1, after=4, line=1.18)
        _style_paragraph(paragraphs[toc_index], size=20, color=NAVY, bold=True,
                         align=WD_ALIGN_PARAGRAPH.LEFT, after=14,
                         font="Hiragino Sans GB")
        for index in range(toc_index + 1, statement_index or len(paragraphs)):
            paragraph = paragraphs[index]
            text = paragraph.text.strip()
            if not text:
                _compact_blank_paragraph(paragraph, 1)
            elif MAJOR.match(text):
                _style_paragraph(paragraph, size=11, color=INK,
                                 align=WD_ALIGN_PARAGRAPH.LEFT, after=5,
                                 line=1.05, font="Hiragino Sans GB")
                paragraph.paragraph_format.left_indent = Cm(1.0)

    if statement_index is not None:
        _style_paragraph(paragraphs[statement_index], size=9.4, color=MUTED,
                         align=WD_ALIGN_PARAGRAPH.JUSTIFY, before=10, after=6, line=1.22)
        paragraphs[statement_index].paragraph_format.left_indent = Cm(1.0)
        paragraphs[statement_index].paragraph_format.right_indent = Cm(1.0)
    if signature_index is not None:
        _style_paragraph(paragraphs[signature_index], size=10, color=INK, bold=True,
                         align=WD_ALIGN_PARAGRAPH.RIGHT, before=5, after=0)
        paragraphs[signature_index].paragraph_format.right_indent = Cm(1.0)
        for paragraph in paragraphs[signature_index + 1:]:
            if not paragraph.text.strip():
                _compact_blank_paragraph(paragraph, 1)

    unit_paragraph = next((p for p in paragraphs if p.text.strip() == "单位：万元"), None)
    if unit_paragraph is not None:
        unit_paragraph.paragraph_format.page_break_before = True
        _style_paragraph(unit_paragraph, size=8.5, color=MUTED,
                         align=WD_ALIGN_PARAGRAPH.RIGHT, after=3,
                         font="Hiragino Sans GB")
    elif doc.tables:
        first = _unique_cells(doc.tables[0].rows[0])[0]
        first.paragraphs[0].paragraph_format.page_break_before = True

    if doc.tables:
        for table in doc.tables:
            _style_table(table)

    # Empty photo rows are deliberate paste areas, so label them visually.
    report_rows = [row for table in doc.tables for row in table.rows]
    for row, next_row in zip(report_rows, report_rows[1:]):
        label = "".join(cell.text.strip() for cell in _unique_cells(row))
        if not PHOTO_LABEL.match(label):
            continue
        next_cells = _unique_cells(next_row)
        if len(next_cells) == 1 and not next_cells[0].text.strip():
            paragraph = next_cells[0].paragraphs[0]
            paragraph.text = "现场照片粘贴区"
            _style_paragraph(paragraph, size=9, color="9AA8B5",
                             align=WD_ALIGN_PARAGRAPH.CENTER, line=1.0,
                             font="Hiragino Sans GB")
            _shade(next_cells[0], "FBFCFD")

    for section in doc.sections:
        for paragraph in section.footer.paragraphs:
            paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
            for run in paragraph.runs:
                _set_font(run, "Hiragino Sans GB", 8, MUTED)

    doc.core_properties.subject = f"Word版式：{PROFILE}"
    doc.core_properties.keywords = f"尽调报告, {template_code}, {PROFILE}"
    return PROFILE
