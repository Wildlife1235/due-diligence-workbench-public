"""Regression of actual failure modes, plus declared-format and safe-unknown boundaries."""
import asyncio
from pathlib import Path
import pytest
from openpyxl import Workbook
from docx import Document
from PIL import Image
from ddservice.config import Settings
from ddservice.clients import Clients
from ddservice.parsers import Parser
from ddservice.contracts import Block, ParsedDocument, CapabilityError
from ddservice.extraction import classify, extract_material
from ddservice.diligence_rules import assess_case
from ddservice.material_state import field_gaps
from ddservice.material_routes import compose_report
from ddservice.report_quality import comparison_key, application_rates
from ddservice.structured_readers import financial_tables, payroll_table
from ddservice.workflow import reusable_parse

def item(k,v,quote=None):return dict(field=k,value=v,evidence=quote or k+'：'+v,block_id='p1',filename='材料.txt',page=1)
def task(files):return dict(company='测试公司',amount_wan='100',template='puhui',files=files)

def test_uploaded_failure_is_not_missing_material():
    f=dict(id='1',name='征信.pdf',status='failed',requested_type='M21',error='no_parsed_content')
    r=next(x for x in assess_case(task([f]))['requirements'] if x['id']=='credit_risk')
    assert r['status']=='processing_failed' and r['files']==['征信.pdf']
    assert next(x for x in assess_case(task([]))['requirements'] if x['id']=='credit_risk')['status']=='missing'
    fields={'借款人征信情况及不良记录':{'value':'','source':'missing'}}
    field_gaps(task([f]),fields)
    assert fields['借款人征信情况及不良记录']['gap']['status']=='processing_incomplete'

def test_authorization_does_not_replace_credit_report():
    f={'id':'1','name':'授权书.pdf','extraction':{'type_id':'M32','fields':[item('授权人或被查询主体','测试公司')],'coverage':{'complete':True}}}
    assert next(x for x in assess_case(task([f]))['requirements'] if x['id']=='credit_risk')['status']=='missing'

def test_unknown_classification_preserves_review_boundary():
    class Model:
        async def model(self,*args,**kwargs):return {'type_id':'unknown'}
    doc=ParsedDocument('id','sha','新材料.txt','local',blocks=[Block('p1','这是此前没有定义的专门业务凭证','native_text')])
    with pytest.raises(CapabilityError,match='material_type_needs_review'):asyncio.run(classify(doc,Model()))

def test_date_normalization_preserves_precision():
    assert comparison_key('成立时间','2016年09月27日')==comparison_key('成立时间','2016-9-27')
    assert comparison_key('成立时间','2016年09月')!=comparison_key('成立时间','2016-9-01')
    assert comparison_key('成立时间','2016-2-30')=='2016-2-30'

def test_execution_rate_not_target_price():
    file={'parsed':{'blocks':[{'text':'贷款申请书 测试公司'}]}}
    wrong=item('利率','3.6%','目标定价利率：3.6%')
    correct=item('申请执行利率','4.0%','申请执行利率：4.0%')
    assert application_rates(file,[wrong,correct])==[correct]
    assert application_rates(file,[wrong])==[]

def test_buying_goods_does_not_make_borrower_seller():
    fields=[item('甲方','测试公司'),item('乙方','供应商'),item('购买方','测试公司'),item('货物或服务名称','啤酒')]
    result,_=compose_report(task([{'id':'1','name':'采购合同.txt','status':'extracted','extraction':{'type_id':'M01','fields':fields,'coverage':{'complete':True}}}]))
    assert '借款人提供' not in result['经营模式']['value']
    assert '角色尚需' in result['经营模式']['value']

