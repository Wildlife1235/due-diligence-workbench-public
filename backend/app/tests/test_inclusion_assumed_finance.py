import asyncio, json
from fastapi.testclient import TestClient
from ddservice.api import create_app
from ddservice.config import Settings
from ddservice.contracts import Block, ParsedDocument
from ddservice.structured_readers import financial_tables, financial_spreadsheet
from ddservice.focused_financial import extract_focused_financial
from ddservice.validation import financial_candidates
from test_workflow import model_transport, await_task


def document(company='', year=2025, value='2000000'):
    text=f'资产负债表\n编制单位：{company} {year}年9月30日 单位：元\n项目 | 年初余额 | 期末余额\n资产总计 | 1000000 | {value}'
    return ParsedDocument(str(year),'hash',f'{year}.pdf','local',blocks=[Block('p1',text,'native_pdf',1)])


def test_assumed_and_different_subject():
    data=financial_tables(document()); assert data['subject_assumed'] and data['segments'][0]['subject_assumed']
    def candidates(ex): return financial_candidates({'company':'测试公司','files':[{'extraction':ex}]},{'资产总计（本期）'})[0]
    assert candidates(data)['资产总计（本期）'][0]['value']=='200.00'
    assert not candidates(financial_tables(document('其他公司')))
    data['records'][0]['fields']['企业名称']['value']='其他公司'
    assert not candidates(data)


def test_excel_missing_company_keeps_source_rows():
    rows=['A1=利润表','A2=编制单位: | C2=2025年4月 | D2=单位:元','A3=项目 | B3=行次 | C3=本年累计金额 | D3=本月金额','A4=净利润 | B4=1 | C4=20000 | D4=99']
    doc=ParsedDocument('f','h','测试.xlsx','local',blocks=[Block(f's0r{i}',v,'native_xlsx',locator=f'Sheet1!row:{i+1}') for i,v in enumerate(rows)])
    result=financial_spreadsheet(doc);assert result and result['subject_assumed'] and result['records'][0]['fields']['期末数或本期数']['value']=='20000'


def test_model_omission_does_not_hide_explicit_other_company():
    class Client:
        async def model(self,*args,**kwargs):
            return {'pages':[{'block_id':'p1','meta':{'报表名称':{'value':'资产负债表','evidence':'资产负债表'},'报表期间':{'value':'2025年9月30日','evidence':'2025年9月30日'},'单位':{'value':'元','evidence':'单位：元'}},'rows':[{'报表项目':'资产总计','期末数或本期数':'2000000','evidence':'资产总计 2000000'}]}]}
    def run(company):
        text=f'资产负债表\n编制单位：{company} 2025年9月30日 单位：元\n资产总计 2000000'
        return asyncio.run(extract_focused_financial(ParsedDocument('f','h','x','local',blocks=[Block('p1',text,'ocr',1)]),Client()))
    assert run('')['records'][0]['subject_assumed']
    assert not run('其他公司')['records']


def test_exclude_restore_recalculates(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test'),model_transport())) as c:
        c.get('/local');r=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'auto'},files={'files':('营业执照.txt','名称：测试公司\n注册资本：100万元'.encode())});tid=r.json()['id'];await_task(c,tid)
        path=tmp_path/'tasks'/tid/'task.json';t=json.loads(path.read_text())
        for year,company,val in [(2024,'测试公司','1000000'),(2025,'','2000000')]:
            d=document(company,year,val);t['files'].append({'id':str(year),'name':d.filename,'status':'needs_review','extraction':financial_tables(d)})
        path.write_text(json.dumps(t,ensure_ascii=False));url=f'/api/v2/tasks/{tid}/files/2025/inclusion'
        r=c.post(url,json={'excluded':True});assert r.status_code==200,r.text
        assert r.json()['fields']['资产总计（本期）']['value']=='100.00'
        r=c.post(url,json={'excluded':False});assert r.status_code==200,r.text
        result=r.json();assert result['fields']['资产总计（本期）']['value']=='200.00'
        assert result['fields']['资产总计（上期）']['value']=='100.00'
        assert any(a['level']=='info' for a in result['fields']['资产总计（本期）']['review_alerts'])
        assert result['subject_check']['status']=='assumed_borrower'
        assert c.post(url,json={'excluded':'false'}).status_code==422
        assert len(json.loads(path.read_text())['files'])==3
