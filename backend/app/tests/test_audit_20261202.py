from io import BytesIO
from pathlib import Path
import subprocess

from docx import Document

from ddservice.material_state import attach_field_review_alerts
from ddservice.review_preview import field_evidence
from ddservice.template_report import render_template
from ddservice.workflow import refresh_report_fields
from ddservice.report_quality import compose_prose


def test_supporting_evidence_is_not_an_adoptable_value_and_external_is_retained():
    file = {'id': 'f1', 'name': '报表.pdf', 'sha256': 'x', 'parsed': {'blocks': []}}
    leaf = {'file_id': 'f1', 'field': '单位', 'value': '元', 'evidence': '单位：元'}
    direct = {'file_id': 'f1', 'field': '经营范围', 'value': '服务业', 'evidence': '经营范围：服务业'}
    external = {'file_id': 'external-data', 'filename': '外数查询凭证.json', 'value': '否', 'evidence': '查询结果：否'}
    task = {'files': [file], 'fields': {
        '营业收入': {'source': 'derived', 'evidence': [{'source_fields': [leaf]}]},
        '经营范围': {'source': 'conflict', 'evidence': [direct]},
        '是否首贷户': {'source': 'external', 'evidence': [external]},
    }}
    assert field_evidence(task, '营业收入')[0]['adoptable'] is False
    assert field_evidence(task, '经营范围')[0]['adoptable'] is True
    ext = field_evidence(task, '是否首贷户')[0]
    assert ext['source_kind'] == 'external' and ext['adoptable'] is False
    assert ext['evidence'] == '查询结果：否' and ext['source_key']


def test_warning_filter_keeps_real_failure_but_ignores_invoice_variation():
    f = {'id': '1', 'name': '票据.pdf', 'extraction': {'type_id': 'M12', 'coverage': {'complete': True},
         'warnings': ['对应字段值为null', '余额校验不通过'],
         'conflicts': [{'field': '发票号码'}]}}
    fields = {'发票号码': {'source': 'material', 'value': '123', 'evidence': [{'file_id': '1', 'field': '发票号码'}]}}
    attach_field_review_alerts({'files': [f]}, fields)
    assert not fields['发票号码'].get('review_alerts')


def test_clean_word_leaves_conflict_blank_and_avoids_double_months():
    content, _ = render_template('puhui', {
        '报告字段': {'经营范围': '现有材料记载的经营范围表述不一致，须核对现行登记范围。', '授信期限': '12个月'},
        '字段状态': {'经营范围': {'source': 'conflict'}, '授信期限': {'source': 'manual'}},
    }, with_sources=False)
    doc = Document(BytesIO(content))
    text = '\n'.join(p.text for p in doc.paragraphs) + '\n'.join(c.text for t in doc.tables for r in t.rows for c in r.cells)
    assert '现有材料记载的经营范围表述不一致' not in text
    assert '12个月个月' not in text


def test_manual_application_edits_recalculate_summaries_without_overwriting_manual_target():
    def manual(value):return {'source': 'manual', 'value': value, 'evidence': []}
    task = {'company': '测试公司', 'amount_wan': '100', 'template': 'puhui', 'files': [], 'fields': {
        '申请产品': manual('流动资金无还本续贷'), '担保方式_借款人申请': manual('保证担保'),
        '授信用途_借款人申请': manual('采购原料'), '期限_借款人申请': manual('12个月'),
        '本次授信用途': manual('人工确认用途'), '授信期限': manual('12个月'),
    }}
    refresh_report_fields(task)
    f = task['fields']
    assert f['is_续贷']['value'] == '☑'
    assert f['担保方式_授信综述']['value'] == '保证担保'
    assert f['授信用途_授信综述']['value'] == '采购原料'
    assert f['本次授信用途']['value'] == '人工确认用途'
    assert f['授信期限']['value'] == '12'


