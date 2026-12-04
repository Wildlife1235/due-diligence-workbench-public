"""Read-only template layout and evidence positioning for the review screen."""
import asyncio
from collections import OrderedDict
from contextlib import closing
import ctypes
import base64
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import threading

from docx import Document
from docx.oxml.ns import qn
from PIL import Image, ImageOps

from .template_report import ASSETS, TOKEN, mapping_for
from .report_provenance import flatten_evidence
from .report_text import source_title
from .parsers import command
from .contracts import CapabilityError

# PDFium is not thread safe. Serialize just its render/position operations.
PDF_LOCK = threading.Lock()
_TEMPLATE_CACHE: dict[tuple, dict] = {}
_PREVIEW_CACHE: OrderedDict[tuple, dict] = OrderedDict()
_PREVIEW_CACHE_MAX = 24


def document_blocks(parent, mapping=None):
    inverse = {v: k for k, v in (mapping or {}).items()}
    def paragraph(p):
        text = ''.join(n.text or '' for n in p.iter(qn('w:t')))
        if mapping is not None:
            text = text.replace('流动资金循环贷款', '流动资金贷款')
            if re.fullmatch(r'\s*(?:2300\s*万元|60%|2020[、.．]\s*12[-－—]2021[、.．]\s*6|XX|XXX)\s*', text):
                text = ''
        parts, pos = [], 0
        for match in TOKEN.finditer(text) if mapping is not None else []:
            if match.start() > pos: parts.append({'text': text[pos:match.start()]})
            if match[1] not in inverse: raise ValueError('unmapped_template_field')
            parts.append({'field': inverse[match[1]]}); pos = match.end()
        if text[pos:]: parts.append({'text': text[pos:]})
        alignment = p.find('./' + qn('w:pPr') + '/' + qn('w:jc'))
        return {'kind': 'p', 'parts': parts, 'align': alignment.get(qn('w:val')) if alignment is not None else 'left'}
    result = []
    for child in parent:
        if child.tag == qn('w:p'):
            result.append(paragraph(child))
            if mapping is not None and ''.join(n.text or '' for n in child.iter(qn('w:t'))).strip() == '八、授信结论':
                result.append({'kind':'p','parts':[{'field':'__credit_assessment'}]})
        elif child.tag == qn('w:tbl'):
            rows, active = [], {}
            grid = child.find(qn('w:tblGrid'))
            widths = [int(c.get(qn('w:w'), '1')) for c in grid] if grid is not None else []
            for tr in child.findall(qn('w:tr')):
                cells, next_active, column = [], {}, 0
                before = tr.find('./' + qn('w:trPr') + '/' + qn('w:gridBefore'))
                if before is not None:
                    column = int(before.get(qn('w:val'), '0'))
                    if column: cells.append({'span': column, 'rowspan': 1, 'blocks': []})
                for tc in tr.findall(qn('w:tc')):
                    pr = tc.find(qn('w:tcPr'))
                    span_node = pr.find(qn('w:gridSpan')) if pr is not None else None
                    span = int(span_node.get(qn('w:val'), '1')) if span_node is not None else 1
                    merge = pr.find(qn('w:vMerge')) if pr is not None else None
                    if merge is not None and merge.get(qn('w:val')) != 'restart' and column in active:
                        cell = active[column]; cell['rowspan'] += 1; next_active[column] = cell
                    else:
                        cell = {'span': span, 'rowspan': 1, 'blocks': document_blocks(tc, mapping)}
                        shade = pr.find(qn('w:shd')) if pr is not None else None
                        cell['heading'] = shade is not None and shade.get(qn('w:fill'), 'auto') not in {'auto', 'FFFFFF', 'ffffff'}
                        cells.append(cell)
                        if merge is not None: next_active[column] = cell
                    column += span
                rows.append(cells); active = next_active
            result.append({'kind': 'table', 'widths': widths, 'rows': rows})
    return result


