"""End-to-end evidence navigation, offline links, manual edits and version fidelity."""
from io import BytesIO
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

from docx import Document
from docx.oxml.ns import qn
from fastapi.testclient import TestClient
import pytest

from ddservice.api import create_app
from ddservice.config import Settings
from ddservice.report_provenance import prepare_notes, source_manifest
from ddservice.template_report import render_template
from test_workflow import await_task, model_transport


@pytest.mark.parametrize('template', ['puhui', 'template2', 'template3'])
def test_all_templates_have_valid_shared_bookmarks_and_nested_evidence(template):
    original = {'id':'7','name':'申请书.pdf','sha256':'a'*64,'stored':'input.pdf',
                'parsed':{'file_id':'parser-7'}}
    evidence = {'field':'期限','value':'12个月','raw_value':'壹年','normalization':'等值单位换算',
                'file_id':'parser-7','filename':'申请书.pdf','page':2,'block_id':'page-2',
                'evidence':'申请贷款期限壹年。'}
    values = {'申请人名称':'溯源测试公司','授信单位':'溯源测试公司','期限_借款人申请':'12个月','授信期限':'12'}
    states = {k:{'value':v,'source':'derived','evidence':[{'formula':'壹年 × 12个月/年','source_fields':[evidence]}]} for k,v in values.items()}
    content, checks = render_template(template, {'报告字段':values,'字段状态':states,
                                               '来源文件':source_manifest([original])})
    d = Document(BytesIO(content)); root = d.element
    links = [e.get(qn('w:anchor')) for e in root.iter(qn('w:hyperlink')) if e.get(qn('w:anchor'))]
    bookmarks = [e.get(qn('w:name')) for e in root.iter(qn('w:bookmarkStart'))]
    assert links and set(links) <= set(bookmarks)
    assert len(bookmarks) == len(set(bookmarks))
    refs = [a for a in links if a.startswith('DDSource_')]
    assert len(refs) > len(set(refs)), 'multiple positions must share the same source note'
    text = ''.join(n.text or '' for n in root.iter(qn('w:t')))
    assert '第2页' in text and '申请贷款期限壹年。' in text and '壹年 → 12个月' in text
    assert '计算依据：壹年 × 12个月/年' in text
    assert not list(root.iter(qn('w:commentReference')))
    assert checks['provenance']['attachments'][0]['stored'] == 'input.pdf'


def test_ambiguous_file_names_are_not_linked_to_arbitrary_originals():
    files = source_manifest([{'id':'1','name':'同名.pdf'}, {'id':'2','name':'同名.pdf'}])
    plan = prepare_notes({'字段':'Text1'}, {'字段':'值'}, {'字段':{'source':'material','evidence':[
        {'filename':'同名.pdf','evidence':'原文'}]}}, files)
    assert 'attachment' not in plan['entries'][0]['evidence'][0]


def test_report_origin_must_be_explicit_and_nonlocal_for_intranet(tmp_path):
    with pytest.raises(ValueError, match='loopback'):
        Settings(profile='intranet', report_base_url='http://127.0.0.1:8792')
    with pytest.raises(ValueError, match='service origin'):
        Settings(report_base_url='http://example.test/other-path')
    settings=Settings(profile='intranet', data_dir=tmp_path, service_key='test',
                      model_base_url='http://model/v1', model_key='test')
    with TestClient(create_app(settings, model_transport())) as client:
        client.headers['Authorization']='Bearer test'
        response=client.post('/api/v2/tasks', data={'company':'测试公司','amount_wan':'100'},
                             files={'files':('营业执照.txt','名称：测试公司\n注册资本：100万元'.encode())})
        tid=response.json()['id'];await_task(client,tid)
        response=client.post(f'/api/v2/tasks/{tid}/confirm',json={
            'reviewed':True,'revision':0,'fields':{},'allow_incomplete':True})
        assert response.status_code==409 and 'DD_REPORT_BASE_URL' in response.text


