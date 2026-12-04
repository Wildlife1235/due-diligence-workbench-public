"""Offline delivery boundaries: browser assets, authentication, persistence and upstreams."""
import json
import os
import time

from fastapi.testclient import TestClient
from docx import Document
from docx.oxml.ns import qn
from io import BytesIO
import httpx
import pytest

from ddservice.api import create_app
from ddservice.config import Settings, load
from run_service import preflight


@pytest.fixture
def web_settings(tmp_path):
    web = tmp_path / 'web'
    web.mkdir()
    for name in ('assets', 'report-samples'):
        (web / name).mkdir()
    for name in ('home.html', 'workbench.html', 'favicon.svg'):
        (web / name).write_text('offline-' + name)
    (web / 'assets' / 'bundle.js').write_text('offline-bundle')
    (tmp_path / 'private.env').write_text('do-not-serve-this-secret')
    return Settings(profile='intranet', service_key='test-service-secret', model_key='test-model-secret',
                    model_base_url='http://10.19.189.35:4000/v1', model_id='qwen3-27b',
                    report_base_url='http://10.19.189.35:8794',
                    data_dir=tmp_path / 'persistent', web_dir=web, min_free_bytes=0)


def test_offline_entry_assets_and_private_boundaries(web_settings):
    with TestClient(create_app(web_settings)) as client:
        assert client.get('/', follow_redirects=False).headers['location'] == '/home.html'
        assert client.get('/hero.html', follow_redirects=False).status_code == 308
        for path in ('/home.html', '/workbench', '/workbench.html'):
            result = client.get(path)
            assert result.status_code == 200
            assert result.headers['cache-control'] == 'no-store'
            assert "connect-src 'self'" in result.headers['content-security-policy']
        assert client.get('/assets/bundle.js').text == 'offline-bundle'
        for path in ('/private.env', '/assets/%2e%2e/private.env', '/tasks', '/unknown', '/api/v2/unknown'):
            result = client.get(path)
            assert result.status_code == 404
            assert 'do-not-serve-this-secret' not in result.text


def test_modern_workbench_assets_and_private_boundaries(web_settings, tmp_path):
    web = web_settings.web_dir
    (web / 'js').mkdir()
    for name in ('index.html', 'app.js', 'styles.css', 'js/api.js', 'js/template-renderer.js'):
        (web / name).write_text('modern-' + name)
    (web / '.env').write_text('private-secret')
    (web / 'js' / 'escape').symlink_to(tmp_path / 'private.env')
    with TestClient(create_app(web_settings)) as client:
        for path in ('/', '/home.html', '/workbench', '/workbench/', '/workbench.html'):
            result = client.get(path)
            assert result.status_code == 200 and result.text == 'modern-index.html'
            assert result.headers['cache-control'] == 'no-store'
            assert "connect-src 'self'" in result.headers['content-security-policy']
        assert client.get('/js/api.js').text == 'modern-js/api.js'
        assert client.get('/app.js').headers['cache-control'] == 'no-store'
        for path in ('/.env', '/MANIFEST.json', '/js/escape', '/js/%2e%2e/.env'):
            result = client.get(path)
            assert result.status_code == 404
            assert 'private-secret' not in result.text


def test_intranet_session_cannot_bootstrap_local_cookie(web_settings):
    with TestClient(create_app(web_settings)) as client:
        assert client.get('/local').status_code == 404
        assert client.get('/api/v2/session').status_code == 401
        assert client.get('/api/v2/tasks').status_code == 401
        headers = {'Authorization': 'Bearer ' + web_settings.service_key}
        response = client.get('/api/v2/session', headers=headers)
        assert response.json() == {'ok': True, 'profile': 'intranet'}
        assert web_settings.service_key not in response.text
        assert 'dd_trial' not in response.cookies
        assert response.cookies.get('dd_browser')
        assert client.get('/api/v2/tasks', headers=headers).status_code == 200
        assert client.get('/api/v2/runtime').status_code == 401
        assert client.get('/api/v2/runtime', headers=headers).json() == {
            'pid': os.getpid(), 'busy': False, 'active': {'parse_jobs': 0, 'tasks': 0, 'uploads': 0, 'reports': 0}}
        assert client.get('/api/v2/session', headers={**headers, 'Origin': 'http://other.test'}).status_code == 403


