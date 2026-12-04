"""Persistent local trial tasks on the existing v2 parser/model/template adapters."""
import asyncio
from collections import OrderedDict
import copy
import hashlib
from datetime import datetime, timezone
import hmac
import json
import mimetypes
from pathlib import Path
import secrets
import shutil
import uuid
import math
import time
import statistics
import threading
import re
from functools import wraps
from tempfile import SpooledTemporaryFile, TemporaryDirectory
from zipfile import ZipFile, ZIP_DEFLATED
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse, FileResponse
from .admission import Admission
from .business import REGISTRY, classify_hint, template_for
from .contracts import CapabilityError, ParsedDocument, Block
from .field_contracts import PERSON_NAME_FIELDS, is_valid_person_name
from .extraction import classify, extract_material, is_signature_appendix, enhance_signature_appendix, personal_sub_review_needed, photo_evidence_kind, photo_evidence_result, mark_unreadable_original
from .template_report import mapping_for, render_template
from .validation import bank_checks, generation_blockers
from .diligence_rules import assess_case, checklist_preview
from .report_logic import compact
from .material_routes import route_catalog, VERSION
from .report_provenance import add_source_links, source_link_token, source_manifest, checked_attachment
from .excel_preview import ASSETS, PUBLIC_ASSETS, PREVIEW_HEADERS, preview_html, workbook_bytes
from .external_data import ExternalData, apply_external_fields, current_receipt, external_data_view
from .review_preview import template_preview, field_evidence, source_preview
from .report_text import source_title
from .credit_assessment import ASSESSMENT_FIELD, MANAGED_FIELDS, update_assessment, run_llm_assessment

REFERENCE_OUTPUTS=json.loads((Path(__file__).with_name('assets')/'reference_outputs.json').read_text())
TIMING_VERSION='document-batch-v3'
SUPPORTED_UPLOAD_EXTENSIONS={'.pdf','.doc','.docx','.wps','.rtf','.odt','.xlsx','.xls','.csv','.ppt','.pptx','.txt','.md','.png','.jpg','.jpeg','.webp','.tif','.tiff','.bmp'}

def sha256_file(path):
    digest=hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda:source.read(1024*1024),b''):
            digest.update(chunk)
    return digest.hexdigest()

def ensure_disk_space(folder, incoming, reserve):
    if shutil.disk_usage(folder).free < incoming + reserve:
        raise HTTPException(507,'insufficient_storage')

def now():return datetime.now(timezone.utc).isoformat()

def snapshot_json(value):
    """Copy JSON containers before yielding; immutable leaf values can be shared."""
    if type(value) is dict:return {key:snapshot_json(item) for key,item in value.items()}
    if type(value) is list:return [snapshot_json(item) for item in value]
    if type(value) is tuple:return tuple(snapshot_json(item) for item in value)
    if value is None or type(value) in (str,int,float,bool):return value
    return copy.deepcopy(value)

def report_names(snapshot, company=''):
    company=(snapshot.get('fields') or {}).get('申请人名称') or company or '尽调报告'
    stem=re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(company)).strip(' .') or '尽调报告'
    return stem+'.docx',stem+'_溯源版.docx'

def clean_report(template,snapshot):
    states={item['field']:{'value':item['value'],'source':item['source'],'evidence':item.get('evidence',[]),'gap':item.get('gap')}
            for item in snapshot.get('fill_plan',[])}
    content,checks=render_template(template,{'报告字段':snapshot['fields'],'字段状态':states,'来源文件':snapshot.get('sources',[]),'尽调材料状态':snapshot.get('diligence',{}),'贷款类型':snapshot.get('loan_type',''), '授信建议':snapshot.get('credit_assessment'),'外数查询':snapshot.get('external_data')},with_sources=False)
    if checks['unknown_tokens'] or checks.get('missing_template_tokens') or checks.get('residual_tokens'):
        raise ValueError('template_contract_mismatch')
    return content,checks

def elapsed_between(start,end=None):
    try:
        a=datetime.fromisoformat(start);b=datetime.fromisoformat(end) if end else datetime.now(timezone.utc)
        return max(0,round((b-a).total_seconds(),1))
    except (TypeError,ValueError):return 0

def parallel_estimate(values,workers):
    """Estimate wall-clock duration with the same bounded file parallelism."""
    lanes=[0.0]*max(1,workers)
    for value in sorted((max(0,float(v or 0)) for v in values),reverse=True):
        index=min(range(len(lanes)),key=lanes.__getitem__);lanes[index]+=value
    return round(max(lanes,default=0))

_TERMINAL_TIMING = {'extracted', 'needs_review', 'needs_classification', 'failed', 'interrupted', 'duplicate', 'reference'}


def _batch_timing_parts(task, effective_workers):
    active = task.get('status') in {'queued', 'processing', 'uploading'}
    start = task.get('batch_started_at') or task.get('started_at') or task.get('created_at')
    if active:
        elapsed = elapsed_between(start)
    elif task.get('batch_actual_seconds') is not None or task.get('actual_seconds') is not None:
        elapsed = max(0, task.get('batch_actual_seconds') if task.get('batch_actual_seconds') is not None else task.get('actual_seconds'))
    else:
        end = task.get('batch_completed_at') or task.get('completed_at')
        elapsed = elapsed_between(start, end) if end else 0
    batch = task.get('batch_file_ids') or []
    files = [f for f in task.get('files', []) if (not batch or f.get('id') in batch)
             and f.get('duplicate_of') is None and f.get('role') != 'reference_output'
             and f.get('status') not in {'duplicate', 'reference'}]
    pending = [f for f in files if f.get('status') not in _TERMINAL_TIMING]
    if task.get('status') not in {'queued', 'processing', 'uploading'} or not pending:
        return elapsed, 0, 0
    def amount(value, default=0):
        try:
            value = float(value)
            return max(0, value) if math.isfinite(value) else default
        except (TypeError, ValueError):
            return default
    remaining = []
    for f in pending:
        initial = amount(f.get('initial_estimated_seconds') or f.get('estimated_seconds'), 8) or 8
        if f.get('status') in {'queued','retry_queued'}:
            value = initial
        else:
            value = amount(f.get('remaining_seconds'), initial)
            since = f.get('remaining_updated_at') or f.get('started_at')
            value = max(3, value - elapsed_between(since)) if since else max(3, value)
        remaining.append(value)
    queue_rem = parallel_estimate(remaining, effective_workers)
    max_single = max(remaining, default=0)
    # A failed file is terminal, but its premature failure is not throughput evidence.
    done = [f for f in files if f.get('status') in {'extracted','needs_review','needs_classification'}]
    w_done = sum(amount(f.get('initial_estimated_seconds') or f.get('estimated_seconds')) for f in done)
    blended = queue_rem
    if len(done) >= 5 and elapsed >= 20 and w_done > 0:
        empirical = elapsed * sum(remaining) / w_done
        alpha = min(.85, len(done) / 15.0)
        blended = (1 - alpha) * queue_rem + alpha * empirical
    return elapsed, max(3, round(max(blended, max_single))), max_single


def estimate_batch_timing(task, effective_workers):
    elapsed, remaining, _ = _batch_timing_parts(task, effective_workers)
    return {'estimated_remaining_seconds': remaining,
            'estimated_total_seconds': round(elapsed + remaining)}


def reusable_parse(cached, digest):
    if cached.get('parser_version') != '0.5.0' and any(b.get('method', '').startswith(('apple_vision', 'rapid', 'tesseract')) for b in cached.get('blocks', [])):
        return False
    if cached.get('parser_version') not in {'0.4.0', '0.5.0'} and Path(cached.get('filename','')).suffix.lower() in {'.doc','.docx','.xlsx','.wps','.rtf','.odt'}:
        return False
    if cached.get('failed_units'):return False
    if cached.get('parser_version') not in {'0.3.1','0.4.0','0.5.0'} and any(b.get('method','').startswith('apple_vision') for b in cached.get('blocks',[])):
        return False  # Re-run old flattened OCR when this file is explicitly retried.
    if cached.get('sha256') != digest or cached.get('failed_pages') or not cached.get('blocks'):
        return False
    if cached.get('status') == 'parsed':
        return True
    # Successful OCR fallback keeps its diagnostic warning. Reuse those pages
    # on extraction retry without repeating a failed MinerU request.
    pages = cached.get('expected_pages')
    return (cached.get('status') == 'partial' and type(pages) is int and pages > 0
            and set(cached.get('processed_pages', [])) == set(range(1, pages + 1))
            and {b.get('page') for b in cached['blocks']} == set(range(1, pages + 1)))


def initial_estimate(name,size,pages=1,engine='auto'):
    """Conservative startup estimate; replaced by live throughput after first chunk."""
    ext=Path(name).suffix.lower();pages=max(1,pages or 1);mb=size/(1024*1024)
    if ext=='.pdf':seconds=12+18*math.ceil(pages/4)+(8*pages if engine=='ocr' else 0)
    elif ext in {'.png','.jpg','.jpeg'}:seconds=24+4*mb
    elif ext in {'.xlsx','.xls'}:seconds=18+5*mb
    else:seconds=14+3*mb
    return int(max(8,min(seconds,360)))

def _all_values(data):
    values=[]
    for item in data.get('fields',[]):
        if isinstance(item,dict) and item.get('value'):values.append(str(item['value']))
    return list(dict.fromkeys(values))


def _values_for(data,names):
    return list(dict.fromkeys(str(x['value']).strip() for x in data.get('fields',[])
        if isinstance(x,dict) and x.get('field') in names and x.get('value')
        and (x.get('field') not in PERSON_NAME_FIELDS or is_valid_person_name(x.get('value')))))


def apply_subject_checks(task):
    """Explain whether each file belongs to the borrower or a linked party.

    A second company's licence is not automatically an error: guarantor
    licences are legitimate evidence when that company also appears in a
    guarantee document.  Conversely, an arbitrary ID or household register is
    held out of the report until a relationship can be shown.
    """
    from .report_logic import subject_key
    from .report_quality import supplement
    from .fixed_form_readers import reread_cached_form
    for f in task.get('files',[]):
        if f.get('excluded'): continue
        old = f.get('extraction') or {}
        if (old.get('type_id') == 'M03' and old.get('reader') == 'fixed-form-label-v1'
                and f.get('status') in {'extracted', 'needs_review'} and f.get('duplicate_of') is None
                and f.get('role') != 'reference_output' and not f.get('review_receipt')):
            # Historical OCR could keep the split label in the name, or remove the name as a false conflict.
            names = [i.get('value', '') for i in old.get('fields', []) if i.get('field') == '申请人名称']
            split_label = any(name.startswith('称') and subject_key(name[1:]) == subject_key(task.get('company'))
                              for name in names)
            empty_conflict = any(c.get('field') == '申请人名称' and not c.get('values') for c in old.get('conflicts', []))
            if split_label or empty_conflict:
                fixed = reread_cached_form(f)
                if fixed and fixed.get('meta', {}).get('申请人名称') and not fixed.get('conflicts'):
                    # Only repair this historical field. Keep decisions and evidence for every other field.
                    name = fixed['meta']['申请人名称']
                    old['fields'] = [i for i in old['fields'] if i['field'] != '申请人名称'] + [name]
                    old.setdefault('meta', {})['申请人名称'] = name
                    for rec in old.get('records', []):
                        rec['fields']['申请人名称'] = name
                    old['conflicts'] = [c for c in old.get('conflicts', []) if c['field'] != '申请人名称']
                    old['business_field_count'] = len(old['fields'])
        if f.get('extraction'):f['extraction']=supplement(f)
    files=[f for f in task.get('files',[]) if not f.get('excluded')];borrower=subject_key(task.get('company'))
    for f in task.get('files',[]):
        if f.get('excluded'):
            f['subject_check']={'status':'excluded','label':'已舍弃（不纳入报告）','subjects':[], 'reason':'已由操作人舍弃，不参与报告回填；可随时恢复纳入'}
    all_text={f['id']:' '.join(_all_values(f.get('extraction') or {})) for f in files}
    relation_blob=compact(' '.join(all_text.values()))
    from .material_routes import controller_names
    known_people=controller_names(task)
    for f in files:
        data=f.get('extraction') or {};tid=data.get('type_id')
        if f.get('status') not in {'extracted', 'needs_review'} or f.get('duplicate_of') is not None or f.get('role') == 'reference_output':
            continue
        if tid=='M04':
            for name in _values_for(data, {'股东名称'}):
                name = compact(name)
                if is_valid_person_name(name):
                    known_people.add(name)
            for rec in data.get('records',[]):
                fields=rec.get('fields',{});flag=fields.get('是否实际控制人',{}).get('value','')
                name=fields.get('股东名称',{}).get('value','')
                if is_valid_person_name(name):known_people.add(compact(name))
        if tid=='M05' and f.get('subject_role')=='controller':
            names = {compact(x) for x in _values_for(data,{'姓名'}) if x}
            if len(names) == 1:
                known_people.update(names)
        if tid in {'M29','M32','M33','M34'}:
            for value in _values_for(data,{'担保人或反担保人','授权人或被查询主体','人员姓名'}):
                for name in re.split(r'[、，,；;和与/\s]+', value):
                    if is_valid_person_name(name):
                        known_people.add(name)
    # A marriage certificate or household register expands the known family
    # only when at least one person is already linked to the case.
    for f in files:
        data=f.get('extraction') or {}
        if f.get('status') not in {'extracted', 'needs_review'} or f.get('duplicate_of') is not None or f.get('role') == 'reference_output':continue
        for part in data.get('sub_extractions', []) if data.get('type_id') == 'MIX_PERSONAL' else [data]:
            if part.get('type_id') not in {'M08','M09'}:continue
            names=_values_for(part,{'户主','户主姓名','成员姓名','男方姓名','女方姓名','持证人'})
            if known_people.intersection(compact(n) for n in names):known_people.update(compact(n) for n in names)

    strict_company={'M03','M04','M11','M31','M35','M36','M38','M39'}
    company_fields={'申请人名称','企业名称','公司名称','申请人或借款人','客户名称','account_name','纳税人名称','借款人'}
    for f in files:
        data=f.get('extraction') or {};tid=data.get('type_id')
        if data.get('archive_kind') == 'photo_evidence' and not f.get('error'):
            f['subject_check']={'status':'not_applicable','label':'影像存证','subjects':[], 'reason':'仅保留影像，主体及业务含义由人工核对'};continue
        if f.get('role')=='reference_output':
            f['subject_check']={'status':'reference','label':'成品参考','subjects':[],'reason':'不作为本次客户证据'};continue
        if f.get('status') in {'failed','interrupted','needs_classification'}:
            f['subject_check']={'status':'unknown','label':'尚未判断','subjects':[],'reason':'文件未完成识别'};continue
        subjects=_values_for(data,company_fields)
        if tid == 'M39' and not subjects and data.get('subject_assumed') and data.get('records'):
            f['subject_check']={'status':'assumed_borrower','label':'默认纳入·待核归属','subjects':[], 'reason':'原件未填写编制单位，已默认按当前客户纳入报告，请核对归属；如非本客户可点击舍弃'};continue
        if tid in strict_company and not subjects:
            f['subject_check']={'status':'unverified','label':'主体待确认','subjects':[],
                                'reason':'未读取到明确企业名称，已有明细不能直接归属于本次借款人'};continue
        compact_subjects=[subject_key(x) for x in subjects]
        if borrower and borrower in compact_subjects:
            f['subject_check']={'status':'borrower','label':'本次借款人','subjects':subjects,'reason':'材料主体与入口客户一致'};continue
        if subjects:
            linked=[x for x in subjects if compact(x) and compact(x)!=borrower and relation_blob.count(compact(x))>1]
            if linked:
                f['subject_check']={'status':'related','label':'关联主体','subjects':subjects,'reason':'该主体在担保或其他本次材料中出现'};continue
            if tid in strict_company:
                f['subject_check']={'status':'mismatch','label':'主体不一致','subjects':subjects,'reason':'未找到与本次借款人或关联担保的连接'};continue
        if tid=='MIX_PERSONAL':
            people=_values_for(data,{'姓名','户主','户主姓名','成员姓名','男方姓名','女方姓名','持证人'})
            if any(compact(x) in known_people for x in people):
                f['subject_check']={'status':'related','label':'相关人员材料','subjects':people,'reason':'其中人员与已确认的实际控制人、担保人、股东或家庭成员匹配'}
            else:
                f['subject_check']={'status':'unverified','label':'关系待确认','subjects':people,'reason':'未找到与已确认相关人员的连接'}
            continue
        if tid=='M05':
            people=_values_for(data,{'姓名'})
            if any(compact(x) in known_people for x in people):
                f['subject_check']={'status':'related','label':'相关人员','subjects':people,'reason':'姓名与实际控制人或担保关系一致'}
            else:f['subject_check']={'status':'unverified','label':'关系待确认','subjects':people,'reason':'无法从其他材料确认该身份证与本次客户的关系'}
            continue
        if tid in {'M08','M09'}:
            people=_values_for(data,{'户主','户主姓名','成员姓名','男方姓名','女方姓名','持证人'})
            if any(compact(x) in known_people for x in people):
                f['subject_check']={'status':'related','label':'家庭关联材料','subjects':people,'reason':'与已确认的实际控制人或家庭成员匹配'}
            else:f['subject_check']={'status':'unverified','label':'关系待确认','subjects':people,'reason':'未找到与已确认相关人员的连接'}
            continue
        f['subject_check']={'status':'not_applicable','label':'业务材料','subjects':subjects,'reason':'该类型不仅凭单一主体名称判定归属'}


