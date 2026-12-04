"""Regression: classified upload names must not leak into either Word variant."""
from io import BytesIO
import copy
import re

import pytest
from docx import Document
from docx.oxml.ns import qn

from ddservice.material_routes import compose_report
from ddservice.report_provenance import source_manifest
from ddservice.report_text import report_value, source_title
from ddservice.template_report import render_template, mapping_for
from test_material_routes import fixture, item


@pytest.mark.parametrize('template',['template2','puhui','template3'])
@pytest.mark.parametrize('with_sources',[False,True])
def test_saved_values_are_clean_in_body_and_appendix_without_losing_source_identity(template,with_sources):
    name='M06_房产证__资产证明__22e96aa9.pdf'
    second='M35_企业概况与变更__企业信息变更__4ed08444.pdf'
    values={
        '申请人名称':'合成测试公司',
        '实际控制人主要资产明细':f'【房产证 / {name}】房产地址：测试路19号；产权人：测试甲；建筑面积：239.58㎡',
        '经营模式':f'【企业概况与变更 / {second}】资料名称：企业信息；资料类型：企业登记档案查询平台；注册地址：测试大道；变更事项：企业类型变更',
        '主要结算情况':f'{name}完整性校验未通过，暂不输出全量合计。',
    }
    mapping=mapping_for(template)
    if '经营模式' not in mapping:values['主要产品及经营模式']=values.pop('经营模式')
    if '主要结算情况' not in mapping:
        values['对现金流的分析' if template=='template2' else '财务经营状况整体评价']=values.pop('主要结算情况')
    states={key:{'value':value,'source':'derived','evidence':[
        {'field':'建筑面积','value':'239.58㎡','filename':name,'file_id':'one','page':2,
         'evidence':'产权人：测试甲；建筑面积：239.58㎡'}]} for key,value in values.items()}
    sources=source_manifest([{'id':'one','name':name,'stored':'one.pdf','sha256':'a'*64},
                             {'id':'two','name':second,'stored':'two.pdf','sha256':'b'*64}])
    for source in sources:source['url']='http://testserver/source/'+source['id']
    original=copy.deepcopy(sources)
    content,checks=render_template(template,{'报告字段':values,'字段状态':states,'来源文件':sources,
        '尽调材料状态':{'requirements':[{'id':'assets','label':'资产','status':'partial','files':[name]}]}},with_sources=with_sources)
    doc=Document(BytesIO(content));text=''.join(n.text or '' for n in doc.element.iter(qn('w:t')))
    assert not re.search(r'M\d{2}_|__[0-9a-f]{8}|【房产证|【企业概况|资料名称：|资料类型：',text)
    assert all(s in text for s in ['测试大道','企业类型变更','校验未通过'])
    if '实际控制人主要资产明细' in mapping:
        assert all(s in text for s in ['测试路19号','测试甲','239.58㎡'])
    assert sources==original
    if with_sources:
        assert '来源：资产证明；第2页' in text and '企业信息变更' in text
        targets={r.target_ref for r in doc.part.rels.values() if r.reltype.endswith('/hyperlink')}
        assert {'http://testserver/source/one','http://testserver/source/two'} <= targets
        assert checks['provenance']['attachments'][0]['name']==name
    else:assert not list(doc.element.iter(qn('w:hyperlink')))


@pytest.mark.parametrize('tid,target',[('M06','实际控制人主要资产明细'),('M35','经营模式')])
def test_route_fallback_writes_facts_without_file_wrappers(tid,target):
    task=fixture(tid);file=task['files'][-1]
    file['name']=tid+'_材料__证明__abcdef12.pdf'
    fields=file['extraction']['fields']
    fields[:]=[i for i in fields if i['field'] in {'产权人','房产地址','企业名称','变更事项'}]
    fields.extend([item('资料名称','内部描述'),item('资料类型','内部类型')])
    file['extraction']['meta']={i['field']:i for i in fields}
    result,_=compose_report(task)
    text=result[target]['value']
    assert text and '【' not in text and file['name'] not in text
    assert '内部描述' not in text and '内部类型' not in text
    assert result[target]['evidence']  # Provenance is separate, not discarded.


def test_only_machine_naming_is_stripped_and_business_qualifications_survive():
    assert source_title('MIX_混合证照_营业执照_经营许可__营业执照及许可__abcdef12.pdf')=='营业执照及许可'
    assert source_title('2025年报(修订).pdf')=='2025年报(修订)'
    assert source_title('M06不动产权证号123.pdf')=='M06不动产权证号123'
    assert report_value('【经营范围】建筑工程；存在冲突，须核实。')=='【经营范围】建筑工程；存在冲突，须核实。'
