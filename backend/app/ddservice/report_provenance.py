"""Native Word source notes and portable, version-bound original-file links."""
from collections import defaultdict
import hashlib
import hmac
import json
from pathlib import Path
import re
from urllib.parse import quote

from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor
from .report_text import source_title

PROFILE = 'source-notes-v2'
ORIGINS = {
    'external': '外数查询（须结合来源标识、查询时间及完整响应由调查人员核对）',
    'not_applicable': '已据完整股东表及100%出资比例判断为模板备用行，不适用',
    'material': '材料提取', 'derived': '材料整理或计算（不等同于原文逐字表述）',
    'manual': '人工核对修改（下列材料仅为修改前参考，不证明修改后的值）',
    'user_input': '创建任务时由用户填写（下列材料仅供交叉核对）',
    'conflict': '材料存在冲突，须人工核实', 'missing': '未取得可验证来源',
}


def source_manifest(files):
    """Keep original identity, including parser ids; never resolve by fuzzy filenames."""
    result = []
    for f in files:
        if f.get('role') == 'reference_output' or f.get('duplicate_of') is not None:
            continue
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(f.get('name', '原件'))).strip(' .')
        result.append({'id': str(f['id']), 'parsed_id': (f.get('parsed') or {}).get('file_id'),
                       'name': f.get('name', ''), 'sha256': f.get('sha256'), 'stored': f.get('stored'),
                       'path': f'sources/{len(result)+1:02d}_{name or "原件"}'})
    return result


def source_link_token(secret, task_id, version, source):
    """Bind a shareable Word link to one immutable report source."""
    payload = f"{task_id}:{version}:{source.get('id', '')}:{source.get('sha256', '')}"
    return hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()


def add_source_links(sources, base_url, task_id, version, secret):
    """Use HTTP links because desktop Word/WPS do not portably resolve file-relative targets."""
    base = base_url.rstrip('/')
    for source in sources:
        token = source_link_token(secret, task_id, version, source)
        source['url'] = (f"{base}/api/v2/tasks/{task_id}/reports/{version}/sources/"
                         f"{quote(source['id'], safe='')}?token={token}")
    return sources


def flatten_evidence(items, inherited=None):
    """Derived amounts can carry nested evidence/source_fields; retain every leaf."""
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        context = {**(inherited or {}), **{k: item[k] for k in
                   ('filename', 'file_id', 'page', 'locator', 'block_id') if item.get(k) is not None}}
        if item.get('formula'):
            context['formulas'] = list(dict.fromkeys([*context.get('formulas', []), str(item['formula'])]))
        children = item.get('source_fields') or (item.get('evidence') if isinstance(item.get('evidence'), list) else None)
        if children:
            yield from flatten_evidence(children, context)
        else:
            yield {**context, **item}


def prepare_notes(mapping, values, states, sources):
    entries, by_key, tokens = [], {}, {}
    for field, token in mapping.items():
        state = states.get(field, {})
        value = str(values.get(field, '') if values.get(field) is not None else '')
        if not value and not state.get('evidence'):
            continue
        evidence, seen = [], set()
        for item in flatten_evidence(state.get('evidence', [])):
            file_id, filename = str(item.get('file_id') or ''), item.get('filename')
            matches = [s for s in sources if
                       (file_id in {s['id'], str(s.get('parsed_id') or '')} if file_id else s['name'] == filename)]
            if len(matches) > 1 and filename:
                matches = [s for s in matches if s['name'] == filename]
            source = matches[0] if len(matches) == 1 else None
            row = {k: item.get(k) for k in ('field', 'value', 'raw_value', 'normalization', 'formulas',
                   'filename', 'file_id', 'page', 'locator', 'block_id', 'evidence')}
            if source:
                row.update(filename=source['name'], attachment=source['path'], source_url=source.get('url'))
            key = json.dumps(row, ensure_ascii=False, sort_keys=True)
            if key not in seen:
                seen.add(key); evidence.append(row)
        origin = state.get('source') or 'missing'
        # Repeated body/cover positions can share one source note. Manual/input
        # entries remain field-specific so their values are never conflated.
        key = json.dumps([origin, evidence, field if origin in {'manual', 'user_input'} or not evidence else ''],
                         ensure_ascii=False, sort_keys=True)
        if key not in by_key:
            entry = {'number': len(entries)+1, 'origin': origin, 'fields': {}, 'evidence': evidence}
            entries.append(entry); by_key[key] = entry
        entry = by_key[key]; entry['fields'][field] = value
        tokens[token] = entry['number']
    return {'entries': entries, 'tokens': tokens, 'sources': sources}


