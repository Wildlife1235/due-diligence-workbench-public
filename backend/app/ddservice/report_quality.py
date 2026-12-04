"""Evidence-scoped report prose and field semantics; never a credit approval."""
import re
from decimal import Decimal
from .report_logic import compact, _id_birth
from .field_contracts import PERSON_NAME_FIELDS, is_valid_person_name
from datetime import date
from .validation import number, bank_checks, cashflow_candidates, bank_date
from .report_text import source_title

DIGITS=dict(zip('零〇一二三四五六七八九壹贰叁肆伍陆柒捌玖两','001234567891234567892'))


def chinese_number(raw):
    text=compact(raw).replace('人民币','').replace('整','')
    if number(text) is not None:return number(text)
    if not text or not all(c in DIGITS or c in '十百千万亿拾佰仟' for c in text):return None
    total=section=n=0
    for char in text:
        if char in DIGITS:n=int(DIGITS[char])
        elif char in '万亿':
            scale=10000 if char=='万' else 100000000
            section+=n;n=0
            if char=='亿':total=(total+section)*scale
            else:total+=section*scale
            section=0
        else:section+=(n or 1)*{'十':10,'拾':10,'百':100,'佰':100,'千':1000,'仟':1000}[char];n=0
    return Decimal(total+section+n)


def decimal_text(value):
    return format(value.normalize(),'f')


def canonical_value(key,item):
    raw=str(item['value']);text=compact(raw)
    if key=='注册资本':
        match=re.fullmatch(r'(?:人民币)?(.+?)(万元|万|元)(?:人民币)?(?:整)?',text)
        if match:
            amount=chinese_number(match[1]);factor=Decimal(1) if match[2] in {'万元','万'} else Decimal('.0001')
            if amount is not None:return decimal_text(amount*factor)
    if key in {'期限_借款人申请','授信期限'}:
        match=re.fullmatch(r'(.+?)(个月|月|年)',text)
        if match:
            n=chinese_number(match[1])
            if n is not None:return decimal_text(n*(12 if match[2]=='年' else 1))+'个月'
        if number(text) is not None and re.search(r'期限[^\n]{0,15}[（(]月[）)]',item.get('evidence','')):
            return decimal_text(number(text))+'个月'
    if key=='员工人数':
        match=re.fullmatch(r'(\d{1,6})(?:余|多)?(?:人|名)?',text)
        if match:return match[1]
    if key=='成立时间' or '日期' in key:
        m_date=re.search(r'((?:19|20)\d{2}[年./-]\d{1,2}(?:[月./-]\d{1,2}日?)?)',text)
        if m_date and not re.match(r'^(?:19|20)\d{2}',text):
            return m_date[1]
    return raw


def comparison_key(key,value):
    text=compact(value)
    if key=='成立时间' or '日期' in key:
        match=re.search(r'((?:19|20)\d{2})[年./-](\d{1,2})(?:[月./-](\d{1,2})日?)?月?',text)
        if match:
            year,month,day=match.groups()
            try:date(int(year),int(month),int(day or 1))
            except ValueError:return text
            return f'{int(year):04}-{int(month):02}'+(f'-{int(day):02}' if day else '')
        m_year=re.fullmatch(r'((?:19|20)\d{2})年?',text)
        if m_year:
            return m_year[1]
    if key=='经营范围':
        # Formatting equivalence only; never replace OCR characters or business words.
        return re.sub(r'[,，、;；。.]','',text).replace('(', '（').replace(')', '）')
    if key=='企业性质':
        return text.replace('(', '（').replace(')', '）')
    if key=='信用等级':
        return re.sub(r'级$','',text.upper())
    if key=='员工人数':
        return re.sub(r'(?:余|多)?(?:人|名)$','',text)
    return text


def recover_m31_company_line(boxes):
    """Reconstruct a unique labelled company row from adjacent, high-confidence OCR boxes."""
    labels = {'申请人或借款人','申请人','借款人','客户名称','企业名称'}
    suffix = r'(?:有限责任公司|股份有限公司|有限公司|公司|合作社|合伙企业|经营部|商行|中心|厂|店)'
    values = []
    for box in boxes:
        try:
            text = str(box.get('text', '')).strip()
            x, y, w, h, confidence = (float(box.get(k, 0)) for k in ('x','y','w','h','confidence'))
        except (TypeError, ValueError):
            continue
        if not (confidence >= .85 and 0 <= x <= 1 and 0 <= y <= 1 and 0 < w <= 1 and 0 < h <= 1):
            continue
        values.append({'text':text, 'x':x, 'y':y, 'w':w, 'h':h, 'confidence':confidence})
    hits = []
    for label in values:
        if label['text'].rstrip('：:') not in labels or not label['text'].endswith(('：', ':')):
            continue
        matches = []
        for candidate in values:
            text = candidate['text']
            if not re.fullmatch(r'[\u3400-\u9fffA-Za-z0-9（）()·\-]{2,80}'+suffix, text):
                continue
            if re.search(r'请输入|请选择|待填写|未填写|未知', text):
                continue
            gap = candidate['x'] - (label['x'] + label['w'])
            overlap = min(label['y']+label['h'], candidate['y']+candidate['h']) - max(label['y'],candidate['y'])
            if 0 <= gap <= .14 and overlap >= .5 * min(label['h'],candidate['h']):
                matches.append(candidate)
        if len(matches) == 1:
            hits.append((label, matches[0]))
    if len(hits) != 1:
        return None
    label, value = hits[0]
    return {'line':label['text']+value['text'], 'label':label, 'value':value}