def test_sparse_excel_keeps_rows_and_native_payroll(tmp_path):
    p=tmp_path/'工资.xlsx';w=Workbook();s=w.active
    s['B1']='企业名称：测试公司';s['B2']='2025年9月工资表'
    s.append([None,'姓名','应发工资','实发工资']);s.append([None,'张某',100,90]);s.append([None,'李某',200,180]);w.save(p)
    async def run():
        c=Clients(Settings(data_dir=tmp_path/'data'))
        try:
            doc=await Parser(c.settings,c).parse(p)
            assert 'B4=张某' in doc.blocks[3].text and doc.blocks[3].locator.endswith('!4')
            data=payroll_table(doc)
            assert len(data['records'])==2 and data['meta']['企业名称']['value']=='测试公司'
            assert data['records'][0]['fields']['实发工资']['value']=='90'
        finally:await c.close()
    asyncio.run(run())

def test_embedded_image_is_read_and_failure_invalidates_coverage(tmp_path):
    p=tmp_path/'嵌图.docx';img=tmp_path/'page.png';Image.new('RGB',(50,50),'white').save(img)
    d=Document();d.add_paragraph('公司名称：测试公司');d.add_picture(str(img));d.save(p)
    from zipfile import ZipFile
    with ZipFile(p,'a') as z:z.writestr('word/media/','')
    async def run():
        c=Clients(Settings(data_dir=tmp_path/'data'));parser=Parser(c.settings,c)
        try:
            async def ocr(path):return '这是一张银行流水扫描图片，收入金额100','fake_ocr'
            parser.image=ocr;doc=await parser.parse(p)
            assert any('收入金额100' in b.text and b.locator.startswith('word/media/') for b in doc.blocks)
            assert len(doc.assets)==1
            async def failed(path):raise CapabilityError('timeout')
            parser.image=failed;partial=await parser.parse(p)
            assert partial.status=='partial' and partial.failed_units
            assert not reusable_parse(partial.to_dict(),partial.sha256)
        finally:await c.close()
    asyncio.run(run())

def test_tiff_multiple_frames_and_csv_empty_columns(tmp_path):
    p=tmp_path/'多页.tiff';im=Image.new('RGB',(20,20),'white');im.save(p,save_all=True,append_images=[im.copy()])
    csv=tmp_path/'流水.csv';csv.write_text('日期,收入,支出\n2025-01-01,,20\n',encoding='utf-8')
    async def run():
        c=Clients(Settings(data_dir=tmp_path/'data'));parser=Parser(c.settings,c)
        async def ocr(path):return '识别文字','fake'
        parser.image=ocr
        try:
            doc=await parser.parse(p);assert doc.expected_pages==2 and doc.processed_pages==[1,2]
            tab=await parser.parse(csv);assert tab.blocks[1].text=='2025-01-01 |  | 20'
        finally:await c.close()
    asyncio.run(run())

def test_short_date_financial_header_and_no_false_zero_success():
    doc=ParsedDocument('id','sha','财报.pdf','local',blocks=[Block('p1','资产负债表\n编制单位：测试公司\n2025-8-31 单位：元 人民币\n项目 | 期末余额 | 年初余额\n资产总计 | 100 | 90','apple_vision_table_v2',1)])
    data=financial_tables(doc);assert data['records'][0]['fields']['报表期间']['value']=='2025-8-31'
    doc.blocks[0].text='资产负债表\n模糊表头，不能解析'
    assert financial_tables(doc) is None

def test_other_materials_never_force_unrelated_template_fields():
    f={'id':'1','name':'其他.txt','status':'extracted','extraction':{'type_id':'M99','fields':[item('材料主体','测试公司'),item('原文事实','未知事实')],'coverage':{'complete':True}}}
    t=task([f]);compose_report(t)
    receipt=t['mapping_receipt']['files'][0]
    assert not receipt['routes'] and len(receipt['held_fields'])==2


def test_current_ocr_parse_can_be_reused_and_unknown_prevents_false_missing():
    doc=ParsedDocument('id','sha','x.docx','local',blocks=[Block('p1','text','apple_vision_table_v2')],status='parsed')
    assert reusable_parse(doc.to_dict(),'sha')
    f={'id':'1','name':'未知材料.txt','status':'needs_classification'}
    fields={'借款人征信情况及不良记录':{'value':'','source':'missing'}}
    field_gaps(task([f]),fields)
    assert fields['借款人征信情况及不良记录']['gap']['status']=='pending_classification'


