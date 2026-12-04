"""Real upload -> native extraction -> Word link -> offline Excel viewer."""
import asyncio
from io import BytesIO
from urllib.parse import urlsplit, parse_qs
from zipfile import ZipFile

from docx import Document
from fastapi.testclient import TestClient
import httpx
from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill

from ddservice.api import create_app
from ddservice.config import Settings
from ddservice.clients import Clients
from ddservice.parsers import Parser
from ddservice.extraction import deterministic_bank_statement
from ddservice.excel_preview import preview_html
from test_workflow import await_task


def sample_workbook():
    book = Workbook(); sheet = book.active; sheet.title = '交易明细'
    sheet.append(['户名', 'Excel集成测试公司'])
    sheet.append(['账号', '测试账号'])
    sheet.append(['交易日期','交易时间','支出','收入','账户余额','对方户名'])
    sheet.append([20260901,'08:30:00',0,1000,1000,'虚构甲'])
    sheet.append([20260902,'09:30:00',100,0,900,'虚构乙'])
    sheet['D4'].number_format = '#,##0.00'
    sheet['A3'].fill = PatternFill('solid', fgColor='FF00885E')
    sheet.column_dimensions['A'].width = 22
    stream = BytesIO(); book.save(stream)
    return stream.getvalue()


def test_excel_upload_word_source_preview_auth_and_original(tmp_path):
    def no_network(_):
        raise AssertionError('Standard spreadsheet must be extracted locally')
    settings = Settings(data_dir=tmp_path, report_base_url='http://testserver')
    original = sample_workbook()
    with TestClient(create_app(settings,httpx.MockTransport(no_network))) as client:
        client.get('/local')
        response=client.post('/api/v2/tasks',data={'company':'Excel集成测试公司','amount_wan':'100'},
                             files={'files':('银行流水.xlsx',original)})
        assert response.status_code==202,response.text
        tid=response.json()['id']; task=await_task(client,tid)
        extraction=task['files'][0]['extraction']
        assert extraction['type_id']=='M11'
        assert len(extraction['records'])==2
        field=extraction['records'][0]['fields']['in_amount']
        assert field['value']=='1000' and field['locator']=='交易明细!4'
        assert extraction['records'][1]['fields']['out_amount']['value']=='100'
        response=client.post(f'/api/v2/tasks/{tid}/confirm',json={
            'reviewed':True,'revision':0,'fields':{},'allow_incomplete':True})
        assert response.status_code==200,response.text
        report_url=response.json()['url']
        doc=Document(BytesIO(client.get(report_url).content))
        link=next(r.target_ref for r in doc.part.rels.values() if r.is_external and '/sources/' in r.target_ref)
        client.cookies.clear()
        response=client.get(link)
        assert response.status_code==200 and 'text/html' in response.headers['content-type']
        assert '银行流水.xlsx' in response.text
        assert "connect-src 'self'" in response.headers['content-security-policy']
        for asset in ('excel.umd.js','excel.css','preview.js','preview.css'):
            assert client.get('/api/v2/source-preview/assets/'+asset).status_code==200
        assert client.get('/api/v2/source-preview/assets/DEPENDENCIES.json').status_code==404
        workbook=client.get(link+'&mode=workbook')
        assert workbook.content==original
        sheet=load_workbook(BytesIO(workbook.content)).active
        assert sheet['A3'].fill.fgColor.rgb=='FF00885E'
        assert sheet['D4'].number_format=='#,##0.00'
        download=client.get(link+'&mode=download')
        assert download.content==original and 'attachment' in download.headers['content-disposition']
        token=parse_qs(urlsplit(link).query)['token'][0]
        for mode in ('preview','workbook','download'):
            assert client.get(link.replace(token,'bad')+'&mode='+mode).status_code==403
        assert client.get(link.split('?')[0]).status_code==403
        client.get('/local')
        with ZipFile(BytesIO(client.get(report_url+'/bundle').content)) as z:
            name=next(n for n in z.namelist() if n.endswith('.xlsx'))
            assert z.read(name)==original
        stored=next((tmp_path/'tasks'/tid).glob('*.xlsx'))
        stored.write_bytes(b'changed')
        assert client.get(link+'&mode=workbook').status_code==409


def test_multisheet_preserved_and_not_silently_merged_by_bank_fast_path(tmp_path):
    book=load_workbook(BytesIO(sample_workbook()))
    other=book.create_sheet('说明');other['A1']='备注';other['A2']='核验全部工作表'
    path=tmp_path/'two.xlsx';book.save(path)
    async def check():
        settings=Settings(data_dir=tmp_path/'data');clients=Clients(settings)
        try:
            doc=await Parser(settings,clients).parse(path)
            assert deterministic_bank_statement(doc) is None
        finally:await clients.close()
    asyncio.run(check())
    from ddservice.excel_preview import workbook_bytes
    assert load_workbook(BytesIO(workbook_bytes(path))).sheetnames==['交易明细','说明']
    assert '<script>alert' not in preview_html('<script>alert(1)</script>.xlsx')


def test_unmapped_excel_still_has_explicit_non_evidence_original_link():
    from ddservice.report_provenance import add_notes
    doc=Document()
    source={'id':'1','name':'未映射.xlsx','path':'sources/未映射.xlsx','url':'http://testserver/source'}
    result=add_notes(doc,{'entries':[],'tokens':{},'sources':[source]},[])
    text='\n'.join(p.text for p in doc.paragraphs)
    assert '未用于正文取值' in text and '不代表识别、主体归属或业务校验已通过' in text
    assert result['notes']==0 and result['attachments']==[source]
    assert any(r.target_ref==source['url'] for r in doc.part.rels.values() if r.is_external)
