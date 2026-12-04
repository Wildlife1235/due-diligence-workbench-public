"""AgentMate contracts transcribed from intranet nodes and 2026-09-24 diagnostics.

No mock customer data, direct ESB calls, or automatic historical-year fallback.
Personal HTTP9 has no verified request contract and therefore remains disabled.
"""
from .report_appendix import add_appendix_heading
import asyncio
from decimal import Decimal
from datetime import datetime, timezone
import hashlib
import json
import re
from pathlib import Path

from .contracts import CapabilityError
from .report_logic import subject_key

LABELS = json.loads((Path(__file__).with_name('assets')/'external_labels.json').read_text())


def translated(key, value):
    """Translate keys only; never replace substrings inside company names/values."""
    labels = LABELS.get(key, {})
    if isinstance(value, dict):
        out = {}
        for k,v in value.items():
            label = labels.get(k,k)
            if label in out:label += '（'+k+'）'
            out[label] = translated(key,v)
        return out
    if isinstance(value, list):
        return [translated(key, v) for v in value]
    return value

ROUTES = {
    'basic': ('企业基本信息', 'SV_TYCOO_QYJBXXOO', 'NEDS0002'),
    'equity': ('股权结构', 'SV_TYCOO_GQJGTOOO', '13'),
    'penetration': ('股权穿透', 'SV_TYCOO_GQCTTOOO', 't812005'),
    'changes': ('股权变更', 'SV_TYCOO_GQBGOOOO', 't812005'),
    'suppliers': ('供应商', 'SV_TYCOO_GYSOOOOO', 't812005'),
    'customers': ('客户', 'SV_TYCOO_KHOOOOOO', 't812005'),
    'credit': ('企业征信', 'SV_RHZXO_QYDBCXQQ', 'NEDS0001'),
}
STATUS_LABELS = {
    'disabled': '本地未启用内网查询', 'blocked': '主体信息待核对',
    'success': '取得数据，待业务核对', 'no_data': '返回为空，不能据此排除风险',
    'business_error': '接口业务失败', 'transport_error': '服务不可达或HTTP失败',
    'schema_error': '响应服务或数据结构不匹配', 'pending': '已受理，结果待返回',
    'contract_missing': '请求契约待补充', 'stale': '主体信息已变更，需重新查询',
    'submission_unknown':'查询尝试已记录，结果未知；禁止自动重复收费查询',
}


def stamp():
    return datetime.now(timezone.utc).isoformat()


CREDIT_CODE = re.compile(r'[0-9A-HJ-NPQRTUWXY]{18}')
CODE_FIELDS = {'统一社会信用代码', '社会统一信用代码', '信用代码'}
NAME_FIELDS = {'申请人名称', '公司名称', '企业名称'}
MISSING_CODE = '未取得唯一且与借款人匹配的营业执照信用代码'
DEMO_NOTE = '原件已脱敏，当前仅走本地模拟演示（内网生产将强制拦截）'
PERSON_WARNING = '个人征信尚未完成实控人身份核验，未自动回填'
PERSON_ID = re.compile(r'[0-9]{17}[0-9Xx]')


def query_identity(task):
    company = task.get('company', '').strip()
    codes, corroborated = set(), set()
    conflict = invalid_code = False
    for file in task.get('files', []):
        data = file.get('extraction') or {}
        if (data.get('type_id') != 'M03' or file.get('excluded') or file.get('role') == 'reference_output'
                or file.get('duplicate_of') is not None
                or file.get('status') not in {'extracted', 'needs_review'}
                or (file.get('subject_check') or {}).get('status') != 'borrower'):
            continue
        names, valid = set(), set()
        for item in data.get('fields', []):
            value = str(item.get('value') or '').strip()
            if item.get('field') in NAME_FIELDS and value:
                names.add(subject_key(value))
            if item.get('field') in CODE_FIELDS and value:
                if CREDIT_CODE.fullmatch(value.upper()):
                    valid.add(value.upper())
                elif not re.search(r'[*＊×]', value):
                    invalid_code = True
        codes.update(valid)
        has_conflict = bool(names and names != {subject_key(company)})
        for entry in data.get('conflicts', []):
            field = entry.get('field')
            if field not in NAME_FIELDS | CODE_FIELDS:
                continue
            raw = (row.get('value') if isinstance(row, dict) else row for row in entry.get('values') or [])
            distinct = {subject_key(value).upper() for value in raw if value}
            if field in CODE_FIELDS:
                distinct = {value for value in distinct if CREDIT_CODE.fullmatch(value)}
            has_conflict |= len(distinct) > 1
        conflict |= has_conflict
        if not data.get('conflicts') and names == {subject_key(company)} and len(valid) == 1:
            corroborated.update(valid)
    if len(codes) > 1 or (conflict and not corroborated):
        return company, '', '营业执照主体字段存在不同原文值，请先核对原文'
    if not codes and invalid_code:
        return company, '', '营业执照信用代码格式不正确，请核对原文'
    if not company or not codes:
        return company, '', MISSING_CODE
    return company, next(iter(codes)), ''


