import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image
from ddservice.contracts import Block, ParsedDocument, CapabilityError
from ddservice.extraction import classify, mark_unreadable_original, photo_evidence_kind, photo_evidence_result
from ddservice.pdf_geometry import effective_dpi


def test_pdf_raster_limits_and_a4_quality(tmp_path):
    import pymupdf
    from ddservice.pdf_tables import render_pdf_page_pymupdf
    doc = pymupdf.open()
    doc.new_page(width=595, height=842)
    doc.new_page(width=2400, height=3400)
    pdf = tmp_path / 'pages.pdf'; doc.save(pdf); doc.close()
    assert effective_dpi(595, 842) == 160
    assert effective_dpi(2400, 3400) < 72
    for page in (1, 2):
        out = tmp_path / f'page-{page}.png'
        render_pdf_page_pymupdf(pdf, page, out)
        with Image.open(out) as image:
            assert max(image.size) <= 2600
            if page == 1: assert image.size == (1323, 1872)
    # PDFium runs as a standalone subprocess in production.
    out = tmp_path / 'pdfium.png'
    script = Path(__file__).resolve().parents[1] / 'ddservice' / 'pdf_render.py'
    subprocess.run([sys.executable, str(script), str(pdf), '2', str(out)], check=True)
    with Image.open(out) as image: assert max(image.size) <= 2600


def test_poppler_raster_limit_with_large_and_a4(tmp_path):
    import shutil
    import pymupdf
    from ddservice.config import Settings
    from ddservice.parsers import Parser
    if not shutil.which('pdftoppm'): pytest.skip('poppler not installed')
    document = pymupdf.open(); document.new_page(width=595, height=842); document.new_page(width=2400, height=3400)
    pdf = tmp_path / 'pages.pdf'; document.save(pdf); document.close()
    # An explicit binary path exercises the Poppler branch.
    parser = Parser(Settings(data_dir=tmp_path, pdftoppm=shutil.which('pdftoppm')), None)
    for page in (1, 2):
        prefix = tmp_path / f'poppler-{page}'
        asyncio.run(parser.render_page(pdf, page, prefix))
        with Image.open(prefix.with_suffix('.png')) as image:
            assert max(image.size) <= 2600
            if page == 1: assert image.size == (1323, 1872)


def document(name, text, status='parsed'):
    return ParsedDocument('x','sha',name,'local',blocks=[Block('p',text,'ocr',1)],status=status)


def test_photo_guard_rejects_documents_and_technical_failures():
    photo = document('面签照片.jpg', '欢迎光临\n标语')
    assert photo_evidence_kind(photo) == 'M34'
    assert photo_evidence_result('M34')['archive_kind'] == 'photo_evidence'
    for text in ('营业执照\n统一社会信用代码 91310101MA12345678', '租赁合同\n甲方与乙方', '财务报表\n资产负债表', '证件 11010519491231002X'):
        assert photo_evidence_kind(document('面签照片.jpg', text)) is None
    assert photo_evidence_kind(document('普通材料.jpg', '欢迎光临')) is None
    assert photo_evidence_kind(document('面签照片.jpg', '欢迎光临', 'partial')) is None
    photo.failed_pages = [1]
    assert photo_evidence_kind(photo) is None


def test_content_classifier_still_wins_over_photo_filename():
    class Model:
        async def model(self, *args, **kwargs): return {'type_id': 'unknown'}
    d = document('面签照片.jpg', '营业执照\n统一社会信用代码 91310101MA12345678\n名称 示例企业')
    assert asyncio.run(classify(d, Model())) == 'M03'
    with pytest.raises(CapabilityError, match='material_type_needs_review'):
        asyncio.run(classify(document('面签照片.jpg', '欢迎光临'), Model()))