def test_authenticated_bundle_manual_origin_and_replaced_original(tmp_path):
    settings = Settings(data_dir=tmp_path, model_base_url='http://model/v1', model_key='test',
                        report_base_url='http://testserver')
    with TestClient(create_app(settings, model_transport())) as client:
        client.get('/local')
        original = '名称：测试公司\n注册资本：100万元'.encode()
        response = client.post('/api/v2/tasks', data={'company':'测试公司','amount_wan':'100'},
                               files={'files':('营业执照.txt',original)})
        tid = response.json()['id']; await_task(client, tid)
        response = client.post(f'/api/v2/tasks/{tid}/confirm', json={
            'reviewed':True,'revision':0,'fields':{'注册资本':'120'}})
        assert response.status_code == 200, response.text
        url = response.json()['url']; docx = client.get(url).content
        d = Document(BytesIO(docx)); text = ''.join(n.text or '' for n in d.element.iter(qn('w:t')))
        assert '人工核对修改' in text and '不证明修改后的值' in text and '注册资本：120' in text
        assert '内容来源与原始资料' in text
        targets = [rel.target_ref for rel in d.part.rels.values() if rel.is_external]
        source_url = next(target for target in targets if '/sources/' in target)
        assert source_url.startswith('http://testserver/api/v2/tasks/')
        assert client.get(source_url).content == original
        bundle = client.get(url+'/bundle')
        assert bundle.status_code == 200
        with ZipFile(BytesIO(bundle.content)) as archive:
            assert archive.read('测试公司_溯源版.docx') == docx
            assert set(n for n in archive.namelist() if '/' not in n and n.endswith('.docx')) == {'测试公司.docx','测试公司_溯源版.docx'}
            clean=archive.read('测试公司.docx')
            clean_doc=Document(BytesIO(clean))
            clean_text=''.join(n.text or '' for n in clean_doc.element.iter(qn('w:t')))
            assert '测试公司' in clean_text and '120' in clean_text
            assert '内容来源与原始资料' not in clean_text and '人工核对修改' not in clean_text
            assert '待补征信或查询结果' not in clean_text and '待调查人确认' not in clean_text
            assert '附件：外数查询记录' not in clean_text
            assert not list(clean_doc.element.iter(qn('w:hyperlink')))
            assert not [r for r in clean_doc.part.rels.values() if r.reltype.endswith('/hyperlink')]
            source_paths = [name for name in archive.namelist() if name.startswith('sources/')]
            originals=[n for n in source_paths if n.endswith('.txt')]
            assert len(originals) == 1 and archive.read(originals[0]) == original
        assert client.get(url+'?variant=clean').content==clean
        assert '测试公司' in __import__('urllib.parse',fromlist=['unquote']).unquote(client.get(url+'?variant=clean').headers['content-disposition'])
        snapshot = client.get(url+'/evidence').json()
        assert snapshot['fill_plan'][next(i for i,r in enumerate(snapshot['fill_plan']) if r['field']=='注册资本')]['source']=='manual'
        assert all('stored' not in a for a in snapshot['attachments'])
        # A later replacement must not silently retarget an old Word's evidence.
        folder = tmp_path/'tasks'/tid; task = json.loads((folder/'task.json').read_text())
        old_path = folder/task['files'][0]['stored']
        (folder/'replacement.txt').write_text('新版本文件')
        task['files'][0].update(stored='replacement.txt',name='新版.txt')
        (folder/'task.json').write_text(json.dumps(task))
        with ZipFile(BytesIO(client.get(url+'/bundle').content)) as archive:
            assert archive.read(originals[0]) == original
        # Legacy exports get two company-named copies from the original confirmed snapshot.
        task['reports'][0].pop('clean_filename')
        (folder/'task.json').write_text(json.dumps(task))
        with ZipFile(BytesIO(client.get(url+'/bundle').content)) as archive:
            assert archive.read('测试公司_溯源版.docx')==docx
            legacy_clean=Document(BytesIO(archive.read('测试公司.docx')))
            assert '120' in ''.join(n.text or '' for n in legacy_clean.element.iter(qn('w:t')))
        assert client.get(source_url).content == original
        client.cookies.clear()
        assert client.get(source_url).content == original
        parsed=urlsplit(source_url);token=parse_qs(parsed.query)['token'][0]
        assert client.get(source_url.replace(token,'0'*len(token))).status_code == 403
        assert client.get(url+'/bundle').status_code == 401
        old_path.write_text('changed')
        assert client.get(source_url).status_code == 409


@pytest.mark.parametrize('template',['puhui','template2','template3'])
def test_business_copy_keeps_values_without_notes_or_pending_placeholders(template):
    values={'申请人名称':'公司甲','注册资本':'123','经营范围':'工程管理'}
    content,checks=render_template(template,{'报告字段':values,'字段状态':{
        k:{'value':v,'source':'material','evidence':[]} for k,v in values.items()},
        '外数查询':{'results':[{'label':'企业征信','status':'business_error','reason':'错误提示'}]}},with_sources=False)
    d=Document(BytesIO(content));text=''.join(n.text or '' for n in d.element.iter(qn('w:t')))
    assert all(v in text for v in values.values())
    assert not any(s in text for s in ['待补充','待核实','待调查人确认','内容来源与原始资料','错误提示'])
    assert '本报告由AI辅助生成' in ''.join(text.split())  # Keep the bank-supplied template declaration.
    assert not list(d.element.iter(qn('w:hyperlink')))
    assert checks['provenance']['notes']==0 and not checks['residual_tokens']
