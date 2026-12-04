import asyncio
import json
import os
import time
from pathlib import Path

from PIL import Image
import pytest

from ddservice.config import Settings, load
from ddservice.contracts import Block, ParsedDocument
from ddservice.parsers import Parser
from ddservice.workflow import Workflow


def test_real_snapshot_compact_save_benchmark(tmp_path,record_property):
    snapshot_path=os.environ.get('DD_BENCHMARK_SNAPSHOT')
    if not snapshot_path:pytest.skip('read-only benchmark snapshot not configured')
    source=Path(snapshot_path)
    if not source.is_file():pytest.skip('read-only benchmark snapshot is unavailable')
    task=json.loads(source.read_text());flow=Workflow(Settings(data_dir=tmp_path),None,None)
    baseline=tmp_path/'baseline.json';target=flow.folder(task['id'])/'task.json'
    try:
        start=time.perf_counter();baseline.write_text(json.dumps(task,ensure_ascii=False,indent=2));old_time=time.perf_counter()-start
        start=time.perf_counter();flow.save(task);new_time=time.perf_counter()-start
        record_property('indented_seconds',old_time);record_property('compact_seconds',new_time)
        record_property('indented_bytes',baseline.stat().st_size);record_property('compact_bytes',target.stat().st_size)
        assert target.stat().st_size<baseline.stat().st_size
        assert json.loads(target.read_text())==task
    finally:
        if baseline.exists():baseline.unlink()
        if target.exists():target.unlink()


def test_async_concurrent_saves_are_ordered_atomic_and_keep_final_state(tmp_path):
    async def run():
        flow=Workflow(Settings(data_dir=tmp_path),None,None)
        task={'id':'a'*32,'status':'processing','files':[],'payload':['数据'*100]*100}
        flow.save(task)
        tasks=[]
        for i in range(20):
            task['counter']=i
            tasks.append(asyncio.create_task(flow.save_async(task)))
            await asyncio.sleep(0)
            assert json.loads((flow.folder(task['id'])/'task.json').read_text())['status']=='processing'
        task.update(status='review',counter=20)
        await flow.save_async(task)
        await asyncio.gather(*tasks)
        saved=flow.read(task['id'])
        assert saved['status']=='review' and saved['counter']==20
        assert '\n' not in (flow.folder(task['id'])/'task.json').read_text()
    asyncio.run(run())


def test_inflight_old_save_cannot_overwrite_new_sync_terminal_save(tmp_path,monkeypatch):
    import threading
    async def run():
        flow=Workflow(Settings(data_dir=tmp_path),None,None);task={'id':'b'*32,'status':'processing'}
        original=flow._write_snapshot;entered=threading.Event();release=threading.Event()
        def delayed(snapshot,lock,sequence,stream=False):
            if snapshot['status']=='processing':entered.set();release.wait(2)
            return original(snapshot,lock,sequence,stream)
        monkeypatch.setattr(flow,'_write_snapshot',delayed)
        old=asyncio.create_task(flow.save_async(task))
        assert await asyncio.to_thread(entered.wait,2)
        task['status']='review';flow.save(task)
        release.set();await old
        assert flow.read(task['id'])['status']=='review'
    asyncio.run(run())


def test_failed_atomic_replace_preserves_previous_checkpoint(tmp_path,monkeypatch):
    async def run():
        flow=Workflow(Settings(data_dir=tmp_path),None,None)
        task={'id':'d'*32,'status':'processing'};flow.save(task)
        original=Path.replace
        def fail_replace(path,target):
            if path.name=='task.tmp':raise OSError('simulated interruption')
            return original(path,target)
        monkeypatch.setattr(Path,'replace',fail_replace)
        task['status']='review'
        with pytest.raises(OSError):await flow.save_async(task)
        assert flow.read(task['id'])['status']=='processing'
    asyncio.run(run())


