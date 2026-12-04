import asyncio
from dataclasses import replace
import io
import json
from pathlib import Path

import httpx
import pytest
from pypdf import PdfReader, PdfWriter

from ddservice.clients import Clients
from ddservice.config import Settings, load
from ddservice.contracts import Block, CapabilityError, ParsedDocument
from ddservice.extraction import extract_material
from ddservice.parsers import Parser


def blank_pdf(path, count):
    writer = PdfWriter()
    for _ in range(count):
        writer.add_blank_page(width=200, height=200)
    with path.open('wb') as stream:
        writer.write(stream)


def test_effective_timeouts_and_approval(tmp_path, monkeypatch):
    for key in list(__import__('os').environ):
        if key.startswith('DD_'):
            monkeypatch.delenv(key)
    env = tmp_path / 'local.env'
    env.write_text('DD_PROFILE=local\nDD_TIMEOUT=30\nDD_MINERU_TIMEOUT=120\nDD_ATTEMPTS=3\n')
    settings = load(env)
    assert (settings.timeout, settings.mineru_timeout, settings.attempts) == (30, 120, 3)
    with pytest.raises(ValueError, match='exception reference'):
        replace(settings, profile='intranet')
    approved = replace(settings, profile='intranet', mineru_timeout_approval='recorded-test-exception')
    assert approved.mineru_timeout == 120
    with pytest.raises(ValueError):
        replace(approved, timeout=31)
    for value in [float('inf'), float('nan'), -1]:
        with pytest.raises(ValueError):
            replace(settings, timeout=value)


def test_png_named_jpg_reaches_amms008_as_png():
    async def run():
        def handler(request):
            assert b'filename="fee.png"' in request.content
            assert b'Content-Type: image/png' in request.content
            return httpx.Response(200,json={'code':200,'data':{'result':[{'words':'fixture OCR'}]}})
        c=Clients(Settings(profile='intranet',ocr_url='http://ocr/test'),httpx.MockTransport(handler))
        try:
            assert await c.ocr(b'\x89PNG\r\n\x1a\nfixture','fee.jpg') == 'fixture OCR'
        finally:
            await c.close()
    asyncio.run(run())


def test_mineru_timeout_is_not_repeated_or_fanned_out():
    async def run():
        calls=[]
        def handler(request):
            calls.append(request)
            raise httpx.ReadTimeout('test')
        c=Clients(Settings(attempts=3,mineru_concurrency=1),httpx.MockTransport(handler))
        try:
            answers=await asyncio.gather(*(c.mineru(b'pdf','test.pdf') for _ in range(4)),return_exceptions=True)
            assert len(calls)==1
            assert all(isinstance(x,CapabilityError) for x in answers)
            assert str(answers[1])=='mineru_cooling_down'
        finally:await c.close()
    asyncio.run(run())


def test_scanned_pdf_is_one_request_with_all_pages(tmp_path):
    pdf=tmp_path/'scan.pdf';blank_pdf(pdf,18)
    class Client:
        calls=0
        async def mineru(self,content,name):
            self.calls+=1
            assert len(PdfReader(io.BytesIO(content)).pages)==18
            return 'body',[{'page_idx':i,'text':f'page {i+1} complete fixture'} for i in range(18)]
    async def run():
        c=Client();p=Parser(Settings(data_dir=tmp_path/'data',mineru_enabled=True),c)
        d=await p.parse(pdf)
        assert c.calls==1 and d.failed_pages==[]
        assert d.processed_pages==list(range(1,19))
        assert [b.text for b in d.blocks]==[f'page {i+1} complete fixture' for i in range(18)]
    asyncio.run(run())


def test_mixed_pdf_subset_maps_back_and_only_missing_page_uses_ocr(tmp_path,monkeypatch):
    pdf=tmp_path/'mixed.pdf';blank_pdf(pdf,4)
    rendered=[]
    async def command(*args,**kwargs):
        rendered.append(int(args[args.index('-f')+1]));return ''
    monkeypatch.setattr('ddservice.parsers.command',command)
    class Client:
        async def mineru(self,content,name):
            assert len(PdfReader(io.BytesIO(content)).pages)==2
            return 'partial',[{'page_idx':0,'table_body':'<table><tr><td>Amount</td><td>100</td></tr></table>'}]
    class Mixed(Parser):
        def _read_pdf(self,path,engine):
            return PdfReader(str(path)),['Native text on the first page fixture','','Native text on the third page fixture','']
        async def image(self,path):return 'OCR recovered page four','agentmate_ocr'
    async def run():
        d=await Mixed(Settings(data_dir=tmp_path/'data',mineru_enabled=True),Client()).parse(pdf)
        assert rendered==[4]
        assert d.failed_pages==[] and d.processed_pages==[1,2,3,4]
        assert [b.page for b in d.blocks]==[1,2,3,4]
        assert d.blocks[1].text=='Amount | 100' and d.blocks[3].method=='agentmate_ocr'
    asyncio.run(run())


