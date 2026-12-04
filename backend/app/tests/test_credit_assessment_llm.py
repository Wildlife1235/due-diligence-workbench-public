import asyncio
import copy
import json
from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient
from ddservice.api import create_app
from ddservice.config import Settings
from ddservice.credit_assessment import update_assessment, run_llm_assessment
from test_credit_assessment import case
from test_workflow import await_task, model_transport


class Model:
    def __init__(self, output=None, fail=None, url='http://127.0.0.1:9'):
        self.output=output;self.fail=fail;self.calls=[]
        self.settings=SimpleNamespace(profile='local',model_base_url=url,model_transport='openai',model_timeout=8,model_id='mock')
    async def model(self, system, user, **kwargs):
        self.calls.append((system,user,kwargs))
        if self.fail:raise self.fail
        return self.output


def response(status='review_ready'):
    return {'status':status,'title':'可继续人工审查','summary':'根据现有数据进行人工审查。','industry_profile':'生产及服务模式',
            'strengths':['已取得部分数据'],'risk_points':['核对现金流'],'conditions':['补充材料']}


def test_manual_resolution_and_critical_discrepancies():
    t=case();t['fields']['经营范围']={'value':'新范围','source':'manual','original_value':'旧范围','evidence':[{'value':'旧范围'}]}
    row=t['fields']['营业收入（本期）'];row.update(value='150',source='manual',evidence=[{'value':'120'},{'value':'150'}])
    assert not update_assessment(t)['conflicts']
    row['value']='999'
    assert any('营业收入' in x and '差异' in x for x in update_assessment(t)['conflicts'])
    row.update(value='1,200.00',evidence=[{'value':'1，200.00','source_fields':[{'field':'单位','value':'元'}]}])
    assert not update_assessment(t)['conflicts']
    row.update(value='1.5',evidence=[{'value':'15'}])
    assert any('营业收入' in x for x in update_assessment(t)['conflicts'])


def test_rule_risk_classification():
    t=case();t['fields']['流动资产合计（本期）']['value']='86';t['fields']['流动负债合计（本期）']['value']='100'
    ca=update_assessment(t);assert ca['status']=='conditional' and ca['cautions'] and not ca['hard_risks']
    for field,value in [('净利润（本期）','-1'),('负债合计（本期）','201'),('流动资产合计（本期）','24')]:
        x=case();x['fields'][field]['value']=value
        assert update_assessment(x)['status']=='risk_review'
    x=case();x['files']=[{'id':'c','status':'extracted','extraction':{'type_id':'M21','fields':[{'field':'主体名称','value':'测试公司'},{'field':'当前逾期金额','value':'1'}]}}]
    assert update_assessment(x)['status']=='risk_review'
    x=case();x['diligence']['identity_check']['status']='mismatch';assert update_assessment(x)['status']=='risk_review'


def test_model_think_cleaning_hard_guard_and_staleness():
    async def run():
        t=case();t['fields']['经营范围']={'source':'material','value':'服务业 身份证11010519491231002X 手机13800138000','evidence':[]}
        m=Model('<think>不可见</think>```json\n'+json.dumps(response(),ensure_ascii=False)+'\n```')
        result=await run_llm_assessment(t,m)
        assert result['mode']=='llm' and result['industry_profile'] and result['strengths'] and result['conditions']
        assert '11010519491231002X' not in m.calls[0][1] and '13800138000' not in m.calls[0][1]
        assert m.calls[0][2]['attempts']==1 and m.calls[0][2]['timeout']<=30
        before=result['text'];assert update_assessment(t)['text']==before
        t['fields']['经营范围']['value']='更新经营范围';assert update_assessment(t)['ai_stale'] is True
        t['fields']['负债合计（本期）']['value']='300';guarded=await run_llm_assessment(t,m)
        assert guarded['mode']=='llm' and guarded['status']=='risk_review' and guarded['hard_risks'] and '高于资产总计' in guarded['text']
        assert not guarded['ai_stale']
    asyncio.run(run())


@pytest.mark.parametrize('out,fail', [('错误',None),('{"status":"bad","summary":"x"}',None),(None,TimeoutError())])
def test_model_errors_fall_back_to_rules(out,fail):
    t=case();r=asyncio.run(run_llm_assessment(t,Model(out,fail)));assert r['mode']=='rule' and r['fallback_reason']


def test_external_real_customer_is_not_sent_to_cloud():
    blocked_task=case();blocked_task['block_external_model']=True
    m=Model(response(),url='https://outside.example/v1');result=asyncio.run(run_llm_assessment(blocked_task,m))
    assert result['fallback_reason']=='external_model_requires_synthetic_data' and not m.calls
    demo_task=case()
    demo_task['fields']['借款人征信情况及不良记录']={'value':'【本地模拟外数·仅供联调演示】模拟：无逾期，联系人13800138000','source':'external','evidence':[]}
    cloud=Model(response(),url='https://outside.example/v1');result=asyncio.run(run_llm_assessment(demo_task,cloud))
    assert result['mode']=='llm' and len(cloud.calls)==1
    assert '13800138000' not in cloud.calls[0][1] and '模拟外数' not in cloud.calls[0][1] and '模拟外数' not in result['text']


def test_reassess_endpoint_and_no_model_on_edit(tmp_path,monkeypatch):
    from ddservice.clients import Clients
    calls=[]
    async def model(self,system,user,**kwargs):calls.append(1);return response('conditional')
    settings=Settings(data_dir=tmp_path,model_base_url='http://127.0.0.1:9',model_key='test')
    with TestClient(create_app(settings,model_transport())) as c:
        c.get('/local');r=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'},files={'files':('营业执照.txt','名称：测试公司\n注册资本：100万元'.encode())})
        tid=r.json()['id'];t=await_task(c,tid);monkeypatch.setattr(Clients,'model',model)
        url=f'/api/v2/tasks/{tid}';body={'revision':t['revision'],'review_revision':t.get('review_revision',0)}
        r=c.post(url+'/reassess',json=body);assert r.status_code==200 and r.json()['credit_assessment']['mode']=='llm' and len(calls)==1
        after=c.get(url).json();assert after['credit_assessment']['mode']=='llm' and after['credit_assessment']['ai_stale'] is False
        saved=c.post(url+'/review-fields',json={**body,'fields':{'经营范围':'人工核实的范围'}});assert saved.status_code==200 and len(calls)==1
        assert saved.json()['credit_assessment']['ai_stale'] is True
        assert c.post(url+'/reassess',json=body).status_code==409
        body['review_revision']=saved.json()['review_revision'];again=c.post(url+'/reassess',json=body)
        assert again.status_code==200 and again.json()['credit_assessment']['ai_stale'] is False and len(calls)==2
        reused=c.post(url+'/reassess',json=body)
        assert reused.status_code==200 and reused.json()['credit_assessment'].get('reused') is True and len(calls)==2