def supplement(file):
    """Local extraction of explicit labels. Never infer a person's role from the filename."""
    data=file.get('extraction') or {};tid=data.get('type_id')
    if tid=='M04':
        data={**data,'fields':list(data.get('fields',[])),'records':list(data.get('records',[]))}
        for block in (file.get('parsed') or {}).get('blocks',[]):
            header=None
            for line in block.get('text','').splitlines():
                if '|' not in line:continue
                row=[c.strip() for c in line.split('|')]
                aliases={'股东姓名':'股东名称','股东姓名或名称':'股东名称','股东（发起人）名称':'股东名称','股东(发起人)名称':'股东名称','股东（发起人）':'股东名称','股东(发起人)':'股东名称','持股比例':'出资比例','占股比例':'出资比例'}
                normalized=[aliases.get(re.sub(r'[（(][%％][）)]','',compact(c)),re.sub(r'[（(][%％][）)]','',compact(c))) for c in row]
                if normalized.count('股东名称')==1 and normalized.count('出资比例')==1:header=normalized;continue
                if not header or len(row)!=len(header):continue
                name=row[header.index('股东名称')];ratio=row[header.index('出资比例')]
                if not name or not re.fullmatch(r'\d+(?:\.\d+)?[%％]',ratio):continue
                pair={k:{'field':k,'value':v,'evidence':line,'block_id':block['block_id'],
                      'page':block.get('page'),'filename':file.get('name',''),'file_id':file.get('id'),
                      'reader':'ruled-shareholders-v2'} for k,v in [('股东名称',name),('出资比例',ratio.replace('％','%'))]}
                existing=next((r for r in data['records'] if all(compact(r.get('fields',{}).get(k,{}).get('value'))==compact(v['value']) for k,v in pair.items())),None)
                if existing:
                    existing['fields']={**existing['fields'],**pair}
                else:
                    data['records'].append({'fields':pair,'chunk':block.get('page')})
                for item in pair.values():
                    if item not in data['fields']:data['fields'].append(item)
        if not data['records']:
            for block in (file.get('parsed') or {}).get('blocks',[]):
                for paragraph in block.get('text','').splitlines():
                    if re.search(r'转让前|原股东|变更前',paragraph):
                        continue
                    matches=list(re.finditer(r'股东\s*([\u3400-\u9fff·]{2,15}?)\s*[，,：:]([^。；;\n]*?)(?:占注册资本(?:的)?|出资比例(?:为|是)?|持股比例(?:为|是)?|占股比例(?:为|是)?)\s*(\d+(?:\.\d+)?[%％])',paragraph))
                    if len(matches)!=1 or paragraph.count('股东')!=1:
                        continue
                    m=matches[0];line=m[0]
                    pair={k:{'field':k,'value':v,'evidence':line,'block_id':block['block_id'],'page':block.get('page'),'filename':file.get('name',''),'file_id':file.get('id'),'reader':'clause-shareholders-v1'} for k,v in [('股东名称',m[1]),('出资比例',m[3].replace('％','%'))]}
                    data['records'].append({'fields':pair,'chunk':block.get('page')})
                    data['fields'].extend(pair.values())
        return data
    if tid not in {'M31','M07','M33','M35'}:return data
    data={**data,'fields':list(data.get('fields',[]))}
    if tid=='M31':
        # Only an explicit label and a unique full company name qualify. Do not
        # pair separate OCR columns or infer the subject from a filename.
        company_suffix = r'(?:有限责任公司|股份有限公司|有限公司|公司|合作社|合伙企业|经营部|商行|中心|厂|店)'
        has_company = any(i.get('field') in {'申请人或借款人', '客户名称'} and
                          re.search(company_suffix+r'$', compact(i.get('value'))) for i in data['fields'])
        if not has_company:
            hits = {}
            pattern = re.compile(r'^[ \t]*(?:申请人或借款人|申请人|借款人|客户名称|企业名称)[ \t]*[：:][ \t]*'
                                 r'([\u3400-\u9fffA-Za-z0-9（）()·\-]{2,80}?' + company_suffix + r')[ \t]*(?=$|[|；;])', re.M)
            for block in (file.get('parsed') or {}).get('blocks', [])[:2]:
                text = block.get('text', '')
                for match in pattern.finditer(text):
                    value = match.group(1)
                    if re.search(r'请输入|请选择|待填写|未填写|未知', value): continue
                    hits.setdefault(compact(value), (block, match))
            if len(hits) == 1:
                block, match = next(iter(hits.values()))
                data['fields'].append({'field':'申请人或借款人','value':match.group(1), 'evidence':match.group(0),
                    'block_id':block['block_id'],'page':block.get('page'),'filename':file.get('name',''),
                    'file_id':file.get('id'), 'reader':'explicit-label-v1',
                    **({'source_method':block['method']} if block.get('method') == 'rapidocr_spatial_layout_v1' else {}),
                    'evidence_start':match.start(),'evidence_end':match.end()})
        patterns=[
            ('申请执行利率',r'(?:申请执行(?:综合)?利率|申请(?:综合)?利率|执行(?:综合)?利率)[：:\s|]*(\d+(?:\.\d+)?\s*[%％])'),
            ('实际控制人',r'(?:实际控制人|实控人)\s*[：:]?\s*(?!及其配偶|及配偶)([\u4e00-\u9fff·]{2,15}?)(?=及其配偶|及配偶|[、，,；;。\s]|$)'),
            ('配偶姓名',r'(?:及其配偶|及配偶|配偶姓名)\s*[：:]?\s*([\u4e00-\u9fff·]{2,15}?)(?=[、，,；;。\s]|$)'),
            ('集团限额',r'(?<!成员)(?<!成员授信)(?:集团(?:整体)?授信限额|集团限额)\s*[：:|]\s*((?:人民币\s*)?(?:\d{1,3}(?:[,，]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(?:万元|万|亿元|亿|元)?)'),
            ('最终等级',r'(?:最终(?:信用)?等级|评定(?:信用)?等级为|信用等级评定为|等级评定为)\s*[：:]?\s*([A-D]{1,3}[+-]?级?)'),
        ]
        subject_keys={'申请人或借款人','客户名称'}
    elif tid=='M07':
        patterns=[
            ('租赁期限',r'(?:租赁期限|租用期限)\s*[：:]?\s*([^。；;\n]+)'),
            ('年租金',r'(?:年租金|每年租金)\s*[：:]?\s*((?:人民币\s*)?(?:\d{1,3}(?:[,，]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|[零〇一二三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟两]+)\s*(?:万元|万|元|圆)?(?:整)?)'),
            ('月租金',r'(?:月租金|每月(?:租金)?)\s*[：:]?\s*((?:人民币\s*)?(?:\d{1,3}(?:[,，]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|[零〇一二三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟两]+)\s*(?:万元|万|元|圆)?(?:整)?)'),
        ]
        subject_keys={'承租人'}
    elif tid=='M33':
        patterns=[
            ('联系方式',r'(?:联系电话|联系方式|手机号码|移动电话|手机号|电话)\s*[：:|]\s*(1[3-9]\d{9}|0\d{2,3}-?\d{7,8})'),
        ]
        subject_keys={'人员姓名'}
    else:  # M35
        patterns=[
            ('员工人数',r'(?:现有员工|员工(?:总)?人数|职工(?:总)?人数|在职员工|从业人员)\s*[：:约为共]*\s*(\d{1,6})\s*[余多]?\s*(?:人|名)'),
            ('企业性质',r'(?:企业类型|公司类型|主体类型|经济性质|企业性质)\s*[：:|]\s*([^\n|；;。]{2,40})'),
        ]
        subject_keys={'企业名称'}
    subjects={compact(i['value']) for i in data['fields'] if i['field'] in subject_keys and i.get('value')}
    placeholders={'请输入','请选择','待填写','未填写','无','暂无','不详','未知'}
    for block in (file.get('parsed') or {}).get('blocks',[]):
        text=block.get('text','')
        # Single-subject M35/M33 files may have multi-page profiles where the entity name is on page 1;
        # multi-subject files must match the subject on the same block.
        same_block=any(name and name in compact(text) for name in subjects)
        if not same_block and not (tid in {'M33','M35'} and len(subjects)==1):continue
        for field,pattern in patterns:
            for match in re.finditer(pattern,text):
                val=match[1].strip(' ：:;；|')
                if not val or compact(val) in placeholders:continue
                if field in PERSON_NAME_FIELDS and not is_valid_person_name(val):continue
                if field=='集团限额' and re.search(r'成员\s*(?:授信)?\s*限额',text[max(0,match.start()-6):match.end()]):continue
                item={'field':field,'value':val,'evidence':match[0],'block_id':block['block_id'],
                      'page':block.get('page'),'filename':file.get('name',''),'file_id':file.get('id'),
                      'evidence_start':match.start(),'evidence_end':match.end(),'reader':'explicit-label-v1'}
                if not any(i.get('field')==field and compact(i.get('value'))==compact(val) for i in data['fields']):data['fields'].append(item)
    return data