def verified_per_number(task) -> tuple[str, str]:
    """Pair names with the ID on the same card or the same spouse's record."""
    from .material_routes import controller_names
    controllers = controller_names(task)
    candidates = set()
    for file in task.get('files', []):
        data = file.get('extraction') or {}
        kind = data.get('type_id')
        if (kind not in {'M05', 'M09'} or file.get('excluded') or file.get('role') == 'reference_output'
                or file.get('duplicate_of') is not None or file.get('status') not in {'extracted', 'needs_review'}
                or data.get('coverage', {}).get('complete') is False or data.get('multiple_identities')):
            continue
        roles = [('姓名', {'公民身份号码', '证件号码', '身份证号码', '身份证号'})] if kind == 'M05' else [
            (side + '方姓名', {side + '方' + key for key in ('证件号码', '身份证号码', '身份证号')})
            for side in ('男', '女')]
        rows = data.get('fields', [])
        for name_key, id_keys in roles:
            names = {subject_key(i.get('value')) for i in rows if i.get('field') == name_key and i.get('value')}
            if not names.intersection(controllers):
                continue
            ids = {str(i.get('value', '')).strip().upper() for i in rows if i.get('field') in id_keys}
            ids = {value for value in ids if PERSON_ID.fullmatch(value)}
            if len(names) != 1 or len(ids) > 1 or any(
                    c.get('field') in id_keys | {name_key} for c in data.get('conflicts', [])):
                return '', ''
            if ids:
                name, number = next(iter(names)), next(iter(ids))
                # Never join two separate people across records in a packet.
                if data.get('records') and not any(
                        subject_key(fields.get(name_key, {}).get('value')) == name and
                        any(str(fields.get(k, {}).get('value', '')).strip().upper() == number for k in id_keys)
                        for record in data['records'] for fields in [record.get('fields', {})]):
                    continue
                candidates.add((number, name))
    return next(iter(candidates)) if len(candidates) == 1 else ('', '')


def personal_credit_allowed(receipt, data):
    if receipt.get('mode') != 'dify_mock' and receipt.get('per_number_verified') is not True:
        return False
    if not isinstance(data, dict):
        return False
    keys = {'姓名', '被查询人姓名', '被查询人', '人员姓名', '实控人姓名', '实际控制人姓名', '个人姓名',
            '客户姓名', '当事人姓名', 'personName', 'perName', 'name'}
    names = {subject_key(v) for k, v in data.items() if k in keys and v}
    return not names or names == {subject_key(receipt.get('verified_person_name'))}


def redact_person_numbers(value, submitted='', company_code=''):
    """The workflow may echo its request in a free-text field or a JSON scalar."""
    if isinstance(value, dict):
        return {redact_person_numbers(k, submitted): (
                    v if k in CODE_FIELDS and v == company_code else redact_person_numbers(v, submitted, company_code))
                for k, v in value.items()}
    if isinstance(value, list):
        return [redact_person_numbers(v, submitted, company_code) for v in value]
    if isinstance(value, str):
        if submitted:
            value = re.sub(re.escape(submitted), '【证件号已脱敏】', value, flags=re.I)
        return re.sub(r'(?<![0-9A-Z])[0-9]{17}[0-9Xx](?![0-9A-Z])', '【证件号已脱敏】', value)
    if isinstance(value, int) and PERSON_ID.fullmatch(str(value)):
        return '【证件号已脱敏】'
    return value


def identity_hash(company, code):
    return hashlib.sha256(json.dumps([subject_key(company), code], ensure_ascii=False).encode()).hexdigest()


def request_body(svc, program, params):
    return {'depNo': '08', 'svcNo': svc, 'serviceCode': '50120002',
            'sceneId': '09', 'programId': program, 'params': params}


def response_payload(body, svc):
    """HTTP200 is checked by Clients; business code and route are checked here."""
    if body.get('code') not in (200, '200'):
        return 'business_error', None
    data = body.get('data')
    if data is None:
        return 'no_data', None
    if not isinstance(data, dict) or not isinstance(data.get('responseList'), list):
        return 'schema_error', None
    rows = data['responseList']
    if not rows:
        return 'no_data', None
    expected = svc.removeprefix('SV_')
    # Never select the first/last unrelated response silently.
    if len(rows) != 1 or not isinstance(rows[0], dict) or rows[0].get('respName') != expected:
        return 'schema_error', None
    val = rows[0].get('respVal')
    if not isinstance(val, dict) or not isinstance(val.get('appBody'), dict):
        return 'schema_error', None
    payload = val['appBody'].get(expected)
    if not isinstance(payload, dict):
        return 'schema_error', None
    # Some services include an additional application status.
    if 'code' in payload and payload['code'] not in (200, '200', 0, '0'):
        return 'business_error', None
    return 'success', payload


def validate_result(key, payload):
    result = payload.get('result')
    if result in (None, {}, []):
        return 'no_data', result
    if key == 'penetration':
        valid = isinstance(result, list) and all(isinstance(x, dict) for x in result)
    elif key == 'equity':
        valid = isinstance(result, dict) and isinstance(result.get('path'), list) and isinstance(result.get('structure'), dict)
    elif key in {'suppliers', 'customers'}:
        year_key = 'suppliesYear' if key == 'suppliers' else 'clientsYear'
        valid = (isinstance(result, dict) and year_key in result
                 and isinstance(result.get('pageBean'), dict)
                 and isinstance(result['pageBean'].get('result'), list)
                 and all(isinstance(x, dict) for x in result['pageBean']['result']))
    else:
        valid = isinstance(result, dict)
    return ('success' if valid else 'schema_error'), (result if valid else None)


DIFY_MODULES = {
    'basic': ('基本信息', '公司基本信息'), 'equity': ('股权信息', '公司股权信息'),
    'affiliates': ('关联企业', '主要关联企业'), 'suppliers': ('供应商', '公司供应商'),
    'customers': ('客户', '公司客户'), 'credit': ('企业征信', '企业征信'),
    'personal_credit': ('个人征信', 'per_credit'),
}
MOCK_LABEL = '【本地模拟外数·仅供联调演示】'


def is_external_sentinel(value):
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    text = value.strip()
    return text in {'', '未获取', '无数据', 'WB无挡板数据'} or bool(re.fullmatch(r'经外数查询[，,]?\s*无.+情况', text))


def unpack_external(value):
    for _ in range(5):
        if isinstance(value, str):
            value = re.sub(r'<think\b[^>]*>[\s\S]*?</think\s*>', '', value, flags=re.I).strip()
            fence = re.fullmatch(r'```(?:json)?\s*([\s\S]*?)\s*```', value, flags=re.I)
            if fence:
                value = fence.group(1).strip()
        if not isinstance(value, str) or not value.strip().startswith(('{', '[', '"')):
            break
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            break
        if parsed == value:
            break
        value = parsed
    return value


