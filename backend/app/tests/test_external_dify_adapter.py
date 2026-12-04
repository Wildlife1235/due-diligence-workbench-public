import asyncio
import json

import httpx
import pytest

from ddservice.config import Settings
from ddservice.clients import Clients
from ddservice.external_data import ExternalData, apply_external_fields, is_external_sentinel, parse_dify_outputs
from ddservice.report_quality import canonical_value
from ddservice.workflow import apply_subject_checks
from tests.test_external_data import task


def test_configuration_fail_closed():
    with pytest.raises(ValueError, match='forbidden'):
        Settings(profile='intranet', external_provider='dify_mock')
    with pytest.raises(ValueError):
        Settings(external_enabled=True, external_provider='dify_workflow', external_dify_url='http://host/not-workflow')


def test_mixed_output_and_original_priority():
    outputs = {'result': json.dumps({'公司基本信息': {'法人代表': '外部姓名', '注册资本': '391235.6653万人民币', '主要股东': ['甲公司 99.5%'], '股权比例': ['99.5%']}, '主要关联企业': '{"result": []}', '公司供应商': {'最新年份数据': '2018年', '供应商': [{'供应商名称': '甲', '金额': '1万元'}]}, '公司客户': {'客户': [{'客户名': 'WB无挡板数据'}]}, '企业征信': {'借款人涉诉情况': '经外数查询，无借款人涉诉情况情况'}}, ensure_ascii=False), 'per_credit': None}
    records = parse_dify_outputs(outputs, 'dify_mock')
    bykey = {r['key']: r for r in records}
    assert bykey['basic']['data']['主要股东'] == ['甲公司']
    assert bykey['suppliers']['status'] == 'success'
    assert all(bykey[k]['status'] == 'no_data' for k in ('affiliates', 'customers', 'credit', 'personal_credit'))
    assert canonical_value('注册资本', {'value': '391235.6653万人民币'}) == '391235.6653'
    assert is_external_sentinel('经外数查询，无借款人涉诉情况情况')
    t=task(); apply_subject_checks(t)
    from ddservice.external_data import identity_hash, query_identity
    company, code, _ = query_identity(t)
    t['external_data']={'identity': identity_hash(company,code), 'mode':'dify_mock', 'results':records}
    fields={'法人代表': {'value':'原件姓名','source':'material','evidence':[]}, '经营模式': {'value':'','source':'missing','evidence':[]}}
    warnings=[]; apply_external_fields(t,fields,warnings)
    assert fields['法人代表']['value'] == '原件姓名'
    assert warnings and '模拟' in fields['经营模式']['value']
    assert 'WB无挡板数据' not in json.dumps(fields,ensure_ascii=False)


def test_dify_attempt_is_not_repeated():
    async def check():
        calls=[]
        def handler(req):
            calls.append(json.loads(req.content))
            return httpx.Response(200,json={'data': {'status':'succeeded', 'outputs': {'result': '{}', 'per_credit': None}}})
        settings=Settings(external_enabled=True,external_provider='dify_workflow',external_dify_url='http://localhost/v1/workflows/run')
        clients=Clients(settings,httpx.MockTransport(handler))
        t=task(); apply_subject_checks(t)
        adapter=ExternalData(settings,clients)
        t['external_data']=await adapter.query(t)
        await adapter.query(t)
        assert len(calls)==1
        assert set(calls[0]['inputs']) == {'companyInfo','perNumber','llm_formats'}
        await clients.close()
    asyncio.run(check())


