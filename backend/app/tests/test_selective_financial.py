import asyncio
import json

from ddservice.contracts import Block, ParsedDocument
from ddservice.extraction import classify, extract_material
from ddservice.template_report import mapping_for
from ddservice.validation import financial_candidates


def test_fixed_form_and_financial_titles_classify_without_model():
    class NoModel:
        async def model(self, *args, **kwargs):
            raise AssertionError('classification should not call model')
    samples = (
        ('M03','营业执照\n统一社会信用代码：91360100MA0000000X\n名称：赣州示例测试有限公司'),
        ('M05','中华人民共和国居民身份证\n姓名：李示例\n公民身份号码：110101199001010010'),
        ('M39','资产负债表\n2025年12月31日\n单位：万元\n资产总计 100\n负债合计 60'),
    )
    for expected, text in samples:
        doc = ParsedDocument('f','hash','虚构样本.txt','local',
                             blocks=[Block('p1',text,'ocr',1)],status='parsed')
        assert asyncio.run(classify(doc,NoModel())) == expected


def test_ocr_financial_fallback_sends_only_target_rows_once():
    text = ('资产负债表\n编制单位：赣州示例测试有限公司\n2025年12月31日\n'
            '单位：万元\n币种：人民币\n资产总计 100\n负债合计 60\n'
            '所有者权益合计 40\n无关明细 123')
    calls = []
    class Client:
        async def model(self, system, user, **kwargs):
            calls.append(json.loads(user))
            return {'pages':[{'block_id':'p1','meta':{
                '企业名称':{'value':'赣州示例测试有限公司','evidence':'编制单位：赣州示例测试有限公司'},
                '报表名称':{'value':'资产负债表','evidence':'资产负债表'},
                '报表期间':{'value':'2025年12月31日','evidence':'2025年12月31日'},
                '单位':{'value':'万元','evidence':'单位：万元'},
                '币种':{'value':'人民币','evidence':'币种：人民币'}},
                'rows':[{'报表项目':name,'期末数或本期数':value,
                         'evidence':f'{name} {value}'} for name,value in
                        [('资产总计','100'),('负债合计','60'),('所有者权益合计','40'),
                         ('无关明细','123')]]}]}
    doc = ParsedDocument('f','hash','财务表.pdf','local',
                         blocks=[Block('p1',text,'ocr',1)],status='parsed')
    result = asyncio.run(extract_material(doc,'M39',Client(),strategy='selective'))
    assert len(calls)==1
    assert calls[0]['targets']
    assert result['model_requests']==1
    assert result['coverage']['complete']
    assert not result['records']
    assert {r['fields']['报表项目']['value'] for r in result['model_candidate_records']} == {
        '资产总计','负债合计','所有者权益合计'}
    for template in ('template2','puhui','template3'):
        candidates, _, checks = financial_candidates(
            {'company':'赣州示例测试有限公司','files':[{'extraction':result}]},
            set(mapping_for(template)))
        assert not any(key.startswith('资产总计') for key in candidates), template
