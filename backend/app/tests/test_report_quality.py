"""Synthetic evidence-routing and structured-reader regression cases."""
import asyncio
from decimal import Decimal
import pytest
from ddservice.contracts import Block, ParsedDocument
from ddservice.extraction import classify
from ddservice.report_quality import canonical_value, supplement, compose_prose
from ddservice.structured_readers import financial_tables, financial_spreadsheet, bank_pdf
from ddservice.validation import financial_candidates, bank_checks


def doc(text):
    return ParsedDocument('test','hash','synthetic.pdf','local',blocks=[Block('p1',text,'native_pdf',1)])


@pytest.mark.parametrize('raw',['贰佰万元整','人民币200万元','2000000元'])
def test_equivalent_capital(raw):
    assert canonical_value('注册资本',{'value':raw})=='200'
    assert canonical_value('注册资本',{'value':'300万元'})=='300'


@pytest.mark.parametrize('raw',['壹年','1年','12个月'])
def test_equivalent_term(raw):
    assert canonical_value('期限_借款人申请',{'value':raw})=='12个月'


def test_role_requires_explicit_label_and_same_borrower():
    f={'name':'实控人张甲.pdf','extraction':{'type_id':'M31','fields':[{'field':'申请人或借款人','value':'测试甲公司'}]},
       'parsed':{'blocks':[{'block_id':'p1','page':1,'text':'测试乙公司 实际控制人张甲及其配偶李乙。'}]}}
    assert len(supplement(f)['fields'])==1
    f['parsed']['blocks'][0]['text']='测试甲公司 实际控制人张甲及其配偶李乙，申请借款。'
    fields=supplement(f)['fields']
    assert {i['field']:i['value'] for i in fields}['实际控制人']=='张甲'
    assert {i['field']:i['value'] for i in fields}['配偶姓名']=='李乙'
    assert all(i.get('evidence') for i in fields[1:])


def test_missing_spouse_name_does_not_generate_empty_sentence():
    fields={k:{'value':'','source':'missing','evidence':[]} for k in ['实际控制人','身份证号','主要家庭成员','婚况']}
    compose_prose({'company':'测试公司','amount_wan':'100','files':[]},fields,
                  [({'extraction':{'type_id':'M09'}},[{'field':'登记日期','value':'2020年1月1日'}])])
    assert fields['主要家庭成员']['value']==''


def test_financial_ytd_and_unreadable_amount_not_monthly_or_zero():
    d=doc('利润表\n编制单位：测试公司 2025年10月 单位：元\n项目 | 行次 | 本期金额 | 本年金额\n一、营业收入 | 1 | 120 | 5000\n净利润 | 2 | 10 | O0\n')
    r=financial_tables(d)
    assert len(r['records'])==1 and r['warnings']
    record=r['records'][0]
    assert record['fields']['期末数或本期数']['value']=='5000'
    assert '期初数或上期数' not in record['fields']
    assert record['column_basis']=='本年累计'
    candidates,warnings,_=financial_candidates({'company':'测试公司','files':[{'extraction':r}]},{'营业收入（本期）'})
    assert candidates['营业收入（本期）'][0]['value']=='0.50'
    assert any('币种未注明' in w for w in warnings)
    other,_,_=financial_candidates({'company':'其他公司','files':[{'extraction':r}]},{'营业收入（本期）'})
    assert not other


def test_no_financial_header_borrowing_across_pages():
    d=doc('资产负债表\n单位名称：测试公司 2025年10月 单位：元\n资产 | 行次 | 年初余额 | 期末余额\n资产总计 | 1 | 100 | 200')
    d.blocks.append(Block('p2','现金流量表\n项目 | 行次 | 本期金额 | 本年金额\n现金流入 | 1 | 1 | 999','ocr',2))
    r=financial_tables(d)
    assert len(r['records'])==1
    assert r['segments'][1]['held_reason']=='table_context_missing'
    assert r['warnings']


def test_native_bank_printed_order_and_balance_checks():
    d=doc('测试银行账户明细\n本方户名：测试公司 查询 人民币\n账号 | 交易时间 | 借方发生额 | 贷方发生额 | 余额\n123 | 2025010115:00:00 | 0 | 10 | 110\n123 | 2025010114:00:00 | 20 | 0 | 90')
    r=bank_pdf(d)
    assert len(r['records'])==2
    checks=bank_checks(r)
    assert checks['status']=='checked'
    assert Decimal(checks['totals']['income'])==10
    assert Decimal(checks['totals']['expense'])==20
    d.blocks[0].text=d.blocks[0].text.replace('20 | 0 | 90','20 | 0 | 999')
    assert bank_checks(bank_pdf(d))['status']!='checked'
    d.blocks[0].text+='\n123 | 20250102 | 10 | 0'
    assert bank_pdf(d) is None


def test_content_classification_beats_filename_without_model():
    class NoModel:
        async def model(self,*a,**k):raise AssertionError('unexpected model call')
    d=doc('中国银行账户明细\n本方户名：测试公司\n'+'常规页头 '*60+'\n借方发生额 | 贷方发生额 | 余额 | 交易时间')
    d.filename='日记账.pdf'
    assert asyncio.run(classify(d,NoModel()))=='M11'
    d.blocks[0].text='增值税及附加税费申报表\n纳税人名称：测试公司\n发票明细'
    assert asyncio.run(classify(d,NoModel()))=='M38'


