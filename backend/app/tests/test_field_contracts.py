"""Cross-type routing regression: no customer names or source filenames are fixtures."""
import asyncio
from collections import Counter
import pytest
from ddservice.business import REGISTRY
from ddservice.contracts import Block,ParsedDocument
from ddservice.extraction import extract_material,classify
from ddservice.field_contracts import canonical_field, PERSON_NAME_FIELDS
from ddservice.material_routes import compose_report
from ddservice.ocr_tables import place
from ddservice.structured_readers import financial_tables
from ddservice.validation import financial_candidates


@pytest.mark.parametrize('row',REGISTRY,ids=lambda r:r['type_id'])
def test_all_39_schemas_keep_source_backed_fields_in_wrong_bucket(row):
    keys=list(dict.fromkeys(row['source_config']['meta']+row['source_config']['records']))
    values={key: ('张示例' if key in PERSON_NAME_FIELDS else f'样本值{i}') for i,key in enumerate(keys)}
    text='\n'.join(f'{key}：{values[key]}' for key in keys)+'\n补充事实：原文附加事实'
    doc=ParsedDocument('f','hash','随机文件.pdf','local',blocks=[Block('p',text,'native_pdf',1)])
    facts={key:{'value':values[key],'evidence':f'{key}：{values[key]}','block_id':'p'} for key in keys}
    facts['补充事实']={'value':'原文附加事实','evidence':'补充事实：原文附加事实','block_id':'p'}
    class Client:
        async def model(self,*args,**kwargs):
            result={'meta':facts,'records':[]}
            return {'documents':[result]} if row['type_id'] in {'M18','M22','M39'} else result
    result=asyncio.run(extract_material(doc,row['type_id'],Client()))
    assert set(keys)<=set(i['field'] for i in result['fields'])
    extra=next(i for i in result['fields'] if i['field']=='补充事实')
    assert extra['unmapped_schema_field'] is True
    assert result['coverage']['complete']
    for template in ('puhui','template2','template3'):
        task={'company':'任意测试企业','template':template,'amount_wan':'100','files':[{'id':'f','name':'随机文件.pdf','status':'extracted','extraction':result}]}
        compose_report(task);receipt=task['mapping_receipt']['files'][0]
        assert len(receipt['dispositions'])==len({(i['field'],i['value'],i.get('page'),i.get('block_id')) for i in result['fields']})
        assert sum(receipt['summary'][k] for k in ('report','appendix','review'))==receipt['summary']['recognized']


def test_aliases_are_unique_and_do_not_invent_semantics():
    assert canonical_field('法定代表人',['法人代表'])=='法人代表'
    assert canonical_field(' 企业名称：',['公司名称'])=='公司名称'
    assert canonical_field('金额',['贷款金额','担保金额']) is None
    assert canonical_field('企业名称',['公司名称','申请人名称']) is None
    assert canonical_field('授信审批结论',['申请事项']) is None


def test_grid_does_not_concatenate_two_amounts_into_one():
    boxes=[{'text':'12.30','x':.3,'w':.1,'y':.7,'h':.05},{'text':'40','x':.3,'w':.1,'y':.5,'h':.05}]
    assert 'OCR待核' in place(boxes,[0,1],[0,1])[0][0]


def test_financial_columns_follow_headers_and_balance_uses_unrounded_amounts():
    text='资产负债表\n单位名称：测试企业\n2025年10月\n单位：元\n资产 | 行次 | 期末余额 | 年初余额\n资产总计 | 1 | 103.55 | 9\n负债合计 | 2 | 52.45 | 8\n所有者权益合计 | 3 | 51.10 | 1'
    doc=ParsedDocument('f','hash','随机扫描.pdf','local',blocks=[Block('p',text,'apple_vision_table_v2',1)])
    data=financial_tables(doc)
    assert data['records'][0]['fields']['期末数或本期数']['value']=='103.55'
    _,_,checks=financial_candidates({'company':'测试企业','files':[{'extraction':data}]},{'资产总计（本期）','负债合计（本期）','所有者权益合计（本期）'})
    assert checks[0]['status']=='pass'


