import asyncio
import pytest
from ddservice.field_contracts import is_valid_person_name
from ddservice.contracts import Block, ParsedDocument
from ddservice.extraction import extract_material
from ddservice.material_routes import compose_report, controller_names
from ddservice.report_quality import supplement


@pytest.mark.parametrize('name', ['张三','欧阳明','阿依努尔·买买提','李小华'])
def test_valid_person_names(name):
    assert is_valid_person_name(name)


@pytest.mark.parametrize('name', ['名称','导入申请人信息','执行董事','法定代表人','XX有限公司','客户名称','王\n明','张3','监事会主席','申请人'])
def test_reject_nonperson_names(name):
    assert not is_valid_person_name(name)


def item(field, value):
    return {'field':field,'value':value,'evidence':f'{field}：{value}','page':1,'block_id':'p'}


def file(fid, typ, fields, blocks=None):
    return {'id':fid,'name':fid+'.pdf','status':'extracted',
            'parsed':{'blocks':blocks or []}, 'extraction':{'type_id':typ,'fields':fields,'records':[],
            'coverage':{'complete':True}}}


def case(files):
    return {'company':'示例科技有限公司','amount_wan':'100','template':'puhui','files':files}


def test_person_names_filtered_and_controller_routes_identity():
    app=file('a','M31',[item('申请人或借款人','示例科技有限公司'), item('实际控制人','名称'),
                         item('实际控制人','导入申请人信息'),item('实际控制人','张明')])
    identity=file('i','M05',[item('姓名','张明'),item('公民身份号码','11010519491231002X')])
    marriage=file('m','M09',[item('男方姓名','张明'),item('女方姓名','李华')])
    task=case([app,identity,marriage])
    assert controller_names(task) == {'张明'}
    fields,_=compose_report(task)
    assert fields['实际控制人']['value']=='张明'
    assert fields['身份证号']['value']=='11010519491231002X'
    assert fields['婚况']['value']=='已婚'


def test_registration_priority_does_not_hide_other_formal_conflicts():
    def lic(fid,name): return file(fid,'M03',[item('申请人名称','示例科技有限公司'),item('法人代表',name)])
    profile=file('p','M35',[item('企业名称','示例科技有限公司'),item('法定代表人','李明')])
    fields,_=compose_report(case([lic('1','张明'),lic('2','张明'),profile]))
    assert fields['法人代表']['value']=='张明' and fields['法人代表']['source']=='material'
    assert '不一致' in fields['法人代表']['review_hint']
    assert {i['value'] for i in fields['法人代表']['evidence']}=={'张明','李明'}
    fields,_=compose_report(case([lic('1','张明'),lic('2','李明'),profile]))
    assert fields['法人代表']['source']=='conflict' and not fields['法人代表']['value']
    charter=file('c','M04',[item('公司名称','示例科技有限公司'),item('法定代表人','王华')])
    fields,_=compose_report(case([lic('1','张明'),charter,profile]))
    assert fields['法人代表']['source']=='conflict' and not fields['法人代表']['value']


def test_m31_subject_recovery_requires_unique_same_line_label():
    page={'block_id':'p1','page':1,'text':'客户名称：示例科技有限公司\n负责人：张明'}
    other={'block_id':'p2','page':2,'text':'担保人：李华'}
    f=file('a','M31',[item('客户名称','李华')],[page,other])
    result=supplement(f); added=[i for i in result['fields'] if i['field']=='申请人或借款人']
    assert len(added)==1 and added[0]['value']=='示例科技有限公司'
    assert added[0]['evidence'] in page['text'] and added[0]['block_id']=='p1'
    for text in ['客户名称：\n所属名单：\n示例科技有限公司', '客户名称：示例科技有限公司\n客户名称：另一家有限公司']:
        f['parsed']['blocks'][0]['text']=text
        assert not any(i['field']=='申请人或借款人' for i in supplement(f)['fields'])


def test_extraction_rejects_nonperson_values_before_acceptance():
    text='实际控制人：导入申请人信息\n客户名称：示例科技有限公司'
    doc=ParsedDocument('f','sha','form.txt','local',blocks=[Block('p',text,'native',1)],status='parsed')
    class Model:
        async def model(self,*args,**kwargs):
            return {'meta':{'实际控制人':{'value':'导入申请人信息','evidence':'实际控制人：导入申请人信息','block_id':'p'}},'records':[]}
    result=asyncio.run(extract_material(doc,'M31',Model()))
    assert not any(i['field']=='实际控制人' for i in result['fields'])
    assert any('非自然人姓名已过滤' in w for w in result['warnings'])