def build_dify_company_info(task, company, code):
    """Build the workflow's nested JSON from eligible borrower documents only."""
    fields = {}
    articles = []
    for f in task.get('files', []):
        data = f.get('extraction') or {}
        if (f.get('excluded') or f.get('role') == 'reference_output' or f.get('duplicate_of') is not None
                or f.get('status') not in {'extracted', 'needs_review'}
                or (f.get('subject_check') or {}).get('status') != 'borrower'
                or data.get('coverage', {}).get('complete') is False or data.get('conflicts')):
            continue
        for row in data.get('fields', []):
            key, value = row.get('field'), row.get('value')
            if key and isinstance(value, str) and value.strip():
                fields.setdefault(key, set()).add(value.strip())
        if data.get('type_id') == 'M04':
            articles.append(f)

    def unique(*keys):
        values = set().union(*(fields.get(key, set()) for key in keys))
        return next(iter(values)) if len(values) == 1 else ''

    def item(value):
        return {'value': value, 'page': []}

    person_id, person_name = verified_per_number(task)
    legal = unique('法人代表', '法定代表人')
    license_data = {key: item(value) for key, value in {
        '统一社会信用代码': code, '社会统一信用代码': code, '公司名称': company,
        '申请人名称': company, '法人代表': legal, '法定代表人': legal}.items()}
    pairs = set()
    for article in articles:
        for record in (article.get('extraction') or {}).get('records', []):
            row = record.get('fields') or {}
            name = str((row.get('股东名称') or {}).get('value') or '').strip()
            ratio = str((row.get('出资比例') or {}).get('value') or '').strip()
            if name:
                pairs.add((name, ratio))
    shareholders = sorted(pairs)
    if any(len({ratio for name, ratio in shareholders if name == n and ratio}) > 1 for n, _ in shareholders):
        shareholders = []
    article_data = {'fileName': (articles[0].get('name') or '')
                    if len(articles) == 1 else '', '公司名称': item(company), '法人代表': item(legal),
                    '股东身份证': item({person_name: person_id} if person_id and person_name else {}),
                    '实际控制人': item(unique('实际控制人')),
                    '主要股东': item([name + (' ' + ratio if ratio else '') for name, ratio in shareholders]),
                    '员工人数': item(''), '股权比例': item([ratio for _, ratio in shareholders])}
    for key in ('公司基本信息异常', '公司变更信息异常', '公司章程条款异常', '公司特殊决议事项'):
        article_data[key] = item(unique(key))
    items = [{'营业执照': license_data, '公司章程': article_data}]
    return json.dumps({'result': json.dumps(items, ensure_ascii=False, indent=2)}, ensure_ascii=False)


def clean_dify_data(value):
    value = unpack_external(value)
    if is_external_sentinel(value):
        return None
    if isinstance(value, dict):
        return {k: v for k, x in value.items() if (v := clean_dify_data(x)) is not None} or None
    if isinstance(value, list):
        return [v for x in value if (v := clean_dify_data(x)) is not None] or None
    return value


def parse_dify_outputs(outputs, source_mode):
    if not isinstance(outputs, dict) or 'result' not in outputs:
        raise ValueError('工作流输出缺少result')
    raw = unpack_external(outputs['result'])
    if not isinstance(raw, dict):
        raise ValueError('工作流result不是对象')
    records = []
    for key, (label, name) in DIFY_MODULES.items():
        value = outputs.get(name) if key == 'personal_credit' else raw.get(name)
        if key == 'affiliates':
            value = unpack_external(value)
            if isinstance(value, dict) and 'result' in value:
                value = value['result']
        data = clean_dify_data(value)
        if key in {'suppliers', 'customers'} and isinstance(data, dict):
            rows_key = '供应商' if key == 'suppliers' else '客户'
            rows = data.get(rows_key)
            if not isinstance(rows, list):
                data = None
            else:
                data[rows_key] = [row for row in rows if isinstance(row, dict) and any(k != '序号' and v for k, v in row.items())]
                if not data[rows_key]: data = None
        if key == 'basic' and isinstance(data, dict):
            # Parallel arrays are positional. Dropping a missing ratio independently
            # would attribute the next shareholder's percentage to the wrong person.
            original = unpack_external(value)
            for column in ('主要股东', '股权比例'):
                if isinstance(original.get(column), list) and column in data:
                    data[column] = [clean_dify_data(cell) for cell in original[column]]
            if isinstance(data.get('主要股东'), list):
                data['主要股东'] = [re.sub(r'\s*\d+(?:\.\d+)?\s*[%％]\s*$', '', name).strip()
                                if isinstance(name, str) else None for name in data['主要股东']]
        records.append({'key': key, 'label': label, 'status': 'success' if data is not None else 'no_data',
                        'reason': '' if data is not None else '返回为空或无挡板数据，未写入正文',
                        'source_mode': source_mode, 'queried_at': stamp(), 'attempted': True, 'data': data})
    return records


