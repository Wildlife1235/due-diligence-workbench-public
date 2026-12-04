import asyncio
import hashlib
from io import BytesIO
import json
import time
from docx import Document
from docx.oxml.ns import qn
from fastapi.testclient import TestClient
import httpx
from ddservice.api import create_app
from ddservice.config import Settings
from ddservice.clients import Clients
from ddservice.contracts import Block, ParsedDocument
from ddservice.extraction import extract_material, schema_for
from ddservice.business import REGISTRY
from ddservice.template_report import render_template
from ddservice.workflow import initial_estimate, report_candidates
from ddservice.workflow import Workflow


def model_transport():
    def handle(req):
        content=json.loads(req.content)
        if 'schema' in content['messages'][-1]['content']:
            body={'meta':{'申请人名称':{'value':'测试公司','evidence':'名称：测试公司','block_id':'text'},
                          '注册资本':{'value':'100万元','evidence':'注册资本：100万元','block_id':'text'}},'records':[]}
        else:body={'type_id':'M03'}
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(body,ensure_ascii=False)}}]})
    return httpx.MockTransport(handle)

def await_task(c,tid):
    for _ in range(100):
        task=c.get('/api/v2/tasks/'+tid).json()
        if task['status'] not in {'queued','processing'}:return task
        time.sleep(.01)
    raise AssertionError('task timed out')


def test_configured_upload_limit_applies_to_submit_and_append(tmp_path):
    settings=Settings(data_dir=tmp_path,max_task_files=3,model_base_url='http://model/v1',model_key='test')
    files=[('files',(f'执照{i}.txt','名称：测试公司\n注册资本：100万元'.encode())) for i in range(4)]
    with TestClient(create_app(settings,model_transport())) as c:
        c.get('/local')
        assert c.get('/api/v2/material-types').json()['max_task_files']==3
        data={'company':'测试公司','amount_wan':'100','type_id':'M03'}
        assert c.post('/api/v2/tasks',data=data,files=files).status_code==400
        response=c.post('/api/v2/tasks',data=data,files=files[:3])
        assert response.status_code==202
        tid=response.json()['id'];assert len(await_task(c,tid)['files'])==3
        assert c.post(f'/api/v2/tasks/{tid}/files',data=data,files=files[:1]).status_code==413

def test_task_confirmation_versions_and_download(tmp_path):
    s=Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test')
    with TestClient(create_app(s,model_transport())) as c:
        assert c.get('/api/v2/tasks').status_code==401
        assert c.get('/local').status_code==200
        assert c.get('/api/v2/tasks',headers={'Origin':'http://evil.test'}).status_code==403
        response=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'auto'},files={'files':('营业执照.txt','名称：测试公司\n注册资本：100万元'.encode())})
        assert response.status_code==202
        tid=response.json()['id'];t=await_task(c,tid)
        assert t['status']=='review' and t['fields']['注册资本']['value']=='100'
        assert t['files'][0]['extraction']['fields'][0]['evidence']=='名称：测试公司'
        body={'reviewed':True,'revision':0,'fields':{'经营地址':'人工核对地址'}}
        r=c.post('/api/v2/tasks/'+tid+'/confirm',json=body)
        assert r.status_code==200,r.text
        first=c.get(r.json()['url']).content
        assert first[:2]==b'PK'
        d=Document(BytesIO(first));txt='\n'.join(p.text for p in d.paragraphs)+''.join(cell.text for tb in d.tables for row in tb.rows for cell in row.cells)
        assert '测试公司' in txt and '100万元' in txt and '人工核对地址' in txt
        assert '{{Text' not in txt
        assert c.post('/api/v2/tasks/'+tid+'/confirm',json=body).status_code==409
        body.update(revision=1,fields={'经营地址':'第二版地址'})
        r2=c.post('/api/v2/tasks/'+tid+'/confirm',json=body)
        assert r2.status_code==200
        assert c.get(r.json()['url']).content==first
        assert c.get(r2.json()['url']).content!=first
    with TestClient(create_app(s,model_transport())) as c:
        c.get('/local');assert c.get('/api/v2/tasks/'+tid).json()['revision']==2


def test_failed_model_not_allowed_to_generate(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as c:
        c.get('/local')
        r=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'20','type_id':'M31'},files={'files':('申请书.txt','申请金额：20万元'.encode())})
        tid=r.json()['id'];t=await_task(c,tid)
        assert not t['files'][0]['extraction']['fields']
        assert c.post('/api/v2/tasks/'+tid+'/confirm',json={'reviewed':True,'revision':0,'fields':{}}).status_code==409


