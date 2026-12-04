import json
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient
from ddservice.api import create_app
from ddservice.config import Settings
from ddservice.material_state import attach_field_review_alerts
from ddservice.validation import generation_blockers
from test_workflow import await_task, model_transport


def alerts(task, field):
    attach_field_review_alerts(task, {field: task['field']})
    return [a['message'] for a in task['field'].get('review_alerts', []) if a['level'] == 'warn']


def sample(warnings=(), kind='M03', conflicts=(), name='材料.pdf', field='目标'):
    return {'files': [{'id': '1', 'name': name, 'extraction': {'type_id': kind,
        'warnings': list(warnings), 'conflicts': [{'field': x} for x in conflicts]}}],
        'field': {'source': 'material', 'value': '原值', 'evidence': [{'file_id': '1', 'field': field}]}}


@pytest.mark.parametrize('warning', [
    '当前文本为员工描述性段落，未包含企业名称等目标信息',
    '材料内容为各支行不同期限的利率数值列表，缺乏明确表头，无法构成有效的目标记录',
    '期限为月数，按原文提取。', '目标不符合报表完整结构要求，无法提取有效记录',
])
def test_noisy_logs_filtered(warning):
    assert not alerts(sample([warning]), '目标')


def test_marriage_and_mixed_licenses_exempt_only_when_appropriate():
    assert not alerts(sample(kind='M09', conflicts=['持证人'], field='持证人'), '持证人')
    for field in ('证照名称', '证照编号'):
        assert not alerts(sample([f'共有字段出现冲突：{field}'], 'M50', [field], '营业执照及食品许可.pdf', field), field)
        assert alerts(sample(kind='M50', conflicts=[field], name='单份证照.pdf', field=field), field)


@pytest.mark.parametrize('warning', ['目标OCR文本中股东表格数据错乱', '目标增值税表中所有金额均为0.00', '目标资产证明存在识别乱码'])
def test_real_material_risks_remain(warning):
    assert warning in alerts(sample([warning]), '目标')


def test_bank_and_financial_risks_remain():
    t=sample(kind='M11', field='流水')
    t['files'][0]['business_checks']={'warnings':['余额变动与收支列不符','缺少明确收支金额']}
    assert len(alerts(t,'主要结算情况')) == 2
    t=sample(field='资产总计')
    t['financial_checks']=[{'status':'conflict','period':'本期','difference_wan':10}]
    assert any('平衡校验不通过' in x for x in alerts(t,'资产总计（本期）'))


def test_ack_endpoint_persists_and_fingerprint_expires(tmp_path, monkeypatch):
    import ddservice.workflow as workflow
    s=Settings(data_dir=tmp_path, model_base_url='http://model/v1', model_key='test')
    with TestClient(create_app(s, model_transport())) as c:
        c.get('/local')
        response=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'}, files={'files':('营业执照.txt','名称：测试公司\n注册资本：100万元'.encode())})
        tid=response.json()['id']; await_task(c,tid)
        path=tmp_path/'tasks'/tid/'task.json'
        t=json.loads(path.read_text()); t['status']='generated'
        t['fields']['股权比例']={'value':'50%','source':'material','evidence':[{'file_id':'0','field':'股权比例'}]}
        t['files'][0]['extraction']['warnings']=['股权比例OCR表格错乱']
        path.write_text(json.dumps(t,ensure_ascii=False))
        monkeypatch.setattr(workflow,'refresh_report_fields',lambda task: None)
        original=deepcopy(t['fields']['股权比例']); blockers=generation_blockers(t)
        body={'revision':t['revision'],'review_revision':t.get('review_revision',0),'fields':{},'ack_alerts':['股权比例']}
        for invalid in ('股权比例', ['不存在'], [1], None):
            assert c.post(f'/api/v2/tasks/{tid}/review-fields',json={**body,'ack_alerts':invalid}).status_code == 422
        result=c.post(f'/api/v2/tasks/{tid}/review-fields',json=body)
        assert result.status_code==200, result.text
        data=result.json(); assert data['review_revision']==body['review_revision']+1
        assert data['status']=='generated' and data['generation_blockers']==blockers
        field=data['fields']['股权比例']
        assert all(field[k]==original[k] for k in ('value','source','evidence'))
        assert not any(a['level']=='warn' for a in field.get('review_alerts',[]))
        stored=json.loads(path.read_text()); assert stored['acknowledged_alerts']['股权比例']['value']=='50%'
        assert c.post(f'/api/v2/tasks/{tid}/review-fields',json=body).status_code==409
        stored['fields']['股权比例']['value']='60%'
        attach_field_review_alerts(stored,stored['fields'])
        assert any(a['level']=='warn' for a in stored['fields']['股权比例']['review_alerts'])


def test_mixed_license_ignores_missing_notes_only_when_directly_supported():
    t=sample(['未找到明确的持证主体名称原文', '未找到明确的发证机关原文'], 'M50', name='营业执照和许可证.pdf', field='持证主体')
    t['field']['evidence'][0].update(value='甲公司', evidence='经营者名称：甲公司')
    # Only the supported subject is suppressed; unresolved issuer remains.
    t['field']['evidence'].append({'file_id':'1','field':'发证机关'})
    assert alerts(t, '证照信息') == ['未找到明确的发证机关原文']


def test_mixed_license_notes_report_only_unresolved_parts():
    t=sample(['未找到明确的有效起始日和有效截止日原文','未找到明确的许可条件和证照状态原文'], 'M50', field='有效截止日')
    t['field']['evidence']=[{'file_id':'1','field':k,'value':'有值','evidence':'原文'} for k in ('有效截止日','许可条件')]
    result=alerts(t,'证照信息')
    assert result == ['已识别有效截止日，部分文本未识别有效起始日，请核对证照有效期。','已识别许可条件，部分文本未识别证照状态，请核对原件。']
