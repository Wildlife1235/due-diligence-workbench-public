import asyncio
import copy
from io import BytesIO
import json

from docx import Document
from docx.oxml.ns import qn
from fastapi.testclient import TestClient
import httpx
import pytest

from ddservice.api import create_app
from ddservice.config import Settings
from ddservice.clients import Clients
from ddservice.credit_assessment import ASSESSMENT_FIELD, update_assessment
from ddservice.external_data import ExternalData
from ddservice.review_preview import template_preview
from ddservice.template_report import render_template
from ddservice.workflow import apply_subject_checks
from test_workflow import model_transport, await_task
from test_external_data import task as external_task, response, data_for


def case(code='puhui'):
    values = {'资产总计（本期）':'200', '负债合计（本期）':'80', '流动资产合计（本期）':'100',
              '流动负债合计（本期）':'50', '存货（本期）':'20', '净利润（本期）':'10',
              '营业收入（本期）':'150', '申请授信额度':'100', '授信用途_借款人申请':'采购',
              '期限_借款人申请':'12个月', '借款人征信情况及不良记录':'已提供完整征信，待调查人核对',
              '对现金流的分析':'已核验流水，经营回款待调查人确认', '资产负债率':'', '流动比率':'',
              '速动比率':'', '主要财务科目':'', '风险分析':''}
    return {'company':'测试公司', 'template':code, 'fields':{k:{'value':v, 'source':'material', 'evidence':[]} for k,v in values.items()},
            'diligence':{'identity_check':{'status':'match'}, 'requirements':[]}, 'files':[]}


def test_missing_evidence_and_risk_are_distinct_and_recalculate():
    t=case();t['diligence']['requirements']=[{'label':'征信及负债风险','level':'required','status':'missing'}]
    first=update_assessment(t)
    assert first['status']=='insufficient' and '暂时无法' in first['text']
    assert t['fields']['流动比率']['value']=='2.00'
    assert t['fields']['速动比率']['value']=='1.60'
    t['fields']['负债合计（本期）']['value']='240'
    second=update_assessment(t)
    assert second['status']=='risk_review' and '高于资产总计' in second['text'] and second['changed']
    assert t['fields']['资产负债率']['value']=='120.00%'
    assert '240' in t['fields']['主要财务科目']['value'] and '240' in t['fields']['风险分析']['value']
    t['fields']['负债合计（本期）'].update(value='60',source='manual',original_value='240')
    third=update_assessment(t)
    assert third['status']=='insufficient' and third['conflicts']
    assert '人工值与原始证据不同' in third['text']


def test_unrelated_edits_reuse_assessment_and_conflicted_numbers_cannot_calculate():
    t=case();a=copy.deepcopy(update_assessment(t))
    t['fields']['联系电话']={'value':'123', 'source':'manual','evidence':[]}
    assert update_assessment(t)['updated_at']==a['updated_at']
    t['fields']['资产总计（本期）']['source']='conflict'
    assert update_assessment(t)['conflicts']
    assert t['fields']['资产负债率']['value']==''


def test_current_credit_evidence_cannot_be_erased_by_manual_narrative():
    t=case()
    t['files']=[{'id':'credit','name':'征信.txt','status':'extracted','extraction':{'type_id':'M21','fields':[
        {'field':'企业名称','value':'测试公司'},{'field':'当前逾期金额','value':'12'}]}}]
    first=update_assessment(t)
    assert first['status']=='risk_review' and '当前逾期金额' in first['text']
    t['fields']['借款人征信情况及不良记录'].update(value='无逾期',source='manual',original_value='存在逾期')
    assert update_assessment(t)['status']=='risk_review'
    assert t['credit_assessment']['conflicts']
    t['files'][0]['extraction']['fields'][0]['value']='另一家公司'
    assert '当前逾期金额' not in update_assessment(t)['text']
    t['fields']['资产总计（本期）'].update(value='0',source='material')
    update_assessment(t)
    assert t['fields']['资产负债率']['value']==''


def test_supported_credit_schema_uses_subject_and_exact_adverse_labels():
    t=case();t['files']=[{'status':'extracted','extraction':{'type_id':'M21','fields':[
        {'field':'主体名称','value':'测试公司'},{'field':'逾期金额','value':'5'},
        {'field':'五级分类','value':'次级'},{'field':'账户状态','value':'未逾期'}]}}]
    result=update_assessment(t)
    assert len(result['risks'])==2 and result['status']=='risk_review'
    assert all('未逾期' not in r for r in result['risks'])


@pytest.mark.parametrize('code',['template2','puhui','template3'])
def test_advice_in_preview_and_both_word_variants(code):
    t=case(code);advice=update_assessment(t)
    assert ASSESSMENT_FIELD in json.dumps(template_preview(code),ensure_ascii=False)
    for with_sources in (True,False):
        content,checks=render_template(code,{'报告字段':{},'授信建议':advice},with_sources=with_sources)
        text=''.join(n.text or '' for n in Document(BytesIO(content)).element.iter(qn('w:t')))
        assert text.count('初步授信建议：')==1
        assert text.index('八、授信结论') < text.index('初步授信建议：')
        assert not checks['residual_tokens']