class ExternalData:
    def __init__(self, settings, clients):
        self.s, self.clients = settings, clients
        self.limit = asyncio.Semaphore(2)

    async def call(self, key, svc, program, params, *, result_endpoint=False, submit=False):
        rec = {'key': key, 'label': ROUTES[key][0], 'service': svc,
               'attempted': True,
               'queried_at': stamp(), 'query_year': params.get('year'),
               'page': params.get('pageNum'), 'page_size': params.get('pageSize')}
        url = self.s.external_esb_url if result_endpoint else self.s.external_neds_url
        try:
            async with self.limit:
                # Submitting an asynchronous credit query is not idempotent.
                body = await self.clients.post(url, json=request_body(svc, program, params),
                    timeout=min(30, self.s.timeout), attempts=1 if submit else self.s.attempts)
            status, payload = response_payload(body, svc)
            rec.update(status=status, http_status=200, business_code=body.get('code'))
            if status == 'business_error':
                # Keep only a known non-sensitive diagnostic, not arbitrary upstream text.
                rec['reason'] = 'WB无挡板数据' if body.get('message') == 'WB无挡板数据' else '接口返回非成功业务码'
            if payload is not None:
                rec['payload'] = payload
                rec['response_sha256'] = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        except CapabilityError as exc:
            rec.update(status='transport_error', reason=str(exc))
        return rec

    async def corporate_credit(self, company, code, prior=None, checkpoint=None):
        if prior and prior.get('serialnumber'):
            accepted = {**(prior.get('acceptance') or prior), 'status': 'pending',
                        'serialnumber': prior['serialnumber']}
        else:
            accepted = await self.call('credit', ROUTES['credit'][1], 'NEDS0001',
                {'entName': company, 'entCertNum': code, 'effectday': '30',
                 'entCertType': '20', 'queryReason': '02', 'qryStrategy': '1'}, submit=True)
        if accepted['status'] not in {'success', 'pending'}:
            return accepted
        serial = accepted.get('serialnumber') or (accepted.get('payload') or {}).get('serialnumber')
        if not isinstance(serial, str) or not serial.strip() or serial in {'查无数据', '查询失败'}:
            return {**accepted, 'status': 'schema_error', 'reason': '受理成功响应缺少有效查询编号'}
        if checkpoint:checkpoint({**accepted,'status':'pending','serialnumber':serial})
        result = await self.call('credit', 'SV_RHZXO_QYDBCXJG', 'NEDS0001',
                                 {'serialnumber': serial}, result_endpoint=True)
        result['serialnumber'] = serial
        result['acceptance'] = {k: v for k, v in accepted.items() if k != 'acceptance'}
        if result['status'] == 'no_data':
            result.update(status='pending', reason='已取得查询编号，结果接口暂未返回报告；可稍后重查')
        elif result['status'] == 'success':
            data = (result.get('payload') or {}).get('json')
            try:
                report = data['DOCUMENT']['EDA']['ED01']
                if not isinstance(report, (dict, list)) or not report:
                    raise ValueError()
                result['data'] = report
            except (KeyError, TypeError, ValueError):
                result.update(status='schema_error', reason='征信响应缺少DOCUMENT.EDA.ED01')
        return result

    def active_mode(self):
        if not self.s.external_enabled:
            return 'disabled'
        mode = self.s.external_provider
        if mode == 'dify_mock' and self.s.profile == 'local':
            return 'dify_mock'
        if mode == 'dify_workflow':
            from urllib.parse import urlparse
            if self.s.profile == 'intranet' or urlparse(self.s.external_dify_url).hostname in {'127.0.0.1', 'localhost', '::1'}:
                return 'dify_workflow'
            return 'disabled'
        return 'intranet' if self.s.profile == 'intranet' else 'disabled'

    async def query_dify(self, task, *, retry=False, checkpoint=None):
        from urllib.parse import urlparse
        company, code, reason = query_identity(task)
        identity = identity_hash(company, code)
        mode = self.s.external_provider
        enabled = self.s.external_enabled and (
            (mode == 'dify_mock' and self.s.profile == 'local') or
            (mode == 'dify_workflow' and (self.s.profile == 'intranet' or
             urlparse(self.s.external_dify_url).hostname in {'127.0.0.1', 'localhost', '::1'})))
        entry = None
        fixture_error = False
        if enabled and mode == 'dify_mock' and reason in ('', MISSING_CODE):
            path = self.s.external_mock_file or (Path(__file__).with_name('assets') / 'external_mock_fixtures.json')
            try:
                fixtures = json.loads(path.read_text(encoding='utf-8'))
                matches = [x for x in fixtures if (code and x.get('code') == code) or
                           (company and subject_key(x.get('company')) == subject_key(company))]
                if len(matches) == 1:
                    entry = matches[0]
            except (OSError, ValueError, TypeError, AttributeError):
                fixture_error = True
        demo = bool(reason == MISSING_CODE and entry and entry.get('allow_desensitized_demo') is True
                    and subject_key(entry.get('company')) == subject_key(company))
        prior = task.get('external_data') or {}
        if (enabled and (not reason or demo) and prior.get('mode') == mode and not retry
                and any(r.get('attempted') for r in prior.get('results', []))):
            return current_receipt(task)
        receipt = {'version': 'dify-external-2', 'identity': identity, 'mode': mode if enabled else 'disabled',
                   'queried_at': stamp(), 'per_number_verified': False, 'results': []}
        if mode == 'dify_mock' and enabled:
            receipt['source_label'] = MOCK_LABEL
        if not enabled or (reason and not demo):
            receipt['results'] = [{'key': k, 'label': v[0], 'status': 'blocked' if enabled else 'disabled',
                                   'reason': reason if enabled else '当前环境关闭外数调用'} for k, v in DIFY_MODULES.items()]
            return receipt
        if demo:
            receipt['desensitized_demo'] = True
        per_number, person_name = verified_per_number(task)
        if per_number:
            receipt.update(per_number_verified=True, verified_person_name=person_name,
                           person_identity_hash=identity_hash(person_name, per_number))
        receipt['results'] = [{'key': k, 'label': v[0], 'status': 'submission_unknown', 'attempted': True,
                               'reason': '查询意图已记录，结果未知时禁止自动重复查询'} for k, v in DIFY_MODULES.items()]
        task['external_data'] = receipt
        if checkpoint: checkpoint()
        try:
            if mode == 'dify_mock':
                if fixture_error:
                    raise ValueError('模拟文件结构错误')
                outputs = entry['outputs'] if entry else {'result': '{}', 'per_credit': None}
            else:
                body = await self.clients.post(self.s.external_dify_url, json={
                    'inputs': {'companyInfo': build_dify_company_info(task, company, code),
                               'perNumber': per_number, 'llm_formats': ''}, 'response_mode': 'blocking', 'user': 'due-diligence'},
                    headers={'Authorization': 'Bearer ' + self.s.external_dify_api_key}, timeout=self.s.external_dify_timeout, attempts=1)
                data = body.get('data') if isinstance(body, dict) else None
                if not isinstance(data, dict): raise ValueError('工作流响应结构错误')
                if data.get('status') not in (None, 'succeeded'):
                    receipt['results'] = [{**r, 'status': 'business_error', 'reason': '工作流执行失败'} for r in receipt['results']]
                    return receipt
                outputs = data.get('outputs')
            receipt['results'] = redact_person_numbers(parse_dify_outputs(outputs, mode), per_number, code)
            for rec in receipt['results']:
                if (rec['key'] == 'personal_credit' and rec['status'] == 'success'
                        and not personal_credit_allowed(receipt, rec['data'])):
                    rec.update(status='blocked', reason=PERSON_WARNING, data=None)
                if demo:
                    rec['reason'] = '；'.join(filter(None, (DEMO_NOTE, rec['reason'])))
            basic = next(r for r in receipt['results'] if r['key'] == 'basic').get('data') or {}
            if isinstance(basic, dict) and ((basic.get('统一社会信用代码') and basic['统一社会信用代码'] != code)
                    or (basic.get('申请人名称') and subject_key(basic['申请人名称']) != subject_key(company))):
                receipt['results'] = [{**r, 'status': 'schema_error', 'data': None, 'reason': '返回主体与本次借款人不一致'} for r in receipt['results']]
        except CapabilityError:
            receipt['results'] = [{**r, 'status': 'transport_error', 'reason': '外数服务调用失败'} for r in receipt['results']]
        except (ValueError, TypeError, OSError, KeyError):
            receipt['results'] = [{**r, 'status': 'schema_error', 'reason': '外数响应或模拟文件结构错误'} for r in receipt['results']]
        return receipt

    async def query(self, task, *, retry=False, checkpoint=None):
        if self.s.external_provider in {'dify_workflow', 'dify_mock'}:
            return await self.query_dify(task, retry=retry, checkpoint=checkpoint)
        company, code, reason = query_identity(task)
        year = self.s.external_year or str(datetime.now().year)
        identity = identity_hash(company, code)
        prior = task.get('external_data') or {}
        enabled = self.s.profile == 'intranet' and self.s.external_enabled
        attempted = any(r.get('key') in ROUTES and (r.get('attempted') or r.get('service') or r.get('status') in {'success','pending','business_error','transport_error','schema_error','submission_unknown','no_data'}) for r in prior.get('results', []))
        if enabled and not reason and prior.get('mode') == 'intranet' and attempted:
            if prior.get('identity') != identity:
                # A new subject must never silently trigger another paid query.
                return prior
            if not retry:return prior
        receipt = {'version': 'agentmate-screenshot-20260924.1', 'identity': identity,
                   'mode': 'intranet' if enabled else 'disabled', 'queried_at': stamp(),
                   'query_year': year, 'results': []}
        if not enabled or reason:
            status = 'blocked' if enabled else 'disabled'
            receipt['results'] = [{'key': k, 'label': v[0], 'status': status,
                                  'reason': reason if enabled else '当前环境关闭真实外数调用'}
                                 for k, v in ROUTES.items()]
        else:
            old_results = {r['key']: r for r in prior.get('results', []) if attempted}
            receipt['results'] = list(old_results.values())
            task['external_data'] = receipt
            def record(rec):
                receipt['results'] = [r for r in receipt['results'] if r['key'] != rec['key']] + [rec]
                if checkpoint:checkpoint()
            def intent(key):
                # Persist before dispatch: timeout/crash does not mean unpaid.
                record({'key':key,'label':ROUTES[key][0],'status':'submission_unknown',
                        'queried_at':stamp(),'attempted':True,
                        'reason':'已记录查询尝试；结果未知时不自动再次发起收费查询，请核对平台查询记录'})
            async def company_query(key):
                if key in old_results:
                    return old_results[key]
                _, svc, program = ROUTES[key]
                params = {'keyword': code}
                if key == 'penetration':
                    params.update(flag='4', dir='down', minPercent='0', maxPercent='1')
                if key in {'suppliers', 'customers'}:
                    params.update(pageSize='20', pageNum='1', year=year)
                intent(key)
                rec = await self.call(key, svc, program, params, submit=True)
                if rec['status'] == 'success':
                    rec['status'], rec['data'] = validate_result(key, rec['payload'])
                    if key == 'basic' and rec['status'] == 'success':
                        actual = rec['data']
                        if ((actual.get('creditCode') and actual['creditCode'] != code)
                                or (actual.get('name') and subject_key(actual['name']) != subject_key(company))):
                            rec.update(status='schema_error', reason='基本信息返回主体与本次借款人不一致', data=None)
                    if key in {'suppliers', 'customers'} and rec['status'] == 'success':
                        rec['coverage'] = '仅第1页、每页最多20条；不代表完整上下游名单'
                record(rec)
                return rec
            results = await asyncio.gather(*(company_query(k) for k in ROUTES if k != 'credit'))
            old_credit = next((x for x in prior.get('results', []) if x.get('key') == 'credit'), None) if attempted and prior.get('identity') == identity else None
            if old_credit and (old_credit.get('status') == 'success' or not old_credit.get('serialnumber')):
                credit = old_credit
            else:
                if not old_credit:intent('credit')
                # Store the accepted serial before polling the result endpoint.
                credit = await self.corporate_credit(company, code, old_credit, checkpoint=record)
            record(credit)
            receipt['results'] = results + [credit]
        receipt['results'].append({'key': 'personal_credit', 'label': '个人征信',
            'status': 'contract_missing', 'reason': '截图记录未确认HTTP请求9的地址、请求体和身份字段映射'})
        return receipt