def test_cover_has_no_unproven_revolving_product_or_missing_attachment_reference():
    from io import BytesIO
    from ddservice.template_report import render_template
    from docx.oxml.ns import qn
    for code in ('template2','puhui','template3'):
        result,_=render_template(code,{'报告字段':{},'贷款类型':'普惠小微流动资金贷款'},with_sources=False)
        text=''.join(n.text or '' for n in Document(BytesIO(result)).element.iter(qn('w:t')))
        assert '流动资金循环贷款' not in text and '普惠小微流动资金贷款' in text
        assert '详见担保能力分析表格' not in text
        assert '尚未附担保能力分析表' in text


def test_actual_pricing_label_supplement_keeps_requested_composite_rate():
    from ddservice.report_quality import supplement
    f={'id':'1','name':'定价表.pdf','extraction':{'type_id':'M31','fields':[item('客户名称','测试公司')]},
       'parsed':{'blocks':[{'block_id':'p1','text':'客户名称 测试公司\n目标综合利率：3.6000%\n贷款申请执行综合利率\n4.0000%'}]}}
    items=supplement(f)['fields']
    assert [x['value'] for x in application_rates(f,items)]==['4.0000%']


def test_literal_field_evidence_repair_does_not_accept_invented_values():
    class Model:
        async def model(self,*args,**kwargs):
            return {'meta':{},'records':[{'block_id':'p1','evidence':'评估对象：测试厂房 评估价值：100万元',
                'fields':{'评估对象':'测试厂房','评估价值':'100万元','评估方法':'不存在的评估方法'}}]}
    doc=ParsedDocument('id','sha','估值.txt','local',blocks=[Block('p1','评估对象：测试厂房\n评估机构：测试评估所\n评估价值：100万元','native_text')],status='parsed')
    data=asyncio.run(extract_material(doc,'M44',Model()))
    values={i['field']:i['value'] for i in data['fields']}
    assert values=={'评估对象':'测试厂房','评估价值':'100万元'}
    assert all(i['evidence'] in doc.blocks[0].text for i in data['fields'])


def test_platform_statement_title_beats_generic_bank_columns():
    doc=ParsedDocument('id','sha','流水.txt','local',blocks=[Block('p1','支付宝账单\n账户名称：测试公司\n平台名称：支付宝\n交易时间：2025年1月1日\n收入金额：100\n支出金额：0\n余额：100','native_text')])
    assert asyncio.run(classify(doc,None))=='M54'
    doc.blocks[0].text='其他尽调材料\n材料主体：测试公司\n材料用途：补充说明'
    with pytest.raises(CapabilityError,match='material_type_needs_review'):asyncio.run(classify(doc,None))


def test_combined_id_and_household_is_reviewable_not_silently_single_typed():
    doc=ParsedDocument('id','sha','组合.docx','local',blocks=[Block('a','常住人口登记卡\n户主 户口','ocr'),Block('b','中华人民共和国居民身份证\n签发机关\n有效期限','ocr')])
    assert asyncio.run(classify(doc,None)) == 'MIX_PERSONAL'


def test_payroll_without_employer_does_not_claim_subject_verified():
    from ddservice.workflow import apply_subject_checks
    f={'id':'1','name':'工资.xlsx','status':'needs_review','extraction':{'type_id':'M36','fields':[item('员工姓名','张某')],'coverage':{'complete':True}}}
    t=task([f]);apply_subject_checks(t)
    assert f['subject_check']['status']=='unverified'
    requirement=next(x for x in assess_case(t)['requirements'] if x['id']=='employment')
    assert requirement['status']!='complete'


def test_partial_financial_table_keeps_records_without_claiming_full_coverage():
    doc=ParsedDocument('id','sha','财务.pdf','local',blocks=[
        Block('p1','资产负债表\n编制单位：测试公司 2025-8-31 单位：元\n项目 | 期末余额 | 年初余额\n资产总计 | 100 | 90','apple_vision_table_v2',1),
        Block('p2','资产负债表\n表头不能识别','apple_vision_table_v2',2)])
    data=financial_tables(doc)
    assert data['records'] and not data['coverage']['complete']
    assert data['coverage']['unparsed_units']==[{'chunk':2,'reason':'table_context_missing'}]


