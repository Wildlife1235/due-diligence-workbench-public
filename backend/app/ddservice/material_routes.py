"""39 material contracts -> evidence-bound report positions. No YAML execution.

All fields receive a disposition. Template fields are an allowlist, never selected
by a global suffix/name search. Repeated records remain in the evidence dossier.
"""
from collections import defaultdict
import re
from .business import REGISTRY
from .report_logic import compact, subject_key
from .field_contracts import PERSON_NAME_FIELDS, is_valid_person_name
from .template_report import mapping_for
from .validation import financial_candidates, number
from .report_quality import supplement, canonical_value, comparison_key, compose_prose, is_application
from .report_text import material_excerpt

VERSION = 'material-routing-20261004.1'
# Alternatives are ordered by semantic equivalence across the three templates.
SECTIONS = {
 'M01': ('经营模式','主要产品及经营模式'),
 'M02': ('实际控制人主要资产明细',),
 'M03': ('经营证照',),
 'M04': (),
 'M05': (),
 'M06': ('实际控制人主要资产明细',),
 'M07': ('经营模式','主要产品及经营模式'),
 'M08': ('主要家庭成员',),
 'M09': ('主要家庭成员',),
 'M10': ('营业额交叉检验','对销售收入真实性的调查和判断'),
 'M11': ('主要结算情况','对现金流的分析','财务经营状况整体评价'),
 'M12': ('营业额交叉检验','对销售收入真实性的调查和判断'),
 'M13': ('环评情况','特殊证照'),
 'M14': ('环保手续（是否符合绿色信贷）','特殊证照'),
 'M15': ('主要财务科目','风险分析'),
 'M16': ('营业额交叉检验','对销售收入真实性的调查和判断'),
 'M17': ('主要结算情况','对现金流的分析','财务经营状况整体评价'),
 'M18': ('营业额交叉检验','对销售收入真实性的调查和判断'),
 'M19': ('营业额交叉检验','对销售收入真实性的调查和判断'),
 'M20': ('营业额交叉检验','对销售收入真实性的调查和判断'),
 'M21': ('借款人征信情况及不良记录',),
 'M22': ('对现金流的分析','财务经营状况整体评价'),
 'M23': ('借款人对外担保具体情况','其他或有负债'),
 'M24': ('资金需求测算及还款来源分析','资金需求测算'),
 'M25': ('资金需求测算及还款来源分析','资金需求测算'),
 'M26': ('主要产品','主要产品及经营模式'),
 'M27': ('实际控制人主要资产明细',),
 'M28': ('借款人实际授信明细及合计','风险分析'),
 'M29': ('风险防控措施',),
 'M30': ('风险防控措施',),
 'M31': (),
 'M32': ('详细用信条件',),
 'M33': ('履历背景情况',),
 'M34': ('详细用信条件',),
 'M35': ('经营模式','主要产品及经营模式'),
 'M36': ('经营模式','主要产品及经营模式'),
 'M37': ('主要结算情况','对现金流的分析','财务经营状况整体评价'),
 'M38': ('营业额交叉检验','对销售收入真实性的调查和判断'),
 'M39': (),
}
# Only these type + source-field combinations may fill scalar report cells.
DIRECT = {
 'M03': {k:k for k in ('法人代表','统一社会信用代码','申请人名称','成立时间','注册资本','经营范围','企业性质','经营地址')},
 'M04': {'公司名称':'申请人名称','统一社会信用代码':'统一社会信用代码','住所':'经营地址','注册资本':'注册资本','经营范围':'经营范围','法定代表人':'法人代表'},
 'M07': {'租赁期限':'租期','建筑面积':'建筑面积','用地面积':'用地面积'},
 'M31': {'申请事项':'申请产品','期限':'期限_借款人申请','利率':'利率_借款人申请','用途':'授信用途_借款人申请','担保方式':'担保方式_借款人申请','最终等级':'信用等级','实际控制人':'实际控制人'},
 'M35': {'企业名称':'申请人名称','统一社会信用代码':'统一社会信用代码','成立日期':'成立时间','法定代表人':'法人代表','经营地址':'经营地址','经营范围':'经营范围','主营业务':'主要产品','企业性质':'企业性质','员工人数':'员工人数'},
 'M36': {'人数':'员工人数'},
}
SUBJECTS = {
 'M01':('甲方','乙方'), 'M02':('车辆所有人',), 'M03':('申请人名称',),
 'M04':('公司名称',), 'M05':('姓名',), 'M06':('产权人',), 'M07':('承租人',),
 'M08':('户主','户主姓名','成员姓名'), 'M09':('男方姓名','女方姓名','持证人'),
 'M10':('taxpayer',), 'M11':('account_name',), 'M12':('付款人或购买方',),
 'M13':('建设单位',), 'M14':('企业名称',), 'M15':('企业名称',), 'M16':('企业名称',),
 'M17':('本方户名',), 'M18':('购买方名称','销售方名称'), 'M19':('企业名称',),
 'M20':('企业名称',), 'M21':('主体名称',), 'M22':('企业名称',), 'M23':('担保人',),
 'M24':('项目单位',), 'M25':('企业名称',), 'M26':('企业名称',),
 'M27':('权利人',), 'M28':('借款人',), 'M29':('债务人',), 'M30':('付款人',),
 'M31':('申请人或借款人','客户名称'), 'M32':('授权人或被查询主体',),
 'M33':('人员姓名',), 'M34':('人员姓名',), 'M35':('企业名称',),
 'M36':('企业名称',), 'M37':('账户名称',), 'M38':('纳税人名称',), 'M39':('企业名称',),
}
PERSONAL = {'M02','M05','M06','M08','M09','M27','M33','M34'}
NAMES = {r['type_id']:r['canonical_name'] for r in REGISTRY}
for _row in REGISTRY:
    if 'routing' in _row:
        SECTIONS[_row['type_id']]=tuple(_row['routing']['sections'])
        SUBJECTS[_row['type_id']]=tuple(_row['routing']['subjects'])


