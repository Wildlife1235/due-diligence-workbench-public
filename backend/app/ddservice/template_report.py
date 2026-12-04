"""Template adapter: verified legacy mappings, portable template directory."""
from io import BytesIO
from zipfile import ZipFile
import json
import os
import hashlib
from collections import Counter
from pathlib import Path
import re
from docx import Document
from docx.enum.text import WD_BREAK
from docx.oxml.ns import qn
from docx.oxml import OxmlElement
from .legacy_json import extract_data_by_mapping
from .report_provenance import prepare_notes, add_notes, flatten_evidence
from .report_text import report_value, source_title
from .external_data import add_query_appendix
from .report_appendix import add_appendix_heading

ASSETS = Path(__file__).with_name('assets')
TOKEN = re.compile(r'\{\{\s*(Text\d+)\s*\}\}')

def mapping_for(code):
    if code not in {'template2', 'puhui', 'template3'}:
        raise ValueError('unknown_template_code')
    return json.loads((ASSETS / (code + '.json')).read_text())

def render_template(code, structured, *, with_sources=True):
    mapping = mapping_for(code)
    values = extract_data_by_mapping({'structured_dict': structured}, mapping)
    # Review form stores explicit report keys in this namespace, avoiding suffix collisions.
    overrides = structured.get('报告字段', {})
    values.update({k: v for k, v in overrides.items() if k in mapping})
    filenames={s.get('name') for s in structured.get('来源文件',[]) if s.get('name')}
    filenames.update(e['filename'] for state in structured.get('字段状态',{}).values()
                     for e in flatten_evidence(state.get('evidence',[])) if e.get('filename'))
    # Both copies share readable body text, including saved pre-fix review values.
    values={k:report_value(v,filenames) for k,v in values.items()}
    if not with_sources:
        # Remove only generated source wrappers; retain business facts and qualifications.
        from .external_data import clean_external_value
        values={k:clean_external_value(str(v)) if v is not None else '' for k,v in values.items()}
        for key, state in structured.get('字段状态', {}).items():
            if state.get('source') == 'conflict' and key in values: values[key] = ''
        if '集团限额' in values:
            values['集团限额'] = re.sub(r'（历史审批记载，须核对现行台账）', '', values['集团限额'])
    if values.get('授信期限'):
        values['授信期限'] = str(values['授信期限']).strip().removesuffix('个月').strip()
    # Dates on the right half of the balance sheet refer to the same period.
    inherited_fields = set()
    for field in mapping:
        if '_第二列' in field and not values.get(field):
            values[field] = values.get(field.replace('_第二列', ''), '')
            inherited_fields.add(field)
    directory = Path(os.environ.get('DD_TEMPLATE_DIR', str(ASSETS / 'templates')))
    doc = Document(directory / (code + '.docx'))
    advice = (structured.get('授信建议') or {}).get('text')
    if advice:
        for heading in doc.element.iter(qn('w:p')):
            if ''.join(n.text or '' for n in heading.iter(qn('w:t'))).strip() != '八、授信结论':continue
            p=OxmlElement('w:p')
            for index,line in enumerate(advice.splitlines()):
                run=OxmlElement('w:r');props=OxmlElement('w:rPr')
                size=OxmlElement('w:sz');size.set(qn('w:val'),'21');props.append(size);run.append(props)
                if index:run.append(OxmlElement('w:br'))
                node=OxmlElement('w:t');node.text=line;run.append(node);p.append(run)
            heading.addnext(p)
            break
    template_sha256=hashlib.sha256((directory / (code + '.docx')).read_bytes()).hexdigest()
    approved=json.loads((ASSETS/'template_contract.json').read_text())['templates'][code]
    if template_sha256!=approved['template_sha256'] or hashlib.sha256((ASSETS/(code+'.json')).read_bytes()).hexdigest()!=approved['mapping_sha256']:
        raise ValueError('template_or_mapping_changed_requires_position_verification')
    encountered=Counter()
    for paragraph in doc.element.iter(qn('w:p')):
        nodes=list(paragraph.iter(qn('w:t')))
        if ''.join(n.text or '' for n in nodes).strip()=='详见担保能力分析表格':
            nodes[0].text='本报告尚未附担保能力分析表，需结合担保方式完成专项核验。'
            for node in nodes[1:]:node.text=''

    # Historical sample constants must not masquerade as uploaded customer facts.
    for p in doc.element.iter(qn('w:p')):
        for n in p.iter(qn('w:t')):
            if n.text and re.fullmatch(r'\s*(?:2300\s*万元|60%|2020[、.．]\s*12[-－—]2021[、.．]\s*6|XX|XXX)\s*', n.text):
                n.text = '待补充' if with_sources else ''
    # The supplied cover labels every loan as revolving. This is a product fact,
    # so use the selected, supported type or a neutral flow-capital label.
    loan_type=structured.get('贷款类型') or '流动资金贷款'
    for paragraph in doc.element.iter(qn('w:p')):
        nodes=list(paragraph.iter(qn('w:t')))
        text=''.join(n.text or '' for n in nodes)
        start=text.find('流动资金循环贷款')
        if start<0:continue
        end=start+len('流动资金循环贷款');offset=0;inserted=False
        for node in nodes:
            old=node.text or '';right=offset+len(old)
            if offset<end and right>start:
                node.text=old[:max(0,start-offset)]+(loan_type if not inserted else '')+old[max(0,end-offset):]
                inserted=True
            offset=right
    replacements = {token: str(values.get(key, '') if values.get(key) is not None else '') for key, token in mapping.items()}
    field_states=dict(structured.get('字段状态',{}))
    for field in mapping:
        if '_第二列' in field and (field not in field_states or field in inherited_fields):
            field_states[field]=field_states.get(field.replace('_第二列',''),{})
    # Legacy callers with values only cannot claim provenance; the task export
    # supplies explicit field states and always receives the source appendix.
    source_plan=prepare_notes(mapping if with_sources and '字段状态' in structured else {},values,field_states,
                              structured.get('来源文件',[]) if with_sources else [])
    source_positions=[]
    # A static unchecked checkbox in the retained form must agree with the
    # evidenced financial figures; do not imply that the statements are absent.
    has_financials=any(item.get('value') and item.get('evidence') for key,item in field_states.items()
                      if key.startswith('资产负债表日期'))
    if has_financials:
        for node in doc.element.iter(qn('w:t')):
            if node.text and '□已提供报表' in node.text:
                node.text=node.text.replace('□已提供报表','☑已提供报表')
    from .report_quality import missing_display
    empty_values={token:missing_display(key,field_states.get(key,{}),structured) if with_sources else ''
                  for key,token in mapping.items()}
    missing, unknown = set(), set()
    # Iterate unique XML paragraphs (merged cells otherwise repeat). Runs may split a token.
    roots = [doc.element]
    for part in doc.part.related_parts.values():
        if part.content_type.endswith(('wordprocessingml.header+xml', 'wordprocessingml.footer+xml')):
            roots.append(part.element)
    seen = set()
    for root in roots:
        for p in root.iter(qn('w:p')):
            if p in seen: continue
            seen.add(p)
            nodes = list(p.iter(qn('w:t')))
            text = ''.join(n.text or '' for n in nodes)
            hits = list(TOKEN.finditer(text))
            if not hits: continue
            encountered.update(h.group(1) for h in hits)
            if root is doc.element:
                source_positions.extend((p,h.group(1)) for h in hits)
            # Work backwards; preserve labels, runs, and all non-token content.
            for hit in reversed(hits):
                token = hit.group(1)
                value = replacements.get(token, '')
                if token not in replacements: unknown.add(token)
                if not value: missing.add(token); value = empty_values.get(token,'待核实')
                pos = 0; ranges = []
                for n in nodes:
                    length = len(n.text or '')
                    ranges.append((n, pos, pos + length)); pos += length
                touched = [(n,a,b) for n,a,b in ranges if a < hit.end() and b > hit.start()]
                for idx,(n,a,b) in enumerate(touched):
                    old = n.text or ''
                    left = old[:max(0, hit.start()-a)]
                    right = old[max(0, hit.end()-a):]
                    n.text = left + (value if idx == 0 else '') + right
                    n.set(qn('xml:space'), 'preserve')
    # Word needs explicit line-break elements; newlines inside w:t are not a
    # reliable display contract. Preserve the surrounding run/cell formatting.
    for root in roots:
        for node in list(root.iter(qn('w:t'))):
            if '\n' not in (node.text or ''):continue
            parts=node.text.split('\n');node.text=parts[0];cursor=node
            for part in parts[1:]:
                br=OxmlElement('w:br');cursor.addnext(br)
                text_node=OxmlElement('w:t');text_node.text=part;text_node.set(qn('xml:space'),'preserve')
                br.addnext(text_node);cursor=text_node
        for height in root.iter(qn('w:trHeight')):
            if height.get(qn('w:hRule'))=='exact':height.set(qn('w:hRule'),'atLeast')
    # Local overflow fixes only: the supplied cover's ~7.6 cm first-line
    # indent pushes even a two-character assistant name onto a separate line.
    for paragraph_index, p in enumerate(doc.paragraphs):
        # A leading inline page break can create an extra blank page when a
        # populated cover already fills its page. Keep the TOC on a new page
        # using paragraph pagination, without changing template text or rows.
        if p.text.strip().startswith('◆') and '目录' in p.text:
            for node in p._p.iter():
                if node.tag == qn('w:t') and (node.text or '').strip():
                    break
                if node.tag == qn('w:br') and node.get(qn('w:type')) == 'page':
                    node.getparent().remove(node)
                    p.paragraph_format.page_break_before = True
            if paragraph_index and not doc.paragraphs[paragraph_index-1].text.strip():
                spacer=doc.paragraphs[paragraph_index-1]._p.get_or_add_pPr()
                spacing=spacer.get_or_add_spacing()
                for name,value in [('before','0'),('after','0'),('line','20'),('lineRule','exact')]:
                    spacing.set(qn('w:'+name),value)
                snap=OxmlElement('w:snapToGrid');snap.set(qn('w:val'),'0');spacer.append(snap)
        if '调查人（主办）' in p.text and '调查人（协办）' in p.text:
            props=p._p.get_or_add_pPr()
            ind=props.find(qn('w:ind'))
            if ind is not None:
                for attr in ('firstLine','firstLineChars'):
                    ind.attrib.pop(qn('w:'+attr),None)
            p.paragraph_format.alignment=2  # Keep the signature line right aligned.
            # Long, evidenced purposes/guarantees need room for the cover date.
            # Shrink only the blank signature spacers, preserving every paragraph.
            for spacer in reversed(doc.paragraphs[:paragraph_index]):
                if spacer.text.strip():break
                props=spacer._p.get_or_add_pPr()
                spacing=props.get_or_add_spacing()
                for name,value in [('before','0'),('after','0'),('line','120'),('lineRule','exact')]:
                    spacing.set(qn('w:'+name),value)
                snap=OxmlElement('w:snapToGrid');snap.set(qn('w:val'),'0');props.append(snap)
    # Keep short leaf rows intact; nested financial tables must flow across pages.
    for row in doc.element.iter(qn('w:tr')):
        if list(row.iter(qn('w:tbl'))):continue
        text=''.join(n.text or '' for n in row.iter(qn('w:t')))
        if len(text)<300:
            props=row.get_or_add_trPr()
            if props.find(qn('w:cantSplit')) is None:props.append(OxmlElement('w:cantSplit'))
        else:
            for node in list(row.get_or_add_trPr().findall(qn('w:cantSplit'))):
                node.getparent().remove(node)
        cells=row.findall(qn('w:tc'))
        if len(cells)==1 and re.match(r'^(?:[一二三四五六七八九]、|[（(][一二三四五六七八九][）)]|[123]、(?:生产环境|仓储环境|厂区概览))',text.strip()):
            for p in row.iter(qn('w:p')):
                props=p.get_or_add_pPr()
                props.get_or_add_keepNext().val=True
    # Word requires the final empty paragraph after the table; keep it tiny
    # instead of allowing it to produce a page containing only a page number.
    tail=list(doc.element.body)[-2]
    if tail.tag==qn('w:p') and not list(tail.iter(qn('w:t'))) and not list(tail.iter(qn('w:drawing'))):
        props=tail.get_or_add_pPr()
        spacing=OxmlElement('w:spacing')
        for name,value in [('before','0'),('after','0'),('line','20'),('lineRule','exact')]:spacing.set(qn('w:'+name),value)
        props.append(spacing)
        snap=OxmlElement('w:snapToGrid');snap.set(qn('w:val'),'0');props.append(snap)
    materials = structured.get('材料识别结果', []) if with_sources else []
    if materials:
        paragraph=doc.add_paragraph();paragraph.add_run().add_break(WD_BREAK.PAGE)
        add_appendix_heading(doc, '附件：材料识别结果与原文定位', level=1)
        doc.add_paragraph('以下内容保存经人工确认前的识别结果，模板中没有对应栏位的字段保留在本附件，不强行写入无关位置。')
        for material in materials:
            add_appendix_heading(doc, f"{source_title(material.get('filename',''))}（{material.get('type','未识别')}）", level=2)
            rows=material.get('fields') or []
            if rows:
                table=doc.add_table(rows=1, cols=3);table.style='Table Grid'
                table.rows[0].cells[0].text='字段';table.rows[0].cells[1].text='识别值';table.rows[0].cells[2].text='原文位置'
                for item in rows:
                    cells=table.add_row().cells
                    cells[0].text=item.get('field','');cells[1].text=item.get('value','')
                    cells[2].text=('第'+str(item['page'])+'页') if item.get('page') else str(item.get('locator') or '')
            else:
                doc.add_paragraph('未识别到可验证字段。')
    if with_sources and structured.get('尽调材料状态'):
        assessment=structured['尽调材料状态']
        pending=[r for r in assessment.get('requirements',[]) if r.get('status')!='complete']
        if pending:
            paragraph=doc.add_paragraph();paragraph.add_run().add_break(WD_BREAK.PAGE)
            add_appendix_heading(doc,'附件：材料缺口与处理状态',level=1)
            doc.add_paragraph('本附件区分未上传、已上传未处理完整、主体待核验与字段待填充。处理完成不代表事实已获业务确认。')
            labels={'missing':'未发现对应材料','processing_failed':'材料已上传，解析或抽取失败',
                    'partial':'材料已上传，处理或覆盖不完整','pending_classification':'待确认材料类型',
                    'unverified':'内容或主体关系待核验','mismatch':'主体不一致'}
            table=doc.add_table(rows=1,cols=3);table.style='Table Grid'
            for cell,text in zip(table.rows[0].cells,['材料类别','当前状态','关联文件']):cell.text=text
            for row in pending:
                cells=table.add_row().cells
                for cell,text in zip(cells,[row['label'],labels.get(row['status'],'待核对'),'、'.join(source_title(name) for name in row.get('files',[])) or '未匹配到文件']):cell.text=text
    receipt = structured.get('外数查询')
    if with_sources or (receipt and receipt.get('mode') == 'dify_mock'):
        add_query_appendix(doc, receipt)
    layout_profile = 'bank-original-20260930.1'
    if with_sources:
        provenance = add_notes(doc,source_plan,source_positions)
    else:
        # Clean exports have no clickable elements, even if the retained template contains some.
        for root in roots:
            for link in list(root.iter(qn('w:hyperlink'))):
                parent=link.getparent();index=parent.index(link)
                for child in list(link):parent.insert(index,child);index+=1
                parent.remove(link)
        for part in doc.part.package.parts:
            for rid,rel in list(part.rels.items()):
                if rel.reltype.endswith('/hyperlink'):del part.rels[rid]
        provenance={'profile':'business-clean-v1','notes':0,'links':0,'attachments':[]}
    # Visible appendix excerpts may also quote a stored name. Only display text
    # changes: hyperlink targets, manifests and source hashes retain exact identity.
    display_names=sorted(filenames,key=len,reverse=True)
    for root in roots:
        for node in root.iter(qn('w:t')):
            for name in display_names:
                if name in (node.text or ''):node.text=node.text.replace(name,source_title(name))
    residual=[m.group(1) for root in roots for p in root.iter(qn('w:p')) for m in TOKEN.finditer(''.join(n.text or '' for n in p.iter(qn('w:t'))))]
    expected={token for key,token in mapping.items() if re.fullmatch(r'Text[0-9]+',token)}
    # Preserve opaque original parts, styles, numbering, media and page furniture.
    # Only body/header/footer content and hyperlink relationships are editable.
    out = BytesIO(); doc.save(out)
    packed = BytesIO()
    with ZipFile(directory / (code + '.docx')) as original, ZipFile(BytesIO(out.getvalue())) as saved, ZipFile(packed, 'w') as result:
        for info in original.infolist():
            name = info.filename
            editable = name == 'word/document.xml' or bool(re.fullmatch(r'word/(?:header|footer)\d+\.xml', name)) or name.endswith('.rels')
            result.writestr(info, saved.read(name) if editable and name in saved.namelist() else original.read(name))
        for info in saved.infolist():
            if info.filename not in original.namelist():
                result.writestr(info, saved.read(info.filename))
    out = packed
    return out.getvalue(), {'unfilled_tokens': sorted(missing), 'unknown_tokens': sorted(unknown),
                           'template_sha256':template_sha256, 'token_occurrences':dict(encountered),
                           'missing_template_tokens':sorted(expected-set(encountered)), 'residual_tokens':residual,
                           'template_code': code, 'template_scope': 'user_supplied_original_20260930',
                           'layout_profile': layout_profile, 'provenance': provenance}