def current_receipt(task):
    receipt = task.get('external_data')
    if not receipt:
        return None
    company, code, reason = query_identity(task)
    demo = (receipt.get('mode') == 'dify_mock' and receipt.get('desensitized_demo') is True
            and reason == MISSING_CODE)
    attempted = any(r.get('attempted') or r.get('status') == 'success' for r in receipt.get('results', []))
    if receipt.get('identity') != identity_hash(company, code) or (attempted and reason and not demo):
        return {**receipt, 'results': [{**r, 'status': 'stale', 'data': None} for r in receipt.get('results', [])]}
    if receipt.get('mode') in {'dify_mock', 'dify_workflow'}:
        if receipt.get('per_number_verified'):
            number, name = verified_per_number(task)
            if not number or identity_hash(name, number) != receipt.get('person_identity_hash'):
                receipt = {**receipt, 'per_number_verified': False, 'verified_person_name': ''}
        receipt = {**receipt, 'results': [
            {**r, 'status': 'blocked', 'reason': PERSON_WARNING, 'data': None}
            if r.get('key') == 'personal_credit' and r.get('status') == 'success'
            and not personal_credit_allowed(receipt, r.get('data')) else r for r in receipt.get('results', [])]}
    return receipt


AFFILIATE_COLUMNS = {
    '关联企业名称': '与借款人有实质经营的关联企业客户名称',
    '关联关系': '与借款人或实际控制人关系',
    '经营情况简述': '经营情况简述', '财务情况': '财务情况',
    '授信情况': '授信情况', '与借款人关联交易情况': '与借款人关联交易情况',
}
TRADE_FIELD = '主要上下游（前五大上下游客户名称）'


