"""Offline CPU ONNX OCR and table structure recovery via RapidOCR + RapidTable.

100% portable to intranet Linux servers (x86_64/arm64) with bundled ONNX weights
and zero external network calls once model files are present locally.
"""
from __future__ import annotations

import importlib.util
import io
import os
import re
import threading
from pathlib import Path
from typing import Any

from PIL import Image

_LOCK = threading.Lock()
_OCR_ENGINE: Any = None
_OCR_KEY: tuple[int] | None = None
_TABLE_ENGINE: Any = None
_TABLE_KEY: tuple[str, int] | None = None

TABLE_HINT_RE = re.compile(
    r"资产负债表|利润表|损益表|现金流量表|科目余额表|"
    r"工资表|薪酬表|应发工资|实发工资|"
    r"账户明细|交易明细|银行流水|历史交易流水|借方发生额|贷方发生额|交易日期|"
    r"股东名称|出资比例|认缴出资|"
    r"增值税.*申报表|纳税申报表|企业所得税.*申报表"
)


def rapidocr_available() -> bool:
    return importlib.util.find_spec("rapidocr_onnxruntime") is not None


def rapidtable_available() -> bool:
    return importlib.util.find_spec("rapid_table") is not None


def _get_ocr(threads: int = 4):
    global _OCR_ENGINE, _OCR_KEY
    key = (max(1, int(threads or 4)),)
    with _LOCK:
        if _OCR_ENGINE is not None and _OCR_KEY == key:
            return _OCR_ENGINE
        try:
            import cv2
            cv2.setNumThreads(1)
        except Exception:
            pass
        from rapidocr_onnxruntime import RapidOCR

        _OCR_ENGINE = RapidOCR(
            intra_op_num_threads=key[0],
            inter_op_num_threads=1,
            use_cls=False,
            rec_batch_num=8,
        )
        _OCR_KEY = key
        return _OCR_ENGINE


def _get_table(model_path: str = "", threads: int = 4):
    global _TABLE_ENGINE, _TABLE_KEY
    resolved = (model_path or os.environ.get("DD_RAPID_TABLE_MODEL_PATH", "")).strip()
    t_count = max(1, int(threads or 4))
    key = (resolved, t_count)
    with _LOCK:
        if _TABLE_ENGINE is not None and _TABLE_KEY == key:
            return _TABLE_ENGINE
        from rapid_table import RapidTable, RapidTableInput, ModelType

        cfg_kwargs: dict[str, Any] = {
            "model_type": ModelType.SLANETPLUS,
            "use_ocr": True,
            "engine_cfg": {
                "intra_op_num_threads": t_count,
                "inter_op_num_threads": 1,
            },
        }
        if resolved:
            p = Path(resolved)
            if p.exists():
                cfg_kwargs["model_dir_or_path"] = str(p)
        _TABLE_ENGINE = RapidTable(RapidTableInput(**cfg_kwargs))
        _TABLE_KEY = key
        return _TABLE_ENGINE


def _load_bgr_image(path: Path, max_side: int = 2000) -> tuple[Any, int, int, bool]:
    """Load an image as a BGR ndarray (avoiding PNG re-encode/decode roundtrips)."""
    import cv2
    import numpy as np

    # np.fromfile + imdecode handles non-ASCII paths cleanly on all platforms.
    raw = np.fromfile(str(path), dtype=np.uint8)
    bgr = cv2.imdecode(raw, cv2.IMREAD_COLOR) if raw.size else None
    if bgr is None:
        with Image.open(path) as img:
            rgb = np.asarray(img.convert("RGB"))
            bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    h, w = bgr.shape[:2]
    resized = False
    if max(w, h) > max_side:
        scale = max_side / max(w, h)
        w, h = max(1, round(w * scale)), max(1, round(h * scale))
        bgr = cv2.resize(bgr, (w, h), interpolation=cv2.INTER_AREA)
        resized = True
    return bgr, w, h, resized


