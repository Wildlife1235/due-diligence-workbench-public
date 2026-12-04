"""Keep presence, processing, evidence and report placement distinct."""
import json
from pathlib import Path
import re
from .business import classify_hint
from .report_provenance import flatten_evidence
from .report_text import source_title

REQUIREMENTS=json.loads((Path(__file__).with_name('assets')/'report_requirements.json').read_text())

_NOISE_WARNING_PATTERNS=(
    r'^期限为月数[，,]按原文提取[。.]?$',
    r'当前文本为.*描述性段落.*未包含',
    r'未包含(?:企业名称|统一社会信用代码|成立日期|法定代表人|注册地址)',
    r'缺乏.*无法构成有效.*记录',
    r'不符合.*完整结构要求.*无法提取有效记录',
    r'材料(?:中仅包含|内容为).*(?:利率数值列表|分行/支行名称).*缺乏',
    r'故无法提取有效记录',
    r'^原文证据不匹配，已拒绝字段：',
    r'^已将有原文依据的模型补抽字段直接填入报告草稿',
    r'^模型补抽候选需核对原件并人工确认',
    r'^空白模板占位值已拒绝：',
    r'^同一原文位置被重复输出',
    r'^没有识别到有原文证据的有效字段',
    r'^核心必有字段缺失（',
    r'^解析缺页',
    r'^第\d+块抽取未完成：',
    r'故留空',
    r'(?i)schema',
    r'故不抽取(?:任何)?记录',
    r'故无记录生成',
    r'无法构建(?:完整|符合)',
    r'仅包含(?:证书)?封面/?封底',
    r'仅包含(?:证书编号|无效字符)',
    r'blocks中仅包含',
    r'提供的\s*blocks\s*内容主要为[^。\n]*(?:清单|附页)',
    r'金额无法识别，保留为空',
    r'非自然人签字页.*无正文',
    r'仅包含.*平面图',
    r'无法生成有效记录',
    r'对应字段值为\s*null',
    r'故对应字段置空',
    r'未在meta中统一提取',
    r'关键元数据在当前提供的文本片段中缺失',
    r'未包含.*业务信息',
)
_FINANCIAL_STRUCTURAL_HINTS=('币种未注明', '表头不全', '报表口径', '单体/合并口径', '平衡校验')
_BANK_FIELDS=('主要结算情况', '对现金流的分析')
_FINANCIAL_SUMMARY_FIELDS=('主要财务科目', '资产负债率', '流动比率', '速动比率', '对现金流的分析', '营业额交叉检验')

_OPTIONAL_BALANCE={'预收款项','短期私人借款','其他流动资产','其他短期债务','非流动负债合计','其他资产合计','其他负债合计','其他经营资产','其他非经营资产'}
_OPTIONAL_PROFIT={'营业税金及附加','营业费用','资产减值损失','加：公允价值变动收益','投资收益','加：营业外收入','减：营业外支出','减：所得税'}
_OPTIONAL_GUARANTEE={'担保对象','担保期限','风险描述','本行担保金额','他行担保金额','其他或有负债'}

def optional_empty_reason(task,fields,key):
    def val(k):
        f=fields.get(k) or {}
        return str(f.get('value') or '').strip() if f.get('source') not in {'conflict','not_applicable'} else ''
    if val(key):return ''
    if re.fullmatch(r'(?:主要股东|股权比例)[2-6]',key):
        from decimal import Decimal, InvalidOperation
        ratios=[]
        for i in range(7):
            suffix=str(i) if i else ''
            raw=val('股权比例'+suffix)
            if raw:
                if not val('主要股东'+suffix):return ''
                try:ratios.append(Decimal(raw.strip().rstrip('%％')))
                except InvalidOperation:return ''
        if ratios and Decimal('99.9')<=sum(ratios)<=Decimal('100.1'):
            return '已有股东持股合计已达 100%，本行为模板预留空行'
    if re.fullmatch(r'(?:与借款人有实质经营的关联企业客户名称|与借款人或实际控制人关系|经营情况简述|与借款人关联交易情况)[13]',key):
        mode=(task.get('external_data') or {}).get('mode')
        prev=val('与借款人有实质经营的关联企业客户名称')
        if (mode and mode!='disabled') or prev:return '当前未发现更多实质关联企业，本行为模板预留空行'
    if key=='流动资金循环贷款':
        product=val('申请产品')
        if product and '流动资金循环贷款' not in product and not re.search(r'[、，,;/＋+]|组合|多产品',product):
            return '单一授信产品无需填写多产品分项拆分'
    if key in _OPTIONAL_GUARANTEE:
        statement=val('借款人对外担保具体情况')+' '+val('借款人征信情况及不良记录')
        files=task.get('files') or []
        if re.search(r'无对外担保|未提供对外保证|对外担保为0|无担保',statement) and not any(not f.get('excluded') and (f.get('extraction') or {}).get('type_id')=='M23' for f in files):
            return '征信/外数显示无对外担保，本栏暂无发生额'
    match=re.fullmatch(r'(.+)（(本期|上期|上两期)）',key)
    if match:
        subject,period=match.groups()
        core=('资产总计','负债合计') if subject in _OPTIONAL_BALANCE else ('营业收入','净利润') if subject in _OPTIONAL_PROFIT else ()
        if core and all(val(k+'（'+period+'）') for k in core):return '原财务报表本期间未列示该明细科目或发生额为 0'
    return ''


