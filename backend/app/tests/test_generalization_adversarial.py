"""Offline synthetic adversarial cases; all names, numbers and organizations are fictitious."""
import asyncio
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import Workbook

from ddservice.config import Settings
from ddservice.contracts import Block, ParsedDocument
from ddservice.extraction import classify, deterministic_bank_statement, extract_material
from ddservice.fixed_form_readers import read_fixed_form
from ddservice.material_routes import compose_report
from ddservice.parsers import Parser
from ddservice.report_quality import supplement
from ddservice.structured_readers import bank_pdf, financial_tables, payroll_table
from ddservice.validation import bank_checks
from ddservice.workflow import apply_subject_checks, refresh_report_fields

ID1='000000000000000001'
ID2='000000000000000002'
CODE='00000000000000000X'


def doc(text, filename='虚构材料.pdf', method='ocr'):
    return ParsedDocument('f','synthetic',filename,'local',blocks=[Block('p1',text,method,1)],status='parsed')


def item(field,value):
    return {'field':field,'value':value,'evidence':field+'：'+value,'page':1,'block_id':'p1'}


def file(fid,tid,items,text=''):
    return {'id':str(fid),'name':f'虚构{tid}.txt','status':'extracted',
            'parsed':{'blocks':[{'block_id':'p1','page':1,'text':text}]},
            'extraction':{'type_id':tid,'fields':items,'records':[],'coverage':{'complete':True}}}


def task(company,files):
    return {'company':company,'template':'puhui','amount_wan':'100','files':files}


class MockModel:
    def __init__(self,field,value,evidence,auto=False):
        self.settings=Settings(model_base_url='http://127.0.0.1:9999/v1',model_key='synthetic',auto_apply_model_candidates=auto)
        self.field,self.value,self.evidence=field,value,evidence
        self.calls=0
    async def model(self,*args,**kwargs):
        self.calls+=1
        return {'fields':[{'field':self.field,'value':self.value,'evidence':self.evidence,'block_id':'p1'}]}


@pytest.mark.parametrize('text,name',[
 ('居民身份证\n姓名：李虚构\n公民身份号码：'+ID1,'李虚构'),
 ('居民身份证\n李虚构\n姓名\n别女民族汉\n公民身份号码：'+ID1,'李虚构'),
 ('居民身份证\n姓 名：李虚构\n性 别：女\n公民身份号码：'+ID1,'李虚构'),
 ('居民身份证\n  姓 名\n  李虚构\n公民身份号码：'+ID1,'李虚构'),
 ('居民身份证\n姓名：阿依古丽·虚构\n公民身份号码：'+ID1,'阿依古丽·虚构'),
 ('居民身份证\n阿依古丽·虚构\n姓 名\n别女民族汉\n公民身份号码：'+ID1,'阿依古丽·虚构'),
])
def test_m05_name_variants(text,name):
    result=read_fixed_form(doc(text),'M05')
    name_field=next(x for x in result['fields'] if x['field']=='姓名')
    assert name_field['value']==name and name_field['evidence'] in text
    assert next(x['value'] for x in result['fields'] if x['field']=='公民身份号码')==ID1


@pytest.mark.parametrize('auto',[False,True],ids=['candidate-only','auto-apply'])
def test_m05_missing_name_triggers_local_model(auto):
    text='居民身份证\n人物：李虚构\n公民身份号码：'+ID1
    client=MockModel('姓名','李虚构','人物：李虚构',auto)
    result=asyncio.run(extract_material(doc(text),'M05',client,strategy='selective'))
    assert client.calls==1 and result['model_candidates'][0]['value']=='李虚构'
    assert any(i['field']=='姓名' for i in result['fields'])==auto


def test_m05_multiple_persons_never_mixed_or_model_applied():
    d=doc('居民身份证\n姓名：李虚构\n公民身份号码：'+ID1)
    d.blocks.append(Block('p2','居民身份证\n姓名：张虚构\n公民身份号码：'+ID2,'ocr',2))
    client=MockModel('姓名','李虚构','姓名：李虚构',True)
    r=asyncio.run(extract_material(d,'M05',client,strategy='selective'))
    assert len(r['segments']) == 2 and len([x for x in r['fields'] if x['field'] == '姓名']) == 2
    assert client.calls == 0


