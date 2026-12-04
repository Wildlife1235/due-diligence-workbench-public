import asyncio
import secrets
from contextlib import AsyncExitStack

import httpx
from ddservice.api import create_app
from ddservice.config import Settings
from ddservice.parsers import Parser
import ddservice.workflow as workflow_module


async def submission_header(request):
    if request.method=='POST' and (request.url.path=='/api/v2/tasks' or request.url.path.endswith('/files')):
        request.headers.setdefault('X-Submission-Key',secrets.token_hex(16))


class UploadClient(httpx.AsyncClient):
    async def post(self, url, **kwargs):
        path=str(url)
        if path=='/api/v2/tasks' or (path.startswith('/api/v2/tasks/') and path.endswith('/files')):
            headers=dict(kwargs.pop('headers',{}))
            key=headers.setdefault('X-Submission-Key',secrets.token_hex(16))
            tid=path.split('/')[4] if path.endswith('/files') else None
            permit=await super().post('/api/v2/upload-reservations',json={'key':key,'task_id':tid})
            if permit.status_code!=200:return permit
            if permit.json().get('permit'):headers['X-Upload-Permit']=permit.json()['permit']
            kwargs['headers']=headers
            self.file_posts=getattr(self,'file_posts',0)+1
        return await super().post(url,**kwargs)