def test_dify_nested_company_info_timeout_and_wrapped_output():
    from ddservice.external_data import unpack_external
    calls = []

    class RecordingClient:
        async def post(self, url, **kwargs):
            calls.append(kwargs)
            return {'data': {'status': 'succeeded', 'outputs': {
                'result': '<think>ignored</think>```json\n{"公司基本信息": {"公司名称": "测试公司"}}\n```',
                'per_credit': '```json\n{"姓名": "甲"}\n```'}}}

    t = task()
    apply_subject_checks(t)
    settings = Settings(external_enabled=True, external_provider='dify_workflow',
                        external_dify_url='http://localhost/v1/workflows/run', external_dify_timeout=180)
    receipt = asyncio.run(ExternalData(settings, RecordingClient()).query(t))
    inputs = calls[0]['json']['inputs']
    outer = json.loads(inputs['companyInfo'])
    assert isinstance(outer['result'], str)
    info = json.loads(outer['result'])[0]
    assert info['营业执照']['公司名称']['value'] == t['company']
    assert info['营业执照']['统一社会信用代码']['value']
    assert info['公司章程']['公司基本信息异常']['value'] == ''
    assert calls[0]['timeout'] == 180 and calls[0]['attempts'] == 1
    assert receipt['results'][0]['status'] == 'success'
    assert unpack_external('<think>x</think>```json\n{"a":1}\n```') == {'a': 1}


@pytest.mark.parametrize('timeout', [9, 301, float('nan')])
def test_dify_timeout_rejects_outside_range(timeout):
    with pytest.raises(ValueError, match='DD_EXTERNAL_DIFY_TIMEOUT'):
        Settings(external_dify_timeout=timeout)


def test_nested_company_info_uses_only_eligible_borrower_evidence():
    from ddservice.external_data import build_dify_company_info, query_identity
    t = task()
    t['files'][0]['extraction']['fields'].append({'field': '法人代表', 'value': '演示法人'})
    articles = material('M04', {'公司名称': t['company']})
    articles['extraction']['records'] = [{'fields': {
        '股东名称': {'value': '演示股东'}, '出资比例': {'value': '60%'}}}]
    t['files'].extend([articles, material('M04', {'法人代表': '无关姓名'}, excluded=True)])
    apply_subject_checks(t)
    company, code, reason = query_identity(t)
    assert not reason
    obj = json.loads(json.loads(build_dify_company_info(t, company, code))['result'])[0]
    assert obj['营业执照']['法人代表']['value'] == '演示法人'
    assert obj['公司章程']['fileName'] == 'M04.txt'
    assert obj['公司章程']['主要股东']['value'] == ['演示股东 60%']
    assert obj['公司章程']['股权比例']['value'] == ['60%']
    t['files'][0]['excluded'] = True
    assert query_identity(t)[1] == ''


def test_five_mock_responses_have_distinct_scenarios():
    from pathlib import Path
    path = Path(__file__).parents[1] / 'ddservice/assets/external_mock_fixtures.json'
    fixtures=json.loads(path.read_text())
    assert len(fixtures)==5
    parsed={row['company']:{r['key']:r for r in parse_dify_outputs(row['outputs'], 'dify_mock')} for row in fixtures}
    assert all(r['status']=='success' for r in parsed['江西昱林工程项目管理有限公司'].values())
    assert parsed['江西村花觉晓餐饮管理有限公司']['credit']['status']=='success'
    assert len(parsed['江西网顿科技有限公司']['affiliates']['data'])==3
    gold=parsed['赣州金瑞广告装饰有限公司']
    assert gold['suppliers']['status']=='success'
    assert all(gold[x]['status']=='no_data' for x in ('affiliates','customers','credit','personal_credit'))
    assert '未结' in parsed['江西**科技有限公司']['credit']['data']['借款人涉诉情况']
    assert parsed['江西**科技有限公司']['personal_credit']['status']=='success'


def test_mixed_nested_associates_and_personal_data():
    for value, expected in [('{"result": []}', 'no_data'), ('["由自然人直接控股"]', 'success'), ([{'关联企业名称':'模拟关联企业'}], 'success')]:
        records=parse_dify_outputs({'result':json.dumps({'主要关联企业':value}, ensure_ascii=False), 'per_credit':'{"个人实际负债":"模拟余额"}'}, 'dify_mock')
        bykey={r['key']:r for r in records}
        assert bykey['affiliates']['status']==expected
        assert bykey['personal_credit']['data']['个人实际负债']=='模拟余额'