def test_intranet_upload_does_not_automatically_query_paid_dify(web_settings, monkeypatch):
    from dataclasses import replace
    from ddservice.external_data import ExternalData
    calls = []

    async def external_query(self, task, **kwargs):
        calls.append(kwargs)
        return {'results': []}

    monkeypatch.setattr(ExternalData, 'query', external_query)
    settings = replace(web_settings, external_enabled=True, external_provider='dify_workflow',
                       external_dify_url='http://10.20.183.8/v1/workflows/run')

    def model(request):
        body = {'type_id': 'M03'} if 'schema' not in json.loads(request.content)['messages'][-1]['content'] else {
            'meta': {'申请人名称': {'value': '测试公司', 'evidence': '名称：测试公司', 'block_id': 'text'}}, 'records': []}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(body, ensure_ascii=False)}}]})

    with TestClient(create_app(settings, httpx.MockTransport(model))) as client:
        headers = {'Authorization': 'Bearer ' + settings.service_key}
        response = client.post('/api/v2/tasks', headers=headers,
            data={'company': '测试公司', 'amount_wan': '100', 'type_id': 'auto'},
            files={'files': ('营业执照.txt', '名称：测试公司'.encode())})
        assert response.status_code == 202
        url = '/api/v2/tasks/' + response.json()['id']
        for _ in range(200):
            task = client.get(url, headers=headers).json()
            if task['status'] not in {'queued', 'processing'}:
                break
            time.sleep(.01)
        assert task['status'] == 'review'
        assert calls == []
        assert client.post(url + '/external-query', headers=headers, json={'revision': task['revision']}).status_code == 202
        for _ in range(200):
            if calls:
                break
            time.sleep(.01)
        assert len(calls) == 1 and calls[0]['retry'] is True


def test_authenticated_upload_uses_intranet_model_contract(web_settings):
    seen = []
    def model(request):
        seen.append(str(request.url))
        assert request.headers['authorization'] == 'Bearer test-model-secret'
        payload = json.loads(request.content)
        assert payload['model'] == 'qwen3-27b'
        body = {'type_id': 'M03'} if 'schema' not in payload['messages'][-1]['content'] else {
            'meta': {'申请人名称': {'value': '迁移验证公司', 'evidence': '名称：迁移验证公司', 'block_id': 'text'}}, 'records': []}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(body, ensure_ascii=False)}}]})
    with TestClient(create_app(web_settings, httpx.MockTransport(model))) as client:
        headers = {'Authorization': 'Bearer ' + web_settings.service_key}
        result = client.post('/api/v2/tasks', headers=headers,
                             data={'company': '迁移验证公司', 'amount_wan': '100', 'type_id': 'auto'},
                             files={'files': ('营业执照.txt', '名称：迁移验证公司\n注册资本：100万元'.encode())})
        assert result.status_code == 202
        task_id = result.json()['id']
        for _ in range(200):
            task = client.get('/api/v2/tasks/' + task_id, headers=headers).json()
            if task['status'] not in {'queued', 'processing'}:
                break
            time.sleep(.01)
        assert task['status'] == 'review', task.get('message')
        assert seen and all(url.startswith(web_settings.model_base_url) for url in seen)
        assert (web_settings.data_dir / 'tasks' / task_id / 'task.json').is_file()
        assert not (web_settings.web_dir / 'tasks').exists()
        assert task['credit_assessment']['status'] == 'insufficient'
        calls_before_review = len(seen)
        url = '/api/v2/tasks/' + task_id
        changes = {'revision': task['revision'], 'review_revision': task.get('review_revision', 0),
                   'fields': {'资产总计（本期）': '100', '负债合计（本期）': '120'}}
        assert client.post(url + '/review-fields', json=changes).status_code == 401
        saved = client.post(url + '/review-fields', json=changes, headers=headers)
        assert saved.status_code == 200, saved.text
        current = saved.json()
        assert current['fields']['资产负债率']['value'] == '120.00%'
        assert current['credit_assessment']['status'] == 'risk_review'
        confirmation = {'revision': task['revision'], 'review_revision': changes['review_revision'],
                        'fields': {}, 'reviewed': True, 'allow_incomplete': True}
        assert client.post(url + '/confirm', json=confirmation, headers=headers).status_code == 409
        confirmation['review_revision'] = current['review_revision']
        report = client.post(url + '/confirm', json=confirmation, headers=headers)
        assert report.status_code == 200, report.text
        download = client.get(report.json()['url'], headers=headers)
        assert download.status_code == 200
        text = ''.join(n.text or '' for n in Document(BytesIO(download.content)).element.iter(qn('w:t')))
        assert current['credit_assessment']['title'] in text
        assert '负债合计120万元' in text
        assert len(seen) == calls_before_review


