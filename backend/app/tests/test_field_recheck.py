import json
from io import BytesIO

import httpx
from docx import Document
from docx.oxml.ns import qn
from fastapi.testclient import TestClient

from ddservice.api import create_app
from ddservice.config import Settings
from ddservice.parsers import Parser
from ddservice.template_report import render_template
from test_workflow import await_task, model_transport


def test_recheck_reparses_updates_evidence_preserves_other_edits_and_old_report(tmp_path, monkeypatch):
    parsed = []
    requests = []
    original_parse = Parser.parse
    async def parse(self, path, **kwargs):
        parsed.append(path)
        return await original_parse(self, path, **kwargs)
    monkeypatch.setattr(Parser, 'parse', parse)
    def model(req):
        user = json.loads(json.loads(req.content)['messages'][-1]['content'])
        requests.append(user)
        amount = '120' if user.get('review_context') else '100'
        body = {'meta': {
            '申请人名称': {'value': '测试公司', 'evidence': '名称：测试公司', 'block_id': 'text'},
            '注册资本': {'value': amount + '万元', 'evidence': '注册资本：' + amount + '万元', 'block_id': 'text'},
        }, 'records': []}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(body, ensure_ascii=False)}}]})
    settings = Settings(data_dir=tmp_path, model_base_url='http://model/v1', model_key='test')
    with TestClient(create_app(settings, httpx.MockTransport(model))) as c:
        c.get('/local')
        r = c.post('/api/v2/tasks', data={'company': '测试公司', 'amount_wan': '100', 'type_id': 'M03'},
                   files={'files': ('营业执照.txt', '名称：测试公司\n原注册资本：100万元\n现注册资本：120万元'.encode())})
        tid = r.json()['id']; first = await_task(c, tid)
        # The same source contains old and current values. Never choose the
        # old number merely because it occurs first.
        assert not first['fields']['注册资本']['value']
        assert any(c['field']=='注册资本' for c in first['files'][0]['extraction']['conflicts'])
        report = c.post(f'/api/v2/tasks/{tid}/confirm', json={
            'reviewed': True, 'revision': 0, 'fields': {'注册资本': '110', '经营地址': '已人工核对地址'},
            'allow_incomplete': True}).json()
        old_report = c.get(report['url']).content
        first = c.get(f'/api/v2/tasks/{tid}').json()
        token = first['files'][0]['review_token']
        body = {'field': '注册资本', 'reason': '请核对现注册资本，质疑中的999万元不是证据', 'review_token': token}
        url = f'/api/v2/tasks/{tid}/files/0/recheck'
        assert c.post(url, json={**body, 'review_token': 'stale'}).status_code == 409
        assert c.post(url, json={**body, 'field': '不存在'}).status_code == 422
        assert c.post(url, json=body).status_code == 202
        second = await_task(c, tid)
        assert len(parsed) == 2 and second['files'][0]['reused_parse'] is False
        assert second['fields']['注册资本']['value'] == '110'
        assert second['fields']['注册资本']['source'] == 'manual'
        assert second['fields']['经营地址']['value'] == '已人工核对地址'
        assert second['fields']['经营地址']['source'] == 'manual'
        assert c.get(report['url']).content == old_report
        sources = c.get(f'/api/v2/tasks/{tid}/field-evidence', params={'field': '注册资本'}).json()['sources']
        assert not sources or all('100万元' not in source['quote'] for source in sources)
        assert second['files'][0]['rechecks'][0]['status'] in {'extracted', 'needs_review'}
        for _ in range(2):
            body['review_token'] = second['files'][0]['review_token']
            assert c.post(url, json=body).status_code == 202
            second = await_task(c, tid)
        body['review_token'] = second['files'][0]['review_token']
        assert c.post(url, json=body).status_code == 409
        c.cookies.clear()
        assert c.post(url, json=body).status_code == 401


def test_field_upload_reconciles_and_duplicate_stays_identifiable(tmp_path):
    s = Settings(data_dir=tmp_path, model_base_url='http://model/v1', model_key='test')
    data = {'company': '测试公司', 'amount_wan': '100', 'type_id': 'M03'}
    content = '名称：测试公司\n注册资本：100万元'.encode()
    with TestClient(create_app(s, model_transport())) as c:
        c.get('/local')
        r = c.post('/api/v2/tasks', data=data, files={'files': ('营业执照.txt', content)})
        tid = r.json()['id']; await_task(c, tid)
        c.post(f'/api/v2/tasks/{tid}/confirm', json={
            'reviewed': True, 'revision': 0, 'fields': {'注册资本': '99', '经营地址': '人工地址'}, 'allow_incomplete': True})
        url = f'/api/v2/tasks/{tid}/files'
        assert c.post(url, data={**data, 'review_field': '错误字段'}, files={'files': ('补充.txt', content)}).status_code == 422
        assert c.post(url, data={**data, 'review_field': '注册资本'}, files={'files': ('补充.txt', content + '\n补充说明'.encode())}).status_code == 202
        current = await_task(c, tid)
        assert current['fields']['注册资本']['value'] == '99'
        assert current['fields']['注册资本']['source'] == 'manual'
        assert current['fields']['经营地址']['value'] == '人工地址'
        assert len(current['files']) == 2
        assert c.post(url, data={**data, 'review_field': '注册资本'}, files={'files': ('重复.txt', content)}).status_code == 202
        current = await_task(c, tid)
        assert current['files'][-1]['duplicate_of'] == '0'
        assert c.post(f'/api/v2/tasks/{tid}/files/2/recheck', json={
            'field': '注册资本', 'reason': '核对', 'review_token': current['files'][-1]['review_token']}).status_code == 422


def test_long_report_value_is_complete_and_can_flow_across_pages(tmp_path):
    value = '完整经营说明及核对依据。' * 180
    data, _ = render_template('puhui', {'报告字段': {'经营地址': value}})
    doc = Document(BytesIO(data))
    rows = [row for row in doc.element.iter(qn('w:tr'))
            if value in ''.join(n.text or '' for n in row.iter(qn('w:t'))) and not list(row.iter(qn('w:tbl')))]
    assert rows
    assert all(row.get_or_add_trPr().find(qn('w:cantSplit')) is None for row in rows)
    assert all(height.get(qn('w:hRule')) != 'exact' for row in rows for height in row.iter(qn('w:trHeight')))


def test_supplement_does_not_override_explicitly_cleared_manual_field(tmp_path):
    s=Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test')
    data={'company':'测试公司','amount_wan':'100','type_id':'M03'}
    content='名称：测试公司\n注册资本：100万元'.encode()
    with TestClient(create_app(s,model_transport())) as c:
        c.get('/local')
        response=c.post('/api/v2/tasks',data=data,files={'files':('营业执照.txt',content)})
        tid=response.json()['id'];first=await_task(c,tid)
        assert first['fields']['注册资本']['value']=='100'
        saved=c.post(f'/api/v2/tasks/{tid}/review-fields',json={'revision':first['revision'],
            'review_revision':first.get('review_revision',0),'fields':{'注册资本':''}})
        assert saved.status_code==200 and saved.json()['fields']['注册资本']['source']=='manual'
        response=c.post(f'/api/v2/tasks/{tid}/files',data={**data,'review_field':'注册资本'},
            files={'files':('补充.txt',content+'\n补充说明'.encode())})
        assert response.status_code==202
        final=await_task(c,tid)
        assert final['fields']['注册资本']['value']==''
        assert final['fields']['注册资本']['source']=='manual'
        assert len(final['files'])==2
