import json
from copy import deepcopy
import pytest
from fastapi.testclient import TestClient
from ddservice.api import create_app
from ddservice.config import Settings
from ddservice.material_routes import compose_report
from ddservice.material_state import field_gaps, attach_field_review_alerts
from ddservice.review_preview import field_evidence
from ddservice.template_report import mapping_for
from ddservice.validation import financial_candidates
from test_workflow import await_task, model_transport
from test_logic_regression import finance_row, task_for
from test_material_routes import fixture, item


def test_asset_split_records_group_by_page_and_never_mix_other_owners():
    t=fixture('M06'); d=t['files'][-1]['extraction']
    def r(page,k,v):
        f=item(k,v,'page-'+str(page));f['page']=page
        return {'chunk':page,'fields':{k:f}}
    records=[r(2,'产权人','虚构张某'),r(2,'房产地址','测试路一号'),r(2,'面积','100平方米'),r(2,'共有情况','单独所有'),
             r(6,'产权人','虚构张某'),r(6,'房产地址','测试路二号'),r(6,'面积','80平方米'),
             r(3,'产权人','其他张某'),r(3,'房产地址','不应写入的地址'),
             r(4,'产权人','虚构张某'),r(4,'产权人','其他张某'),r(4,'房产地址','多人页不应写入')]
    d['records']=records;d['fields']=[v for r0 in records for v in r0['fields'].values()]
    d['warnings']=['第5页二维码及附图乱码','未抽取到房产地址、产权人、面积等关键明细，提供的文本仅包含证书标题及法律声明。','当前页面为房产证附图页，未提取到房产地址等信息']
    fields,_=compose_report(t); value=fields['实际控制人主要资产明细']['value']
    assert '测试路一号' in value and '测试路二号' in value and '100平方米' in value and '80平方米' in value and '其他张某' not in value and '不应写入' not in value
    assert '购置原价与市场估价待人工补充核实' in value
    attach_field_review_alerts(t,fields)
    assert not any(a['level']=='warn' for a in fields['实际控制人主要资产明细'].get('review_alerts',[]))


def test_reference_evidence_deduplicates_limits_and_never_adopts():
    files=[{'id':str(i),'name':f'{i}.pdf','sha256':str(i),'extraction':{'fields':[]}} for i in range(9)]
    files[2]['excluded']=True; files[3]['role']='reference_output'
    task={'files':files,'fields':{'用地面积':{'source':'missing','evidence':[],
        'review_alerts':[{'file_id':'0','message':'核对'}], 'gap':{'label':'待补充','files':[{'id':str(i)} for i in range(9)]}}}}
    sources=field_evidence(task,'用地面积')
    assert len(sources)==6 and len({s['id'] for s in sources})==6
    assert all(s['source_role']=='reference_check' and s['adoptable'] is False and not s['value'] for s in sources)
    assert '2' not in [s['id'] for s in sources] and '3' not in [s['id'] for s in sources]


def test_reference_evidence_http_preview(tmp_path,monkeypatch):
    import ddservice.workflow as workflow
    with TestClient(create_app(Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test'),model_transport())) as c:
        c.get('/local'); r=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'},files={'files':('营业执照.txt','名称：测试公司'.encode())})
        tid=r.json()['id'];await_task(c,tid)
        def refresh(t):
            t['fields']['用地面积']={'value':'','source':'missing','evidence':[], 'gap':{'label':'待补充','files':[{'id':t['files'][0]['id']}]}}
        monkeypatch.setattr(workflow,'refresh_report_fields',refresh)
        (tmp_path/'tasks'/tid/'task.json').touch()
        url=f'/api/v2/tasks/{tid}/field-evidence';sources=c.get(url,params={'field':'用地面积'}).json()['sources']
        assert sources and not sources[0]['adoptable'] and sources[0]['source_role']=='reference_check'
        preview=c.get(url,params={'field':'用地面积','index':0,'source_key':sources[0]['source_key']})
        assert preview.status_code==200 and preview.json()['original_url'] and preview.json()['kind']=='text'


@pytest.mark.parametrize('template',['puhui','template2'])
def test_currency_mapping_uses_correct_period_units_and_info(template):
    t=task_for([finance_row('2024','货币资金','1119957.34'),finance_row('2025','货币资金','166712.56')]);t['template']=template
    candidates,_,_=financial_candidates(t,mapping_for(template))
    for period,expected in ([('本期','16.67'),('上期','112.00')] if template=='puhui' else [('本期','16.67')]):
        target=f'现金及银行存款、微信、支付宝（{period}）' if template=='puhui' else '现金及银行存款、微信、支付宝'
        row=candidates[target][0]
        assert row['value']==expected and '货币资金' in row['review_hint']
    t['files'][0].update(id='f',name='财报.pdf',status='extracted')
    fields,_=compose_report(t)
    attach_field_review_alerts(t,fields)
    target='现金及银行存款、微信、支付宝（本期）' if template=='puhui' else '现金及银行存款、微信、支付宝'
    assert any(a['level']=='info' for a in fields[target]['review_alerts'])


def test_optional_only_with_objective_prerequisites():
    def f(v=''):return {'source':'material' if v else 'missing','value':v,'evidence':[]}
    fields={k:f() for k in ['主要股东2','股权比例2','担保对象','担保期限','风险描述','本行担保金额','他行担保金额','其他或有负债','预收款项（本期）','应收账款（本期）','营业费用（上期）']}
    fields.update({'主要股东':f('甲'),'股权比例':f('100%'),'借款人对外担保具体情况':f('无对外担保'), '资产总计（本期）':f('10'),'负债合计（本期）':f('5')})
    t={'template':'puhui','files':[]};field_gaps(t,fields)
    for k in ('主要股东2','股权比例2','担保对象','担保期限','风险描述','本行担保金额','他行担保金额','其他或有负债','预收款项（本期）'):
        assert fields[k]['gap'].get('optional_empty') and fields[k]['source']=='missing'
    assert not fields['应收账款（本期）']['gap'].get('optional_empty')
    assert not fields['营业费用（上期）']['gap'].get('optional_empty')
    t['files']=[{'id':'x','name':'担保.pdf','extraction':{'type_id':'M23'}}];field_gaps(t,fields)
    assert not fields['担保对象']['gap'].get('optional_empty')