def test_review_save_persists_optimistic_revision_and_final_word_is_consistent(tmp_path):
    calls=[]
    base=model_transport()
    def model(req):
        calls.append(str(req.url));return base.handle_request(req)
    with TestClient(create_app(Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test'),httpx.MockTransport(model))) as c:
        c.get('/local')
        created=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'},
                       files={'files':('营业执照.txt','名称：测试公司\n注册资本：100万元'.encode())})
        tid=created.json()['id'];t=await_task(c,tid)
        assert t['credit_assessment']['status']=='insufficient'
        before=len(calls)
        url=f'/api/v2/tasks/{tid}/review-fields'
        body={'revision':0,'review_revision':0,'fields':{'资产总计（本期）':'100','负债合计（本期）':'120','经营地址':'人工地址'}}
        saved=c.post(url,json=body)
        assert saved.status_code==200,saved.text
        data=saved.json();assert data['review_revision']==1
        assert data['credit_assessment']['status']=='risk_review'
        assert data['fields']['资产负债率']['value']=='120.00%'
        assert not data['diligence']['formal_ready']
        assert c.get(f'/api/v2/tasks/{tid}/field-evidence',params={'field':ASSESSMENT_FIELD}).json()=={'sources':[]}
        assert c.post(url,json=body).status_code==409
        assert c.post(url,json={'revision':0,'review_revision':1,'fields':{ASSESSMENT_FIELD:'同意授信'}}).status_code==422
        assert c.post(url,json={'revision':0,'review_revision':1,'fields':{'资产负债率':'1%'}}).status_code==422
        assert c.post(f'/api/v2/tasks/{tid}/confirm',json={'revision':0,'review_revision':0,'fields':{},'reviewed':True,'allow_incomplete':True}).status_code==409
        assert c.post(f'/api/v2/tasks/{tid}/confirm',json={'revision':0,'fields':{},'reviewed':True,'allow_incomplete':True}).status_code==409
        for _ in range(2):
            fresh=c.get(f'/api/v2/tasks/{tid}').json()
            assert fresh['fields']['资产负债率']['value']=='120.00%'
        confirmed=c.post(f'/api/v2/tasks/{tid}/confirm',json={'revision':0,'review_revision':1,'fields':{},'reviewed':True,'allow_incomplete':True})
        assert confirmed.status_code==200,confirmed.text
        old=c.get(confirmed.json()['url']).content
        text=''.join(n.text or '' for n in Document(BytesIO(old)).element.iter(qn('w:t')))
        assert data['credit_assessment']['title'] in text and '负债合计120万元' in text
        snapshot=json.loads((tmp_path/'tasks'/tid/'confirmation-v1.json').read_text())
        assert snapshot['credit_assessment']['input_hash']==fresh['credit_assessment']['input_hash']
        assert c.post(url,json={'revision':1,'review_revision':1,'fields':{'负债合计（本期）':'60'}}).status_code==200
        assert c.get(confirmed.json()['url']).content==old
        assert len(calls)==before  # Saving, reviewing and exporting never call a model or paid service.
        assert len(json.loads((tmp_path/'tasks'/tid/'task.json').read_text())['review_history'])==2
        c.cookies.clear();assert c.post(url,json=body).status_code==401


def test_successful_external_data_and_uncertain_submissions_never_repeat():
    async def check():
        calls=[];checkpoints=[]
        def handle(req):
            svc=json.loads(req.content)['svcNo'];calls.append(svc)
            if svc=='SV_RHZXO_QYDBCXQQ':return httpx.Response(200,json=response(svc,{'serialnumber':'SERIAL'}))
            if svc=='SV_RHZXO_QYDBCXJG':return httpx.Response(200,json=response(svc,{'json':{'DOCUMENT':{'EDA':{'ED01':{'section':'only'}}}}}))
            return httpx.Response(200,json=response(svc,{'result':data_for(svc)}))
        settings=Settings(profile='intranet',external_enabled=True)
        clients=Clients(settings,httpx.MockTransport(handle));adapter=ExternalData(settings,clients)
        t=external_task();apply_subject_checks(t)
        t['external_data']=await adapter.query(t,checkpoint=lambda:checkpoints.append(copy.deepcopy(t['external_data'])))
        before=len(calls)
        await adapter.query(t,retry=True);await adapter.query(t)
        assert len(calls)==before
        assert any(any(r.get('serialnumber')=='SERIAL' and r['status']=='pending' for r in p['results']) for p in checkpoints)
        t['company']='另一家公司';await adapter.query(t,retry=True)
        assert len(calls)==before
        await clients.close()

        calls=[]
        def failed(req):
            calls.append(str(req.url));raise httpx.ReadTimeout('unknown charge status')
        clients=Clients(settings,httpx.MockTransport(failed));adapter=ExternalData(settings,clients)
        t=external_task();apply_subject_checks(t)
        t['external_data']=await adapter.query(t)
        assert len(calls)==7  # One attempt per paid query, no transport retry.
        await adapter.query(t,retry=True);assert len(calls)==7
        await clients.close()
    asyncio.run(check())
