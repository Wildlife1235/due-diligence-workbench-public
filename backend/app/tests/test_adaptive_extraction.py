"""Focused regressions for fair admission, lossless splitting and resumable extraction."""
import asyncio
import json
from dataclasses import replace
import httpx

from ddservice.clients import AdaptiveModelSlots, Clients
from ddservice.config import Settings
from ddservice.contracts import Block, ParsedDocument, CapabilityError
from ddservice.extraction import extract_material, split_source_parts, rolling_results
from ddservice.validation import generation_blockers


def test_slots_redistribute_idle_shares_and_new_waiters():
    async def run():
        slots=AdaptiveModelSlots(8)
        a,b=await slots.register(),await slots.register()
        await slots.acquire(b)
        await asyncio.wait_for(asyncio.gather(*(slots.acquire(a) for _ in range(7))),.5)
        assert slots.in_use[a]==7 and slots.in_use[b]==1
        c=await slots.register()
        newcomer=asyncio.create_task(slots.acquire(c))
        old=asyncio.create_task(slots.acquire(a))
        await asyncio.sleep(0)
        await slots.release(a)
        await asyncio.wait_for(newcomer,.5)
        assert not old.done()
        old.cancel()
        await asyncio.gather(old,return_exceptions=True)
        for token in [a,b,c]:
            while slots.in_use[token]:await slots.release(token)
            await slots.unregister(token)
        assert not slots.in_use and not slots.waiting
    asyncio.run(run())


def test_rolling_window_refills_before_slowest_item_finishes_in_source_order():
    async def run():
        slow_release=asyncio.Event();third_started=asyncio.Event()
        active=0;peak=0
        async def request(index):
            nonlocal active,peak
            active+=1;peak=max(peak,active)
            try:
                if index==0:await slow_release.wait()
                if index==2:third_started.set()
                return index
            finally:active-=1
        task=asyncio.create_task(rolling_results([(i,) for i in range(6)],request,2))
        try:
            await asyncio.wait_for(third_started.wait(),.5)
            assert not task.done() and peak<=2
        finally:slow_release.set()
        assert await task==list(range(6))
    asyncio.run(run())


def test_rolling_window_retains_errors_without_losing_other_items():
    async def request(index):
        if index==1:raise CapabilityError('upstream_network_or_timeout')
        return index
    result=asyncio.run(rolling_results([(i,) for i in range(4)],request,2))
    assert result[0]==0 and isinstance(result[1],CapabilityError) and result[2:]==[2,3]


def test_rolling_window_cancellation_drains_running_requests():
    async def run():
        entered=asyncio.Event();active=0
        async def request(index):
            nonlocal active
            active+=1;entered.set()
            try:await asyncio.Event().wait()
            finally:active-=1
        task=asyncio.create_task(rolling_results([(i,) for i in range(6)],request,2))
        await entered.wait();task.cancel()
        import pytest
        with pytest.raises(asyncio.CancelledError):await task
        assert active==0
    asyncio.run(run())


def test_split_retains_every_character_and_offsets():
    text='资产总计 | 100\n负债合计 | 0\n所有者权益 | 100\n'
    part={'block':Block('p',text,'ocr',1),'text':text,'start':31,'end':31+len(text)}
    left,right=split_source_parts([part])
    assert ''.join(x['text'] for x in left+right)==text
    assert left[-1]['end']==right[0]['start']
    assert right[-1]['end']==part['end']


def test_truncation_splits_source_with_full_model_budget_and_retains_totals():
    calls=[]
    class Client:
        settings=Settings(model_max_tokens=8192,attempts=3)
        async def model(self,system,user,**kwargs):
            data=json.loads(user);text=data['blocks'][0]['text'];calls.append(text)
            assert kwargs['max_tokens']==8192 and kwargs['attempts']==1
            assert '合计、总计、小计及零值必须完整保留' in system
            if len(text.splitlines())>1:raise CapabilityError('model_output_truncated')
            return {'documents':[{'meta':{},'records':[{'block_id':'p','evidence':text.strip(),
                'fields':{'报表项目':text.split('|')[0].strip(),'期末数或本期数':text.split('|')[1].strip()}}]}]}
    text='资产总计 | 100\n负债合计 | 0\n'
    result=asyncio.run(extract_material(ParsedDocument('id','hash','table.pdf','local',blocks=[Block('p',text,'ocr',1)]),'M39',Client()))
    assert result['coverage']['complete']
    assert len(calls)==3 and ''.join(calls[1:])==text
    assert [r['fields']['期末数或本期数']['value'] for r in result['records']]==['100','0']


