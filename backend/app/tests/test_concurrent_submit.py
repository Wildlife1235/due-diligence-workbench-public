import asyncio
from contextlib import AsyncExitStack
import httpx
from ddservice.api import create_app
from ddservice.config import Settings
from ddservice.parsers import Parser
from test_supplement_scheduler import UploadClient, submission_header


def test_simultaneous_same_dossier_accepts_one_batch(tmp_path, monkeypatch):
    async def run():
        s=Settings(profile='intranet',service_key='fixture',data_dir=tmp_path,min_free_bytes=0,single_user_gate=True)
        app=create_app(s);original=Parser.parse;blocked=False;release=asyncio.Event()
        async def parse(self,path,engine='auto'):
            if blocked:await release.wait()
            return await original(self,path,engine=engine)
        monkeypatch.setattr(Parser,'parse',parse)
        async with app.router.lifespan_context(app):
            async with AsyncExitStack() as stack:
                c=await stack.enter_async_context(UploadClient(transport=httpx.ASGITransport(app),base_url='http://testserver',headers={'Authorization':'Bearer fixture'},event_hooks={'request':[submission_header]}))
                await c.get('/api/v2/session')
                data={'company':'测试公司','amount_wan':'100','type_id':'M03'}
                files={'files':('营业执照.txt','营业执照\n名称：测试公司\n注册资本：100万元'.encode())}
                assert (await c.post('/api/v2/admission')).status_code==200
                response=await c.post('/api/v2/tasks',data=data,files=files);tid=response.json()['id']
                for _ in range(200):
                    task=(await c.get('/api/v2/tasks/'+tid)).json()
                    if task['status']=='review':break
                    await asyncio.sleep(.01)
                assert task['status']=='review'
                assert (await c.post('/api/v2/admission?task_id='+tid)).status_code==200
                blocked=True
                extra={'files':('补充.txt','营业执照\n名称：测试公司\n注册资本：200万元'.encode())}
                responses=await asyncio.gather(*(c.post('/api/v2/tasks/'+tid+'/files',data=data,files=extra) for _ in range(2)))
                assert sorted(r.status_code for r in responses)==[202,409]
                task=(await c.get('/api/v2/tasks/'+tid)).json()
                assert len(task['files'])==2
                release.set()
    asyncio.run(run())