def test_m05_vision_only_fallback_stays_candidate(tmp_path):
    from ddservice.contracts import CapabilityError
    image=tmp_path/'虚构证件.png';image.write_bytes(b'synthetic image bytes')
    d=doc('居民身份证\n公民身份号码：'+ID1);d.assets=[{'path':str(image),'page':1}]
    class Vision:
        settings=Settings(vision_enabled=True)
        async def model(self,*args,**kwargs):raise CapabilityError('model_credentials_not_configured')
        async def model_vision(self,*args,**kwargs):return {'fields':[{'field':'姓名','value':'李虚构'}]}
    r=asyncio.run(extract_material(d,'M05',Vision(),strategy='selective'))
    assert r['model_candidates'][0]['value']=='李虚构' and not any(x['field']=='姓名' for x in r['fields'])


@pytest.mark.parametrize('text',[
 '营业执照\n统一社会信用代码：'+CODE+'\n名称：虚构制造有限公司',
 '营业执照\n统一社会信用代码\n'+CODE+'\n名称\n虚构制造有限公司',
 '营业执照\n统 一 社 会 信 用 代 码：'+CODE+'\n名称：虚构制造有限公司',
])
def test_m03_label_variants(text):
    fields=read_fixed_form(doc(text),'M03')['fields']
    assert {x['field']:x['value'] for x in fields}['统一社会信用代码']==CODE
    assert {x['field']:x['value'] for x in fields}['申请人名称']=='虚构制造有限公司'


def test_m03_missing_core_local_model_candidate():
    text='营业执照\n证照编号：'+CODE+'\n名称：虚构制造有限公司'
    client=MockModel('统一社会信用代码',CODE,'证照编号：'+CODE)
    r=asyncio.run(extract_material(doc(text),'M03',client,strategy='selective'))
    assert client.calls==1 and r['model_candidates'][0]['value']==CODE
    assert not any(x['field']=='统一社会信用代码' for x in r['fields'])


def test_m03_no_rule_fields_can_still_produce_evidence_backed_candidate():
    text='营业执照\n编号：'+CODE
    client=MockModel('统一社会信用代码',CODE,'编号：'+CODE,auto=True)
    r=asyncio.run(extract_material(doc(text),'M03',client,strategy='selective'))
    assert client.calls==1 and r['model_candidates'][0]['value']==CODE
    assert r['name']=='营业执照' and r['failed_chunks']==[] and r['fields'][0]['value']==CODE


@pytest.mark.parametrize('type_id,field,value,text',[
    ('M03','统一社会信用代码',CODE,'营业执照\n编号：'+CODE),
    ('M05','姓名','李虚构','居民身份证\n人物：李虚构'),
])
def test_empty_rules_default_uses_general_model(type_id,field,value,text):
    class GeneralModel:
        settings=Settings(model_base_url='http://127.0.0.1:9999/v1',model_key='synthetic')
        calls=0
        async def model(self,system,user,**kwargs):
            self.calls+=1
            evidence=text.splitlines()[-1]
            return {'meta':{field:{'value':value,'evidence':evidence,'block_id':'p1'}},'records':[]}
    client=GeneralModel()
    result=asyncio.run(extract_material(doc(text),type_id,client,strategy='selective'))
    assert client.calls==1 and any(x['field']==field and x['value']==value for x in result['fields'])
    assert result.get('reader')!='fixed-form-label-v1'


def test_empty_id_rules_vision_shell_keeps_contract(tmp_path):
    from ddservice.contracts import CapabilityError
    path=tmp_path/'synthetic.png';path.write_bytes(b'synthetic image')
    d=doc('居民身份证\n遮挡区域');d.assets=[{'path':str(path),'page':1}]
    class Vision:
        settings=Settings(vision_enabled=True)
        async def model(self,*args,**kwargs):raise CapabilityError('model_credentials_not_configured')
        async def model_vision(self,*args,**kwargs):return {'fields':[{'field':'姓名','value':'李虚构'}]}
    result=asyncio.run(extract_material(d,'M05',Vision(),strategy='selective'))
    assert result['name']=='身份证' and result['failed_chunks']==[]
    assert not result['fields'] and result['model_candidates'][0]['value']=='李虚构'


