"""Recover ruled native tables from PDFs using PyMuPDF + pdfplumber (with pypdf fallback)."""
import importlib.util
import re
from collections import defaultdict
from pathlib import Path

from .contracts import CapabilityError

_STRUCTURED_TABLE_HINTS = (
    '账户明细', '交易明细', '银行流水', '历史交易流水',
    '借方发生额', '贷方发生额', '账户余额', '本次余额',
    '资产负债表', '利润表', '损益表', '现金流量表', '科目余额表',
    '工资表', '应发工资', '实发工资',
    '购买方信息', '销售方信息', '增值税专用发票', '增值税普通发票', '电子发票',
    '增值税及附加税费申报表', '纳税申报表', '税收完税证明',
)


def pymupdf_available() -> bool:
    return importlib.util.find_spec("pymupdf") is not None


def pdfplumber_available() -> bool:
    return importlib.util.find_spec("pdfplumber") is not None


def _clean_cell(value) -> str:
    if value is None:
        return ""
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in str(value).splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return ""
    out = lines[0]
    for nxt in lines[1:]:
        # Preserve a space between date and time (e.g. "2024-11-29" + "16:55:26" or "20241212" + "15:04:00")
        if re.search(r"(?:20\d{2}[-./]\d{1,2}[-./]\d{1,2}|20\d{6})$", out) and re.match(r"^\d{2}:\d{2}", nxt):
            out = out + " " + nxt
        # Join wrapped CJK text, wrapped numbers/amounts, or wrapped account numbers without inserting spaces
        elif (
            re.search(r"[\u4e00-\u9fff0-9.,，、（(]$", out)
            and re.match(r"^[\u4e00-\u9fff0-9.,，、）)]", nxt)
        ):
            out = out + nxt
        # Join wrapped alphanumeric codes (e.g. "CN0003" + "60AP045" or "360501" + "810157")
        elif re.search(r"[A-Za-z0-9]$", out) and re.match(r"^[A-Za-z0-9]", nxt) and " " not in out and " " not in nxt:
            out = out + nxt
        else:
            out = out + " " + nxt
    return out.replace("|", "｜")


def _needs_table_recovery(text: str) -> bool:
    compact = re.sub(r"\s+", "", text)
    if len(compact) < 20:
        return False
    return any(hint in compact for hint in _STRUCTURED_TABLE_HINTS)


def _render_pdfplumber_page(pl_page) -> str | None:
    """Extract ruled tables on one pdfplumber page while preserving above/below metadata."""
    found = pl_page.find_tables(table_settings={"vertical_strategy": "lines", "horizontal_strategy": "lines"})
    if not found:
        return None
    valid_tables = []
    for tbl in found:
        rows = tbl.extract()
        if not rows or len(rows) < 2:
            continue
        max_cols = max((len(r) for r in rows if r), default=0)
        if max_cols < 3:
            continue
        cleaned_rows = []
        for r in rows:
            cells = [_clean_cell(c) for c in r]
            if any(cells):
                cleaned_rows.append(" | ".join(cells))
        if len(cleaned_rows) >= 2:
            valid_tables.append((tbl.bbox, cleaned_rows))
    if not valid_tables:
        return None

    valid_tables.sort(key=lambda item: item[0][1])
    parts: list[str] = []
    cursor_y = 0.0
    width, height = float(pl_page.width), float(pl_page.height)
    for bbox, rows in valid_tables:
        top = max(0.0, min(height, float(bbox[1])))
        bottom = max(0.0, min(height, float(bbox[3])))
        if top > cursor_y + 2.0:
            try:
                above = (pl_page.crop((0.0, cursor_y, width, top)).extract_text() or "").strip()
                if above:
                    parts.append(above)
            except Exception:
                pass
        parts.extend(rows)
        cursor_y = max(cursor_y, bottom)
    if height > cursor_y + 2.0:
        try:
            below = (pl_page.crop((0.0, cursor_y, width, height)).extract_text() or "").strip()
            if below:
                parts.append(below)
        except Exception:
            pass
    rendered = "\n".join(parts).strip()
    return rendered if len(re.sub(r"\s+", "", rendered)) >= 20 else None