def report_candidates(task):
    from .material_routes import compose_report
    fields,warnings=compose_report(task)
    apply_external_fields(task,fields,warnings)
    return fields,list(dict.fromkeys(warnings))

def refresh_report_fields(task):
    prior=task.get('fields',{})
    task['fields'],task['warnings']=report_candidates(task)
    task.pop('review_refresh_fields',None)
    for key,item in prior.items():
        if key in task['fields'] and item.get('source')=='manual':
            task['fields'][key]={**item, 'value':str(item.get('value') or '').strip().removesuffix('个月').strip()} if key == '授信期限' else item
    # Recalculate only the application-derived summaries after restoring edits.
    fields = task['fields']
    def sync(dst, src, transform=lambda value: value):
        source, target = fields.get(src, {}), fields.get(dst, {})
        if dst in fields and source.get('value') and target.get('source') not in {'manual', 'conflict'}:
            fields[dst] = {'value': transform(str(source['value'])), 'source': 'derived', 'evidence': source.get('evidence', [])}
    for dst, src in [('授信用途_授信综述','授信用途_借款人申请'), ('本次授信用途','授信用途_借款人申请'), ('利率_授信综述','利率_借款人申请'), ('担保方式_授信综述','担保方式_借款人申请'), ('授信期限','期限_借款人申请')]:
        sync(dst, src, (lambda v: v.strip().removesuffix('个月').strip()) if dst == '授信期限' else (lambda v: v))
    if '续贷' in str(fields.get('申请产品', {}).get('value', '')):
        for dst, value in [('is_续贷','☑'), ('is_新增','□'), ('续贷',str(task['amount_wan'])), ('新增','—')]:
            if dst in fields and fields[dst].get('source') not in {'manual', 'conflict'}:
                fields[dst] = {'value': value, 'source': 'derived', 'evidence': fields['申请产品'].get('evidence', [])}
    from .material_state import field_gaps, attach_field_review_alerts
    field_gaps(task,task['fields'])
    task['diligence']=assess_case(task,task['fields'])
    update_assessment(task)
    attach_field_review_alerts(task,task['fields'])
    receipt = task.get('mapping_receipt')
    if receipt is not None:
        receipt['total'] = sum(v.get('source') != 'not_applicable' for v in task['fields'].values())
        receipt['populated'] = sum(bool(str(v.get('value') or '').strip()) and v.get('source') not in {'not_applicable', 'conflict'} for v in task['fields'].values())
    if task['credit_assessment']['status'] != 'review_ready':task['diligence']['formal_ready']=False

def apply_review_edits(task, supplied):
    allowed = mapping_for(task['template'])
    if not isinstance(supplied, dict) or any(k not in allowed or k in MANAGED_FIELDS or not isinstance(v, str) or len(v)>20000 for k,v in supplied.items()):
        raise HTTPException(422, 'invalid_fields')
    changes = {}
    for key, value in supplied.items():
        if key == '授信期限': value = value.strip().removesuffix('个月').strip()
        old = task['fields'][key]
        if old['value'] == value:continue
        original = old.get('original_value', old['value'] if old.get('evidence') else '')
        task['fields'][key] = {**old, 'value':value, 'source':'manual', 'original_value':original}
        changes[key] = {'before':old['value'], 'after':value}
    if changes:
        task.setdefault('review_history', []).append({'at':now(), 'changes':changes})
        task['review_revision'] = task.get('review_revision', 0) + 1
    refresh_report_fields(task)
    return changes

def report_materials(task):
    """Lossless reviewed extraction appended to Word; no unsupported template guess."""
    result=[]
    for f in task['files']:
        if f.get('excluded') or f.get('role')=='reference_output':continue
        data=f.get('extraction') or {}
        fields=[]
        for item in data.get('fields',[]):
            if isinstance(item,dict) and item.get('field') and item.get('value'):
                fields.append({'field':str(item['field']),'value':str(item['value']),
                               'page':item.get('page'),'locator':item.get('locator')})
        result.append({'filename':f['name'],'type':data.get('name') or data.get('type_id') or '未识别',
                       'status':f.get('status','unknown'),'fields':fields,
                       'warnings':data.get('warnings',[])})
    return result

def actionable_warnings(task):
    """Keep raw diagnostics in each file, but show only issues a reviewer can act on."""
    raw={f"{f['name']}：{w}" for f in task.get('files',[]) for w in (f.get('extraction') or {}).get('warnings',[])}
    shown=[]
    for warning in task.get('warnings',[]):
        if warning in raw or warning.startswith('以下材料未提取到有效字段：'):continue
        shown.append(warning)
    for f in task.get('files',[]):
        if f.get('excluded'): continue
        data=f.get('extraction') or {};coverage=data.get('coverage') or {};failed=data.get('failed_chunks') or []
        if failed:
            shown.append(f"{f['name']}：{len(failed)}/{coverage.get('total_chunks',len(failed))} 个抽取批次失败，可单独重试。")
        if data.get('conflicts') and data.get('type_id') not in {'M10','M12','M18','M22','M39'}:
            shown.append(f"{f['name']}：发现 {len(data['conflicts'])} 个跨页字段冲突，请核对原文。")
        pages=coverage.get('failed_pages') or []
        if pages:shown.append(f"{f['name']}：第 {','.join(map(str,pages))} 页解析失败。")
    return list(dict.fromkeys(shown))

_TOKEN_MEMO: OrderedDict[tuple, tuple[object, str]] = OrderedDict()

def review_token(file):
    # Reviewing acknowledges this exact result; retry/classification changes invalidate it.
    ext = file.get('extraction')
    if isinstance(ext, dict) and len(ext.get('fields') or ()) > 20:
        key = (
            id(ext),
            file.get('sha256'),
            file.get('status'),
            file.get('requested_type'),
            file.get('subject_role'),
            file.get('finished_at'),
        )
        hit = _TOKEN_MEMO.get(key)
        if hit is not None and hit[0] is ext:
            _TOKEN_MEMO.move_to_end(key)
            return hit[1]
        value = {k: file.get(k) for k in ('sha256', 'status', 'requested_type', 'subject_role', 'extraction', 'finished_at')}
        digest = hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        _TOKEN_MEMO[key] = (ext, digest)
        if len(_TOKEN_MEMO) > 256:
            _TOKEN_MEMO.popitem(last=False)
        return digest
    value={k:file.get(k) for k in ('sha256','status','requested_type','subject_role','extraction','finished_at')}
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True).encode()).hexdigest()

def _extract_task_meta(t):
    return {
        'id': t.get('id'),
        'company': t.get('company'),
        'amount_wan': t.get('amount_wan'),
        'loan_type': t.get('loan_type'),
        'template': t.get('template'),
        'engine': t.get('engine'),
        'status': t.get('status'),
        'message': t.get('message'),
        'revision': t.get('revision', 0),
        'created_at': t.get('created_at'),
        'completed_at': t.get('completed_at'),
        'started_at': t.get('started_at'),
        'batch_started_at': t.get('batch_started_at'),
        'batch_completed_at': t.get('batch_completed_at'),
        'batch_actual_seconds': t.get('batch_actual_seconds'),
        'actual_seconds': t.get('actual_seconds'),
        'batch_file_ids': t.get('batch_file_ids'),
        'batch_id': t.get('batch_id'),
        'deleted_at': t.get('deleted_at'),
        'files_count': len(t.get('files') or ()),
        'reports_count': len(t.get('reports') or ()),
        'submission_history': t.get('submission_history') or [],
        'timing_files': [
            {
                'name': f.get('name', ''),
                'timing_version': f.get('timing_version'),
                'actual_seconds': f.get('actual_seconds'),
                'page_count': f.get('page_count', 1),
                'type_id': (f.get('extraction') or {}).get('type_id'),
            }
            for f in (t.get('files') or ())
            if f.get('actual_seconds')
        ],
    }

