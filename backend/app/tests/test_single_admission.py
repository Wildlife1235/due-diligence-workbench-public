"""Upload lease behaviour after separating batch scheduling from admission."""
import asyncio
import httpx
from ddservice.admission import Admission
from ddservice.api import create_app
from ddservice.config import Settings


def test_expiry_and_owner_cannot_be_released_by_another():
    now=[0]; gate=Admission(300,lambda:now[0]);a='a';b='b'
    assert gate.acquire(a)==a
    gate.release(b)
    assert gate.acquire(b) is None
    now[0]=301
    assert gate.acquire(b)==b
    assert gate.begin(b)
    now[0]=1000
    assert gate.acquire(a) is None
    gate.end(b,submitted=True)
    assert gate.acquire(a)==a
    assert not gate.begin(None)


def test_supplement_activity_coexists_with_owner_and_expires():
    now=[0];gate=Admission(300,lambda:now[0])
    assert gate.acquire('b')=='b'
    assert gate.acquire('a',eligible=True)=='a'
    assert gate.begin('a',eligible=True)
    gate.end('a',submitted=True)
    assert gate.owner=='b'
    assert gate.begin('b')
    gate.end('b',submitted=True)
    assert gate.acquire('a',eligible=True)=='a'
    assert gate.acquire('c') is None
    now[0]=301
    assert gate.acquire('c')=='c'


def test_simultaneous_sessions_allow_one_and_reject_forged_cookie(tmp_path):
    async def run():
        app=create_app(Settings(profile='intranet',service_key='fixture',data_dir=tmp_path,single_user_gate=True))
        async with app.router.lifespan_context(app):
            clients=[httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://testserver',headers={'Authorization':'Bearer fixture'}) for _ in range(20)]
            try:
                for c in clients:assert (await c.get('/api/v2/session')).status_code==200
                results=await asyncio.gather(*(c.post('/api/v2/admission') for c in clients))
                assert sum(x.status_code==200 for x in results)==1
                assert sum(x.status_code==409 for x in results)==19
                fake=await clients[0].post('/api/v2/admission',headers={'Cookie':'dd_browser=forged','X-Admission-Tab':'a'*36})
                assert fake.status_code==401
            finally:
                for c in clients:await c.aclose()
    asyncio.run(run())


def test_only_one_service_owns_data_directory(tmp_path):
    async def run():
        s=Settings(profile='intranet',service_key='fixture',data_dir=tmp_path)
        a=create_app(s);b=create_app(s)
        async with a.router.lifespan_context(a):
            try:
                async with b.router.lifespan_context(b):pass
            except RuntimeError as exc:
                assert str(exc)=='data_directory_already_in_use'
            else:raise AssertionError('second service acquired same directory')
    asyncio.run(run())


def test_legacy_review_does_not_grant_new_session_bypass(tmp_path):
    import json
    async def run():
        tid='a'*32;folder=tmp_path/'tasks'/tid;folder.mkdir(parents=True)
        (folder/'task.json').write_text(json.dumps({'id':tid,'status':'review','files':[]}),encoding='utf8')
        app=create_app(Settings(profile='intranet',service_key='fixture',data_dir=tmp_path,single_user_gate=True))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://testserver',headers={'Authorization':'Bearer fixture'}) as a, httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://testserver',headers={'Authorization':'Bearer fixture'}) as b:
                await a.get('/api/v2/session');await b.get('/api/v2/session')
                assert (await b.post('/api/v2/admission')).status_code==200
                assert (await a.post('/api/v2/admission?task_id='+tid,headers={'X-Completed':'true'})).status_code==409
                assert (await a.post('/api/v2/tasks',headers={'X-Admission-Tab':'a'*36})).status_code==422
    asyncio.run(run())


def test_unsubmitted_upload_permit_released_with_lease(tmp_path):
    async def run():
        app=create_app(Settings(profile='intranet',service_key='fixture',data_dir=tmp_path,
                                single_user_gate=True,task_concurrency=1,task_queue_capacity=0))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://testserver',headers={'Authorization':'Bearer fixture'}) as a, httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://testserver',headers={'Authorization':'Bearer fixture'}) as b:
                await a.get('/api/v2/session');await b.get('/api/v2/session')
                assert (await a.post('/api/v2/admission')).status_code==200
                r=await a.post('/api/v2/upload-reservations',json={'key':'a'*32})
                assert r.status_code==200 and r.json().get('permit')
                assert (await a.post('/api/v2/admission/release')).status_code==200
                assert (await b.post('/api/v2/admission')).status_code==200
                assert (await b.post('/api/v2/upload-reservations',json={'key':'b'*32})).status_code==200
    asyncio.run(run())