def template_preview(code):
    mapping = mapping_for(code)
    path = Path(os.environ.get('DD_TEMPLATE_DIR', str(ASSETS / 'templates'))) / (code + '.docx')
    mapping_path = ASSETS / (code + '.json')
    contract_path = ASSETS / 'template_contract.json'
    try:
        cache_key = (
            code,
            str(path),
            path.stat().st_mtime_ns,
            path.stat().st_size,
            mapping_path.stat().st_mtime_ns,
            contract_path.stat().st_mtime_ns,
        )
    except OSError:
        cache_key = None
    if cache_key and cache_key in _TEMPLATE_CACHE:
        return _TEMPLATE_CACHE[cache_key]
    contract = json.loads(contract_path.read_text())['templates'][code]
    if (hashlib.sha256(path.read_bytes()).hexdigest() != contract['template_sha256'] or
            hashlib.sha256(mapping_path.read_bytes()).hexdigest() != contract['mapping_sha256']):
        raise ValueError('template_or_mapping_changed_requires_position_verification')
    built = {'code': code, 'range': {'template2': '50万元及以下', 'puhui': '50万元以上至200万元', 'template3': '200万元以上至1000万元'}[code],
             'blocks': document_blocks(Document(path).element.body, mapping)}
    if cache_key:
        _TEMPLATE_CACHE[cache_key] = built
    return built


def field_evidence(task, field):
    result, seen = [], set()
    field_state = task.get('fields', {}).get(field, {})
    raw = field_state.get('evidence', [])
    # Nested evidence documents the derivation, but is not itself an alternative
    # value for the report slot (for example, a financial statement's unit).
    direct = {id(item) for item in raw if isinstance(item, dict) and not item.get('source_fields') and not isinstance(item.get('evidence'), list)}
    for item in flatten_evidence(raw):
        fid, filename = str(item.get('file_id') or ''), item.get('filename')
        is_direct = any(item == original for original in raw if isinstance(original, dict) and id(original) in direct)
        adoptable = bool(is_direct and field_state.get('source') in {'material', 'conflict', 'missing', 'manual'}
                         and not field_state.get('readonly') and item.get('value'))
        if fid == 'external-data' or filename == '外数查询凭证.json':
            entry = {**item, 'id': 'external-data', 'name': '外数查询凭证', 'source_kind': 'external', 'adoptable': False, 'source_role': 'supporting'}
            key = json.dumps(entry, ensure_ascii=False, sort_keys=True)
            entry['source_key'] = hashlib.sha256(key.encode()).hexdigest()
            if key not in seen: seen.add(key); result.append(entry)
            continue
        files = [f for f in task['files'] if
                 (fid in {str(f['id']), str((f.get('parsed') or {}).get('file_id') or '')} if fid else f['name'] == filename)]
        if len(files) > 1 and filename: files = [f for f in files if f['name'] == filename]
        if len(files) != 1: continue
        f = files[0]
        block = next((b for b in (f.get('parsed') or {}).get('blocks', []) if b['block_id'] == item.get('block_id')), {})
        entry = {**item, 'id': f['id'], 'name': source_title(f['name']), 'source_kind': 'file',
                 'adoptable': adoptable, 'source_role': 'candidate' if adoptable else 'supporting',
                 'page': item.get('page') or block.get('page'), 'locator': item.get('locator') or block.get('locator')}
        key = json.dumps([f.get('sha256'), *[entry.get(k) for k in ('id', 'block_id', 'page', 'locator', 'value', 'raw_value', 'evidence')]], ensure_ascii=False, sort_keys=True)
        entry['source_key'] = hashlib.sha256(key.encode()).hexdigest()
        if key not in seen: seen.add(key); result.append(entry)
    # The files below are references for inspection, never alternative values.
    existing={str(e['id']) for e in result if e.get('source_kind')=='file'}
    refs=[(a.get('file_id'),a.get('message')) for a in field_state.get('review_alerts') or [] if isinstance(a,dict)]
    gap=field_state.get('gap') or {}
    refs += [(f.get('id'),gap.get('label') or gap.get('reason')) for f in gap.get('files') or [] if isinstance(f,dict)]
    added=0
    for fid,reason in refs:
        if fid is None or str(fid) in existing:continue
        f=next((f for f in task.get('files',[]) if str(f.get('id'))==str(fid) and not f.get('excluded') and f.get('role')!='reference_output'),None)
        if not f:continue
        matches=[i for i in (f.get('extraction') or {}).get('fields',[]) if isinstance(i,dict) and i.get('field')==field and i.get('page')]
        page=matches[0].get('page') if matches else 1
        entry={'id':f['id'],'name':source_title(f.get('name','')),'page':page,'locator':'待核对原件',
               'value':'','field':'','adoptable':False,'source_role':'reference_check','source_kind':'file',
               'evidence':f"关联参考原件（{reason or '待核对'}），请点击核对原件后按需录入"}
        key=json.dumps([f.get('sha256'),*[entry.get(k) for k in ('id','block_id','page','locator','value','raw_value','evidence')]],ensure_ascii=False,sort_keys=True)
        entry['source_key']=hashlib.sha256(key.encode()).hexdigest()
        result.append(entry);existing.add(str(fid));added+=1
        if added>=6:break
    return result