def available_field(fields, key):
    return (key in fields and not fields[key].get('value')
            and fields[key].get('source') not in {'conflict', 'manual', 'not_applicable'})


def fill_external_row(row, columns, suffixes, fields, rec, put):
    """Join by name first. Only a completely vacant row can receive a new party."""
    source_name, target_name = next(iter(columns.items()))
    name = str(row.get(source_name) or '').strip()
    available = [s for s in suffixes if target_name + s in fields]
    matches = [s for s in available if name and clean_external_value(
        str(fields[target_name + s].get('value') or '')).removeprefix(MOCK_LABEL).strip() == name]
    if len(matches) > 1:
        return
    suffix = matches[0] if matches else next((s for s in available if all(
        available_field(fields, target + s) for target in columns.values() if target + s in fields)), None)
    if suffix is not None:
        for source, target in columns.items():
            put(target + suffix, row.get(source), rec)


def affiliate_rows(data):
    for item in data if isinstance(data, list) else [data]:
        if isinstance(item, str):
            yield {'关联关系': item}
        elif isinstance(item, dict):
            row = {k: item[k] for k in AFFILIATE_COLUMNS if k in item and
                   isinstance(item[k], (str, int, float)) and not is_external_sentinel(item[k])}
            if row:
                yield row


def trade_summary(key, data):
    label = '供应商' if key == 'suppliers' else '客户'
    name_keys = ('供应商名称',) if key == 'suppliers' else ('客户名', '客户名称')
    entries = []
    for row in data.get(label, []):
        if not isinstance(row, dict):
            continue
        name = next((row.get(k) for k in name_keys if isinstance(row.get(k), str) and row[k].strip()), '')
        if not name:
            continue
        amount = row.get('金额')
        ratio = row.get('采购占比' if key == 'suppliers' else '销售占比')
        details = [str(amount)] if amount is not None else []
        if ratio is not None:
            details.append('占' + str(ratio))
        entries.append(name + ('（' + '，'.join(details) + '）' if details else ''))
        if len(entries) == 5:
            break
    if not entries:
        return ''
    year = str(data.get('最新年份数据') or '').strip()
    if re.fullmatch(r'\d{4}', year):
        year += '年'
    return '（' + (year + '，' if year else '') + '外数摘要）前' + str(len(entries)) + '大' + label + '：' + '、'.join(entries)


def external_data_view(receipt, *, brief=False):
    """Derive safe counts before the progress response omits the full payload."""
    if not receipt:
        return receipt
    results = []
    for rec in receipt.get('results', []):
        view = {k: v for k, v in rec.items() if not brief or k not in {'data', 'payload', 'acceptance'}}
        if rec.get('status') == 'success':
            data = rec.get('data')
            label = rec.get('label') or '外部信息'
            if rec.get('key') in {'suppliers', 'customers'} and isinstance(data, dict):
                rows = data.get(label) or (data.get('pageBean') or {}).get('result') or []
                year = str(data.get('最新年份数据') or rec.get('query_year') or '')
                suffix = '（' + year[:4] + '年）' if re.fullmatch(r'\d{4}年?', year) else ''
                view['summary'] = f'{label} {len(rows)} 家' + suffix
            elif rec.get('key') == 'basic' and isinstance(data, dict) and isinstance(data.get('主要股东'), list):
                view['summary'] = '基本信息（含股东' + str(sum(bool(n) for n in data['主要股东'])) + '位）'
            elif isinstance(data, (dict, list)):
                view['summary'] = f'{label} {len(data)} 项'
            else:
                view['summary'] = label + '摘要已取得'
        results.append(view)
    return {**receipt, 'results': results}


