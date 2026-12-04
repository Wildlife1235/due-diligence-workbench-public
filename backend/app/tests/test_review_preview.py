import json

from docx import Document
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
import pytest

from ddservice.api import create_app
from ddservice.config import Settings
from ddservice.review_preview import template_preview, document_blocks, matching_indexes, pdf_page, field_evidence
from ddservice.template_report import mapping_for
from test_workflow import await_task, model_transport


def fields(blocks):
    for block in blocks:
        if block['kind'] == 'p': yield from (p['field'] for p in block['parts'] if 'field' in p)
        else:
            for row in block['rows']:
                for cell in row: yield from fields(cell['blocks'])


@pytest.mark.parametrize('code',['template2','puhui','template3'])
def test_layout_covers_every_mapped_field(code):
    preview = template_preview(code)
    assert set(fields(preview['blocks'])) == set(mapping_for(code)) | {'__credit_assessment'}
    assert list(fields(preview['blocks'])).count('__credit_assessment') == 1
    assert any(b['kind'] == 'table' for b in preview['blocks'])


def test_merged_cells_nested_tables_and_split_tokens():
    doc = Document(); table = doc.add_table(rows=3, cols=3)
    table.cell(0,0).merge(table.cell(1,0)).text = '合并行'
    table.cell(0,1).merge(table.cell(0,2)).text = '合并列'
    p = table.cell(2,0).paragraphs[0]; p.add_run('{{Te'); p.add_run('xt1}}')
    table.cell(2,1).add_table(rows=1,cols=1).cell(0,0).text = '{{Text2}}'
    block = document_blocks(doc.element.body, {'名称':'Text1','金额':'Text2'})[0]
    assert block['rows'][0][0]['rowspan'] == 2
    assert block['rows'][0][1]['span'] == 2
    assert set(fields([block])) == {'名称','金额'}


def test_original_document_preserves_sample_like_text():
    doc = Document()
    for text in ['流动资金循环贷款', '2300万元', '60%', 'XXX']:
        doc.add_paragraph(text)
    assert [''.join(p['text'] for p in block['parts']) for block in document_blocks(doc.element.body)] == ['流动资金循环贷款', '2300万元', '60%', 'XXX']


def test_exact_evidence_match_uses_file_identity_and_never_guesses():
    task = {'files':[{'id':'a','name':'同名.pdf','parsed':{'file_id':'parsed-a'}}, {'id':'b','name':'同名.pdf'}],
            'fields':{'名称':{'evidence':[{'file_id':'parsed-a','filename':'同名.pdf','value':'公司甲'}]},
                      '金额':{'evidence':[{'filename':'同名.pdf','value':'100'}]}}}
    assert field_evidence(task,'名称')[0]['id'] == 'a'
    assert not field_evidence(task,'金额')
    assert matching_indexes('公司：测试\n有限公司', ['测试有限公司'])
    assert not matching_indexes('公司：测试有限公司', ['另一家公司'])


def test_pdf_highlight_and_page_selection(tmp_path):
    writer=PdfWriter(); page=writer.add_blank_page(width=300,height=400)
    font=DictionaryObject({NameObject('/Type'):NameObject('/Font'),NameObject('/Subtype'):NameObject('/Type1'),NameObject('/BaseFont'):NameObject('/Helvetica')})
    page[NameObject('/Resources')]=DictionaryObject({NameObject('/Font'):DictionaryObject({NameObject('/F1'):writer._add_object(font)})})
    stream=DecodedStreamObject();stream.set_data(b'BT /F1 16 Tf 30 320 Td (Capital 100) Tj ET')
    page[NameObject('/Contents')]=writer._add_object(stream)
    path=tmp_path/'source.pdf';writer.write(path);original=path.read_bytes()
    image,boxes,pages=pdf_page(path,1,['Capital 100'])
    assert image.width and boxes and pages==1
    assert all(0<=v<=1 for box in boxes for v in box)
    assert not pdf_page(path,1,['missing evidence'])[1]
    with pytest.raises(ValueError,match='page_out_of_range'):pdf_page(path,2,['Capital'])
    assert path.read_bytes()==original


def test_review_routes_auth_and_save_into_generated_report(tmp_path):
    settings=Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test')
    with TestClient(create_app(settings,model_transport())) as client:
        client.get('/local')
        response=client.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100'},files={'files':('营业执照.txt','名称：测试公司\n注册资本：100万元'.encode())})
        tid=response.json()['id'];await_task(client,tid)
        preview=client.get(f'/api/v2/tasks/{tid}/review-template')
        assert preview.status_code==200 and preview.json()['code']=='puhui'
        response=client.get(f'/api/v2/tasks/{tid}/field-evidence',params={'field':'注册资本'})
        assert response.status_code==200 and response.json()['sources']
        source_key=response.json()['sources'][0]['source_key']
        assert client.get(f'/api/v2/tasks/{tid}/field-evidence',params={'field':'注册资本','index':0,'source_key':'stale'}).status_code==409
        source=client.get(f'/api/v2/tasks/{tid}/field-evidence',params={'field':'注册资本','index':0,'source_key':source_key}).json()
        assert source['kind']=='text' and '100' in source['text']
        original=client.get(source['original_url']);assert original.status_code==200
        assert client.get(f'/api/v2/tasks/{tid}/field-evidence',params={'field':'注册资本','index':999}).status_code==422
        assert client.get(f'/api/v2/tasks/{tid}/field-evidence',params={'field':'无此字段'}).status_code==404
        report=client.post(f'/api/v2/tasks/{tid}/confirm',json={'reviewed':True,'revision':0,'fields':{'注册资本':'120'},'allow_incomplete':True})
        assert report.status_code==200
        snapshot=json.loads((tmp_path/'tasks'/tid/'confirmation-v1.json').read_text())
        assert snapshot['fields']['注册资本']=='120' and snapshot['changes']['注册资本']=='120'
        client.cookies.clear()
        assert client.get(f'/api/v2/tasks/{tid}/review-template').status_code==401
        assert client.get(source['original_url']).status_code==401
