import asyncio
from types import SimpleNamespace
from pathlib import Path
from ddservice.contracts import Block, ParsedDocument
from ddservice.extraction import enhance_signature_appendix, is_signature_appendix


def sample(tmp_path, text='未尽事宜协商解决，甲方：乙方：签字：日期：'):
    path=tmp_path/'tail.jpg';path.write_bytes(b'fake-image')
    doc=ParsedDocument('file-id','hash','尾页.jpg','local',blocks=[Block('image-1',text,'rapidocr',1)],expected_pages=1,status='parsed')
    result={'type_id':'M01','status':'needs_review','fields':[],'records':[], 'warnings':[], 'failed_chunks':[], 'coverage':{'complete':True}}
    return path,doc,result


class Client:
    def __init__(self, enabled=True, host='http://10.20.183.8/v1', answer=None):
        self.settings=SimpleNamespace(vision_enabled=enabled,model_transport='openai',model_base_url=host,dify_workflow_url='',model_timeout=90)
        self.answer=answer or {};self.calls=0
    async def model_vision(self,*args,**kwargs):
        self.calls+=1
        assert kwargs['attempts']==1 and kwargs['timeout']<=90
        return self.answer


def test_enabled_internal_vision_only_accepts_allowed_candidates(tmp_path):
    path,doc,result=sample(tmp_path)
    client=Client(answer={'fields':[{'field':'公章单位','value':'测试有限责任公司','readable':True},
       {'field':'签订日期','value':'2025年1月1日','readable':True},{'field':'签名人','value':'张三','readable':True},
       {'field':'签章状态','value':'含公章','readable':False}]})
    out=asyncio.run(enhance_signature_appendix(doc,'M01',result,path,client))
    assert client.calls==1 and [(f['field'],f['value']) for f in out['fields']]==[('公章单位','测试有限责任公司'),('签订日期','2025-01-01')]
    assert all(f['unmapped_schema_field'] and f['source']=='vision_direct' for f in out['fields'])
    assert 'archive_kind' not in out and out['status']=='needs_review'


def test_archive_without_vision_or_with_no_readable_result(tmp_path):
    path,doc,result=sample(tmp_path)
    for client in (Client(enabled=False),Client(answer={'fields':[]}),Client(host='https://example.com/v1')):
        out=asyncio.run(enhance_signature_appendix(doc,'M01',result,path,client))
        assert out['archive_kind']=='signature_or_appendix' and not out['fields']
        assert any('签章存证归档保留' in w for w in out['warnings'])
        if not client.settings.vision_enabled or 'example.com' in client.settings.model_base_url:assert client.calls==0


def test_incomplete_or_unrelated_files_are_never_reclassified(tmp_path):
    path,doc,result=sample(tmp_path)
    assert not is_signature_appendix(doc,'M11',result,path)
    assert not is_signature_appendix(doc,'M01',{**result,'coverage':{'complete':False}},path)
    assert not is_signature_appendix(doc,'M01',{**result,'failed_chunks':[1]},path)
    assert not is_signature_appendix(doc,'M01',{**result,'fields':[{'field':'合同金额','value':'1'}]},path)
    doc.blocks[0].text='甲方 乙方 合同总金额 5000 元'
    assert not is_signature_appendix(doc,'M01',result,path)
