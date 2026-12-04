"""Canonical field names are schema driven; values still need exact source evidence."""
import re

# These fields denote a person, unlike ambiguous fields such as 客户名称/股东名称.
PERSON_NAME_FIELDS = frozenset({'实际控制人','法人代表','法定代表人','姓名','人员姓名','配偶姓名',
                                '男方姓名','女方姓名','持证人','户主','户主姓名','成员姓名'})
_NON_PERSON_NAMES = frozenset(('名称','姓名','名字','客户名称','企业名称','公司名称','申请人','借款人',
    '担保人','反担保人','保证人','股东','股东名称','实际控制人','实控人','法定代表人','法人代表',
    '法人','配偶','户主','自然人','个人','单位','主体','客户','无','未知','不详','待填写','未填写',
    '执行董事','董事长','副董事长','董事','总经理','副总经理','经理','监事','监事会主席',
    '财务负责人','法定代表','合伙人','执行事务合伙人','经办人','承办人','主办','负责人'))
_NON_PERSON_ACTION = re.compile(r'导入|导出|查询|选择|输入|点击|提交|填写|上传|保存|打印|信息|系统|页面|按钮|列表|明细')
_NON_PERSON_SUFFIX = re.compile(r'(?:公司|银行|分行|支行|事务所|中心|合作社|工作室|商行|经营部|厂|局|院)$')


def is_valid_person_name(value):
    if not isinstance(value, str) or '\n' in value or '\r' in value:
        return False
    name = re.sub(r'[^\S\r\n]+', '', value).strip(' ：:，,。；;、（）()【】[]')
    if not name or name in _NON_PERSON_NAMES or _NON_PERSON_ACTION.search(name) or _NON_PERSON_SUFFIX.search(name):
        return False
    if '·' in name:
        return bool(re.fullmatch(r'(?=.{2,15}$)[\u3400-\u9fff]{1,8}(?:·[\u3400-\u9fff]{1,8})+', name))
    return bool(re.fullmatch(r'[\u3400-\u9fff]{2,6}', name))


# Equivalent labels only. Broad labels such as 金额、名称、期限 stay ambiguous.
EQUIVALENT_LABELS=(
    {'法定代表人','法人代表'}, {'统一社会信用代码','社会信用代码'},
    {'企业名称','公司名称','申请人名称'}, {'证件号码','公民身份号码','身份证号码'},
    {'成立日期','成立时间'}, {'开户银行','bank_name'}, {'账户名称','account_name','本方户名'},
    {'纳税人识别号','tax_id'}, {'纳税人名称','taxpayer'},
    {'出资比例','持股比例','股权比例'}, {'建筑面积','房屋建筑面积'},
    {'年租金','年度租金'}, {'月租金','每月租金'},
    {'企业性质','企业类型','公司类型','主体类型'},
    {'员工人数','现有人数','职工人数','在职人数'},
    {'联系方式','联系电话','手机号码','移动电话'},
    {'集团限额','集团授信限额'},
)

M31_SUBDOC_SCHEMAS={
    'rating':{
        'meta':['资料名称','资料类型','申请人或借款人','编制日期'],
        'records':['客户名称','信用评分','初评等级','复评等级','最终等级','评级日期'],
        'focus':'当前材料为客户信用评级表，仅提取主体名称、编制/评级日期、信用评分及初评/复评/最终等级；未列明字段留空。',
    },
    'pricing':{
        'meta':['资料名称','资料类型','申请人或借款人','编制日期','目标定价利率','审批利率'],
        'records':['客户名称','授信金额','期限','利率','担保方式'],
        'focus':'当前材料为贷款定价测算或定价审批表，严格区分目标定价利率与审批利率，不得将其当作申请执行利率；未列明字段留空。',
    },
    'approval':{
        'meta':['资料名称','资料类型','申请人或借款人','编制日期','审批利率','集团限额','实际控制人','还款方式'],
        'records':['客户名称','授信金额','期限','利率','担保方式','审批结论','附加条件'],
        'focus':'当前材料为授信审查或审批材料，提取借款主体、授信金额、期限、审批利率、担保方式、审批结论及集团限额（仅限集团整体限额，禁止用成员额度替代）；未列明字段留空。',
    },
    'application':{
        'meta':['资料名称','资料类型','申请人或借款人','编制日期','申请执行利率','申请金额','授信类型','还款方式','实际控制人'],
        'records':['申请事项','期限','利率','用途','还款来源','担保方式','客户名称'],
        'focus':'当前材料为授信/借款申请书，提取申请人、申请事项、申请金额、期限、申请执行利率、用途、还款来源、担保方式及实际控制人；空白占位符一律省略。',
    },
}

# Conservative L1 anchor groups per material type: each group is a set of acceptable
# synonymous/alternative anchor fields, at least one field per group must exist once
# extraction produced business fields. Sub-document variations stay safe.
CORE_ANCHOR_RULES={
    'M03':[('统一社会信用代码',),('申请人名称',)],
    'M05':[('姓名',),('公民身份号码','证件号码')],
    'M10':[('taxpayer',),('amount','type','cert_no')],
    'M18':[('发票号码',),('购买方名称','销售方名称','价税合计','金额合计','金额')],
    'M37':[('账户名称',),('开户银行',)],
    'M38':[('纳税人名称','纳税人识别号')],
    'M39':[('企业名称',),('报表期间',),('报表项目',)],
}