def test_dense_short_cell_lines_are_all_processed():
    seen=[]
    class Client:
        settings=Settings(model_max_tokens=8192)
        async def model(self,system,user,**kwargs):
            text=json.loads(user)['blocks'][0]['text'];seen.append(text)
            assert len(text.splitlines())<=48
            return {'documents':[{'meta':{},'records':[]}]}
    text=''.join(f'{i}\n' for i in range(120))
    result=asyncio.run(extract_material(ParsedDocument('id','hash','cells.pdf','local',blocks=[Block('p',text,'ocr',1)]),'M39',Client()))
    assert ''.join(seen)==text and result['coverage']['complete']


def test_only_failed_chunks_resume_and_changed_source_invalidates_cache():
    class Client:
        settings=Settings(attempts=1)
        fail=True
        calls=[]
        async def model(self,system,user,**kwargs):
            block=json.loads(user)['blocks'][0];self.calls.append(block['block_id'])
            if block['block_id']=='p2' and self.fail:raise CapabilityError('upstream_network_or_timeout')
            return {'meta':{'注册资本':{'value':block['text'],'evidence':block['text'],'block_id':block['block_id']}},'records':[]}
    async def run():
        c=Client();doc=ParsedDocument('id','hash','x.txt','local',blocks=[Block('p1','100万元','native',1),Block('p2','200万元','native',2)])
        first=await extract_material(doc,'M03',c);assert first['failed_chunks']==[2]
        c.fail=False;c.calls=[]
        resumed=await extract_material(doc,'M03',c,previous=first)
        assert c.calls==['p2'] and resumed['coverage']['complete']
        assert [s['chunk'] for s in resumed['segments']]==[1,2]
        assert len(resumed['fields'])==2
        c.calls=[]
        await extract_material(replace(doc,sha256='changed'),'M03',c,previous=first)
        assert c.calls==['p1','p2']
    asyncio.run(run())


def test_transport_and_format_share_three_request_budget():
    calls=0
    def handler(req):
        nonlocal calls
        calls+=1
        return httpx.Response(503,json={})
    async def run():
        c=Clients(Settings(model_base_url='http://model/v1',model_key='test',attempts=3),httpx.MockTransport(handler))
        try:
            doc=ParsedDocument('id','hash','x.txt','local',blocks=[Block('p','测试公司','native')])
            result=await extract_material(doc,'M03',c)
            assert result['failed_chunks']==[1]
        finally:await c.close()
    asyncio.run(run())
    assert calls==3


def test_partial_fields_get_accurate_blocker_without_bypassing_review():
    task={'status':'review','files':[{'extraction':{'fields':[{'field':'注册资本','value':'100'}],
          'business_field_count':1,'coverage':{'complete':False},'failed_chunks':[2]}}]}
    assert '尚未完整' in generation_blockers(task)[0]


def test_second_service_cannot_recover_live_owners_tasks(tmp_path):
    from fastapi.testclient import TestClient
    from ddservice.api import create_app
    import pytest
    settings=Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)):
        task=tmp_path/'tasks'/('a'*32)
        task.mkdir(parents=True)
        path=task/'task.json'
        state={'id':'a'*32,'status':'processing','files':[{'status':'extracting'}]}
        path.write_text(json.dumps(state))
        with pytest.raises(RuntimeError,match='data_directory_already_in_use'):
            with TestClient(create_app(settings)):pass
        assert json.loads(path.read_text())==state