class Workflow:
    def __init__(self,settings,clients,parser):
        self.s=settings;self.clients=clients;self.parser=parser
        self.external=ExternalData(settings,clients)
        self.root=settings.data_dir/'tasks';self.running={};self.pending_uploads=set()
        self.gate=asyncio.Semaphore(settings.task_concurrency)
        self.file_limit=asyncio.Semaphore(max(settings.file_concurrency,settings.model_concurrency+settings.ocr_concurrency))
        self.file_tasks={};self.retry_queues={};self.cancelled_files=set();self.states={}
        self.admission=Admission()
        self.reservations={}
        self.upload_permits={}
        self.active_owners={}
        self._meta_cache={}
        self._disk_cache=OrderedDict()
        self._review_cache=OrderedDict()
        self._save_guard=threading.Lock()
        self._save_locks={}
        self._save_sequence={}
        self._save_committed={}
        self._batch_timing_cache=OrderedDict()

    def batch_timing(self, task):
        workers = min(self.s.file_concurrency, max(1, self.s.model_concurrency + self.s.ocr_concurrency))
        elapsed, remaining, max_single = _batch_timing_parts(task, workers)
        tid = task.get('id')
        batch_key = (task.get('batch_id'), task.get('batch_started_at'), tuple(sorted(task.get('batch_file_ids') or [])))
        previous = self._batch_timing_cache.get(tid)
        tick = time.monotonic()
        if remaining and previous and previous[0] == batch_key:
            prior, last = previous[1:]
            # Bound adjustment per elapsed time, not per request: multiple views may poll concurrently.
            allowance = max(5.0, prior * .2) * max(0, tick - last) / 5.0
            remaining = max(math.ceil(max_single), round(max(prior - allowance, min(prior + allowance, remaining))))
        if tid is not None:
            self._batch_timing_cache[tid] = (batch_key, remaining, tick)
            self._batch_timing_cache.move_to_end(tid)
            if len(self._batch_timing_cache) > 128:
                self._batch_timing_cache.popitem(last=False)
        return {'estimated_remaining_seconds': remaining,
                'estimated_total_seconds': round(elapsed + remaining),
                'effective_workers': workers}

    def reserve(self, key):
        # One event loop owns this state; service.lock forbids another worker
        # for the same data directory. No await occurs in this check/update.
        self.expire_upload_permits()
        if key in self.running or key in self.reservations.values():
            raise HTTPException(409,'task_already_processing')
        if len(self.running)+len(self.reservations) >= self.s.task_concurrency+self.s.task_queue_capacity:
            raise HTTPException(429,'queue_full')
        reservation=uuid.uuid4().hex
        self.reservations[reservation]=key
        return reservation

    def expire_upload_permits(self):
        for permit,entry in list(self.upload_permits.items()):
            if not entry['active'] and time.monotonic()>=entry['expires']:
                self.upload_permits.pop(permit,None)
                self.reservations.pop(permit,None)

    def take_upload_permit(self, permit, owner, key, tid):
        self.expire_upload_permits()
        entry=self.upload_permits.get(permit)
        if not entry or entry['active'] or (entry['owner'],entry['key'],entry['tid'])!=(owner,key,tid):
            raise HTTPException(409,'upload_reservation_expired')
        entry['active']=True
        return permit

    def release_reservation(self, permit):
        self.upload_permits.pop(permit,None)
        self.reservations.pop(permit,None)

    def schedule(self, tid, initial_ids=None, force_ids=None, external_retry=False, owner=None):
        if tid in self.running:
            raise HTTPException(409,'task_already_processing')
        self.active_owners[tid]=owner
        self.running[tid]=asyncio.create_task(self.process(tid,initial_ids,force_ids,external_retry))

    def session_id(self, request):
        cookie=request.cookies.get('dd_browser','')
        token,sep,signature=cookie.partition('.')
        expected=hmac.new(self.source_link_key(),token.encode(),hashlib.sha256).hexdigest()
        if not sep or len(token)!=64 or not hmac.compare_digest(signature,expected):
            return None
        return hashlib.sha256(token.encode()).hexdigest()

    def issue_session(self):
        token=secrets.token_hex(32)
        signature=hmac.new(self.source_link_key(),token.encode(),hashlib.sha256).hexdigest()
        return token+'.'+signature

    def _meta_for(self, path: Path):
        st = path.stat()
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        key = str(path)
        if st.st_size >= 65536:
            cached = self._meta_cache.get(key)
            if cached and cached[0] == sig:
                return cached[1]
        raw = json.loads(path.read_text())
        meta = _extract_task_meta(raw)
        if st.st_size >= 65536:
            self._meta_cache[key] = (sig, meta)
        return meta

    def submission(self, owner, key):
        if not owner or not key:
            return None
        for path in self.root.glob('*/task.json'):
            try:
                meta = self._meta_for(path)
            except (OSError, ValueError):
                continue
            if any(entry.get('owner')==owner and entry.get('key')==key
                   for entry in meta.get('submission_history',[])):
                return {'id':meta['id'],'status':meta['status']}
        return None
    def folder(self,tid):
        if len(tid)!=32 or any(c not in '0123456789abcdef' for c in tid):raise HTTPException(404,'task_not_found')
        return self.root/tid
    def _normalize_task_files(self, task):
        for file in task.get('files',[]):
            if file.get('status')=='failed' and file.get('error') in {'material_type_needs_review','image_requires_review','mixed_material_requires_split'}:
                file['status']='needs_classification'
        return task
    def read_readonly(self, tid, include_deleted=False):
        p = self.folder(tid) / 'task.json'
        if not p.exists():
            raise HTTPException(404, 'task_not_found')
        st = p.stat()
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        if st.st_size >= 65536:
            cached = self._disk_cache.get(tid)
            if cached and cached[0] == sig:
                self._disk_cache.move_to_end(tid)
                task = cached[1]
                if task.get('deleted_at') and not include_deleted:
                    raise HTTPException(404, 'task_not_found')
                return sig, task
        task = self._normalize_task_files(json.loads(p.read_text()))
        if st.st_size >= 65536:
            self._disk_cache[tid] = (sig, task)
            if len(self._disk_cache) > 6:
                self._disk_cache.popitem(last=False)
            self._meta_cache[str(p)] = (sig, _extract_task_meta(task))
        if task.get('deleted_at') and not include_deleted:
            raise HTTPException(404, 'task_not_found')
        return sig, task
    def _task_folder_size(self, folder: Path) -> int:
        total = 0
        try:
            for item in folder.rglob('*'):
                try:
                    if not item.is_symlink() and item.is_file():
                        total += item.stat().st_size
                except OSError:
                    continue
        except OSError:
            pass
        return total

    def _purge_deleted_task(self, tid: str):
        folder = self.folder(tid)
        if folder.is_symlink() or folder.resolve().parent != self.root.resolve():
            raise HTTPException(403, 'forbidden_path')
        if tid in self.pending_uploads:
            raise HTTPException(409, '正在补充材料，请稍后再试')
        t = self.read(tid, include_deleted=True)
        if not t.get('deleted_at'):
            raise HTTPException(409, '请先将档案移入回收站后再彻底删除')
        runner = self.running.get(tid)
        if (
            t.get('status') in {'uploading', 'queued', 'processing', 'generating'}
            or (runner and not runner.done())
            or tid in self.reservations.values()
        ):
            raise HTTPException(409, '档案正在处理，请完成后再删除')
        with self._save_guard:
            lock = self._save_locks.setdefault(tid, threading.Lock())
        freed_bytes = 0
        with lock:
            if folder.is_symlink() or folder.resolve().parent != self.root.resolve():
                raise HTTPException(403, 'forbidden_path')
            if not folder.exists():
                raise HTTPException(404, 'task_not_found')
            freed_bytes = self._task_folder_size(folder)
            shutil.rmtree(folder)
            self._disk_cache.pop(tid, None)
            self._review_cache.pop(tid, None)
            self._meta_cache.pop(str(folder / 'task.json'), None)
            self._batch_timing_cache.pop(tid, None)
            self.states.pop(tid, None)
            self.running.pop(tid, None)
            self.active_owners.pop(tid, None)
            self.file_tasks.pop(tid, None)
            self.retry_queues.pop(tid, None)
        with self._save_guard:
            self._save_sequence.pop(tid, None)
            self._save_committed.pop(tid, None)
            self._save_locks.pop(tid, None)
        return {'purged': tid, 'company': t.get('company', ''), 'freed_bytes': freed_bytes}

    def read(self,tid,include_deleted=False):
        p=self.folder(tid)/'task.json'
        if not p.exists():raise HTTPException(404,'task_not_found')
        task=self._normalize_task_files(json.loads(p.read_text()))
        if task.get('deleted_at') and not include_deleted:raise HTTPException(404,'task_not_found')
        return task
    def _next_save(self,tid):
        with self._save_guard:
            lock=self._save_locks.setdefault(tid,threading.Lock())
            sequence=self._save_sequence.get(tid,0)+1
            self._save_sequence[tid]=sequence
            return lock,sequence
    def _write_snapshot(self,t,lock,sequence,stream=False):
        tid = t['id']
        with lock:
            if sequence<=self._save_committed.get(tid,0):return
            p=self.folder(tid);p.mkdir(parents=True,exist_ok=True)
            target=p/'task.json'
            temp=p/'task.tmp'
            if stream:
                # Incremental encoding yields the GIL between chunks; a large
                # json.dumps in a thread can still stall the event loop.
                with temp.open('w',encoding='utf-8') as output:
                    json.dump(t,output,ensure_ascii=False,separators=(',',':'))
            else:temp.write_text(json.dumps(t,ensure_ascii=False,separators=(',',':')))
            temp.replace(target)
            self._save_committed[tid]=sequence
            self._disk_cache.pop(tid,None)
            self._review_cache.pop(tid,None)
            try:
                st=target.stat()
                if st.st_size>=65536:
                    self._meta_cache[str(target)]=((st.st_mtime_ns,st.st_size,st.st_ino),_extract_task_meta(t))
                else:
                    self._meta_cache.pop(str(target),None)
            except OSError:
                self._meta_cache.pop(str(target), None)
    def save(self,t):
        lock,sequence=self._next_save(t['id'])
        self._write_snapshot(t,lock,sequence)
    async def save_async(self,t):
        # Snapshot without yielding: background serialization must never traverse
        # a task while file coroutines are mutating its nested state.
        snapshot=snapshot_json(t)
        lock,sequence=self._next_save(snapshot['id'])
        await asyncio.to_thread(self._write_snapshot,snapshot,lock,sequence,True)
    def source_link_key(self):
        """Keep local trial links valid across restarts; intranet reuses its configured service secret."""
        if self.s.service_key:return self.s.service_key.encode()
        path=self.s.data_dir/'source-link.key';self.s.data_dir.mkdir(parents=True,exist_ok=True)
        try:value=path.read_text().strip()
        except FileNotFoundError:
            value=secrets.token_hex(32)
            try:
                with path.open('x') as stream:stream.write(value)
                path.chmod(0o600)
            except FileExistsError:value=path.read_text().strip()
        if len(value)<32:raise RuntimeError('invalid_source_link_key')
        return value.encode()
    def estimate(self,name,size,pages,engine):
        baseline=initial_estimate(name,size,pages,engine);ext=Path(name).suffix.lower();samples=[]
        hinted=(classify_hint(name) or {}).get('type_id')
        for path in sorted(self.root.glob('*/task.json'),key=lambda p:p.stat().st_mtime,reverse=True)[:30]:
            try:old=self._meta_for(path)
            except (OSError,ValueError):continue
            if old.get('engine')!=engine:continue
            for f in old.get('timing_files',[]):
                if f.get('timing_version')!=TIMING_VERSION:continue
                if Path(f.get('name','')).suffix.lower()!=ext or not f.get('actual_seconds'):continue
                old_type=f.get('type_id')
                if hinted and old_type and hinted!=old_type:continue
                units=math.ceil(max(1,f.get('page_count',1))/4) if ext=='.pdf' else 1
                samples.append(float(f['actual_seconds'])/units)
        if not samples:return baseline
        units=math.ceil(max(1,pages)/4) if ext=='.pdf' else 1
        learned=statistics.median(samples[-20:])*units
        return round(max(5,min(360,.7*learned+.3*baseline)))
    def recover(self):
        self.root.mkdir(parents=True,exist_ok=True)
        for p in self.root.glob('*/task.json'):
            t=json.loads(p.read_text())
            active={'queued','retry_queued','parsing','classifying','extracting'}
            stale_files=[f for f in t.get('files',[]) if f.get('status') in active]
            if t['status'] in {'queued','processing'} or stale_files:
                for f in stale_files:
                    f.update(status='interrupted',error='服务重启导致处理中断',finished_at=now(),remaining_seconds=0)
                t.update(status='interrupted',message='服务重启导致处理中断，可继续处理已保存的文件。');self.save(t)
            elif t.get('status')=='failed' and any(
                f.get('status') in {'extracted','needs_review'} and bool((f.get('extraction') or {}).get('fields'))
                for f in t.get('files',[])
            ):
                t.update(
                    status='generated' if t.get('reports') else 'review',
                    message='个别重试材料未抽出新字段，其余已识别材料可正常审稿与导出。',
                )
                self.save(t)
            else:
                try:
                    st = p.stat()
                    if st.st_size >= 65536:
                        self._meta_cache[str(p)] = ((st.st_mtime_ns, st.st_size, st.st_ino), _extract_task_meta(t))
                except OSError:
                    pass
    async def close(self):
        for t in list(self.running.values()):t.cancel()
        await asyncio.gather(*list(self.running.values()),return_exceptions=True)
    async def process(self,tid,initial_ids=None,force_ids=None,external_retry=False):
        t=self.read(tid)
        external_only=external_retry and initial_ids is not None and not initial_ids
        self.states[tid]=t;force_ids=set(force_ids or [])
        pending_saves=[]
        last_progress_save=time.monotonic()
        async def save_now():
            nonlocal pending_saves
            pending,pending_saves=pending_saves,[]
            if pending:await asyncio.gather(*pending)
            await self.save_async(t)
        def save_progress():
            nonlocal last_progress_save
            current=time.monotonic()
            if current-last_progress_save>=1.5 and not any(not item.done() for item in pending_saves):
                last_progress_save=current
                pending_saves.append(asyncio.create_task(self.save_async(t)))
        try:
            async with self.gate:
                batch_ids=set(initial_ids) if initial_ids is not None else {f['id'] for f in t['files']}
                if external_only:
                    t.update(status='processing',message='核验外数查询状态')
                else:
                    t.update(status='processing',message='开始解析材料',batch_started_at=now(),
                             batch_completed_at=None,batch_actual_seconds=None,batch_file_ids=sorted(batch_ids))
                if not t.get('started_at'):t['started_at']=now()
                await save_now()
                progress_state={f['id']:(0,0) for f in t['files']}
                def update_message():
                    finished=sum(f.get('status') in {'extracted','needs_review','needs_classification','failed','interrupted','reference','duplicate'} for f in t['files'])
                    active=[f"{f['name']} {progress_state[f['id']][0]}/{progress_state[f['id']][1]}块"
                            for f in t['files'] if f.get('status')=='extracting']
                    t['message']=f"并行处理 {finished}/{len(t['files'])} 个文件"+(('；'+'，'.join(active[:3])) if active else '')
                async def process_file(f):
                  async with self.file_limit:
                    key=(tid,f['id'])
                    if key in self.cancelled_files:
                        f.update(status='interrupted',remaining_seconds=0,finished_at=now());await save_now();return
                    if f.get('duplicate_of') is not None:
                        f.update(status='duplicate',remaining_seconds=0,finished_at=now());update_message();await save_now();return
                    existing=f.get('extraction') or {}
                    recheck=f.get('pending_recheck')
                    if f['id'] not in force_ids and existing.get('coverage',{}).get('complete') and existing.get('fields'):
                        # Resume after restart without paying for or altering completed work.
                        f['status']=existing.get('status','needs_review');update_message();await save_now();return
                    started=time.monotonic()
                    try:
                        f['timing_version']=TIMING_VERSION
                        f.update(status='parsing',started_at=now(),finished_at=None,error=None,remaining_seconds=f.get('estimated_seconds'),remaining_updated_at=now())
                        update_message();save_progress()
                        source=self.folder(tid)/f['stored']
                        digest=sha256_file(source)
                        reference=REFERENCE_OUTPUTS.get(digest)
                        if reference:
                            f['role']='reference_output'
                            f['parsed']={'sha256':digest,'filename':f['name'],'status':'reference','blocks':[]}
                            f['extraction']={'type_id':None,'name':reference['name'],'role':'reference_output',
                                'purpose':reference['purpose'],'fields':[],'records':[],'warnings':[],
                                'coverage':{'total_chunks':0,'completed_chunks':0,'failed_pages':[],'complete':True},
                                'business_field_count':0,'status':'reference'}
                            f.update(status='reference',finished_at=now(),remaining_seconds=0,
                                     actual_seconds=round(time.monotonic()-started,1))
                            update_message();await save_now();return
                        parse_started=time.monotonic()
                        cached={} if recheck else f.get('parsed') or {}
                        if reusable_parse(cached,digest):
                            doc=ParsedDocument(**{**cached,'blocks':[Block(**b) for b in cached['blocks']]})
                            f['reused_parse']=True
                        else:
                            doc=await self.parser.parse(source,engine=t['engine'])
                            f['reused_parse']=False
                        parse_seconds=round(time.monotonic()-parse_started,1)
                        parse_wait_seconds=0 if f['reused_parse'] else min(parse_seconds,round(doc.timings.get('parse_wait_seconds',0),1))
                        parse_exec_seconds=round(max(0,parse_seconds-parse_wait_seconds),1)
                        doc.filename=f['name'];f['parsed']=doc.to_dict()
                        if doc.status=='failed':raise CapabilityError('no_parsed_content')
                        if doc.status=='image_only':
                            requested=f.get('requested_type',t['type_id'])
                            if requested not in {'M34','M51'}:raise CapabilityError('image_requires_review')
                            f['extraction']={'type_id':requested,'fields':[],'records':[],
                                'warnings':['影像已保存；照片中的主体、地点、时间及业务含义需人工核对，不能由无文字图片自动确认。'],
                                'coverage':{'complete':False,'total_chunks':0,'completed_chunks':0},
                                'status':'needs_review','business_field_count':0}
                            f.update(status='needs_review',finished_at=now(),remaining_seconds=0,
                                     actual_seconds=round(time.monotonic()-started,1))
                            update_message();await save_now();return
                        f.update(status='classifying');save_progress()
                        classify_started=time.monotonic()
                        requested=f.get('requested_type',t['type_id'])
                        cached_type = existing.get('type_id')
                        cached_signature = not recheck and f['reused_parse'] and is_signature_appendix(doc,cached_type,existing,source)
                        photo_kind = None
                        try:
                            type_id = cached_type if cached_signature else requested if requested!='auto' else await classify(doc,self.clients)
                        except CapabilityError as exc:
                            if str(exc) != 'material_type_needs_review' or not (photo_kind := photo_evidence_kind(doc)):
                                raise
                            type_id = photo_kind
                        classify_seconds=round(time.monotonic()-classify_started,1)
                        f['page_count']=doc.expected_pages or max(1,len(doc.blocks))
                        extraction_started=time.monotonic()
                        def progress(current,total):
                            extract_elapsed=max(.1,time.monotonic()-extraction_started)
                            concurrency=max(1,min(self.s.model_concurrency,self.s.file_model_concurrency));waves=max(1,math.ceil(current/concurrency))
                            remaining=max(0,round(extract_elapsed/waves*math.ceil((total-current)/concurrency))) if current else (f.get('estimated_seconds') or 0)
                            elapsed=time.monotonic()-started
                            f.update(status='extracting',completed_chunks=current,total_chunks=total,
                                     remaining_seconds=remaining,remaining_updated_at=now(),estimated_seconds=round(elapsed+remaining))
                            progress_state[f['id']]=(current,total);update_message();save_progress()
                        previous=None if recheck else existing or None
                        strategy=f.pop('next_extraction_strategy','selective')
                        f['extraction'] = photo_evidence_result(photo_kind) if photo_kind else existing if cached_signature and strategy != 'model' else await extract_material(doc,type_id,self.clients,progress,previous=previous,
                            strategy=strategy, **({'review_context':recheck} if recheck else {}))
                        f['extraction'] = await enhance_signature_appendix(doc, type_id, f['extraction'], source, self.clients)
                        f['extraction'] = mark_unreadable_original(doc, f['extraction'])
                        from .source_review import replay_corrections
                        f['extraction']=replay_corrections(f,f['extraction'])
                        extract_seconds=round(time.monotonic()-extraction_started,1)
                        if type_id=='M11':
                            f['business_checks']=bank_checks(f['extraction'])
                            f['extraction']['warnings'].extend(f['business_checks']['warnings'])
                            if f['business_checks']['warnings']:f['extraction']['status']='needs_review'
                        f['status']=f['extraction']['status'];f['finished_at']=now();f['remaining_seconds']=0
                        f['extraction_coverage']=f['extraction'].get('coverage',{})
                        f['actual_seconds']=round(time.monotonic()-started,1)
                        f['stage_timings']={'parse_seconds':parse_seconds,'parse_wait_seconds':parse_wait_seconds,
                            'parse_exec_seconds':parse_exec_seconds,'classify_seconds':classify_seconds,
                            'extract_seconds':extract_seconds,
                            'other_seconds':round(max(0,f['actual_seconds']-parse_seconds-classify_seconds-extract_seconds),1)}
                    except (CapabilityError,ValueError,OSError) as exc:
                        pending=isinstance(exc,CapabilityError) and str(exc) in {'material_type_needs_review','image_requires_review','mixed_material_requires_split'}
                        f.update(status='needs_classification' if pending else 'failed',error=str(exc) if isinstance(exc,CapabilityError) else 'file_processing_failed',
                                 finished_at=now(),remaining_seconds=0,actual_seconds=round(time.monotonic()-started,1))
                    except asyncio.CancelledError:
                        f.update(status='interrupted',error='用户已中断该文件',finished_at=now(),remaining_seconds=0,
                                 actual_seconds=round(time.monotonic()-started,1));await save_now();return
                    except Exception:
                        f.update(status='failed',error='unexpected_file_processing_error',finished_at=now(),remaining_seconds=0)
                    finally:
                        if recheck:
                            f.pop('pending_recheck',None)
                            f['rechecks'][-1].update(status=f['status'],finished_at=now())
                            if f['status'] not in {'extracted','needs_review'} or not f.get('extraction',{}).get('fields'):
                                t.pop('review_refresh_fields',None)
                            await save_now()
                    update_message();await save_now()
                batch=set(batch_ids)
                while batch:
                    # Start heavy/multi-page files first to eliminate tail latency; display order stays unchanged.
                    ordered=sorted((f for f in t['files'] if f['id'] in batch),
                                   key=lambda f:(-int(f.get('page_count',1) or 1),-int(f.get('size_bytes',0) or 0)))
                    tasks={f['id']:asyncio.create_task(process_file(f)) for f in ordered}
                    self.file_tasks.setdefault(tid,{}).update(tasks)
                    await asyncio.gather(*tasks.values(),return_exceptions=True)
                    for fid in tasks:self.file_tasks.get(tid,{}).pop(fid,None)
                    batch=set(self.retry_queues.pop(tid,set()));force_ids.update(batch)
                apply_subject_checks(t)
                t['message']='核验外数查询状态';await save_now()
                # Intranet Dify can invoke paid services. Only the explicit
                # external-query action may submit it, including on new uploads.
                if not (self.s.profile == 'intranet' and self.s.external_provider == 'dify_workflow' and not external_retry):
                    t['external_data']=await self.external.query(t,retry=external_retry,checkpoint=lambda: self.save(t))
                refresh_report_fields(t)
                t['diligence']=assess_case(t,t['fields'])
                failed=[f['name'] for f in t['files'] if f.get('role')!='reference_output' and f.get('duplicate_of') is None and (f['status']=='failed' or not f.get('extraction',{}).get('fields'))]
                if failed:t['warnings'].append('以下材料未提取到有效字段：'+'、'.join(failed))
                if t['diligence']['missing_required']:
                    t['warnings'].append('正式尽调材料仍缺：'+'、'.join(t['diligence']['missing_required'])+'；当前只能生成待补充草稿。')
                identity=t['diligence'].get('identity_check',{})
                if identity.get('status')=='mismatch':
                    details='、'.join(f"{x['file']}识别为{x['name']}" for x in identity.get('mismatches',[]))
                    t['warnings'].append('入口客户名称与主体材料不一致：'+details+'。')
                # Move to review before calculating blockers; while status is
                # processing the validator intentionally reports "still running".
                valid_batch=any(f['id'] in batch_ids and f.get('status') in {'extracted','needs_review'}
                                and bool((f.get('extraction') or {}).get('fields')) for f in t['files'])
                valid_any=any(f.get('status') in {'extracted','needs_review'}
                              and bool((f.get('extraction') or {}).get('fields')) for f in t['files'])
                owner=self.active_owners.get(tid)
                if valid_batch and owner:
                    qualified=t.setdefault('supplement_sessions',[])
                    if owner not in qualified:qualified.append(owner)
                duplicate_only=any(f['id'] in batch_ids and f.get('status')=='duplicate' for f in t['files'])
                t['status']='review' if valid_any or external_only or duplicate_only else 'failed'
                t['generation_blockers']=generation_blockers(t)
                # Per-page/model diagnostics stay under the file detail, not the report banner.
                t['warnings']=actionable_warnings(t)
                t['message']=('本批材料未取得有效识别结果，请查看材料失败原因并重试。' if t['status']=='failed' else
                              '材料存在失败或关系待确认项，可替换单个文件，也可确认缺失后生成草稿。' if t['generation_blockers'] else '请核对异常项和报告字段，再确认生成。')
                if not external_only:
                    t['completed_at']=now();t['batch_completed_at']=t['completed_at']
                    t['actual_seconds']=elapsed_between(t.get('started_at'),t['completed_at'])
                    t['batch_actual_seconds']=elapsed_between(t.get('batch_started_at'),t['batch_completed_at'])
                await save_now()
        except asyncio.CancelledError:
            t.update(status='interrupted',message='任务已中断');await save_now();raise
        except Exception:
            t.update(status='failed',message='处理失败，已保留上传文件，请重试。');await save_now()
        finally:
            self.running.pop(tid,None);self.file_tasks.pop(tid,None);self.states.pop(tid,None)
            self.active_owners.pop(tid,None)

    def router(self):
        router=APIRouter();sessions=set()
        def same_origin(request):
            origin=request.headers.get('origin')
            return not origin or urlsplit(origin).netloc==request.headers.get('host')
        def auth(request):
            if request.method != 'GET' and request.path_params.get('tid') in self.pending_uploads:
                raise HTTPException(409,'正在补充材料，请稍后再试')
            if not same_origin(request):raise HTTPException(403,'origin_not_allowed')
            value=request.headers.get('authorization','')
            if self.s.service_key and hmac.compare_digest(value,'Bearer '+self.s.service_key):return
            if self.s.profile=='local' and request.cookies.get('dd_trial') in sessions:return
            raise HTTPException(401,'unauthorized')
        @router.get('/local')
        async def page(request:Request):
            if self.s.profile!='local':raise HTTPException(404)
            if request.client.host not in {'127.0.0.1','::1','testclient'}:raise HTTPException(403)
            if request.url.hostname not in {'127.0.0.1','localhost','testserver'}:raise HTTPException(403)
            if not same_origin(request):raise HTTPException(403)
            token=secrets.token_urlsafe(32);sessions.add(token)
            if len(sessions)>128:sessions.pop()
            resp=HTMLResponse(Path(__file__).with_name('workbench.html').read_text())
            resp.set_cookie('dd_trial',token,httponly=True,samesite='strict')
            resp.headers['Cache-Control']='no-store';return resp
        @router.get('/api/v2/session')
        async def session_status(request:Request):
            auth(request)
            response=JSONResponse({'ok':True,'profile':self.s.profile})
            if not self.session_id(request):
                response.set_cookie('dd_browser',self.issue_session(),httponly=True,samesite='strict',max_age=31536000,secure=request.url.scheme=='https')
            return response
        @router.get('/api/v2/session/current-task')
        async def session_current_task(request:Request):
            auth(request)
            owner=self.session_id(request)
            latest=('',None)
            if owner:
                for path in self.root.glob('*/task.json'):
                    try:
                        task=self._meta_for(path)
                    except (OSError,ValueError):
                        continue
                    if task.get('deleted_at'):continue
                    for item in task.get('submission_history',[]):
                        if item.get('owner')==owner:
                            timestamp=item.get('at') or task.get('created_at','')
                            if latest[1] is None or timestamp>=latest[0]:latest=(timestamp,task['id'])
            return {'id':latest[1]}
        @router.post('/api/v2/admission')
        async def reserve_admission(request:Request):
            auth(request)
            if not self.s.single_user_gate:
                return {'enabled':False}
            token=self.session_id(request)
            if not token:raise HTTPException(401,'browser_session_required')
            tid=request.query_params.get('task_id')
            eligible=bool(tid and token in self.read(tid).get('supplement_sessions',[]))
            self.expire_upload_permits()
            busy=bool(self.reservations or any(owner != token for owner in self.active_owners.values()))
            token=self.admission.acquire(token,busy,eligible)
            if not token:
                raise HTTPException(409,'another_user_processing')
            return {'enabled':True,'acquired':True}
        @router.post('/api/v2/admission/heartbeat')
        async def heartbeat_admission(request:Request):
            auth(request)
            if self.s.single_user_gate and not self.admission.heartbeat(self.session_id(request)):
                raise HTTPException(409,'admission_expired')
            return {'ok':True}
        @router.post('/api/v2/admission/release')
        async def release_admission(request:Request):
            auth(request)
            token=self.session_id(request)
            if self.s.single_user_gate:self.admission.release(token)
            for permit,entry in list(self.upload_permits.items()):
                if token and entry['owner']==token and not entry['active']:
                    self.release_reservation(permit)
            return {'ok':True}
        @router.get('/api/v2/submissions/{key}')
        async def get_submission(request:Request,key:str):
            auth(request)
            if not re.fullmatch(r'[a-f0-9]{32}',key):raise HTTPException(422,'invalid_submission_key')
            return self.submission(self.session_id(request),key) or {'id':None}
        @router.post('/api/v2/upload-reservations')
        async def reserve_upload(request:Request):
            auth(request);body=await request.json()
            if not isinstance(body,dict):raise HTTPException(422,'invalid_upload_reservation')
            token=self.session_id(request);key=body.get('key');tid=body.get('task_id') or None
            if not token:raise HTTPException(401,'browser_session_required')
            if not isinstance(key,str) or not re.fullmatch(r'[a-f0-9]{32}',key):raise HTTPException(422,'invalid_submission_key')
            if tid is not None and not isinstance(tid,str):raise HTTPException(422,'invalid_task_id')
            prior=self.submission(token,key)
            if prior:
                if tid and prior['id']!=tid:raise HTTPException(409,'submission_key_conflict')
                return prior
            task=self.read(tid) if tid else None
            if task and task['status'] not in {'review','generated','failed','interrupted'}:
                raise HTTPException(409,'task_already_processing')
            self.expire_upload_permits()
            if self.s.single_user_gate:
                self.admission._expire()
                eligible=bool(task and token in task.get('supplement_sessions',[]))
                if token in self.admission.uploading or (self.admission.owner!=token and not (eligible and token in self.admission.activities)):
                    raise HTTPException(409,'admission_expired')
            for permit,entry in self.upload_permits.items():
                if (entry['owner'],entry['key'])==(token,key):
                    if entry['tid']!=tid:raise HTTPException(409,'submission_key_conflict')
                    if entry['active']:raise HTTPException(409,'task_already_processing')
                    return {'permit':permit}
            permit=self.reserve(tid or 'new:'+token)
            self.upload_permits[permit]={'owner':token,'key':key,'tid':tid,'active':False,'expires':time.monotonic()+300}
            return {'permit':permit}
        @router.get('/api/v2/material-types')
        async def types(request:Request):
            auth(request)
            return {'types':[{'id':r['type_id'],'name':r['canonical_name'],'verification':r.get('verification','existing_samples_not_full_acceptance')} for r in REGISTRY],
                    'checklist':checklist_preview(),
                    'supported_extensions':sorted(SUPPORTED_UPLOAD_EXTENSIONS),
                    'profile':self.s.profile,'model':self.s.model_id,'max_task_files':self.s.max_task_files,'version':VERSION, 'routes':route_catalog()}
        @router.get('/api/v2/tasks')
        async def listing(request:Request,deleted:bool=False,summary:bool=False):
            auth(request);result=[]
            keys = ['id','company','amount_wan','loan_type','template','status','message','revision','created_at','completed_at','deleted_at','files_count','reports_count'] if summary else ['id','company','status','created_at','deleted_at']
            for p in sorted(self.root.glob('*/task.json'),key=lambda p:p.stat().st_mtime,reverse=True):
                try:
                    t=self._meta_for(p)
                except (OSError,ValueError):
                    continue
                if bool(t.get('deleted_at'))!=deleted:continue
                timing_task = self.states.get(t.get('id'))
                if timing_task is None and t.get('status') in {'queued', 'processing', 'uploading'}:
                    _, timing_task = self.read_readonly(t['id'])
                result.append({**{k:t.get(k) for k in keys}, **self.batch_timing(timing_task or t)})
                if len(result)>=30:break
            return result
        async def upload_batch(request:Request,existing=None):
            form=await request.form(max_files=self.s.max_task_files,max_fields=8)
            files=form.getlist('files');company=str(form.get('company','')).strip();amount=str(form.get('amount_wan',''))
            if not company or len(company)>160:raise HTTPException(422,'company_required')
            try:code=template_for(amount)
            except Exception:raise HTTPException(422,'amount_must_be_0_to_1000_wan')
            loan_type=str(form.get('loan_type','')).strip()
            review_field=str(form.get('review_field','')).strip()
            if review_field and (existing is None or review_field not in mapping_for(code)):
                raise HTTPException(422,'invalid_review_field')
            if loan_type not in {'','普惠小微流动资金贷款','流动资金贷款'}:
                raise HTTPException(422,'当前三档报告为流动资金贷款模板，所选贷款类型尚无对应报告模板')
            type_id=str(form.get('type_id','auto'));engine=str(form.get('engine','auto'))
            if type_id not in {'auto',*[r['type_id'] for r in REGISTRY]}:raise HTTPException(422,'invalid_type')
            if engine not in {'auto','ocr','native','mineru'}:raise HTTPException(422,'invalid_engine')
            try:
                file_types=json.loads(str(form.get('file_types','[]')))
            except (ValueError,TypeError):raise HTTPException(422,'invalid_file_types')
            if not isinstance(file_types,list) or (file_types and len(file_types)!=len(files)) or any(x not in {'auto',*[r['type_id'] for r in REGISTRY]} for x in file_types):
                raise HTTPException(422,'invalid_file_types')
            if not 1<=len(files)<=self.s.max_task_files or any(not hasattr(f,'read') for f in files):raise HTTPException(422,'files_required')
            task={'id':uuid.uuid4().hex,'company':company,'amount_wan':amount,'loan_type':loan_type,'template':code,'type_id':type_id,'engine':engine,
                  'status':'uploading','created_at':now(),'message':'上传中','files':[],'reports':[],'revision':0,
                  'timing_version':TIMING_VERSION}
            offset=0
            if existing is not None:
                task=json.loads(json.dumps(existing))
                offset=len(task['files'])
                if offset+len(files)>self.s.max_task_files:raise HTTPException(413,f'材料总数不能超过{self.s.max_task_files}份')
                engine=task['engine']
            # Validate the entire batch before writing or changing the existing task.
            total_bytes=sum(f.get('size_bytes',0) for f in task['files'])
            for upload in files:
                if Path(upload.filename or '').suffix.lower() not in SUPPORTED_UPLOAD_EXTENSIONS:
                    raise HTTPException(415,'unsupported_extension')
                if upload.size is not None:
                    if not upload.size:raise HTTPException(422,'empty_file')
                    if self.s.max_bytes and upload.size>self.s.max_bytes:raise HTTPException(413,'upload_limit_exceeded')
                    total_bytes+=upload.size
            folder=self.folder(task['id']);folder.mkdir(parents=True,exist_ok=True)
            ensure_disk_space(folder, sum(upload.size or 0 for upload in files), self.s.min_free_bytes)
            batch_tag=uuid.uuid4().hex
            added_ids=[]
            try:
                total=sum(f.get('size_bytes',0) for f in task['files'])
                seen_hashes={f['sha256']:f['id'] for f in task['files']}

                for index,file in enumerate(files):
                    name=Path(file.filename or 'file').name;ext=Path(name).suffix.lower()
                    if ext not in SUPPORTED_UPLOAD_EXTENSIONS:raise HTTPException(415,'unsupported_extension')
                    fid=str(offset+index);added_ids.append(fid)
                    stored=f'input-{batch_tag}-{fid}{ext}';size=0;hasher=hashlib.sha256()
                    with (folder/stored).open('wb') as stream:
                        while chunk:=await file.read(256*1024):
                            size+=len(chunk);total+=len(chunk)
                            if self.s.max_bytes and size>self.s.max_bytes:raise HTTPException(413,'upload_limit_exceeded')
                            ensure_disk_space(folder,len(chunk),self.s.min_free_bytes)
                            stream.write(chunk);hasher.update(chunk)
                    if not size:raise HTTPException(422,'empty_file')
                    pages=1
                    if ext=='.pdf':
                        try:
                            from .pdf_tables import pymupdf_available
                            if pymupdf_available():
                                import pymupdf
                                with pymupdf.open(str(folder/stored)) as pdf_doc:
                                    pages=len(pdf_doc)
                            else:
                                from pypdf import PdfReader
                                pages=len(PdfReader(folder/stored).pages)
                        except Exception:pages=1
                    digest=hasher.hexdigest();reference=REFERENCE_OUTPUTS.get(digest)
                    duplicate=seen_hashes.get(digest)
                    seen_hashes.setdefault(digest,fid)
                    estimate=1 if reference else self.estimate(name,size,pages,engine)
                    task['files'].append({'id':fid,'name':name,'stored':stored,'size_bytes':size,'page_count':pages,'sha256':digest,
                                          'status':'queued','requested_type':file_types[index] if file_types else type_id,'duplicate_of':duplicate,'estimated_seconds':estimate,'remaining_seconds':estimate,
                                          'initial_estimated_seconds':estimate,'retry_count':0,'queued_at':now(),
                                          'timing_version':TIMING_VERSION,**({'role':'reference_output'} if reference else {})})
            except HTTPException:
                if existing is None:
                    task.update(status='rejected',message='上传被拒绝');self.save(task)
                raise
            finally:
                for file in files:await file.close()
            task.pop('completed_at',None);task.pop('actual_seconds',None)
            if review_field:task['review_refresh_fields']=[review_field]
            task.update(status='queued',message='排队等待处理',batch_id=batch_tag,batch_started_at=now(),
                        batch_completed_at=None,batch_file_ids=sorted(added_ids),
                        initial_estimated_seconds=parallel_estimate(
                            [f['initial_estimated_seconds'] for f in task['files'] if f['id'] in added_ids],self.s.file_concurrency))
            key=request.headers.get('x-submission-key')
            if key:
                task.setdefault('submission_history',[]).append({'key':key,'owner':self.session_id(request),'files':added_ids,'at':now()})
            self.save(task)
            self.schedule(task['id'],initial_ids=added_ids,owner=self.session_id(request))
            return {'id':task['id'],'status':'queued','batch_id':batch_tag}
        @router.post('/api/v2/tasks',status_code=202)
        async def submit(request:Request):
            auth(request)
            token=self.session_id(request)
            key=request.headers.get('x-submission-key')
            if self.s.single_user_gate and not key:raise HTTPException(422,'submission_key_required')
            if key and not re.fullmatch(r'[a-f0-9]{32}',key):raise HTTPException(422,'invalid_submission_key')
            prior=self.submission(token,key)
            if prior:return prior
            reservation=None;submitted=False;began=False
            try:
                permit=request.headers.get('x-upload-permit')
                if self.s.single_user_gate and not permit:raise HTTPException(422,'upload_reservation_required')
                reservation=(self.take_upload_permit(permit,token,key,None) if permit else self.reserve('new:'+str(token)))
                if self.s.single_user_gate and not self.admission.begin(token):
                    raise HTTPException(409,'another_user_processing')
                began=self.s.single_user_gate
                result=await upload_batch(request)
                submitted=True
                return result
            finally:
                if reservation:self.release_reservation(reservation)
                if began:self.admission.end(token,submitted)
        @router.post('/api/v2/tasks/{tid}/files',status_code=202)
        async def append_files(request:Request,tid:str):
            auth(request);t=self.read(tid)
            token=self.session_id(request)
            key=request.headers.get('x-submission-key')
            if self.s.single_user_gate and not key:raise HTTPException(422,'submission_key_required')
            if key and not re.fullmatch(r'[a-f0-9]{32}',key):raise HTTPException(422,'invalid_submission_key')
            prior=self.submission(token,key)
            if prior:
                if prior['id']!=tid:raise HTTPException(409,'submission_key_conflict')
                return prior
            if t['status'] not in {'review','generated','failed','interrupted'} or tid in self.running:
                raise HTTPException(409,'请等待当前材料处理完成再补充')
            eligible=bool(token and token in t.get('supplement_sessions',[]))
            reservation=None;submitted=False;began=False
            try:
                permit=request.headers.get('x-upload-permit')
                if self.s.single_user_gate and not permit:raise HTTPException(422,'upload_reservation_required')
                reservation=(self.take_upload_permit(permit,token,key,tid) if permit else self.reserve(tid))
                if self.s.single_user_gate and not self.admission.begin(token,eligible):
                    raise HTTPException(409,'admission_expired')
                began=self.s.single_user_gate
                self.pending_uploads.add(tid)
                result=await upload_batch(request,t)
                submitted=True
                return result
            finally:
                if reservation:self.release_reservation(reservation)
                self.pending_uploads.discard(tid)
                if began:self.admission.end(token,submitted)
        @router.post('/api/v2/tasks/{tid}/files/{fid}/review')
        async def review_file(request:Request,tid:str,fid:str):
            auth(request);body=await request.json();t=self.read(tid)
            if not isinstance(body,dict):raise HTTPException(422,'invalid_review')
            if t['status'] not in {'review','generated'}:raise HTTPException(409,'材料处理中，请稍后核对')
            f=next((x for x in t['files'] if x['id']==fid),None)
            if not f:raise HTTPException(404,'file_not_found')
            if f.get('status') not in {'extracted','needs_review','reference','duplicate'}:
                raise HTTPException(409,'该材料尚未处理完成')
            token=review_token(f)
            if body.get('token')!=token:raise HTTPException(409,'材料已更新，请重新打开核对')
            f['review_receipt']={'token':token,'confirmed_at':now()}
            self.save(t)
            return {'reviewed':True}
        def _get_enriched_task(tid: str):
            live = self.states.get(tid)
            if live is not None:
                t = copy.deepcopy(live)
                sig = None
            else:
                sig, raw = self.read_readonly(tid)
                if sig is not None:
                    cached = self._review_cache.get(tid)
                    if cached and cached[0] == sig:
                        self._review_cache.move_to_end(tid)
                        return cached[1]
                t = copy.deepcopy(raw)
            # The terminal status becomes visible only after its final durable
            # checkpoint and runner cleanup; otherwise clients can retry while
            # the same task is still being committed.
            if live is not None and tid in self.running and t.get('status') in {'review','failed','interrupted'}:
                t['status']='processing'
            had_fields = bool(t.get('fields'))
            old_message = t.get('message')
            added_actual = False
            for f in t['files']:
                f['extraction_coverage'] = (f.get('extraction') or {}).get('coverage', {})
                f['review_token'] = review_token(f)
                f['reviewed'] = (f.get('review_receipt') or {}).get('token') == f['review_token']
            apply_subject_checks(t)
            for f in t.get('files', []):
                data = f.get('extraction') or {}
                if data.get('type_id') == 'MIX_PERSONAL':
                    data['sub_review_needed'] = personal_sub_review_needed(data)
            if t.get('status') in {'review', 'generated'}:
                refresh_report_fields(t)
            if t.get('fields') and t.get('status') not in {'review', 'generated'}:
                t['diligence'] = assess_case(t, t['fields'])
            t['generation_blockers'] = generation_blockers(t)
            t['warnings'] = actionable_warnings(t)
            if t.get('status') == 'review':
                issues = any(not f.get('excluded') and (f.get('status') in {'failed', 'interrupted'} or (f.get('subject_check') or {}).get('status') in {'mismatch', 'unverified', 'unknown'}) for f in t['files'])
                t['message'] = ('存在失败或关系待确认项：可替换单个文件，也可确认缺失后生成待补充草稿。' if issues
                    else '请核对异常项和报告字段，再确认生成。')
                if not t.get('actual_seconds') and t.get('completed_at'):
                    t['actual_seconds'] = elapsed_between(t.get('started_at') or t.get('created_at'), t['completed_at'])
                    added_actual = True
                if live is None and (not had_fields or old_message != t['message'] or added_actual):
                    save_copy = {
                        **t,
                        'files': [
                            {k: v for k, v in f.items() if k not in {'extraction_coverage', 'review_token', 'reviewed'}}
                            for f in t.get('files', [])
                        ],
                    }
                    self.save(save_copy)
                    p = self.folder(tid) / 'task.json'
                    try:
                        st = p.stat()
                        sig = (st.st_mtime_ns, st.st_size, st.st_ino) if st.st_size >= 65536 else None
                    except OSError:
                        sig = None
            for f in t['files']:
                warnings = (f.get('extraction') or {}).get('warnings', [])
                f['diagnostic_summary'] = {'total': len(warnings),
                    'evidence_rejected': sum('原文证据不匹配' in w for w in warnings),
                    'upstream_failures': sum('抽取未完成' in w for w in warnings)}
            if isinstance(t.get('fields'), dict):
                from .material_state import attach_field_review_alerts
                attach_field_review_alerts(t, t['fields'])
            if live is None and sig is not None:
                self._review_cache[tid] = (sig, t)
                if len(self._review_cache) > 6:
                    self._review_cache.popitem(last=False)
            return t

        @router.get('/api/v2/tasks/{tid}')
        async def get(request:Request,tid:str):
            auth(request)
            view_mode = request.query_params.get('view', '')
            if view_mode == 'progress':
                live = self.states.get(tid)
                _, src = (None, live) if live is not None else self.read_readonly(tid)
                ext_data = external_data_view(current_receipt(src), brief=True)
                slim_files = []
                for f in src['files']:
                    tok = review_token(f)
                    slim = {k: v for k, v in f.items() if k not in {'stored', 'parsed', 'extraction', 'business_checks'}}
                    slim['extraction_coverage'] = (f.get('extraction') or {}).get('coverage', {})
                    slim['review_token'] = tok
                    slim['reviewed'] = (f.get('review_receipt') or {}).get('token') == tok
                    slim['display_name'] = source_title(f['name'])
                    ext_obj = f.get('extraction')
                    if isinstance(ext_obj, dict):
                        slim['extraction_summary'] = {
                            'type_id': ext_obj.get('type_id'),
                            'name': ext_obj.get('name'),
                            'reader': ext_obj.get('reader'),
                            'field_count': len(ext_obj.get('fields') or ()),
                            'subject_assumed': ext_obj.get('subject_assumed', False),
                            'archive_kind': ext_obj.get('archive_kind'),
                            'sub_review_needed': personal_sub_review_needed(ext_obj),
                        }
                    slim_files.append(slim)
                # Poll status without retransmitting OCR text and thousands of
                # completed transaction fields on every progress tick.
                return {
                    **{k: v for k, v in src.items() if k not in {'supplement_sessions', 'submission_history', 'fields', 'mapping_receipt', 'files'}},
                    **({'status':'processing'} if live is not None and tid in self.running and src.get('status') in {'review','failed','interrupted'} else {}),
                    **self.batch_timing(src),
                    'external_data': ext_data,
                    'external_service_mode': self.external.active_mode(),
                    'fields': {},
                    'mapping_receipt': None,
                    'files': slim_files,
                }
            t = _get_enriched_task(tid)
            out = {k: v for k, v in t.items() if k not in {'supplement_sessions', 'submission_history', 'files'}}
            out.update(self.batch_timing(t))
            out['external_data'] = external_data_view(current_receipt(t))
            out['external_service_mode'] = self.external.active_mode()
            out['max_task_files'] = self.s.max_task_files
            if view_mode == 'workbench':
                mr = t.get('mapping_receipt')
                if isinstance(mr, dict):
                    out['mapping_receipt'] = {
                        'populated': mr.get('populated', 0),
                        'total': mr.get('total', 0),
                        'files': [
                            {
                                'file_id': item.get('file_id'),
                                'reason': item.get('reason', ''),
                                'summary': item.get('summary'),
                                'routes_count': len(item.get('routes') or ()),
                            }
                            for item in (mr.get('files') or ())
                        ],
                    }
                wb_files = []
                for f in t['files']:
                    fc = {k: v for k, v in f.items() if k not in {'stored', 'parsed', 'extraction', 'business_checks'}}
                    fc['display_name'] = source_title(f['name'])
                    ext_obj = f.get('extraction')
                    if isinstance(ext_obj, dict):
                        all_fields = ext_obj.get('fields') or []
                        fc['extraction'] = {
                            'type_id': ext_obj.get('type_id'),
                            'name': ext_obj.get('name'),
                            'reader': ext_obj.get('reader'),
                            'model_requests': ext_obj.get('model_requests', 0),
                            'warnings': ext_obj.get('warnings') or [],
                            'coverage': ext_obj.get('coverage') or {},
                            'field_count': len(all_fields),
                            'subject_assumed': ext_obj.get('subject_assumed', False),
                            'archive_kind': ext_obj.get('archive_kind'),
                            'sub_review_needed': personal_sub_review_needed(ext_obj),
                            'fields': all_fields[:40],
                        }
                    wb_files.append(fc)
                out['files'] = wb_files
                return out
            # Only expose logical names, not internal paths.
            out['files'] = [
                {**{k: v for k, v in f.items() if k != 'stored' and (view_mode != 'review' or k != 'parsed')}, 'display_name': source_title(f['name'])}
                for f in t['files']
            ]
            return out

        @router.get('/api/v2/tasks/{tid}/files/{fid}/evidence')
        async def file_evidence(request: Request, tid: str, fid: str, offset: int = 0, limit: int = 80, q: str = ''):
            auth(request)
            _, src = (None, self.states[tid]) if tid in self.states else self.read_readonly(tid)
            f = next((x for x in src['files'] if x['id'] == fid), None)
            if not f:
                raise HTTPException(404, 'file_not_found')
            ext_obj = f.get('extraction') or {}
            items = ext_obj.get('fields') or []
            query = q.strip().lower()
            if query:
                items = [
                    it for it in items
                    if isinstance(it, dict) and (
                        query in str(it.get('field') or '').lower()
                        or query in str(it.get('value') or '').lower()
                        or query in str(it.get('evidence') or '').lower()
                    )
                ]
            safe_offset = max(0, offset)
            safe_limit = max(1, min(limit, 200))
            return {
                'file_id': fid,
                'name': source_title(f['name']),
                'type_id': ext_obj.get('type_id'),
                'type_name': ext_obj.get('name'),
                'total': len(items),
                'offset': safe_offset,
                'items': items[safe_offset:safe_offset + safe_limit],
            }

        @router.get('/api/v2/tasks/{tid}/review-template')
        async def review_template(request:Request,tid:str):
            auth(request);_,t=self.read_readonly(tid)
            try:return await asyncio.to_thread(template_preview,t['template'])
            except ValueError as error:raise HTTPException(409,str(error))

        @router.get('/api/v2/tasks/{tid}/field-evidence')
        async def review_evidence(request:Request,tid:str,field:str,index:int|None=None,page:int|None=None,source_key:str|None=None):
            auth(request);t=_get_enriched_task(tid)
            if field==ASSESSMENT_FIELD and index is None:return {'sources':[]}
            if field not in mapping_for(t['template']):raise HTTPException(404,'field_not_found')
            entries=field_evidence(t,field)
            if index is None:
                return {'sources':[{'index':i,'file_id':e['id'],'source_key':e['source_key'],'name':e['name'],'page':e.get('page'),'locator':e.get('locator'),
                    'value':e.get('value'),'field':e.get('field'),'adoptable':e.get('adoptable',False),'source_role':e.get('source_role'),'source_kind':e.get('source_kind'),'quote':e.get('evidence') if isinstance(e.get('evidence'),str) else ''}
                    for i,e in enumerate(entries)]}
            if index<0 or index>=len(entries) or (page is not None and page<1):raise HTTPException(422,'invalid_source_position')
            evidence=entries[index]
            if source_key!=evidence['source_key']:raise HTTPException(409,'材料已更新，请关闭后重新打开该字段')
            if evidence.get('source_kind') == 'external':
                text = str(evidence.get('evidence') or evidence.get('value') or '')
                return {'kind':'text','name':evidence['name'],'locator':evidence.get('locator'), 'quote':text,'text':text,'needles':[],'boxes':[]}
            f=next(f for f in t['files'] if f['id']==evidence['id'])
            try:
                path=checked_attachment(self.folder(tid),f)
                async with self.parser.native_limit:
                    result=await source_preview(path,f,evidence,self.parser,page)
                return {**result,'original_url':f'/api/v2/tasks/{tid}/files/{f["id"]}/original'}
            except ValueError as error:raise HTTPException(409,str(error))
            except (CapabilityError,OSError):raise HTTPException(422,'原件预览暂不可用，请下载原件核对')

        @router.get('/api/v2/tasks/{tid}/files/{fid}/preview')
        async def file_preview(request: Request, tid: str, fid: str):
            auth(request)
            _, task = (None, self.states[tid]) if tid in self.states else self.read_readonly(tid)
            file = next((item for item in task['files'] if item['id'] == fid), None)
            if not file: raise HTTPException(404, 'file_not_found')
            try:
                path = checked_attachment(self.folder(tid), file)
                suffix = path.suffix.lower()
                if suffix in {'.doc', '.wps', '.rtf', '.odt'}:
                    converted = self.parser.s.data_dir / 'parse_runs' / file['sha256'] / (path.stem + '.docx')
                    if not converted.exists():
                        await self.parser.parse(path)
                if suffix in {'.xls', '.xlsx'}:
                    from .excel_preview import workbook_bytes
                    from openpyxl import load_workbook
                    import io
                    def sheets():
                        wb = load_workbook(io.BytesIO(workbook_bytes(path)), read_only=True, data_only=True)
                        try:
                            return [{'sheet': ws.title, 'start_row': 1,
                                     'rows': [[str(v) if v is not None else '' for v in row] for row in ws.iter_rows(max_row=min(ws.max_row, 500), max_col=min(ws.max_column, 40), values_only=True)],
                                     'truncated': ws.max_row > 500 or ws.max_column > 40} for ws in wb.worksheets]
                        finally: wb.close()
                    return {'kind': 'sheet', 'sheets': await asyncio.to_thread(sheets)}
                return await source_preview(path, file, {}, self.parser)
            except CapabilityError as error:
                messages = {'office_converter_missing': '服务器未找到办公文档转换工具。',
                            'office_conversion_failed': '办公文档转换失败，请检查文件格式或是否损坏。'}
                return {'kind': 'unavailable', 'message': messages.get(str(error), '当前文件无法转换或解析。') + '请下载原件查看。'}
            except TimeoutError:
                return {'kind': 'unavailable', 'message': '文件转换超时，请下载原件查看。'}
            except Exception:
                return {'kind': 'unavailable', 'message': '无法读取原件，文件可能损坏、加密或格式不兼容，请下载原件查看。'}

        @router.get('/api/v2/tasks/{tid}/files/{fid}/original')
        async def review_original(request:Request,tid:str,fid:str):
            auth(request);t=self.read(tid)
            f=next((f for f in t['files'] if f['id']==fid),None)
            if not f:raise HTTPException(404,'file_not_found')
            try:path=checked_attachment(self.folder(tid),f)
            except ValueError as error:raise HTTPException(409,str(error))
            return FileResponse(path,media_type=mimetypes.guess_type(f['name'])[0] or 'application/octet-stream',headers={
                'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff',
                'Content-Disposition':"attachment; filename*=UTF-8''"+quote(f['name'])})

        @router.post('/api/v2/tasks/{tid}/files/{fid}/recover-m31-layout')
        async def recover_m31_layout(request:Request,tid:str,fid:str):
            """Recover a uniquely aligned first-page label without calling a model."""
            auth(request);body=await request.json();t=self.read(tid)
            if t.get('status') not in {'review','generated'} or tid in self.running or tid in self.pending_uploads:
                raise HTTPException(409,'task_still_running')
            f=next((x for x in t.get('files',[]) if x.get('id')==fid),None)
            if not f:raise HTTPException(404,'file_not_found')
            if not isinstance(body,dict) or body.get('review_token')!=review_token(f):
                raise HTTPException(409,'source_changed_refresh_required')
            data=f.get('extraction') or {};parsed=f.get('parsed') or {}
            if (data.get('type_id')!='M31' or f.get('status') not in {'extracted','needs_review'}
                    or (data.get('coverage') or {}).get('complete') is not True
                    or parsed.get('failed_pages') or parsed.get('failed_units')
                    or Path(f.get('name','')).suffix.lower() != '.pdf'):
                raise HTTPException(422,'layout_recovery_not_eligible')
            from .report_quality import recover_m31_company_line, supplement
            from .rapid_ocr import rapidocr_available, recognize_boxes
            if not rapidocr_available():raise HTTPException(503,'local_ocr_unavailable')
            try:source=checked_attachment(self.folder(tid),f)
            except ValueError as error:raise HTTPException(409,str(error))
            if await asyncio.to_thread(sha256_file,source)!=f.get('sha256'):
                raise HTTPException(409,'source_checksum_changed')
            revision=(t.get('revision'),t.get('review_revision',0));token=review_token(f)
            with TemporaryDirectory(prefix='m31-layout-') as temporary:
                prefix=Path(temporary)/'page-1'
                try:
                    await self.parser.render_page(source,1,prefix)
                    async with self.parser.rapid_limit:
                        boxes,_,_=await asyncio.to_thread(recognize_boxes,prefix.with_suffix('.png'),threads=self.s.rapidocr_threads)
                except (CapabilityError,TimeoutError,OSError):
                    raise HTTPException(422,'layout_ocr_failed') from None
            recovered=recover_m31_company_line(boxes)
            if not recovered:raise HTTPException(422,'layout_label_not_unique')
            # Re-read after OCR to avoid overwriting concurrent edits.
            t=self.read(tid);f=next((x for x in t.get('files',[]) if x.get('id')==fid),None)
            if (not f or t.get('status') not in {'review','generated'} or tid in self.running
                    or (t.get('revision'),t.get('review_revision',0))!=revision or review_token(f)!=token):
                raise HTTPException(409,'source_changed_refresh_required')
            blocks=f['parsed'].get('blocks',[])
            if not blocks or blocks[0].get('page') != 1:raise HTTPException(422,'first_page_missing')
            block_id='page-1-spatial-layout-v1'
            if any(b.get('block_id')==block_id for b in blocks):raise HTTPException(409,'layout_already_recovered')
            blocks.insert(1,{'block_id':block_id,'text':recovered['line'],
                             'method':'rapidocr_spatial_layout_v1','page':1,'locator':'page:1'})
            f.setdefault('layout_recoveries',[]).append({'at':now(),'source_sha256':f['sha256'],
                'page':1,'block_id':block_id,'label_box':recovered['label'],'value_box':recovered['value']})
            f['extraction']=supplement(f);f.pop('review_receipt',None)
            apply_subject_checks(t);refresh_report_fields(t)
            t['review_revision']=t.get('review_revision',0)+1;t['review_revision_required']=True
            t['status']='review';t['message']='已恢复首页OCR版面行，请核对原件及报告字段。'
            self.save(t)
            return {'recovered':True,'page':1,'block_id':block_id,'review_revision':t['review_revision']}

        @router.post('/api/v2/tasks/{tid}/files/{fid}/source-correction')
        async def source_correction(request:Request,tid:str,fid:str):
            auth(request);t=self.states.get(tid) or self.read(tid)
            if t.get('status') in {'queued','processing'}:raise HTTPException(409,'task_still_running')
            f=next((x for x in t['files'] if x['id']==fid),None)
            if not f:raise HTTPException(404,'file_not_found')
            body=await request.json()
            if body.get('review_token')!=review_token(f):raise HTTPException(409,'source_changed_refresh_required')
            index=body.get('index');items=(f.get('extraction') or {}).get('fields',[])
            value=body.get('value');reason=body.get('reason')
            if (type(index) is not int or not 0<=index<len(items) or not isinstance(value,str)
                or not value.strip() or len(value)>12000 or not isinstance(reason,str)
                or not reason.strip() or len(reason)>1000):raise HTTPException(422,'invalid_source_correction')
            if items[index]['value']==value.strip():return {'changed':False}
            source=self.folder(tid)/f['stored']
            if sha256_file(source)!=f.get('sha256'):raise HTTPException(409,'source_checksum_changed')
            from .source_review import apply_correction
            correction={'sha256':f['sha256'],'at':now(),'original':copy.deepcopy(items[index]),
                        'value':value.strip(),'reason':reason.strip()}
            f['extraction'],count=apply_correction(f['extraction'],correction)
            if not count:raise HTTPException(409,'field_changed_refresh_required')
            f.setdefault('source_corrections',[]).append(correction);f.pop('review_receipt',None)
            f['status']='needs_review';refresh_report_fields(t)
            apply_subject_checks(t);t['diligence']=assess_case(t,t['fields'])
            # Existing generated documents stay immutable; corrections require a new confirmation.
            t['status']='review';t['message']='原件识别值已更正，待核对并重新生成报告。'
            self.save(t)
            return {'changed':True,'field':correction['original']['field']}
        @router.post('/api/v2/tasks/{tid}/files/{fid}/cancel')
        async def cancel_file(request:Request,tid:str,fid:str):
            auth(request);t=self.states.get(tid) or self.read(tid)
            f=next((x for x in t['files'] if x['id']==fid),None)
            if not f:raise HTTPException(404,'file_not_found')
            if f.get('status') not in {'queued','retry_queued','parsing','classifying','extracting'}:raise HTTPException(409,'file_not_running')
            self.cancelled_files.add((tid,fid));self.retry_queues.get(tid,set()).discard(fid)
            runner=self.file_tasks.get(tid,{}).get(fid)
            if runner:runner.cancel()
            f.update(status='interrupted',error='用户已中断该文件',finished_at=now(),remaining_seconds=0);self.save(t)
            return {'id':fid,'status':'interrupted'}
        def queued(action):
            @wraps(action)
            async def wrapper(request, tid, *args, **kwargs):
                auth(request)
                token=self.session_id(request)
                prior_owner=self.admission.owner==token and bool(token)
                acquired=False;accepted=False;reservation=None
                try:
                    if self.s.single_user_gate:
                        if not token:raise HTTPException(401,'browser_session_required')
                        eligible=token in self.read(tid).get('supplement_sessions',[])
                        if not eligible:
                            busy=bool(self.reservations or any(owner!=token for owner in self.active_owners.values()))
                            if not self.admission.acquire(token,busy):raise HTTPException(409,'another_user_processing')
                            acquired=True
                    reservation=self.reserve(tid)
                    result=await action(request,tid,*args,**kwargs)
                    accepted=True
                    return result
                finally:
                    if reservation:self.reservations.pop(reservation,None)
                    if acquired and (accepted or not prior_owner):self.admission.release(token)
            return wrapper

        @router.post('/api/v2/tasks/{tid}/files/{fid}/inclusion')
        async def file_inclusion(request: Request, tid: str, fid: str):
            auth(request)
            body = await request.json()
            if not isinstance(body, dict) or type(body.get('excluded')) is not bool:
                raise HTTPException(422, 'invalid_inclusion')
            if tid in self.running or tid in self.pending_uploads or tid in self.reservations.values():
                raise HTTPException(409, 'task_already_processing')
            task = self.read(tid)
            if task.get('status') in {'queued', 'processing', 'uploading'}:
                raise HTTPException(409, 'task_already_processing')
            file = next((f for f in task['files'] if f['id'] == fid), None)
            if not file: raise HTTPException(404, 'file_not_found')
            excluded = body['excluded']
            if bool(file.get('excluded')) != excluded:
                file['excluded'] = excluded
                file['excluded_at'] = now() if excluded else None
                task['review_revision'] = task.get('review_revision', 0) + 1
                if task.get('status') == 'generated': task['status'] = 'review'
            apply_subject_checks(task)
            refresh_report_fields(task)
            task['generation_blockers'] = generation_blockers(task)
            task['warnings'] = actionable_warnings(task)
            self.save(task)
            receipt = task.get('mapping_receipt') or {}
            summary = {'populated': receipt.get('populated', 0), 'total': receipt.get('total', 0),
                       'files': [{'file_id': item.get('file_id'), 'reason': item.get('reason', ''),
                                  'summary': item.get('summary'), 'routes_count': len(item.get('routes') or ())}
                                 for item in receipt.get('files', ())]}
            return {'file_id': fid, 'excluded': excluded, 'subject_check': file.get('subject_check'),
                    'mapping_receipt': summary,
                    **{key:task.get(key) for key in ('fields','credit_assessment','diligence','generation_blockers','review_revision','status','warnings')}}

        @router.post('/api/v2/tasks/{tid}/files/{fid}/retry',status_code=202)
        @queued
        async def retry_file(request:Request,tid:str,fid:str):
            auth(request);t=self.states.get(tid) or self.read(tid)
            f=next((x for x in t['files'] if x['id']==fid),None)
            if not f:raise HTTPException(404,'file_not_found')
            if f.get('status') in {'queued','retry_queued','parsing','classifying','extracting'}:raise HTTPException(409,'file_still_running')
            if f.get('retry_count',0)>=3:raise HTTPException(409,'file_retry_limit_reached')
            self.cancelled_files.discard((tid,fid));f.update(status='retry_queued',error=None,finished_at=None,started_at=None,
                remaining_seconds=f.get('estimated_seconds') or initial_estimate(f['name'],f.get('size_bytes',0),f.get('page_count',1),t['engine']),
                retry_count=f.get('retry_count',0)+1)
            t.pop('completed_at',None)
            current=self.running.get(tid)
            if current and not current.done():
                self.retry_queues.setdefault(tid,set()).add(fid);t.update(status='processing',message='文件等待重试')
            else:
                t.update(status='queued',message='文件等待重试');self.save(t)
                self.schedule(tid,{fid},{fid},owner=self.session_id(request))
            self.save(t)
            return {'id':fid,'status':'retry_queued'}
        @router.post('/api/v2/tasks/{tid}/files/{fid}/model-retry',status_code=202)
        @queued
        async def model_retry_file(request:Request,tid:str,fid:str):
            auth(request);t=self.states.get(tid) or self.read(tid)
            f=next((x for x in t['files'] if x['id']==fid),None)
            if not f:raise HTTPException(404,'file_not_found')
            if f.get('duplicate_of') is not None or f.get('role')=='reference_output':
                raise HTTPException(409,'file_not_eligible')
            if f.get('status') in {'queued','retry_queued','parsing','classifying','extracting'}:
                raise HTTPException(409,'file_still_running')
            extraction=f.get('extraction') or {}
            rule_result=(extraction.get('reader')=='fixed-form-label-v1' or
                         (extraction.get('type_id')=='M39' and extraction.get('model_requests',0)==0))
            if not rule_result:
                raise HTTPException(409,'rule_result_required')
            if f.get('model_retry_count',0)>=1:
                raise HTTPException(409,'model_retry_limit_reached')
            self.cancelled_files.discard((tid,fid))
            f.update(status='retry_queued',error=None,finished_at=None,started_at=None,
                     next_extraction_strategy='model',model_retry_count=f.get('model_retry_count',0)+1,
                     remaining_seconds=1200)
            t.pop('completed_at',None)
            current=self.running.get(tid)
            if current and not current.done():
                self.retry_queues.setdefault(tid,set()).add(fid)
                t.update(status='processing',message='等待模型补抽该文件')
            else:
                t.update(status='queued',message='等待模型补抽该文件');self.save(t)
                self.schedule(tid,{fid},{fid},owner=self.session_id(request))
            self.save(t)
            return {'id':fid,'status':'retry_queued'}
        @router.post('/api/v2/tasks/{tid}/files/{fid}/recheck',status_code=202)
        @queued
        async def recheck_file(request:Request,tid:str,fid:str):
            auth(request);t=self.read(tid);body=await request.json()
            if t['status'] not in {'review','generated'} or tid in self.running or tid in self.pending_uploads:
                raise HTTPException(409,'请等待当前材料处理完成')
            if len(self.running)>=50:raise HTTPException(429,'queue_full')
            f=next((f for f in t['files'] if f['id']==fid),None)
            if not f:raise HTTPException(404,'file_not_found')
            if not isinstance(body,dict) or body.get('review_token')!=review_token(f):
                raise HTTPException(409,'材料已更新，请刷新后重新核对')
            field=body.get('field');reason=body.get('reason','')
            if not isinstance(field,str) or field not in mapping_for(t['template']) or not isinstance(reason,str) or not 1<=len(reason.strip())<=1000:
                raise HTTPException(422,'请选择字段并填写1000字以内的复核说明')
            if f.get('duplicate_of') is not None or f.get('role')=='reference_output':
                raise HTTPException(422,'请选择原始业务材料进行识别')
            if len(f.get('rechecks',[]))>=3:raise HTTPException(409,'该材料已重新识别3次，请补充更清晰的材料或人工核对')
            try:checked_attachment(self.folder(tid),f)
            except ValueError as error:raise HTTPException(409,str(error))
            context={'field':field,'reason':reason.strip()}
            f.setdefault('rechecks',[]).append({**context,'at':now(),'status':'queued',
                'previous_field':copy.deepcopy(t.get('fields',{}).get(field,{}))})
            f['pending_recheck']=context;f.pop('review_receipt',None)
            f.update(status='retry_queued',error=None,finished_at=None,started_at=None,remaining_seconds=f.get('estimated_seconds'))
            t['review_refresh_fields']=[field];t.pop('completed_at',None)
            t.update(status='queued',message='正在重新核对所选材料')
            self.cancelled_files.discard((tid,fid));self.save(t)
            self.schedule(tid,{fid},{fid},owner=self.session_id(request))
            return {'id':fid,'status':'retry_queued'}
        @router.post('/api/v2/tasks/{tid}/files/{fid}/replace',status_code=202)
        @queued
        async def replace_file(request:Request,tid:str,fid:str):
            auth(request);t=self.states.get(tid) or self.read(tid)
            f=next((x for x in t['files'] if x['id']==fid),None)
            if not f:raise HTTPException(404,'file_not_found')
            if f.get('status') in {'queued','retry_queued','parsing','classifying','extracting'}:raise HTTPException(409,'file_still_running')
            form=await request.form(max_files=1,max_fields=2);items=form.getlist('file')
            if len(items)!=1 or not hasattr(items[0],'read'):raise HTTPException(422,'single_file_required')
            upload=items[0];name=Path(upload.filename or 'file').name;ext=Path(name).suffix.lower()
            if ext not in SUPPORTED_UPLOAD_EXTENSIONS:raise HTTPException(415,'unsupported_extension')
            stored=f"replacement-{fid}-{uuid.uuid4().hex[:8]}{ext}";size=0;hasher=hashlib.sha256()
            try:
                with (self.folder(tid)/stored).open('wb') as stream:
                    while chunk:=await upload.read(256*1024):
                        size+=len(chunk)
                        if self.s.max_bytes and size>self.s.max_bytes:raise HTTPException(413,'upload_limit_exceeded')
                        ensure_disk_space(self.folder(tid),len(chunk),self.s.min_free_bytes)
                        stream.write(chunk);hasher.update(chunk)
            finally:await upload.close()
            if not size:raise HTTPException(422,'empty_file')
            pages=1
            if ext=='.pdf':
                try:
                    from pypdf import PdfReader
                    pages=len(PdfReader(self.folder(tid)/stored).pages)
                except Exception:pages=1
            estimate=self.estimate(name,size,pages,t['engine'])
            for key in ('duplicate_of','role','subject_role','parsed','extraction','business_checks','subject_check','actual_seconds','stage_timings','started_at','finished_at','error','completed_chunks','total_chunks','model_retry_count','next_extraction_strategy'):
                f.pop(key,None)
            f.update(name=name,stored=stored,size_bytes=size,page_count=pages,sha256=hasher.hexdigest(),status='retry_queued',
                     estimated_seconds=estimate,initial_estimated_seconds=estimate,remaining_seconds=estimate,retry_count=0,
                     replacement_count=f.get('replacement_count',0)+1,queued_at=now(),timing_version=TIMING_VERSION)
            # Rebuild duplicate links after replacement. A former duplicate may
            # become the only remaining copy of the original material.
            changed_ids={fid};seen_hashes={}
            for candidate in t['files']:
                old_duplicate=candidate.get('duplicate_of')
                candidate['duplicate_of']=seen_hashes.get(candidate.get('sha256'))
                seen_hashes.setdefault(candidate.get('sha256'),candidate['id'])
                if old_duplicate is not None and candidate['duplicate_of'] is None:
                    candidate['status']='retry_queued';changed_ids.add(candidate['id'])
            self.cancelled_files.discard((tid,fid));t.pop('completed_at',None);t.pop('actual_seconds',None)
            t['initial_estimated_seconds']=parallel_estimate(
                [x.get('initial_estimated_seconds') for x in t['files']],self.s.file_concurrency)
            current=self.running.get(tid)
            if current and not current.done():
                self.retry_queues.setdefault(tid,set()).update(changed_ids);t.update(status='processing',message='替换文件等待识别')
            else:
                t.update(status='queued',message='替换文件等待识别');self.save(t)
                self.schedule(tid,changed_ids,changed_ids,owner=self.session_id(request))
            self.save(t);return {'id':fid,'status':'retry_queued','name':name}
        @router.post('/api/v2/tasks/{tid}/files/{fid}/classification',status_code=202)
        @queued
        async def correct_classification(request:Request,tid:str,fid:str):
            auth(request);body=await request.json();t=self.read(tid)
            if t['status'] not in {'review','generated'}:raise HTTPException(409,'task_not_ready')
            f=next((x for x in t['files'] if x['id']==fid),None)
            if not f:raise HTTPException(404,'file_not_found')
            if f.get('duplicate_of') is not None:raise HTTPException(409,'correct_original_file_instead')
            if not isinstance(body,dict) or body.get('type_id') not in {'auto',*[r['type_id'] for r in REGISTRY]}:raise HTTPException(422,'invalid_type')
            role=body.get('subject_role','auto')
            if role not in {'auto','controller'}:raise HTTPException(422,'invalid_role')
            if body['type_id'] != f.get('requested_type','auto'):
                f.pop('model_retry_count',None)
                f.pop('next_extraction_strategy',None)
            f.update(requested_type=body['type_id'],subject_role=role,status='retry_queued')
            f.setdefault('classification_history',[]).append({'at':now(),'type_id':body['type_id'],'subject_role':role})
            t.update(status='queued',message='仅重新处理所选文件，其余材料结果保留')
            self.save(t);self.schedule(tid,{fid},{fid},owner=self.session_id(request))
            return {'id':fid,'status':'retry_queued'}
        @router.post('/api/v2/tasks/{tid}/external-query',status_code=202)
        @queued
        async def external_query(request:Request,tid:str):
            auth(request);body=await request.json();t=self.read(tid)
            if t['status'] not in {'review','generated'} or tid in self.running:raise HTTPException(409,'task_not_ready')
            if not isinstance(body,dict) or body.get('revision')!=t['revision']:raise HTTPException(409,'stale_revision')
            t.update(status='queued',message='等待重新核验外数查询状态');self.save(t)
            self.schedule(tid,set(),external_retry=True,owner=self.session_id(request))
            return {'id':tid,'status':'queued'}
        @router.post('/api/v2/tasks/{tid}/review-fields')
        async def review_fields(request:Request,tid:str):
            auth(request);body=await request.json();t=self.read(tid)
            if t['status'] not in {'review','generated'} or tid in self.running:raise HTTPException(409,'task_not_ready')
            if not isinstance(body,dict):raise HTTPException(422,'invalid_fields')
            if body.get('revision')!=t['revision'] or body.get('review_revision',0)!=t.get('review_revision',0):
                raise HTTPException(409,'复核内容已更新，请刷新后重新核对')
            ack_alerts=body.get('ack_alerts',[])
            allowed=mapping_for(t['template'])
            if not isinstance(ack_alerts,list) or any(not isinstance(k,str) or k not in allowed for k in ack_alerts):raise HTTPException(422,'invalid_ack_alerts')
            refresh_report_fields(t)
            changes=apply_review_edits(t,body.get('fields',{}))
            if ack_alerts:
                acknowledged=t.setdefault('acknowledged_alerts',{})
                for key in set(ack_alerts):
                    acknowledged[key]={'at':now(),'value':str((t.get('fields') or {}).get(key,{}).get('value') or '')}
                if not changes:t['review_revision']=t.get('review_revision',0)+1
                from .material_state import attach_field_review_alerts
                attach_field_review_alerts(t,t['fields'])
            if changes:
                t['review_revision_required']=True
                t['status']='review';t['message']='修改已保存，相关指标及初步授信建议已更新，请重新核对。'
            t['generation_blockers']=generation_blockers(t)
            self.save(t)
            return {k:t.get(k) for k in ['fields','credit_assessment','review_revision','status','message','diligence','generation_blockers','warnings']}

        @router.post('/api/v2/tasks/{tid}/reassess')
        async def reassess(request:Request,tid:str):
            auth(request);body=await request.json()
            if not isinstance(body,dict):raise HTTPException(422,'invalid_request')
            sig,t=self.read_readonly(tid);t=copy.deepcopy(t)
            if t['status'] not in {'review','generated'} or tid in self.running:raise HTTPException(409,'task_not_ready')
            if ('revision' in body and body['revision']!=t['revision']) or ('review_revision' in body and body['review_revision']!=t.get('review_revision',0)):
                raise HTTPException(409,'复核内容已更新，请刷新后重新评估')
            refresh_report_fields(t)
            await run_llm_assessment(t,self.clients)
            current_sig,_=self.read_readonly(tid)
            if current_sig!=sig or tid in self.running:raise HTTPException(409,'评估期间资料已更新，请重新评估')
            t['generation_blockers']=generation_blockers(t)
            self.save(t)
            return {k:t.get(k) for k in ['credit_assessment','fields','review_revision','status','generation_blockers','warnings']}

        @router.post('/api/v2/tasks/{tid}/confirm')
        async def confirm(request:Request,tid:str):
            auth(request);body=await request.json();t=self.read(tid)
            if t['status'] not in {'review','generated'}:raise HTTPException(409,'task_not_ready')
            if not isinstance(body,dict) or body.get('reviewed') is not True:raise HTTPException(422,'review_required')
            if body.get('revision')!=t['revision']:raise HTTPException(409,'stale_revision')
            if (t.get('review_revision_required') and 'review_revision' not in body) or ('review_revision' in body and body['review_revision']!=t.get('review_revision',0)):raise HTTPException(409,'复核内容已更新，请刷新后重新确认')
            supplied=body.get('fields');allowed=mapping_for(t['template'])
            if not isinstance(supplied,dict) or any(k not in allowed or not isinstance(v,str) or len(v)>20000 for k,v in supplied.items()):raise HTTPException(422,'invalid_fields')
            if not any(f.get('extraction',{}).get('fields') for f in t['files']):raise HTTPException(409,'no_verified_extraction')
            apply_subject_checks(t)
            refresh_report_fields(t)
            changes=apply_review_edits(t,supplied)
            blockers=generation_blockers(t);allow_incomplete=body.get('allow_incomplete') is True
            if blockers and not allow_incomplete:raise HTTPException(409,{'code':'incomplete_materials','blockers':blockers})
            unresolved=[k for k,v in t['fields'].items() if v['source']=='conflict' and not supplied.get(k,'').strip()]
            if unresolved and not allow_incomplete:raise HTTPException(422,{'code':'unresolved_field_conflicts','fields':unresolved})
            values={k:v['value'] for k,v in t['fields'].items() if k in allowed}
            if not values.get('申请人名称','').strip():raise HTTPException(422,'applicant_required')
            external=current_receipt(t)
            if external and any(r.get('status')=='success' for r in external.get('results',[])):
                from .report_logic import subject_key
                from .external_data import query_identity
                company,code,_=query_identity(t)
                if (subject_key(values.get('申请人名称'))!=subject_key(company)
                        or str(values.get('统一社会信用代码','')).strip().upper()!=code):
                    raise HTTPException(409,'外数查询主体与确认字段不一致，请先更正营业执照并重新查询')
            snapshot={'confirmed_at':now(),'fields':values,'changes':{k:v['after'] for k,v in changes.items()},'credit_assessment':t['credit_assessment'],'review_revision':t.get('review_revision',0),'revision':t['revision']+1,'warnings':t.get('warnings',[]),'financial_checks':t.get('financial_checks',[]),'diligence':t.get('diligence',{}),'allow_incomplete':allow_incomplete,'generation_blockers':blockers,'mapping_receipt':t.get('mapping_receipt',{}),'sources':[{'id':f['id'],'name':f['name'],'sha256':f.get('sha256'),'type_id':(f.get('extraction') or {}).get('type_id'),'extraction':f.get('extraction'),'review_receipt':f.get('review_receipt'),'duplicate_of':f.get('duplicate_of')} for f in t['files'] if not f.get('excluded')]}
            snapshot['external_data']=current_receipt(t)
            snapshot['loan_type']=t.get('loan_type','')
            # Use the confirmed origin, not the pre-edit extraction origin.
            confirmed_states={k:{**t['fields'][k],'value':value,
                'source':'manual' if k in snapshot['changes'] else t['fields'][k]['source']}
                for k,value in values.items()}
            ver=snapshot['revision']
            base_url=self.s.report_base_url or ('http://127.0.0.1:8792' if self.s.profile=='local' else '')
            if not base_url:raise HTTPException(409,'DD_REPORT_BASE_URL 未配置可由 Word 所在电脑访问的服务地址')
            manifests=source_manifest([f for f in t['files'] if not f.get('excluded')])
            if snapshot['external_data']:
                stored=f'external-data-v{ver}.json'
                content=json.dumps(snapshot['external_data'],ensure_ascii=False,indent=2).encode()
                (self.folder(tid)/stored).write_bytes(content)
                manifests.append({'id':'external-data','name':'外数查询凭证.json','stored':stored,
                                  'sha256':hashlib.sha256(content).hexdigest(),'path':'sources/外数查询凭证.json'})
            sources=add_source_links(manifests,base_url,tid,ver,self.source_link_key())
            try:content,checks=render_template(t['template'],{'报告字段':values,'字段状态':confirmed_states,'尽调材料状态':t.get('diligence',{}),'贷款类型':t.get('loan_type',''),
                                                           '来源文件':sources,'外数查询':snapshot['external_data'],'授信建议':snapshot['credit_assessment']})
            except ValueError as exc:raise HTTPException(409,str(exc))
            if checks['unknown_tokens'] or checks.get('missing_template_tokens') or checks.get('residual_tokens'):raise HTTPException(409,'template_contract_mismatch')
            snapshot['template_checks']=checks
            snapshot['attachments']=checks['provenance'].pop('attachments',[])
            checks['provenance']['attachment_count']=len(snapshot['attachments'])
            snapshot['fill_plan']=[{'field':key,'token':allowed[key],'value':value,
                'source':'manual' if key in snapshot['changes'] else t['fields'][key]['source'],
                'evidence':t['fields'][key].get('evidence',[]),'gap':t['fields'][key].get('gap')} for key,value in values.items()]
            try:clean_content,clean_checks=clean_report(t['template'],snapshot)
            except ValueError as exc:raise HTTPException(409,str(exc))
            clean_name=f'report-v{ver}-clean.docx'
            (self.folder(tid)/clean_name).write_bytes(clean_content)
            snapshot['clean_template_checks']=clean_checks
            name=f'report-v{ver}.docx';(self.folder(tid)/name).write_bytes(content)
            (self.folder(tid)/f'confirmation-v{ver}.json').write_text(json.dumps(snapshot,ensure_ascii=False,indent=2))
            for k,v in values.items():
                if t['fields'][k]['value']!=v:t['fields'][k].update(value=v,source='manual')
            formal_ready=bool((t.get('diligence') or {}).get('formal_ready'))
            report_status='formal' if formal_ready and not blockers and not unresolved else 'draft'
            filled_count=sum(bool(str(value or '').strip()) for value in values.values())
            total_count=len(allowed)
            t['revision']=ver;t['status']='generated'
            t['message']='已生成业务版和溯源版Word；ZIP包含两份报告及关联原件。'
            t['reports'].append({'version':ver,'filename':name,'clean_filename':clean_name,
                                 'created_at':now(),'checks':checks,'status':report_status,
                                 'filled_count':filled_count,'total_count':total_count})
            self.save(t);return {'version':ver,'url':f'/api/v2/tasks/{tid}/reports/{ver}','checks':checks,
                                 'status':report_status,'formal_ready':formal_ready,'filled_count':filled_count,'total_count':total_count}
        @router.delete('/api/v2/tasks/deleted')
        async def purge_deleted_tasks(request:Request):
            auth(request)
            purged=[]
            skipped=[]
            freed_bytes=0
            if self.root.exists():
                for p in list(self.root.glob('*/task.json')):
                    folder=p.parent
                    tid=folder.name
                    if len(tid)!=32 or any(c not in '0123456789abcdef' for c in tid):
                        continue
                    if folder.is_symlink() or folder.resolve().parent!=self.root.resolve():
                        skipped.append({'id':tid,'reason':'forbidden_path'})
                        continue
                    try:
                        meta=self._meta_for(p)
                    except (OSError,ValueError):
                        continue
                    if not meta.get('deleted_at'):
                        continue
                    try:
                        res=self._purge_deleted_task(tid)
                        purged.append(res['purged'])
                        freed_bytes+=res['freed_bytes']
                    except HTTPException as exc:
                        skipped.append({'id':tid,'reason':str(exc.detail)})
            return {'purged':purged,'count':len(purged),'freed_bytes':freed_bytes,'skipped':skipped}
        @router.delete('/api/v2/tasks/{tid}/permanent')
        async def purge_task(request:Request,tid:str):
            auth(request)
            return self._purge_deleted_task(tid)
        @router.delete('/api/v2/tasks/{tid}')
        async def delete_task(request:Request,tid:str):
            auth(request)
            if self.folder(tid).resolve().parent!=self.root.resolve():raise HTTPException(403,'forbidden_path')
            t=self.read(tid,include_deleted=True)
            runner=self.running.get(tid)
            if t.get('status') in {'uploading','queued','processing','generating'} or (runner and not runner.done()):
                raise HTTPException(409,'档案正在处理，请完成后再删除')
            if not t.get('deleted_at'):
                t['deleted_at']=now();self.save(t)
            return {'deleted':tid,'company':t.get('company',''),'recoverable':True}
        @router.post('/api/v2/tasks/{tid}/restore')
        async def restore_task(request:Request,tid:str):
            auth(request)
            if self.folder(tid).resolve().parent!=self.root.resolve():raise HTTPException(403,'forbidden_path')
            t=self.read(tid,include_deleted=True)
            if t.pop('deleted_at',None):self.save(t)
            return {'restored':tid,'company':t.get('company','')}
        @router.get('/api/v2/tasks/{tid}/reports/{version}/evidence')
        async def evidence_download(request:Request,tid:str,version:int):
            auth(request);t=self.read(tid)
            if not any(r['version']==version for r in t['reports']):raise HTTPException(404,'report_not_found')
            snapshot=json.loads((self.folder(tid)/f'confirmation-v{version}.json').read_text())
            snapshot['attachments']=[{k:v for k,v in s.items() if k!='stored'} for s in snapshot.get('attachments',[])]
            content=json.dumps(snapshot,ensure_ascii=False,indent=2).encode()
            return Response(content,media_type='application/json',headers={
                'Content-Disposition':f'attachment; filename="report-v{version}-evidence.json"'})
        @router.get('/api/v2/tasks/{tid}/reports/{version}/bundle')
        async def bundle_download(request:Request,tid:str,version:int):
            auth(request);t=self.read(tid);folder=self.folder(tid)
            record=next((r for r in t['reports'] if r['version']==version),None)
            if not record:raise HTTPException(404,'report_not_found')
            snapshot=json.loads((folder/f'confirmation-v{version}.json').read_text())
            if 'attachments' not in snapshot:raise HTTPException(409,'请重新生成报告后下载资料包')
            business_name,source_name=report_names(snapshot,t['company'])
            # Older snapshots can receive a clean export without altering their original Word.
            try:
                clean_content=(folder/record['clean_filename']).read_bytes() if record.get('clean_filename') else clean_report(t['template'],snapshot)[0]
            except (ValueError,OSError):raise HTTPException(409,'业务版生成失败，请重新确认生成报告')
            stream=SpooledTemporaryFile(max_size=8*1024*1024)
            try:
                with ZipFile(stream,'w',ZIP_DEFLATED) as archive:
                    archive.write(folder/record['filename'],source_name)
                    archive.writestr(business_name,clean_content)
                    for source in snapshot['attachments']:
                        archive.write(checked_attachment(folder,source),source['path'])
                    public_snapshot={**snapshot,'attachments':[{k:v for k,v in item.items() if k!='stored'} for item in snapshot['attachments']]}
                    archive.writestr('字段去向与证据.json',json.dumps(public_snapshot,ensure_ascii=False,indent=2))
                    archive.writestr('使用说明.txt',
                        f'{business_name}：业务版，仅含报告内容，无来源跳转、来源附件和系统待补提示；缺失数据留空。\n'
                        f'{source_name}：溯源版，点击正文数字编号查看来源说明，“打开原件”会通过报告生成服务打开该版本原件。\n'
                        '服务暂时不可用时，可在 sources 文件夹中按文件名查找对应材料。\n'
                        '编辑模式下可右键选择打开超链接，或按办公软件提示使用 Ctrl/Command 加单击。\n')
                size=stream.tell();stream.seek(0)
            except (ValueError,OSError):
                stream.close();raise HTTPException(409,'原始资料已缺失或内容变化，无法提供该版本资料包')
            def chunks():
                try:
                    while chunk:=stream.read(256*1024):yield chunk
                finally:stream.close()
            return StreamingResponse(chunks(),media_type='application/zip',headers={
                'Content-Length':str(size),'Cache-Control':'no-store',
                'Content-Disposition':"attachment; filename*=UTF-8''"+quote(t['company']+f'_尽调报告及原始资料_v{version}.zip')})
        @router.get('/api/v2/source-preview/assets/{asset}')
        async def preview_asset(asset:str):
            if asset not in PUBLIC_ASSETS:raise HTTPException(404,'asset_not_found')
            return Response((ASSETS/asset).read_bytes(),
                media_type='text/javascript' if asset.endswith('.js') else 'text/css',
                headers={'Cache-Control':'no-cache','X-Content-Type-Options':'nosniff'})

        @router.get('/api/v2/tasks/{tid}/reports/{version}/sources/{source_id}')
        async def source_download(request:Request,tid:str,version:int,source_id:str):
            t=self.read(tid);folder=self.folder(tid)
            if not any(r['version']==version for r in t['reports']):raise HTTPException(404,'report_not_found')
            snapshot=json.loads((folder/f'confirmation-v{version}.json').read_text())
            source=next((s for s in snapshot.get('attachments',[]) if str(s.get('id'))==source_id),None)
            if not source:raise HTTPException(404,'source_not_found')
            token=request.query_params.get('token','')
            expected=source_link_token(self.source_link_key(),tid,version,source)
            if not token or not hmac.compare_digest(token,expected):raise HTTPException(403,'invalid_source_link')
            try:path=checked_attachment(folder,source)
            except (ValueError,OSError):raise HTTPException(409,'source_file_unavailable')
            mode=request.query_params.get('mode','preview')
            if mode not in {'preview','workbook','download'}:raise HTTPException(400,'invalid_source_mode')
            if Path(source.get('name','')).suffix.lower() in {'.xls','.xlsx'} and mode!='download':
                if mode=='preview':
                    return HTMLResponse(preview_html(source.get('name') or path.name),headers=PREVIEW_HEADERS)
                try:
                    async with self.parser.native_limit:
                        content=await asyncio.to_thread(workbook_bytes,path)
                except Exception:
                    raise HTTPException(422,'Excel预览失败，请下载原文件查看') from None
                return Response(content,media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                                headers=PREVIEW_HEADERS)
            media_type=mimetypes.guess_type(source.get('name',''))[0] or 'application/octet-stream'
            return FileResponse(path,media_type=media_type,headers={
                'Cache-Control':'private, no-store','Referrer-Policy':'no-referrer',
                'X-Content-Type-Options':'nosniff',
                'Content-Disposition':("attachment" if mode=='download' else "inline")+"; filename*=UTF-8''"+quote(source.get('name') or path.name)})
        @router.get('/api/v2/tasks/{tid}/reports/{version}')
        async def download(request:Request,tid:str,version:int):
            auth(request);t=self.read(tid)
            record=next((r for r in t['reports'] if r['version']==version),None)
            if not record:raise HTTPException(404,'report_not_found')
            folder=self.folder(tid)
            snapshot=json.loads((folder/f'confirmation-v{version}.json').read_text())
            variant=request.query_params.get('variant','source')
            if variant not in {'source','clean'}:raise HTTPException(400,'invalid_report_variant')
            business_name,source_name=report_names(snapshot,t['company'])
            content=((folder/record['clean_filename']).read_bytes() if record.get('clean_filename') else clean_report(t['template'],snapshot)[0]) if variant=='clean' else (folder/record['filename']).read_bytes()
            return Response(content,media_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                headers={'Content-Disposition':"attachment; filename*=UTF-8''"+quote(business_name if variant=='clean' else source_name)})
        return router