def test_tax_labels_and_statement_names_are_clean(monkeypatch):
    monkeypatch.setattr('ddservice.report_quality.bank_checks', lambda _: {'totals': None})
    def item(field, value): return {'field': field, 'value': value}
    records = [
        {'fields': {'税目': item('税目', '应纳税额合计'), '应纳税额': item('应纳税额', '156.84')}},
        {'fields': {'税目': item('税目', '附加税费 | 城市维护税'), '应纳税额': item('应纳税额', '10')}},
        {'fields': {'税目': item('税目', '计税依据合计'), '计税依据': item('计税依据', '200')}},
    ]
    tax = {'name': '税表.pdf', 'extraction': {'type_id': 'M38', 'records': records}}
    bank = {'name': 'M11_流水__流水 (1)__abcdef12.pdf', 'extraction': {'type_id': 'M11', 'records': [], 'meta': {}}}
    fields = {k: {'value': '', 'source': 'missing', 'evidence': []} for k in ('营业额交叉检验', '主要结算情况')}
    compose_prose({'company': '测试公司', 'amount_wan': '100'}, fields, [(tax, []), (bank, [])])
    tax_text = fields['营业额交叉检验']['value']
    assert '应纳税额合计156.84' in tax_text and '计税依据合计200' in tax_text
    assert '应纳税额合计应纳税额' not in tax_text and '|' not in tax_text
    assert '《流水 (1)》' in fields['主要结算情况']['value']
    assert '.pdf' not in fields['主要结算情况']['value']


def test_blocks_list_noise_does_not_hide_real_warning():
    file = {'id': '1', 'name': '合同.pdf', 'extraction': {'type_id': 'M01', 'coverage': {'complete': True},
        'warnings': ['提供的blocks内容主要为货物明细清单，缺失合同主体信息', '未找到明确的合同主体（甲方、乙方等）信息', '合同主体信息存在冲突，请核对原件']}}
    fields = {'客户稳定性': {'source': 'material', 'value': '需核对', 'evidence': [{'file_id': '1', 'field': '合同主体'}]}}
    attach_field_review_alerts({'files': [file]}, fields)
    alerts = fields['客户稳定性']['review_alerts']
    assert [a['message'] for a in alerts] == ['合同主体信息存在冲突，请核对原件']
    file['extraction']['warnings'] = ['未找到明确的合同主体（甲方、乙方等）信息']
    attach_field_review_alerts({'files': [file]}, fields)
    assert fields['客户稳定性']['review_alerts'][0]['message'].startswith('未找到明确的合同主体')


def test_frontend_suppresses_incomplete_candidates_but_keeps_real_conflicts():
    front = Path(__file__).resolve().parents[2].parent / 'frontend' / 'public' / 'app.js'
    script = r'''const fs=require('fs'),vm=require('vm');
const code=fs.readFileSync(process.argv[1],'utf8');
const block=code.slice(code.indexOf('function normalizedCandidate('),code.indexOf('function renderSourceTabs('));
const context={state:{activeField:'成立时间',task:{fields:{成立时间:{source:'material',value:'2017年02月22日'}}},fieldSources:[{adoptable:true,value:'2017年'}, {adoptable:true,value:'2017-02-22'}],activeSourceIdx:0}};
vm.runInNewContext(block,context);
if(context.canAdoptCurrentSource()) throw Error('short date offered');
context.state.activeField='经营地址';context.state.task.fields.经营地址={source:'material',value:'江西省赣州市章贡区测试路88号'};
context.state.fieldSources=[{adoptable:true,value:'赣州市章贡区测试路'}, {adoptable:true,value:'江西省赣州市章贡区测试路88号'}];
if(context.canAdoptCurrentSource()) throw Error('short address offered');
context.state.task.fields.经营地址.source='conflict';
if(!context.canAdoptCurrentSource()) throw Error('conflict hidden');
context.state.task.fields.经营地址.source='material';context.state.fieldSources[0].value='赣州市章贡区其他路99号';
if(!context.canAdoptCurrentSource()) throw Error('distinct address hidden');'''
    subprocess.run(['node', '-e', script, str(front)], check=True)
