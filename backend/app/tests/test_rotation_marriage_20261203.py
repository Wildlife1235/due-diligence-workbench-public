import asyncio
from pathlib import Path

import pytest
from PIL import Image
from ddservice.config import Settings
from ddservice.contracts import Block, ParsedDocument
from ddservice.fixed_form_readers import read_fixed_form
from ddservice.parsers import Parser
from ddservice.workflow import reusable_parse


@pytest.mark.parametrize('angle', [90, 180, 270])
def test_rotation_selects_complete_id_and_preserves_complete_page(tmp_path, monkeypatch, angle):
    path = tmp_path / 'page.png'
    Image.new('RGB', (30, 20)).save(path)
    parser = Parser(Settings(), None)
    calls = []
    async def recognize(image):
        calls.append(image)
        if len(calls) == (90, 180, 270).index(angle) + 1:
            return ('姓名张三\n性别男\n公民身份号码 11010519491231002X\n住址北京市朝阳区', 'rapidocr')
        return None
    async def no_vision(): return None
    monkeypatch.setattr(parser, '_image_rapidocr', recognize)
    monkeypatch.setattr(parser, '_vision_command', no_vision)
    result = asyncio.run(parser._rotate_ocr(path, ('公民身份号码 11010519491231002X 住址北京市朝阳区', 'apple_vision')))
    assert result[1] == f'rapidocr_rot{angle}'
    assert len(calls) == 3 and all(not p.exists() for p in calls)
    calls.clear()
    assert asyncio.run(parser._rotate_ocr(path, result)) == result
    assert not calls


def test_marriage_reordered_name_and_inferred_gender_are_source_bound():
    text = ('结婚证\n持证人凌小琴\n登记日期1991年10月26日\n姓名凌小琴\n性别\n出生日期1971年06月02日\n'
            '国籍中国\n362133197106021327\n身份证件号\n曾广良\n性别男\n姓名\n'
            '1969年10月26日\n中国\n出生日期\n国籍\n362133196910261335\n身份证件号')
    doc = ParsedDocument('f', 'sha', 'unrelated.pdf', 'local', blocks=[Block('p7', text, 'rapidocr', 7)])
    result = read_fixed_form(doc, 'M09')
    assert {k: result['meta'][k]['value'] for k in ('男方姓名', '女方姓名')} == {'男方姓名': '曾广良', '女方姓名': '凌小琴'}
    assert '362133197106021327' in str(result['meta']['女方姓名'])
    missing = read_fixed_form(ParsedDocument('f', 'sha', '曾广良凌小琴.pdf', 'local', blocks=[Block('p', '结婚证\n发证日期2002年元月21日', 'rapidocr', 1)]), 'M09')
    assert missing is None or not any(k in missing['meta'] for k in ('男方姓名', '女方姓名'))


def test_old_ocr_cache_is_not_reused():
    assert not reusable_parse({'parser_version': '0.4.0', 'sha256': 'x', 'status': 'parsed', 'filename': 'x.pdf', 'blocks': [{'method': 'tesseract'}]}, 'x')


def test_former_name_cannot_become_household_member():
    from ddservice.extraction import _former_name_at
    text = '常住人口登记卡\n姓名\n凌焱\n曾\n用\n名\n性\n凌平\n别\n男'
    assert _former_name_at(text, '凌平', text.index('凌平'))
    assert not _former_name_at(text, '凌焱', text.index('凌焱'))
    assert not _former_name_at('姓名\n凌平\n曾用名\n其他', '凌平', 0)
