"""Conservative, evidence-bound draft advice. No model or external calls.

No bank approval thresholds are invented here. Accounting anomalies are
review triggers; missing or conflicting evidence cannot become an approval.
"""
import asyncio
import hashlib
import unicodedata
import json
import re
from datetime import datetime, timezone

from .validation import number
from .report_logic import subject_key

ASSESSMENT_FIELD = '__credit_assessment'
MANAGED_FIELDS = {ASSESSMENT_FIELD, '资产负债率', '流动比率', '速动比率', '主要财务科目', '风险分析'}
FINANCIAL_NAMES = ('资产总计', '负债合计', '流动资产合计', '流动负债合计', '存货', '营业收入', '净利润')
_CORE_VERIFIED_FIELDS = {'申请人名称','统一社会信用代码','申请授信额度','借款人征信情况及不良记录','借款人涉诉情况', *FINANCIAL_NAMES}

def _norm_compare(s):
    return ''.join(c for c in unicodedata.normalize('NFKC',str(s or '')) if not c.isspace() and not unicodedata.category(c).startswith('P')).casefold()

def _matches_evidence(key,actual,evidence):
    if key in {*FINANCIAL_NAMES,'申请授信额度'}:
        a,b=number(actual),number(evidence)
        if a is not None and b is not None:return a==b
        clean=lambda v: re.sub(r'[\s,，]', '',unicodedata.normalize('NFKC',str(v or ''))).casefold()
        return clean(actual)==clean(evidence)
    return _norm_compare(actual)==_norm_compare(evidence)



def relevant(key):
    names = ('申请人名称','统一社会信用代码','申请授信额度','授信用途','申请产品','期限','利率','担保',
             '对现金流的分析','资金需求测算','经营范围','主要产品','主营产品','经营模式','成立时间',
             '注册资本','企业性质','员工人数','经营地址','实际控制人','主要股东','股权比例',
             '营业额交叉检验','主要结算情况','关联企业','应收账款','供应商','客户','首贷','征信','涉诉','逾期')
    return any(n in key for n in (*names,*FINANCIAL_NAMES))


# Remove only the negated observation. Another clause may describe an actual risk.
RISK_TERM = r'(?:未结(?:案|诉讼|.{0,10}?纠纷)|涉诉|诉讼|逾期|失信|被执行|关注(?:类)?|代偿)'
NEGATED_RISK = re.compile(
    r'(?:未见|未发现|不存在|未发生|未涉及|未有|无|没有|未)(?:任何|相关|发生|当前)?'
    + RISK_TERM + r'(?:(?:、|及|和|或)' + RISK_TERM + r')*'
)


def credit_risk_terms(data, keys):
    terms = []
    for key in keys:
        value = data.get(key)
        if isinstance(value, str):
            text = NEGATED_RISK.sub('', value)
            terms.extend(re.findall(RISK_TERM, text))
    return list(dict.fromkeys(terms))


