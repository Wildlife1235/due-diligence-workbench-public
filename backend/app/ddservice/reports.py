"""Local reproduction of the legacy yfill_word report-generation contract."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import json
from pathlib import Path
import re
from typing import Any

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_COLOR_INDEX
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor


CATALOG_PATH = Path(__file__).with_name("report_template_catalog.json")
DOCUMENT_FONT = "Hiragino Sans GB"


@dataclass(frozen=True)
class ReportTemplate:
    code: str
    amount_range_wan: str
    title: str
    default_filename: str
    field_paths: tuple[str, ...]
    sections: tuple[str, ...]


_TITLES = {
    "template2": "普惠小微流动资金类贷款调查报告（一）",
    "puhui": "普惠小微流动资金类贷款调查报告（二）",
    "template3": "普惠小微流动资金类贷款调查报告（三）",
}

_FILENAMES = {
    "template2": "普惠小微流动资金类贷款调查报告表_0_50.docx",
    "puhui": "普惠小微流动资金类贷款调查报告表.docx",
    "template3": "普惠小微流动资金类贷款调查报告表_200_1000.docx",
}


def load_report_templates(path: Path = CATALOG_PATH) -> dict[str, ReportTemplate]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    result: dict[str, ReportTemplate] = {}
    for item in payload["templates"]:
        code = item["code"]
        result[code] = ReportTemplate(
            code=code,
            amount_range_wan=item["amount_range_wan"],
            title=_TITLES[code],
            default_filename=_FILENAMES[code],
            field_paths=tuple(item["field_paths"]),
            sections=tuple(item["sections"]),
        )
    return result


TEMPLATES = load_report_templates()


def normalize_legacy_payload(payload: Any) -> tuple[dict[str, Any], str | None, str]:
    """Accept both legacy shapes: a flat object or {model_json: object/string}."""
    if not isinstance(payload, dict) or not payload:
        raise ValueError("request_body_must_be_non_empty_object")

    raw_model = payload.get("model_json", payload)
    if isinstance(raw_model, str):
        try:
            raw_model = json.loads(raw_model)
        except json.JSONDecodeError as exc:
            raise ValueError("model_json_invalid_json") from exc
    if not isinstance(raw_model, dict) or not raw_model:
        raise ValueError("model_json_must_be_non_empty_object")

    output_filename = payload.get("output_filename")
    if output_filename is None and raw_model is payload:
        output_filename = raw_model.get("output_filename")
    mode = payload.get("mode", payload.get("is_embedded"))
    if mode is None and raw_model is payload:
        mode = raw_model.get("mode", raw_model.get("is_embedded", "tool"))
    mode = str(mode or "tool").lower()
    if mode not in {"tool", "embedded"}:
        raise ValueError("mode_must_be_tool_or_embedded")
    return raw_model, output_filename, mode


def safe_docx_filename(value: str | None, default: str) -> str:
    filename = Path(str(value or default)).name
    filename = "".join(c for c in filename if c.isprintable())
    filename = re.sub(r'[<>:"/\\|?*\s]+', "_", filename).strip(" ._")
    if not filename:
        filename = Path(default).stem
    if not filename.lower().endswith(".docx"):
        filename += ".docx"
    return filename


def _parts(path: str) -> list[str]:
    return [part.replace("~1", "/").replace("~0", "~") for part in path.split("/") if part]


def _lookup(container: Any, parts: list[str]) -> Any:
    current = container
    for part in parts:
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return ""
    return current


def value_at(model: dict[str, Any], path: str) -> Any:
    parts = _parts(path)
    structured = model.get("structured_dict")
    if isinstance(structured, dict):
        value = _lookup(structured, parts)
        if value != "":
            return value
    return _lookup(model, parts)


def _display(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, list):
        return "\n".join(text for item in value if (text := _display(item)))
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, indent=2)
    return str(value)


def extract_report_fields(model: dict[str, Any], template: ReportTemplate) -> dict[str, Any]:
    return {path: value_at(model, path) for path in template.field_paths}


def _set_cell_shading(cell, fill: str) -> None:
    properties = cell._tc.get_or_add_tcPr()
    shading = properties.find(qn("w:shd"))
    if shading is None:
        shading = OxmlElement("w:shd")
        properties.append(shading)
    shading.set(qn("w:fill"), fill)


def _is_highlighted(path: str, highlighted: set[str]) -> bool:
    if not highlighted:
        return False
    parts = _parts(path)
    label = parts[-1] if parts else path
    return path in highlighted or label in highlighted or "/".join(parts) in highlighted


def _configure_document(doc: Document) -> None:
    section = doc.sections[0]
    section.top_margin = Cm(2.2)
    section.bottom_margin = Cm(2.2)
    section.left_margin = Cm(2.2)
    section.right_margin = Cm(2.2)
    for style_name in ("Normal", "Title", "Heading 1", "Heading 2", "Footer"):
        style = doc.styles[style_name]
        style.font.name = DOCUMENT_FONT
        style._element.rPr.rFonts.set(qn("w:eastAsia"), DOCUMENT_FONT)
        style.font.color.rgb = RGBColor(0, 0, 0)
    doc.styles["Normal"].font.size = Pt(10.5)
    doc.styles["Title"].font.size = Pt(18)
    doc.styles["Heading 1"].font.size = Pt(14)
    doc.styles["Heading 1"].font.bold = True

    # python-docx's built-in Title style carries a theme border in some
    # renderers.  Keep the semantic Title style while removing that decoration.
    title_ppr = doc.styles["Title"]._element.get_or_add_pPr()
    title_border = title_ppr.find(qn("w:pBdr"))
    if title_border is not None:
        title_ppr.remove(title_border)


def render_report(template_code: str, model: dict[str, Any]) -> bytes:
    """Render an inspectable local DOCX using the legacy field catalog."""
    try:
        template = TEMPLATES[template_code]
    except KeyError as exc:
        raise ValueError("unknown_template_code") from exc

    values = extract_report_fields(model, template)
    structured = model.get("structured_dict", {})
    highlighted_raw = structured.get("all_high_keys", []) if isinstance(structured, dict) else []
    if not highlighted_raw:
        highlighted_raw = model.get("all_high_keys", [])
    highlighted = {str(item) for item in highlighted_raw} if isinstance(highlighted_raw, list) else set()

    doc = Document()
    _configure_document(doc)
    title = doc.add_paragraph(style="Title")
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = title.add_run(template.title)
    run.font.name = DOCUMENT_FONT
    run._element.rPr.rFonts.set(qn("w:eastAsia"), DOCUMENT_FONT)
    run.bold = True
    run.font.size = Pt(18)
    subtitle = doc.add_paragraph(f"授信金额范围：{template.amount_range_wan}万元")
    subtitle.alignment = WD_ALIGN_PARAGRAPH.CENTER
    notice = doc.add_paragraph()
    notice.alignment = WD_ALIGN_PARAGRAPH.CENTER
    notice_run = notice.add_run("结构验证样例：尚未复现内网模板与填充算法，不得作为正式报告")
    notice_run.bold = True
    notice_run.font.color.rgb = RGBColor(192, 0, 0)

    for section_name in template.sections:
        section_paths = [path for path in template.field_paths if _parts(path)[:1] == [section_name]]
        if not section_paths:
            continue
        heading = doc.add_heading(section_name, level=1)
        heading.paragraph_format.keep_with_next = True
        table = doc.add_table(rows=1, cols=2)
        table.style = "Table Grid"
        table.autofit = False
        header = table.rows[0]
        header.cells[0].text = "字段"
        header.cells[1].text = "内容"
        for cell in header.cells:
            _set_cell_shading(cell, "D9EAF7")
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            for paragraph in cell.paragraphs:
                for header_run in paragraph.runs:
                    header_run.bold = True
        header_properties = header._tr.get_or_add_trPr()
        header_properties.append(OxmlElement("w:tblHeader"))
        for index, path in enumerate(section_paths):
            parts = _parts(path)
            label = " / ".join(parts[1:]) or section_name
            row = table.add_row()
            row.cells[0].text = label
            row.cells[1].text = _display(values[path])
            row.cells[0].width = Cm(6.2)
            row.cells[1].width = Cm(10.4)
            for cell in row.cells:
                cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            if index % 2:
                for cell in row.cells:
                    _set_cell_shading(cell, "F7FAFC")
            if _is_highlighted(path, highlighted):
                _set_cell_shading(row.cells[1], "FFF2CC")
                for paragraph in row.cells[1].paragraphs:
                    for value_run in paragraph.runs:
                        value_run.font.highlight_color = WD_COLOR_INDEX.YELLOW

    output = BytesIO()
    doc.save(output)
    return output.getvalue()


def generate_legacy_report(template_code: str, payload: Any) -> tuple[bytes, str, str]:
    model, output_filename, mode = normalize_legacy_payload(payload)
    if mode == "embedded":
        raise ValueError("embedded_ftp_not_configured_for_local_profile")
    template = TEMPLATES.get(template_code)
    if template is None:
        raise ValueError("unknown_template_code")
    filename = safe_docx_filename(output_filename, template.default_filename)
    from .template_report import render_template
    structured = model.get("structured_dict", model)
    if not isinstance(structured, dict):
        raise ValueError("structured_dict_must_be_object")
    content, _checks = render_template(template_code, structured)
    return content, filename, mode
