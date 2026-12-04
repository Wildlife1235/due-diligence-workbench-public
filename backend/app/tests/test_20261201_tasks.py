from ddservice.contracts import Block, ParsedDocument
from ddservice.fixed_form_readers import read_fixed_form


def doc(text):
    return ParsedDocument('synthetic', 'hash', 'synthetic.txt', 'local', blocks=[Block('p', text, 'ocr', 1)])


def test_marriage_reader_pairs_labeled_genders_and_rejects_ambiguous_names():
    result = read_fixed_form(doc('结婚证\n持证人 张甲甲\n登记日期 2020年1月1日\n结婚证字号 J2020001\n姓名 张甲甲\n性别 男\n身份证件号 000000000000000010\n姓名 李乙乙\n性别 女\n身份证件号 000000000000000020'), 'M09')
    fields = {x['field']: x for x in result['fields']}
    assert fields['男方姓名']['value'] == '张甲甲'
    assert fields['女方姓名']['value'] == '李乙乙'
    assert all(x['evidence'] and x['page'] == 1 and x['block_id'] == 'p' for x in fields.values())
    result = read_fixed_form(doc('结婚证\n持证人 张甲甲\n姓名 张甲甲\n姓名 李乙乙'), 'M09')
    assert not {'男方姓名', '女方姓名'} & {x['field'] for x in result['fields']}


def test_licence_business_scope_is_contiguous_and_stops_at_next_label():
    text='营业执照\n名称 测试有限公司\n经营范围 软件开发；\n技术咨询服务\n登记机关 测试局'
    result = read_fixed_form(doc(text), 'M03')
    field = next(x for x in result['fields'] if x['field'] == '经营范围')
    assert field['value'] == '软件开发；\n技术咨询服务'
    assert field['evidence'] == '经营范围 软件开发；\n技术咨询服务'
    assert field['evidence'] in text


def test_financial_aliases_and_previous_period_require_explicit_year():
    from ddservice.validation import SUBJECTS
    from ddservice.structured_readers import financial_tables
    assert SUBJECTS['负债总计'] == '负债合计'
    assert SUBJECTS['应交税费'] == '应交税金'
    assert '短期借款' not in {k for k,v in SUBJECTS.items() if v == '负债合计'}
    text = '利润表\n编制单位：测试有限公司\n2024年12月\n单位：万元\n项目 | 本期金额 | 上期金额\n营业收入 | 100 | 80'
    assert financial_tables(doc(text)) is not None
    text = text.replace('项目 | 本期金额 | 上期金额', '项目 | 本期金额 | 上期金额（2023年度）')
    result = financial_tables(doc(text))
    assert any(r['fields']['报表期间']['value'].startswith('2023') for r in result['records'])


def test_shareholder_headers_and_clauses_exclude_historical_pairs():
    from ddservice.report_quality import supplement
    def make(text):
        return {'id':'1','name':'章程','parsed':{'blocks':[{'block_id':'p','page':1,'text':text}]},'extraction':{'type_id':'M04','fields':[],'records':[]}}
    result=supplement(make('股东姓名或名称 | 持股比例（%）\n张甲甲 | 60％'))
    assert result['records'][0]['fields']['出资比例']['value']=='60%'
    result=supplement(make('股东张甲甲，出资60万元，占注册资本的60%。\n原股东李乙乙，出资比例40%。'))
    assert len(result['records'])==1
    assert result['records'][0]['fields']['股东名称']['value']=='张甲甲'
    assert result['records'][0]['fields']['出资比例']['reader']=='clause-shareholders-v1'