def route_catalog():
    return [{'id':r['type_id'],'name':r['canonical_name'],
             'fields':r['source_config']['meta']+r['source_config']['records'],
             'direct':DIRECT.get(r['type_id'],{}), 'sections':list(SECTIONS[r['type_id']]),
             'subject_fields':list(SUBJECTS[r['type_id']]),
             'templates':{c:[k for k in dict.fromkeys([*DIRECT.get(r['type_id'],{}).values(),*SECTIONS[r['type_id']]]) if k in mapping_for(c)] for c in ('template2','puhui','template3')},
             'unmapped_policy':'保存在证据清单；无对应栏位或主体不明时不强行填表'} for r in REGISTRY]


def items_of(data,include_unmapped=False):
    return [i for i in data.get('fields',[]) if isinstance(i,dict) and i.get('field') and str(i.get('value','')).strip() and (include_unmapped or not i.get('unmapped_schema_field')) and (include_unmapped or i.get('field') not in PERSON_NAME_FIELDS or is_valid_person_name(i.get('value')))]


def iter_extractions(file):
    data = file.get('extraction') or {}
    return data.get('sub_extractions', []) if data.get('type_id') == 'MIX_PERSONAL' else [data]


def values(items,names):
    return {subject_key(i['value']) for i in items if i['field'] in names and i.get('value')}