def test_failed_file_retry_endpoint_only_reprocesses_that_file(tmp_path):
    calls=0
    def handler(req):
        nonlocal calls;calls+=1
        if calls==1:return httpx.Response(503,json={})
        body={'meta':{'申请人名称':{'value':'测试公司','evidence':'名称：测试公司','block_id':'text'},
                      '注册资本':{'value':'100万元','evidence':'注册资本：100万元','block_id':'text'}},'records':[]}
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(body,ensure_ascii=False)}}]})
    settings=Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test',attempts=1)
    with TestClient(create_app(settings,httpx.MockTransport(handler))) as c:
        c.get('/local')
        r=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'},
                 files={'files':('营业执照.txt','名称：测试公司\n统一社会信用代码：00000000000000000X\n注册资本：100万元'.encode())})
        tid=r.json()['id'];first=await_task(c,tid)
        assert first['files'][0]['status'] in {'extracted','needs_review'}
        assert first['files'][0]['extraction']['reader']=='fixed-form-label-v1'
        assert first['files'][0]['extraction']['fields']
        assert calls==0
        assert c.post(f'/api/v2/tasks/{tid}/files/0/retry').status_code==202
        second=await_task(c,tid)
        assert second['files'][0]['status'] in {'extracted','needs_review'}
        assert second['files'][0]['extraction']['fields']
        assert calls==0
        # The existing endpoint permits up to three retries per file.
        for _ in range(2):
            assert c.post(f'/api/v2/tasks/{tid}/files/0/retry').status_code==202
            await_task(c,tid)
        assert c.post(f'/api/v2/tasks/{tid}/files/0/retry').status_code==409


def test_retry_batch_duration_excludes_idle_time(tmp_path):
    settings=Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test')
    with TestClient(create_app(settings,model_transport())) as c:
        c.get('/local')
        response=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'},
                        files={'files':('执照.txt','名称：测试公司\n注册资本：100万元'.encode())})
        tid=response.json()['id'];await_task(c,tid)
        path=tmp_path/'tasks'/tid/'task.json'
        task=json.loads(path.read_text());task['started_at']='2020-01-01T00:00:00+00:00'
        path.write_text(json.dumps(task,ensure_ascii=False))
        assert c.post(f'/api/v2/tasks/{tid}/files/0/retry').status_code==202
        task=await_task(c,tid)
        assert task['actual_seconds']>3600
        assert 0<=task['batch_actual_seconds']<30


def test_fixed_form_model_retry_is_single_request_and_reuses_parse(tmp_path):
    calls=[]
    def handler(req):
        calls.append(req)
        answer={'fields':[{'field':'经营地址','value':'测试路1号',
                           'evidence':'通讯地址：测试路1号','block_id':'text'}]}
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(answer,ensure_ascii=False)}}]})
    settings=Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test')
    source='营业执照\n统一社会信用代码：91360100MA0000000X\n名称：测试公司\n通讯地址：测试路1号'
    with TestClient(create_app(settings,httpx.MockTransport(handler))) as c:
        c.get('/local')
        response=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'},
                        files={'files':('营业执照.txt',source.encode())})
        tid=response.json()['id'];first=await_task(c,tid)
        assert first['files'][0]['extraction']['model_requests']==0
        assert not calls
        assert c.post(f'/api/v2/tasks/{tid}/files/0/model-retry').status_code==202
        second=await_task(c,tid)
        assert second['files'][0]['reused_parse'] is True
        assert second['files'][0]['extraction']['model_requests']==1
        assert len(calls)==1
        extraction=second['files'][0]['extraction']
        assert any(x['field']=='经营地址' for x in extraction['model_candidates'])
        assert not any(x['field']=='经营地址' for x in extraction['fields'])
        assert c.post(f'/api/v2/tasks/{tid}/files/0/model-retry').status_code==409


def test_single_file_can_be_replaced_and_reprocessed(tmp_path):
    settings=Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test')
    with TestClient(create_app(settings,model_transport())) as c:
        c.get('/local')
        response=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'},
            files={'files':('旧材料.txt','名称：测试公司\n注册资本：100万元'.encode())})
        tid=response.json()['id'];await_task(c,tid)
        replaced=c.post(f'/api/v2/tasks/{tid}/files/0/replace',files={'file':('新营业执照.txt','名称：测试公司\n注册资本：100万元'.encode())})
        assert replaced.status_code==202,replaced.text
        task=await_task(c,tid)
        assert task['files'][0]['name']=='新营业执照.txt'
        assert task['files'][0]['replacement_count']==1
        assert task['files'][0]['extraction']['fields']


