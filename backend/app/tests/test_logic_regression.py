import asyncio
import hashlib
from io import BytesIO
from dataclasses import replace
import json
from types import SimpleNamespace
from pathlib import Path
from decimal import Decimal

from docx import Document
from fastapi.testclient import TestClient
from ddservice.api import create_app
from ddservice.business import classify_hint
from ddservice.config import Settings
from ddservice.contracts import Block, ParsedDocument, CapabilityError
from ddservice.extraction import classify, extract_material, source_chunks
from ddservice.parsers import table_text, usable_text
from ddservice.template_report import render_template, mapping_for
from ddservice.validation import bank_checks, financial_candidates, generation_blockers
from ddservice.workflow import apply_subject_checks
from ddservice.workflow import report_candidates
from ddservice.diligence_rules import assess_case
from test_workflow import model_transport, await_task


def field(key, val, block='p1', evidence=None):
    return {'field':key,'value':val,'block_id':block,'evidence':evidence or val}


def test_type_canonical_before_alias_and_normalization():
    assert classify_hint('财 务 报 表 附 注.pdf')['type_id']=='M15'
    assert classify_hint('资产证明')['type_id']=='M27'
    assert classify_hint('nonsense')['type_id'] is None


def test_bank_routing_uses_statement_columns_before_generic_model():
    class Client:
        async def model(self,*args,**kwargs):raise AssertionError('deterministic route should not call model')
    doc=ParsedDocument('a','b','交易明细.pdf','local',blocks=[Block('p1','户名：甲公司 账号：123\n交易日期 | 贷方金额 | 借方金额 | 账户余额 | 交易摘要','n',1)])
    assert asyncio.run(classify(doc,Client()))=='M11'


def test_parser_quality_rejects_digit_only_false_native_text_and_flattens_html_table():
    assert not usable_text('621700001234567890123')
    assert usable_text('户名：甲公司 交易日期：2025年1月1日 收入金额：100元')
    assert table_text('<table><tr><th>日期</th><th>金额</th></tr><tr><td>2025-01-01</td><td>100</td></tr></table>')=='日期 | 金额\n2025-01-01 | 100'


def test_chunks_never_overlap_and_cover_last_character():
    text=('第1行 收入100 支出0 余额100\n'*650)+'尾页重要字段'
    doc=ParsedDocument('a','b','x.txt','local',blocks=[Block('b',text,'native')])
    chunks=source_chunks(doc)
    assert len(chunks)>2
    assert ''.join(p['text'] for parts in chunks for p in parts)==text
    parts=[p for c in chunks for p in c]
    assert all(a['end']==b['start'] for a,b in zip(parts,parts[1:]))


def test_parallel_finishes_out_of_order_but_merge_stays_in_source_order():
    class Client:
        settings=SimpleNamespace(model_concurrency=2)
        active=0;peak=0
        async def model(self,system,user):
            block=json.loads(user)['blocks'][0];bid=block['block_id'];self.active+=1;self.peak=max(self.peak,self.active)
            await asyncio.sleep(.02 if bid=='p1' else .001);self.active-=1
            return {'meta':{'申请人名称':field('申请人名称',block['text'],bid)},'records':[]}
    async def run():
        c=Client();d=ParsedDocument('a','b','x','local',blocks=[Block('p1','甲公司','n',1),Block('p2','乙公司','n',2)])
        r=await extract_material(d,'M03',c)
        assert c.peak==2 and r['meta']['申请人名称']['value']=='甲公司'
        assert r['conflicts'][0]['values'][1]['value']=='乙公司'
    asyncio.run(run())


def test_whitespace_evidence_restores_source_and_blank_template_rejected():
    class Client:
        async def model(self,*args):
            return {'meta':{'申请人名称':field('申请人名称','甲公司',evidence='名称：甲公司'),
                            '注册资本':field('注册资本','请输入')},'records':[]}
    async def run():
        d=ParsedDocument('a','b','x','local',blocks=[Block('p1','名称：甲 公 司\n注册资本：请输入','n',1)])
        r=await extract_material(d,'M03',Client())
        assert r['meta']['申请人名称']['value']=='甲 公 司'
        assert '注册资本' not in r['meta']
        assert r['meta']['申请人名称']['evidence']=='名称：甲 公 司'
    asyncio.run(run())


def test_duplicate_same_source_rejected_but_identical_distinct_rows_kept():
    class Client:
        async def model(self,*args):
            return {'meta':{},'records':[{'in_amount':field('in_amount','100',evidence='收入100')}]*3}
    async def run():
        d=ParsedDocument('a','b','x','local',blocks=[Block('p1','收入100\n收入100','n',1)])
        r=await extract_material(d,'M11',Client())
        assert len(r['records'])==2
        assert [r['fields']['in_amount']['evidence_start'] for r in r['records']]==[0,6]
    asyncio.run(run())