def test_credit_summary_requires_scoped_evidence_and_never_invents_no_bad_record():
    from ddservice.report_quality import compose_prose
    keys=['借款人征信情况及不良记录','借款人对外担保具体情况','是否首贷户']
    fields={k:{'value':'','source':'missing','evidence':[]} for k in keys}
    item={'field':'未结清信贷摘要','value':'贷款1笔','evidence':'未结清贷款1笔','page':1,'block_id':'p'}
    f={'name':'征信','parsed':{'blocks':[{'block_id':'p','page':1,'text':item['evidence']}]},'extraction':{'type_id':'M21','records':[]}}
    compose_prose({'company':'测试有限公司','amount_wan':'100','files':[]},fields,[(f,[item])])
    assert '贷款1笔' in fields[keys[0]]['value'] and '无不良' not in fields[keys[0]]['value']
    assert fields[keys[1]]['value']==''
    assert fields[keys[2]]['value'] and fields[keys[2]]['evidence'][0]['review_hint']
    fields={k:{'value':'','source':'missing','evidence':[]} for k in keys}
    compose_prose({'company':'测试有限公司','amount_wan':'100','files':[]},fields,[])
    assert all(not fields[k]['value'] for k in keys)


def test_corporate_review_reports_only_anchored_differences_and_no_final_check():
    from ddservice.report_quality import compose_prose
    def it(k,v):return {'field':k,'value':v,'evidence':k+'：'+v,'block_id':'p','page':1}
    a={'name':'执照','parsed':{'blocks':[{'block_id':'p','page':1,'text':'注册资本：100万元'}]},'extraction':{'type_id':'M03'}}; b={'name':'章程','parsed':{'blocks':[{'block_id':'p','page':1,'text':'注册资本：200万元'}]},'extraction':{'type_id':'M04'}}
    fields={k:{'value':'','source':'missing','evidence':[]} for k in ('公司基本信息异常','is_公司基本信息异常','公司特殊决议事项')}
    t={'company':'测试有限公司','amount_wan':'100','files':[]}
    compose_prose(t,fields,[(a,[it('注册资本','100万元')]),(b,[it('注册资本','200万元')])])
    assert '100万元' in fields['公司基本信息异常']['value'] and '200万元' in fields['公司基本信息异常']['value']
    assert not fields['is_公司基本信息异常']['value']
    fields={k:{'value':'','source':'missing','evidence':[]} for k in fields}
    compose_prose(t,fields,[(a,[it('注册资本','100万元')])])
    assert not fields['公司基本信息异常']['value']


def test_mixed_marriage_and_conflicting_gender_are_not_accepted():
    text='结婚证\n姓名 张甲甲\n性别 男\n身份证件号 000000000000000020\n姓名 李乙乙\n性别 女\n身份证件号 000000000000000030'
    result=read_fixed_form(doc(text),'M09')
    assert result is None or not ({'男方姓名','女方姓名','男方证件号码','女方证件号码'} & {x['field'] for x in result['fields']})
    result=read_fixed_form(doc(text+'\n身份证件号 000000000000000040'),'M09')
    assert result['multiple_identities'] and not result['fields']


def test_credit_other_subject_cannot_fill_borrower_report():
    from ddservice.material_routes import compose_report
    subject={'field':'主体名称','value':'其他有限公司','evidence':'主体名称：其他有限公司','block_id':'p','page':1}
    record={'field':'逾期次数','value':'2次','evidence':'逾期次数：2次','block_id':'p','page':1}
    t={'company':'测试有限公司','amount_wan':'100','template':'puhui','files':[{'id':'1','name':'征信','status':'extracted','extraction':{'type_id':'M21','fields':[subject,record],'records':[],'coverage':{'complete':True}}}]}
    fields,_=compose_report(t)
    assert not fields['借款人征信情况及不良记录']['value']


def test_credit_first_loan_conflicting_evidence_remains_empty():
    from ddservice.report_quality import compose_prose
    def i(k,v):return {'field':k,'value':v,'evidence':k+'：'+v,'block_id':'p','page':1}
    f={'name':'征信','parsed':{'blocks':[{'block_id':'p','page':1,'text':'信贷记录：贷款1笔\n首贷信息：无信贷记录'}]},'extraction':{'type_id':'M21'}}
    fields={'是否首贷户':{'value':'','source':'missing','evidence':[]}}
    compose_prose({'company':'测试有限公司','amount_wan':'100','files':[]},fields,[(f,[i('信贷记录','贷款1笔'),i('首贷信息','无信贷记录')])])
    assert not fields['是否首贷户']['value']


