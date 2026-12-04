import asyncio
import shutil
from pathlib import Path

import pytest
from docx import Document
from PIL import Image
from fastapi.testclient import TestClient

from ddservice.clients import Clients
from ddservice.config import Settings
from ddservice.parsers import Parser, command
from ddservice.api import create_app
from ddservice.workflow import Workflow


def test_csv_and_webp_parsing(tmp_path):
    csv_file = tmp_path / '流水.csv'
    csv_file.write_text('日期,金额\n2026-09-30,100.00\n', encoding='utf-8-sig')
    webp_file = tmp_path / '执照.webp'
    Image.new('RGB', (10, 10), 'white').save(webp_file)

    async def run():
        settings = Settings(data_dir=tmp_path / 'data')
        clients = Clients(settings)
        parser = Parser(settings, clients)
        async def fake_ocr(path):
            assert path.suffix == '.png'
            return '营业执照统一社会信用代码123456789', 'test_ocr'
        parser.image = fake_ocr
        try:
            csv_doc = await parser.parse(csv_file)
            image_doc = await parser.parse(webp_file)
            assert csv_doc.status == 'parsed'
            assert csv_doc.blocks[1].locator == 'row:2'
            assert '100.00' in csv_doc.blocks[1].text
            assert image_doc.status == 'parsed'
            assert image_doc.blocks[0].method == 'test_ocr'
        finally:
            await clients.close()
    asyncio.run(run())


def test_upload_above_old_twenty_megabyte_ceiling(tmp_path, monkeypatch):
    async def no_processing(self, task_id, initial_ids=None, force_ids=None, external_retry=False):
        return None
    monkeypatch.setattr(Workflow, 'process', no_processing)
    settings = Settings(data_dir=tmp_path / 'data', min_free_bytes=0)
    assert settings.max_bytes == 0 and settings.max_pages == 0
    with TestClient(create_app(settings)) as client:
        client.get('/local')
        content = b'a' * (21 * 1024 * 1024)
        result = client.post('/api/v2/tasks', data={'company': 'Test company', 'amount_wan': '100'},
                             files={'files': ('large.txt', content)})
        assert result.status_code == 202


@pytest.mark.skipif(not shutil.which('soffice'), reason='LibreOffice unavailable')
def test_legacy_doc_and_pptx_parsing(tmp_path):
    source = tmp_path / 'sample.docx'
    word = Document()
    word.add_paragraph('企业财务资料及经营情况')
    word.save(source)
    # DOC conversion is tested through a real legacy Word file.
    pptx = Path('/Users/a1-6/Projects/dify-bank/需求任务/2026-08-06_R202608060040_一键尽调报告生成智能体优化需求（基于R20260116-0239需求进行优化）/outputs/2026-08-19_尽调宣传视频/build/ppt-v3-work/template-starter.pptx')
    if not pptx.exists():
        pytest.skip('Local PPTX sample unavailable')

    async def run():
        await command('soffice', f'-env:UserInstallation={(tmp_path / "create-profile").as_uri()}',
                      '--headless', '--convert-to', 'doc', '--outdir', str(tmp_path), str(source), timeout=120)
        legacy = tmp_path / 'sample.doc'
        assert legacy.exists()
        settings = Settings(data_dir=tmp_path / 'data')
        clients = Clients(settings)
        parser = Parser(settings, clients)
        try:
            doc_result = await parser.parse(legacy)
            ppt_result = await parser.parse(pptx, engine='native')
            assert any('企业财务资料' in block.text for block in doc_result.blocks)
            assert ppt_result.expected_pages and ppt_result.expected_pages > 0
        finally:
            await clients.close()
    asyncio.run(run())
