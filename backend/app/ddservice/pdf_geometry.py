"""Bound PDF raster size using the page's physical geometry."""
import math

MAX_RENDER_DIM_PX = 2600


def effective_dpi(width_pt, height_pt, target=160):
    longest = max(float(width_pt), float(height_pt))
    if not math.isfinite(longest) or longest <= 0:
        raise ValueError('invalid_pdf_page_size')
    if longest * target / 72 <= MAX_RENDER_DIM_PX:
        return target
    # Reserve one pixel for rasterizer rounding. Do not floor at 72 DPI:
    # extremely oversized pages would otherwise exceed the hard size bound.
    return min(target, (MAX_RENDER_DIM_PX - 1) * 72 / longest)


def page_dimensions(path, page_number):
    from pypdf import PdfReader
    page = PdfReader(str(path)).pages[int(page_number) - 1]
    unit = float(page.get('/UserUnit', 1))
    return float(page.cropbox.width) * unit, float(page.cropbox.height) * unit