def apply_dify_fields(receipt, fields, warnings):
    from .report_quality import canonical_value, comparison_key
    mock = receipt.get('mode') == 'dify_mock'
    marker = MOCK_LABEL if mock else '【Dify外数·待核对】'
    def put(target, value, rec):
        if target not in fields or value is None or is_external_sentinel(value): return
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(',', ':'))
        old = fields[target]
        if old.get('source') in {'conflict', 'manual', 'not_applicable'} and not old.get('value'):
            return
        if old.get('value'):
            old_value = str(old['value'])
            if comparison_key(target, canonical_value(target, {'value': old_value})) != comparison_key(target, canonical_value(target, {'value': text})):
                warning = target + '：外数与已有材料不同，请核对外数凭证。'
                if target == '借款人征信情况及不良记录':
                    dated_count = r'截至(\d{4}-\d{2}-\d{2})[^。；\n]*?未结清信贷(\d+)笔'
                    local = re.search(dated_count, old_value)
                    observed = re.search(dated_count, text)
                    if local and observed and local[1] == observed[1] and local[2] != observed[2]:
                        warning = f"{target}：截至{local[1]}，本地企业征信未结清信贷{local[2]}笔，{marker}外数{observed[2]}笔，已保留原件，请核对。"
                warnings.append(warning)
                return
        evidence = {'field': target, 'value': marker + text, 'evidence': marker + text, 'file_id': 'external-data',
                    'filename': '外数查询凭证.json', 'locator': rec['label'] + ' / ' + rec.get('queried_at', '')}
        if old.get('value'):
            old['evidence'] = [*old.get('evidence', []), evidence]
        else:
            short_cell = target in {'注册资本', '成立时间', '员工人数', '是否首贷户', '统一社会信用代码'} or re.fullmatch(r'股权比例\d*', target)
            display = text if short_cell else marker + text
            fields[target] = {**old, 'value': display, 'source': 'external', 'evidence': [*old.get('evidence', []), evidence]}
    trade_fields = {}
    for rec in receipt.get('results', []):
        if rec.get('status') != 'success':
            warnings.append(rec['label'] + '：' + STATUS_LABELS.get(rec.get('status'), rec.get('status', '')) + '。' + rec.get('reason', ''))
            continue
        key, data = rec['key'], rec.get('data')
        if key == 'basic' and isinstance(data, dict):
            for name, value in data.items():
                if name in {'统一社会信用代码', '法人代表', '注册资本', '企业性质', '成立时间',
                            '经营范围', '经营地址', '实际控制人', '员工人数'} and isinstance(value, (str, int, float)):
                    put(name, value, rec)
            names, ratios = data.get('主要股东'), data.get('股权比例')
            if isinstance(names, list):
                # A complete local ownership table already accounts for every share.
                # Alternative vendor names are a discrepancy, never additional owners.
                suffixes = ('', '1', '2', '3', '4', '5', '6')
                local_names, percentages = set(), []
                for suffix in suffixes:
                    owner = fields.get('主要股东' + suffix, {})
                    if not owner.get('value') or owner.get('source') in {'external', 'not_applicable'}:
                        continue
                    local_names.add(subject_key(owner['value']))
                    ratio = str(fields.get('股权比例' + suffix, {}).get('value') or '')
                    match = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*[%％]\s*', ratio)
                    if match:
                        percentages.append(Decimal(match[1]))
                mixed_owners = False
                for i, name in enumerate(names):
                    if not name or is_external_sentinel(name):
                        continue
                    ratio = ratios[i] if isinstance(ratios, list) and i < len(ratios) else None
                    match = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*[%％]\s*', str(ratio or ''))
                    weight = Decimal(match[1]) if match else Decimal(0)
                    total = sum(percentages)
                    if subject_key(name) not in local_names and (total >= 100 or total + weight > 100):
                        mixed_owners = True
                        continue
                    if subject_key(name) not in local_names:
                        percentages.append(weight)
                    fill_external_row({'主要股东': name, '股权比例': ratio},
                                      {'主要股东': '主要股东', '股权比例': '股权比例'},
                                      suffixes, fields, rec, put)
                if mixed_owners:
                    warnings.append('主要股东：股东名单或比例不一致，追加后将超出100%，已保留原件。')
        elif key == 'credit' and isinstance(data, dict):
            for name, value in data.items():
                if name in {'借款人征信情况及不良记录', '借款人对外担保具体情况', '借款人涉诉情况',
                            '借款人实际授信明细及合计', '信用评价', '是否首贷户'}:
                    put(name, value, rec)
        elif key == 'personal_credit' and isinstance(data, dict):
            # A workflow response without a verified person identity is not
            # sufficient to attribute real credit information to a controller.
            if not personal_credit_allowed(receipt, data):
                warnings.append(PERSON_WARNING + '。')
                continue
            aliases = {'个人征信情况': ('实际控制人近24个月征信逾期及涉诉情况',),
                       '个人涉诉': ('实际控制人近24个月征信逾期及涉诉情况',),
                       '个人实际负债': ('实际控制人实际负债明细及合计', '实际控制人主要负债明细及对外担保情况'),
                       '个人对外担保': ('实际控制人主要股东对外担保情况', '实际控制人或股东对外担保情况', '实际控制人主要负债明细及对外担保情况')}
            grouped = {}
            for name, value in data.items():
                target = next((x for x in aliases.get(name, ()) if x in fields), None)
                if target: grouped.setdefault(target, []).append(name + '：' + str(value))
            for target, values in grouped.items(): put(target, '；'.join(values), rec)
        elif key == 'equity': put('公司股权信息', data, rec)
        elif key == 'affiliates':
            rows = list(affiliate_rows(clean_dify_data(data)))
            general = '与借款人有实质经营的关联企业情况'
            if available_field(fields, general) and rows:
                put(general, '\n'.join('；'.join(k + '：' + str(v) for k, v in row.items()) for row in rows), rec)
            for row in rows:
                fill_external_row(row, AFFILIATE_COLUMNS, ('', '1', '2', '3'), fields, rec, put)
        elif key in {'suppliers', 'customers'} and isinstance(data, dict):
            summary = trade_summary(key, clean_dify_data(data) or {})
            if summary:
                targets = ('经营模式', '主要产品及经营模式') if key == 'suppliers' else (
                    '前五大客户稳定性', '主要产品及经营模式', '经营模式')
                target = next((x for x in targets if available_field(fields, x)), None)
                # The small-business template has no dedicated procurement cell. A generated
                # operating narrative may have a product section but still lack a supplier section.
                operating = fields.get('经营模式', {})
                if (key == 'suppliers' and target is None and TRADE_FIELD not in fields
                        and operating.get('source') == 'derived' and operating.get('value')
                        and not re.search(r'供应商|供应渠道|采购', operating['value'])):
                    addition = marker + summary + '；完整明细见外数查询凭证与附件'
                    operating['value'] += '\n' + addition
                    operating['evidence'] = [*operating.get('evidence', []), {
                        'field': '经营模式', 'value': addition, 'evidence': addition, 'file_id': 'external-data',
                        'filename': '外数查询凭证.json', 'locator': rec['label'] + ' / ' + rec.get('queried_at', '')}]
                for field in (target, TRADE_FIELD):
                    if available_field(fields, field):
                        trade_fields.setdefault(field, []).append((summary, rec))
    for field, parts in trade_fields.items():
        rec = {**parts[0][1], 'label': '、'.join(r['label'] for _, r in parts)}
        put(field, '\n'.join(summary for summary, _ in parts) + '；完整明细见外数查询凭证与附件', rec)
    warnings.append('外数须经业务核对，空结果不代表无风险。')