def test_explicit_incomplete_confirmation_generates_draft(tmp_path):
    settings=Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test')
    with TestClient(create_app(settings,model_transport())) as c:
        c.get('/local')
        response=c.post('/api/v2/tasks',data={'company':'甲公司','amount_wan':'100','type_id':'M03'},
            files={'files':('乙公司营业执照.txt','名称：测试公司\n注册资本：100万元'.encode())})
        tid=response.json()['id'];task=await_task(c,tid)
        body={'reviewed':True,'revision':0,'fields':{},'allow_incomplete':True}
        result=c.post('/api/v2/tasks/'+tid+'/confirm',json=body)
        assert result.status_code==200,result.text
        assert result.json()['status']=='draft'
        assert result.json()['formal_ready'] is False
        assert 0<result.json()['filled_count']<=result.json()['total_count']
        refreshed=c.get('/api/v2/tasks/'+tid).json()
        assert refreshed['reports'][-1]['status']=='draft'


def test_ready_confirmation_is_formal_even_if_incomplete_allowed(tmp_path,monkeypatch):
    import ddservice.workflow as workflow
    settings=Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test')
    with TestClient(create_app(settings,model_transport())) as c:
        c.get('/local')
        response=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'},
                        files={'files':('执照.txt','名称：测试公司\n注册资本：100万元'.encode())})
        tid=response.json()['id'];await_task(c,tid)
        original=workflow.refresh_report_fields
        def ready(task):
            original(task);task['diligence']['formal_ready']=True
        monkeypatch.setattr(workflow,'refresh_report_fields',ready)
        monkeypatch.setattr(workflow,'generation_blockers',lambda task:[])
        result=c.post(f'/api/v2/tasks/{tid}/confirm',json={'reviewed':True,'revision':0,'fields':{},'allow_incomplete':True})
        assert result.status_code==200,result.text
        body=result.json()
        assert body['status']=='formal' and body['formal_ready'] is True
        assert 0<body['filled_count']<=body['total_count']
        assert c.get('/api/v2/tasks/'+tid).json()['reports'][-1]['status']=='formal'


def test_all_registered_types_have_schema():
    for row in REGISTRY:
        _,s=schema_for(row['type_id']);assert s['meta'] or s['records']


def test_grouped_transactions_keep_equal_amounts_and_zero():
    async def run():
        record={'in_amount':{'value':'100','evidence':'转入100 余额0','block_id':'text'},'balance':{'value':'0','evidence':'转入100 余额0','block_id':'text'}}
        content={'meta':{},'records':[record,record]}
        transport=httpx.MockTransport(lambda req:httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(content)}}]}))
        c=Clients(Settings(model_base_url='http://model/v1',model_key='test'),transport)
        try:
            result=await extract_material(ParsedDocument('id','hash','流水.txt','local',blocks=[Block('text','转入100 余额0\n转入100 余额0','native')]),'M11',c)
            assert len(result['records'])==2
            assert result['records'][0]['fields']['balance']['value']=='0'
        finally:await c.close()
    asyncio.run(run())


def test_other_company_is_not_merged():
    task={'company':'申请企业','template':'puhui','amount_wan':'100','files':[{'name':'另一企业执照','extraction':{'type_id':'M03','fields':[{'field':'申请人名称','value':'另一企业'},{'field':'注册资本','value':'999万'}]}}]}
    fields,warnings=report_candidates(task)
    assert fields['注册资本']['value']=='' and warnings


def test_all_three_templates_preserve_seventh_shareholder_and_no_tokens():
    for code in ['template2','puhui','template3']:
        b,check=render_template(code,{'报告字段':{'申请人名称':'样例企业','股权比例6':'7%','主要股东6':'第七股东','期限_借款人申请':'12个月'}})
        d=Document(BytesIO(b));text=''.join(n.text or '' for n in d.element.iter() if n.tag.endswith('}t'))
        assert '第七股东' in text and '7%' in text and '12个月' in text
        assert '{{Text' not in text
        assert not check['unknown_tokens'],check


