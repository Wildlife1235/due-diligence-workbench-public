"""Offline contract/position tests. Synthetic inputs are not OCR accuracy claims."""
from io import BytesIO
from pathlib import Path
import asyncio
import json
import re
import httpx
import pytest
from docx import Document
from docx.oxml.ns import qn
from fastapi.testclient import TestClient
from ddservice.api import create_app
from ddservice.config import Settings
from ddservice.contracts import Block,ParsedDocument
from ddservice.business import REGISTRY
from ddservice.extraction import schema_for,extract_material,deterministic_bank_statement
from ddservice.field_contracts import PERSON_NAME_FIELDS
from ddservice.material_routes import compose_report,route_catalog,SUBJECTS,DIRECT
from ddservice.template_report import mapping_for,render_template,TOKEN
from test_workflow import await_task,model_transport


def item(key,value,bid='p1'):
 return {'field':key,'value':value,'evidence':key+'：'+value,'page':1,'block_id':bid,'filename':'合成测试.txt'}


def fixture(tid,code='puhui'):
 row,schema=schema_for(tid)
 subject=SUBJECTS[tid][0];company='虚构测试企业'
 data={'type_id':tid,'name':row['canonical_name'],'meta':{},'records':[],'fields':[],'coverage':{'complete':True},'business_field_count':1}
 for key in dict.fromkeys(schema['meta']+schema['records']):
  v=company if key==subject else '合成值_'+key
  data['fields'].append(item(key,v))
 data['meta']={i['field']:i for i in data['fields'] if i['field'] in schema['meta']}
 data['records']=[{'fields':{i['field']:i for i in data['fields'] if i['field'] in schema['records']}}]
 # Natural-person material is explicitly linked to the synthetic controller.
 for i in data['fields']:
  if tid in {'M02','M05','M06','M08','M09','M27','M33','M34'} and i['field']==subject:i['value']='虚构张某'
 if tid=='M39':
  values={'企业名称':company,'报表名称':'资产负债表','报表期间':'2025年12月31日','报表口径':'单体','币种':'人民币','单位':'万元','报表项目':'资产总计','期末数或本期数':'100'}
  data['records']=[{'fields':{k:item(k,v) for k,v in values.items()}}];data['fields']=list(data['records'][0]['fields'].values())
 anchor={'id':'anchor','name':'角色确认.txt','subject_role':'controller','extraction':{'type_id':'M05','fields':[item('姓名','虚构张某')]}}
 return {'company':company,'amount_wan':'100','template':code,'files':[anchor,{'id':'test','name':'合成测试.txt','status':'extracted','extraction':data}]}


@pytest.mark.parametrize('tid',[r['type_id'] for r in REGISTRY])
@pytest.mark.parametrize('code',['template2','puhui','template3'])
def test_39_types_three_templates_every_field_has_a_disposition(tid,code):
 t=fixture(tid,code);fields,_=compose_report(t)
 receipt=t['mapping_receipt']['files'][-1];source=t['files'][-1]['extraction']['fields']
 dispositions=receipt['held_fields']+[i for r in receipt['routes'] for e in r['evidence'] for i in [e,*e.get('source_fields',[])]]
 assert all(i in dispositions for i in source)
 for route in receipt['routes']:
  assert mapping_for(code)[route['target']]==route['token']
 content,checks=render_template(code,{'报告字段':{k:v['value'] for k,v in fields.items()}})
 assert not checks['unknown_tokens'] and not checks['missing_template_tokens'] and not checks['residual_tokens']
 assert content.startswith(b'PK')


@pytest.mark.parametrize('code',['template2','puhui','template3'])
def test_every_mapped_value_stays_at_its_original_word_paragraph(code):
 mapping=mapping_for(code)
 values={key:'位置验证_'+token for key,token in mapping.items()}
 before=Document(Path('ddservice/assets/templates')/(code+'.docx'))
 content,checks=render_template(code,{'报告字段':values});after=Document(BytesIO(content))
 bp=list(before.element.iter(qn('w:p')));ap=list(after.element.iter(qn('w:p')))
 assert len(bp)==len(ap)
 found=set()
 for original,filled in zip(bp,ap):
  original_text=''.join(n.text or '' for n in original.iter(qn('w:t')))
  actual=''.join(n.text or '' for n in filled.iter(qn('w:t')))
  tokens=TOKEN.findall(original_text)
  if tokens:
   expected=TOKEN.sub(lambda m:'位置验证_'+m.group(1),original_text).replace('流动资金循环贷款','流动资金贷款')
   assert actual==expected
   found.update(tokens)
 assert set(mapping.values())-{'all_high_keys'} <= found


