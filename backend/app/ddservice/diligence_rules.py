"""Template-led due-diligence material and report readiness rules.

The historical Dify YAML used a fixed nine-type checklist.  This module keeps
that intent, but expresses it as evidence groups tied to the report sections.
Missing evidence is reported explicitly instead of pretending that every
uploaded file is equally important or that OCR success means due diligence is
complete.
"""
from collections import defaultdict
from pathlib import Path
import unicodedata

from .business import REGISTRY
from .template_report import mapping_for


TYPE_NAMES = {row['type_id']: row['canonical_name'] for row in REGISTRY}

# This is the list embedded in the historical YAML.  It is retained as source
# provenance, not treated as a sufficient formal package: that list omitted
# the credit application, credit report and on-site evidence.
YAML_BASELINE_TYPES = ('M02', 'M06', 'M08', 'M05', 'M03', 'M07', 'M04', 'M39', 'M01')

OPERATING_EVIDENCE = ('M01', 'M11', 'M12', 'M16', 'M17', 'M18', 'M19', 'M20', 'M26', 'M36', 'M38')

BASE_REQUIREMENTS = (
    {
        'id': 'borrower_identity', 'label': '借款主体与经营资格', 'level': 'required',
        'any': ('M03', 'M35'), 'sections': ('授信综述', '借款人申请授信情况', '借款人基本情况'),
        'reason': '确认申请企业、统一社会信用代码、法人、成立时间、经营范围和经营地址。',
    },
    {
        'id': 'governance', 'label': '股权、章程与实际控制人', 'level': 'required',
        'any': ('M04', 'M35'), 'sections': ('借款人基本情况',),
        'reason': '确认股东、持股比例、实际控制人以及章程异常事项。',
    },
    {
        'id': 'credit_request', 'label': '本次授信申请方案', 'level': 'required',
        'any': ('M31',), 'sections': ('授信综述', '借款人申请授信情况', '授信结论'),
        'reason': '区分申请金额、期限、用途、利率、担保方式与最终审批结论。',
    },
    {
        'id': 'controller_identity', 'label': '实际控制人身份证明', 'level': 'required',
        'any': ('M05',), 'sections': ('借款人基本情况',),
        'reason': '核验实际控制人姓名、身份证号、年龄及身份一致性。',
    },
    {
        'id': 'financial_or_operating', 'label': '财务与真实经营证据', 'level': 'required',
        'any': ('M39',), 'at_least': (2, OPERATING_EVIDENCE),
        'sections': ('借款人经营情况', '借款人财务情况', '资金需求及还款来源'),
        'reason': '财务报表可直接形成财务栏位；没有规范财报时，至少用两类经营材料交叉证明收入与现金流。',
    },
    {
        'id': 'credit_risk', 'label': '征信及负债风险', 'level': 'required',
        'any': ('M21',), 'sections': ('借款人基本情况', '风险分析及风险防控'),
        'reason': '核验借款人和相关个人的授信余额、逾期、担保和账户状态；查询授权书不能代替征信结果。',
    },
    {
        'id': 'premises', 'label': '经营场所依据', 'level': 'conditional',
        'any': ('M07', 'M06', 'M27'), 'sections': ('借款人基本情况',),
        'reason': '根据自有或租赁情况证明经营地址、面积、租期和租金。',
    },
    {
        'id': 'family', 'label': '家庭与婚姻信息', 'level': 'conditional',
        'any': ('M08', 'M09'), 'sections': ('借款人基本情况', '担保能力分析'),
        'reason': '涉及家庭成员、共同财产、配偶担保或婚姻状态时需要。',
    },
    {
        'id': 'guarantee', 'label': '担保与抵押依据', 'level': 'conditional',
        'any': ('M23', 'M27', 'M29', 'M30', 'M44', 'M45', 'M46', 'M59'), 'sections': ('担保能力分析', '风险分析及风险防控', '授信结论'),
        'reason': '出现保证、抵押、质押或对外担保时，核验权属、金额、期限和限制。',
    },
    {
        'id': 'onsite', 'label': '现场调查影像', 'level': 'conditional',
        'any': ('M51', 'M52'), 'filename_tokens': ('现场', '厂房', '仓库', '仓储', '生产', '经营场所'),
        'sections': ('现场调查照片',),
        'reason': '用于报告最后一页的生产、仓储和厂房等现场照片。',
    },
)