def _prepare_image_bytes(path: Path, max_side: int = 2000) -> tuple[bytes, int, int]:
    """Load and optionally downscale oversized phone photos for faster CPU OCR."""
    with Image.open(path) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        if max(w, h) > max_side:
            scale = max_side / max(w, h)
            w, h = max(1, round(w * scale)), max(1, round(h * scale))
            rgb = rgb.resize((w, h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="PNG")
        return buf.getvalue(), w, h


def _raw_to_normalized_boxes(raw_items: list, width: int, height: int) -> list[dict[str, Any]]:
    """Convert RapidOCR quad boxes into bottom-left normalized dicts matching ocr_tables.py."""
    boxes = []
    for item in raw_items:
        if not item or len(item) < 3:
            continue
        quad, text, score = item[0], str(item[1] or "").strip(), float(item[2] or 0.0)
        if not text:
            continue
        xs = [float(pt[0]) for pt in quad]
        ys = [float(pt[1]) for pt in quad]
        x0, x1 = max(0.0, min(xs)), min(float(width), max(xs))
        y0, y1 = max(0.0, min(ys)), min(float(height), max(ys))
        boxes.append({
            "text": text,
            "x": x0 / width,
            "y": 1.0 - y1 / height,
            "w": max(0.0, (x1 - x0) / width),
            "h": max(0.0, (y1 - y0) / height),
            "confidence": score,
            "_quad": quad,
        })
    # Sort top-to-bottom, left-to-right (matching vision_ocr.swift reading order)
    boxes.sort(key=lambda b: (-round((b["y"] + b["h"] / 2) * 100), b["x"]))
    return boxes


def recognize_boxes(path: Path, *, threads: int = 4, max_side: int = 2000) -> tuple[list[dict[str, Any]], Any, tuple[int, int]]:
    """Run RapidOCR once directly on a BGR ndarray and return normalized boxes + image source + (w, h)."""
    bgr, width, height, resized = _load_bgr_image(path, max_side=max_side)
    # Keep RapidTable image source lossless without paying PNG encode cost unless needed.
    image_source: Any = bgr if resized else path
    engine = _get_ocr(threads=threads)
    raw_res, _elapse = engine(bgr)
    if not raw_res:
        return [], image_source, (width, height)
    return _raw_to_normalized_boxes(raw_res, width, height), image_source, (width, height)


def boxes_to_rapidtable_input(boxes: list[dict[str, Any]], width: int, height: int):
    """Convert either RapidOCR boxes or Apple Vision normalized boxes into RapidTable OCR input."""
    import numpy as np

    quads = []
    txts = []
    scores = []
    for b in boxes:
        text = str(b.get("text") or "").strip()
        if not text:
            continue
        if "_quad" in b:
            quads.append(b["_quad"])
        else:
            x0 = float(b["x"]) * width
            x1 = (float(b["x"]) + float(b["w"])) * width
            y1 = (1.0 - float(b["y"])) * height
            y0 = (1.0 - float(b["y"]) - float(b["h"])) * height
            quads.append([[x0, y0], [x1, y0], [x1, y1], [x0, y1]])
        txts.append(text)
        scores.append(float(b.get("confidence", 0.95)))
    if not quads:
        return None
    return (np.array(quads, dtype=np.float32), tuple(txts), tuple(scores))


def recover_table_text(
    image_source: Any,
    boxes: list[dict[str, Any]],
    *,
    width: int | None = None,
    height: int | None = None,
    model_path: str = "",
    threads: int = 4,
) -> str | None:
    """Recover pipe-delimited table text via RapidTable reusing precomputed OCR boxes.

    Preserves non-table header lines (company name, date, unit, account info)
    above the table and appends raw OCR lines below for full traceability.
    """
    if not rapidtable_available() or not boxes:
        return None
    raw_text = "\n".join(b["text"] for b in boxes)
    if not TABLE_HINT_RE.search(raw_text[:600]):
        return None

    import numpy as np

    if isinstance(image_source, np.ndarray):
        height, width = image_source.shape[:2]
        table_img: Any = image_source
    elif isinstance(image_source, Path):
        if width is None or height is None:
            with Image.open(image_source) as img:
                width, height = img.size
        table_img = str(image_source)
    else:
        table_img = image_source
        if width is None or height is None:
            with Image.open(io.BytesIO(image_source)) as img:
                width, height = img.size

    ocr_tuple = boxes_to_rapidtable_input(boxes, width, height)
    if ocr_tuple is None:
        return None

    engine = _get_table(model_path=model_path, threads=threads)
    out = engine(table_img, ocr_results=[ocr_tuple])
    if not out.pred_htmls or not out.pred_htmls[0]:
        return None
    html = out.pred_htmls[0]
    if "<tr" not in html.lower():
        return None

    from .parsers import table_text

    rendered_table = table_text(html).strip()
    table_lines = [ln for ln in rendered_table.splitlines() if "|" in ln]
    if len(table_lines) < 3:
        return None

    # Keep top metadata lines (title, company, date, unit, account info) that sit
    # above the detected table cells so downstream deterministic readers keep full context.
    header_lines: list[str] = []
    min_table_y = None
    if out.cell_bboxes and len(out.cell_bboxes[0]) > 0:
        try:
            ys = []
            for cell in out.cell_bboxes[0]:
                if len(cell) >= 4:
                    ys.extend([float(cell[1]), float(cell[3])])
            if ys:
                min_table_y = min(ys) / float(height)
        except Exception:
            min_table_y = None

    if min_table_y is not None:
        for b in boxes:
            top_y = 1.0 - float(b["y"]) - float(b["h"]) / 2.0
            if top_y < min_table_y + 0.015:
                header_lines.append(b["text"])
    else:
        header_lines = [b["text"] for b in boxes[:8]]

    # Deduplicate header lines that are already verbatim inside the first table row
    first_rows_compact = re.sub(r"\s+", "", "\n".join(table_lines[:2]))
    unique_headers = [
        h for h in header_lines
        if re.sub(r"\s+", "", h) and re.sub(r"\s+", "", h) not in first_rows_compact
    ]

    parts = []
    if unique_headers:
        parts.append("\n".join(unique_headers))
    parts.append(rendered_table)
    parts.append("原始整页OCR：\n" + raw_text)
    return "\n".join(parts)