def test_failed_chunk_and_missing_page_are_explicit():
    class Client:
        async def model(self,*args):raise CapabilityError('upstream_network_or_timeout')
    async def run():
        d=ParsedDocument('a','b','x','local',blocks=[Block('p1','有效文字','n',1)],failed_pages=[2])
        r=await extract_material(d,'M03',Client())
        assert r['failed_chunks']==[1] and not r['coverage']['complete']
        assert r['warnings'] and r['status']=='needs_review'
    asyncio.run(run())


def test_incomplete_material_prevents_http_generation(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test'),model_transport())) as c:
        c.get('/local')
        response=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'},files={'files':('执照.txt','名称：测试公司\n注册资本：100万元'.encode())})
        tid=response.json()['id'];await_task(c,tid)
        path=tmp_path/'tasks'/tid/'task.json';task=json.loads(path.read_text());task['files'][0]['extraction']['failed_chunks']=[2];path.write_text(json.dumps(task))
        r=c.post('/api/v2/tasks/'+tid+'/confirm',json={'reviewed':True,'revision':0,'fields':{}})
        assert r.status_code==409 and r.json()['detail']['code']=='incomplete_materials'
        assert not list((tmp_path/'tasks'/tid).glob('report-*.docx'))


def test_real_60_percent_and_2300_not_erased_as_template_samples():
    b,_=render_template('puhui',{'报告字段':{'股权比例':'60%','注册资本':'2300万元'}})
    text=''.join(n.text or '' for n in Document(BytesIO(b)).element.iter() if n.tag.endswith('}t'))
    assert '60%' in text and '2300万元' in text


def test_word_contains_material_appendix_for_fields_without_template_position():
    b,_=render_template('template2',{'报告字段':{'申请人名称':'甲公司'},'材料识别结果':[
        {'filename':'购销合同.pdf','type':'销购合同','fields':[{'field':'违约责任','value':'逾期承担违约金','page':3}]}
    ]})
    text=''.join(n.text or '' for n in Document(BytesIO(b)).element.iter() if n.tag.endswith('}t'))
    assert '材料识别结果与原文定位' in text and '违约责任' in text and '逾期承担违约金' in text and '第3页' in text


def finance_row(year, subject, amount, unit='元', company='甲公司', scope='合并', date=None):
    return {'fields':{k:field(k,v) for k,v in {'企业名称':company,'报表名称':'资产负债表','报表期间':date or f'{year}年12月31日',
        '报表项目':subject,'期末数或本期数':amount,'单位':unit,'币种':'人民币','报表口径':scope}.items()}}


def task_for(rows):
    return {'company':'甲公司','amount_wan':'100','template':'puhui','files':[{'name':'财报','extraction':{'type_id':'M39','records':rows}}]}


def test_financial_periods_units_zero_and_balance_equation():
    rows=[finance_row('2024','资产总计','10000'),finance_row('2025','资产总计','20000'),
          finance_row('2025','负债合计','0'),finance_row('2025','所有者权益合计','20000')]
    result,warnings,checks=financial_candidates(task_for(rows),mapping_for('puhui'))
    assert result['资产总计（本期）'][0]['value']=='2.00'
    assert result['资产总计（上期）'][0]['value']=='1.00'
    assert result['负债合计（本期）'][0]['value']=='0.00'
    assert checks[0]['status']=='pass' and not warnings
    assert result['资产总计（本期）'][0]['raw_value']=='20000'


def test_financial_no_date_invention_no_scope_mixing_and_no_default_one():
    result,warnings,_=financial_candidates(task_for([finance_row('2025','资产总计','1',date='上期')]),mapping_for('puhui'))
    assert not result and warnings
    rows=[finance_row('2025','资产总计','100',scope='合并'),finance_row('2025','资产总计','200',scope='母公司')]
    result,warnings,_=financial_candidates(task_for(rows),mapping_for('puhui'))
    assert not result and warnings


def test_financial_company_mismatch_and_unit_missing_not_filled():
    rows=[finance_row('2025','资产总计','999',company='乙公司'),finance_row('2025','负债合计','50',unit='')]
    result,warnings,_=financial_candidates(task_for(rows),mapping_for('puhui'))
    assert not result and len(warnings)==2


def test_financial_conflicting_same_subject_not_silently_overwritten():
    t=task_for([finance_row('2025','资产总计','100'),finance_row('2025','资产总计','200')])
    fields,warnings=report_candidates(t)
    assert fields['资产总计（本期）']['source']=='conflict'
    assert fields['资产总计（本期）']['value']=='' and warnings


def bank_data(rows):
    return {'meta':{'currency':field('currency','人民币')},'coverage':{'complete':True},'records':[{'fields':{k:field(k,v) for k,v in r.items()}} for r in rows]}


def test_bank_identical_amounts_zero_and_remark_preserved():
    d=bank_data([{'transaction_date':'2025-01-01','in_amount':'100','out_amount':'0','balance':'100','summary':'转入','remark':'货款'},
                 {'transaction_date':'2025-01-02','in_amount':'100','out_amount':'0','balance':'200','summary':'转入','remark':'货款'}])
    r=bank_checks(d)
    assert r['totals']['income']=='200' and r['row_count']==2
    assert d['records'][0]['fields']['summary']['value']=='转入'
    assert d['records'][0]['fields']['remark']['value']=='货款'


def test_bank_missing_balance_breaks_chain_and_blank_amount_never_zero():
    d=bank_data([{'transaction_date':'2025-01-01','in_amount':'10','out_amount':'0','balance':'100'},
                 {'transaction_date':'2025-01-02','in_amount':'10','out_amount':'0'},
                 {'transaction_date':'2025-01-03','in_amount':'10','balance':'500'}])
    r=bank_checks(d)
    assert r['totals'] is None and not r['balance_checks']


def test_bank_account_conflict_no_cross_account_total():
    d=bank_data([{'in_amount':'100','out_amount':'0'}]);d['conflicts']=[{'field':'account_number'}]
    assert bank_checks(d)['status']=='needs_review'


def test_invoice_objects_keep_buyer_and_number_paired_on_same_page():
    class Client:
        async def model(self,*args):
            return {'documents':[{'meta':{'发票号码':field('发票号码',num),'购买方名称':field('购买方名称',buyer)},
                 'records':[{'金额':field('金额',amount)}]} for num,buyer,amount in [('001','甲公司','100'),('002','乙公司','200')]]}
    async def run():
        d=ParsedDocument('a','b','发票','local',blocks=[Block('p1','发票001 甲公司 100\n发票002 乙公司 200','n',1)])
        r=await extract_material(d,'M18',Client())
        assert len(r['segments'])==2
        assert [x['document_meta']['发票号码']['value'] for x in r['records']]==['001','002']
        assert [x['document_meta']['购买方名称']['value'] for x in r['records']]==['甲公司','乙公司']
    asyncio.run(run())


def test_financial_context_inherited_only_from_own_table():
    class Client:
        async def model(self,*args):
            return {'documents':[{'meta':{'企业名称':field('企业名称',company),'报表期间':field('报表期间',date)},
                                  'records':[{'报表项目':field('报表项目','资产总计'),'期末数或本期数':field('期末数或本期数',amount)}]}
                                 for company,date,amount in [('甲公司','2024年12月31日','100'),('乙公司','2025年12月31日','200')]]}
    async def run():
        d=ParsedDocument('a','b','财报','local',blocks=[Block('p1','甲公司 2024年12月31日 资产总计 100\n乙公司 2025年12月31日 资产总计 200','n',1)])
        r=await extract_material(d,'M39',Client())
        assert [x['fields']['企业名称']['value'] for x in r['records']]==['甲公司','乙公司']
        assert [x['fields']['报表期间']['value'] for x in r['records']]==['2024年12月31日','2025年12月31日']
    asyncio.run(run())


def test_empty_application_title_does_not_unlock_report():
    class Client:
        async def model(self,*args):return {'meta':{'资料名称':field('资料名称','授信申请表')},'records':[]}
    async def run():
        d=ParsedDocument('a','b','空表','local',blocks=[Block('p1','授信申请表\n申请金额：请输入','n',1)])
        x=await extract_material(d,'M31',Client())
        assert x['business_field_count']==0
        assert generation_blockers({'files':[{'name':'空表','extraction':x}]})
    asyncio.run(run())


def test_historical_result_without_coverage_cannot_generate():
    assert generation_blockers({'files':[{'name':'旧结果','extraction':{'fields':[field('公司名称','甲公司')]}}]})


def test_entry_company_must_match_borrower_identity_material():
    extraction={'type_id':'M03','business_field_count':2,'coverage':{'complete':True},
                'fields':[field('申请人名称','乙公司'),field('统一社会信用代码','91360000TEST')]}
    task={'company':'甲公司','template':'template2','files':[{'name':'营业执照.pdf','status':'extracted','extraction':extraction}]}
    task['diligence']=assess_case(task,{})
    assert task['diligence']['identity_check']['status']=='mismatch'
    blockers=generation_blockers(task)
    assert blockers and '入口客户名称与主体材料不一致' in blockers[0]


def test_entry_company_matching_identity_material_allows_draft():
    extraction={'type_id':'M03','business_field_count':2,'coverage':{'complete':True},
                'fields':[field('申请人名称','甲公司'),field('统一社会信用代码','91360000TEST')]}
    task={'company':'甲公司','template':'template2','files':[{'name':'营业执照.pdf','status':'extracted','extraction':extraction}]}
    task['diligence']=assess_case(task,{})
    assert task['diligence']['identity_check']['status']=='match'
    assert not generation_blockers(task)


def test_related_guarantor_licence_does_not_invalidate_borrower():
    def licence(name):
        return {'type_id':'M03','business_field_count':2,'coverage':{'complete':True},
                'fields':[field('申请人名称',name),field('统一社会信用代码','91360000TEST')]}
    guarantee={'type_id':'M29','business_field_count':2,'coverage':{'complete':True},
               'fields':[field('担保人或反担保人','乙公司'),field('债务人','甲公司')]}
    task={'company':'甲公司','template':'template2','files':[
        {'id':'1','name':'甲公司营业执照','status':'extracted','extraction':licence('甲公司')},
        {'id':'2','name':'乙公司营业执照','status':'extracted','extraction':licence('乙公司')},
        {'id':'3','name':'保证合同','status':'extracted','extraction':guarantee}]}
    apply_subject_checks(task);task['diligence']=assess_case(task,{})
    assert task['diligence']['identity_check']['status']=='match'
    assert task['files'][1]['subject_check']['status']=='related'
    assert not generation_blockers(task)


def test_docx_keeps_header_table_order(tmp_path):
    from ddservice.parsers import Parser
    from ddservice.clients import Clients
    p=tmp_path/'multi.docx';d=Document()
    for title in ['2024资产负债表','2025资产负债表']:
        d.add_paragraph(title);t=d.add_table(rows=1,cols=1);t.cell(0,0).text=title+'金额'
    d.save(p)
    async def run():
        c=Clients(Settings(data_dir=tmp_path/'data'))
        try:
            doc=await Parser(c.settings,c).parse(p)
            assert [b.text for b in doc.blocks]==['2024资产负债表','2024资产负债表金额','2025资产负债表','2025资产负债表金额']
        finally:await c.close()
    asyncio.run(run())


def test_compact_row_contract_reconstructs_per_field_evidence():
    class Client:
        async def model(self,*args):
            return {'meta':{},'records':[{'block_id':'p1','evidence':'2025-01-01 | 100 | 0 | 备注甲',
                'fields':{'transaction_date':'2025-01-01','in_amount':'100','out_amount':'0','remark':'备注甲'}}]}
    async def run():
        d=ParsedDocument('a','b','流水','local',blocks=[Block('p1','2025-01-01 | 100 | 0 | 备注甲','n',1)])
        r=await extract_material(d,'M11',Client())
        assert len(r['records'])==1 and r['records'][0]['fields']['out_amount']['value']=='0'
        assert all(f['value'] in f['evidence'] for f in r['fields'])
    asyncio.run(run())



def test_official_50_200_template_is_the_user_selected_word():
    template=Path('ddservice/assets/templates/puhui.docx')
    assert hashlib.sha256(template.read_bytes()).hexdigest()=='f15b0bc0b1692dbcc0bdce07c3d3c66c73c3627d4bb33393c620ffa5d1271b97'


def test_summary_external_slots_and_borrower_scope_are_composed():
    task={'company':'甲公司','template':'puhui','amount_wan':'100','files':[
        {'name':'营业执照.pdf','extraction':{'type_id':'M03','fields':[field('申请人名称','甲公司'),field('统一社会信用代码','91360000123456789X')]}},
        {'name':'借款申请.pdf','extraction':{'type_id':'M31','fields':[field('申请人或借款人','甲公司'),field('调查或申报机构','赣州银行某支行'),
            field('申请事项','流动资金循环贷款'),field('期限','12个月'),field('利率','4.5%'),field('用途','购买原材料'),field('担保方式','保证'),field('编制日期','2026年9月17日')]}},
        {'name':'乙公司发票.pdf','extraction':{'type_id':'M18','fields':[field('购买方名称','乙公司'),field('销售方名称','丙公司'),field('货物或服务名称','不应写入的商品')]}}
    ]}
    fields,warnings=report_candidates(task)
    assert fields['授信单位']['value']=='甲公司'  # Cover label means borrower, not reporting bank.
    assert fields['申请授信额度']['value']=='100'
    assert fields['期限_借款人申请']['value']=='12个月'
    assert fields['授信额度']['value']=='100万元' and fields['授信金额']['value']==''
    assert fields['授信期限']['value']=='12' and fields['is_新增']['value']==''
    assert fields['借款人征信情况及不良记录']['value']==''
    assert '不应写入的商品' not in fields['主要产品']['value']
    assert any('材料主体与借款人不一致' in warning for warning in warnings)
