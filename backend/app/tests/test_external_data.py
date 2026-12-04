import asyncio
from io import BytesIO
import json
from zipfile import ZipFile

from docx import Document
from fastapi.testclient import TestClient
import httpx

from ddservice.api import create_app
from ddservice.clients import Clients
from ddservice.config import Settings
from ddservice.external_data import ExternalData, apply_external_fields, current_receipt, translated
from ddservice.workflow import apply_subject_checks

CODE = '91360700MA35H7QG5X'


def task():
    return {'company': '测试公司', 'files': [{
        'id': '0', 'name': '营业执照.txt', 'status': 'extracted',
        'extraction': {'type_id': 'M03', 'fields': [
            {'field': '申请人名称', 'value': '测试公司'},
            {'field': '统一社会信用代码', 'value': CODE}]} }]}


def response(svc, payload=None, **extras):
    return {'code': 200, 'data': {'responseList': [{
        'respName': svc[3:], 'respVal': {'appBody': {svc[3:]: payload}}}]}, **extras}


def data_for(svc):
    if svc == 'SV_TYCOO_QYJBXXOO':
        return {'name': '测试公司', 'creditCode': CODE, 'industry': 'industry公司', 'unknown': {'future': 1}}
    if svc == 'SV_TYCOO_GQJGTOOO':
        return {'path': [], 'structure': {'name': '测试公司', 'children': []}}
    if svc == 'SV_TYCOO_GQCTTOOO':
        return [{'name': '关联公司', 'children': [], 'future': '保留'}]
    if svc == 'SV_TYCOO_GQBGOOOO':
        return {'total': 1, 'items': [{'investor_name': '甲', 'ratio_after': '100%'}]}
    if svc == 'SV_TYCOO_GYSOOOOO':
        return {'suppliesYear': ['2018'], 'pageBean': {'result': [{'supplier_name': '供应商甲', 'amt': 100}]}}
    if svc == 'SV_TYCOO_KHOOOOOO':
        return {'clientsYear': ['2018'], 'pageBean': {'result': [{'client_name': '客户甲', 'amt': 80}]}}
    raise AssertionError(svc)


def test_contracts_failures_identity_and_async_credit():
    async def check():
        calls = []
        credit_count = 0
        def handle(req):
            nonlocal credit_count
            body = json.loads(req.content);calls.append((req.url.path, body))
            svc = body['svcNo']
            if svc == 'SV_RHZXO_QYDBCXQQ':
                assert body['params']['entName'] == '测试公司'
                credit_count += 1
                return httpx.Response(200, json=response(svc, {'serialnumber': 'ID-1'}))
            if svc == 'SV_RHZXO_QYDBCXJG':
                assert req.url.path.endswith('/esb/info')
                return httpx.Response(200, json={'code': 200, 'data': None})
            return httpx.Response(200, json=response(svc, {'result': data_for(svc)}))
        settings = Settings(profile='intranet', external_enabled=True, external_year='2018')
        clients = Clients(settings, httpx.MockTransport(handle))
        adapter = ExternalData(settings, clients)
        t=task();apply_subject_checks(t)
        t['external_data']=await adapter.query(t)
        assert [r['status'] for r in t['external_data']['results']] == ['success']*6+['pending', 'contract_missing']
        customer=next(b for _,b in calls if b['svcNo']=='SV_TYCOO_KHOOOOOO')
        supplier=next(b for _,b in calls if b['svcNo']=='SV_TYCOO_GYSOOOOO')
        assert customer['programId']=='t812005' and customer['params']['year']=='2018'
        assert supplier['params']['pageSize']=='20'
        before=len(calls)
        await adapter.query(t)
        assert len(calls)==before
        await adapter.query(t,retry=True)
        assert credit_count==1  # Fetch pending results without another submit.
        fields={'前五大客户稳定性':{'value':'材料已有说明','source':'material','evidence':[]}}
        warnings=[];apply_external_fields(t,fields,warnings)
        assert '客户甲' in fields['前五大客户稳定性']['value']
        assert '2018' in fields['前五大客户稳定性']['value']
        assert fields['前五大客户稳定性']['evidence'][0]['file_id']=='external-data'
        t['company']='另一家公司'
        assert all(r['status']=='stale' for r in current_receipt(t)['results'])
        fields={'前五大客户稳定性':{'value':'','source':'missing','evidence':[]}}
        apply_external_fields(t,fields,[])
        assert not fields['前五大客户稳定性']['value']
        assert translated('basic',{'industry':'industry公司','future':7}) == {'行业':'industry公司','future':7}
        await clients.close()

        def failed(req):
            svc=json.loads(req.content)['svcNo']
            if svc=='SV_TYCOO_KHOOOOOO':
                return httpx.Response(200,json=response('SV_TYCOO_GQJGTOOO',{'result':data_for('SV_TYCOO_GQJGTOOO')}))
            return httpx.Response(200,json={'code':500,'message':'WB无挡板数据','data':None})
        clients=Clients(settings,httpx.MockTransport(failed));adapter=ExternalData(settings,clients)
        t=task();apply_subject_checks(t)
        receipt=await adapter.query(t)
        assert next(r for r in receipt['results'] if r['key']=='customers')['status']=='schema_error'
        assert next(r for r in receipt['results'] if r['key']=='credit')['status']=='business_error'
        assert not any(r.get('serialnumber') for r in receipt['results'])
        await clients.close()

        def forbidden(req):
            raise AssertionError('local/ambiguous identity must not call intranet')
        clients=Clients(Settings(external_enabled=True),httpx.MockTransport(forbidden))
        t=task();apply_subject_checks(t)
        assert (await ExternalData(clients.settings,clients).query(t))['results'][0]['status']=='disabled'
        await clients.close()
        clients=Clients(settings,httpx.MockTransport(forbidden))
        t=task();t['company']='不匹配公司';apply_subject_checks(t)
        assert (await ExternalData(settings,clients).query(t))['results'][0]['status']=='blocked'
        await clients.close()
    asyncio.run(check())


