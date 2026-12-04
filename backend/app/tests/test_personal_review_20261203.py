from pathlib import Path
import subprocess

from ddservice.extraction import personal_sub_review_needed
from ddservice.report_quality import compose_prose
from ddservice.workflow import apply_subject_checks


def item(field, value, block='p1'):
    return {'field': field, 'value': value, 'block_id': block, 'evidence': value, 'page': 1}


def test_controller_status_requires_same_person_and_rejects_conflicts():
    fields = {k: {'value': '', 'source': 'missing', 'evidence': []} for k in ('婚况', '主要家庭成员', '身份证号')}
    fields['实际控制人'] = {'value': '张甲', 'source': 'material', 'evidence': []}
    other = [item('男方姓名', '李乙'), item('女方姓名', '王丙')]
    household = [item('成员姓名', '张甲'), item('婚姻状况', '已婚')]
    other_household = [item('成员姓名', '王丙', 'p2'), item('婚姻状况', '未婚', 'p2')]
    scoped = [({'extraction': {'type_id': 'M09'}}, other),
              ({'extraction': {'type_id': 'M08'}}, household + other_household)]
    compose_prose({'company': '测试公司', 'amount_wan': 100, 'files': []}, fields, scoped)
    assert fields['婚况']['value'] == '已婚'
    assert any(e['value'] == '张甲' for e in fields['婚况']['evidence'])
    assert not fields['主要家庭成员']['value']
    fields['婚况'] = {'value': '', 'source': 'missing', 'evidence': []}
    scoped[1][1].append(item('婚姻状况', '离异'))
    warnings = compose_prose({'company': '测试公司', 'amount_wan': 100, 'files': []}, fields, scoped)
    assert not fields['婚况']['value'] and any('婚姻状况' in w for w in warnings)


def test_subdocument_review_only_flags_missing_core():
    data = {'type_id': 'MIX_PERSONAL', 'sub_extractions': [
        {'type_id': 'M05', 'fields': [item('姓名', '张甲'), item('公民身份号码', '123')], 'coverage': {'complete': True}, 'warnings': ['证件背面需核对']},
        {'type_id': 'M08', 'fields': [item('成员姓名', '张甲')], 'coverage': {'complete': True}, 'warnings': ['未提供户口簿首页']},
        {'type_id': 'M09', 'fields': [item('登记日期', '2002')], 'coverage': {'complete': True}},
    ]}
    assert personal_sub_review_needed(data) == ['结婚证']
    data['sub_extractions'][-1]['fields'] += [item('男方姓名', '张甲'), item('女方姓名', '李乙')]
    assert personal_sub_review_needed(data) == []


def test_guarantor_list_and_shareholder_only_establish_related_status():
    def f(kind, fields, records=None):
        return {'name': kind, 'status': 'extracted', 'extraction': {'type_id': kind, 'fields': fields, 'records': records or [], 'coverage': {'complete': True}}}
    application = f('M31', [item('客户名称', '测试公司'), item('实际控制人', '张甲')])
    guarantee = f('M29', [item('担保人或反担保人', '李乙、王丙')])
    shareholder = f('M04', [item('股东名称', '赵丁')], [{'fields': {'股东名称': item('股东名称', '赵丁')}}])
    others = [f('M05', [item('姓名', n)]) for n in ('李乙', '王丙', '赵丁', '陌生人')]
    t = {'company': '测试公司', 'files': [dict(id=str(i), **v) for i, v in enumerate([application, guarantee, shareholder, *others])]}
    apply_subject_checks(t)
    assert [v['subject_check']['status'] for v in t['files'][3:]] == ['related', 'related', 'related', 'unverified']
    from ddservice.material_routes import controller_names
    assert controller_names(t) == {'张甲'}


def test_frontend_sub_review_badge_and_exclusion():
    frontend = Path(__file__).resolve().parents[2].parent / 'frontend' / 'public' / 'js' / 'api.js'
    script = '''(async () => {
      const a = await import('file://' + process.argv[1]);
      for (const key of ['extraction', 'extraction_summary']) {
        const f = {status:'needs_review', [key]:{type_id:'MIX_PERSONAL',field_count:3,sub_review_needed:['结婚证']}, extraction_coverage:{complete:true},subject_check:{status:'related'}};
        if (!a.isFileDoubtful(f) || a.fileStatusMeta(f).label !== '部分待核·结婚证' || !a.describeFileFailure(f).includes('人工核对')) throw Error('missing review badge');
        f.excluded = true;
        if (a.isFileDoubtful(f)) throw Error('excluded');
      }
    })();'''
    subprocess.run(['node', '-e', script, str(frontend)], check=True)
