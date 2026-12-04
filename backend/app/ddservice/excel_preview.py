"""Offline, read-only Excel preview. Originals remain byte-for-byte unchanged."""
from html import escape
from io import BytesIO
from pathlib import Path

ASSETS = Path(__file__).with_name('assets') / 'excel-preview'
PUBLIC_ASSETS = {'excel.umd.js', 'excel.css', 'preview.js', 'preview.css'}
PREVIEW_HEADERS = {
    'Cache-Control': 'private, no-store', 'Referrer-Policy': 'no-referrer',
    'X-Content-Type-Options': 'nosniff',
    'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self' blob:; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
}


def preview_html(filename):
    return (ASSETS / 'index.html').read_text().replace('__FILENAME__', escape(filename))


def workbook_bytes(path):
    """Convert legacy XLS cached values/styles using existing offline dependencies.

    This display copy deliberately does not execute formulas, macros or links.
    Embedded charts/objects in legacy XLS are not reproduced; download retains them.
    """
    if path.suffix.lower() == '.xlsx':
        return path.read_bytes()
    import xlrd
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    source = xlrd.open_workbook(path, formatting_info=True)
    try:
        if sum(s.nrows * s.ncols for s in source.sheets()) > 250_000:
            raise ValueError('legacy_workbook_too_large_for_preview')
        target = Workbook()
        target.remove(target.active)

        def color(index):
            rgb = source.colour_map.get(index)
            return 'FF' + ''.join(f'{v:02X}' for v in rgb) if rgb else None

        line_styles = [None, 'thin', 'medium', 'dashed', 'dotted', 'thick', 'double',
                       'hair', 'mediumDashed', 'dashDot', 'mediumDashDot', 'dashDotDot',
                       'mediumDashDotDot', 'slantDashDot']
        patterns = [None, 'solid', 'mediumGray', 'darkGray', 'lightGray', 'darkHorizontal',
                    'darkVertical', 'darkDown', 'darkUp', 'darkGrid', 'darkTrellis',
                    'lightHorizontal', 'lightVertical', 'lightDown', 'lightUp',
                    'lightGrid', 'lightTrellis', 'gray125', 'gray0625']
        styles = []
        for xf in source.xf_list:
            f = source.font_list[xf.font_index]
            font = Font(name=f.name, sz=f.height / 20, bold=bool(f.bold), italic=bool(f.italic),
                        strike=bool(f.struck_out), color=color(f.colour_index),
                        underline={1:'single', 2:'double', 33:'singleAccounting', 34:'doubleAccounting'}.get(f.underline_type))
            a = xf.alignment
            alignment = Alignment(horizontal={0:'general', 1:'left', 2:'center', 3:'right',
                4:'fill', 5:'justify', 6:'centerContinuous', 7:'distributed'}.get(a.hor_align, 'general'),
                vertical={0:'top', 1:'center', 2:'bottom', 3:'justify', 4:'distributed'}.get(a.vert_align, 'bottom'),
                wrap_text=bool(a.text_wrapped), shrink_to_fit=bool(a.shrink_to_fit),
                indent=a.indent_level, textRotation=a.rotation if a.rotation <= 180 or a.rotation == 255 else 0)
            b = xf.border
            def side(edge):
                index = getattr(b, edge + '_line_style')
                return Side(style=line_styles[index] if index < len(line_styles) else None,
                            color=color(getattr(b, edge + '_colour_index')))
            border = Border(left=side('left'), right=side('right'), top=side('top'), bottom=side('bottom'))
            bg = xf.background
            fill = PatternFill(patternType=patterns[bg.fill_pattern] if bg.fill_pattern < len(patterns) else None,
                               fgColor=color(bg.pattern_colour_index) or '00000000',
                               bgColor=color(bg.background_colour_index) or '00000000')
            fmt = source.format_map.get(xf.format_key)
            styles.append((font, alignment, border, fill, fmt.format_str if fmt else 'General'))

        for sheet in source.sheets():
            out = target.create_sheet(sheet.name)
            out.sheet_state = {0:'visible', 1:'hidden', 2:'veryHidden'}.get(sheet.visibility, 'visible')
            out.sheet_format.defaultRowHeight = (sheet.default_row_height or 300) / 20
            out.sheet_format.defaultColWidth = (sheet.standardwidth or 8 * 256) / 256
            for col, info in sheet.colinfo_map.items():
                dim = out.column_dimensions[get_column_letter(col + 1)]
                dim.width = info.width / 256
                dim.hidden = bool(info.hidden)
            for ri, info in sheet.rowinfo_map.items():
                dim = out.row_dimensions[ri + 1]
                dim.height = info.height / 20
                dim.hidden = bool(info.hidden)
            for ri in range(sheet.nrows):
                for ci in range(sheet.ncols):
                    cell = sheet.cell(ri, ci)
                    if cell.ctype == xlrd.XL_CELL_EMPTY:
                        continue
                    dest = out.cell(ri + 1, ci + 1)
                    value = cell.value
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        value = xlrd.xldate_as_datetime(value, source.datemode)
                    elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                        value = bool(value)
                    elif cell.ctype == xlrd.XL_CELL_ERROR:
                        value = xlrd.error_text_from_code.get(value, '#VALUE!')
                    dest.value = value if cell.ctype != xlrd.XL_CELL_BLANK else None
                    if cell.ctype == xlrd.XL_CELL_TEXT:
                        dest.data_type = 's'  # Literal strings beginning with '=' stay strings.
                    dest.font, dest.alignment, dest.border, dest.fill, dest.number_format = styles[cell.xf_index]
            for r0, r1, c0, c1 in sheet.merged_cells:
                out.merge_cells(start_row=r0+1, end_row=r1, start_column=c0+1, end_column=c1)
            if sheet.panes_are_frozen and (sheet.horz_split_pos or sheet.vert_split_pos):
                out.freeze_panes = out.cell(sheet.horz_split_pos+1, sheet.vert_split_pos+1)
        stream = BytesIO()
        target.save(stream)
        return stream.getvalue()
    finally:
        source.release_resources()