def test_spatial_label_recovery_requires_unique_adjacent_high_confidence():
    from ddservice.report_quality import recover_m31_company_line
    def box(text, x, y, w=.1, h=.02, confidence=.99):
        return {'text':text,'x':x,'y':y,'w':w,'h':h,'confidence':confidence}
    label=box('客户名称：',.1,.5,.08)
    company=box('示例科技有限公司',.2,.505,.2)
    recovered=recover_m31_company_line([box('客户类别：',.6,.5),company,label])
    assert recovered['line']=='客户名称：示例科技有限公司'
    assert recover_m31_company_line([label,company,box('其他科技有限公司',.21,.5,.2)]) is None
    assert recover_m31_company_line([label,box('示例科技有限公司',.2,.7,.2)]) is None
    assert recover_m31_company_line([label,box('示例科技有限公司',.2,.5,.2,confidence=.3)]) is None
    assert recover_m31_company_line([box('客户名称',.1,.5,.08),company]) is None


def test_cached_bad_person_remains_reviewable_not_routed():
    bad=item('法人代表','执行董事')
    f=file('bad','M03',[item('申请人名称','示例科技有限公司'),bad])
    t=case([f]);fields,_=compose_report(t)
    receipt=t['mapping_receipt']['files'][0]
    assert not fields['法人代表']['value']
    assert bad in receipt['held_fields']
    assert any(x['field']=='法人代表' and x['status']=='review' for x in receipt['dispositions'])


def test_layout_recovery_is_audited_and_does_not_change_original(tmp_path, monkeypatch):
    import hashlib
    import json
    from fastapi.testclient import TestClient
    from ddservice.api import create_app
    from ddservice.config import Settings
    from ddservice.parsers import Parser
    import ddservice.rapid_ocr as ocr

    async def render(*args, **kwargs): pass
    monkeypatch.setattr(Parser, 'render_page', render)
    monkeypatch.setattr(ocr, 'rapidocr_available', lambda: True)
    boxes = [
        {'text':'客户名称：','x':.1,'y':.5,'w':.08,'h':.02,'confidence':.99},
        {'text':'示例科技有限公司','x':.2,'y':.505,'w':.2,'h':.02,'confidence':.99},
    ]
    monkeypatch.setattr(ocr, 'recognize_boxes', lambda *a, **kw: (boxes, b'', (100,100)))
    tid='a'*32
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        client.get('/local')
        folder=tmp_path/'tasks'/tid;folder.mkdir(parents=True)
        raw=b'%PDF-synthetic';(folder/'source.pdf').write_bytes(raw);sha=hashlib.sha256(raw).hexdigest()
        f=file('f','M31',[item('实际控制人','张明')],[
            {'block_id':'p1','text':'客户名称：\n其他标签\n示例科技有限公司','page':1,'method':'ocr','locator':'page:1'},
            {'block_id':'p2','text':'实际控制人：张明','page':2,'method':'ocr','locator':'page:2'}])
        f.update(name='审批.pdf',stored='source.pdf',sha256=sha)
        t=case([f]);t.update(id=tid,status='review',revision=0,review_revision=0,engine='auto',fields={})
        (folder/'task.json').write_text(json.dumps(t,ensure_ascii=False))
        response=client.get(f'/api/v2/tasks/{tid}?view=progress')
        token=response.json()['files'][0]['review_token']
        response=client.post(f'/api/v2/tasks/{tid}/files/f/recover-m31-layout',json={'review_token':token})
        assert response.status_code==200, response.text
        saved=json.loads((folder/'task.json').read_text())
        f=saved['files'][0]
        assert f['subject_check']['status']=='borrower'
        assert saved['fields']['实际控制人']['value']=='张明'
        assert f['parsed']['blocks'][0]['text'].startswith('客户名称：\n')
        assert f['parsed']['blocks'][1]['method']=='rapidocr_spatial_layout_v1'
        assert f['layout_recoveries'][0]['source_sha256']==sha
        assert (folder/'source.pdf').read_bytes()==raw
        assert client.post(f'/api/v2/tasks/{tid}/files/f/recover-m31-layout',json={'review_token':token}).status_code==409
