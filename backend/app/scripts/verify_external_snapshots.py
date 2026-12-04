"""只读复核最新完整批次。运行 python -B app/scripts/verify_external_snapshots.py。"""
import asyncio
import json
import re
import sys
from collections import Counter
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

APP = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(APP))

from ddservice.config import Settings
from ddservice.external_data import DIFY_MODULES, ExternalData, current_receipt
from ddservice.fixed_form_readers import reread_cached_form
from ddservice.report_provenance import source_manifest
from ddservice.template_report import mapping_for, render_template
from ddservice.workflow import apply_subject_checks, clean_report, refresh_report_fields

CASES = {
    '江西昱林工程项目管理有限公司': ('昱林', 'puhui'),
    '江西村花觉晓餐饮管理有限公司': ('村花觉晓', 'puhui'),
    '江西网顿科技有限公司': ('网顿', 'template3'),
    '赣州金瑞广告装饰有限公司': ('金瑞', 'puhui'),
    '江西**科技有限公司': ('脱敏一', 'template3'),
}
CREDIT_FIELD = '借款人征信情况及不良记录'
AFFILIATE = '与借款人有实质经营的关联企业客户名称'
TRADE = '主要上下游（前五大上下游客户名称）'
SENTINELS = ('WB无挡板数据', '情况情况', '经外数查询，无')


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def snapshots():
    """按已完成且解析齐备的最大批次选取，同规模优先本次任务完成时间。"""
    selected = {}
    for path in (APP.parent / 'local_run_data' / 'tasks').glob('*/task.json'):
        task = json.loads(path.read_bytes())
        company = task.get('company')
        if company not in CASES or task.get('status') not in {'review', 'generated'}:
            continue
        files = task.get('files', [])
        parsed = sum(bool((f.get('parsed') or {}).get('blocks')) for f in files)
        score = (parsed, len(files), task.get('completed_at') or task['created_at'], path.parent.name)
        if company not in selected or score > selected[company][0]:
            selected[company] = (score, path)
    require(selected.keys() == CASES.keys(), '缺少待验收的公司批次')
    return {name: selected[name][1] for name in CASES}


def reread_forms(task):
    count = Counter()
    for file in task['files']:
        kind = (file.get('extraction') or {}).get('type_id')
        if (kind not in {'M03', 'M09'} or file.get('status') not in {'extracted', 'needs_review'}
                or file.get('role') == 'reference_output' or file.get('duplicate_of') is not None):
            continue
        cached = file.get('parsed') or {}
        if not cached.get('blocks'):
            continue
        fixed = reread_cached_form(file)
        count[kind] += 1
        if fixed:
            file['extraction'] = fixed
            file['status'] = fixed['status']
    return count


def report_values(task):
    return {k: str(task['fields'][k].get('value') or '').strip() for k in mapping_for(task['template'])}


def word_text(content):
    namespace = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    with ZipFile(BytesIO(content)) as archive:
        parts = []
        for name in archive.namelist():
            if re.fullmatch(r'word/(document|header\d+|footer\d+|footnotes|endnotes)\.xml', name):
                xml = ElementTree.fromstring(archive.read(name))
                parts.extend(''.join(t.text or '' for t in p.iter(namespace + 't'))
                             for p in xml.iter(namespace + 'p'))
    return '\n'.join(parts)