def test_m03_address_prefix_and_genuine_conflict():
    company='虚构制造有限公司'
    a=file(1,'M03',[item('申请人名称',company),item('经营地址','虚构市甲路')])
    b=file(2,'M04',[item('公司名称',company),item('住所','虚构市甲路一号')])
    f=compose_report(task(company,[a,b]))[0]['经营地址'];assert f['value']=='虚构市甲路一号'
    b['extraction']['fields'][-1]['value']='虚构市乙路二号'
    assert compose_report(task(company,[a,b]))[0]['经营地址']['source']=='conflict'


def financial_doc(company,unit='万元',style='double',reverse=False):
    scale={'元':10000,'千元':10,'万元':1}[unit]
    vals=lambda v:str(v*scale)
    columns='期末余额 | 年初余额' if reverse else '年初余额 | 期末余额'
    def amounts(v):
        current,previous=vals(v),vals(v//2)
        return f'{current} | {previous}' if reverse else f'{previous} | {current}'
    head=f'资产负债表\n单位名称：{company}\n2025年12月31日\n单位：{unit}\n'
    left=[('资产总计',100),('流动资产合计',80),('存货',16)]
    right=[('负债合计',50),('流动负债合计',40),('所有者权益合计',50)]
    if style=='single':
        rows=left+right
        text=head+f'项目 | {columns}\n'+'\n'.join(f'{k} | {amounts(v)}' for k,v in rows)
    else:
        header='负债 | 行次' if style=='double' else '负债行次 | '
        text=head+f'资产 | 行次 | {columns} | {header} | {columns}\n'
        text+='\n'.join(f'{a} | {i+1} | {amounts(v)} | {b} | {i+10} | {amounts(w)}' for i,((a,v),(b,w)) in enumerate(zip(left,right)))
    return doc(text,method='rapid_ocr_table_v2')


@pytest.mark.parametrize('style,reverse,unit',[
 ('double',False,'万元'),('glued',False,'万元'),('single',False,'万元'),
 ('double',True,'万元'),('double',False,'元'),('double',False,'千元'),('single',True,'元'),
])
def test_m39_layout_unit_and_ratios(style,reverse,unit):
    company='虚构制造有限公司';data=financial_tables(financial_doc(company,unit,style,reverse))
    assert data and all(not r['fields']['报表项目']['value'].isdigit() for r in data['records'])
    f=file(1,'M39',[]);f['extraction']=data;t=task(company,[f]);fields,_=compose_report(t)
    assert fields['资产总计（本期）']['value']=='100.00'
    asset=next(r for r in data['records'] if r['fields']['报表项目']['value']=='资产总计')
    assert Decimal(asset['fields']['期初数或上期数']['value'])==Decimal(50)*{'元':10000,'千元':10,'万元':1}[unit]
    refresh_report_fields(t)
    assert [t['fields'][k]['value'] for k in ('资产负债率','流动比率','速动比率')]==['50.00%','2.00','1.60']


def bank_text(bank='示例工商银行',company='虚构制造有限公司'):
    return f'{bank}交易明细\n户名：{company} 账号：0000000000000001 币种：人民币\n交易日期 | 收入金额 | 支出金额 | 账户余额\n2025-01-01 | 100 | 0 | 100\n2025-01-02 | 0 | 20 | 80'


@pytest.mark.parametrize('bank',['示例工商银行','示例农商银行'])
def test_m11_bordered_synthetic_banks(bank):
    data=bank_pdf(doc(bank_text(bank),method='native_pdf'))
    checks=bank_checks(data)
    assert len(data['records'])==2 and checks['totals']['income']=='100' and checks['totals']['expense']=='20'


def test_m11_multipage_total_rows_are_not_transactions():
    d=doc(bank_text(),method='native_pdf')
    d.blocks.append(Block('p2','示例工商银行交易明细\n户名：虚构制造有限公司 币种：人民币\n交易日期 | 收入金额 | 支出金额 | 账户余额\n2025-01-03 | 10 | 0 | 90\n合计 | 110 | 20 |', 'native_pdf',2))
    r=bank_pdf(d);assert len(r['records'])==3 and bank_checks(r)['totals']['income']=='110'


def test_m11_missing_account_holder_not_attributed():
    d=doc(bank_text().replace('户名：虚构制造有限公司 ',''),method='native_pdf');data=bank_pdf(d)
    f=file(1,'M11',[]);f['extraction']=data;t=task('虚构制造有限公司',[f]);apply_subject_checks(t)
    assert f['subject_check']['status']=='unverified'
    assert not compose_report(t)[0]['对现金流的分析']['value']


def test_m11_two_corporate_banks_keep_separate_totals():
    files=[]
    for i,bank in enumerate(('示例工商银行','示例农商银行'),1):
        f=file(i,'M11',[]);f['extraction']=bank_pdf(doc(bank_text(bank),method='native_pdf'));files.append(f)
    fields,_=compose_report(task('虚构制造有限公司',files))
    text=fields['对现金流的分析']['value']
    assert '示例工商银行' in text and '示例农商银行' in text
    assert all(f['business_checks']['totals']['income']=='100' for f in files)


def test_m11_xlsx_reordered_columns(tmp_path):
    path=tmp_path/'虚构流水.xlsx';book=Workbook();s=book.active
    s.append(['开户行','示例农商银行']);s.append(['户名','虚构制造有限公司']);s.append(['币种','人民币'])
    s.append(['余额','支出金额','交易日期','收入金额']);s.append([100,0,'2025-01-01',100]);s.append([80,20,'2025-01-02',0]);book.save(path)
    parser=Parser(Settings(data_dir=tmp_path),None);d=asyncio.run(parser.parse(path));r=deterministic_bank_statement(d)
    assert len(r['records'])==2 and bank_checks(r)['totals']['expense']=='20'


@pytest.mark.parametrize('company,person,spouse,product,payhead',[
 ('虚构制造有限公司','张虚甲','李虚甲','精密零部件','姓名 | 应发工资'),
 ('虚构商贸有限公司','张虚乙','李虚乙','日用百货批发','职工姓名 | 实发工资'),
 ('虚构餐饮有限公司','张虚丙','李虚丙','餐饮服务','员工姓名 | 应发金额'),
],ids=['manufacturing','wholesale','catering'])
def test_cross_industry_end_to_end(company,person,spouse,product,payhead):
    licence=doc(f'营业执照\n统一社会信用代码：{CODE}\n名称：{company}\n法定代表人：{person}\n住所：虚构市甲路1号')
    identity=doc(f'居民身份证\n姓名：{person}\n公民身份号码：{ID1}')
    request=f'借款申请书\n{company} 实际控制人：{person}及其配偶：{spouse}，申请资金。'
    assert asyncio.run(classify(licence,None))=='M03'
    assert asyncio.run(classify(identity,None))=='M05'
    assert asyncio.run(classify(doc(request),None))=='M31'
    assert asyncio.run(classify(financial_doc(company),None))=='M39'
    charter=f'公司章程\n公司名称：{company}\n统一社会信用代码：{CODE}\n住所：虚构市甲路1号'
    household=f'居民户口簿\n户主：{person}\n户籍地址：虚构市甲路1号'
    marriage=f'结婚证\n男方姓名：{person}\n女方姓名：{spouse}\n登记日期：2025年1月1日'
    f1=file(1,'M03',[]);f1['extraction']=read_fixed_form(licence,'M03')
    f2=file(2,'M04',[item('公司名称',company),item('住所','虚构市甲路1号')],charter)
    f3=file(3,'M05',[]);f3['extraction']=read_fixed_form(identity,'M05')
    lease=f'房屋租赁合同\n合同名称：房屋租赁合同\n出租人：虚构房东\n承租人：{company}\n租赁期限：两年；年租金：24000，月租金：2000元。'
    f4=file(4,'M07',[item('承租人',company)],lease)
    f5=file(5,'M08',[item('户主',person)],household)
    f6=file(6,'M09',[item('男方姓名',person),item('女方姓名',spouse)],marriage)
    f7=file(7,'M31',[item('申请人或借款人',company),item('资料名称','借款申请书'),item('期限','12个月'),item('用途','经营周转'),item('担保方式','保证')],request)
    pay=doc(f'{company}2025年10月份工资表\n企业名称：{company}\n统计期间：2025年10月\n{payhead}\n甲员工 | 100\n乙员工 | 200',method='native_pdf')
    for expected,text in [('M04',charter),('M07',lease),('M08',household),('M09',marriage),('M36',pay.blocks[0].text)]:
        class OfflineClassifier:
            async def model(self,*args,**kwargs):return {'type_id':expected}
        assert asyncio.run(classify(doc(text),OfflineClassifier()))==expected
    f8=file(8,'M36',[]);f8['extraction']=payroll_table(pay)
    f9=file(9,'M39',[]);f9['extraction']=financial_tables(financial_doc(company))
    f10=file(10,'M35',[item('企业名称',company),item('主营业务',product)])
    t=task(company,[f1,f2,f3,f4,f5,f6,f7,f8,f9,f10]);apply_subject_checks(t);refresh_report_fields(t)
    assert f1['subject_check']['status']=='borrower'
    assert [f['subject_check']['status'] for f in (f3,f5,f6)]==['related']*3
    assert f8['subject_check']['status']=='borrower'
    assert t['fields']['实际控制人']['value']==person
    assert t['fields']['员工人数']['value']=='2'
    assert t['fields']['期限_借款人申请']['value']=='12个月'
    assert [t['fields'][k]['value'] for k in ('资产负债率','流动比率','速动比率')]==['50.00%','2.00','1.60']
    assert product in t['fields']['主要产品']['value']
    assert not any(word in t['fields']['经营模式']['value'] for word in ('工程造价咨询','招标代理服务','工程监理'))
    lease_fields={x['field']:x['value'] for x in f4['extraction']['fields']}
    assert lease_fields['租赁期限']=='两年' and lease_fields['年租金']=='24000' and lease_fields['月租金']=='2000元'


@pytest.mark.parametrize('text,field,expected',[
 ('租赁期限：三年；年租金：贰万元整。','年租金','贰万元整'),
 ('租用期限:12个月；月租金:3500','月租金','3500'),
 ('租赁期限：一年；每月 800元','月租金','800元'),
])
def test_lease_variants(text,field,expected):
    company='虚构服务有限公司';f=file(1,'M07',[item('承租人',company)],f'{company}\n{text}')
    result=supplement(f);assert next(x['value'] for x in result['fields'] if x['field']==field)==expected


@pytest.mark.parametrize('text,name',[
 ('实控人：阿依古丽·虚构，','阿依古丽·虚构'),
 ('实际控制人:张虚构及其配偶:李虚构。','张虚构'),
 ('实际控制人 李虚构；','李虚构'),
])
def test_controller_name_variants(text,name):
    company='虚构服务有限公司';f=file(1,'M31',[item('申请人或借款人',company)],f'{company}\n{text}')
    assert next(x['value'] for x in supplement(f)['fields'] if x['field']=='实际控制人')==name


def test_controller_missing_name_is_not_label_fragment():
    company='虚构服务有限公司';f=file(1,'M31',[item('申请人或借款人',company)],f'{company}\n实际控制人及其配偶，提供担保。')
    assert not any(x['field']=='实际控制人' for x in supplement(f)['fields'])


def test_form_placeholders_not_misclassified_as_id():
    text='系统录入表\n证件类型：居民身份证\n'+('请输入 请选择 '*6)+'\n编号：'+ID1
    class Classifier:
        async def model(self,*args,**kwargs):return {'type_id':'M31'}
    assert asyncio.run(classify(doc(text),Classifier()))=='M31'