def test_local_cookie_still_supports_workstation(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        assert client.get('/api/v2/session').status_code == 401
        assert client.get('/local').status_code == 200
        assert client.get('/api/v2/session').json() == {'ok': True, 'profile': 'local'}


def test_preflight_rejects_cloud_configuration(tmp_path):
    config = tmp_path / 'service.env'
    config.write_text('DD_PROFILE=intranet\nDD_SERVICE_KEY=service-test\nDD_MODEL_API_KEY=model-test\n'
                      'DD_REPORT_BASE_URL=http://10.19.189.35:8794\nDD_MODEL_BASE_URL=https://public-model.example/v1\n')
    config.chmod(0o600)
    with pytest.raises(ValueError, match='recorded intranet baseline'):
        preflight(config)


def test_dify_preflight_checks_credentials_and_model(web_settings, tmp_path, monkeypatch):
    web_settings.data_dir.mkdir()
    model = tmp_path / 'model.onnx'
    model.write_bytes(b'test-model')
    config = tmp_path / 'service.env'
    base = '\n'.join(['DD_PROFILE=intranet', 'DD_SERVICE_KEY=service-test',
        'DD_MODEL_TRANSPORT=dify', 'DD_DIFY_API_KEY=text-test', 'DD_VISION_ENABLED=true',
        'DD_DIFY_VISION_API_KEY=vision-test', 'DD_REPORT_BASE_URL=http://10.19.189.35:8814',
        'DD_DATA_DIR=' + str(web_settings.data_dir), 'DD_WEB_DIR=' + str(web_settings.web_dir),
        'DD_RAPID_TABLE_MODEL_PATH=' + str(model)]) + '\n'
    config.write_text(base)
    config.chmod(0o600)
    monkeypatch.setattr('run_service.shutil.which', lambda _: '/usr/bin/soffice')
    assert preflight(config).model_transport == 'dify'
    config.write_text(base.replace('DD_DIFY_VISION_API_KEY=vision-test', 'DD_DIFY_VISION_API_KEY=service-test'))
    with pytest.raises(ValueError, match='credentials must be separate'):
        preflight(config)
    config.write_text(base + 'DD_DIFY_WORKFLOW_URL=http://example.com/v1/workflows/run\n')
    with pytest.raises(ValueError, match='recorded intranet baseline'):
        preflight(config)
    config.write_text(base + 'DD_RAPID_TABLE_MODEL_PATH=' + str(tmp_path / 'missing.onnx') + '\n')
    with pytest.raises(ValueError, match='nonempty local model'):
        preflight(config)


def test_web_directory_loaded_from_server_config(tmp_path):
    config = tmp_path / 'service.env'
    config.write_text('DD_WEB_DIR=' + str(tmp_path / 'web') + '\n')
    assert load(config).web_dir == tmp_path / 'web'


def test_preflight_rejects_shared_readable_secrets(tmp_path):
    config = tmp_path / 'service.env'
    config.write_text('DD_PROFILE=intranet\n')
    config.chmod(0o644)
    with pytest.raises(ValueError, match='owner'):
        preflight(config)


def test_complete_intranet_preflight_runs_templates_and_threads(web_settings, tmp_path, monkeypatch):
    web_settings.data_dir.mkdir()
    config = tmp_path / 'service.env'
    config.write_text('\n'.join([
        'DD_PROFILE=intranet', 'DD_SERVICE_KEY=test-service', 'DD_MODEL_API_KEY=test-model',
        'DD_REPORT_BASE_URL=http://10.19.189.35:8794',
        'DD_DATA_DIR=' + str(web_settings.data_dir), 'DD_WEB_DIR=' + str(web_settings.web_dir),
    ]))
    config.chmod(0o600)
    # This proves configuration/template/thread checks, not Linux LibreOffice installation.
    monkeypatch.setattr('run_service.shutil.which', lambda _: '/usr/bin/soffice')
    settings = preflight(config)
    assert settings.profile == 'intranet'
    assert settings.model_id == 'qwen3-27b'