def is_application(file,items):
    titles=' '.join(str(i['value']) for i in items if i['field'] in {'资料名称','资料类型'})
    head='\n'.join(b.get('text','')[:150] for b in (file.get('parsed') or {}).get('blocks',[])[:1])
    return bool(re.search(r'借款申请[书表]|贷款申请[书表]|授信申请[书表]',titles+' '+head))


def application_rates(file,items):
    """A price-model target and an approval rate are not the requested execution rate."""
    explicit=[i for i in items if i['field']=='申请执行利率' and
              re.search(r'申请(?:执行)?(?:综合)?利率|执行(?:综合)?利率',str(i.get('evidence','')))]
    if explicit:return explicit
    if not is_application(file,items):return []
    return [i for i in items if i['field']=='利率' and '利率' in str(i.get('evidence',''))
            and not re.search(r'目标|建议|审批|历史|原贷款|基准',str(i.get('evidence','')))]


def operating_evidence_excerpt(type_id, items):
    """Describe what supporting documents prove without dumping transaction schema."""
    def values(names):
        return list(dict.fromkeys(str(i['value']).strip() for i in items
                                  if i.get('field') in names and i.get('value')))
    if type_id == 'M10':
        taxes=values({'税种','税种名称','type'})
        suffix=('，涉及'+ '、'.join(taxes[:4])+('等税种' if len(taxes)>4 else '')) if taxes else ''
        return '已提供完税凭证'+suffix+'。税款所属期、实缴金额及明细见证据清单；税款不能直接折算为营业收入，仍需与对应期间的申报、发票和回款核对。'
    if type_id == 'M12':
        kinds=values({'费用类型','费用类别','发票类型'})
        suffix=('，原文费用类型为'+ '、'.join(kinds[:3])) if kinds else ''
        return '已提供租金或水电费用凭证'+suffix+'。用于核对经营场所及支出，不能替代销售收入凭证；保证金与日常费用需分别核验。'
    if type_id == 'M37':
        banks=values({'开户银行','开户行'})
        suffix=('，开户银行包括'+ '、'.join(banks[:3])) if banks else ''
        return '已提供银行账户基础资料'+suffix+'。开户资料仅证明账户信息；收支、平均余额及经营状况仍需完整流水等依据。'
    return None


def embedded_credit_count(task, file, code):
    """Read the corporate report section of a mixed PDF without relabelling the whole file."""
    data = file.get('extraction') or {}
    if (not code or data.get('type_id') not in {'M31', 'M21'}
            or file.get('role') == 'reference_output' or file.get('duplicate_of') is not None
            or file.get('status') not in {'extracted', 'needs_review'}
            or data.get('coverage', {}).get('complete') is False):
        return []
    blocks = (file.get('parsed') or {}).get('blocks') or []
    if not blocks:
        return []
    cover = blocks[0].get('text', '')
    if '企业信用报告' not in cover or '个人信用报告' in cover:
        return []
    names = re.findall(r'^\s*企业名称[：:]\s*([^\s|]+)', cover, re.M)
    codes = re.findall(r'^\s*统一社会信用代码[：:]\s*([A-Z0-9]{18})\b', cover, re.M)
    dates = re.findall(r'报告时间[：:]\s*(\d{4}-\d\d-\d\d)', cover)
    if set(names) != {task['company']} or set(codes) != {code} or len(set(dates)) != 1:
        return []
    hits = {}
    for block in blocks[1:]:
        text = block.get('text', '')
        if re.search(r'(?:个人|企业)(?:信用|征信)报告', text):
            break
        if '未结清信贷及授信信息概要' not in text:
            continue
        for match in re.finditer(r'未结清信贷[\s|：:]*(?:短期借款[\s|：:]*)?共\s*(\d{1,5}\s*笔)', text):
            hits[compact(match[1])] = (block, match[0])
    if len(hits) != 1:
        return []
    count, (block, excerpt) = next(iter(hits.items()))
    source = {'file_id': file['id'], 'filename': file['name'], 'material_type': 'M21'}
    return [
        {**source, 'field': field, 'value': value, 'block_id': b['block_id'], 'page': b.get('page'),
         'evidence': quote}
        for field, value, b, quote in (
            ('主体名称', task['company'], blocks[0], task['company']),
            ('统一社会信用代码', code, blocks[0], code),
            ('报告时间', dates[0], blocks[0], dates[0]),
            ('未结清信贷笔数', count, block, excerpt),
        )
    ]