def test_failed_workflow_is_recorded_and_not_retried():
    async def check():
        calls=[]
        def handler(req):
            calls.append(1)
            return httpx.Response(200,json={'data': {'status':'failed'}})
        settings=Settings(external_enabled=True,external_provider='dify_workflow',external_dify_url='http://localhost/v1/workflows/run')
        clients=Clients(settings,httpx.MockTransport(handler))
        t=task();apply_subject_checks(t)
        adapter=ExternalData(settings,clients)
        t['external_data']=await adapter.query(t)
        assert all(r['status']=='business_error' for r in t['external_data']['results'])
        await adapter.query(t)
        assert len(calls)==1
        await clients.close()
    asyncio.run(check())


def material(type_id, values, **file_properties):
    return {
        'id': type_id, 'name': type_id + '.txt', 'status': 'extracted',
        'extraction': {'type_id': type_id, 'fields': [
            {'field': name, 'value': value} for name, value in values.items()
        ]},
        **file_properties,
    }


def empty_fields(names):
    return {name: {'value': '', 'source': 'missing', 'evidence': []} for name in names}


@pytest.mark.parametrize('company,lines', [
    ('江西村花觉晓餐饮管理有限公司', '名\n称江西村花觉晓餐饮管理有限公司'),
    ('江西网顿科技有限公司', '名称\n有限责任公司(自然人投资或控股)\n江西网顿科技有限公司'),
])
def test_licence_name_ocr_order_and_borrower_scope(company, lines):
    from ddservice.fixed_form_readers import read_fixed_form
    from tests.test_20261201_tasks import doc
    from tests.test_external_data import CODE

    extraction = read_fixed_form(doc(f'营业执照\n{lines}\n统一社会信用代码：{CODE}'), 'M03')
    item = next(row for row in extraction['fields'] if row['field'] == '申请人名称')
    assert item['value'] == company and company in item['evidence']
    assert not any(row['field'] == '申请人名称' for row in extraction['conflicts'])
    t = {'company': company, 'files': [material('M03', {}, extraction=extraction)]}
    apply_subject_checks(t)
    assert t['files'][0]['subject_check']['status'] == 'borrower'


def test_query_identity_distinguishes_empty_conflicts_and_conflicting_codes():
    from ddservice.external_data import query_identity
    from tests.test_external_data import CODE

    t = task()
    second = material('M03', {'申请人名称': t['company'], '统一社会信用代码': CODE})
    t['files'].append(second)
    second['extraction']['conflicts'] = [{'field': '申请人名称', 'values': []}]
    apply_subject_checks(t)
    assert query_identity(t) == (t['company'], CODE, '')
    second['extraction']['fields'][1]['value'] = '91360702MA35KMDM9A'
    assert query_identity(t)[2]


def test_desensitized_demo_requires_explicit_local_fixture(tmp_path):
    from ddservice.external_data import current_receipt

    company = '演示**有限公司'
    t = {'company': company, 'files': [material('M03', {'申请人名称': company})]}
    apply_subject_checks(t)
    path = tmp_path / 'mock.json'
    entry = {'company': company, 'code': '', 'outputs': {
        'result': {'公司基本信息': {'申请人名称': company}}, 'per_credit': None}}

    def query(provider, profile):
        settings = Settings(profile=profile, external_enabled=True, external_provider=provider,
                            external_dify_url='http://localhost/v1/workflows/run', external_mock_file=path)
        return asyncio.run(ExternalData(settings, None).query(t))

    path.write_text(json.dumps([entry], ensure_ascii=False))
    assert all(r['status'] == 'blocked' for r in query('dify_mock', 'local')['results'])
    entry['allow_desensitized_demo'] = True
    path.write_text(json.dumps([entry], ensure_ascii=False))
    t['external_data'] = query('dify_mock', 'local')
    receipt = current_receipt(t)
    assert any(row['status'] == 'success' for row in receipt['results'])
    assert '脱敏' in json.dumps(receipt['results'], ensure_ascii=False)
    for provider in ('dify_workflow', 'agentmate'):
        assert all(r['status'] in {'blocked', 'contract_missing'} for r in query(provider, 'intranet')['results'])
    t['external_data'] = None
    t['company'] += '甲'
    assert all(r['status'] == 'blocked' for r in query('dify_mock', 'local')['results'])