def test_unlocated_mineru_text_never_claims_complete(tmp_path):
    pdf=tmp_path/'scan.pdf';blank_pdf(pdf,2)
    class Client:
        async def mineru(self,*args):
            return 'unlocated text',[{'page_idx':False,'text':'cannot invent page'}]
    async def run():
        d=await Parser(Settings(data_dir=tmp_path/'data'),Client()).parse(pdf,engine='mineru')
        assert d.failed_pages==[1,2] and d.processed_pages==[] and d.status=='partial'
        assert all(b.page is None for b in d.blocks)
    asyncio.run(run())


def test_native_pdf_finishes_while_mineru_is_blocked(tmp_path):
    pdf=tmp_path/'scan.pdf';blank_pdf(pdf,2)
    async def run():
        entered=asyncio.Event();release=asyncio.Event()
        class Client:
            async def mineru(self,*args):
                entered.set();await release.wait()
                return 'body',[{'page_idx':i,'text':'scanned page fixture'} for i in range(2)]
        p=Parser(Settings(data_dir=tmp_path/'data',mineru_enabled=True,ocr_concurrency=1),Client())
        slow=asyncio.create_task(p.parse(pdf))
        await entered.wait()
        native=Parser(Settings(data_dir=tmp_path/'fast'),Client())
        # Share exactly the same resource gates as the in-service parser.
        native.page_limit=p.page_limit;native.native_limit=p.native_limit
        native._read_pdf=lambda path,engine:(PdfReader(str(path)),['Native text with sufficient letters fixture']*2)
        fast=await asyncio.wait_for(native.parse(pdf),.5)
        assert not slow.done() and fast.processed_pages==[1,2]
        release.set();await slow
    asyncio.run(run())


def test_dense_records_cover_all_input_with_bounded_output(tmp_path):
    text=''.join(f'交易日期 2026-01-01 收入 {i} 支出 0 余额 {i} 对方 虚构企业\n' for i in range(100))
    seen=[]
    class Client:
        settings=Settings(file_model_concurrency=2)
        active=0;peak=0
        async def model(self,system,user,**kwargs):
            self.active+=1;self.peak=max(self.peak,self.active)
            blocks=json.loads(user)['blocks'];seen.append(blocks)
            assert sum(len(b['text']) for b in blocks)<=1200
            assert kwargs['timeout']==1200 and kwargs['max_tokens']==4096
            await asyncio.sleep(.001);self.active-=1
            return {'meta':{},'records':[]}
    async def run():
        c=Client();doc=ParsedDocument('id','hash','fixture.pdf','local',blocks=[Block('page-1',text,'native',1)])
        result=await extract_material(doc,'M11',c)
        assert result['coverage']['complete'] and not result['failed_chunks']
        assert c.peak==2
        assert ''.join(b['text'] for blocks in seen for b in blocks)==text
    asyncio.run(run())


def test_cancel_file_stops_all_queued_model_requests():
    async def run():
        entered=asyncio.Event()
        class Client:
            settings=Settings(file_model_concurrency=2)
            active=0;calls=0
            async def model(self,*args,**kwargs):
                self.calls+=1;self.active+=1;entered.set()
                try:await asyncio.sleep(20)
                finally:self.active-=1
        c=Client();doc=ParsedDocument('id','hash','fixture.pdf','local',blocks=[Block(f'p{i}','fixture page text','native',i) for i in range(20)])
        task=asyncio.create_task(extract_material(doc,'M03',c))
        await entered.wait();task.cancel()
        with pytest.raises(asyncio.CancelledError):await task
        assert c.active==0 and c.calls==2
    asyncio.run(run())