def test_credit_scoped_structured_loan_and_guarantee_rows_are_summarized():
    from ddservice.report_quality import compose_prose
    def i(k,v):return {'field':k,'value':v,'evidence':k+'：'+v,'block_id':'p','page':1}
    loan=[i('业务类别','贷款'),i('授信金额','100万元'),i('账户状态','未结清')]
    guarantee=[i('业务类别','对外担保'),i('余额','20万元')]
    items=loan+guarantee
    f={'name':'征信','parsed':{'blocks':[{'block_id':'p','page':1,'text':'\n'.join(x['evidence'] for x in items)}]},'extraction':{'type_id':'M21','records':[{'fields':{x['field']:x for x in loan}},{'fields':{x['field']:x for x in guarantee}}]}}
    fields={k:{'value':'','source':'missing','evidence':[]} for k in ('借款人征信情况及不良记录','借款人对外担保具体情况')}
    compose_prose({'company':'测试有限公司','amount_wan':'100','files':[]},fields,[(f,items)])
    assert '100万元' in fields['借款人征信情况及不良记录']['value']
    assert '20万元' in fields['借款人对外担保具体情况']['value']
    fields={k:{'value':'','source':'missing','evidence':[]} for k in fields}
    compose_prose({'company':'测试有限公司','amount_wan':'100','files':[]},fields,[(f,loan)])
    assert not fields['借款人对外担保具体情况']['value']


def test_annual_financial_header_and_right_hand_balance_columns():
    from ddservice.structured_readers import financial_tables
    from ddservice.validation import financial_candidates
    text='利润表\n编制单位：测试有限公司\n2024年度\n单位：万元\n项目 | 本期金额（2024年度） | 上期金额（2023年度）\n营业收入 | 100 | 80'
    result=financial_tables(doc(text))
    assert result and len(result['records'])==2
    text='资产负债表\n编制单位：测试有限公司\n2024年12月\n单位：万元\n资产 | 期末余额 | 年初余额 | 负债和权益 | 期末余额 | 年初余额\n流动资产合计 | 100 | 90 | 流动负债合计 | 50 | 40'
    result=financial_tables(doc(text))
    subjects={r['fields']['报表项目']['value'] for r in result['records']}
    assert subjects=={'流动资产合计','流动负债合计'}


def test_existing_loan_row_requires_positive_amount_and_type_for_first_loan_candidate():
    from ddservice.report_quality import compose_prose
    def run(amount):
        items=[{'field':'业务类别','value':'贷款','evidence':'业务类别：贷款','block_id':'p','page':1},{'field':'授信金额','value':amount,'evidence':'授信金额：'+amount,'block_id':'p','page':1}]
        f={'name':'征信','parsed':{'blocks':[{'block_id':'p','page':1,'text':'\n'.join(i['evidence'] for i in items)}]},'extraction':{'type_id':'M21','records':[{'fields':{i['field']:i for i in items}}]}}
        fields={'是否首贷户':{'value':'','source':'missing','evidence':[]}}
        compose_prose({'company':'测试有限公司','amount_wan':'100','files':[]},fields,[(f,items)])
        return fields['是否首贷户']['value']
    assert '非首贷户' in run('100')
    assert not run('0')