def test_query_receipt_in_report_bundle_and_revision(tmp_path):
    def handle(req):
        body=json.loads(req.content)
        if 'svcNo' in body:
            svc=body['svcNo']
            if svc=='SV_RHZXO_QYDBCXQQ':
                return httpx.Response(200,json={'code':500,'message':'WB无挡板数据','data':None})
            return httpx.Response(200,json=response(svc,{'result':data_for(svc)}))
        result={'meta':{
            '申请人名称':{'value':'测试公司','evidence':'名称：测试公司','block_id':'text'},
            '统一社会信用代码':{'value':CODE,'evidence':'信用代码：'+CODE,'block_id':'text'}},'records':[]}
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(result,ensure_ascii=False)}}]})
    settings=Settings(profile='intranet',data_dir=tmp_path,model_base_url='http://model/v1',
        model_key='test',service_key='test',report_base_url='http://report.test',
        external_enabled=True,external_year='2018')
    with TestClient(create_app(settings,httpx.MockTransport(handle))) as c:
        c.headers['Authorization']='Bearer test'
        r=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'},
            files={'files':('营业执照.txt',('名称：测试公司\n信用代码：'+CODE).encode())})
        assert r.status_code==202,r.text
        tid=r.json()['id']
        from tests.test_workflow import await_task
        t=await_task(c,tid)
        assert t['external_data']['mode']=='intranet'
        assert t['external_data']['results'][0]['status']=='success'
        mixed=c.post(f'/api/v2/tasks/{tid}/confirm',
            json={'reviewed':True,'revision':0,'fields':{'申请人名称':'另一家公司'},'allow_incomplete':True})
        assert mixed.status_code==409
        assert c.post(f'/api/v2/tasks/{tid}/external-query',json={'revision':99}).status_code==409
        confirmed=c.post(f'/api/v2/tasks/{tid}/confirm',
            json={'reviewed':True,'revision':0,'fields':{},'allow_incomplete':True})
        assert confirmed.status_code==200,confirmed.text
        document=Document(BytesIO(c.get(confirmed.json()['url']).content))
        text='\n'.join(p.text for p in document.paragraphs)
        assert '附件：外数查询记录' in text and 'WB无挡板数据' not in text
        report=c.get(f'/api/v2/tasks/{tid}').json()['reports'][-1]
        bundle=c.get(f"/api/v2/tasks/{tid}/reports/{report['version']}/bundle")
        assert bundle.status_code==200,bundle.text[:100] if bundle.status_code!=200 else ''
        with ZipFile(BytesIO(bundle.content)) as archive:
            receipt=json.loads(archive.read('sources/外数查询凭证.json'))
            assert receipt['results'][0]['data']['unknown']=={'future':1}
        retry=c.post(f'/api/v2/tasks/{tid}/external-query',json={'revision':1})
        assert retry.status_code==202,retry.text
        assert await_task(c,tid)['status']=='review'