BASE_REQUIREMENTS += tuple(dict(id=ident,label=label,level=level,any=types,sections=sections,reason=reason)
    for ident,label,level,types,sections,reason in (
    ('litigation','司法及公共风险查询','required',('M49','M61'),('借款人涉诉情况',),'核对查询主体、日期、范围及结果；征信授权不能代替司法查询。'),
    ('tax','税票及经营交叉验证','conditional',('M10','M12','M16','M18','M38','M65'),('营业额交叉检验',),'按收入期间核对税票、水电、合同及流水，区分实缴与申报。'),
    ('employment','用工及人数依据','conditional',('M36','M53'),('员工人数',),'按企业/门店及统计期间核验人数，不跨月份简单累加。'),
    ('accounts','账户及收付记录','conditional',('M11','M17','M37','M54','M66'),('主要结算情况',),'开户资料只证明账户；收支汇总仍需对应期间的完整流水。'),
    ('detailed_finance','财务审计及科目明细','conditional',('M15','M22','M40','M41','M42','M43','M62'),('主要财务科目',),'核对账龄、存货、审计意见、往来及资产明细的期间和单位。'),
    ('licenses','行业许可及环保','conditional',('M13','M14','M50','M63','M64'),('特殊证照',),'根据行业和项目确认适用许可、有效期及许可范围。'),
    ('related','股权与关联企业','conditional',('M48','M57'),('股权架构图','关联企业情况'),'核验关系、持股与关联交易；不能把关联方财务并入借款人。'),
    ('repayment','用途与还款测算依据','conditional',('M24','M25','M26','M55','M58'),('资金需求及还款来源',),'测算应注明事实、预测、假设、期间和计算依据。'),
    ('industry','行业及调查记录','conditional',('M52','M56'),('行业分析',),'使用注明来源和日期的行业资料及调查记录。'),
))


def _file_type(file):
    return (file.get('extraction') or {}).get('type_id') or (file.get('requested_type') if file.get('requested_type')!='auto' else None)


def _usable(file):
    extraction = file.get('extraction') or {}
    return bool(extraction.get('fields')) and extraction.get('business_field_count', 1) > 0


def _complete(file):
    extraction = file.get('extraction') or {}
    return (_usable(file) and (extraction.get('coverage') or {}).get('complete') is True
            and not extraction.get('failed_chunks') and not (file.get('parsed') or {}).get('failed_units')
            and file.get('status') not in {'failed','interrupted','needs_classification'}
            and (file.get('subject_check') or {}).get('status') not in {'mismatch','unverified','unknown'})


def _matches_filename(file, tokens):
    stem = Path(file.get('name', '')).stem
    return any(token in stem for token in tokens)


def _company_key(value):
    """Normalize typography only; abbreviations are not the same company."""
    from .report_logic import subject_key
    return subject_key(value)


def _subject_names(file):
    fields=(file.get('extraction') or {}).get('fields', [])
    names=[]
    for item in fields:
        if item.get('field') in {'申请人名称','公司名称','企业名称'} and item.get('value'):
            names.append(str(item['value']).strip())
    return list(dict.fromkeys(names))


def _satisfies(requirement, types, files, complete=False):
    selected = {tid for tid, members in types.items() if any((_complete(f) if complete else _usable(f)) for f in members)}
    any_types = set(requirement.get('any', ()))
    if any_types and selected & any_types:
        return True
    count_rule = requirement.get('at_least')
    if count_rule:
        count, candidates = count_rule
        if len(selected & set(candidates)) >= count:
            return True
    tokens = requirement.get('filename_tokens', ())
    if tokens and any(_matches_filename(f, tokens) and (_complete(f) if complete else f.get('status') not in {'failed', 'interrupted'}) for f in files):
        return True
    return False