def test_workflow_processes_uploaded_files_in_parallel(tmp_path):
    class Parser:
        active=0;peak=0
        async def parse(self,path,engine='auto'):
            self.active+=1;self.peak=max(self.peak,self.active)
            await asyncio.sleep(.03);self.active-=1
            return ParsedDocument(path.stem,'hash',path.name,'local',blocks=[Block('text','名称：测试公司 注册资本：100万元','native')])
    class Client:
        settings=Settings(data_dir=tmp_path,file_concurrency=3,task_concurrency=1,model_concurrency=3)
        async def model(self,system,user,**kwargs):
            return {'meta':{'申请人名称':{'value':'测试公司','evidence':'名称：测试公司','block_id':'text'},
                            '注册资本':{'value':'100万元','evidence':'注册资本：100万元','block_id':'text'}},'records':[]}
    async def run():
        parser=Parser();workflow=Workflow(Client.settings,Client(),parser);tid='a'*32
        folder=workflow.folder(tid);folder.mkdir(parents=True)
        files=[]
        for i in range(3):
            name=f'input-{i}.txt';(folder/name).write_text('fixture')
            files.append({'id':str(i),'name':f'执照{i}.txt','stored':name,'status':'queued'})
        workflow.save({'id':tid,'company':'测试公司','amount_wan':'100','template':'puhui','type_id':'M03','engine':'auto',
                       'status':'queued','created_at':'now','message':'','files':files,'reports':[],'revision':0})
        await workflow.process(tid)
        result=workflow.read(tid)
        assert parser.peak==3
        assert all(f['status'] in {'extracted','needs_review'} for f in result['files'])
    asyncio.run(run())


def test_time_estimate_scales_with_pages_and_ocr_cost():
    assert initial_estimate('a.pdf',1000,12,'auto')>initial_estimate('a.pdf',1000,1,'auto')
    assert initial_estimate('a.pdf',1000,4,'ocr')>initial_estimate('a.pdf',1000,4,'auto')
    assert Settings().attempts==2 and Settings().timeout==30


def test_single_file_can_be_cancelled_without_cancelling_sibling(tmp_path):
    class Parser:
        async def parse(self,path,engine='auto'):
            if path.name.startswith('input-0'):await asyncio.sleep(2)
            return ParsedDocument(path.stem,'hash',path.name,'local',blocks=[Block('text','名称：测试公司 注册资本：100万元','native')])
    class Client:
        settings=Settings(data_dir=tmp_path,file_concurrency=2,task_concurrency=1)
        async def model(self,system,user,**kwargs):
            return {'meta':{'申请人名称':{'value':'测试公司','evidence':'名称：测试公司','block_id':'text'},
                            '注册资本':{'value':'100万元','evidence':'注册资本：100万元','block_id':'text'}},'records':[]}
    async def run():
        workflow=Workflow(Client.settings,Client(),Parser());tid='b'*32;folder=workflow.folder(tid);folder.mkdir(parents=True)
        files=[]
        for i in range(2):
            stored=f'input-{i}.txt';(folder/stored).write_text('fixture')
            files.append({'id':str(i),'name':f'f{i}.txt','stored':stored,'status':'queued','estimated_seconds':10})
        workflow.save({'id':tid,'company':'测试公司','amount_wan':'100','template':'puhui','type_id':'M03','engine':'auto',
                       'status':'queued','created_at':'now','message':'','files':files,'reports':[],'revision':0})
        root=asyncio.create_task(workflow.process(tid))
        for _ in range(50):
            if workflow.file_tasks.get(tid,{}).get('0'):break
            await asyncio.sleep(.01)
        workflow.file_tasks[tid]['0'].cancel()
        await root
        result=workflow.read(tid)
        assert result['files'][0]['status']=='interrupted'
        assert result['files'][1]['status'] in {'extracted','needs_review'}
    asyncio.run(run())