def compose_prose(task,fields,scoped_files):
    warnings=[]
    def put(key,text,evidence=(),source='derived'):
        if key not in fields or not text:return
        if fields[key]['source']=='conflict':return
        fields[key]={'value':text,'source':source,'evidence':list(evidence)}
    def get(key):return str((fields.get(key) or {}).get('value') or '')
    def selected(tids,names):
        return [i for f,items in scoped_files for i in items if i['field'] in names
                and ((f.get('extraction') or {}).get('type_id') in tids or i.get('sub_type_id') in tids)]
    def texts(items):return list(dict.fromkeys(compact(i['value']) for i in items if i.get('value')))
    def anchored(file,item):
        evidence=item.get('evidence'); bid=item.get('block_id'); page=item.get('page')
        if not isinstance(evidence,str) or not evidence or not bid or page is None or str(item.get('value','')) not in evidence:return False
        return any(b.get('block_id')==bid and b.get('page')==page and evidence in b.get('text','') for b in (file.get('parsed') or {}).get('blocks',[]))
    # On this bank form "授信单位" means the borrowing company, not the branch.
    put('授信单位',task['company'],fields.get('申请人名称',{}).get('evidence',[]),'user_input')
    put('授信额度',str(task['amount_wan'])+'万元',(), 'user_input')
    for dst,src in [('授信用途_授信综述','授信用途_借款人申请'),('本次授信用途','授信用途_借款人申请'),
                    ('利率_授信综述','利率_借款人申请'),('担保方式_授信综述','担保方式_借款人申请')]:
        if get(src):put(dst,get(src),fields[src]['evidence'])
    if get('期限_借款人申请'):
        put('授信期限',get('期限_借款人申请').removesuffix('个月'),fields['期限_借款人申请']['evidence'])
    if '续贷' in get('申请产品'):
        put('is_续贷','☑',fields['申请产品']['evidence']);put('is_新增','□',fields['申请产品']['evidence'])
        put('续贷',str(task['amount_wan']),fields['申请产品']['evidence']);put('新增','—',fields['申请产品']['evidence'])
    licence=selected({'M03'},{'申请人名称','统一社会信用代码','企业性质'})
    if licence:put('经营证照','已提供营业执照；统一社会信用代码'+get('统一社会信用代码')+'。证照有效性及特殊经营许可另行核验。',licence)
    # Show conflicting business scope as an explicit source comparison, not an empty cell.
    if (fields.get('经营范围') or {}).get('source')=='conflict':
        evidence=fields['经营范围']['evidence']
        fields['经营范围']={'value':'现有材料记载的经营范围表述不一致，须核对现行登记范围。','source':'conflict','evidence':evidence}
    # Keep contracts as samples of actual services, never paste clauses into the business model.
    from .report_logic import subject_key
    contracts=selected({'M01'},{'货物或服务名称','规格型号或服务范围'})
    services=selected({'M35'},{'主营业务'})+selected({'M26'},{'产品名称','产品或服务名称','主营产品'})
    for file,items in scoped_files:
        if (file.get('extraction') or {}).get('type_id')!='M01':continue
        sellers=[i for i in items if i['field'] in {'销售方','受托方'}]
        if any(subject_key(i['value'])==subject_key(task['company']) for i in sellers):
            services.extend(i for i in items if i['field'] in {'货物或服务名称','规格型号或服务范围'})
    product='；'.join(texts(services))
    if product:
        put('主要产品',product,services)
        put('经营模式',f'材料记载的主营产品或服务包括{product}。实际经营、合同履约及回款须结合发票、流水核验，合同金额不直接等同营业收入。',services)
        put('主要产品及经营模式',fields.get('经营模式',{}).get('value') or product,services)
    elif contracts:
        text='合同样本涉及'+ '；'.join(texts(contracts)[:3])+'。借款人的采购、销售或服务角色尚需按合同约定核对，未据此认定主营产品或销售收入。'
        put('经营模式',text,contracts);put('主要产品及经营模式',text,contracts)
    parties=selected({'M01'},{'甲方','乙方'})
    others=[i for i in parties if compact(i['value'])!=compact(task['company'])]
    if others:
        put('前五大客户稳定性','样本交易对手包括'+ '、'.join(texts(others)[:3])+'。未取得全量客户销售排名及跨期合作明细，尚不能认定前五大客户及稳定性。',others)
    rent=selected({'M07'},{'承租人','建筑面积','租赁期限','月租金','年租金'})
    if rent:put('租赁','☑',rent);put('自有','□',rent)
    controller=get('实际控制人')
    birth=_id_birth(get('身份证号'))
    application_dates=[i for f,items in scoped_files if (f.get('extraction') or {}).get('type_id')=='M31' and is_application(f,items) for i in items if i['field']=='编制日期']
    dates=set()
    for item in application_dates:
        m=re.fullmatch(r'(20\d{2})年(\d{1,2})月(\d{1,2})日',compact(item['value']))
        if m:
            try:dates.add(date(*map(int,m.groups())))
            except ValueError:pass
    if birth and not dates:
        # Only use a dated source or the task creation date; never today's date.
        for key in ('资产负债表日期（本期）','利润表日期（本期）'):
            match=re.search(r'(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})', get(key))
            if match:
                try:dates.add(date(*map(int,match.groups())))
                except ValueError:pass
                if dates:break
        if not dates:
            try:dates.add(date.fromisoformat(str(task.get('created_at',''))[:10]))
            except ValueError:pass
    if birth and len(dates)==1:
        asof=next(iter(dates));age=asof.year-birth.year-((asof.month,asof.day)<(birth.month,birth.day))
        put('年龄',str(age),fields['身份证号']['evidence']+application_dates)
        if '年龄' in fields:fields['年龄']['review_hint']=f'按基准日 {asof.isoformat()} 推算'
    # Each marriage certificate must itself identify the controller. A different
    # shareholder's marriage does not establish the controller's marital status.
    married = []
    if controller:
        for f, items in scoped_files:
            cert = [i for i in items if i.get('field') in {'男方姓名', '女方姓名', '持证人', '登记日期'}
                    and ((f.get('extraction') or {}).get('type_id') == 'M09' or i.get('sub_type_id') == 'M09')]
            if any(compact(i.get('value','')) == compact(controller) for i in cert if i['field'] in {'男方姓名','女方姓名','持证人'}):
                married.extend(cert)
    if married:
        put('婚况','已婚',married)
        names=[n for n in texts([i for i in married if i['field'] in {'男方姓名','女方姓名'}]) if n!=compact(controller)]
        if names:put('主要家庭成员','结婚证记载配偶：'+'、'.join(names)+'。',married)
    elif controller:
        statuses = []
        for f, items in scoped_files:
            data = f.get('extraction') or {}
            household = [i for i in items if data.get('type_id') == 'M08' or i.get('sub_type_id') == 'M08']
            if not household:
                continue
            # Prefer a same-record match. A single-page subdocument may split
            # the same person's name and status into separate OCR records.
            for record in data.get('records') or []:
                row = list((record.get('fields') or {}).values())
                names = [i for i in row if i.get('field') in {'成员姓名','户主姓名','户主'} and i in household]
                facts = [i for i in row if i.get('field') == '婚姻状况' and i in household]
                if any(compact(i.get('value','')) == compact(controller) for i in names):
                    statuses.extend((i, names) for i in facts)
            for status in [i for i in household if i.get('field') == '婚姻状况' and i.get('block_id')]:
                same_page = [i for i in household if i.get('block_id') == status.get('block_id') and i.get('field') in {'成员姓名','户主姓名','户主'}]
                person_names = [i for i in same_page if i.get('field') == '成员姓名'] or same_page
                if {compact(i.get('value','')) for i in person_names} == {compact(controller)}:
                    statuses.append((status, person_names))
        statuses = [(item, names) for item, names in statuses if compact(item.get('value','')) in {'已婚','未婚','离异','丧偶'}]
        values = {compact(item['value']) for item, _ in statuses}
        if len(values) == 1:
            evidence = [item for status, names in statuses for item in [*names, status]]
            put('婚况', next(iter(values)), evidence)
        elif len(values) > 1:
            warnings.append('实际控制人的婚姻状况存在不同原文，请人工核对')
    spouses=selected({'M31'},{'配偶姓名'})
    if len(texts(spouses))==1:
        put('主要家庭成员','借款申请书载明配偶：'+texts(spouses)[0]+'。',spouses)
    # Financial commentary uses only report figures which survived period/entity mapping.
    evidence=[e for k,v in fields.items() if k.endswith('（本期）') for e in v.get('evidence',[])]
    ratios=[('资产负债率','负债合计（本期）','资产总计（本期）'),('流动比率','流动资产合计（本期）','流动负债合计（本期）')]
    for key,numerator,denominator in ratios:
        a,b=number(get(numerator)),number(get(denominator))
        if a is not None and b not in {None,Decimal(0)}:put(key,f'{a/b*100:.2f}%' if key=='资产负债率' else f'{a/b:.2f}',evidence)
    a,b,c=(number(get(k)) for k in ['流动资产合计（本期）','流动负债合计（本期）','存货（本期）'])
    if a is not None and c is not None and b not in {None,Decimal(0)}:put('速动比率',f'{(a-c)/b:.2f}',evidence)
    bits=[f'{label}{get(key)}万元' for label,key in [('资产总计','资产总计（本期）'),('负债合计','负债合计（本期）'),('营业收入','营业收入（本期）'),('净利润','净利润（本期）')] if get(key)]
    if bits:
        text='报表列示：'+'，'.join(bits)+'。'
        profit_rows=[r for f in task.get('files',[]) for r in (f.get('extraction') or {}).get('records',[]) if (r.get('fields',{}).get('报表名称') or {}).get('value')=='利润表']
        if profit_rows and all(r.get('column_basis')=='本年累计' for r in profit_rows):
            text+='营业收入及净利润取本年累计列，未据此认定现金回款。'
        else:text+='收入及利润统计期间和口径应核实，未据此认定现金回款。'
        if any('币种未注明' in w for w in task.get('warnings',[])):text+='原表币种未注明，须核实。'
        if any((i.get('field')=='币种' and i.get('value')=='未注明') for f in task.get('files',[]) for i in (f.get('extraction') or {}).get('fields',[])):
            text+='原表仅注明金额单位，币种及单体/合并口径待核对。'
        put('主要财务科目',text,evidence)
    banks=[f for f,_ in scoped_files if (f.get('extraction') or {}).get('type_id')=='M11']
    bank_evidence=[];bank_lines=[]
    bucket_accounts={}
    for f in banks:
        data=f['extraction'];checks=bank_checks(data);f['business_checks']=checks;totals=checks.get('totals')
        bank_evidence.extend(data.get('meta',{}).values())
        bank_name=str((data.get('meta',{}).get('bank_name') or {}).get('value',''))
        if totals:
            period=f"{totals['period_start']}至{totals['period_end']}"
            if totals['currency'].upper() in {'人民币','人民币元','CNY','RMB'}:
                amounts=f"收入{Decimal(totals['income'])/10000:.2f}万元、支出{Decimal(totals['expense'])/10000:.2f}万元"
            else:amounts=f"收入{totals['income']}、支出{totals['expense']}（原币：{totals['currency']}，未折算人民币）"
            bank_lines.append(f"{bank_name or '银行'}，{period}共{len(data.get('records',[]))}笔，{amounts}。")
            ms=checks.get('monthly_summary')
            if ms and ms.get('complete_months'):
                bucket=('我行' if '赣州银行' in bank_name else
                        '工行' if ('工商银行' in bank_name or '工行' in bank_name) else
                        '农行' if ('农业银行' in bank_name or '农行' in bank_name) else None)
                if bucket:
                    acct=compact((data.get('meta',{}).get('account_number') or {}).get('value','')) or f.get('id')
                    bucket_accounts.setdefault(bucket,{}).setdefault(acct,[]).append((f,data,totals,ms))
        else:bank_lines.append(f"《{source_title(f.get('name') or '银行流水')}》已识别{len(data.get('records',[]))}笔，完整性或余额校验未通过，暂不输出全量合计。")
    # Populate template3 monthly corporate settlement cells (inflow/outflow) for verified complete calendar months.
    bucket_targets={
        '我行':('主要结算情况我行公账月流入','主要结算情况我行公账月流出'),
        '工行':('主要结算情况工行公账月流入1','主要结算情况工行公账月流出1'),
        '农行':('主要结算情况农行公账月流入2','主要结算情况农行公账月流出2'),
    }
    for bucket,(in_key,out_key) in bucket_targets.items():
        if in_key not in fields and out_key not in fields:continue
        accts=bucket_accounts.get(bucket) or {}
        if not accts:continue
        # Merge monthly totals across distinct corporate accounts of the same bank;
        # deduplicate overlapping months within the same account_number.
        merged_months={};ev_list=[]
        for acct,entries in accts.items():
            seen_ym={}
            for f,data,totals,ms in entries:
                ev_list.extend(data.get('meta',{}).values())
                for ym,mvals in (ms.get('months') or {}).items():
                    if ym not in seen_ym or mvals['count']>seen_ym[ym]['count']:
                        seen_ym[ym]=mvals
            for ym,mvals in seen_ym.items():
                slot=merged_months.setdefault(ym,{'income':Decimal(0),'expense':Decimal(0)})
                slot['income']+=Decimal(mvals['income']);slot['expense']+=Decimal(mvals['expense'])
        if merged_months:
            months_sorted=sorted(merged_months)
            n=Decimal(len(months_sorted))
            avg_in=format((sum((merged_months[m]['income'] for m in months_sorted),Decimal(0))/n/Decimal(10000)).quantize(Decimal('.01')),'f')
            avg_out=format((sum((merged_months[m]['expense'] for m in months_sorted),Decimal(0))/n/Decimal(10000)).quantize(Decimal('.01')),'f')
            formula=f"按{bucket}对公流水整月覆盖汇总（{months_sorted[0]}至{months_sorted[-1]}共{len(months_sorted)}个整月月均，已按账号去重重叠月份）"
            tagged=[{**e,'formula':formula,'source_fields':[e]} for e in ev_list if isinstance(e,dict)]
            put(in_key,f'{avg_in}万元',tagged)
            put(out_key,f'{avg_out}万元',tagged)
    # Cashflow statement (M39/M22) -> 对现金流的分析 (kept distinct from bank-statement totals).
    cf=cashflow_candidates(task)
    cf_text=''
    cf_evidence=[]
    if cf and cf.get('items'):
        cf_bits=[f'{k}{v}万元' for k,v in cf['items'].items()]
        cf_text=f"现金流量表（{cf['period']}）列示：{'，'.join(cf_bits)}。现金流量表反映报表口径现金净流入流出，与银行流水收支合计口径不同，须交叉核对。"
        cf_evidence=cf.get('evidence') or []
    if bank_lines:
        bank_text='\n'.join(bank_lines)+'\n流水收入含转账等非销售项目，不直接等同于营业收入；未据此计算每日平均余额。'
        put('主要结算情况',bank_text,bank_evidence)
        full_cf_text=(cf_text+'\n'+bank_text) if cf_text else bank_text
        put('对现金流的分析',full_cf_text,cf_evidence+bank_evidence)
    elif cf_text:
        put('对现金流的分析',cf_text,cf_evidence)
    # M10 tax payment certificates -> 上年纳税额 (template3 Text220).
    if '上年纳税额' in fields and not get('上年纳税额'):
        m10_files=[(f,items) for f,items in scoped_files if (f.get('extraction') or {}).get('type_id')=='M10']
        if m10_files:
            seen_tax=set();by_year={};by_year_ev={};by_year_cnt={}
            for f,items in m10_files:
                data=f.get('extraction') or {}
                meta_cert=str((data.get('meta') or {}).get('cert_no',{}).get('value',''))
                for rec in data.get('records') or []:
                    rf=rec.get('fields') or {}
                    amt_item=rf.get('amount')
                    if not amt_item:continue
                    amt=number(amt_item.get('value',''))
                    if amt is None:continue
                    pay_str=str((rf.get('pay_date') or {}).get('value',''))
                    end_str=str((rf.get('end') or {}).get('value',''))
                    start_str=str((rf.get('start') or {}).get('value',''))
                    tax_type=str((rf.get('type') or {}).get('value',''))
                    ym_match=re.search(r'(20\d{2})',pay_str) or re.search(r'(20\d{2})',end_str)
                    if not ym_match:continue
                    yr=int(ym_match[1])
                    dedupe_key=(compact(meta_cert),compact(tax_type),compact(start_str),compact(end_str),compact(pay_str),str(amt))
                    if dedupe_key in seen_tax:continue
                    seen_tax.add(dedupe_key)
                    by_year[yr]=by_year.get(yr,Decimal(0))+amt
                    by_year_cnt[yr]=by_year_cnt.get(yr,0)+1
                    by_year_ev.setdefault(yr,[]).append(amt_item)
            if by_year:
                ref_year=None
                if dates:
                    ref_year=next(iter(dates)).year if len(dates)==1 else None
                if ref_year is None:
                    for dk in ('资产负债表日期（本期）','利润表日期（本期）','资产负债表日期'):
                        dm=re.search(r'(20\d{2})',get(dk))
                        if dm:ref_year=int(dm[1]);break
                if ref_year is None:
                    ref_year=date.today().year
                target_year=(ref_year-1) if (ref_year-1) in by_year else max((y for y in by_year if y<ref_year),default=None)
                if target_year is not None:
                    net_wan=format((by_year[target_year]*Decimal('0.0001')).quantize(Decimal('.01')),'f')
                    cnt=by_year_cnt[target_year]
                    formula=f'{target_year}年完税凭证{cnt}笔实缴（退）金额净额汇总（已扣减退税负数并去重），请核对全年分卷完整性'
                    ev=[{**e,'formula':formula,'review_hint':f'按{target_year}年完税凭证{cnt}笔实缴净额汇总，请核对全年分卷是否齐全','source_fields':[e]} for e in by_year_ev[target_year]]
                    put('上年纳税额',f'{net_wan}万元',ev)
    # M38 tax returns -> 营业额交叉检验 (appending cleanly alongside M39/M10 rather than overwriting M10).
    m38_files=[(f,items) for f,items in scoped_files if (f.get('extraction') or {}).get('type_id')=='M38']
    m38_summary='';m38_evidence=[]
    if m38_files:
        periods=[];return_types=[];samples=[]
        for f,items in m38_files:
            data=f.get('extraction') or {};meta=data.get('meta') or {}
            p_item=meta.get('申报期间');t_item=meta.get('申报表类型')
            if p_item and p_item.get('value'):
                periods.append(str(p_item['value']).strip());m38_evidence.append(p_item)
            if t_item and t_item.get('value'):
                return_types.append(str(t_item['value']).strip())
            for rec in data.get('records') or []:
                rf=rec.get('fields') or {}
                base_item=rf.get('计税依据');tax_item=rf.get('应纳税额');subj_item=rf.get('税目')
                if base_item and number(base_item.get('value','')) is not None:
                    label=re.sub(r'\s*[|｜]\s*', ' ', str((subj_item or {}).get('value','') or '应税项目')).strip()[:18]
                    samples.append(f"{label}{'' if '计税依据' in label else '计税依据'}{base_item['value']}")
                    m38_evidence.append(base_item)
                elif tax_item and number(tax_item.get('value','')) is not None:
                    label=re.sub(r'\s*[|｜]\s*', ' ', str((subj_item or {}).get('value','') or '应税项目')).strip()[:18]
                    samples.append(f"{label}{'' if '应纳税额' in label else '应纳税额'}{tax_item['value']}")
                    m38_evidence.append(tax_item)
        p_txt='、'.join(dict.fromkeys(periods))[:60]
        t_txt='、'.join(dict.fromkeys(return_types))[:40] or '纳税申报表'
        sample_txt='；'.join(list(dict.fromkeys(samples))[:4])
        if sample_txt:
            m38_summary=f"纳税申报表（{p_txt or '期间见原件'}，{t_txt}）列示：{sample_txt}。须区分本期与本年累计口径，按同主体同期间与财务报表收入核对财税差异。"
        elif p_txt:
            m38_summary=f"已取得{t_txt}（{p_txt}），申报销售额与财报收入须按同期间、同口径核对。"
    if bits or m38_summary:
        parts=[]
        existing_turn=get('营业额交叉检验')
        existing_ev=(fields.get('营业额交叉检验') or {}).get('evidence') or []
        if existing_turn:
            parts.append(existing_turn)
        if bits:
            parts.append('已取得财务报表'+('、银行流水' if banks else '')+'。报表收入为权责发生制口径，流水为所提供账户的收付口径；发票、纳税申报及交易匹配尚需按主体和期间核验，不能直接认定营业额已核实。')
        if m38_summary:
            parts.append(m38_summary)
        put('营业额交叉检验','\n'.join(dict.fromkeys(parts)),existing_ev+evidence+bank_evidence+m38_evidence)
    # M31 group credit limit -> 集团限额 (historical approval candidate, requires current bank ledger verification).
    if '集团限额' in fields and not get('集团限额'):
        group_limits=[i for i in selected({'M31'},{'集团限额'})
                      if not re.search(r'成员\s*(?:授信)?\s*限额',str(i.get('evidence','')))]
        uniq_limits=texts(group_limits)
        if len(uniq_limits)==1:
            tagged=[{**i,'review_hint':'取自历史审批材料，请与行内现行集团额度台账核对确认（未以成员额度覆盖）','source_fields':[i]} for i in group_limits]
            put('集团限额',f'{group_limits[0]["value"]}（历史审批记载，须核对现行台账）',tagged)
    # Only verified, source-anchored credit facts from the eligible borrower.
    credit_items=[i for f,items in scoped_files if (f.get('extraction') or {}).get('type_id')=='M21'
                  for i in items if anchored(f,i)]
    credit=[i for i in credit_items if re.search(r'未结清|已结清|信贷|贷款|授信|不良|关注|逾期',i.get('field',''))]
    guarantee=[i for i in credit_items if re.search(r'对外担保|对外保证',i.get('field',''))]
    loan_row_evidence=[]
    for f,items in scoped_files:
        if (f.get('extraction') or {}).get('type_id')!='M21':continue
        for rec in (f.get('extraction') or {}).get('records') or []:
            row=[i for i in (rec.get('fields') or {}).values() if i in items and anchored(f,i)]
            kinds=[str(i['value']) for i in row if i['field']=='业务类别']
            if any(re.search(r'对外担保|对外保证',v) for v in kinds):
                guarantee.extend(i for i in row if i not in guarantee)
            elif any(re.search(r'贷款|授信|信贷|借款',v) for v in kinds):
                credit.extend(i for i in row if i not in credit)
                amounts=[i for i in row if i['field'] in {'授信金额','余额'} and number(re.sub(r'(?:人民币|万元|元)','',str(i['value']))) is not None and number(re.sub(r'(?:人民币|万元|元)','',str(i['value'])))>0]
                if amounts:loan_row_evidence.extend(row)
    hint='据上传企业征信报告整理，请核对征信报告查询时点与完整页码'
    def tagged(items):return [{**i,'review_hint':hint,'source_fields':[i]} for i in items]
    if credit:
        put('借款人征信情况及不良记录','；'.join(dict.fromkeys(str(i['field'])+'：'+str(i['value']) for i in credit))+'。'+hint,tagged(credit))
    if not credit and not get('借款人征信情况及不良记录'):
        from .external_data import query_identity
        _, code, _ = query_identity(task)
        summaries, evidence = [], []
        for file in task.get('files', []):
            facts = embedded_credit_count(task, file, code)
            if facts:
                observations = {row['field']: row['value'] for row in facts}
                summaries.append(f"截至{observations['报告时间']}，企业征信报告记载未结清信贷{observations['未结清信贷笔数']}。")
                evidence.extend(facts)
        if summaries:
            put('借款人征信情况及不良记录', '\n'.join(dict.fromkeys(summaries)), evidence)
    if guarantee:
        put('借款人对外担保具体情况','；'.join(dict.fromkeys(str(i['field'])+'：'+str(i['value']) for i in guarantee))+'。'+hint,tagged(guarantee))
    existing=[i for i in credit if re.search(r'(?:贷款|信贷|借款)',str(i.get('evidence',''))) and re.search(r'(?:[1-9]\d*\s*笔|已发放|贷款余额[：:]?\s*[1-9])',str(i.get('evidence','')))] + loan_row_evidence
    first=[i for i in credit_items if re.search(r'首贷户|无信贷记录|无贷款记录',str(i.get('evidence',''))) and not re.search(r'非首贷|并非首贷|不属于首贷',str(i.get('evidence','')))]
    if existing and not first:put('是否首贷户','非首贷户（候选，待核）',tagged(existing))
    elif first and not existing:put('是否首贷户','首贷户（候选，待核）',tagged(first))
    # Compare only facts from materials already scoped to this borrower.
    by_type={}
    for f,items in scoped_files:
        tid=(f.get('extraction') or {}).get('type_id')
        by_type.setdefault(tid,[]).extend(i for i in items if anchored(f,i))
    differences=[]; diff_evidence=[]
    for label,left_names,right_names in [('企业名称',{'申请人名称'},{'公司名称'}),('注册资本',{'注册资本'},{'注册资本'}),('法定代表人',{'法人代表','法定代表人'},{'法定代表人','法人代表'}),('住所',{'经营地址','住所'},{'住所','经营地址'})]:
        left=[i for i in by_type.get('M03',[]) if i['field'] in left_names]
        right=[i for i in by_type.get('M04',[]) if i['field'] in right_names]
        if len(left)!=1 or len(right)!=1:continue
        a,b=left[0],right[0]
        normkey={'企业名称':'申请人名称','法定代表人':'法人代表','住所':'经营地址'}.get(label,label)
        av=comparison_key(normkey,canonical_value(normkey,a));bv=comparison_key(normkey,canonical_value(normkey,b))
        if label=='住所' and (av.startswith(bv) or bv.startswith(av)):continue
        if av != bv:
            differences.append(f"{label}：营业执照记载{a['value']}，公司章程记载{b['value']}")
            diff_evidence.extend([a,b])
    if differences:put('公司基本信息异常','；'.join(differences)+'。请核对现行登记信息及材料时点。',diff_evidence)
    limits=[i for i in by_type.get('M04',[]) if i['field'] in {'限制条件','章程特殊限制条款','借款限制','担保限制','对外担保限制','特殊条款'}]
    if limits:put('公司章程条款异常','章程记载：'+'；'.join(str(i['field'])+'：'+str(i['value']) for i in limits)+'；请结合全本章程核对适用性。',limits)
    changes=[i for i in by_type.get('M35',[]) if re.search(r'变更|历史沿革',i['field'])]
    if changes:put('公司变更信息异常','材料记载：'+'；'.join(str(i['field'])+'：'+str(i['value']) for i in changes)+'；请核对完整工商内档。',changes)
    resolutions=[i for i in by_type.get('M47',[]) if i['field'] in {'决议事项','表决结果','签署人','授权事项','限制条件'}]
    if resolutions:put('公司特殊决议事项','材料记载：'+'；'.join(str(i['field'])+'：'+str(i['value']) for i in resolutions)+'；请核对完整决议及签署情况。',resolutions)
    # M21 enterprise credit report -> 借款人实际授信明细及合计 (template3 Text206, candidate list for ledger check).
    if '借款人实际授信明细及合计' in fields and not get('借款人实际授信明细及合计'):
        m21_files=[(f,items) for f,items in scoped_files if (f.get('extraction') or {}).get('type_id')=='M21']
        active_lines=[];m21_ev=[]
        for f,scoped_items in m21_files:
            for rec in (f.get('extraction') or {}).get('records') or []:
                rf={k:v for k,v in (rec.get('fields') or {}).items() if v in scoped_items and anchored(f,v)}
                status_val=str((rf.get('账户状态') or {}).get('value',''))
                if any(w in status_val for w in ('结清','销户','关闭')):continue
                org=str((rf.get('授信机构') or {}).get('value','')).strip()
                biz=str((rf.get('业务类别') or {}).get('value','')).strip()
                lim=str((rf.get('授信金额') or {}).get('value','')).strip()
                bal=str((rf.get('余额') or {}).get('value','')).strip()
                due=str((rf.get('到期日期') or {}).get('value','')).strip()
                if not any((org,lim,bal)):continue
                seg=' '.join(x for x in (org,biz,f'额度{lim}' if lim else '',f'余额{bal}' if bal else '',f'到期{due}' if due else '') if x)
                active_lines.append(seg)
                for k in ('授信机构','业务类别','授信金额','余额','到期日期'):
                    if rf.get(k):
                        orig=rf[k]
                        m21_ev.append({**orig,'filename':orig.get('filename') or f.get('name',''),'file_id':orig.get('file_id') or f.get('id'),
                                       'review_hint':'据企业征信报告未结清记录整理，请与行内台账核对时点、循环额度及余额','source_fields':[orig]})
        if active_lines:
            dedup_lines=list(dict.fromkeys(active_lines))[:10]
            text='；'.join(dedup_lines)+'。（据企业征信报告未结清记录整理，请与行内台账核对时点、循环额度及用信余额后再确认合计）'
            put('借款人实际授信明细及合计',text,m21_ev)
    guarantees=selected({'M29'},{'保证人','担保人','担保方式','担保范围','担保责任方式'})
    if guarantees:
        names=texts([i for i in guarantees if i['field'] in {'保证人','担保人'}])
        text=('担保材料列示'+ '、'.join(names)+'。' if names else '已提供担保材料。')+'需核实保证范围、授权决议及担保手续，保证人征信、涉诉和偿付能力仍需独立调查。'
        put('风险防控措施',text,guarantees)
    if bits or product:
        put('风险分析','应重点核实应收款回收、合同履约和回款周期对还款的影响；现有材料未完成征信、涉诉及担保能力核验，不作风险已排除的结论。',evidence+services)
    return warnings