def test_unreadable_excludes_technical_and_partial_results():
    d = document('材料.jpg', '收据 识别文字')
    def result(warning):
        return {'type_id':'M12', 'business_field_count':0, 'fields':[], 'segments':[{'chunk':1}],
                'failed_chunks':[], 'coverage':{'complete':True}, 'warnings':[warning]}
    r = mark_unreadable_original(d, result('字迹模糊，关键数值无法辨认'))
    assert r['archive_kind'] == 'unreadable_original'
    for warning in ('模型请求超时，字迹模糊无法识别', '空白模板，请输入金额', '没有识别到有原文证据的有效字段', '原件字迹清晰，没有模糊'):
        assert 'archive_kind' not in mark_unreadable_original(d, result(warning))
    for change in ({'failed_chunks':[1]}, {'coverage':{'complete':False}}, {'model_requests':0}):
        r=result('字迹模糊，关键数值无法辨认'); r.update(change)
        assert 'archive_kind' not in mark_unreadable_original(d, r)
    candidate=result('字迹模糊，关键数值无法辨认'); candidate.update(fields=[{'field':'金额','value':'5'}], business_field_count=1)
    assert mark_unreadable_original(d, candidate)['archive_kind'] == 'source_quality_review'
    d.failed_pages=[1]
    assert 'archive_kind' not in mark_unreadable_original(d, result('字迹模糊，关键数值无法辨认'))


def test_frontend_archive_states_and_retry_logic():
    frontend = Path(__file__).resolve().parents[2].parent / 'frontend' / 'public' / 'js' / 'api.js'
    script = r'''(async () => {
      const a=await import('file://'+process.argv[1]);
      const u={status:'needs_review',extraction:{archive_kind:'unreadable_original',fields:[],coverage:{complete:true}}};
      if(a.isFileFailed(u)||!a.isFileDoubtful(u)||a.isFileAbnormal(u)||a.fileStatusMeta(u).label!=='手写/模糊待核'||!a.describeFileFailure(u).includes('人工核对')) throw Error('unreadable');
      const quality={status:'needs_review',extraction:{archive_kind:'source_quality_review',fields:[{field:'金额',value:'5'}],coverage:{complete:true}}};
      if(!a.isFileDoubtful(quality)||a.isFileFailed(quality)||!a.describeFileFailure(quality).includes('未自动写入报告')) throw Error('quality review');
      const photo={status:'extracted',extraction:{archive_kind:'photo_evidence',fields:[],coverage:{complete:true}},subject_check:{status:'unverified'}};
      if(a.isFileFailed(photo)||a.isFileDoubtful(photo)||a.fileStatusMeta(photo).label!=='影像存证') throw Error('photo');
      const fail={status:'failed',error:'upstream_network_or_timeout',extraction:{archive_kind:'unreadable_original',fields:[],coverage:{complete:true}}};
      if(!a.isFileFailed(fail)||!a.isFileAbnormal(fail)||a.fileStatusMeta(fail).label!=='识别失败') throw Error('technical error hidden');
    })();'''
    subprocess.run(['node','-e',script,str(frontend)],check=True)


def test_deposit_is_distinct_from_rent_and_bad_ocr_is_held():
    from ddservice.extraction import schema_for
    from ddservice.material_routes import compose_report
    _, schema = schema_for('M07')
    assert '押金' in schema['records']
    assert '押金不可当成租金' in schema['focus']
    field = {'field': '金额', 'value': '5', 'evidence': '金额5', 'filename':'原件', 'block_id':'p', 'page':1}
    f = {'id':'a', 'name':'原件', 'status':'needs_review', 'extraction': {
        'type_id':'M12', 'archive_kind':'source_quality_review', 'fields':[field], 'records':[], 'coverage':{'complete':True}}}
    t = {'company':'示例企业', 'amount_wan':'100', 'template':'puhui', 'files':[f]}
    compose_report(t)
    receipt = t['mapping_receipt']['files'][0]
    assert not receipt['routes'] and receipt['held_fields'] == [field]