def field_gaps(task,fields):
    requirements=REQUIREMENTS[task['template']]
    files=[f for f in task.get('files',[]) if not f.get('excluded') and f.get('role')!='reference_output' and f.get('duplicate_of') is None]
    for key,field in fields.items():
        field.pop('gap',None)
        if field.get('value') and field.get('source')!='conflict':continue
        rule=requirements.get(key,{})
        matching=[]
        for f in files:
            tid=(f.get('extraction') or {}).get('type_id') or f.get('requested_type')
            if tid in rule.get('types',[]):matching.append(f)
            elif tid in {None,'auto'} and classify_hint(f.get('name','')).get('type_id') in rule.get('types',[]):matching.append(f)
        reason=rule.get('check','需确认原件证据与对应栏位')
        if field.get('source')=='conflict':status,label='conflict','证据存在差异'
        elif rule.get('manual'):status,label='manual_required','待调查人填写或确认'
        elif not matching and any(f.get('status')=='needs_classification' or (f.get('extraction') or {}).get('type_id')=='M99' for f in files):
            status,label='pending_classification','存在待分类材料，暂不能确认缺料'
        elif not matching:status,label='missing_material','未发现对应材料'
        elif any(f.get('status')=='needs_classification' for f in matching):status,label='pending_classification','已上传，待确认类型'
        elif any(f.get('status') in {'failed','interrupted','queued','retry_queued','parsing','classifying','extracting'} or
                 (f.get('extraction') or {}).get('coverage',{}).get('complete') is False for f in matching):status,label='processing_incomplete','已上传，处理未完成'
        elif not any((f.get('extraction') or {}).get('fields') for f in matching):status,label='extraction_empty','已上传，尚未识别到所需内容'
        elif any((f.get('subject_check') or {}).get('status') in {'mismatch','unverified','unknown'} for f in matching):status,label='subject_unverified','已识别，主体关系待确认'
        else:status,label='unfilled_evidence','有相关材料，本栏证据或填充规则待核对'
        field['gap']={'status':status,'label':label,'reason':reason,'files':[{'id':f.get('id'),'name':f.get('name')} for f in matching]}
        optional=optional_empty_reason(task,fields,key) if field.get('source')=='missing' else ''
        if optional:field['gap'].update(optional_empty=True,optional_reason=optional)
    return fields