def missing_display(key,item,task):
    """Rendering text explains what is unresolved without pretending it is a fact."""
    if item.get('source')=='conflict':return '材料存在差异，待核对'
    if key.startswith('is_') or key in {'自有','租赁'}:return '□'
    if re.fullmatch(r'(?:主要股东|股权比例)[1-6]',key):return '—'
    if key in {'主办调查人','协办调查人','授信综述_年','授信综述_月','授信综述_日'}:return '____'
    if key in {'授信金额','授信结论期限','授信结论利率','授信结论担保方式','还款方式','详细用信条件'}:return '待调查人确认'
    if item.get('gap'):
        # Narrow numeric cells cannot fit full diagnostic sentences. The review
        # screen and evidence appendix retain reasons and matching source files.
        return {'missing_material':'未提供','processing_incomplete':'处理未完成',
                'pending_classification':'待分类','extraction_empty':'待抽取',
                'subject_unverified':'待核主体','unfilled_evidence':'待核填充',
                'manual_required':'待调查','conflict':'有差异'}.get(item['gap'].get('status'),'待核实')
    if any(s in key for s in ('征信','涉诉')):
        diligence=task.get('尽调材料状态') or task.get('diligence') or {}
        rule=next((r for r in diligence.get('requirements',[]) if r['id']==('litigation' if '涉诉' in key and '征信' not in key else 'credit_risk')),None)
        if rule:return {'missing':'未提供对应查询结果','processing_failed':'已上传，处理未完成','pending_classification':'已上传，待确认材料类型','partial':'已识别部分，待核对完整性','unverified':'已识别，主体或业务口径待确认','complete':'已识别，待核对本栏主体与期间','mismatch':'材料主体不一致，待确认'}.get(rule['status'],'待核对查询结果')
        return '查询结果及处理状态待核对'
    if key in {'不良嗜好情况','履历背景情况','从事本行业年限','行业分析','特殊证照'}:return '待调查核实'
    if key=='员工人数':return '待核人员及期间'
    if key in {'资金需求测算及还款来源分析','资金需求测算'}:return '待补资金需求测算及还款依据'
    if key.endswith(('（本期）','（上期）','（上两期）')):return '待核口径'
    return '待核实'
