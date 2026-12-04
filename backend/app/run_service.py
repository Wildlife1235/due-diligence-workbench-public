"""Intranet entry. Runtime secrets stay in the protected server-side configuration."""
import argparse
import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import sys
import threading
from urllib.parse import urlsplit

from ddservice.config import load, read_env


def preflight(config: Path):
    if config.stat().st_mode & 0o077:
        raise ValueError('Runtime configuration must be readable only by its owner (mode 600)')
    values = read_env(config)
    settings = load(config)
    root = Path(__file__).resolve().parent
    if settings.profile != 'intranet':
        raise ValueError('DD_PROFILE must be intranet')
    if not (3, 10) <= sys.version_info[:2] <= (3, 12):
        raise ValueError('Verified runtime requires Python 3.10–3.12')
    secrets = [('DD_SERVICE_KEY', settings.service_key), ('DD_REPORT_BASE_URL', settings.report_base_url)]
    if settings.model_transport == 'dify':
        secrets.append(('DD_DIFY_API_KEY', settings.dify_api_key))
        if settings.vision_enabled:
            secrets.append(('DD_DIFY_VISION_API_KEY', settings.dify_vision_api_key))
        if urlsplit(settings.dify_workflow_url).hostname != '10.20.183.8':
            raise ValueError('DD_DIFY_WORKFLOW_URL differs from the recorded intranet baseline')
    else:
        secrets.append(('DD_MODEL_API_KEY', settings.model_key))
        if urlsplit(settings.model_base_url).hostname != '10.19.189.35':
            raise ValueError('DD_MODEL_BASE_URL differs from the recorded intranet baseline')
    if settings.external_enabled and settings.external_provider == 'dify_workflow':
        secrets.append(('DD_EXTERNAL_DIFY_API_KEY', settings.external_dify_api_key))
        if urlsplit(settings.external_dify_url).hostname != '10.20.183.8':
            raise ValueError('DD_EXTERNAL_DIFY_URL differs from the recorded intranet baseline')
    for name, value in secrets:
        if not value.strip() or any(marker in value.upper() for marker in ('REPLACE_', 'CHANGE_ME', '<RAW', 'YOUR_')):
            raise ValueError(name + ' must be configured on the server')
        if name not in ('DD_SERVICE_KEY', 'DD_REPORT_BASE_URL') and value == settings.service_key:
            raise ValueError('Service and upstream credentials must be separate')
    for name, value, hosts in [
        ('DD_OCR_URL', settings.ocr_url, {'10.19.189.35'}),
        ('DD_MINERU_URL', settings.mineru_url, {'10.20.183.10'}),
    ]:
        if urlsplit(value).hostname not in hosts:
            raise ValueError(name + ' differs from the recorded intranet baseline; verify platform configuration first')
    if settings.intranet_local_ocr or (settings.rapid_table_enabled and settings.rapid_table_model_path):
        model = Path(settings.rapid_table_model_path)
        if not model.is_file() or model.stat().st_size == 0:
            raise ValueError('DD_RAPID_TABLE_MODEL_PATH must name a nonempty local model')
    if not values.get('DD_DATA_DIR') and not os.environ.get('DD_DATA_DIR'):
        raise ValueError('DD_DATA_DIR must be explicit')
    data = settings.data_dir.resolve()
    if data == root or root in data.parents:
        raise ValueError('DD_DATA_DIR must be outside the code and virtual environment')
    if not settings.web_dir or data == settings.web_dir or settings.web_dir in data.parents:
        raise ValueError('Separate DD_WEB_DIR and DD_DATA_DIR are required')
    if not data.is_dir() or not os.access(data, os.W_OK):
        raise ValueError('Approved persistent data directory must exist and be writable')
    if shutil.disk_usage(data).free < settings.min_free_bytes:
        raise ValueError('Insufficient free space in the persistent data directory')
    from ddservice.web import mount_web
    from fastapi import FastAPI
    mount_web(FastAPI(), settings.web_dir)
    # Full format parity requires the existing Office conversion path for DOC/WPS/PPT.
    if not shutil.which(settings.soffice):
        raise ValueError('LibreOffice (DD_SOFFICE) is required for legacy Office formats')
    from ddservice.review_preview import template_preview
    for code in ('puhui', 'template2', 'template3'):
        template_preview(code)
    import pypdfium2  # noqa: F401 -- verifies the actual Linux renderer can load
    import fitz, pdfplumber, rapidocr_onnxruntime, rapid_table  # noqa: F401
    flag = []
    worker = threading.Thread(target=lambda: flag.append(True))
    worker.start(); worker.join(timeout=5)
    if flag != [True]:
        raise ValueError('Thread preflight failed')
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        if pool.submit(lambda: True).result(timeout=5) is not True:
            raise ValueError('ThreadPoolExecutor preflight failed')
    print(json.dumps({'preflight': 'passed', 'profile': settings.profile, 'python': sys.version.split()[0],
                      'data_dir': str(data), 'web_dir': str(settings.web_dir),
                      'model_id': settings.model_id, 'model_transport': settings.model_transport,
                      'vision_enabled': settings.vision_enabled, 'external_enabled': settings.external_enabled,
                      'threads': 'passed',
                      'business_acceptance': 'pending_authenticated_file_and_report_test'}, ensure_ascii=False))
    return settings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    if args.host not in {'127.0.0.1', '::1'}:
        parser.error('Backend binds to loopback; expose it through the approved authenticated gateway')
    if not 1024 <= args.port <= 65535:
        parser.error('Port must be 1024..65535')
    try:
        settings = preflight(args.config.resolve(strict=True))
    except (ValueError, OSError) as exc:
        raise SystemExit('Preflight rejected: ' + str(exc)) from None
    if not args.check:
        import uvicorn
        from ddservice.api import create_app
        # One process owns the persisted task queue; multiple workers are unsupported.
        uvicorn.run(create_app(settings), host=args.host, port=args.port, workers=1, access_log=False)


if __name__ == '__main__':
    main()