def detect_m31_subdoc(doc):
    """Classify M31 sub-document from content only; never use filenames."""
    if not getattr(doc,'blocks',None):return None
    head=re.sub(r'\s+','','\n'.join(b.text[:900] for b in doc.blocks[:2]))
    if not head:return None
    title=head[:120]
    # Check document title first so signature blocks at the bottom (e.g. 总行审贷会意见 on a rating sheet)
    # do not create ambiguity with the document's primary form type.
    if re.search(r'信用等级评定|客户评级|评级表|评级审批|评分卡|打分表',title):
        return 'rating'
    if re.search(r'定价模型|定价测算|定价审批|利率定价|目标定价|FTP定价',title):
        return 'pricing'
    if re.search(r'审查审批|审批报告表|授信审批[表单]|贷审会|审贷会|授信批复|审批意见书',title):
        return 'approval'
    if re.search(r'借款申请[书表]|贷款申请[书表]|授信申请[书表]',title):
        return 'application'
    is_app=bool(re.search(r'借款申请[书表]|贷款申请[书表]|授信申请[书表]',head[:360]))
    is_rating=bool(re.search(r'信用等级评定|客户评级|评级表|评级审批|评分卡|打分表|初评等级|最终等级',head[:480]))
    is_pricing=bool(re.search(r'定价模型|定价测算|定价审批|利率定价|目标定价|FTP定价',head[:480]))
    is_approval=bool(re.search(r'审查审批|审批报告表|授信审批[表单]|贷审会|审贷会|授信批复|审批意见书|集团授信限额',head[:480]))
    hits=[name for name,flag in (('application',is_app),('rating',is_rating),('pricing',is_pricing),('approval',is_approval)) if flag]
    if len(hits)==1:return hits[0]
    if is_app and not (is_rating or is_pricing or is_approval):return 'application'
    return None


def narrow_schema_for_document(doc,type_id,base_schema,strategy='full'):
    """Narrow M31 prompt schema by sub-document in selective mode to cut token waste and noise."""
    if strategy!='selective' or type_id!='M31':
        return base_schema,None
    sub=detect_m31_subdoc(doc)
    if not sub:return base_schema,None
    spec=M31_SUBDOC_SCHEMAS[sub]
    narrowed={
        **base_schema,
        'meta':[k for k in spec['meta'] if k in base_schema['meta']],
        'records':[k for k in spec['records'] if k in base_schema['records']],
        'focus':spec['focus'],
    }
    return narrowed,sub


def check_core_anchors(type_id,result,sub_doc_type=None):
    """Return list of missing L1 anchor labels for documents that extracted non-empty data."""
    if not result.get('business_field_count'):return []
    rules=CORE_ANCHOR_RULES.get(type_id)
    if type_id=='M31' and sub_doc_type in {'application','approval','rating','pricing'}:
        rules=[('申请人或借款人','客户名称')]
    if not rules:return []
    present={item.get('field') for item in result.get('fields',[]) if isinstance(item,dict) and str(item.get('value','')).strip()}
    missing=[]
    for group in rules:
        if not any(name in present for name in group):
            missing.append('/'.join(group[:2]))
    return missing


def canonical_field(key,allowed):
    if not isinstance(key,str):return None
    if key in allowed:return key
    clean=lambda s:re.sub(r'\s+','',s).strip('：:')
    exact=[name for name in allowed if clean(name)==clean(key)]
    if len(exact)==1:return exact[0]
    matches={name for group in EQUIVALENT_LABELS if clean(key) in group for name in allowed if name in group}
    return next(iter(matches)) if len(matches)==1 else None


def retain_verified_metadata(previous,current,doc,metadata_fields):
    """Don't lose a previously grounded scalar on a retry of the same source bytes."""
    from .extraction import locate
    if not previous or previous.get('type_id')!=current.get('type_id'):return current
    blocks={b.block_id:b for b in doc.blocks}
    for item in previous.get('fields',[]):
        key=item.get('field');block=blocks.get(item.get('block_id'))
        if key not in metadata_fields or not block or item.get('file_id')!=doc.file_id:continue
        if any(i.get('field')==key and i.get('page')==item.get('page') for i in current['fields']):continue
        quote=item.get('evidence');value=item.get('value')
        if not isinstance(quote,str) or not isinstance(value,str) or not locate(block.text,quote) or not locate(quote,value):continue
        retained={**item,'retained_from_same_source':True}
        current['fields'].append(retained);current['meta'].setdefault(key,retained)
        for segment in current.get('segments',[]):
            context=list(segment.get('meta',{}).values())+[i for r in segment.get('records',[]) for i in r.get('fields',{}).values()]
            if any(i.get('block_id')==block.block_id for i in context):segment['meta'].setdefault(key,retained)
    return current