def test_33_files_89_progress_events_persist_all_terminal_states(tmp_path,monkeypatch):
    import ddservice.workflow as module
    async def run():
        flow=Workflow(Settings(data_dir=tmp_path,file_concurrency=4),None,None)
        tid='c'*32;folder=flow.folder(tid);folder.mkdir(parents=True)
        files=[]
        for i in range(33):
            name=f'{i}.txt';(folder/name).write_text('synthetic')
            files.append({'id':str(i),'name':name,'stored':name,'status':'queued','size_bytes':9,'requested_type':'M03'})
        task={'id':tid,'company':'测试公司','template':'puhui','amount_wan':'100','type_id':'M03',
              'engine':'auto','status':'queued','files':files,'warnings':[]}
        flow.save(task);writes=[];original=flow._write_snapshot
        def counted(snapshot,lock,sequence,stream=False):
            result=original(snapshot,lock,sequence,stream);writes.append(snapshot['status']);return result
        monkeypatch.setattr(flow,'_write_snapshot',counted)
        class FakeParser:
            async def parse(self,path,engine='auto'):
                await asyncio.sleep(0)
                return ParsedDocument('x','h',path.name,'local',blocks=[Block('p','合成文本','native',1)],status='parsed',timings={'parse_wait_seconds':0.02})
        flow.parser=FakeParser()
        async def extract(doc,tid,clients,progress,**kwargs):
            count=3 if int(doc.filename.split('.')[0])<23 else 2
            for i in range(count):progress(i+1,count)
            await asyncio.sleep(0)
            return {'type_id':'M03','fields':[{'field':'申请人名称','value':'测试公司'}],
                    'status':'extracted','coverage':{'complete':True}}
        async def external(*args,**kwargs):return {'mode':'disabled','results':[]}
        monkeypatch.setattr(module,'extract_material',extract)
        monkeypatch.setattr(module,'apply_subject_checks',lambda t:None)
        monkeypatch.setattr(module,'refresh_report_fields',lambda t:t.update(fields={}))
        monkeypatch.setattr(module,'assess_case',lambda *args:{'missing_required':[],'identity_check':{}})
        monkeypatch.setattr(module,'generation_blockers',lambda t:[])
        monkeypatch.setattr(module,'actionable_warnings',lambda t:[])
        flow.external.query=external
        await flow.process(tid)
        saved=flow.read(tid)
        assert saved['status']=='review' and all(f['status']=='extracted' for f in saved['files'])
        assert all('parse_wait_seconds' in f['stage_timings'] and 'parse_exec_seconds' in f['stage_timings'] for f in saved['files'])
        assert len(writes)<60
        print('SIMULATED_SAVE_COUNTS',len(writes),'legacy',191,'progress',89,'files',33)
    asyncio.run(run())


def test_rapid_concurrency_env_and_wait_timing(tmp_path,monkeypatch):
    async def run():
        monkeypatch.setattr('ddservice.config.os.cpu_count',lambda:16)
        assert Settings(rapidocr_threads=4).rapidocr_concurrency==4
        assert Settings(rapidocr_threads=6).rapidocr_concurrency==2
        monkeypatch.setenv('DD_RAPIDOCR_CONCURRENCY','1')
        settings=load();parser=Parser(settings,None)
        assert settings.rapidocr_concurrency==1 and parser.rapid_limit._value==1
        async def rapid(path):
            await asyncio.sleep(.08)
            return ('测试材料中的完整识别文字内容，足以验证识别结果保留。','rapidocr')
        monkeypatch.setattr(parser,'_image_rapidocr',rapid)
        # Explicit RapidOCR avoids depending on platform Vision availability.
        parser.s=Settings(data_dir=tmp_path,local_ocr_engine='rapidocr',rapidocr_concurrency=1)
        paths=[tmp_path/'a.png',tmp_path/'b.png']
        for path in paths:Image.new('RGB',(10,10),'white').save(path)
        docs=await asyncio.gather(*(parser.parse(path) for path in paths))
        assert all(doc.blocks[0].method=='rapidocr' for doc in docs)
        assert max(doc.timings['parse_wait_seconds'] for doc in docs)>=.05
        assert all(doc.timings['parse_exec_seconds']>=.05 for doc in docs)
    asyncio.run(run())