def attach_field_review_alerts(task, fields):
    """Attach field-relevant original-file warnings onto Step 03 report fields."""
    files=[f for f in task.get('files',[]) if not f.get('excluded') and f.get('role')!='reference_output' and f.get('duplicate_of') is None]
    by_id={}
    by_name={}
    for f in files:
        fid=str(f.get('id') or '')
        pid=str((f.get('parsed') or {}).get('file_id') or '')
        if fid:by_id[fid]=f
        if pid:by_id[pid]=f
        if f.get('name'):by_name.setdefault(f['name'],[]).append(f)

    def resolve_file(item):
        fid=str(item.get('file_id') or item.get('id') or '')
        if fid and fid in by_id:return by_id[fid]
        fname=item.get('filename') or item.get('name') or ''
        matches=by_name.get(fname) or []
        return matches[0] if len(matches)==1 else None

    def is_noise(msg):
        return any(re.search(pat,msg) for pat in _NOISE_WARNING_PATTERNS)

    fin_bad=[c for c in (task.get('financial_checks') or []) if c.get('status')=='conflict']
    def asset_ocr_risk(f, warning):
        ext=f.get('extraction') or {}
        if ext.get('type_id') not in {'M02','M06','M27'} or not re.search(r'乱码|OCR识别错误',str(warning),re.I):return False
        if re.search(r'二维码|附图|平面图',str(warning)):return False
        from .material_routes import SUBJECTS, controller_names, items_of, values, asset_record_groups
        controllers=controller_names(task) if task.get('company') else set()
        items=items_of(ext)
        owners=values(items,SUBJECTS[ext['type_id']])
        if owners and controllers and not (owners & controllers):return False
        groups=asset_record_groups(ext,ext['type_id'],controllers) if controllers else []
        valid=any(any(re.search(r'地址|坐落|面积|权证|证号|房产类型|共有情况|用途|车牌|型号',str(i.get('field',''))) for i in group) for group in groups)
        if valid and not re.search(r'主页|首页|权利内容页|登记页',str(warning)):return False
        return True

    for key,field in fields.items():
        field.pop('review_alerts',None)
        field.pop('alert_acked',None)
        ack=(task.get('acknowledged_alerts') or {}).get(key)
        acked=isinstance(ack,dict) and str(ack.get('value') or '') == str(field.get('value') or '')
        if acked: field['alert_acked']=True
        src_kind=field.get('source')
        if key == '实际控制人主要资产明细' and src_kind == 'missing':
            alerts=[]
            for f in files:
                ext=f.get('extraction') or {}
                if ext.get('type_id') not in {'M02','M06','M27'}:continue
                if any(asset_ocr_risk(f,w) for w in ext.get('warnings',[])):
                    alerts.append({'level':'warn','filename':source_title(f.get('name','')), 'file_id':str(f.get('id','')), 'message':'资产证明存在识别乱码，无法确认有效资产明细，请核对原件。'})
            if alerts and not acked:field['review_alerts']=alerts[:4]
            continue
        if src_kind in {'not_applicable','manual','user_input','missing'}:
            continue
        alerts=[]
        seen=set()
        def push(level,filename,message,file_id=''):
            msg=str(message or '').strip()
            if not msg or (acked and level=='warn'):return
            sig=(level,msg) if level=='info' else (level,filename,msg)
            if sig in seen or len(alerts)>=4:return
            seen.add(sig)
            entry={'level':level,'filename':filename,'message':msg}
            if file_id:entry['file_id']=str(file_id)
            alerts.append(entry)

        if field.get('review_hint'):
            push('info','计算口径',field['review_hint'])

        base_key=re.sub(r'（(?:本期|上期|上两期|上上期)）$','',key)
        is_fin_field=(key.endswith(('（本期）','（上期）','（上两期）','（上上期）')) or key in _FINANCIAL_SUMMARY_FIELDS)
        is_bank_field=(key in _BANK_FIELDS or key.startswith('主要结算情况'))

        raw_ev=field.get('evidence') or []
        leaves=list(flatten_evidence(raw_ev))
        linked_files={}
        src_fields=set()
        for item in [*(raw_ev if isinstance(raw_ev,list) else []),*leaves]:
            if not isinstance(item,dict):continue
            fobj=resolve_file(item)
            fname=source_title(fobj['name']) if fobj else source_title(item.get('filename') or '来源材料')
            fid=fobj.get('id','') if fobj else item.get('file_id','')
            if fobj:linked_files[str(fobj.get('id'))]=fobj
            if item.get('field'):src_fields.add(str(item['field']))
            if item.get('review_hint'):
                push('info',fname,item['review_hint'],fid)
            if item.get('subject_assumed'):
                push('info',fname,'来源材料原件未填写编制单位，已默认按本客户纳入；如非本客户请返回 02 步点击「舍弃」',fid)
            if src_kind=='material' and item.get('source')=='model_supplement':
                push('info',fname,'本栏位由模型对照原件补抽填入，请核对右侧原件高亮',fid)

        # Target tokens used to verify a file-level warning actually concerns THIS report slot.
        match_tokens={t for t in ({base_key,key} | src_fields) if t and len(t)>=2 and t not in {'企业名称','申请人名称','公司名称','报表名称','报表期间','单位','币种','报表口径','资料名称','资料类型'}}

        for fobj in linked_files.values():
            ext=fobj.get('extraction') or {}
            if ext.get('subject_assumed') and any(item.get('subject_assumed') for item in [*(raw_ev if isinstance(raw_ev,list) else []), *leaves] if isinstance(item,dict)):
                push('info',source_title(fobj.get('name','')),'来源材料原件未填写编制单位，已默认按本客户纳入；如非本客户请返回 02 步点击「舍弃」',fobj.get('id',''))
            cov=ext.get('coverage') or {}
            fname=source_title(fobj.get('name',''))
            fid=fobj.get('id','')
            if cov.get('complete') is False or ext.get('failed_chunks') or cov.get('failed_pages'):
                push('warn',fname,'来源材料存在未完整识别页或批次，本栏位信息可能不完整',fid)
            missing_anchors=ext.get('missing_anchors') or []
            if missing_anchors:
                push('warn',fname,'来源材料缺少核心必有锚点（'+'、'.join(missing_anchors)+'），请核对原件',fid)
            def exempt_conflict(cfield):
                if ext.get('type_id') == 'M09' and cfield == '持证人':return True
                if ext.get('type_id') != 'M50' or cfield not in {'证照名称','证照编号'}:return False
                name=fobj.get('name','')
                if '营业执照' in name and '许可' in name:return True
                names=set()
                for record in ext.get('records') or []:
                    value=(record.get('fields') or {}).get('证照名称') if isinstance(record,dict) else None
                    if isinstance(value,dict):value=value.get('value')
                    if value:names.add(str(value))
                return len(names)>1
            for conf in ext.get('conflicts') or []:
                cfield=str(conf.get('field') or '')
                if exempt_conflict(cfield):continue
                if ext.get('type_id') in {'M10','M12','M18'} and cfield in {'发票号码','开票或交易日期','收款人或销售方','用能地址'}:continue
                if cfield and (cfield in match_tokens):
                    push('warn',fname,f'原件字段「{cfield}」跨页存在不同值，请核对原件',fid)
            if is_bank_field:
                for bw in (fobj.get('business_checks') or {}).get('warnings') or []:
                    push('warn',fname,bw,fid)
            for w in ext.get('warnings') or []:
                wstr=str(w or '').strip()
                if not wstr or is_noise(wstr):continue
                if key=='实际控制人主要资产明细' and ext.get('type_id') in {'M02','M06','M27'} and field.get('value') and re.search(r'未抽取到|未提取到|未提取|未找到',wstr) and re.search(r'封面|封底|标题|法律声明|附图|平面图|二维码',wstr) and not re.search(r'主页|首页|权利内容页|登记页',wstr):continue
                if ext.get('type_id') in {'M02','M06','M27'} and re.search(r'乱码|OCR识别错误',wstr,re.I) and not asset_ocr_risk(fobj,wstr):continue
                # A chunk's missing-field note is obsolete when the adopted value
                # has direct evidence for that same field from this file.
                supported={str(i.get('field')) for i in leaves if isinstance(i,dict) and resolve_file(i) is fobj and i.get('value') and i.get('evidence')}
                if ext.get('type_id') == 'M50' and any(wstr.startswith(prefix) and field_name in supported for prefix,field_name in (('未找到明确的持证主体名称原文','持证主体'),('未找到明确的发证机关原文','发证机关'))):continue
                if ext.get('type_id') == 'M50':
                    if wstr.startswith('未找到明确的有效起始日和有效截止日原文') and '有效截止日' in supported:
                        wstr='已识别有效截止日，部分文本未识别有效起始日，请核对证照有效期。'
                    elif wstr.startswith('未找到明确的许可条件和证照状态原文') and '许可条件' in supported:
                        wstr='已识别许可条件，部分文本未识别证照状态，请核对原件。'
                if (ext.get('type_id') == 'M01' and wstr == '未找到明确的合同主体（甲方、乙方等）信息'
                        and any(re.search(r'(?:blocks|文本).{0,15}(?:主要为|仅包含).{0,15}(?:明细|清单|附页)', str(note), re.I)
                                for note in ext.get('warnings', []))):continue
                if ext.get('type_id') in {'M10','M12','M18'} and re.search(r'共有字段出现冲突[：:]\s*(发票号码|开票或交易日期|收款人或销售方|用能地址)\s*$', wstr):continue
                conflict_warning=re.search(r'共有字段出现冲突[：:]\s*(持证人|证照名称|证照编号)\s*$',wstr)
                if conflict_warning and exempt_conflict(conflict_warning.group(1)):continue
                direct_hit=any(tok in wstr for tok in match_tokens)
                fin_hit=is_fin_field and ext.get('type_id') in {'M39','M22'} and any(h in wstr for h in _FINANCIAL_STRUCTURAL_HINTS)
                if direct_hit or fin_hit:
                    push('warn',fname,wstr,fid)

        if fin_bad and any(key.startswith(prefix) for prefix in ('资产总计','负债合计','所有者权益合计','资产负债率')):
            for chk in fin_bad:
                push('warn','财务报表',f"{chk.get('period','')} 资产负债平衡校验不通过（差额 {chk.get('difference_wan','')} 万元），请核对原表")

        if alerts:
            field['review_alerts']=alerts
    return fields