def test_completed_bank_report_is_reference_not_customer_evidence(tmp_path):
    reference_hash=hashlib.sha256(b'%PDF-reference').hexdigest()
    from ddservice import workflow as workflow_module
    workflow_module.REFERENCE_OUTPUTS[reference_hash]={'name':'银行人工尽调成品样例','purpose':'仅作参考'}
    class Parser:
        async def parse(self,path,engine='auto'):
            return ParsedDocument(reference_hash[:24],reference_hash,path.name,'local',blocks=[Block('text','银行人工尽调成品','native')],status='complete')
    class Client:
        settings=Settings(data_dir=tmp_path)
        async def model(self,*args,**kwargs):raise AssertionError('成品参考不应进入客户抽取')
    async def run():
        workflow=Workflow(Client.settings,Client(),Parser());tid='c'*32;folder=workflow.folder(tid);folder.mkdir(parents=True)
        (folder/'input-0.pdf').write_bytes(b'%PDF-reference')
        workflow.save({'id':tid,'company':'甲公司','amount_wan':'100','template':'puhui','type_id':'auto','engine':'auto',
                       'status':'queued','created_at':'now','message':'','files':[{'id':'0','name':'调查报告.pdf','stored':'input-0.pdf','status':'queued'}],
                       'reports':[],'revision':0})
        await workflow.process(tid);result=workflow.read(tid)
        assert result['files'][0]['status']=='reference'
        assert result['files'][0]['role']=='reference_output'
        assert '未提取到有效字段' not in '。'.join(result['warnings'])
    asyncio.run(run())


def test_generated_reports_preserve_original_bank_layout():
    from zipfile import ZipFile
    from ddservice.template_report import ASSETS
    for code in ('template2', 'puhui', 'template3'):
        content, checks = render_template(code, {'报告字段': {'申请人名称': '版式验证企业'}}, with_sources=False)
        assert checks['layout_profile'] == 'bank-original-20260930.1'
        assert not checks['unknown_tokens'] and not checks['missing_template_tokens'] and not checks['residual_tokens']
        original = Document(ASSETS / 'templates' / (code + '.docx'))
        document = Document(BytesIO(content))
        assert document.element.body.sectPr.xml == original.element.body.sectPr.xml
        for tag in ('tblGrid', 'tcPr', 'rPr'):
            assert [n.xml for n in document.element.iter(qn('w:' + tag))] == [n.xml for n in original.element.iter(qn('w:' + tag))]
        with ZipFile(ASSETS / 'templates' / (code + '.docx')) as source, ZipFile(BytesIO(content)) as output:
            for name in source.namelist():
                if name in ('word/styles.xml', 'word/numbering.xml', 'word/fontTable.xml') or name.startswith(('word/media/', 'word/theme/')):
                    assert output.read(name) == source.read(name), name


def test_append_materials_and_explicit_review(tmp_path):
    """One task grows from one to three files; existing extraction isn't rerun."""
    settings=Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test')
    with TestClient(create_app(settings,model_transport())) as c:
        c.get('/local')
        data={'company':'测试公司','amount_wan':'100','type_id':'M03'}
        r=c.post('/api/v2/tasks',data=data,files={'files':('营业执照.txt','名称：测试公司\n注册资本：100万元'.encode())})
        assert r.status_code==202,r.text
        tid=r.json()['id'];before=await_task(c,tid);original=before['files'][0]
        review_url=f'/api/v2/tasks/{tid}/files/0/review'
        assert c.post(review_url,json={'token':'stale'}).status_code==409
        assert c.post(review_url,json={'token':original['review_token']}).status_code==200
        assert c.get('/api/v2/tasks/'+tid).json()['files'][0]['reviewed'] is True
        added=c.post(f'/api/v2/tasks/{tid}/files',data=data,files=[
            ('files',('补充一.txt','名称：测试公司\n注册资本：100万元\n补充一'.encode())),
            ('files',('补充二.txt','名称：测试公司\n注册资本：100万元\n补充二'.encode()))])
        assert added.status_code==202,added.text
        assert added.json()['id']==tid
        after=await_task(c,tid)
        assert len(after['files'])==3
        assert after['files'][0]['finished_at']==original['finished_at']
        assert after['files'][0]['extraction']==original['extraction']
        assert after['files'][0]['reviewed'] is True
        assert after['files'][1]['reviewed'] is False
        rejected=c.post(f'/api/v2/tasks/{tid}/files',data=data,files={'files':('bad.exe',b'bad')})
        assert rejected.status_code==415
        assert len(c.get('/api/v2/tasks/'+tid).json()['files'])==3
        # A changed result must invalidate the old confirmation, even after reload.
        path=tmp_path/'tasks'/tid/'task.json';stored=json.loads(path.read_text())
        stored['files'][0]['subject_role']='controller';path.write_text(json.dumps(stored))
        assert c.get('/api/v2/tasks/'+tid).json()['files'][0]['reviewed'] is False