def update_assessment(task):
    fields = task['fields']
    inputs = {
        k: {'value': v.get('value', ''), 'source': v.get('source', '')}
        for k, v in fields.items()
        if relevant(k) and k not in MANAGED_FIELDS
    }
    requirements = task.get('diligence', {}).get('requirements', [])
    from .external_data import current_receipt
    external = current_receipt(task) or {}
    basis = {'version': 5, 'files': sorted((str(f.get('id') or ''),str(f.get('status') or ''),str((f.get('extraction') or {}).get('type_id') or '')) for f in task.get('files',[]) if not f.get('excluded') and f.get('role')!='reference_output' and f.get('duplicate_of') is None), 'fields': inputs, 'all_conflicts': sorted(k for k,v in fields.items() if v.get('source')=='conflict'), 'requirements': requirements,
             'identity': task.get('diligence', {}).get('identity_check'),
             'external': external, 'amount': task.get('amount_wan'),
             'credit_sources': [f.get('extraction') for f in task.get('files',[]) if not f.get('excluded') and (f.get('extraction') or {}).get('type_id') == 'M21']}
    digest = hashlib.sha256(json.dumps(basis, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    previous = task.get('credit_assessment') or {}
    if previous.get('input_hash') == digest:
        fields.update(previous.get('generated_fields', {}))
        return previous

    def item(name):
        return fields.get(name + '（本期）') or fields.get(name) or {}

    def numeric(name):
        row = item(name)
        if row.get('source') in {'conflict', 'missing', 'external_pending', 'not_applicable'}:
            return None
        return number(row.get('value', ''))

    def calculated(key, value, names):
        if key not in fields:
            return
        evidence = [e for n in names for e in item(n).get('evidence', [])]
        fields[key] = {'value': value or '', 'source': 'derived' if value else 'missing',
                       'evidence': evidence, 'readonly': True}

    assets, liabilities = numeric('资产总计'), numeric('负债合计')
    ca, cl, inventory = numeric('流动资产合计'), numeric('流动负债合计'), numeric('存货')
    calculated('资产负债率', f'{liabilities/assets*100:.2f}%' if assets is not None and assets > 0 and liabilities is not None else None,
               ['负债合计', '资产总计'])
    calculated('流动比率', f'{ca/cl:.2f}' if ca is not None and cl is not None and cl > 0 else None,
               ['流动资产合计', '流动负债合计'])
    calculated('速动比率', f'{(ca-inventory)/cl:.2f}' if ca is not None and inventory is not None and cl is not None and cl > 0 else None,
               ['流动资产合计', '存货', '流动负债合计'])
    financial = [f'{n}{numeric(n)}万元' for n in ('资产总计', '负债合计', '营业收入', '净利润') if numeric(n) is not None]
    calculated('主要财务科目', '当前报表口径：' + '，'.join(financial) + '；报表收入不等同于现金回款。' if financial else None,
               ['资产总计', '负债合计', '营业收入', '净利润'])

    states = {'missing':'未提供', 'partial':'不完整', 'unverified':'待核实', 'mismatch':'主体不一致',
              'processing_failed':'处理失败', 'pending_classification':'待分类'}
    gaps = [r['label'] + '（' + states.get(r['status'], '待核对') + '）' for r in requirements
            if r.get('level') == 'required' and r.get('status') != 'complete']
    conflicts = []
    if subject_key((fields.get('申请人名称') or {}).get('value') or task.get('company')) != subject_key(task.get('company')):
        conflicts.append('报告申请人名称与建档主体不一致')
    for key, row in fields.items():
        if row.get('source') == 'conflict':
            conflicts.append(key + '存在材料冲突')
        base_key=re.sub(r'（(?:本期|上期|上两期|上上期)）$','',key)
        if row.get('source') == 'manual' and base_key in _CORE_VERIFIED_FIELDS:
            from .report_provenance import flatten_evidence
            raw_evidence=row.get('evidence') or []
            evidence_values=[e.get('value') for e in raw_evidence if isinstance(e,dict) and e.get('value') is not None and str(e.get('value')).strip()]
            evidence_values += [e.get('value') for e in flatten_evidence(raw_evidence) if e.get('field') in {key,base_key,'期末数或本期数'} and e.get('value') is not None and str(e.get('value')).strip()]
            if not evidence_values and row.get('original_value'):evidence_values=[row['original_value']]
            if evidence_values and not any(_matches_evidence(base_key,row.get('value'),v) for v in evidence_values):
                conflicts.append(key + '人工修改值与原件存在差异，请补充核实依据（人工值与原始证据不同）')
    for key, label in [('申请授信额度', '申请额度'), ('授信用途_借款人申请', '授信用途'), ('期限_借款人申请', '授信期限')]:
        row = fields.get(key) or {}
        if not row.get('value', '').strip() or row.get('source') in {'missing', 'conflict'}:
            gaps.append(label + '待核实')
    # ED01 is a partial credit response. Receiving it is not proof that overdue,
    # litigation, guarantees and personal credit have been fully checked.
    credit = fields.get('借款人征信情况及不良记录') or {}
    if not credit.get('value', '').strip() or credit.get('source') in {'missing', 'external_pending'}:
        gaps.append('借款人征信结果不足')
    if external.get('mode') == 'intranet' and any(r.get('key') == 'credit' and r.get('status') == 'success' for r in external.get('results', [])):
        gaps.append('外数企业征信仅取得ED01节，完整逾期、负债及担保情况仍需核实')
    identity = task.get('diligence', {}).get('identity_check', {}).get('status')
    if identity != 'match':
        gaps.append('借款主体尚未核验一致')

    risks = []
    if identity == 'mismatch' or '报告申请人名称与建档主体不一致' in conflicts:
        risks.append('借款主体与原件或建档信息不一致，需核实身份')
    cautions = []
    for file in task.get('files', []):
        extraction = file.get('extraction') or {}
        if (file.get('excluded') or extraction.get('type_id') != 'M21' or file.get('role') == 'reference_output' or file.get('duplicate_of') is not None
                or file.get('status') not in {'extracted','needs_review'} or extraction.get('coverage',{}).get('complete') is False):continue
        # Exact current-period counters only. Never infer adverse credit from
        # a keyword, historical occurrence or ED01's unvalidated schema.
        if not any(i.get('field') in {'主体名称','企业名称','申请人名称','借款人名称','被查询企业名称'} and subject_key(i.get('value')) == subject_key(task.get('company')) for i in extraction.get('fields', [])):continue
        for row in extraction.get('fields', []):
            if row.get('field') in {'当前逾期金额','当前逾期余额','当前逾期账户数','当前逾期期数'}:
                value = number(row.get('value'))
                if value is not None and value > 0:
                    risks.append(f"已取得征信材料记载{row['field']}为{row['value']}，需核实当前逾期及处置情况")
            if row.get('field') == '逾期金额':
                value = number(row.get('value'))
                if value is not None and value > 0:
                    risks.append(f"征信材料记载逾期金额{row['value']}，需核实所属期间、当前状态及处置情况")
            if (row.get('field') == '五级分类' and row.get('value') in {'次级','可疑','损失'}) or (row.get('field') == '账户状态' and row.get('value') in {'逾期','呆账','垫款','损失','不良'}):
                risks.append(f"征信材料记载{row['field']}为{row['value']}，需核实相关账户风险")
    if external.get('mode') in {'dify_mock', 'dify_workflow'}:
        sources = {
            'credit': ('借款人征信情况及不良记录', '借款人对外担保具体情况', '借款人涉诉情况'),
            'personal_credit': ('个人征信情况', '个人实际负债', '个人对外担保', '个人涉诉'),
        }
        for rec in external.get('results', []):
            data = rec.get('data')
            if rec.get('status') != 'success' or not isinstance(data, dict):
                continue
            terms = credit_risk_terms(data, sources.get(rec.get('key'), ()))
            if terms:
                risks.append(f"{rec['label']}外数提及{'、'.join(terms)}，需核实具体事实")
    if assets is not None and liabilities is not None and assets >= 0 and liabilities > assets:
        risks.append(f'负债合计{liabilities}万元高于资产总计{assets}万元，需重点核实偿债能力')
    profit = numeric('净利润')
    if profit is not None and profit < 0:
        risks.append(f'当前报表净利润为{profit}万元，经营亏损，需核实持续还款来源')
    if ca is not None and cl is not None and ca >= 0 and cl > ca:
        if cl > ca * 2:risks.append(f'流动负债{cl}万元高于流动资产{ca}万元的两倍，流动性风险需核实')
        else:cautions.append(f'流动负债{cl}万元高于流动资产{ca}万元（流动比率{ca/cl:.2f}），存在一定短期偿债压力，建议结合行业特征、现金流及还款安排审慎核定')
    if any(numeric(n) is not None and numeric(n) < 0 for n in ('资产总计', '负债合计', '流动资产合计', '流动负债合计', '存货')):
        conflicts.append('资产或负债等基础财务科目出现负数，须核实口径')
    if assets is None or liabilities is None:
        gaps.append('资产、负债数据不足，暂无法计算资产负债率')
    if not (fields.get('对现金流的分析') or {}).get('value', '').strip():
        gaps.append('现金流及还款来源证据不足')
    gaps, conflicts = list(dict.fromkeys(gaps)), list(dict.fromkeys(conflicts))
    if risks:
        status, title = 'risk_review', '暂不建议批准授信（需先核实重大风险）'
    elif gaps or conflicts:
        status, title = 'insufficient', '建议暂缓审批（核心资料待补齐核实）'
    elif cautions:
        status, title = 'conditional', '建议有条件同意授信（落实担保并关注短期偿债）'
    else:
        status, title = 'review_ready', '建议同意授信（基本面与资料符合审查要求）'
    lines = ['初步授信建议：' + title + '。']
    amount = (fields.get('申请授信额度') or {}).get('value') or task.get('amount_wan')
    if amount:
        lines.append(f'本次申请额度：{amount}万元；申请额度不等同于建议或批准额度。')
    if financial:
        lines.append('当前依据：' + '，'.join(financial) + '。')
    if risks:
        lines.append('风险事项：' + '；'.join(risks) + '。')
    if cautions:
        lines.append('风险关注：' + '；'.join(cautions) + '。')
    if status == 'insufficient':lines.append('暂时无法作出完整授信判断。')
    if conflicts:
        lines.append('证据差异：' + '；'.join(conflicts) + '。')
    if gaps:
        lines.append('待补充或核实：' + '；'.join(gaps) + '。')
    lines.append('本建议依据当前已取得材料和查询结果形成，仅供调查人及业务审查参考，不作为授信审批依据。')
    text = '\n'.join(lines)
    if '风险分析' in fields:
        detail = [line for line in lines if line.startswith(('当前依据：','风险事项：','风险关注：','证据差异：','待补充或核实：'))]
        fields['风险分析'] = {'value':'\n'.join(detail) or '当前资料未触发已实现的财务风险检查；仍须完成征信、涉诉和还款来源核验，不代表无风险。',
                            'source':'derived','evidence':[], 'readonly':True}
    result = {'mode':'rule', 'status': status, 'title': title, 'text': text, 'hard_risks': risks, 'cautions': cautions, 'risks': risks+cautions, 'gaps': gaps,
              'conflicts': conflicts, 'input_hash': digest, 'updated_at': datetime.now(timezone.utc).isoformat(),
              'changed': bool(previous and previous.get('text') != text)}
    if previous.get('mode') == 'llm' or previous.get('ai_stale'):
        result.update(ai_stale=True, ai_stale_reason='纳入材料或报告字段已更新，可点击「重新智能评估」生成最新综合判断')
    task['credit_assessment'] = result
    fields[ASSESSMENT_FIELD] = {'value': text, 'source': 'derived', 'evidence': [], 'readonly': True}
    result['generated_fields'] = {k:fields[k] for k in MANAGED_FIELDS if k in fields}
    return result


ASSESSMENT_SYSTEM_PROMPT = '''你是中国商业银行资深普惠小微授信主审官。请基于JSON中的尽调材料、财务报表与查询信息，直接给出鲜明、果断、有理有据的授信审查意见（不要含糊打太极）。
1. 行业与商业模式：先根据经营范围、主营产品、经营模式及上下游判断其所属行业与商业模式（涵盖中国全行业，如现结高周转餐饮零售、项目结算工程集成、生产制造科技、商贸流通物流、专业服务、涉农等），按行业规律解读指标。
2. 财务对比纪律：比较上期与本期营收、净利润时，必须先核对利润表/资产负债表所属日期跨度（例如上期为全年12个月、本期仅为1-9月），应换算年化或月均口径判断，严禁把未满整年的本期数直接与上期全年对比误判为大幅下滑。
3. 明确表态（四选一，直说态度）：
   - review_ready：基本面稳健、还款来源与担保缓释充分，title以「建议同意授信」开头（可带建议额度/期限，如「建议同意授信（200万元·12个月）」）；
   - conditional：整体可做但需落实具体前置条件或关注局部弱点，title以「建议有条件同意授信」开头；
   - risk_review：存在重大信用、涉诉、亏损或偿债红线，title以「暂不建议批准授信」开头；
   - insufficient：核心财报或征信缺失无法判断，title以「建议暂缓审批」开头。
4. 严谨边界：只依据提供的事实数据，不编造数字或合同；不评价交易对手名称的用词风格，不臆测“疑似测试/演示数据”；输出中不出现“模拟外数”“测试挡板”等字样。
只输出JSON对象：status为review_ready/conditional/risk_review/insufficient之一；title为14-30字鲜明表态标题；industry_profile为一句话行业与模式画像；summary为180-320字主审综合意见（先亮结论再说核心依据、行业特征与风控要点）；strengths、risk_points、conditions为简洁字符串数组，分别最多3、3、3条，每条不带末尾句号。'''

_PAYLOAD_TERMS = ('申请人名称','成立时间','注册资本','企业性质','经营范围','主要产品','主营产品','经营模式','员工人数',
                  '经营地址','实际控制人','主要股东','股权比例','关联企业','申请产品','申请授信额度','期限_借款人申请',
                  '利率_借款人申请','担保','授信用途','续贷','资产负债表日期','利润表日期','资产总计','负债合计',
                  '流动资产合计','流动负债合计','存货','应收账款','营业收入','净利润','资产负债率','流动比率','速动比率',
                  '现金流','营业额交叉检验','主要结算情况','资金需求测算','首贷','征信','涉诉','实际授信','客户','供应商')


def _mask_sensitive(value):
    text=str(value or '')[:1200]
    text=re.sub(r'【本地模拟外数[^】]*】','',text)
    text=re.sub(r'(?:^|(?<=[；。：\n]))模拟[：:]\s*','',text)
    text=re.sub(r'(?<!\d)(?:\d{17}[\dXx]|\d{15})(?!\d)','[身份证已脱敏]',text)
    text=re.sub(r'(?<!\d)1[3-9]\d{9}(?!\d)','[手机号已脱敏]',text)
    return text.strip()


def build_assessment_payload(task):
    rule=update_assessment(task)
    fields={k:_mask_sensitive(v.get('value')) for k,v in task.get('fields',{}).items()
            if any(term in k for term in _PAYLOAD_TERMS) and v.get('source') not in {'missing','not_applicable','conflict','external_pending'} and str(v.get('value') or '').strip()}
    files=[f for f in task.get('files',[]) if not f.get('excluded') and f.get('role')!='reference_output' and f.get('duplicate_of') is None]
    kinds={}
    for f in files:
        kind=str((f.get('extraction') or {}).get('type_id') or '未分类')
        kinds[kind]=kinds.get(kind,0)+1
    from .external_data import current_receipt
    external=current_receipt(task) or {}
    return {'fields':fields,'rule':{key:[_mask_sensitive(x) for x in rule.get(key,[])] for key in ('hard_risks','cautions','conflicts','gaps')},
            'identity_status':(task.get('diligence',{}).get('identity_check') or {}).get('status'),
            'materials':{'count':len(files),'types':kinds},'external_queried':external.get('mode','disabled')!='disabled'}


def _external_model_blocked(task, settings):
    return task.get('block_external_model') is True


async def run_llm_assessment(task, clients):
    from .clients import strict_json
    previous = task.get('credit_assessment') or {}
    checked = update_assessment(task)
    if previous.get('mode') == 'llm' and checked.get('mode') == 'llm' and not checked.get('ai_stale'):
        result = {**checked, 'reused': True}
        task['credit_assessment'] = result
        return result
    # Rebuild deterministic guard before invoking the model.
    task.pop('credit_assessment',None)
    rule=update_assessment(task)
    payload=build_assessment_payload(task)
    settings=clients.settings
    try:
        if _external_model_blocked(task,settings):raise ValueError('external_model_requires_synthetic_data')
        raw=await asyncio.wait_for(clients.model(ASSESSMENT_SYSTEM_PROMPT,json.dumps(payload,ensure_ascii=False),
                                                timeout=min(30,settings.model_timeout),attempts=1),timeout=min(30,settings.model_timeout))
        data=strict_json(raw) if isinstance(raw,str) else raw
        if not isinstance(data,dict) or data.get('status') not in {'review_ready','conditional','risk_review','insufficient'} or not isinstance(data.get('summary'),str) or not data['summary'].strip():raise ValueError('invalid_model_assessment')
        def array(key, limit):
            value=data.get(key,[])
            if not isinstance(value,list) or any(not isinstance(v,str) for v in value):raise ValueError('invalid_model_assessment')
            return [_mask_sensitive(v.strip()).rstrip('。；;')[:300] for v in value[:limit] if v.strip()]
        strengths,model_risks,conditions=array('strengths',3),array('risk_points',4),array('conditions',4)
        status=data['status']; title=_mask_sensitive(data.get('title') if isinstance(data.get('title'),str) else '').rstrip('。；;')[:40]
        summary=_mask_sensitive(data['summary'])
        identity=(task.get('diligence',{}).get('identity_check') or {}).get('status')
        if rule['hard_risks'] or identity!='match':
            status='risk_review'; title='暂不建议批准授信（需先核实重大风险）'
            summary=rule['text']
        elif (rule['gaps'] or rule['conflicts']) and status=='review_ready':
            if any('征信结果不足' in x or '资产、负债数据不足' in x for x in rule['gaps']):
                status='insufficient';title='建议暂缓审批（核心资料待补齐核实）'
            else:status='conditional';title='建议有条件同意授信（待落实核心核查）'
        if not title:title={'review_ready':'建议同意授信','conditional':'建议有条件同意授信','risk_review':'暂不建议批准授信','insufficient':'建议暂缓审批'}[status]
        text='初步授信建议：'+title+'。\n'+summary
        if conditions:text+='\n建议落实条件：'+'；'.join(conditions)+'。'
        text+='\n（以上由智能授信审查基于当前已纳入资料生成，供审贷参考）'
        result={**rule,'mode':'llm','model_id':getattr(settings,'model_id',''),'status':status,'title':title,'text':text,
                'industry_profile':_mask_sensitive(data.get('industry_profile') if isinstance(data.get('industry_profile'),str) else '')[:200],
                'strengths':strengths,'conditions':conditions,'risks':list(dict.fromkeys(rule['hard_risks']+rule['cautions']+model_risks)),
                'ai_stale':False,'updated_at':datetime.now(timezone.utc).isoformat(),'changed':True}
        task['fields'][ASSESSMENT_FIELD]={'value':text,'source':'derived','evidence':[],'readonly':True}
        if '风险分析' in task['fields']:
            task['fields']['风险分析']={'value':text,'source':'derived','evidence':[],'readonly':True}
        result['generated_fields']={k:task['fields'][k] for k in MANAGED_FIELDS if k in task['fields']}
        task['credit_assessment']=result
        return result
    except Exception as exc:
        rule['fallback_reason']='external_model_requires_synthetic_data' if str(exc)=='external_model_requires_synthetic_data' else 'model_unavailable_or_invalid'
        rule['ai_stale']=False
        task['credit_assessment']=rule
        return rule