def test_supplement_shared_fifo_and_real_running_limit(tmp_path, monkeypatch):
    async def run():
        settings=Settings(profile='intranet',service_key='fixture',data_dir=tmp_path,
                          min_free_bytes=0,single_user_gate=True,task_concurrency=2,task_queue_capacity=2)
        app=create_app(settings)
        original=workflow_module.extract_material
        slow=False
        release={key:asyncio.Event() for key in ['0','1','first-c','3']}
        started=[]; active=0; peak=0
        async def extract(doc,*args,**kwargs):
            nonlocal active,peak
            marker=doc.blocks[0].text.splitlines()[0]
            if slow and marker in release:
                started.append(marker);active+=1;peak=max(peak,active)
                try:await release[marker].wait()
                finally:active-=1
            return await original(doc,*args,**kwargs)
        monkeypatch.setattr(workflow_module,'extract_material',extract)
        async with app.router.lifespan_context(app):
            async with AsyncExitStack() as stack:
                clients=[]
                for _ in range(6):
                    c=await stack.enter_async_context(UploadClient(transport=httpx.ASGITransport(app),base_url='http://testserver',headers={'Authorization':'Bearer fixture'},event_hooks={'request':[submission_header]}))
                    assert (await c.get('/api/v2/session')).status_code==200
                    clients.append(c)
                a,b,c,d,e,new=clients
                data={'company':'测试公司','amount_wan':'100','type_id':'M03'}
                def upload(marker):
                    return {'files':('营业执照.txt',f'{marker}\n营业执照\n名称：测试公司\n统一社会信用代码：91360100123456789X\n注册资本：100万元'.encode(),'text/plain')}
                async def wait_for(predicate):
                    for _ in range(300):
                        if await predicate():return
                        await asyncio.sleep(.01)
                    raise AssertionError('timeout')
                async def status(client,tid):
                    return (await client.get('/api/v2/tasks/'+tid)).json()
                async def completed(client,tid):
                    return (await status(client,tid))['status'] not in {'queued','processing'}
                ids=[]
                # Establish eligibility independently for three browser sessions.
                for client,marker in ((a,'first-a'),(c,'first-c'),(d,'first-d'),(e,'first-e')):
                    assert (await client.post('/api/v2/admission')).status_code==200
                    key=secrets.token_hex(16)
                    response=await client.post('/api/v2/tasks',data=data,files=upload(marker),headers={'X-Submission-Key':key})
                    assert response.status_code==202,response.text
                    tid=response.json()['id'];ids.append(tid)
                    if client is a:
                        repeated=await client.post('/api/v2/tasks',data=data,files=upload(marker),headers={'X-Submission-Key':key})
                        assert repeated.status_code==202 and repeated.json()['id']==tid
                        assert len(list((tmp_path/'tasks').glob('*/task.json')))==1
                        assert (await a.get('/api/v2/session/current-task')).json()['id']==tid
                        assert (await b.get('/api/v2/session/current-task')).json()['id'] is None
                    await wait_for(lambda:completed(client,tid))
                    result=await status(client,tid)
                    assert result['status']=='review',result['message']
                aid,cid,did,eid=ids
                # A forged header and another browser's archive cannot acquire bypass.
                assert (await b.post('/api/v2/admission')).status_code==200
                assert (await new.post('/api/v2/admission?task_id='+aid,headers={'X-Return-User':'true'})).status_code==409
                assert (await a.post('/api/v2/admission?task_id='+aid)).status_code==200
                slow=True
                ar=await a.post('/api/v2/tasks/'+aid+'/files',data=data,files=upload('0'))
                assert ar.status_code==202,ar.text
                # A cannot release B's exclusive lease.
                assert (await a.post('/api/v2/admission/release')).status_code==200
                br=await b.post('/api/v2/tasks',data=data,files=upload('1'))
                assert br.status_code==202,br.text
                bid=br.json()['id']
                assert (await c.post('/api/v2/admission?task_id='+cid)).status_code==200
                cr=await c.post('/api/v2/tasks/'+cid+'/files/0/retry')
                assert cr.status_code==202,cr.text
                assert (await d.post('/api/v2/admission?task_id='+did)).status_code==200
                dr=await d.post('/api/v2/tasks/'+did+'/files',data=data,files=upload('3'))
                assert dr.status_code==202,dr.text
                async def two_started():return len(started)>=2
                await wait_for(two_started)
                assert set(started)=={'0','1'} and peak==2
                assert (await status(c,cid))['status']=='queued'
                assert (await new.post('/api/v2/admission')).status_code==409
                assert (await c.post('/api/v2/tasks/'+cid+'/files',data=data,files=upload('duplicate'))).status_code==409
                # Queue full does not create a task or mutate existing files.
                assert (await e.post('/api/v2/admission?task_id='+eid)).status_code==200
                before=len((await status(e,eid))['files'])
                key=secrets.token_hex(16)
                file_posts=e.file_posts
                full=await e.post('/api/v2/tasks/'+eid+'/files',data=data,files=upload('4'),headers={'X-Submission-Key':key})
                assert full.status_code==429 and full.json()['detail']=='queue_full'
                assert e.file_posts==file_posts
                assert len((await status(e,eid))['files'])==before
                release['1'].set()
                async def three_started():return len(started)>=3
                await wait_for(three_started)
                assert set(started[:2])=={'0','1'} and started[2:] == ['first-c']
                retried=await e.post('/api/v2/tasks/'+eid+'/files',data=data,files=upload('4'),headers={'X-Submission-Key':key})
                assert retried.status_code==202,retried.text
                repeat=await e.post('/api/v2/tasks/'+eid+'/files',data=data,files=upload('4'),headers={'X-Submission-Key':key})
                assert repeat.status_code==202 and repeat.json()['id']==eid
                assert len((await status(e,eid))['files'])==before+1
                lookup=await new.get('/api/v2/submissions/'+key)
                assert lookup.json()['id'] is None
                assert (await e.get('/api/v2/submissions/'+key)).json()['id']==eid
                release['0'].set()
                async def four_started():return len(started)>=4
                await wait_for(four_started)
                assert set(started[:2])=={'0','1'} and started[2:]==['first-c','3'] and peak<=2
                for event in release.values():event.set()
                for client,tid in ((a,aid),(b,bid),(c,cid),(d,did),(e,eid)):
                    await wait_for(lambda client=client,tid=tid:completed(client,tid))
                    assert (await status(client,tid))['status']=='review'
    asyncio.run(run())