def add_link(doc, paragraph, text, *, anchor=None, path=None, tooltip='', small=False):
    link = OxmlElement('w:hyperlink')
    if anchor:
        link.set(qn('w:anchor'), anchor)
    else:
        safe = ':/?=&%' if path.startswith(('http://', 'https://')) else '/'
        link.set(qn('r:id'), doc.part.relate_to(quote(path, safe=safe), RT.HYPERLINK, is_external=True))
    link.set(qn('w:history'), '1')
    if tooltip:
        link.set(qn('w:tooltip'), tooltip)
    run = OxmlElement('w:r'); props = OxmlElement('w:rPr')
    for tag, value in [('color', '17629B'), ('u', 'single'), ('sz', '14' if small else '19')]:
        el = OxmlElement('w:'+tag); el.set(qn('w:val'), value); props.append(el)
    if small:
        el = OxmlElement('w:vertAlign'); el.set(qn('w:val'), 'superscript'); props.append(el)
    run.append(props); node = OxmlElement('w:t'); node.text = text; run.append(node); link.append(run)
    paragraph.append(link)


def add_notes(doc, plan, positions):
    """Run after layout, preserving original template paragraphs and exact field mapping."""
    active = {plan['tokens'][token] for _, token in positions if token in plan['tokens']}
    entries = [e for e in plan['entries'] if e['number'] in active]
    excel_sources = [s for s in plan['sources'] if Path(s['name']).suffix.lower() in {'.xls', '.xlsx'}]
    if not entries and not plan['sources']:
        return {'profile': PROFILE, 'notes': 0, 'links': 0, 'attachments': []}
    next_id = max([int(n.get(qn('w:id'))) for n in doc.element.iter(qn('w:bookmarkStart'))] or [0])+1

    def bookmark(p, name):
        nonlocal next_id
        start = OxmlElement('w:bookmarkStart'); start.set(qn('w:id'), str(next_id)); start.set(qn('w:name'), name)
        end = OxmlElement('w:bookmarkEnd'); end.set(qn('w:id'), str(next_id)); next_id += 1
        p.append(start); p.append(end)

    seen, backs, count = set(), defaultdict(list), 0
    for p, token in positions:
        number = plan['tokens'].get(token)
        if number is None or (id(p), number) in seen:
            continue
        seen.add((id(p), number)); count += 1
        back = f'DDRef_{count}'; bookmark(p, back); backs[number].append(back)
        add_link(doc, p, f'[{number}]', anchor=f'DDSource_{number}', small=True,
                 tooltip='查看内容来源、原文位置与原始文件')

    def note(text='', heading=0):
        p = doc.add_paragraph(text)
        p.paragraph_format.space_after = Pt(5)
        p.paragraph_format.line_spacing = 1.15
        p.paragraph_format.keep_with_next = bool(heading)
        if heading:
            level = OxmlElement('w:outlineLvl'); level.set(qn('w:val'), str(heading-1))
            p._p.get_or_add_pPr().append(level)
            p.paragraph_format.space_before = Pt(10)
        for run in p.runs:
            run.font.size = Pt(16 if heading == 1 else 11 if heading else 9.5)
            run.font.bold = bool(heading); run.font.color.rgb = RGBColor(0, 0, 0)
        return p

    title = note('内容来源与原始资料', heading=1)
    title.paragraph_format.page_break_before = True
    title.runs[0].font.color.rgb = RGBColor(0, 0, 0)
    note('点击正文数字编号查看依据；同一编号可由多个位置引用。原文页码按上传文件计，'
                      '图片标注为单张图片，Word、表格材料保留段落或工作表定位。未提供定位时不推测页码。')
    note('“打开原件”通过报告生成服务打开该版本对应的原始文件，不依赖 Word 所在目录。'
         'Excel 材料在网页中只读预览，可切换工作表并下载原文件。'
         '若服务暂时不可用，可在“报告及原始资料包”的 sources 文件夹中查找对应材料。'
         '正文“待核实”等空缺项没有已验证来源。')
    used = set()
    for entry in entries:
        number = entry['number']
        heading = note(f"[{number}] {' / '.join(entry['fields'])}", heading=2)
        bookmark(heading._p, f'DDSource_{number}')
        note('形成方式：'+ORIGINS.get(entry['origin'], '来源类型未确认'))
        # Full generated text is already in the body; repeat only short values.
        for field, value in entry['fields'].items():
            note(f'{field}：{value if len(value)<=180 else "长段落，见正文对应位置"}')
        if entry['origin'] in {'manual', 'user_input'}:
            note('此值来自人工输入，未将原始材料认定为该输入值的直接证明。')
        if not entry['evidence']:
            note('无关联原始文件。' if entry['origin'] in {'manual', 'user_input'} else '尚无可核验原文证据，须补充核实。')
        # Different extracted fields often cite the same original paragraph.
        grouped = {}
        for e in entry['evidence']:
            key = tuple(str(e.get(k) or '') for k in ('filename','attachment','page','locator','block_id','evidence'))
            grouped.setdefault(key, []).append(e)
        for group in grouped.values():
            e = group[0]; name = e.get('filename') or '来源文件未定位'
            location = []
            if Path(name).suffix.lower() in {'.png', '.jpg', '.jpeg'}:
                location.append('单张图片')
            elif e.get('page'):
                location.append(f"第{e['page']}页")
            if e.get('locator'): location.append(str(e['locator']))
            if e.get('block_id'): location.append('文本块 '+str(e['block_id']))
            p = note('来源：'+source_title(name)+'；'+('；'.join(location) or '原文位置未提供'))
            if e.get('attachment'):
                used.add(e['attachment']); p.add_run('  ')
                add_link(doc, p._p, '打开原件', path=e.get('source_url') or e['attachment'])
            else:
                p.add_run('（未匹配到可随包提供的原件）')
            quote_text = e.get('evidence')
            note('原文摘录：'+(str(quote_text) if isinstance(quote_text, str) and quote_text else '未提供摘录'))
            transforms = list(dict.fromkeys(
                f"{x.get('field') or '字段'}：{x.get('raw_value')} → {x.get('value')}（{x['normalization']}）"
                for x in group if x.get('normalization')))
            for transform in transforms: note('转换说明：'+transform)
            for formula in dict.fromkeys(f for x in group for f in x.get('formulas') or []):
                note('计算依据：'+formula)
        p = note()
        for index, back in enumerate(backs[number], 1):
            if index > 1: p.add_run('  ')
            add_link(doc, p._p, f'返回正文位置{index}', anchor=back)
    unreferenced_excel = [s for s in excel_sources if s['path'] not in used]
    if unreferenced_excel:
        note('Excel 原始资料（未用于正文取值）', heading=2)
        note('以下文件已上传，但未关联到正文取值。提供原件查看入口不代表识别、主体归属或业务校验已通过。')
        for source in unreferenced_excel:
            p = note(source_title(source['name']) + '  ')
            add_link(doc, p._p, '打开原件', path=source.get('url') or source['path'])
            used.add(source['path'])
    remaining = [s for s in plan['sources'] if s['path'] not in used]
    if remaining:
        note('其他原始资料（未用于正文取值）', heading=2)
        note('以下材料未直接回填正文，仍保留原件。逐字段去向、识别值和未回填原因见资料包内“字段去向与证据.json”；未回填不等同于材料不存在。')
        for source in remaining:
            p = note(source_title(source['name']) + '  ')
            add_link(doc, p._p, '打开原件', path=source.get('url') or source['path'])
            used.add(source['path'])
    attachments = [s for s in plan['sources'] if s['path'] in used]
    return {'profile': PROFILE, 'notes': len(entries), 'links': count,
            'attachments': attachments}


def checked_attachment(folder, source):
    """Download the exact original used at confirmation, even after replacement."""
    stored = source.get('stored') or ''
    path = folder / stored
    if not stored or path.resolve().parent != folder.resolve() or not path.is_file():
        raise ValueError('source_file_unavailable')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b''):
            digest.update(chunk)
    if not source.get('sha256') or digest.hexdigest() != source['sha256']:
        raise ValueError('source_file_changed')
    return path