def check_gold(task, before, records):
    effective = {k for k, rec in records.items() if rec['status'] == 'success'}
    require(effective == {'basic', 'suppliers'}, '金瑞有效模块应仅为基本信息、供应商')
    require(all(rec['status'] == 'no_data' for k, rec in records.items() if k not in effective),
            '金瑞空模块应标记为 no_data')
    fields = task['fields']
    values = report_values(task)
    existing = [k for k in ('申请人名称', '统一社会信用代码', '法人代表', '注册资本', '成立时间') if before.get(k)]
    require('统一社会信用代码' in existing and all(before[k] == values[k] for k in existing), '金瑞原件值未获保留')
    require(any(e.get('file_id') == 'external-data' and e.get('locator', '').startswith('基本信息')
                for row in fields.values() for e in row.get('evidence', [])),
            '金瑞基本信息未实际回填')
    all_values = '\n'.join(values.values())
    require(values['经营模式'].startswith(before['经营模式']) and
            any(e.get('file_id') == 'external-data' for e in fields['经营模式']['evidence']),
            '金瑞经营说明或供应商证据未保留')
    for row in records['suppliers']['data']['供应商']:
        require(row['供应商名称'] in all_values, '金瑞供应商明细未落槽')
    require(not any('%' in name for name in records['basic']['data']['主要股东']), '金瑞股东名称留有尾部比例')
    serialized_fields = json.dumps(fields, ensure_ascii=False)
    require(not any(s in serialized_fields for s in SENTINELS), '金瑞报告字段或证据出现哨兵')
    receipt = current_receipt(task)
    sources = source_manifest(task['files'])
    sources.append({'id': 'external-data', 'name': '外数查询凭证.json', 'path': 'sources/外数查询凭证.json'})
    snapshot = {'fields': values, 'fill_plan': [{'field': k, **fields[k]} for k in values],
                'sources': sources, 'external_data': receipt, 'credit_assessment': task['credit_assessment'],
                'diligence': task['diligence'], 'loan_type': task.get('loan_type', '')}
    clean, _ = clean_report(task['template'], snapshot)
    traced, _ = render_template(task['template'], {'报告字段': values, '字段状态': fields, '来源文件': sources,
                                '尽调材料状态': task['diligence'], '贷款类型': snapshot['loan_type'],
                                '授信建议': task['credit_assessment'], '外数查询': receipt})
    for label, content in [('业务版', clean), ('溯源版', traced)]:
        body = word_text(content)
        require(all(row['供应商名称'] in body for row in records['suppliers']['data']['供应商']), 'Word 缺少供应商')
        counts = [body.count(s) for s in SENTINELS]
        appendix = '附件：外数查询记录' in body
        print(f'  金瑞{label} Word：三种哨兵计数 {counts}，外数附件{"存在" if appendix else "缺失"}')
        require(not any(counts) and appendix, f'金瑞{label} Word 验收失败')


def check_scenario(label, task, before, records):
    fields = task['fields']
    values = report_values(task)
    if label == '金瑞':
        check_gold(task, before, records)
        return
    require(all(r['status'] == 'success' for r in records.values()), '有模块未完整返回')
    personal_targets = [k for k in fields if k.startswith('实际控制人') and
                        any(w in k for w in ('负债', '征信', '对外担保'))]
    require(any(fields[k].get('source') == 'external' for k in personal_targets), '个人征信未实际回填')
    if label == '昱林':
        require(all(fields[AFFILIATE + s]['source'] == 'external' for s in ('', '1')), '关联企业未实际回填')
        require(fields[CREDIT_FIELD]['source'] == 'external', '企业征信未实际回填')
        text = '\n'.join(v for k, v in values.items() if fields[k]['source'] == 'external')
        for module, rows, name in [('suppliers', '供应商', '供应商名称'), ('customers', '客户', '客户名')]:
            require(all(row[name] in text for row in records[module]['data'][rows]), '上下游未实际回填')
    elif label == '村花觉晓':
        names = {f['name'].split('_', 1)[0] for f in task['files'] if
                 (f.get('extraction') or {}).get('type_id') == 'M03' and
                 (f.get('subject_check') or {}).get('status') == 'borrower'}
        require({'076', '123'} <= names, '两份营业执照主体未解阻')
        require(any(row.get('material_type') == 'M21' and row.get('field') == '未结清信贷笔数'
                    and row.get('value') == '6笔' and row.get('page') == 2
                    for row in fields[CREDIT_FIELD]['evidence']), '没有可定位的本地 M21 企业征信页证据')
        require(before[CREDIT_FIELD] == values[CREDIT_FIELD] and
                re.search(r'(?:共|信贷)[^\d]{0,24}6\s*笔', values[CREDIT_FIELD]), '未保留本地6笔口径')
        require('未结清信贷7笔' in records['credit']['data'][CREDIT_FIELD], '未返回同期模拟7笔口径')
        require(any(CREDIT_FIELD in w and '6笔' in w and '7笔' in w and '外数' in w for w in task['warnings']), '缺少征信栏位的双源比对告警')
        print('  村花觉晓：本地 M21 为6笔，模拟外数7笔，已保留原件并告警')
    elif label == '网顿':
        for suffix, row in zip(('', '1', '3'), records['affiliates']['data'], strict=True):
            require(row['关联企业名称'] in values[AFFILIATE + suffix], '关联企业未按真实槽位顺序写入')
        text = values[TRADE]
        for module, rows, name in [('suppliers', '供应商', '供应商名称'), ('customers', '客户', '客户名')]:
            entries = records[module]['data'][rows]
            require(len(entries) == 5 and all(row[name] in text for row in entries), '前五大上下游未写满')
        require('2025年' in text and '{' not in text, '上下游未生成可读中文摘要')
    elif label == '脱敏一':
        note = json.dumps(list(records.values()), ensure_ascii=False)
        require('原件已脱敏' in note, '未标识本地模拟通道')
        require('未结' in records['credit']['data']['借款人涉诉情况'], '缺少模拟涉诉事件')
        require(task['credit_assessment']['status'] == 'risk_review' and
                any('外数' in risk for risk in task['credit_assessment']['risks']), '未触发模拟外数风险提示')