def extract_native_pdf_pages(path: Path, *, engine: str, max_pages: int = 0) -> tuple[list[str], list[bool]]:
    """Fast native PDF extraction using PyMuPDF + selective pdfplumber ruled table recovery.

    Returns (page_texts, table_recovered_flags).
    """
    import pymupdf

    doc = pymupdf.open(str(path))
    try:
        if doc.needs_pass:
            raise CapabilityError("encrypted_pdf_requires_review")
        page_count = len(doc)
        if max_pages and page_count > max_pages:
            raise CapabilityError("page_limit_exceeded")
        if engine in {"mineru", "ocr"}:
            return [""] * page_count, [False] * page_count
        texts: list[str] = []
        table_flags: list[bool] = [False] * page_count
        table_candidates: list[int] = []
        for idx, page in enumerate(doc):
            try:
                text = page.get_text("text", sort=(page.rotation == 0)) or ""
            except Exception:
                text = ""
            texts.append(text)
            if text and _needs_table_recovery(text):
                table_candidates.append(idx)
    finally:
        doc.close()

    if table_candidates and pdfplumber_available():
        import pdfplumber

        try:
            with pdfplumber.open(str(path)) as pl_doc:
                # Guard against malformed PDFs where page counts differ
                pl_count = len(pl_doc.pages)
                for idx in table_candidates:
                    if idx >= pl_count:
                        continue
                    try:
                        recovered = _render_pdfplumber_page(pl_doc.pages[idx])
                    except Exception:
                        recovered = None
                    if recovered:
                        texts[idx] = recovered
                        table_flags[idx] = True
        except Exception:
            # Keep clean PyMuPDF text if pdfplumber fails on a quirky PDF.
            pass

    return texts, table_flags


def subset_pdf_pymupdf(path: Path, pages: list[int]) -> bytes:
    """Create a 1-indexed page subset PDF quickly via PyMuPDF."""
    import pymupdf

    src = pymupdf.open(str(path))
    dst = pymupdf.open()
    try:
        for page_num in pages:
            dst.insert_pdf(src, from_page=page_num - 1, to_page=page_num - 1)
        return dst.tobytes()
    finally:
        dst.close()
        src.close()


def render_pdf_page_pymupdf(path: Path, page_number: int, output: Path, dpi: int = 160) -> None:
    """Render a 1-indexed PDF page to PNG via PyMuPDF without spawning a subprocess."""
    import pymupdf

    doc = pymupdf.open(str(path))
    try:
        page = doc[int(page_number) - 1]
        from .pdf_geometry import effective_dpi
        actual_dpi = effective_dpi(page.rect.width, page.rect.height, dpi)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(actual_dpi / 72, actual_dpi / 72))
        pix.save(str(output))
    finally:
        doc.close()


def bank_table_text(page, original):
    compact = re.sub(r'\s+', '', original)
    if not any(title in compact for title in ('账户明细', '交易明细', '银行流水')):
        return original
    cells, texts = [], []
    unsupported = False

    def point(x, y, matrix):
        return x * matrix[0] + matrix[4], y * matrix[3] + matrix[5]

    def operand(op, args, cm, tm):
        nonlocal unsupported
        if op != b're':
            return
        if cm[1] or cm[2] or cm[0] <= 0 or cm[3] <= 0:
            unsupported = True
            return
        x, y, w, h = map(float, args)
        x, y = point(x, y, cm)
        w, h = w * cm[0], h * cm[3]
        if w > 8 and h > 6:
            cells.append((round(x, 2), round(y, 2), round(w, 2), round(h, 2)))

    def text(value, cm, tm, font, size):
        nonlocal unsupported
        if not value.strip():
            return
        if cm[1] or cm[2] or tm[1] or tm[2]:
            unsupported = True
            return
        x, y = point(tm[4], tm[5], cm)
        texts.append((x, y, value.strip()))

    page.extract_text(visitor_text=text, visitor_operand_before=operand)
    if unsupported or not cells:
        return original
    groups = defaultdict(list)
    for cell in sorted(set(cells)):
        groups[(cell[1], cell[3])].append(cell)
    rows = sorted((sorted(row) for row in groups.values() if len(row) >= 5), key=lambda r: -r[0][1])
    if not rows:
        return original
    header = rows[0]
    # Every data row must have the same non-overlapping columns as its header.
    shape = [(c[0], c[2]) for c in header]
    if any([(c[0], c[2]) for c in row] != shape for row in rows):
        return original
    if any(a[0] + a[2] > b[0] + .05 for a, b in zip(header, header[1:])):
        return original
    seen, rendered = set(), []
    for row in rows:
        values = []
        for x, y, w, h in row:
            selected = [(i, t) for i, t in enumerate(texts) if x-.1 <= t[0] < x+w-.1 and y <= t[1] < y+h]
            selected.sort(key=lambda t: (-t[1][1], t[1][0]))
            if any(i in seen for i, _ in selected):
                return original
            seen.update(i for i, _ in selected)
            values.append(''.join(t[2] for _, t in selected).replace('|', '｜'))
        rendered.append(' | '.join(values))
    head = re.sub(r'\s+', '', rendered[0])
    if not all(k in head for k in ('账号', '余额')) or not any(k in head for k in ('借方发生额', '支出金额')):
        return original
    above, below = [], []
    for i, (x, y, value) in enumerate(texts):
        if i in seen:
            continue
        if y >= header[0][1] + header[0][3]:
            above.append(value)
        elif y < rows[-1][0][1]:
            below.append(value)
        else:
            return original  # Unassigned table content is not safe to drop.
    return '\n'.join([*above, *rendered, *below])