def assess_case(task, fields=None):
    """Return a user-facing evidence checklist and report field coverage."""
    files = [f for f in task.get('files', []) if not f.get('excluded') and f.get('role')!='reference_output' and f.get('duplicate_of') is None]
    by_type = defaultdict(list)
    for file in files:
        from .material_routes import iter_extractions
        for data in iter_extractions(file):
            tid = data.get('type_id') or _file_type(file)
            if tid:
                # Evaluate each subtype's own extraction and coverage.
                if ((file.get('extraction') or {}).get('type_id') == 'MIX_PERSONAL'
                        and ((file.get('extraction') or {}).get('coverage') or {}).get('complete') is False):
                    data = {**data, 'coverage': {**data.get('coverage', {}), 'complete': False}}
                by_type[tid].append({**file, 'extraction': data})

    from .external_data import current_receipt
    ext_receipt = current_receipt(task) or {}
    ext_dify = ext_receipt.get('mode') in {'dify_workflow', 'dify_mock'}
    ext_results = {r.get('key'): r for r in ext_receipt.get('results', []) if isinstance(r, dict)} if ext_dify else {}
    ext_credit_data = (ext_results.get('credit') or {}).get('data') if (ext_results.get('credit') or {}).get('status') == 'success' else None
    ext_per_ok = (ext_results.get('personal_credit') or {}).get('status') == 'success' and bool((ext_results.get('personal_credit') or {}).get('data'))

    requirements = []
    for rule in BASE_REQUIREMENTS:
        usable = _satisfies(rule, by_type, files)
        complete = _satisfies(rule, by_type, files, complete=True)
        matching = []
        accepted = set(rule.get('any', ()))
        if rule.get('at_least'):
            accepted.update(rule['at_least'][1])
        for tid in accepted:
            matching.extend(f for f in by_type.get(tid, []))
        if rule.get('filename_tokens'):
            matching.extend(f for f in files if _matches_filename(f, rule['filename_tokens']) and f not in matching)
        # A filename is a presence hint, never proof of a material's type or contents.
        for f in files:
            if not _file_type(f) and f not in matching:
                from .business import classify_hint
                if classify_hint(f.get('name','')).get('type_id') in accepted:matching.append(f)
        status = 'complete' if complete else 'partial' if usable else 'missing'
        if matching and not usable:
            status='pending_classification' if any(f.get('status')=='needs_classification' for f in matching) else 'processing_failed'
        elif usable and not complete and any((f.get('subject_check') or {}).get('status') in {'mismatch','unverified','unknown'} for f in matching):
            status='unverified'
        extra_files = []
        if ext_dify and isinstance(ext_credit_data, dict):
            if rule['id'] == 'litigation' and status != 'complete' and str(ext_credit_data.get('借款人涉诉情况') or '').strip():
                status = 'complete'
                extra_files.append('外数查询凭证.json（涉诉查询）')
            elif rule['id'] == 'credit_risk' and status != 'complete' and str(ext_credit_data.get('借款人征信情况及不良记录') or '').strip():
                status = 'complete' if (ext_per_ok or usable) else 'partial'
                extra_files.append('外数查询凭证.json（征信查询）')
        requirements.append({
            **{k: v for k, v in rule.items() if k not in {'any', 'at_least', 'filename_tokens'}},
            'status': status,
            'files': list(dict.fromkeys([*(f.get('name','') for f in matching), *extra_files])),
            'file_states':[{'id':f.get('id'),'name':f.get('name'),'status':f.get('status'),'error':f.get('error')} for f in matching],
            'accepted_types': [TYPE_NAMES.get(t, t) for t in rule.get('any', ())],
            'alternative_count': rule.get('at_least', (None,))[0],
            'alternative_types': [TYPE_NAMES.get(t, t) for t in rule.get('at_least', (0, ()))[1]],
        })

    # The entry name is only a claim until borrower identity material confirms it.
    claimed=task.get('company','').strip();claimed_key=_company_key(claimed)
    anchors=[f for f in files if _file_type(f) in {'M03','M35'} and _usable(f)]
    named=[(f,name) for f in anchors for name in _subject_names(f)]
    matched=[f for f,name in named if _company_key(name)==claimed_key]
    # A case may legitimately include a guarantor company's licence.  Once a
    # borrower licence matches the entered customer, other-company anchors are
    # assessed per file as related/unrelated instead of invalidating the case.
    mismatched=[] if matched else [{'file':f.get('name',''),'name':name} for f,name in named if _company_key(name)!=claimed_key]
    identity=next(r for r in requirements if r['id']=='borrower_identity')
    if mismatched:
        identity['status']='mismatch';identity['files']=list(dict.fromkeys(x['file'] for x in mismatched))
    elif matched:
        identity['status']='complete' if all(_complete(f) for f in matched) else 'partial'
        identity['files']=list(dict.fromkeys(f.get('name','') for f in matched))
    else:
        # Retain the uploaded-but-failed identity material and its diagnostic state.
        if named:identity['status']='unverified'
    identity_check={
        'status':'mismatch' if mismatched else 'match' if matched else 'missing',
        'claimed_name':claimed,
        'matched_files':list(dict.fromkeys(f.get('name','') for f in matched)),
        'mismatches':mismatched,
    }

    required = [r for r in requirements if r['level'] == 'required']
    missing_required = [r for r in required if r['status'] in {'missing','mismatch'}]
    partial_required = [r for r in required if r['status'] not in {'complete','missing','mismatch'}]
    field_values = fields if fields is not None else task.get('fields', {})
    mapping = mapping_for(task.get('template', 'template2'))
    filled = sum(bool((field_values.get(key) or {}).get('value', '').strip()) for key in mapping)
    conflicts = sum((field_values.get(key) or {}).get('source') == 'conflict' for key in mapping)
    coverage = {
        'total': len(mapping), 'filled': filled, 'missing': len(mapping) - filled,
        'conflicts': conflicts, 'percent': round(filled / len(mapping) * 100, 1) if mapping else 0,
    }
    critical=('统一社会信用代码','授信用途_借款人申请','期限_借款人申请','利率_借款人申请','借款人征信情况及不良记录','借款人涉诉情况')
    unresolved=[k for k in critical if k in mapping and not str((field_values.get(k) or {}).get('value','')).strip()]
    def unresolved_file(f):
        if _complete(f):return False
        ext=f.get('extraction') or {}; coverage=ext.get('coverage') or {}
        # A successfully archived auxiliary item need not have structured fields.
        archived = (_file_type(f) in {'M34','M51'} and f.get('status') in {'extracted','needs_review'}
                    and coverage.get('complete') is True and not ext.get('failed_chunks')
                    and not (f.get('parsed') or {}).get('failed_units') and not f.get('error')
                    and (f.get('subject_check') or {}).get('status') not in {'mismatch','unverified','unknown'})
        return not archived
    unresolved_files=[f.get('name','') for f in files if unresolved_file(f)]
    return {
        'source': 'historical_yaml_plus_template_rules',
        'yaml_baseline_types': [TYPE_NAMES[t] for t in YAML_BASELINE_TYPES],
        'requirements': requirements,
        'missing_required': [r['label'] for r in missing_required],
        'partial_required': [r['label'] for r in partial_required],
        'identity_check': identity_check,
        'draft_ready': identity_check['status']=='match' and any(_usable(f) for f in files),
        'formal_ready': not missing_required and not partial_required and conflicts == 0 and not unresolved and not unresolved_files,
        'unresolved_fields':unresolved,'unresolved_files':unresolved_files,
        'readiness_note':'材料及关键字段检查通过后仍需调查人核对；不代表授信审批通过',
        'field_coverage': coverage,
    }


def checklist_preview():
    """Static upload guidance; runtime assessment adds actual status and files."""
    return [{
        'label': r['label'], 'level': r['level'], 'reason': r['reason'],
        'accepted_types': [TYPE_NAMES.get(t, t) for t in r.get('any', ())],
        'alternative_count': r.get('at_least', (None,))[0],
        'alternative_types': [TYPE_NAMES.get(t, t) for t in r.get('at_least', (0, ()))[1]],
    } for r in BASE_REQUIREMENTS]