def test_historical_unknown_type_is_presented_as_review_not_processing_failure(tmp_path):
    import json
    from ddservice.workflow import Workflow
    settings=Settings(data_dir=tmp_path);flow=Workflow(settings,None,None)
    tid='a'*32;p=flow.folder(tid);p.mkdir(parents=True)
    (p/'task.json').write_text(json.dumps({'files':[{'status':'failed','error':'material_type_needs_review'}]}))
    assert flow.read(tid)['files'][0]['status']=='needs_classification'


def test_corporate_valuation_never_becomes_controllers_personal_assets():
    f={'id':'1','name':'公司评估报告.txt','status':'extracted','extraction':{'type_id':'M44',
        'fields':[item('产权人','测试公司'),item('评估价值','100万元')],'coverage':{'complete':True}}}
    t=task([f]);t['template']='template3';compose_report(t)
    assert not any('实际控制人主要资产' in r['target'] for r in t['mapping_receipt']['files'][0]['routes'])


def test_model_payroll_names_are_not_a_verified_employee_total():
    f={'id':'1','name':'工资.pdf','status':'extracted','extraction':{'type_id':'M36',
       'fields':[item('企业名称','测试公司'),item('人数','10','序号10'),item('员工姓名','张某')],
       'coverage':{'complete':True},'segments':[{'meta':{'统计期间':item('统计期间','2025年10月')},'records':[{'fields':{'员工姓名':item('员工姓名','张某')}}]}]}}
    t=task([f]);fields,_=compose_report(t)
    assert fields['员工人数']['value']==''


def test_toc_page_start_preserves_template_topology():
    from io import BytesIO
    from docx.oxml.ns import qn
    from ddservice.template_report import render_template, ASSETS
    for code in ('template2','puhui','template3'):
        raw,_=render_template(code,{'报告字段':{},'贷款类型':'普惠小微流动资金贷款'},with_sources=False)
        doc=Document(BytesIO(raw)); original=Document(ASSETS/'templates'/f'{code}.docx')
        toc=next(p for p in doc.paragraphs if '目录' in p.text)
        assert toc.paragraph_format.page_break_before
        assert not any(b.get(qn('w:type'))=='page' for b in toc._p.iter(qn('w:br')))
        assert len(doc.paragraphs)==len(original.paragraphs)


def test_tax_and_expense_prose_preserves_evidence_without_claiming_income():
    from ddservice.report_quality import operating_evidence_excerpt
    fields=[item('taxpayer','测试公司'),item('type','增值税'),item('amount','100'),item('cert_no','123')]
    text=operating_evidence_excerpt('M10',fields)
    assert '增值税' in text and '不能直接折算为营业收入' in text
    assert 'cert_no' not in text and 'taxpayer' not in text and '100' not in text
    assert '不能替代销售收入凭证' in operating_evidence_excerpt('M12',[item('费用类型','保证金')])
    assert '仅证明账户信息' in operating_evidence_excerpt('M37',[item('开户银行','测试银行')])
    files=[{'id':str(i),'name':f'税单{i}.pdf','status':'extracted','extraction':{'type_id':'M10','fields':fields,'coverage':{'complete':True}}} for i in range(2)]
    result,_=compose_report(task(files))
    value=result['营业额交叉检验']
    assert value['value'].count('已提供完税凭证')==1 and len(value['evidence'])==8


def test_report_gap_labels_fit_cells_without_conflating_causes():
    from ddservice.report_quality import missing_display
    states=('missing_material','processing_incomplete','pending_classification','extraction_empty','subject_unverified','unfilled_evidence','manual_required')
    labels=[missing_display('本期资产',{'gap':{'status':s,'label':'很长的解释应保留在复核界面'}},{}) for s in states]
    assert len(set(labels))==len(states) and max(map(len,labels))<=5