def normalized(text):
    return ''.join(c.lower() for c in str(text) if c.isalnum())


def matching_indexes(text, candidates):
    """Exact normalized matches only; never invent coordinates from field names."""
    positions = [i for i, c in enumerate(text) if c.isalnum()]
    compact = ''.join(text[i].lower() for i in positions)
    for candidate in candidates:
        needle = normalized(candidate)
        if len(needle) < 2 or len(needle) > 2000: continue
        hits, start = [], 0
        while (start := compact.find(needle, start)) >= 0:
            hits.extend(positions[start:start + len(needle)]); start += len(needle)
        if hits: return hits
    return []


def pdf_page(path, page_number, candidates):
    import pypdfium2 as pdfium
    with PDF_LOCK:
        with closing(pdfium.PdfDocument(path)) as pdf:
            if not 1 <= page_number <= len(pdf): raise ValueError('page_out_of_range')
            page = pdf[page_number - 1]; width, height = page.get_size()
            text = page.get_textpage(); chars = [text.get_text_range(i, 1) for i in range(text.count_chars())]
            # PDFium character indexes are preserved even for non-BMP characters.
            combined, char_map = '', []
            for i, char in enumerate(chars): combined += char; char_map.extend([i] * len(char))
            bitmap = page.render(scale=min(2, 1800/max(width, height)))
            image = bitmap.to_pil().copy()
            def pixel(x, y):
                px, py = ctypes.c_int(), ctypes.c_int()
                pdfium.raw.FPDF_PageToDevice(page, 0, 0, image.width, image.height, 0, x, y, ctypes.byref(px), ctypes.byref(py))
                return px.value / image.width, py.value / image.height
            boxes = []
            for i in sorted({char_map[j] for j in matching_indexes(combined, candidates)}):
                left, bottom, right, top = text.get_charbox(i)
                if right > left and top > bottom:
                    points = [pixel(left, top), pixel(right, bottom)]
                    x0, x1 = sorted(max(0,min(1,p[0])) for p in points); y0, y1 = sorted(max(0,min(1,p[1])) for p in points)
                    if x1 > x0 and y1 > y0: boxes.append([x0, y0, x1-x0, y1-y0])
            bitmap.close(); text.close(); page.close()
            return image, boxes, len(pdf)


async def image_boxes(path, candidates, parser):
    if parser.s.profile != 'local': return []  # No unapproved intranet OCR path.
    async with parser.local_limit:
        vision = await parser._vision_command()
        if vision:
            rows = json.loads(await command(str(vision), str(path), '--json', timeout=30))
            rows = [r for r in rows if r.get('confidence', 0) >= .5]
            text, owners = '', []
            for i, row in enumerate(rows): text += row['text'] + '\n'; owners.extend([i] * (len(row['text']) + 1))
            return [[r['x'], 1-r['y']-r['h'], r['w'], r['h']] for i in sorted({owners[j] for j in matching_indexes(text, candidates)}) for r in [rows[i]]]
        raw = await command(parser.s.tesseract, str(path), 'stdout', '-l', 'chi_sim+eng', 'tsv', timeout=30)
        with Image.open(path) as image: width, height = image.size
        rows = [r for r in csv.DictReader(io.StringIO(raw), delimiter='\t') if r.get('text', '').strip() and float(r['conf']) >= 50]
        text, owners = '', []
        for i, row in enumerate(rows): text += row['text'] + ' '; owners.extend([i] * (len(row['text']) + 1))
        return [[int(r['left'])/width, int(r['top'])/height, int(r['width'])/width, int(r['height'])/height] for i in sorted({owners[j] for j in matching_indexes(text, candidates)}) for r in [rows[i]]]