@pytest.mark.parametrize('case,send_number,accept_personal', [
    ('verified', True, True), ('wrong_response_name', True, False),
    ('two_numbers', False, False), ('unverified', False, False),
])
def test_real_workflow_controller_identity_and_credit(case, send_number, accept_personal):
    from ddservice.external_data import verified_per_number

    # Impossible region/date, deliberately synthetic. Only the transport sees the full value.
    person, other = '演示甲', '演示乙'
    number, spouse_number = '0' * 16 + '1X', '0' * 16 + '20'
    t = task()
    if case != 'unverified':
        t['files'].append(material('M31', {'申请人或借款人': t['company'], '实际控制人': person}))
    t['files'].append(material('M09', {
        '男方姓名': person, '男方证件号码': number, '女方姓名': other, '女方证件号码': spouse_number}))
    if case == 'two_numbers':
        t['files'].append(material('M05', {'姓名': person, '公民身份号码': '0' * 16 + '32'}))
    apply_subject_checks(t)
    assert verified_per_number(t) == ((number, person) if send_number else ('', ''))

    def response(req):
        assert json.loads(req.content)['inputs']['perNumber'] == (number if send_number else '')
        return httpx.Response(200, json={'data': {'status': 'succeeded', 'outputs': {
            'result': {}, 'per_credit': {
                '姓名': other if case == 'wrong_response_name' else person,
                '证件号码': number, '个人征信情况': '测试记录待核对',
            }}}})

    async def query():
        settings = Settings(external_enabled=True, external_provider='dify_workflow',
                            external_dify_url='http://localhost/v1/workflows/run')
        clients = Clients(settings, httpx.MockTransport(response))
        try:
            return await ExternalData(settings, clients).query(t)
        finally:
            await clients.close()

    t['external_data'] = asyncio.run(query())
    assert t['external_data']['per_number_verified'] is send_number
    assert number not in json.dumps(t['external_data'], ensure_ascii=False)
    field = '实际控制人近24个月征信逾期及涉诉情况'
    fields, warnings = empty_fields([field]), []
    apply_external_fields(t, fields, warnings)
    assert ('测试记录待核对' in fields[field]['value']) is accept_personal
    if not accept_personal:
        assert any('核验' in note or '不一致' in note for note in warnings)


