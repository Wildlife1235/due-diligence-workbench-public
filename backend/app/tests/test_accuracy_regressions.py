import asyncio
import subprocess
from pathlib import Path

import pytest

from ddservice.contracts import Block, ParsedDocument
from ddservice.extraction import classify
from ddservice.fixed_form_readers import read_fixed_form
from ddservice.material_routes import compose_report
from ddservice.report_quality import compose_prose
from ddservice.structured_readers import payroll_table
from ddservice.workflow import apply_subject_checks, refresh_report_fields


def item(field, value):
    return {'field': field, 'value': value, 'evidence': f'{field}：{value}', 'block_id': 'p', 'page': 1}


def file(fid, tid, fields, name='材料.txt', text=''):
    return {'id': fid, 'name': name, 'status': 'extracted', 'parsed': {'blocks': [{'block_id': 'p', 'page': 1, 'text': text}]},
            'extraction': {'type_id': tid, 'fields': fields, 'records': [], 'coverage': {'complete': True}}}


def task(files):
    return {'company': '测试有限公司', 'amount_wan': '100', 'template': 'puhui', 'files': files}


def test_application_prefix_does_not_hide_borrower_request_and_approval_does_not_override():
    app = file('1', 'M31', [item('申请人或借款人','测试有限公司'), item('申请事项','流动资金贷款'),
                              item('期限','12个月'), item('用途','采购'), item('担保方式','保证担保'), item('资料名称','借款申请书')],
               'M31_授信申请与审批材料__借款申请书__test.jpg', '借款申请书')
    approval = file('2','M31',[item('申请人或借款人','测试有限公司'),item('期限','36个月'),item('用途','其他'),item('资料名称','授信审批表')],
                    'M31_授信申请与审批材料__授信审批表__test.jpg')
    fields,_=compose_report(task([app,approval]))
    assert [fields[k]['value'] for k in ('申请产品','期限_借款人申请','授信用途_借款人申请','担保方式_借款人申请')]==['流动资金贷款','12个月','采购','保证担保']


def test_entry_form_with_id_mention_classifies_before_identity():
    text='客户信息 法定代表人证件类型：居民身份证 产品名称 '+('请输入 请选择 '*5)+'\n身份证号：11010119900101001X'
    doc=ParsedDocument('1','h','表.pdf','local',blocks=[Block('p',text,'ocr',1)])
    assert asyncio.run(classify(doc,None))=='M31'
    doc.blocks[0].text='中华人民共和国居民身份证\n姓名 张三\n公民身份号码 11010119900101001X'
    assert asyncio.run(classify(doc,None))=='M05'


def test_id_name_backwards_fallback_keeps_full_evidence_and_rejects_labels():
    text='居民身份证\n张小明\n姓名\n别女民族汉\n出生1990年'
    doc=ParsedDocument('1','h','证件.jpg','local',blocks=[Block('p',text,'ocr',1)])
    result=read_fixed_form(doc,'M05'); name=next(x for x in result['fields'] if x['field']=='姓名')
    assert name['value']=='张小明' and name['evidence']=='张小明\n姓名\n别女民族汉'
    assert text[name['evidence_start']:name['evidence_end']]==name['evidence']
    doc.blocks[0].text='居民身份证\n性别女\n姓名\n别女民族汉'
    result=read_fixed_form(doc,'M05')
    assert result is None or not any(x['field']=='姓名' for x in result['fields'])


def test_subject_checks_supplement_before_relationships_and_diligence():
    app=file('1','M31',[item('申请人或借款人','测试有限公司'),item('资料名称','借款申请书')],text='借款申请书 测试有限公司 实际控制人张小明及其配偶李小红，')
    identity=file('2','M05',[item('姓名','张小明')])
    household=file('3','M08',[item('户主','张小明')])
    marriage=file('4','M09',[item('男方姓名','张小明'),item('女方姓名','李小红')])
    t=task([app,identity,household,marriage]);apply_subject_checks(t);refresh_report_fields(t)
    assert [f['subject_check']['status'] for f in (identity,household,marriage)]==['related']*3
    assert any(x['field']=='实际控制人' and x['value']=='张小明' for x in app['extraction']['fields'])
    assert next(r for r in t['diligence']['requirements'] if r['id']=='controller_identity')['status']=='complete'


def test_pdf_payroll_title_subject_latest_period_count_and_ambiguous_title():
    text='测试有限公司2025年10月份工资发放明细表\n姓名 | 应发工资\n张三 | 100\n李四 | 200'
    doc=ParsedDocument('1','h','工资.pdf','local',blocks=[Block('p',text,'native_pdf',1)])
    data=payroll_table(doc);assert data['meta']['企业名称']['value']=='测试有限公司'
    assert data['meta']['企业名称']['evidence']==text.splitlines()[0]
    f=file('1','M36',[],text=text);f['extraction']=data;t=task([f]);apply_subject_checks(t)
    assert f['subject_check']['status']=='borrower'
    assert compose_report(t)[0]['员工人数']['value']=='2'
    doc.blocks[0].text='测试有限公司\n其他有限公司2025年10月份工资表\n姓名 | 应发工资\n张三 | 100'
    assert '企业名称' not in payroll_table(doc)['meta']