@pytest.mark.parametrize('method',['native_xls','native_xlsx'])
def test_native_finance_preserves_sheet_period_column_and_original_evidence(method):
    from ddservice.extraction import _sheet_cells, deterministic_financial_report
    def row(sheet,index,values):
        text=' | '.join((f'C{c}' if method=='native_xls' else f'{chr(64+c)}{index+1}')+'='+v for c,v in values.items())
        return Block(f's{sheet}r{index}',text,method,locator=f'sheet{sheet}!row:{index+1}')
    blocks=[]
    for sheet,year in enumerate((2024,2025)):
        blocks.extend([row(sheet,0,{1:'利润表'}),row(sheet,1,{1:'编制单位:测试公司',3:f'{year}年4月',4:'单位:元'}),
                       row(sheet,2,{1:'项目',2:'行数',3:'本年累计金额',4:'本月金额'}),
                       row(sheet,3,{1:'净利润',2:'1',3:str(10000*(sheet+1)),4:'99'}),
                       row(sheet,4,{1:'营业收入',2:'2',4:'88'})])
    d=ParsedDocument('f','h','财务.xlsx','local',blocks=blocks)
    r=deterministic_financial_report(d)
    assert r['reader']=='native-financial-spreadsheet-v1' and len(r['records'])==2
    assert [x['fields']['报表期间']['value'] for x in r['records']]==['2024年4月','2025年4月']
    assert [x['fields']['期末数或本期数']['value'] for x in r['records']]==['10000','20000']
    originals={b.block_id:b for b in blocks}
    for item in r['fields']:
        if item.get('source')=='missing':continue
        b=originals[item['block_id']]
        assert item['evidence']==b.text and item['locator']==b.locator
        assert b.text[item['evidence_start']:item['evidence_end']]==item['evidence']
    c,_,_=financial_candidates({'company':'测试公司','files':[{'extraction':r}]},{'净利润（本期）','净利润（上期）'})
    assert c['净利润（本期）'][0]['value']=='2.00' and c['净利润（上期）'][0]['value']=='1.00'
    # A worksheet cannot inherit another worksheet's missing context.
    d.blocks=[b for b in blocks if b.block_id!='s1r1']
    assert financial_spreadsheet(d) is None


@pytest.mark.parametrize('extra',['编制单位:其他公司','单位:万元','2026年4月','利润表'])
def test_native_finance_declines_ambiguous_sheet(extra):
    d=doc('')
    d.blocks=[Block('s0r0','C1=利润表 | C2='+extra,'native_xls'),
              Block('s0r1','C1=编制单位:测试公司 | C3=2025年4月 | C4=单位:元','native_xls'),
              Block('s0r2','C1=项目 | C2=行次 | C3=本年累计金额 | C4=本月金额','native_xls'),
              Block('s0r3','C1=净利润 | C2=1 | C3=100 | C4=20','native_xls')]
    assert financial_spreadsheet(d) is None


@pytest.mark.parametrize('currency',['USD','美元','港币','EUR','JPY','澳元'])
def test_explicit_foreign_financial_currency_not_treated_as_missing(currency):
    d=doc(f'利润表\n编制单位：测试公司 2025年4月 单位：元 币种：{currency}\n项目 | 本年金额 | 本月金额\n净利润 | 10000 | 99')
    r=financial_tables(d)
    assert r['records'][0]['fields']['币种']['value']==currency
    c,_,_=financial_candidates({'company':'测试公司','files':[{'extraction':r}]},{'净利润（本期）'})
    assert not c


@pytest.mark.parametrize('raw',['2025-1-2','2025年1月2日','2025/1/2 08:10','2025010208:10:00'])
def test_bank_dates_normalize_without_truncating(raw):
    r={'coverage':{'complete':True},'meta':{'currency':{'value':'人民币'}},'records':[{'fields':{k:{'value':v} for k,v in {'transaction_date':raw,'in_amount':'10','out_amount':'0','balance':'10'}.items()}}]}
    assert bank_checks(r)['totals']['period_start']=='2025-01-02'
    r['records'][0]['fields']['transaction_date']['value']='2025-2-30'
    assert bank_checks(r)['totals'] is None


def test_bank_prose_keeps_foreign_currency_and_rechecks_stale_total():
    r={'type_id':'M11','coverage':{'complete':True},'meta':{'currency':{'value':'USD'}},'records':[{'fields':{k:{'value':v} for k,v in {'transaction_date':'2025-1-2','in_amount':'10000','out_amount':'0','balance':'10000'}.items()}}]}
    f={'name':'美元流水.txt','extraction':r,'business_checks':{'totals':{'income':'99999'}}}
    fields={'主要结算情况':{'value':'','source':'missing','evidence':[]}}
    compose_prose({'company':'测试公司','amount_wan':'100','files':[f]},fields,[(f,[])])
    text=fields['主要结算情况']['value']
    assert '2025-01-02至2025-01-02' in text and '收入10000' in text and 'USD' in text and '万元' not in text
    r['meta']['currency']['value']='元'
    assert bank_checks(r)['totals'] is None