def test_credit_positive_loan_candidate_rejects_guarantee_and_zero_balance():
    from ddservice.report_quality import compose_prose
    items=[{'field':'授信金额','value':'100','evidence':'授信金额：100','block_id':'p','page':1}, {'field':'业务类别','value':'对外担保','evidence':'业务类别：对外担保','block_id':'p','page':1}]
    f={'name':'征信','parsed':{'blocks':[{'block_id':'p','page':1,'text':'\n'.join(i['evidence'] for i in items)}]},'extraction':{'type_id':'M21','records':[{'fields':{i['field']:i for i in items}}]}}
    fields={'是否首贷户':{'value':'','source':'missing','evidence':[]}}
    compose_prose({'company':'测试有限公司','amount_wan':'100','files':[]},fields,[(f,items)])
    assert not fields['是否首贷户']['value']


def test_annual_balance_opening_is_prior_year_end_but_ambiguous_month_is_not():
    from ddservice.structured_readers import financial_tables
    head='资产负债表\n编制单位：测试有限公司\n{}\n单位：万元\n项目 | 期末余额 | 年初余额\n资产总计 | 100 | 80'
    annual=financial_tables(doc(head.format('2024年12月31日')))
    assert any(r['fields']['报表期间']['value'].startswith('2023') for r in annual['records'])
    interim=financial_tables(doc(head.format('2024年9月')))
    assert not any(r['fields']['报表期间']['value'].startswith('2023') for r in interim['records'])


def test_charter_limits_and_resolution_require_scoped_anchored_text():
    from ddservice.report_quality import compose_prose
    a={'field':'限制条件','value':'须经股东会同意','evidence':'限制条件：须经股东会同意','block_id':'p','page':1}
    b={'field':'决议事项','value':'同意借款','evidence':'决议事项：同意借款','block_id':'p','page':1}
    def f(t,x):return {'name':'材料','parsed':{'blocks':[{'block_id':'p','page':1,'text':x['evidence']}]},'extraction':{'type_id':t}}
    fields={k:{'value':'','source':'missing','evidence':[]} for k in ('公司章程条款异常','公司特殊决议事项','is_公司章程条款异常')}
    compose_prose({'company':'测试有限公司','amount_wan':'100','files':[]},fields,[(f('M04',a),[a]),(f('M47',b),[b])])
    assert '须经股东会同意' in fields['公司章程条款异常']['value']
    assert '同意借款' in fields['公司特殊决议事项']['value']
    assert not fields['is_公司章程条款异常']['value']


def test_existing_credit_ledger_never_reads_unscoped_record_fields():
    from ddservice.report_quality import compose_prose
    row={'授信机构':{'field':'授信机构','value':'示例银行','evidence':'授信机构：示例银行','block_id':'p','page':1},'授信金额':{'field':'授信金额','value':'100','evidence':'授信金额：100','block_id':'p','page':1}}
    f={'name':'征信','parsed':{'blocks':[{'block_id':'p','page':1,'text':'\n'.join(i['evidence'] for i in row.values())}]},'extraction':{'type_id':'M21','records':[{'fields':row}]}}
    fields={'借款人实际授信明细及合计':{'value':'','source':'missing','evidence':[]}}
    compose_prose({'company':'测试有限公司','amount_wan':'100','files':[]},fields,[(f,[])])
    assert not fields['借款人实际授信明细及合计']['value']


def test_marriage_reader_supports_gender_before_name_and_nospace_ocr_labels():
    ocr_text = (
        '持证人张甲甲\n'
        '登记日期：2006-05-08\n'
        '结婚证字号章结字010601545\n'
        '性别男\n'
        '姓名张甲甲\n'
        '份证件号：000000000000000010\n'
        '性别女\n'
        '姓名李乙乙\n'
        '份证件号000000000000000020'
    )
    result = read_fixed_form(doc(ocr_text), 'M09')
    assert result is not None
    fields = {x['field']: x['value'] for x in result['fields']}
    assert fields == {
        '持证人': '张甲甲',
        '登记日期': '2006-05-08',
        '结婚证字号': '章结字010601545',
        '男方姓名': '张甲甲',
        '男方证件号码': '000000000000000010',
        '女方姓名': '李乙乙',
        '女方证件号码': '000000000000000020',
    }