def latest_payroll_count(data,items):
    """Only complete native rows can support a derived headcount; model/OCR may omit people."""
    if data.get('reader') not in {'native-payroll-v1','native-payroll-pdf-v1'}:return None
    def marker(item):
        return (item.get('field'),compact(item.get('value')),item.get('page'),item.get('block_id'))
    allowed={marker(i) for i in items};periods={}
    for segment in data.get('segments') or []:
        period=(segment.get('meta') or {}).get('统计期间')
        if not period or marker(period) not in allowed:continue
        match=re.search(r'(\d{4})\D{0,3}(\d{1,2})',str(period.get('value','')))
        if not match:continue
        rank=(int(match.group(1)),int(match.group(2)))
        group=periods.setdefault(rank,{'period':period,'names':{}})
        for record in segment.get('records') or []:
            name=(record.get('fields') or {}).get('员工姓名')
            if name and marker(name) in allowed and compact(name.get('value')):
                group['names'].setdefault(compact(name['value']),name)
    if not periods:return None
    group=periods[max(periods)]
    if not group['names']:return None
    sources=[group['period'],*group['names'].values()]
    period=str(group['period']['value']);count=len(group['names'])
    return {'field':'人数','value':str(count),'evidence':f'{period}工资表共识别{count}名员工（按员工姓名去重）',
            'page':group['period'].get('page'),'block_id':group['period'].get('block_id'),
            'source_fields':sources,'derivation':'latest_payroll_distinct_employee_names'}


def controller_names(task):
    """Person roles need borrower-scoped evidence; filename is never a role proof."""
    result=set()
    for f in task.get('files',[]):
        d=f.get('extraction') or {};items=items_of(d)
        if (f.get('excluded') or f.get('role')=='reference_output' or f.get('duplicate_of') is not None
            or f.get('status') in {'failed','interrupted'} or d.get('coverage',{}).get('complete') is False):continue
        if f.get('subject_role')=='controller' and d.get('type_id') in {'M05','M33'}:
            names=values(items,('姓名','人员姓名'))
            if len(names)==1:result.update(names)
        if not subject_key(task['company']) in values(items,SUBJECTS.get(d.get('type_id'),())):continue
        for rec in d.get('records',[]):
            fields=rec.get('fields',{})
            if compact(fields.get('是否实际控制人',{}).get('value')) in {'是','实际控制人'}:
                name=fields.get('股东名称',{}).get('value')
                if is_valid_person_name(name):result.add(compact(name))
        result.update(values(items,('实际控制人',)))
    return result


def asset_record_groups(data, tid, controllers):
    """Only propagate an owner across records sharing a verified page/block."""
    groups=defaultdict(list)
    for index,rec in enumerate(data.get('records') or []):
        items=[i for i in (rec.get('fields') or {}).values() if isinstance(i,dict)]
        locations={(i.get('block_id'),i.get('page')) for i in items if i.get('block_id') or i.get('page')}
        if len(locations)==1:
            block,page=next(iter(locations)); location=block or ('page:'+str(page))
            key=(rec.get('chunk'),location)
        else:
            key=('individual',index)
        groups[key].append(items)
    output=[]
    for records in groups.values():
        all_items=[i for rec in records for i in rec]
        owners=values(all_items,SUBJECTS[tid])
        if owners and owners <= controllers:
            output.append(all_items)
        else:
            for rec in records:
                row_owners=values(rec,SUBJECTS[tid])
                if row_owners and row_owners <= controllers:output.append(rec)
    return output


def eligible(task,tid,items,controllers):
    names=values(items,SUBJECTS.get(tid,()))
    if tid in PERSONAL:return bool(names & controllers)
    return subject_key(task['company']) in names