def test_pdfium_fallback_renders_without_poppler(tmp_path):
    pdf=tmp_path/'scan.pdf';blank_pdf(pdf,2)
    parser=Parser(Settings(data_dir=tmp_path/'data',pdftoppm='missing-poppler-command'),None)
    asyncio.run(parser.render_page(pdf,2,tmp_path/'page-2'))
    from PIL import Image
    with Image.open(tmp_path/'page-2.png') as image:
        assert image.format=='PNG' and image.width>400 and image.height>400


def test_failed_ocr_page_stays_incomplete(tmp_path,monkeypatch):
    pdf=tmp_path/'scan.pdf';blank_pdf(pdf,2)
    async def render(*args,**kwargs):return ''
    monkeypatch.setattr('ddservice.parsers.command',render)
    class Client:
        async def mineru(self,*args):raise CapabilityError('upstream_network_or_timeout')
    class OCR(Parser):
        async def image(self,path):
            if 'page-2' in path.name:raise CapabilityError('local_ocr_empty')
            return 'first page fixture','agentmate_ocr'
    async def run():
        d=await OCR(Settings(data_dir=tmp_path/'data',mineru_enabled=True),Client()).parse(pdf)
        assert d.failed_pages==[2] and d.processed_pages==[1] and d.status=='partial'
        assert '完整材料' in ''.join(d.warnings)
    asyncio.run(run())


def test_compact_rows_keep_exact_evidence_zeros_and_repeated_transactions():
    text='交易日期 | 收入 | 支出 | 余额\n2026-01-01 | 100 | 0 | 100\n2026-01-01 | 100 | 0 | 100\n'
    class Client:
        settings=Settings()
        async def model(self,system,user,**kwargs):
            assert '2: 2026-01-01' in json.loads(user)['blocks'][0]['line_numbered_text']
            return {'meta':{},'columns':['transaction_date','in_amount','out_amount','balance'],
                    'records':[{'block_id':'p1','start_line':i,'end_line':i,'values':['2026-01-01','100','0','100']} for i in [2,3]]}
    doc=ParsedDocument('id','hash','test.pdf','local',blocks=[Block('p1',text,'native',7)])
    result=asyncio.run(extract_material(doc,'M11',Client()))
    assert result['coverage']['complete'] and len(result['records'])==2
    first,last=result['records']
    assert first['fields']['out_amount']['value']=='0'
    assert first['fields']['in_amount']['page']==7
    assert first['fields']['in_amount']['evidence_start']!=last['fields']['in_amount']['evidence_start']


@pytest.mark.parametrize('change',[
    {'start_line':0}, {'end_line':20}, {'start_line':True},
    {'block_id':'invented'}, {'values':['100','0']}, {'values':[100]},
])
def test_compact_invalid_references_fail_closed(change):
    class Client:
        settings=Settings()
        async def model(self,*args,**kwargs):
            return {'meta':{},'columns':['in_amount'], 'records':[{'block_id':'p1','start_line':1,'end_line':1,'values':['100'],**change}]}
    doc=ParsedDocument('id','hash','test.pdf','local',blocks=[Block('p1','收入 100','native',1)])
    result=asyncio.run(extract_material(doc,'M11',Client()))
    assert not result['coverage']['complete'] and result['failed_chunks']==[1]
    assert result['fields']==[]


def test_complete_ocr_fallback_is_reusable_but_missing_pages_are_not():
    from ddservice.workflow import reusable_parse
    cached={'sha256':'hash','status':'partial','expected_pages':2,'processed_pages':[1,2],
            'failed_pages':[],'blocks':[{'page':1},{'page':2}], 'warnings':['MinerU timeout; fallback OCR']}
    assert reusable_parse(cached,'hash')
    assert not reusable_parse(cached,'other-hash')
    assert not reusable_parse({**cached,'processed_pages':[1]},'hash')
    assert not reusable_parse({**cached,'failed_pages':[2]},'hash')
    assert not reusable_parse({**cached,'blocks':[{'page':None}]},'hash')


def test_compact_omitted_columns_use_explicit_schema_order():
    from ddservice.extraction import expand_compact_records
    part={'block':Block('p1','2026-01-01 | 0','native',1),'text':'2026-01-01 | 0'}
    result=expand_compact_records({'records':[{'block_id':'p1','start_line':1,'end_line':1,'values':['2026-01-01','0']}]},
        [part],['transaction_date','in_amount'])
    assert result['records'][0]['fields']=={'transaction_date':'2026-01-01','in_amount':'0'}
