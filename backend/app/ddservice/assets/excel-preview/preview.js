'use strict';
function sourceUrl(mode) {
  const url = new URL(location.href);
  url.searchParams.set('mode', mode);
  return url.href;
}
document.getElementById('download').href = sourceUrl('download');
const status = document.getElementById('status');
function columnName(index) {
  let name = '';
  for (let n = index + 1; n > 0; n = Math.floor((n - 1) / 26)) name = String.fromCharCode(65 + (n - 1) % 26) + name;
  return name;
}
const viewer = jsPreviewExcel.init(document.getElementById('excel'), {
  xls: false,
  minColLength: 20,
  showContextmenu: false,
  beforeTransformData(workbook) {
    const sheets = [];
    workbook.eachSheet(sheet => {
      sheets.push({ name: sheet.name, rows: sheet.rowCount, columns: sheet.columnCount });
      // The component uses point-based Excel row heights as CSS pixels.
      // Keep source data unchanged and make the display rows readable.
      sheet.eachRow(row => { row.height = Math.max(24, (row.height || 18) * 96 / 72); });
      sheet.eachRow(row => row.eachCell(cell => {
        // ExcelJS retains empty border sides; the canvas viewer draws them as lines.
        if (cell.border) cell.border = Object.fromEntries(
          Object.entries(cell.border).filter(([edge, side]) => side && side.style)
        );
        if (typeof cell.value === 'number' && (!cell.alignment?.horizontal || cell.alignment.horizontal === 'general')) {
          cell.alignment = { ...cell.alignment, horizontal: 'right' };
        }
      }));
    });
    status.textContent = `${sheets.length} 个工作表 · ${sheets.reduce((n, s) => n + s.rows, 0)} 行（合计）`;
    return workbook;
  },
  transformData(sheets) {
    sheets.forEach(sheet => sheet.styles.forEach(style => {
      if (style.font) style.font.size = Math.max(10, style.font.size || 10);
    }));
    return sheets;
  },
  cellSelected({ cell, rowIndex, columnIndex }) {
    document.getElementById('address').textContent = columnName(columnIndex) + (rowIndex + 1);
    document.getElementById('value').textContent = cell?.text ?? '';
  }
});
viewer.preview(sourceUrl('workbook')).catch(() => {
  status.textContent = '预览失败';
  document.getElementById('error').hidden = false;
});
