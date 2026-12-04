import base64
import hashlib
import json
import os
from pathlib import Path

import pytest

from deployment.shared_test import config_text, matches, prepare
from deployment.verify_delivery import digest, verify
from deployment.configure_test import configure, configure_dify
from ddservice.config import load


def test_shared_entry_needs_no_browser_login_and_never_replaces(tmp_path):
    prefix = tmp_path / 'entry'
    result = prepare(prefix, 'http://10.19.189.35:8794', 8793, 's' * 32)
    assert result['browser_login'] is False
    assert not (prefix / 'test-access.txt').exists()
    assert not (prefix / 'users').exists()
    config = (prefix / 'nginx.conf').read_text()
    assert 'auth_basic' not in config
    assert 'proxy_set_header Authorization "Bearer ' in config
    for name in ('nginx.conf', 'entry.json'):
        assert (prefix / name).stat().st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        prepare(prefix, 'http://10.19.189.35:8794', 8793, 's' * 32)


@pytest.mark.parametrize('origin', ['http://10.19.189.35:8793', 'http://10.19.189.35',
    'http://user:pass@10.19.189.35:8794', 'http://10.19.189.35:8794/intranet',
    'http://10.19.189.35:8794?other', 'http://10.19.189.35:80'])
def test_invalid_entry_cannot_create_configuration(tmp_path, origin):
    with pytest.raises(ValueError):
        prepare(tmp_path / 'entry', origin, 8793, 's' * 32)
    assert not (tmp_path / 'entry').exists()


@pytest.mark.parametrize('field,value', [('uid', -1), ('cwd', '/other'), ('exe', '/other'),
    ('start', 'reused'), ('command', 'nginx: worker process'), ('pid', 99)])
def test_entry_cannot_signal_reused_or_unrelated_process(field, value):
    prefix, binary = Path('/private/entry'), Path('/usr/local/bin/nginx')
    command = [str(binary), '-p', str(prefix) + '/', '-c', str(prefix / 'nginx.conf')]
    saved = {'pid': 5, 'start': '100'}
    item = {'pid': 5, 'start': '100', 'uid': os.getuid(), 'cwd': str(prefix), 'exe': str(binary),
            'command': 'nginx: master process ' + ' '.join(command)}
    assert matches(item, saved, prefix, binary, command)
    item[field] = value
    assert not matches(item, saved, prefix, binary, command)


def test_configure_rejects_bad_origin_before_writes(tmp_path):
    with pytest.raises(ValueError):
        configure(tmp_path / 'config.env', tmp_path / 'data', 'http://host:8793', 'test-model')
    assert not (tmp_path / 'config.env').exists()
    assert not (tmp_path / 'data').exists()


def test_server_configuration_generates_separate_private_key_and_preserves_existing(tmp_path, monkeypatch):
    app = tmp_path / 'application'
    (app / 'profiles').mkdir(parents=True)
    (app / 'profiles/intranet.env.example').write_text('DD_PROFILE=intranet\nDD_EXTERNAL_ENABLED=false\n')
    monkeypatch.setattr('deployment.configure_test.ROOT', app)
    config, data = app / 'shared-test.env', tmp_path / 'persistent'
    result = configure(config, data, 'http://10.19.189.35:8794', 'fixture-model-key')
    settings = load(config)
    assert settings.service_key != settings.model_key == 'fixture-model-key'
    assert len(settings.service_key) >= 32 and not settings.external_enabled
    assert settings.data_dir == data and settings.web_dir == app / 'web'
    assert not result['data_isolation'] and settings.service_key not in json.dumps(result)
    assert config.stat().st_mode & 0o077 == 0
    before = config.read_bytes()
    with pytest.raises(ValueError, match='existing'):
        configure(config, data, 'http://10.19.189.35:8794', 'other-key')
    assert config.read_bytes() == before


def test_configure_dify_with_optional_external_key(tmp_path, monkeypatch):
    app = tmp_path / 'application'
    (app / 'profiles').mkdir(parents=True)
    (app / 'profiles/intranet.env.example').write_text('DD_PROFILE=intranet\n')
    monkeypatch.setattr('deployment.configure_test.ROOT', app)
    config = app / 'shared-test.env'
    result = configure_dify(config, tmp_path / 'data', 'http://10.19.189.35:8814',
                            'text-key', 'vision-key', 'external-key')
    settings = load(config)
    assert settings.model_transport == 'dify' and settings.vision_enabled
    assert settings.dify_api_key == 'text-key' and settings.dify_vision_api_key == 'vision-key'
    assert settings.external_enabled and settings.external_dify_api_key == 'external-key'
    assert settings.service_key not in ('text-key', 'vision-key', 'external-key')
    assert 'text-key' not in json.dumps(result)


def delivery(tmp_path):
    (tmp_path / 'wheels').mkdir()
    for name in ('requirements.txt', 'requirements-intranet.lock', 'wheels/example.whl'):
        (tmp_path / name).write_text('verified')
    runtime = {'requirements_sha256': digest(tmp_path / 'requirements.txt'),
               'lock_sha256': digest(tmp_path / 'requirements-intranet.lock'),
               'wheels': {'example.whl': digest(tmp_path / 'wheels/example.whl')}}
    (tmp_path / 'wheel-runtime.json').write_text(json.dumps(runtime))
    files = {n: digest(tmp_path / n) for n in ('requirements.txt', 'requirements-intranet.lock', 'wheels/example.whl', 'wheel-runtime.json')}
    (tmp_path / 'MANIFEST.json').write_text(json.dumps({'runtime': runtime, 'files': files}))
    return tmp_path


def test_delivery_integrity_passes(tmp_path):
    assert verify(delivery(tmp_path))['wheels']


@pytest.mark.parametrize('name', ['requirements.txt', 'requirements-intranet.lock', 'wheels/example.whl', 'wheel-runtime.json'])
def test_modified_delivery_fails_before_install(tmp_path, name):
    root = delivery(tmp_path)
    (root / name).write_text('tampered')
    with pytest.raises(ValueError, match='mismatch'):
        verify(root)


def test_extra_offline_dependency_is_rejected(tmp_path):
    root = delivery(tmp_path)
    (root / 'wheels/unverified.whl').write_text('unverified')
    with pytest.raises(ValueError, match='wheel list/hash'):
        verify(root)