@pytest.mark.parametrize('address,source,value',[('测试市示例路1号','material','测试市示例路1号'),('测试市其他路2号','conflict','')])
def test_address_prefix_combines_but_other_addresses_conflict(address,source,value):
    a=file('1','M03',[item('申请人名称','测试有限公司'),item('经营地址','测试市示例路')])
    b=file('2','M04',[item('公司名称','测试有限公司'),item('住所',address)])
    result=compose_report(task([a,b]))[0]['经营地址']
    assert result['source']==source and result['value']==value and len(result['evidence'])==2


def test_ratio_format_in_prose():
    vals={'资产总计（本期）':'100','负债合计（本期）':'50','流动资产合计（本期）':'80','流动负债合计（本期）':'40','存货（本期）':'16'}
    fields={k:{'value':v,'source':'material','evidence':[]} for k,v in vals.items()}
    fields.update({k:{'value':'','source':'missing','evidence':[]} for k in ('资产负债率','流动比率','速动比率')})
    compose_prose(task([]),fields,[])
    assert [fields[k]['value'] for k in ('资产负债率','流动比率','速动比率')]==['50.00%','2.00','1.60']


def frontend_source(relative):
    root=Path(__file__).resolve().parents[3]
    candidates=[root/'frontend/public'/relative, root/'frontend/public'/relative]
    return next((p for p in candidates if p.is_file()),candidates[0])


def test_frontend_complete_requirement_renders_satisfied():
    source=frontend_source('app.js')
    if not source.is_file():pytest.skip('frontend app.js is not included in this backend package')
    script=r'''const fs=require('fs'),vm=require('vm');
const code=fs.readFileSync(process.argv[1],'utf8').match(/function renderDiligenceDisclosures\(\) \{[\s\S]*?\n\}\n\nfunction renderStep3/)[0].replace(/\n\nfunction renderStep3$/, '');
const box={};const ctx={state:{task:{diligence:{requirements:[{status:'complete',label:'已完成'},{status:'missing',label:'缺失'}]}}},$:()=>box,escapeHtml:x=>x};vm.runInNewContext(code+'\nrenderDiligenceDisclosures()',ctx);
if(!box.innerHTML.includes('✓ 已满足')||!box.innerHTML.includes('待补充'))process.exit(1);'''
    subprocess.run(['node','-e',script,str(source)],check=True)


def test_frontend_queue_pins_failed_and_partial_above_completed():
    app_source=frontend_source('app.js')
    api_source=frontend_source('js/api.js')
    if not app_source.is_file() or not api_source.is_file():
        pytest.skip('frontend sources are not included in this backend package')
    script=r'''const fs=require('fs'),vm=require('vm');
(async () => {
  const api = await import('file://' + process.argv[2]);
  const appCode = fs.readFileSync(process.argv[1], 'utf8');
  const sortBlock = appCode.match(/const ACTIVE_RUNNING_STATES[\s\S]*?\n\}\n\nfunction renderStep2FileQueue/)[0]
    .replace(/\n\nfunction renderStep2FileQueue$/, '');
  const ctx = {
    isFileFailed: api.isFileFailed,
    isFilePartial: api.isFilePartial,
    isFileDoubtful: api.isFileDoubtful,
    isFileAbnormal: api.isFileAbnormal,
    Set, Date,
  };
  vm.runInNewContext(sortBlock + '\nsortQueue = sortServerFilesForDynamicQueue;', ctx);
  const files = [
    { id: 'ok1', status: 'needs_review', extraction_summary: { field_count: 6 }, extraction_coverage: { complete: true } },
    { id: 'partial1', status: 'needs_review', extraction_summary: { field_count: 76 }, extraction_coverage: { total_chunks: 3, completed_chunks: 2, complete: false } },
    { id: 'ok2', status: 'extracted', extraction_summary: { field_count: 10 }, extraction_coverage: { complete: true } },
    { id: 'fail1', status: 'needs_review', extraction_summary: { field_count: 0 }, extraction_coverage: { complete: true } },
  ];
  const ordered = ctx.sortQueue(files).map((f) => f.id);
  if (JSON.stringify(ordered) !== JSON.stringify(['fail1', 'partial1', 'ok1', 'ok2'])) {
    console.error('unexpected order:', ordered);
    process.exit(1);
  }
  const msg = api.describeFileFailure(files[1]);
  if (!msg.includes('2/3') || !msg.includes('重试')) {
    console.error('unexpected partial reason:', msg);
    process.exit(1);
  }
})();'''
    subprocess.run(['node','-e',script,str(app_source),str(api_source)],check=True)


