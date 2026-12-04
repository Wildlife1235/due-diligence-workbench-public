import asyncio

from ddservice.contracts import Block, ParsedDocument
from ddservice.extraction import extract_material
from ddservice.material_routes import compose_report


def test_separate_id_blocks_route_only_confirmed_controller():
    blocks = [
        Block('p1', '居民身份证\n姓名：张虚构\n住址：甲地址\n公民身份号码：110101199001010011', 'ocr', 1),
        Block('p2', '居民身份证\n姓名：李虚构\n住址：乙地址\n公民身份号码：110101199202020022', 'ocr', 2),
    ]
    doc = ParsedDocument('f1', 'hash', '身份证.pdf', 'local', blocks=blocks)
    extracted = asyncio.run(extract_material(doc, 'M05', None, strategy='full'))
    assert len(extracted['segments']) == 2
    controller = {'field': '实际控制人', 'value': '李虚构'}
    company = {'field': '客户名称', 'value': '测试有限公司'}
    task = {'company': '测试有限公司', 'amount_wan': '100', 'template': 'puhui', 'files': [
        {'id': 'a', 'name': '申请表', 'status': 'extracted', 'extraction': {'type_id': 'M31', 'fields': [company, controller], 'records': [], 'coverage': {'complete': True}}},
        {'id': 'f1', 'name': '身份证.pdf', 'status': 'extracted', 'extraction': extracted},
    ]}
    fields, _ = compose_report(task)
    assert fields['姓名']['value'] == '李虚构'
    assert fields['身份证号']['value'] == '110101199202020022'
    assert fields['家庭地址']['value'] == '乙地址'


def test_multiple_ids_on_one_block_remain_blocked():
    text = '居民身份证\n姓名：张虚构\n公民身份号码：110101199001010011\n姓名：李虚构\n公民身份号码：110101199202020022'
    doc = ParsedDocument('f1', 'hash', '身份证.pdf', 'local', blocks=[Block('p1', text, 'ocr', 1)])
    result = asyncio.run(extract_material(doc, 'M05', None, strategy='full'))
    assert result['multiple_identities'] and not result['fields']


def test_unreadable_person_does_not_make_partial_file_complete():
    doc = ParsedDocument('f1', 'hash', '身份证.pdf', 'local', blocks=[
        Block('p1', '居民身份证\n姓名：李虚构\n公民身份号码：110101199202020022', 'ocr', 1),
        Block('p2', '公民身份号码\n110101199001010011', 'ocr', 2),
    ])
    result = asyncio.run(extract_material(doc, 'M05', None, strategy='full'))
    assert len(result['segments']) == 1
    assert result['unclassified_blocks'] == ['p2']
    assert result['coverage']['complete'] is False


def test_mixed_file_keeps_one_receipt_and_routes_by_subtype(monkeypatch):
    import ddservice.extraction as module
    from ddservice.diligence_rules import assess_case
    blocks = [
        Block('p1', '居民身份证\n姓名：李虚构\n住址：乙地址\n公民身份号码：110101199202020022', 'ocr', 1),
        Block('p2', '常住人口登记\n成员姓名：李虚构', 'ocr', 2),
        Block('p3', '结婚证\n男方姓名：李虚构\n女方姓名：张虚构', 'ocr', 3),
    ]
    doc = ParsedDocument('f1', 'hash', '合装.pdf', 'local', blocks=blocks)
    assert asyncio.run(module.classify(doc, None)) == 'MIX_PERSONAL'
    original = module.extract_material
    async def reader(part, kind, clients, **kwargs):
        if kind == 'M05':
            return await original(part, kind, clients, strategy='selective')
        names = [('成员姓名', '李虚构')] if kind == 'M08' else [('男方姓名', '李虚构'), ('女方姓名', '张虚构')]
        fields = [module._source_field(part, part.blocks[0], key, value, key+'：'+value) for key, value in names]
        return {'type_id':kind, 'name':kind, 'fields':fields, 'records':[], 'segments':[],
                'warnings':[], 'coverage':{'complete':True}, 'status':'extracted'}
    monkeypatch.setattr(module, 'extract_material', reader)
    result = asyncio.run(original(doc, 'MIX_PERSONAL', None))
    controller = {'field':'实际控制人', 'value':'李虚构'}
    company = {'field':'客户名称', 'value':'测试有限公司'}
    task = {'company':'测试有限公司', 'amount_wan':'100', 'template':'puhui', 'files':[
        {'id':'a', 'name':'申请表', 'status':'extracted', 'extraction':{'type_id':'M31', 'fields':[company,controller], 'records':[], 'coverage':{'complete':True}}},
        {'id':'f1', 'name':'合装.pdf', 'status':'extracted', 'extraction':result},
    ]}
    fields, _ = compose_report(task)
    assert fields['身份证号']['value'] == '110101199202020022'
    assert fields['婚况']['value'] == '已婚'
    assert len(task['mapping_receipt']['files']) == 2
    statuses = {r['id']:r['status'] for r in assess_case(task)['requirements']}
    assert statuses['controller_identity'] == statuses['family'] == 'complete'