@pytest.mark.parametrize('right_header', ['负债 | 行次', '负债和所有者权益行次 | ', '负债 | 编号', '负债 | 行号'])
def test_double_column_financial_row_numbers(right_header):
    text=('资产负债表\n单位名称：测试企业\n2025年10月\n单位：元\n'
          '资产 | 行次 | 年初余额 | 期末余额 | '+right_header+' | 年初余额 | 期末余额\n'
          '资产总计 | 1 | 90 | 100 | 流动负债合计 | 39 | 30 | 40\n'
          '流动资产合计 | 2 | 50 | 60 | 负债合计 | 40 | 30 | 40')
    doc=ParsedDocument('f','hash','报表.pdf','local',blocks=[Block('p',text,'rapid_ocr_table_v2',1)])
    records=financial_tables(doc)['records']
    amounts={r['fields']['报表项目']['value']:r['fields']['期末数或本期数']['value'] for r in records}
    assert amounts=={'资产总计':'100','流动资产合计':'60','流动负债合计':'40','负债合计':'40'}


def test_numeric_row_labels_are_never_reported():
    text='资产负债表\n单位名称：测试企业\n2025年10月\n单位：元\n项目 | 期初数 | 期末数\n39 | 10 | 20\n资产总计 | 30 | 40'
    doc=ParsedDocument('f','hash','报表.pdf','local',blocks=[Block('p',text,'native_pdf',1)])
    assert [r['fields']['报表项目']['value'] for r in financial_tables(doc)['records']]==['资产总计']


@pytest.mark.parametrize('text,expected',[
 ('增值税及附加税费甲报表\n纳税人识别号：XXX\n税款所属期：2025年1月','M38'),
 ('任意企业股东决定\n同意委托担保公司提供担保。','M29'),
 ('客户信息 产品名称 '+('请输入 请选择 '*8),'M31'),
])
def test_classification_uses_content_not_customer_filename(text,expected):
    class NoModel:
        async def model(self,*args,**kwargs):raise AssertionError('unnecessary call')
    doc=ParsedDocument('f','hash','误导的身份证.pdf','local',blocks=[Block('p',text,'ocr',1)])
    assert asyncio.run(classify(doc,NoModel()))==expected


def test_source_correction_updates_all_copies_and_keeps_original():
    from ddservice.source_review import apply_correction,replay_corrections
    original={'field':'承租人','value':'甲公可','evidence':'承租人：甲公可','page':1,'block_id':'p'}
    data={'fields':[original],'meta':{'承租人':dict(original)},'records':[{'fields':{'承租人':dict(original)}}]}
    correction={'original':original,'value':'甲公司','reason':'核对原件第1页','at':'2026-09-27','sha256':'abc'}
    revised,count=apply_correction(data,correction)
    assert count==3 and data['fields'][0]['value']=='甲公可'
    assert revised['fields'][0]['value']==revised['meta']['承租人']['value']=='甲公司'
    assert revised['fields'][0]['source_review']['original']==original
    assert replay_corrections({'sha256':'other','source_corrections':[correction]},data)==data


def test_company_punctuation_not_a_different_entity():
    from ddservice.report_logic import subject_key
    from ddservice.diligence_rules import _company_key
    assert subject_key('甲公司。')==_company_key('甲 公司')=='甲公司'
    assert subject_key('甲公司')!=subject_key('乙公司')


