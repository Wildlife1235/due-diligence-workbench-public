"""Create one shared test configuration; never read workstation credentials."""
import argparse
import getpass
import os
from pathlib import Path
import secrets
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ddservice.config import load
from deployment.shared_test import protected_write, config_text


def _configure(config, data, origin, keys, transport):
    if config.exists() or config.is_symlink():
        raise ValueError('Refuse to replace an existing runtime configuration')
    for name, value in keys.items():
        if not value.strip() or any(c in value for c in ('\n', '\r', ';', '`', '$(', '"', "'")):
            raise ValueError(name + ' must be a single supported configuration value')
    data = data.resolve()
    if data == ROOT or ROOT in data.parents or data in ROOT.parents:
        raise ValueError('Persistent data must be separate from the application directory')
    if data.exists() and (not data.is_dir() or any(data.iterdir())):
        raise ValueError('First test setup requires a new empty persistent directory')
    key = secrets.token_urlsafe(32)
    # Validate public origin/port before creating anything.
    config_text(ROOT / '.shared-test', origin, 8813 if transport == 'dify' else 8793, key)
    text = (ROOT / 'profiles/intranet.env.example').read_text()
    text += '\n' + '\n'.join([
        'DD_SERVICE_KEY=' + key, 'DD_MODEL_TRANSPORT=' + transport,
        'DD_REPORT_BASE_URL=' + origin, 'DD_DATA_DIR=' + str(data),
        'DD_WEB_DIR=' + str(ROOT / 'web'), 'DD_SOFFICE=/usr/local/bin/soffice',
    ] + [name + '=' + value for name, value in keys.items()]) + '\n'
    if transport == 'dify':
        text += '\n'.join(['DD_DIFY_WORKFLOW_URL=http://10.20.183.8/v1/workflows/run',
                            'DD_VISION_ENABLED=true',
                            'DD_RAPID_TABLE_MODEL_PATH=' + str(ROOT / 'models/slanet-plus.onnx'),
                            'DD_EXTERNAL_ENABLED=' + ('true' if 'DD_EXTERNAL_DIFY_API_KEY' in keys else 'false'),
                            'DD_EXTERNAL_PROVIDER=dify_workflow',
                            'DD_EXTERNAL_DIFY_URL=http://10.20.183.8/v1/workflows/run']) + '\n'
    else:
        text += 'DD_EXTERNAL_ENABLED=false\n'
    data.mkdir(parents=False, exist_ok=True, mode=0o700)
    protected_write(config, text)
    settings = load(config)
    if settings.service_key in keys.values() or settings.service_key != key:
        raise ValueError('Runtime environment overrides the generated service credentials')
    return {'config': str(config), 'data_dir': str(data), 'origin': settings.report_base_url,
            'credentials': 'server_only', 'data_isolation': False}


def configure(config, data, origin, model_key):
    return _configure(config, data, origin, {'DD_MODEL_API_KEY': model_key}, 'openai')


def configure_dify(config, data, origin, dify_api_key, dify_vision_api_key, external_dify_api_key='', *, disable_external=False):
    keys = {'DD_DIFY_API_KEY': dify_api_key, 'DD_DIFY_VISION_API_KEY': dify_vision_api_key}
    if not disable_external:
        keys['DD_EXTERNAL_DIFY_API_KEY'] = external_dify_api_key
    return _configure(config, data, origin, keys, 'dify')


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument('--config', type=Path, default=ROOT / 'shared-test.env')
    cli.add_argument('--data-dir', type=Path, default=Path('/app/agentmate/data/R202608060040_due_diligence_shared_test'))
    cli.add_argument('--origin', default='http://10.19.189.35:8794')
    cli.add_argument('--transport', choices=('dify', 'openai'), default='dify')
    cli.add_argument('--disable-external', action='store_true')
    args = cli.parse_args()
    # getpass only; no secret in argv, shell history or output.
    if args.transport == 'dify':
        text_key = getpass.getpass('请输入文本工作流 Key（不回显）：')
        vision_key = getpass.getpass('请输入视觉工作流 Key（不回显）：')
        external_key = '' if args.disable_external else getpass.getpass('请输入外数工作流 Key（不回显）：')
        result = configure_dify(args.config, args.data_dir, args.origin, text_key, vision_key, external_key,
                                disable_external=args.disable_external)
    else:
        result = configure(args.config, args.data_dir, args.origin, getpass.getpass('请输入内网模型 API Key（不回显）：'))
    import json
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    try:
        print('phase=configure-shared-test', flush=True)
        main()
    except Exception as exc:
        import json, traceback
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        print(json.dumps({'phase': 'configure-shared-test', 'line': frame.lineno, 'command': frame.line,
                          'exit_status': 1, 'error_type': type(exc).__name__,
                          'reason': str(exc) if isinstance(exc, ValueError) else 'Check config/data parent permissions',
                          'services': 'unchanged'}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)