@pytest.mark.parametrize('template,company', [
    ('template3', '江西网顿科技有限公司'), ('puhui', '赣州金瑞广告装饰有限公司'),
    ('template2', '江西网顿科技有限公司'),
])
def test_mock_fixture_fills_actual_word_slots_and_filters_sentinels(template, company):
    from io import BytesIO
    from pathlib import Path
    from docx import Document
    from docx.oxml.ns import qn
    from ddservice.external_data import clean_external_value
    from ddservice.template_report import mapping_for, render_template

    fixtures = json.loads((Path(__file__).parents[1] / 'ddservice/assets/external_mock_fixtures.json').read_bytes())
    entry = next(row for row in fixtures if row['company'] == company)
    t = {'company': company, 'files': [material('M03', {'申请人名称': company, '统一社会信用代码': entry['code']})]}
    apply_subject_checks(t)
    settings = Settings(profile='local', external_enabled=True, external_provider='dify_mock')
    t['external_data'] = asyncio.run(ExternalData(settings, None).query(t))
    fields = empty_fields(mapping_for(template))
    fields['注册资本'].update(value='123', source='material')
    apply_external_fields(t, fields, [])
    values = {key: row['value'] for key, row in fields.items()}
    assert values['注册资本'] == '123'
    assert clean_external_value('【Dify外数·待核对】385万元') == '385万元'
    hits = {rec['key']: rec for rec in t['external_data']['results']}
    if template == 'template3':
        names = [item['关联企业名称'] for item in hits['affiliates']['data']]
        for name, suffix in zip(names, ['', '1', '3'], strict=True):
            assert name in values['与借款人有实质经营的关联企业客户名称' + suffix]
        summary = values['主要上下游（前五大上下游客户名称）']
        assert '供应商' in summary and '客户' in summary and '2025' in summary
        assert '{' not in summary and '[' not in summary
    if template == 'template2':
        assert hits['affiliates']['data'][0]['关联企业名称'] in values['与借款人有实质经营的关联企业情况']
    for with_sources in (False, True):
        result, checks = render_template(template, {'报告字段': values, '字段状态': fields,
                                         '外数查询': t['external_data']}, with_sources=with_sources)
        document = Document(BytesIO(result))
        text = ''.join(node.text or '' for node in document.element.iter(qn('w:t')))
        assert '附件：外数查询记录' in text and '本地模拟外数' in text
        assert 'WB无挡板数据' not in text and '经外数查询，无' not in text and '情况情况' not in text
        assert not checks['residual_tokens']
        if template == 'template3':
            # Verify the three names and the supply chain in the business table, independently of the appendix.
            table_text = ''.join(node.text or '' for table in document.tables for node in table._tbl.iter(qn('w:t')))
            assert all(name in table_text for name in names) and all(line in table_text for line in summary.splitlines())


@pytest.mark.parametrize('credit,has_risk', [
    ({'借款人征信情况及不良记录': '未见逾期，但有一笔关注类贷款'}, True),
    ({'借款人对外担保具体情况': '有一笔担保已代偿', '借款人涉诉情况': '无涉诉'}, True),
    ({'借款人征信情况及不良记录': '正常，无逾期', '借款人涉诉情况': '无涉诉',
      '借款人对外担保具体情况': '未见代偿'}, False),
])
def test_credit_risk_checks_all_relevant_fields_and_local_negations(credit, has_risk):
    from ddservice.credit_assessment import update_assessment
    from ddservice.external_data import identity_hash, query_identity

    t = task()
    apply_subject_checks(t)
    t['fields'] = {}
    company, code, _ = query_identity(t)
    t['external_data'] = {'mode': 'dify_mock', 'identity': identity_hash(company, code),
                          'results': parse_dify_outputs({'result': {'企业征信': credit}}, 'dify_mock')}
    assert bool(update_assessment(t)['risks']) is has_risk


@pytest.mark.parametrize('ineligible', [
    {'role': 'reference_output'}, {'duplicate_of': 'another'}, {'status': 'failed'},
    {'coverage_complete': False},
])
def test_controller_number_skips_ineligible_documents(ineligible):
    from ddservice.external_data import verified_per_number

    t = task()
    t['files'].append(material('M31', {'申请人或借款人': t['company'], '实际控制人': '演示人'}))
    card = material('M05', {'姓名': '演示人', '公民身份号码': '0' * 18})
    properties = dict(ineligible)
    card['extraction']['coverage'] = {'complete': properties.pop('coverage_complete', True)}
    card.update(properties)
    t['files'].append(card)
    assert verified_per_number(t) == ('', '')