def test_review_correction_endpoint_stale_guard_and_original_bytes(tmp_path):
    from fastapi.testclient import TestClient
    from ddservice.api import create_app
    from ddservice.config import Settings
    from test_workflow import model_transport,await_task
    with TestClient(create_app(Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test'),model_transport())) as client:
        client.get('/local')
        response=client.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'},files={'files':('随机名称.txt','名称：测试公司\n注册资本：100万元'.encode())})
        tid=response.json()['id'];task=await_task(client,tid);file=task['files'][0]
        original_files={p.name:p.read_bytes() for p in (tmp_path/'tasks'/tid).glob('input-*')}
        index=next(i for i,v in enumerate(file['extraction']['fields']) if v['field']=='注册资本')
        url=f'/api/v2/tasks/{tid}/files/{file["id"]}/source-correction'
        body={'index':index,'value':'200万元','reason':'模拟原件复核','review_token':file['review_token']}
        assert client.post(url,json=body).status_code==200
        assert client.post(url,json=body).status_code==409
        changed=client.get('/api/v2/tasks/'+tid).json()
        assert changed['status']=='review' and changed['revision']==0
        assert changed['fields']['注册资本']['value']=='200'
        assert changed['files'][0]['source_corrections'][0]['original']['value']=='100万元'
        assert {p.name:p.read_bytes() for p in (tmp_path/'tasks'/tid).glob('input-*')}==original_files


@pytest.mark.parametrize('header,row,current',[
 ('项目 | 期末数 | 期初数','资产总计 | 500 | 100','500'),
 ('项目 | 期初余额 | 期末余额','资产总计 | 100 | 500','500'),
 ('项目 | 本年累计金额 | 本月金额','营业收入 | 900 | 30','900'),
])
def test_changed_financial_column_order_without_row_number(header,row,current):
    text='资产负债表\n单位名称：不同企业\n2025年10月\n单位：元\n'+header+'\n'+row
    doc=ParsedDocument('f','hash','任意新文件.pdf','local',blocks=[Block('p',text,'native_pdf',1)])
    data=financial_tables(doc)
    assert data['records'][0]['fields']['期末数或本期数']['value']==current


def test_retry_preserves_only_metadata_still_grounded_in_same_bytes():
    from ddservice.field_contracts import retain_verified_metadata
    original={'field':'经营地址','value':'甲路1号','evidence':'住所：甲路1号','page':1,'block_id':'p','file_id':'same'}
    previous={'type_id':'M03','fields':[original]}
    current={'type_id':'M03','meta':{},'fields':[],'records':[]}
    doc=ParsedDocument('same','hash','任意名称.jpg','local',blocks=[Block('p','住所：甲路1号','ocr',1)])
    retain_verified_metadata(previous,current,doc,['经营地址'])
    assert current['fields'][0]['value']=='甲路1号' and current['fields'][0]['retained_from_same_source']
    doc.file_id='different';other={'type_id':'M03','meta':{},'fields':[],'records':[]}
    assert not retain_verified_metadata(previous,other,doc,['经营地址'])['fields']


@pytest.mark.parametrize('name',['新材料.pdf','新材料.jpg','新材料.docx','新材料.xlsx'])
def test_unmapped_originals_remain_linked_for_all_formats(name):
    from docx import Document
    from ddservice.report_provenance import prepare_notes,add_notes
    source={'id':'f','name':name,'path':'sources/'+name}
    doc=Document();result=add_notes(doc,prepare_notes({}, {}, {}, [source]),[])
    assert result['notes']==0 and result['attachments']==[source]
    assert any(r.is_external for r in doc.part.rels.values())


def test_dispositions_distinguish_equal_amounts_on_different_rows():
    from ddservice.material_routes import routing_dispositions
    first={'field':'期末数或本期数','value':'0','page':1,'block_id':'p','evidence':'存货 | 0'}
    second={**first,'evidence':'其他未映射项目 | 0'}
    task={'files':[{'id':'f','name':'财务.pdf','extraction':{'fields':[first,second]}}]}
    receipts=[{'routes':[{'target':'存货（本期）','evidence':[first]}]}]
    routing_dispositions(task,receipts,{'存货（本期）':{'source':'material'}})
    entries=receipts[0]['dispositions']
    assert len(entries)==2
    assert entries[0]['targets']==['存货（本期）']
    assert entries[1]['targets']==[] and entries[1]['status']=='appendix'