async def verify():
    adapter = ExternalData(Settings(profile='local', external_enabled=True, external_provider='dify_mock'), clients=None)
    failures = []
    for company, path in snapshots().items():
        task = json.loads(path.read_bytes())
        label, template = CASES[company]
        require(template == task['template'], f'{label}快照模板错误')
        # Drop only the in-memory receipt. Keep locally reviewed values and apply the same field refresh on both sides.
        task.pop('external_data', None)
        saved_count = sum(bool(value) for value in report_values(task).values())
        counts = reread_forms(task)
        apply_subject_checks(task)
        refresh_report_fields(task)
        before = report_values(task)
        task['external_data'] = await adapter.query(task)
        refresh_report_fields(task)
        after = report_values(task)
        records = {r['key']: r for r in task['external_data']['results']}
        filled_before, filled_after = sum(map(bool, before.values())), sum(map(bool, after.values()))
        slots = [k for k, v in after.items() if v and v != before[k] and any(
            e.get('file_id') == 'external-data' for e in task['fields'][k].get('evidence', []))]
        print(f'{label} {path.parent.name[:8]} {template}：M03/M09 重读 {counts["M03"]}/{counts["M09"]}，'
              f'历史已填 {saved_count}，已填 {filled_before} → {filled_after}（{filled_after - filled_before:+d}）')
        corroborated = [k for k, v in after.items() if v and v == before[k] and any(
            e.get('file_id') == 'external-data' for e in task['fields'][k].get('evidence', []))]
        print('  外数落槽：' + ('、'.join(slots) or '无'))
        print('  同值补证：' + ('、'.join(corroborated) or '无'))
        try:
            require(set(records) == set(DIFY_MODULES) and all(r['status'] in {'success','no_data'} for r in records.values()),
                    '模块出现阻断或错误：' + '、'.join(f'{k}={r["status"]}' for k,r in records.items() if r['status'] not in {'success','no_data'}))
            require(filled_after >= filled_before and slots, '外数未带来可定位的报告写入')
            check_scenario(label, task, before, records)
        except AssertionError as error:
            failures.append(f'{label}：{error}')
    if failures:
        raise SystemExit('\n'.join(failures))
    print('五家公司内存验收通过。')


if __name__ == '__main__':
    asyncio.run(verify())