def routing_dispositions(task,receipts,fields):
    """Account for every verified fact, including unsupported schema fields."""
    from .report_provenance import flatten_evidence
    def identity(item):
        return tuple(str(item.get(k,'')) for k in ('field','value','page','block_id','file_id','filename','evidence','start','end'))
    alerts=[]
    for file,receipt in zip(task.get('files',[]),receipts):
        routes=defaultdict(set)
        for route in receipt['routes']:
            for item in flatten_evidence(route['evidence']):routes[identity(item)].add(route['target'])
        facts={identity(i):i for i in items_of(file.get('extraction') or {},True)}
        entries=[]
        blocked=receipt.get('reason','')
        for marker,item in facts.items():
            targets=sorted(routes.get(marker,()))
            if targets:
                conflict=any(fields[k]['source']=='conflict' for k in targets)
                status='review' if conflict else 'report'
                reason='候选值冲突，需确认' if conflict else '作为该正文栏位的取值或来源依据'
            elif item.get('field') in PERSON_NAME_FIELDS and not is_valid_person_name(item.get('value')):
                status='review';reason='非自然人姓名已过滤，原文保留供人工核对'
            elif item.get('unmapped_schema_field'):
                status='review';reason='原文有依据，但尚无明确字段含义对应；已保留原文'
            elif any(word in blocked for word in ('未完整处理','主体或人员角色未确认','未分类','原件识别质量不足')):
                status='review';reason=blocked
            else:
                status='appendix';reason='当前模板无等义栏位，或主体、期间、汇总口径不适合该正文栏；保留在证据清单'
            entries.append({'field':item['field'],'value':item['value'],'page':item.get('page'),
                            'status':status,'targets':targets,'reason':reason})
        receipt['dispositions']=entries
        receipt['summary']={'recognized':len(entries),**{k:sum(e['status']==k for e in entries) for k in ('report','appendix','review')}}
        if entries and not receipt['summary']['report'] and not file.get('excluded') and file.get('role')!='reference_output' and file.get('duplicate_of') is None:
            alerts.append({'file_id':file.get('id'),'filename':file.get('name'),'recognized':len(entries),
                           'reason':blocked or '未取得可直接写入正文的等义字段，见逐字段去向'})
    task['mapping_alerts']=alerts