def apply_external_fields(task, fields, warnings):
    """Evidence enters report sections without inferring credit/risk conclusions."""
    receipt = current_receipt(task)
    if not receipt:
        warnings.append('外数适配已预留，尚未执行内网查询。')
        return
    if receipt.get('mode') in {'dify_workflow', 'dify_mock'}:
        apply_dify_fields(receipt, fields, warnings)
        return
    mapping = {
        'suppliers': ('主要产品及经营模式', '经营模式'),
        'customers': ('前五大客户稳定性', '主要产品及经营模式', '经营模式'),
        'credit': ('借款人征信情况及不良记录',),
    }
    for rec in receipt['results']:
        status = rec['status']
        if status != 'success':
            warnings.append(rec['label']+'：'+STATUS_LABELS.get(status, status)+'。'+rec.get('reason', ''))
            continue
        key = rec['key']
        # Equity/penetration do not prove an operating relationship or an anomaly.
        # They remain in the report's query appendix and evidence receipt.
        if key not in mapping:
            continue
        target = next((k for k in mapping.get(key, ()) if k in fields), None)
        if not target or rec.get('data') is None:
            continue
        data = rec['data']
        if key in {'suppliers', 'customers'}:
            data = data['pageBean']['result']
        cleaned = clean_dify_data(translated(key, data))
        if cleaned is None: continue
        text = json.dumps(cleaned, ensure_ascii=False, separators=(',', ':'))
        # Preserve complete results in the versioned evidence receipt, not endless Word paragraphs.
        excerpt = text[:4000] + ('…（完整数据见外数查询凭证）' if len(text) > 4000 else '')
        year_note = ('；查询年份'+rec['query_year']+'，仅当年历史口径；'+rec['coverage']) if rec.get('query_year') else ''
        addition = f"【AgentMate {rec['label']}；查询时间{rec['queried_at']}{year_note}；待业务核对】"+excerpt
        if key == 'credit':
            addition += '（当前展示接口ED01节，未据此认定逾期、负债、担保或风险已排除；完整响应见查询凭证。）'
        old = fields[target]
        if old.get('source') in {'manual', 'conflict'}:
            warnings.append(rec['label']+'已取得，报告对应字段存在人工值或冲突，请核对查询凭证。')
            continue
        evidence = {'field': target, 'value': addition, 'evidence': text,
                    'file_id': 'external-data', 'filename': '外数查询凭证.json',
                    'locator': rec['label']+' / '+rec['queried_at']}
        fields[target] = {**old, 'value': (old['value']+'\n' if old.get('value') else '')+addition,
                          'source': 'external' if not old.get('value') else 'derived',
                          'evidence': [*old.get('evidence', []), evidence]}
    warnings.append('外数返回不能替代个人征信、涉诉、现场调查或最终授信判断；失败与空结果不代表无风险。')


def add_query_appendix(doc, receipt):
    if not receipt:
        return
    doc.add_page_break()
    add_appendix_heading(doc, '附件：外数查询记录', level=1)
    if receipt.get('mode') == 'dify_mock':
        doc.add_paragraph(MOCK_LABEL)
    doc.add_paragraph('来源为' + ('AgentMate' if receipt.get('mode') == 'intranet' else 'Dify外数工作流') + '查询响应，须由调查人员核对。查询失败或空结果不能作为无风险结论。完整结构化响应保存在本版本外数查询凭证。')
    for rec in receipt.get('results', []):
        add_appendix_heading(doc, rec['label'], level=2)
        reason = rec.get('reason', '')
        detail = '返回为空或无挡板数据' if reason and is_external_sentinel(reason) else reason
        doc.add_paragraph(STATUS_LABELS.get(rec['status'], rec['status']) + ('；' + detail if detail else ''))
        if rec.get('queried_at'):
            doc.add_paragraph('查询时间：'+rec['queried_at']+'；服务号：'+rec.get('service', ''))
        if rec.get('query_year'):
            doc.add_paragraph('查询年份：'+rec['query_year']+'；'+rec.get('coverage', ''))
        if rec['status'] == 'success' and rec.get('data') is not None:
            text = json.dumps(clean_dify_data(translated(rec['key'],rec['data'])), ensure_ascii=False, indent=2)
            if receipt.get('mode') in {'dify_mock', 'dify_workflow'}:
                doc.add_paragraph(text)
            else:
                doc.add_paragraph(text[:6000]+('…（完整数据见查询凭证）' if len(text)>6000 else ''))


def clean_external_value(value):
    value=re.sub(r'【AgentMate [^】]*】','',value)
    value=value.replace('【已提取字段】','').replace('【Dify外数·待核对】','')
    value=value.replace('…（完整数据见外数查询凭证）','…')
    value=value.replace('（当前展示接口ED01节，未据此认定逾期、负债、担保或风险已排除；完整响应见查询凭证。）','')
    return value