def test_catalog_matches_registry_and_no_missing_route():
 catalog=route_catalog();assert len(catalog)==len(REGISTRY) and {r['id'] for r in catalog}=={r['type_id'] for r in REGISTRY}
 assert all(r['fields'] and r['unmapped_policy'] for r in catalog)


def test_old_loan_contract_does_not_overwrite_current_application_or_approval():
 t=fixture('M28');data=t['files'][-1]['extraction'];data['fields'] += [item('贷款用途','历史贷款用途'),item('担保方式','历史抵押'),item('期限','36个月'),item('授信金额','999')]
 fields,_=compose_report(t)
 for key in ('授信用途_借款人申请','担保方式_借款人申请','期限_借款人申请','授信金额','授信结论利率','is_新增'):
  assert fields[key]['value']==''
 assert fields['申请授信额度']['value']=='100'


def test_unknown_or_other_owner_never_becomes_controller_asset():
 t=fixture('M27');d=t['files'][-1]['extraction']
 for i in d['fields']:
  if i['field']=='权利人':i['value']='其他张某'
 fields,_=compose_report(t);assert fields['实际控制人主要资产明细']['value']==''
 assert t['mapping_receipt']['files'][-1]['held_fields']


def test_scalar_conflict_is_not_silently_priority_selected():
 t=fixture('M03');d=t['files'][-1]['extraction'];d['fields'].append(item('注册资本','不同金额'))
 fields,_=compose_report(t);assert fields['注册资本']['source']=='conflict' and fields['注册资本']['value']==''


def test_payroll_uses_latest_period_named_rows_not_ocr_row_numbers():
 t=fixture('M36');d=t['files'][-1]['extraction'];d['reader']='native-payroll-v1'
 def payroll_segment(period,page,names,row_number):
  period_item=item('统计期间',period,f'page-{page}');period_item['page']=page
  count_item=item('人数',row_number,f'page-{page}');count_item['page']=page
  records=[]
  for name in names:
   name_item=item('员工姓名',name,f'page-{page}');name_item['page']=page
   records.append({'fields':{'员工姓名':name_item}})
  return {'meta':{'统计期间':period_item,'人数':count_item},'records':records}
 older=payroll_segment('2025年09月份',2,['甲','乙'],'1')
 latest=payroll_segment('2025年10月份',1,['甲','乙','丙'],'3')
 d['segments']=[older,latest]
 d['fields']=[item('企业名称',t['company']),*[v for s in d['segments'] for v in s['meta'].values()],
              *[v for s in d['segments'] for r in s['records'] for v in r['fields'].values()]]
 fields,_=compose_report(t)
 assert fields['员工人数']['value']=='3'
 assert fields['员工人数']['source']=='material'
 assert fields['员工人数']['evidence'][0]['derivation']=='latest_payroll_distinct_employee_names'


def test_monthly_and_annual_rent_remain_labelled():
 t=fixture('M07');fields,_=compose_report(t)
 assert '月租金：' in fields['租金']['value'] and '年租金：' in fields['租金']['value']


def test_spreadsheet_columns_follow_headers_not_fixed_positions():
 doc=ParsedDocument('f','hash','流水.xls','local',blocks=[
  Block('s1r1','C1=户名 | C2=虚构测试企业','native'),
  Block('s1r2','C1=币种 | C2=人民币','native'),
  Block('s1r3','C1=支出金额 | C2=交易日期 | C3=账户余额 | C4=收入金额 | C5=对方户名','native'),
  Block('s1r4','C1=0 | C2=20250101 | C3=100 | C4=100 | C5=客户甲','native')])
 result=deterministic_bank_statement(doc)
 assert result['records'][0]['fields']['in_amount']['value']=='100'
 assert result['records'][0]['fields']['out_amount']['value']=='0'
 assert result['meta']['account_name']['value']=='虚构测试企业'
 doc.blocks.append(Block('s1r5','C1=5 | C2=无法读取 | C3=95 | C4=0','native'))
 assert deterministic_bank_statement(doc) is None