def compose_report(task):
    for file in task.get('files',[]):
        if file.get('extraction'):file['extraction']=supplement(file)
    allowed=mapping_for(task['template']);candidates=defaultdict(list);narratives=defaultdict(list)
    receipts=[];warnings=[];controllers=controller_names(task);shareholders=[]
    scoped_files=[]
    applications=[f for f in task.get('files',[]) if (f.get('extraction') or {}).get('type_id')=='M31'
                  and (f.get('extraction') or {}).get('coverage',{}).get('complete') is not False
                  and f.get('status') not in {'failed','interrupted'} and not f.get('excluded') and f.get('role')!='reference_output'
                  and f.get('duplicate_of') is None
                  and eligible(task,'M31',items_of(f['extraction']),controllers) and is_application(f,items_of(f['extraction']))]
    def add(target,item,filename,**extra):
        if target in allowed:
            candidates[target].append({**item,'filename':item.get('filename') or filename,**extra})
            return True
        return False
    work = []
    for original in task.get('files',[]):
        top = original.get('extraction') or {}
        receipt={'file_id':original.get('id'),'filename':original.get('name'),'type_id':top.get('type_id'),'routes':[],'held_fields':[], 'version':VERSION}
        receipts.append(receipt)
        for data in iter_extractions(original):
            if top.get('type_id') == 'MIX_PERSONAL':
                # An unresolved page must not make the whole file look complete.
                if top.get('coverage', {}).get('complete') is False:
                    data = {**data, 'coverage': {**data.get('coverage', {}), 'complete': False}}
                work.append(({**original, 'extraction':data}, receipt))
            else:
                work.append((original, receipt))
    for file,receipt in work:
        d=file.get('extraction') or {};tid=d.get('type_id');items=items_of(d)
        if tid == 'M08':
            from .extraction import _former_name_at
            blocks = {b.get('block_id'): b.get('text', '') for b in (file.get('parsed') or {}).get('blocks', [])}
            items = [i for i in items if not (i.get('field') == '成员姓名' and
                     _former_name_at(blocks.get(i.get('block_id'), ''), str(i.get('value', '')),
                                     int(i.get('evidence_start') or 0)))]

        if file.get('excluded'):
            receipt['reason']='已由操作人舍弃，不参与报告';continue
        if d.get('archive_kind') == 'source_quality_review':
            receipt['reason']='原件识别质量不足，候选值保留人工核对，不自动写入报告'
            receipt['held_fields']=items_of(d,True);continue
        if tid not in SECTIONS or tid=='M99' or file.get('role')=='reference_output' or file.get('duplicate_of') is not None:
            receipt['reason']='重复文件、成品参考或未分类材料，不参与回填';receipt['held_fields']=items_of(d,True);continue
        if d.get('coverage',{}).get('complete') is False or file.get('status') in {'failed','interrupted','needs_classification'}:
            receipt['reason']='材料未完整处理，不将部分识别当作完整事实';receipt['held_fields']=items_of(d,True);continue
        # Financial rows carry their own company/period/unit context.
        if tid=='M39':
            receipt['reason']='逐行按企业、期间、币种和报表口径回填财务表';receipt['held_fields']=items_of(d,True);continue
        scoped=eligible(task,tid,items,controllers)
        if not scoped:
            receipt['reason']='主体或人员角色未确认；原文保留在证据清单'
            receipt['held_fields']=items_of(d,True)
            warnings.append(file['name']+'：材料主体与借款人不一致或人员角色未确认，未自动回填')
            continue
        # A file containing multiple invoices/entities cannot use a global subject
        # to authorise every row. Route each extracted document independently.
        segments=d.get('segments') or []
        if len(segments)>1 and any(values(items_of({'fields':list(s.get('meta',{}).values())}),SUBJECTS[tid]) for s in segments):
            safe=[]
            for s in segments:
                context=list(s.get('meta',{}).values())
                context += [i for r in s.get('records',[]) for i in r.get('fields',{}).values()]
                if eligible(task,tid,context,controllers):
                    safe.extend(context)
                    block_ids={i.get('block_id') for i in context}
                    safe.extend(i for i in items if i.get('reader')=='explicit-label-v1' and i.get('block_id') in block_ids)
            items=[i for i in items if i in safe]
        # Asset certificates may bundle different owners on different pages.
        # A matching owner in one record does not authorise every other record.
        if tid in {'M02','M06','M27'} and d.get('records'):
            asset_groups=asset_record_groups(d,tid,controllers)
            safe=[i for group in asset_groups for i in group]
            items=[i for i in items if i in safe]
        used=set()
        def record(target,selected,mode):
            receipt['routes'].append({'target':target,'token':allowed[target],'mode':mode,'evidence':selected})
            used.update(id(i) for i in selected)
        for source,target in DIRECT.get(tid,{}).items():
            if tid=='M31' and source=='利率':
                from .report_quality import application_rates
                selected=application_rates(file,items)
                for item in selected:add(target,item,file['name'])
                if selected and target in allowed:record(target,selected,'application_rate')
                continue
            if tid=='M31' and applications and file not in applications and source in {'申请事项','期限','用途','担保方式','实际控制人'}:continue
            clean_name=re.sub(r'^M\d+_[^_]+__','',file['name'])
            if tid=='M31' and file not in applications and any(word in clean_name+' '.join(str(i['value']) for i in items if i['field'] in {'资料类型','资料名称'}) for word in ('审批','审查','调查报告')) and source in {'申请事项','期限','利率','用途','担保方式'}:continue
            derived=latest_payroll_count(d,items) if tid=='M36' and source=='人数' else None
            selected=[derived] if derived else [i for i in items if i['field']==source]
            if tid=='M36' and source=='人数' and not derived:
                selected=[i for i in selected if re.search(r'(?:员工|职工|在职|从业|合计|总)?人数\s*[：:]\s*'+re.escape(str(i['value'])),str(i.get('evidence','')))]
            for item in selected:add(target,item,file['name'],material_type=tid)
            if selected and target in allowed:record(target,selected,'latest_payroll_count' if derived else 'scalar')
        if tid=='M04':
            for rec in d.get('records',[]):
                pair=rec.get('fields',{})
                if pair.get('股东名称') and pair['股东名称'] in items:
                    shareholders.append((file,pair))
        if tid=='M05':
            for source,target in (('姓名','姓名'),('姓名','实际控制人'),('公民身份号码','身份证号'),('证件号码','身份证号'),('住址','家庭地址')):
                selected=[i for i in items if i['field']==source]
                for i in selected:add(target,i,file['name'])
                if selected and target in allowed:record(target,selected,'role_scoped')
        if tid=='M33':
            selected=[i for i in items if i['field']=='联系方式']
            for i in selected:add('联系方式',i,file['name'])
            if selected and '联系方式' in allowed:record('联系方式',selected,'role_scoped')
        if tid=='M07' and '租金' in allowed:
            selected=[i for i in items if i['field'] in {'月租金','年租金'}]
            if selected:
                text='；'.join(i['field']+'：'+str(i['value']) for i in selected)
                add('租金',{'field':'租金','value':text,'evidence':selected},file['name']);record('租金',selected,'labelled_amounts')
        # Body facts and source metadata are separate; notes carry the file identity.
        scoped_files.append((file,items))
        # These sections require business prose, not a dump of every unassigned field.
        target=next((k for k in SECTIONS[tid] if k in allowed),None) if tid not in {'M01','M03','M07','M11','M17','M18','M28','M29','M30','M36','M38'} else None
        summary_items=[i for i in items if id(i) not in used]
        if tid == 'M08':
            seen_people=set(); deduped=[]
            for item in summary_items:
                if item.get('field') in {'户主','户主姓名','成员姓名'}:
                    name=compact(item.get('value',''))
                    if name in seen_people:continue
                    seen_people.add(name)
                deduped.append(item)
            summary_items=deduped
        if tid in {'M02','M06','M27'} and not any(re.search(r'地址|坐落|面积|权证|证号|资产类型|房产类型|共有情况|用途|车牌|型号', str(i.get('field',''))) and str(i.get('value','')).strip() for i in summary_items):
            summary_items=[]
        if target and summary_items and tid in {'M02','M06','M27'} and d.get('records'):
            selected=[]
            for group in asset_groups:
                group=[i for i in summary_items if i in group]
                if not any(re.search(r'地址|坐落|面积|权证|证号|资产类型|房产类型|共有情况|用途|车牌|型号',str(i.get('field',''))) for i in group):continue
                text=material_excerpt(group)
                if text:narratives[target].append((text,group));selected.extend(group)
            if selected:record(target,selected,'evidence_summary')
            receipt['held_fields']=[i for i in items_of(d,True) if id(i) not in used]
            receipt['reason']='资产字段按原件页及已确认产权人汇总'
            continue
        if target and summary_items:
            from .report_quality import operating_evidence_excerpt
            business_text=operating_evidence_excerpt(tid,summary_items)
            if business_text:
                narratives[target].append((business_text,summary_items));record(target,summary_items,'evidence_summary')
                receipt['held_fields']=[i for i in items_of(d,True) if id(i) not in used]
                receipt['reason']='明细保留证据清单，正文仅说明该材料的证明范围'
                continue
            text=material_excerpt(summary_items)
            if text and len(text)<=650:
                narratives[target].append((text,summary_items));record(target,summary_items,'source_excerpt')
            elif text:
                warnings.append(file['name']+'：明细较长，正文仅显示索引，完整逐笔内容保留在证据清单')
                narratives[target].append((f"{NAMES[tid]}明细较多，需结合原始资料核对；未将流水或预测直接认定为营业收入。",summary_items))
                record(target,summary_items,'dossier_index')
        receipt['held_fields']=[i for i in items_of(d,True) if id(i) not in used]
        receipt['reason']='未映射字段保留供复核；模板无对应栏位不丢弃、不猜测'
    # Stable paired shareholder rows. Repeated evidence of the same pair must not
    # consume another slot; incompatible ratios remain conflicts for that person.
    shareholder_groups={}
    for file,pair in shareholders:
        name=compact(pair['股东名称']['value']);shareholder_groups.setdefault(name,[]).append((file,pair))
    for index,group in enumerate(shareholder_groups.values()):
        if index>=7:
            warnings.append('股东超出模板7行，剩余配对明细保留在证据清单');break
        suffix='' if index==0 else str(index)
        for file,pair in group:
            for source,target in (('股东名称','主要股东'),('出资比例','股权比例')):
                if source in pair:
                    add(target+suffix,pair[source],file['name'])
                    receipt=next(r for r in receipts if r['file_id']==file.get('id') and r['filename']==file.get('name'))
                    if target+suffix in allowed:receipt['routes'].append({'target':target+suffix,'token':allowed[target+suffix],'mode':'paired_shareholder','evidence':[pair[source]]})
    filtered={**task,'files':[f for f in task.get('files',[]) if not f.get('excluded') and f.get('role')!='reference_output' and f.get('duplicate_of') is None and (f.get('extraction') or {}).get('archive_kind') != 'source_quality_review' and (f.get('extraction') or {}).get('coverage',{}).get('complete') is not False and f.get('status') not in {'failed','interrupted'}]}
    finance,fw,checks=financial_candidates(filtered,allowed);warnings.extend(fw);task['financial_checks']=checks
    for key,found in finance.items():
        candidates[key].extend(found)
        for item in found:
            receipt=next((r for r in receipts if r['type_id']=='M39' and (r['filename']==item.get('filename') or r['file_id']==item.get('file_id'))),None)
            if receipt:receipt['routes'].append({'target':key,'token':allowed[key],'mode':'financial_period','evidence':[item]})
    fields={k:{'value':'','source':'missing','evidence':[]} for k in allowed}
    for key,items in candidates.items():
        if key not in fields:continue
        items=[{**i,'value':canonical_value(key,i),'raw_value':i.get('raw_value',i['value']),
                **({'normalization':'等值单位或中文数字规范化'} if canonical_value(key,i)!=i['value'] else {})} for i in items]
        distinct={comparison_key(key,i['value']):str(i['value']) for i in items}
        if '地址' in key and len(distinct)>1:
            longest=max(distinct,key=len)
            if all((value in longest and len(value)>=5) or longest.startswith(value) for value in distinct):
                distinct={longest:distinct[longest]}
        if (key=='成立时间' or '日期' in key) and len(distinct)>1:
            longest=max(distinct,key=len)
            if re.fullmatch(r'\d{4}-\d{2}(?:-\d{2})?',longest) and all(longest.startswith(value) for value in distinct):
                distinct={longest:distinct[longest]}
        # A unanimous registration licence can supersede an informal company
        # profile, but never a conflicting licence, charter, or other source.
        priority_keys = {'法人代表','统一社会信用代码','成立时间','注册资本','企业性质'}
        licence = [i for i in items if i.get('material_type') == 'M03']
        licence_values = {comparison_key(key, i['value']) for i in licence}
        preferred = None
        if key in priority_keys and len(licence_values) == 1 and len(distinct) > 1:
            chosen = next(iter(licence_values))
            differences = [i for i in items if comparison_key(key, i['value']) != chosen]
            if differences and all(i.get('material_type') == 'M35' for i in differences):
                preferred = next(i['value'] for i in licence if comparison_key(key, i['value']) == chosen)
        if preferred is not None:
            hint = '营业执照与企业简介记载不一致，已优先采用营业执照登记值，请核对是否发生过工商变更'
            fields[key]={'value':preferred,'source':'material','evidence':items,'review_hint':hint}
            warnings.append(key+'：'+hint)
        else:
            fields[key]={'value':next(iter(distinct.values())) if len(distinct)==1 else '',
                         'source':'material' if len(distinct)==1 else 'conflict','evidence':items}
            if len(distinct)==1 and any(i.get('review_hint') for i in items):fields[key]['review_hint']=next(i['review_hint'] for i in items if i.get('review_hint'))
            if len(distinct)>1:warnings.append(key+'：存在多个不同值，未按文件顺序或材料优先级覆盖')
    for key,parts in narratives.items():
        if key == '实际控制人主要资产明细':
            seen_addresses=set(); unique_parts=[]
            for text_part,ev in parts:
                address=next((str(i.get('value') or '') for i in ev if i.get('field') in {'房产地址','坐落','资产地址'} and i.get('value')),'')
                address=re.sub(r'[^\w\u4e00-\u9fff]','',address)
                if address and address in seen_addresses:continue
                if address:seen_addresses.add(address)
                unique_parts.append(text_part)
            text='\n'.join(dict.fromkeys(unique_parts))
        else:text='\n'.join(dict.fromkeys(p[0] for p in parts))
        if key == '实际控制人主要资产明细' and not re.search(r'购置原价|市场估价|评估价值',text):
            text+='（权属及坐落/面积据原件摘录，购置原价与市场估价待人工补充核实）'
        if len(text)>1800:
            text='相关材料明细较多，需结合原始资料核对。'
        previous=fields[key];evidence=previous['evidence']+[i for _,ev in parts for i in ev]
        if previous['source']=='conflict':
            fields[key]={**previous,'evidence':evidence}
            continue
        if previous['value']:text=previous['value']+'\n'+text
        fields[key]={'value':text,'source':'derived','evidence':evidence}
    for key,value in {'申请人名称':task['company'],'申请授信额度':task['amount_wan']}.items():
        if key in fields:
            old=fields[key];fields[key]={'value':value,'source':'user_input','evidence':old['evidence']}
    # Only a complete ruled shareholder table whose explicit ratios total 100%
    # can make spare template rows inapplicable. Never infer this from missing names.
    ratios=[];share_evidence=[]
    for group in shareholder_groups.values():
        found={number(str(pair.get('出资比例',{}).get('value','')).rstrip('%％')) for _,pair in group
               if pair.get('股东名称',{}).get('reader')=='ruled-shareholders-v2'}
        if len(found)!=1 or None in found:break
        ratios.extend(found)
        share_evidence.extend(i for _,pair in group for i in pair.values())
    if ratios and len(ratios)==len(shareholder_groups) and sum(ratios)==100:
        for index in range(len(ratios),7):
            for name in ('主要股东','股权比例'):
                key=name+('' if index==0 else str(index))
                if key in fields and not fields[key]['value'] and fields[key]['source']=='missing':
                    fields[key]={'value':'—','source':'not_applicable','evidence':share_evidence,
                                 'reason':'已识别股东表出资比例合计100%，此行为模板备用行'}
    # Cover/application facts and the final credit decision have distinct semantics.
    warnings.extend(compose_prose(filtered,fields,scoped_files))
    for key in ('经营地址','家庭地址','担保方式_借款人申请','授信用途_借款人申请','授信用途_授信综述','本次授信用途','担保方式_授信综述','申请人名称','授信单位'):
        if key in fields and fields[key].get('value'):
            fields[key]['value'] = re.sub(r'\s*\n\s*', '', fields[key]['value'])
    for key,field in fields.items():
        if not field['value'] or field['source'] not in {'derived','conflict'}:continue
        for receipt in receipts:
            ev=[i for i in field.get('evidence',[]) if i.get('filename')==receipt['filename']]
            if ev and not any(r['target']==key for r in receipt['routes']):
                receipt['routes'].append({'target':key,'token':allowed[key],'mode':'evidence_summary','evidence':ev})
    for receipt in receipts:
        routed=[original for route in receipt['routes'] for evidence in route['evidence']
                for original in evidence.get('source_fields',[evidence])]
        receipt['held_fields']=[i for i in receipt['held_fields'] if i not in routed]
        for route in receipt['routes']:
            route['status']=fields[route['target']]['source']
    routing_dispositions(task,receipts,fields)
    task['mapping_receipt']={'version':VERSION,'template':task['template'],'files':receipts,
                            'populated':sum(bool(v['value']) and v['source']!='not_applicable' for v in fields.values()),
                            'not_applicable':sum(v['source']=='not_applicable' for v in fields.values()),'total':len(fields)}
    return fields,list(dict.fromkeys(warnings))