async def source_preview(path, file, evidence, parser, page_number=None):
    candidates = [evidence.get('evidence') if isinstance(evidence.get('evidence'), str) else '', evidence.get('raw_value'), evidence.get('value')]
    candidates = [c for c in candidates if c]
    suffix = path.suffix.lower(); page_number = page_number or evidence.get('page') or 1
    try:
        st = path.stat()
        p_key = (str(path), st.st_mtime_ns, st.st_size, file.get('sha256'), page_number, evidence.get('locator'), evidence.get('block_id'), tuple(candidates))
    except OSError:
        p_key = None
    if p_key and p_key in _PREVIEW_CACHE:
        _PREVIEW_CACHE.move_to_end(p_key)
        return dict(_PREVIEW_CACHE[p_key])
    result = {'name': source_title(file['name']), 'page': page_number, 'locator': evidence.get('locator'), 'quote': candidates[0] if candidates else '', 'boxes': []}
    image = None
    if suffix == '.pdf':
        image, result['boxes'], result['pages'] = await asyncio.to_thread(pdf_page, path, page_number, candidates)
    elif suffix in {'.png', '.jpg', '.jpeg', '.webp', '.tif', '.tiff', '.bmp'}:
        with Image.open(path) as original:
            result['pages'] = getattr(original, 'n_frames', 1)
            if not 1 <= page_number <= result['pages']: raise ValueError('page_out_of_range')
            original.seek(page_number-1); image = ImageOps.exif_transpose(original).convert('RGB')
            image.thumbnail((1800, 1800))
    if image is not None:
        if not result['boxes']:
            cache = parser.s.data_dir / 'review_previews' / file['sha256']; cache.mkdir(parents=True, exist_ok=True)
            image_path = cache / f'page-{page_number}.png'
            if not image_path.exists():
                image.save(image_path)
            try: result['boxes'] = await image_boxes(image_path, candidates, parser)
            except (CapabilityError, OSError, ValueError, TimeoutError): pass
        out = io.BytesIO(); image.save(out, format='PNG', compress_level=3)
        result.update(kind='image', image='data:image/png;base64,'+base64.b64encode(out.getvalue()).decode())
        result['positioned'] = bool(result['boxes'])
        if p_key:
            _PREVIEW_CACHE[p_key] = dict(result)
            if len(_PREVIEW_CACHE) > _PREVIEW_CACHE_MAX:
                _PREVIEW_CACHE.popitem(last=False)
        return result
    # Office originals use their actual table/paragraph structure, with source text marks.
    if suffix in {'.xls', '.xlsx'}:
        from .excel_preview import workbook_bytes
        from openpyxl import load_workbook
        workbook = await asyncio.to_thread(lambda: load_workbook(io.BytesIO(workbook_bytes(path)), read_only=True, data_only=True))
        locator = str(evidence.get('locator') or '')
        sheet_name, _, row_ref = locator.rpartition('!')
        if sheet_name not in workbook.sheetnames:
            workbook.close(); result.update(kind='unavailable', message='未定位到原工作表，请打开原件核对。'); return result
        sheet = workbook[sheet_name]; match = re.search(r'(\d+)', row_ref)
        row = int(match[1]) if match else 1
        # A bounded source window avoids loading a large ledger into the browser.
        result.update(kind='sheet', sheet=sheet_name, start_row=max(1, row-4),
                      rows=[[str(v) if v is not None else '' for v in values] for values in sheet.iter_rows(min_row=max(1,row-4), max_row=min(sheet.max_row,row+5), max_col=min(sheet.max_column,40), values_only=True)])
        workbook.close()
    elif suffix in {'.doc', '.docx', '.wps', '.rtf', '.odt'}:
        doc_path = path if suffix == '.docx' else parser.s.data_dir / 'parse_runs' / file['sha256'] / (path.stem + '.docx')
        if doc_path.exists(): result.update(kind='document', blocks=await asyncio.to_thread(lambda: document_blocks(Document(doc_path).element.body)))
        else: result.update(kind='unavailable', message='当前格式未取得可定位预览，请打开原件核对。')
    else:
        result.update(kind='text', text='\n'.join(b['text'] for b in (file.get('parsed') or {}).get('blocks', []) if b.get('block_id') == evidence.get('block_id')))
    result['needles'] = candidates
    if p_key:
        _PREVIEW_CACHE[p_key] = dict(result)
        if len(_PREVIEW_CACHE) > _PREVIEW_CACHE_MAX:
            _PREVIEW_CACHE.popitem(last=False)
    return result