def test_duplicate_import_skips_model_and_exports_immutable_evidence(tmp_path):
 calls=[]
 transport=model_transport()
 def handle(req):calls.append(req);return transport.handle_request(req)
 with TestClient(create_app(Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test'),httpx.MockTransport(handle))) as c:
  c.get('/local');payload='名称：测试公司\n统一社会信用代码：00000000000000000X\n注册资本：100万元'.encode()
  r=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','file_types':json.dumps(['M03','M03'])},files=[('files',('执照.txt',payload)),('files',('副本.txt',payload))]);assert r.status_code==202
  tid=r.json()['id'];task=await_task(c,tid)
  assert task['files'][1]['status']=='duplicate' and len(calls)==0
  generated=c.post(f'/api/v2/tasks/{tid}/confirm',json={'reviewed':True,'revision':0,'fields':{}});assert generated.status_code==200,generated.text
  evidence=c.get(f'/api/v2/tasks/{tid}/reports/1/evidence');before=evidence.content
  assert evidence.json()['mapping_receipt']['version'] and len(evidence.json()['sources'])==2
  revised=c.post(f'/api/v2/tasks/{tid}/files/0/classification',json={'type_id':'M03'});assert revised.status_code==202
  after=await_task(c,tid);assert after['files'][0]['reused_parse'] is True and len(calls)==0
  assert c.get(f'/api/v2/tasks/{tid}/reports/1/evidence').content==before


def test_per_file_type_contract_rejects_invalid_list(tmp_path):
 with TestClient(create_app(Settings(data_dir=tmp_path))) as c:
  c.get('/local')
  r=c.post('/api/v2/tasks',data={'company':'甲','amount_wan':'10','file_types':'["M999"]'},files={'files':('x.txt',b'x')})
  assert r.status_code==422


def test_empty_document_is_explicit_needs_review():
 class Client:
  async def model(self,*a,**k):raise AssertionError('must not call model')
 result=asyncio.run(extract_material(ParsedDocument('f','h','x.txt','local'),'M03',Client()))
 assert not result['coverage']['complete'] and result['status']=='needs_review'

@pytest.mark.parametrize('tid',[r['type_id'] for r in REGISTRY])
def test_each_type_extracts_validated_meta_and_records_without_yaml(tid):
 _,schema=schema_for(tid)
 meta={key:item(key,'张示例' if key in PERSON_NAME_FIELDS else '原文_'+str(n)) for n,key in enumerate(schema['meta'])}
 record={key:item(key,'李示例' if key in PERSON_NAME_FIELDS else '逐笔_'+str(n)) for n,key in enumerate(schema['records'])}
 content='\n'.join(i['evidence'] for i in [*meta.values(),*record.values()])
 class Client:
  async def model(self,*args,**kwargs):
   data={'meta':meta,'records':[record] if record else []}
   return {'documents':[data]} if tid in {'M18','M22','M39'} else data
 result=asyncio.run(extract_material(ParsedDocument('f','h','合成.txt','local',blocks=[Block('p1',content,'native',1)]),tid,Client()))
 assert result['coverage']['complete']
 assert set(schema['meta']+schema['records']) <= {i['field'] for i in result['fields']}
 assert all(i['value'] in i['evidence'] for i in result['fields'])


def test_mixed_asset_owners_only_write_confirmed_controller_record():
 t=fixture('M27');d=t['files'][-1]['extraction']
 foreign={'权利人':item('权利人','无关人员'),'资产名称':item('资产名称','不应填入的房产')}
 d['records'].append({'fields':foreign});d['fields'].extend(foreign.values())
 fields,_=compose_report(t)
 assert '不应填入的房产' not in fields['实际控制人主要资产明细']['value']
 assert foreign['资产名称'] in t['mapping_receipt']['files'][-1]['held_fields']


def test_multiline_narrative_has_real_word_breaks():
 content,_=render_template('puhui',{'报告字段':{'风险分析':'第一条\n第二条'}})
 d=Document(BytesIO(content))
 assert any(p.text=='第一条\n第二条' for table in d.tables for row in table.rows for cell in row.cells for p in cell.paragraphs)


def test_application_title_wins_over_historical_contract_mention():
 from ddservice.extraction import classify
 class Client:
  async def model(self,*a,**kw):raise AssertionError('title rule should resolve this')
 doc=ParsedDocument('a','b','贷款合同.pdf','local',blocks=[Block('p1','借款申请书\n申请人：甲公司\n申请金额100万元\n为偿还旧贷款合同借款金额200万元，贷款人为某银行。','native',1)])
 assert asyncio.run(classify(doc,Client()))=='M31'


def test_changed_template_rejected_before_wrong_positions_are_used(tmp_path,monkeypatch):
 source=Path('ddservice/assets/templates/puhui.docx');doc=Document(source)
 doc.add_paragraph('未经过位置验证的新模板');doc.save(tmp_path/'puhui.docx')
 monkeypatch.setenv('DD_TEMPLATE_DIR',str(tmp_path))
 with pytest.raises(ValueError,match='requires_position_verification'):
  render_template('puhui',{'报告字段':{}})


def test_replace_original_keeps_former_duplicate_as_independent_material(tmp_path):
 with TestClient(create_app(Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test'),model_transport())) as c:
  c.get('/local');content='名称：测试公司\n注册资本：100万元'.encode()
  accepted=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'},files=[('files',('原件.txt',content)),('files',('副本.txt',content))])
  tid=accepted.json()['id'];await_task(c,tid)
  r=c.post(f'/api/v2/tasks/{tid}/files/0/replace',files={'file':('新文件.txt',content+b'\nreplacement')});assert r.status_code==202
  t=await_task(c,tid);assert t['files'][1]['duplicate_of'] is None
  assert t['files'][1]['extraction']['fields']


@pytest.mark.parametrize('invalid',[{'status':'failed'},{'duplicate_of':'other'},{'role':'reference_output'},{'extraction':{'type_id':'M05','fields':[item('姓名','虚构张某')],'coverage':{'complete':False}}}])
def test_invalid_role_anchor_cannot_authorize_personal_assets(invalid):
 t=fixture('M27');t['files'][0].update(invalid)
 fields,_=compose_report(t)
 assert fields['实际控制人主要资产明细']['value']==''


def test_light_progress_and_review_response_keep_full_evidence_in_storage(tmp_path):
 with TestClient(create_app(Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test'),model_transport())) as c:
  c.get('/local')
  accepted=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'},files={'files':('原件.txt','名称：测试公司\n注册资本：100万元'.encode())})
  tid=accepted.json()['id'];await_task(c,tid)
  progress=c.get(f'/api/v2/tasks/{tid}?view=progress').json()
  assert progress['fields']=={} and 'extraction' not in progress['files'][0] and 'parsed' not in progress['files'][0]
  review=c.get(f'/api/v2/tasks/{tid}?view=review').json()
  assert review['fields'] and review['files'][0]['extraction']['fields'] and 'parsed' not in review['files'][0]
  full=c.get(f'/api/v2/tasks/{tid}').json()
  assert full['files'][0]['parsed']['blocks']


def test_narrative_does_not_erase_existing_scalar_fact():
 t=fixture('M35');second=fixture('M26')['files'][-1];second.update(id='other',name='其他经营资料.txt');t['files'].append(second)
 fields,_=compose_report(t)
 assert '合成值_主营业务' in fields['主要产品']['value']
 receipt=t['mapping_receipt']['files'][-1]
 assert receipt['routes'] or receipt['held_fields']  # Details remain traceable, not dumped into prose.


def test_regenerating_legacy_task_rebuilds_mapping_and_keeps_manual_changes(tmp_path):
 with TestClient(create_app(Settings(data_dir=tmp_path,model_base_url='http://model/v1',model_key='test'),model_transport())) as c:
  c.get('/local')
  accepted=c.post('/api/v2/tasks',data={'company':'测试公司','amount_wan':'100','type_id':'M03'},files={'files':('原件.txt','名称：测试公司\n注册资本：100万元'.encode())})
  tid=accepted.json()['id'];await_task(c,tid)
  first=c.post(f'/api/v2/tasks/{tid}/confirm',json={'reviewed':True,'revision':0,'fields':{'经营地址':'人工核对地址'}}).json()
  old_word=c.get(first['url']).content
  path=tmp_path/'tasks'/tid/'task.json';legacy=json.loads(path.read_text())
  legacy['fields']['授信金额']={'value':'999','source':'material','evidence':[]}
  legacy['fields']['all_high_keys']={'value':'旧占位','source':'material','evidence':[]}
  path.write_text(json.dumps(legacy,ensure_ascii=False))
  review=c.get(f'/api/v2/tasks/{tid}?view=review').json()
  assert review['fields']['授信金额']['value']=='' and 'all_high_keys' not in review['fields']
  assert review['fields']['经营地址']['value']=='人工核对地址'
  result=c.post(f'/api/v2/tasks/{tid}/confirm',json={'reviewed':True,'revision':1,'fields':{}})
  assert result.status_code==200,result.text
  evidence=c.get(result.json()['url']+'/evidence').json()
  assert evidence['fields']['授信金额']=='' and evidence['fields']['经营地址']=='人工核对地址'
  assert len(evidence['fill_plan'])==len(mapping_for('puhui'))
  assert c.get(first['url']).content==old_word