def test_complete_local_shareholding_and_generated_procurement_section():
    from ddservice.external_data import apply_dify_fields, external_data_view
    fields = empty_fields(['主要股东', '股权比例', '主要股东1', '股权比例1', '经营模式'])
    fields['主要股东'].update(source='material', value='甲企业')
    fields['股权比例'].update(source='material', value='100%')
    fields['经营模式'].update(source='derived', value='主营广告制作。')
    records = parse_dify_outputs({'result': {
        '公司基本信息': {'主要股东': ['另一企业 100%'], '股权比例': ['100%']},
        '公司供应商': {'最新年份数据': '2025年', '供应商': [{'供应商名称': '喷绘材料甲'}]},
    }}, 'dify_mock')
    receipt = {'mode': 'dify_mock', 'results': records}
    warnings = []
    apply_dify_fields(receipt, fields, warnings)
    assert fields['主要股东1']['value'] == fields['股权比例1']['value'] == ''
    assert fields['经营模式']['value'].startswith('主营广告制作。\n')
    assert '喷绘材料甲' in fields['经营模式']['value']
    assert any('股东名单' in w for w in warnings)
    brief = {r['key']: r for r in external_data_view(receipt, brief=True)['results']}
    assert 'data' not in brief['suppliers'] and brief['suppliers']['summary'] == '供应商 1 家（2025年）'
    assert '股东1位' in brief['basic']['summary']


def test_embedded_corporate_report_stops_at_personal_report_or_foreign_cover():
    from ddservice.report_quality import embedded_credit_count
    from tests.test_external_data import CODE
    t = task()
    cover = f"企业信用报告\n企业名称：{t['company']}\n统一社会信用代码：{CODE}\n报告时间：2025-11-03"
    section = '未结清信贷及授信信息概要\n未结清信贷：短期借款 共6笔'
    blocks = [{'block_id': str(i), 'page': i, 'text': text} for i, text in enumerate(
        [cover, section, '个人信用报告', section.replace('6笔', '9笔')], 1)]
    f = material('M31', {}, parsed={'blocks': blocks})
    facts = embedded_credit_count(t, f, CODE)
    assert facts[-1]['value'] == '6笔' and facts[-1]['page'] == 2
    assert facts[-1]['evidence'] in section
    blocks[0]['text'] = cover.replace(t['company'], '其他公司')
    assert not embedded_credit_count(t, f, CODE)
    blocks[0]['text'] = cover
    blocks[1]['text'] = '个人信用报告'
    assert not embedded_credit_count(t, f, CODE)


def test_agentmate_missing_code_never_returns_old_success():
    t = task()
    apply_subject_checks(t)
    t['external_data'] = {'mode': 'intranet', 'identity': 'previous',
                          'results': [{'key': 'basic', 'status': 'success', 'attempted': True}]}
    t['files'] = []
    receipt = asyncio.run(ExternalData(Settings(profile='intranet', external_enabled=True), None).query(t))
    assert next(r for r in receipt['results'] if r['key'] == 'basic')['status'] == 'blocked'


def test_external_dify_satisfies_credit_and_litigation_diligence():
    from ddservice.diligence_rules import assess_case
    from ddservice.external_data import identity_hash, query_identity
    t = task()
    apply_subject_checks(t)
    company, code, _ = query_identity(t)
    t['external_data'] = {
        'mode': 'dify_mock',
        'identity': identity_hash(company, code),
        'results': parse_dify_outputs({
            'result': {'企业征信': {'借款人征信情况及不良记录': '模拟：正常无逾期', '借款人涉诉情况': '模拟：无未结诉讼'}},
            'per_credit': {'个人征信情况': '模拟：正常无逾期'},
        }, 'dify_mock'),
    }
    reqs = {r['id']: r for r in assess_case(t, {})['requirements']}
    assert reqs['credit_risk']['status'] == 'complete'
    assert reqs['litigation']['status'] == 'complete'
    # When external returns no_data, diligence requirements stay missing.
    t['external_data']['results'] = parse_dify_outputs({
        'result': {'企业征信': {'借款人征信情况及不良记录': '经外数查询，无借款人征信情况及不良记录情况',
                              '借款人涉诉情况': '经外数查询，无借款人涉诉情况情况'}},
        'per_credit': None,
    }, 'dify_mock')
    reqs_empty = {r['id']: r for r in assess_case(t, {})['requirements']}
    assert reqs_empty['credit_risk']['status'] == 'missing'
    assert reqs_empty['litigation']['status'] == 'missing'
