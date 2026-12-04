import asyncio,json
from types import SimpleNamespace
from ddservice.contracts import Block,ParsedDocument,CapabilityError
from ddservice.extraction import extract_material

TEXT='营业执照\n统一社会信用代码：91360100MA0000000X\n名称：赣州示例测试有限公司\n法人代表：李测试\n'

def doc():
 return ParsedDocument('f','hash','执照.txt','intranet',blocks=[Block('p1',TEXT,'ocr',1)],status='parsed')

class Client:
 settings=SimpleNamespace(profile='intranet',timeout=30)
 def __init__(self,answer):self.answer=answer;self.calls=[]
 async def model(self,system,user,**kwargs):
  self.calls.append((json.loads(user),kwargs))
  if isinstance(self.answer,Exception):raise self.answer
  return self.answer

def test_rule_gap_calls_model_but_candidate_does_not_enter_report_fields():
 # OCR label is known but this deliberately unsupported value remains a model candidate.
 client=Client({'fields':[{'field':'经营地址','value':'赣州示例测试有限公司',
                            'evidence':'名称：赣州示例测试有限公司','block_id':'p1'}]})
 result=asyncio.run(extract_material(doc(),'M03',client,strategy='selective'))
 assert len(client.calls)==1 and client.calls[0][1]['timeout']<=30
 assert result['model_candidates'][0]['field']=='经营地址'
 assert '经营地址' not in {x['field'] for x in result['fields']}
 assert result['status']=='needs_review' and result['model_supplement_status']=='needs_review'

def test_model_failure_is_visible_and_rule_fields_are_retained():
 client=Client(CapabilityError('synthetic_failure'))
 result=asyncio.run(extract_material(doc(),'M03',client,strategy='selective'))
 assert result['model_supplement_status']=='failed'
 assert result['model_requests']==1 and result['status']=='needs_review'
 assert '申请人名称' in {x['field'] for x in result['fields']}
 assert any('模型补抽未完成' in x for x in result['warnings'])

def test_financial_rule_gap_calls_model_without_merging_candidates(monkeypatch):
 import ddservice.extraction as extraction
 import ddservice.focused_financial as focused
 base={'type_id':'M39','fields':[],'records':[{'fields':{'报表项目':{'value':'资产总计'}}}],
       'warnings':[],'coverage':{'total_chunks':1,'completed_chunks':1},'status':'extracted'}
 candidate={'fields':{'报表项目':{'field':'报表项目','value':'净利润'},
                      '期末数或本期数':{'field':'期末数或本期数','value':'12'}}}
 calls=[]
 async def supplemental(doc,clients,force=False,targets=None):
  calls.append(targets)
  return {'records':[candidate],'warnings':[],'failed_chunks':[],'model_requests':1}
 monkeypatch.setattr(extraction,'deterministic_financial_report',lambda d:base)
 monkeypatch.setattr(focused,'extract_focused_financial',supplemental)
 result=asyncio.run(extract_material(doc(),'M39',Client({}),strategy='selective'))
 assert '资产总计' not in calls[0] and '净利润' in calls[0]
 assert result['records']==[{'fields':{'报表项目':{'value':'资产总计'}}}]
 assert result['model_candidate_records']==[candidate]
 assert result['status']=='needs_review' and result['model_requests']==1


def test_intranet_model_wait_and_failure_reason_are_preserved():
 from ddservice.config import Settings
 class IntranetClient(Client):
  settings=Settings(profile='intranet')
 client=IntranetClient(CapabilityError('invalid_model_json'))
 result=asyncio.run(extract_material(doc(),'M03',client,strategy='selective'))
 assert client.calls[0][1]['timeout']==1200
 assert result['model_supplement_status']=='failed'
 assert result['model_failure_code']=='invalid_model_json'
 assert any(x['field']=='申请人名称' for x in result['fields'])

def test_model_timeout_limits_are_separate():
 import pytest
 from dataclasses import replace
 from ddservice.config import Settings
 settings=Settings(profile='intranet')
 assert settings.timeout==30 and settings.model_timeout==1200
 with pytest.raises(ValueError): replace(settings,model_timeout=1201)
 with pytest.raises(ValueError): replace(settings,timeout=31)

def test_model_http_client_uses_twenty_minute_timeout():
 import httpx
 from ddservice.clients import Clients
 from ddservice.config import Settings
 observed=[]
 def handler(request):
  observed.append(request.extensions['timeout'])
  return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':'{"fields":[]}'}}]})
 async def run():
  client=Clients(Settings(profile='intranet',model_base_url='http://127.0.0.1:1234/v1',model_key='fixture'),transport=httpx.MockTransport(handler))
  try: assert await client.model('test','test',attempts=1)=={'fields':[]}
  finally: await client.close()
 asyncio.run(run())
 assert observed[0]['read']==1200

def test_malformed_model_shape_retries_and_then_keeps_candidate():
 class SequenceClient(Client):
  async def model(self, system, user, **kwargs):
   self.calls.append((json.loads(user),kwargs))
   if len(self.calls)==1:return {'unexpected': []}
   return {'fields':[{'field':'经营地址','value':'赣州示例测试有限公司',
                      'evidence':'名称：赣州示例测试有限公司','block_id':'p1'}]}
 client=SequenceClient(None)
 result=asyncio.run(extract_material(doc(),'M03',client,strategy='selective'))
 assert result['model_requests']==2 and result['model_supplement_status']=='needs_review'
 assert len(result['model_candidates'])==1

def test_malformed_model_shape_never_becomes_success():
 client=Client({'unexpected': []})
 result=asyncio.run(extract_material(doc(),'M03',client,strategy='selective'))
 assert result['model_requests']==3 and result['model_supplement_status']=='failed'
 assert result['model_failure_code']=='invalid_focused_extraction'
 assert not result['model_candidates']