def test_auto_applied_model_supplement_clears_stale_missing_warning():
    import json, httpx
    from ddservice.clients import Clients
    from ddservice.config import Settings
    from ddservice.extraction import extract_material
    text = '营业执照\n统一社会信用代码：91360702MA39TPMA9B\n法定代表人：李明\n星辰商贸经营部'
    doc = ParsedDocument('f1', 'sha1', '执照.jpg', 'local', blocks=[Block('b1', text, 'rapidocr', 1)])
    answer = {'fields': [{'field': '申请人名称', 'value': '星辰商贸经营部', 'evidence': '星辰商贸经营部', 'block_id': 'b1'}]}
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(answer)}}]}))
    settings = Settings(model_base_url='http://model/v1', model_key='test', auto_apply_model_candidates=True)
    async def run():
        c = Clients(settings, transport)
        try:
            return await extract_material(doc, 'M03', c, strategy='selective')
        finally:
            await c.close()
    res = asyncio.run(run())
    assert res['model_requests'] == 1
    assert any(x['field'] == '申请人名称' and x['value'] == '星辰商贸经营部' for x in res['fields'])
    assert not any('关键字段未取得明确原文' in w for w in res['warnings'])
    assert any('模型补抽字段直接填入' in w for w in res['warnings'])


def test_frontend_spotlight_banner_dedupes_and_uses_info_style_for_recognized():
    app_source=frontend_source('app.js')
    api_source=frontend_source('js/api.js')
    if not app_source.is_file() or not api_source.is_file():
        pytest.skip('frontend sources are not included in this backend package')
    script=r'''const fs=require('fs'),vm=require('vm');
(async () => {
  const api = await import('file://' + process.argv[2]);
  const appCode = fs.readFileSync(process.argv[1], 'utf8');
  const start = appCode.indexOf('  const warnings = file.extraction?.warnings || [];');
  const end = appCode.indexOf('  if (tableWrapEl && tbodyEl) {', start);
  const snippet = appCode.slice(start, end);
  const normalize = appCode.slice(appCode.indexOf('const GENERIC_EMPTY_REASON'), appCode.indexOf('function isStructuralFailure('));
  function runCase(file) {
    const classes = new Set();
    const warnEl = {
      innerHTML: '',
      classList: {
        add: (c) => classes.add(c),
        remove: (c) => classes.delete(c),
        toggle: (c, force) => (force ? classes.add(c) : classes.delete(c)),
      },
    };
    const ctx = {
      file, warnEl, failed: api.isFileFailed(file),
      isFilePartial: api.isFilePartial,
      isUnreadableOriginal: api.isUnreadableOriginal,
      describeFileFailure: api.describeFileFailure,
      escapeHtml: (s) => String(s),
      interfaceText: (s) => s, businessError: (s) => s,
      Map, Set, Array, String,
    };
    vm.runInNewContext(normalize + "\n" + snippet, ctx);
    return { html: warnEl.innerHTML, classes };
  }
  const inv = {
    status: 'needs_review',
    extraction_coverage: { complete: true },
    extraction: {
      fields: [{ field: '价税合计', value: '100' }],
      warnings: [
        '原文证据不匹配，已拒绝字段：货物或服务名称',
        '原文证据不匹配，已拒绝字段：货物或服务名称',
        '原文证据不匹配，已拒绝字段：发票类型',
      ],
    },
  };
  const r1 = runCase(inv);
  if (!r1.classes.has('is-info') || !r1.html.includes('已自动过滤 3 项') || !r1.html.includes('货物或服务名称×2')) {
    console.error('recognized invoice failed:', r1.html, [...r1.classes]);
    process.exit(1);
  }
  const lic = {
    status: 'needs_review',
    extraction_coverage: { complete: true },
    extraction: {
      fields: [{ field: '申请人名称', value: '测试公司' }],
      warnings: [
        '证件关键字段未取得明确原文，需核对或按需使用模型补抽',
        '已将有原文依据的模型补抽字段直接填入报告草稿，供审稿页核对修改',
      ],
    },
  };
  const r2 = runCase(lic);
  if (!r2.classes.has('is-info') || r2.html.includes('关键字段未取得明确原文') || !r2.html.includes('模型补抽字段直接填入')) {
    console.error('recognized license failed:', r2.html, [...r2.classes]);
    process.exit(1);
  }
  const fail = {
    status: 'needs_review',
    extraction_coverage: { complete: true },
    extraction: { fields: [], warnings: ['空白录入表单'] },
  };
  const r3 = runCase(fail);
  if (r3.classes.has('is-info') || !r3.html.includes('未提取出有效字段')) {
    console.error('failed file should stay red:', r3.html, [...r3.classes]);
    process.exit(1);
  }
})();'''
    subprocess.run(['node','-e',script,str(app_source),str(api_source)],check=True)