def test_qualification_partial_failure_and_prior_grant_survive(tmp_path, monkeypatch):
    from ddservice.contracts import CapabilityError
    async def run():
        settings=Settings(profile='intranet',service_key='fixture',data_dir=tmp_path,min_free_bytes=0,single_user_gate=True)
        app=create_app(settings);original=Parser.parse
        async def parse(self,path,engine='auto'):
            if path.read_text().startswith('bad'):raise CapabilityError('synthetic_failure')
            return await original(self,path,engine=engine)
        monkeypatch.setattr(Parser,'parse',parse)
        async with app.router.lifespan_context(app):
            async with AsyncExitStack() as stack:
                clients=[]
                for _ in range(3):
                    client=await stack.enter_async_context(UploadClient(transport=httpx.ASGITransport(app),base_url='http://testserver',headers={'Authorization':'Bearer fixture'},event_hooks={'request':[submission_header]}))
                    await client.get('/api/v2/session');clients.append(client)
                a,b,c=clients
                data={'company':'测试公司','amount_wan':'100','type_id':'M03'}
                good='营业执照\n名称：测试公司\n注册资本：100万元'.encode()
                bad=b'bad synthetic document'
                async def task(client,tid):return (await client.get('/api/v2/tasks/'+tid)).json()
                async def wait(client,tid):
                    for _ in range(300):
                        t=await task(client,tid)
                        if t['status'] not in {'queued','processing'}:return t
                        await asyncio.sleep(.01)
                    raise AssertionError('timeout')
                assert (await a.post('/api/v2/admission')).status_code==200
                r=await a.post('/api/v2/tasks',data=data,files=[('files',('a.txt',good)),('files',('b.txt',bad))])
                tid=r.json()['id']; t=await wait(a,tid)
                assert t['status']=='review' and [f['status'] for f in t['files']].count('failed')==1
                assert (await b.post('/api/v2/admission')).status_code==200
                assert (await c.post('/api/v2/admission?task_id='+tid)).status_code==409
                assert (await c.post('/api/v2/tasks/'+tid+'/files/0/retry')).status_code==409
                assert (await a.post('/api/v2/admission?task_id='+tid)).status_code==200
                r=await a.post('/api/v2/tasks/'+tid+'/files',data=data,files={'files':('fail.txt',bad+b'2')})
                assert r.status_code==202
                t=await wait(a,tid)
                # Earlier successful material remains available for review.
                assert t['status']=='review' and t['files'][-1]['status']=='failed'
                assert (await a.post('/api/v2/admission?task_id='+tid)).status_code==200
                assert (await c.post('/api/v2/admission?task_id='+tid)).status_code==409
                assert (await b.post('/api/v2/admission/release')).status_code==200
                assert (await a.post('/api/v2/admission/release')).status_code==200
                # A new all-failed archive cannot acquire bypass for its owner.
                assert (await c.post('/api/v2/admission')).status_code==200
                r=await c.post('/api/v2/tasks',data=data,files={'files':('bad.txt',bad)})
                tid2=r.json()['id'];t=await wait(c,tid2)
                assert t['status']=='failed'
                assert (await b.post('/api/v2/admission')).status_code==200
                assert (await c.post('/api/v2/admission?task_id='+tid2)).status_code==409
    asyncio.run(run())


def test_restart_marks_running_and_queued_interrupted_and_releases_lease(tmp_path, monkeypatch):
    async def run():
        settings=Settings(profile='intranet',service_key='fixture',data_dir=tmp_path,min_free_bytes=0,task_concurrency=1)
        entered=asyncio.Event()
        async def blocked(self,path,engine='auto'):
            entered.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(Parser,'parse',blocked)
        app=create_app(settings);ids=[]
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://testserver',headers={'Authorization':'Bearer fixture'}) as c:
                await c.get('/api/v2/session')
                for i in range(2):
                    r=await c.post('/api/v2/tasks',data={'company':f'测试公司{i}','amount_wan':'100','type_id':'M03'},files={'files':('营业执照.txt',b'fixture')})
                    assert r.status_code==202
                    ids.append(r.json()['id'])
                await asyncio.wait_for(entered.wait(),2)
                statuses=[(await c.get('/api/v2/tasks/'+tid)).json()['status'] for tid in ids]
                assert statuses==['processing','queued']
        restarted=create_app(settings)
        async with restarted.router.lifespan_context(restarted):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(restarted),base_url='http://testserver',headers={'Authorization':'Bearer fixture'}) as c:
                statuses=[(await c.get('/api/v2/tasks/'+tid)).json()['status'] for tid in ids]
                assert statuses==['interrupted','interrupted']
                runtime=(await c.get('/api/v2/runtime')).json()
                assert runtime['active']['tasks']==0
    asyncio.run(run())
