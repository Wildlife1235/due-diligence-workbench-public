/**
 * Real /api/v2 Client & Presentation Adapter for Ganzhou Bank Due Diligence Workbench 
 */

const TERMS = [
  [/\bis_([\u3400-\u9fff]+)/g, '是否$1'],
  [/\bWord\b/gi, '报告文档'],
  [/\bExcel\b/gi, '电子表格'],
  [/\bPDF\b/gi, '版式文档'],
  [/\bCSV\b/gi, '数据表格'],
  [/\bPPT\b/gi, '演示文稿'],
  [/\bTXT\b/gi, '文本文件'],
  [/\bMarkdown\b/gi, '标记文本'],
  [/\bWPS\b/gi, '办公文档'],
  [/\bZIP\b/gi, '压缩包'],
  [/\bOCR\s*识别/gi, '文字识别'],
  [/\bOCR\b/gi, '文字识别'],
  [/\bLPR\b/gi, '贷款市场报价利率'],
  [/\bBP\b/gi, '基点'],
];

const ERROR_MAP = {
  office_converter_missing: '服务器未找到办公文档转换工具，请联系管理员处理后重试。',
  office_conversion_failed: '办公文档转换失败，文件可能损坏或格式不兼容，请下载原件查看或更换文件。',
  mixed_material_requires_split: '同一文件包含不同证件类型，请拆分后上传。',
  material_type_needs_review: '未识别出材料类型，原件已保留，可重新识别或调整分类。',
  image_requires_review: '图片中未读取到有效文字，请替换清晰原件后重试。',
  no_parsed_content: '尚未读取到文件内容，请检查文件是否加密、模糊或损坏。',
  unexpected_file_processing_error: '文件处理未完成，原件已保留，可单独重试该文件。',
  file_processing_failed: '文件读取未完成，原件已保留，可重试或替换材料。',
  unsupported_extension: '文件格式暂不支持，请上传文档、表格或图片材料。',
  upstream_network_or_timeout: '模型或识别服务响应超时，可单独重试未完成材料。',
  dify_workflow_not_succeeded: '上游大模型连接瞬时闪断，点击右侧「重试」即可重新识别。',
  dify_output_invalid: '模型结构化返回格式偶发异常，点击右侧「重试」即可重新提取。',
  file_retry_limit_reached: '该单文件重试次数已达上限，如需重扫请重新上传该文件。',
  insufficient_storage: '服务器可用磁盘空间不足，请联系管理员清理后重试。',
  company_required: '请先填写客户名称。',
  amount_must_be_0_to_1000_wan: '申请金额须大于 0 且不超过 1,000 万元。',
  files_required: '请至少选择一份需要上传的尽调材料。',
  empty_file: '所选文件为空文件，请重新选择。',
  upload_limit_exceeded: '文件超过上传大小上限，请拆分或压缩后上传。',
  task_not_found: '该尽调档案不存在或已移入回收站。',
  file_not_found: '未找到对应材料，请刷新档案后重试。',
  no_verified_extraction: '当前档案尚无有效识别出的材料字段，请至少完成一份有效材料识别后再生成报告。',
  BACKEND_UNAVAILABLE: '尽调后端服务 暂未响应，请确认后端已启动。',
};

export const TERMINAL_FILE_STATES = new Set([
  'extracted',
  'needs_review',
  'needs_classification',
  'failed',
  'interrupted',
  'duplicate',
  'reference',
]);

export function interfaceText(text = '') {
  let out = String(text);
  for (const [pattern, replacement] of TERMS) out = out.replace(pattern, replacement);
  return out;
}

export function fieldLabel(key = '') {
  if (key === '__credit_assessment') return '初步授信审查建议';
  const label = key.startsWith('is_') ? `是否${key.slice(3)}` : key;
  return label || '材料字段';
}

export function displayFileName(name = '') {
  const original = String(name).replace(/^M\d{2}_[^/]+?__(.+)__[a-f\d]{8}(\.[^.]+)$/i, '$1$2');
  const ext = original.match(/\.([a-z0-9]+)$/i)?.[1]?.toLowerCase();
  const formats = {
    pdf: '版式文档', doc: '文字文档', docx: '文字文档', wps: '文字文档', rtf: '文字文档', odt: '文字文档',
    xls: '电子表格', xlsx: '电子表格', csv: '数据表格', ppt: '演示文稿', pptx: '演示文稿', txt: '文本', md: '文本',
    png: '图片', jpg: '图片', jpeg: '图片', webp: '图片', tif: '图片', tiff: '图片', bmp: '图片',
  };
  return ext && formats[ext]
    ? `${original.slice(0, -(ext.length + 1))}（${formats[ext]}）`
    : original || '未命名材料';
}

export function businessError(err, fallback = '操作未完成，请稍后重试。') {
  const raw = err instanceof Error ? err.message : String(err || '');
  if (ERROR_MAP[raw]) return ERROR_MAP[raw];
  if (!raw.trim()) return fallback;
  return raw;
}

export function formatBytes(bytes = 0) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

export function formatDuration(seconds, { isEstimate = false } = {}) {
  const n = Number(seconds);
  if (!Number.isFinite(n) || n < 0) return '—';
  if (n < 60) {
    if (isEstimate) return `${Math.max(1, Math.round(n))}秒`;
    if (n < 10) return `${Number(n.toFixed(2))}s`;
    return `${Number(n.toFixed(1))}s`;
  }
  const totalSec = Math.round(n);
  if (totalSec < 3600) {
    const mins = Math.floor(totalSec / 60);
    const secs = totalSec % 60;
    return secs === 0 ? `${mins}分钟` : `${mins}分钟${secs}秒`;
  }
  const hrs = Math.floor(totalSec / 3600);
  const mins = Math.round((totalSec % 3600) / 60);
  return mins === 0 ? `${hrs}小时` : `${hrs}小时${mins}分钟`;
}

export function formatRelativeTime(iso = '') {
  if (!iso) return '刚刚';
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return String(iso);
  const diffSec = Math.max(0, Math.round((Date.now() - ts) / 1000));
  if (diffSec < 60) return '刚刚';
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`;
  const d = new Date(ts);
  const pad = (v) => String(v).padStart(2, '0');
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function isSignatureArchive(f) {
  const kind = f?.extraction?.archive_kind || f?.extraction_summary?.archive_kind;
  const coverage = f?.extraction_coverage || f?.extraction?.coverage;
  return kind === 'signature_or_appendix' && !f.error && ['extracted', 'needs_review'].includes(f.status) && coverage?.complete === true;
}

function archiveKind(f) {
  return f?.extraction?.archive_kind || f?.extraction_summary?.archive_kind;
}

export function isUnreadableOriginal(f) {
  const coverage = f?.extraction_coverage || f?.extraction?.coverage || f?.extraction_summary?.coverage;
  return ['unreadable_original', 'source_quality_review'].includes(archiveKind(f)) && !f?.error && f?.status === 'needs_review' && coverage?.complete === true;
}

function isPhotoArchive(f) {
  const coverage = f?.extraction_coverage || f?.extraction?.coverage || f?.extraction_summary?.coverage;
  return archiveKind(f) === 'photo_evidence' && !f?.error && ['extracted', 'needs_review'].includes(f?.status) && coverage?.complete === true;
}

export function isFileFailed(f) {
  if (!f || f.excluded || isSignatureArchive(f) || isPhotoArchive(f) || isUnreadableOriginal(f)) return false;
  if (['failed', 'interrupted', 'needs_classification'].includes(f.status)) return true;
  if (['extracted', 'needs_review'].includes(f.status)) {
    const count = f.extraction?.field_count ?? f.extraction_summary?.field_count ?? f.extraction?.fields?.length;
    const coverage = f.extraction_coverage || f.extraction?.coverage;
    const type = f.extraction?.type_id || f.extraction_summary?.type_id || f.requested_type;
    const warnings = (f.extraction?.warnings || f.extraction_summary?.warnings || []).join(' ');
    const archiveOnly = ['M34', 'M51', 'M04'].includes(type) || (type && /空白.*表|占位符/.test(warnings));
    if (typeof count === 'number' && count === 0 && (!archiveOnly || !coverage || coverage.complete !== true || f.error)) return true;
  }
  return false;
}

export function isFilePartial(f) {
  if (!f || f.excluded || isFileFailed(f)) return false;
  if (['queued', 'retry_queued', 'parsing', 'classifying', 'extracting', 'duplicate', 'reference'].includes(f.status)) {
    return false;
  }
  const cov = f.extraction_coverage || f.extraction?.coverage;
  return Boolean(cov && cov.complete === false);
}

const DOUBTFUL_SUBJECT_STATES = new Set(['assumed_borrower', 'unverified', 'mismatch', 'unknown']);

function subReviewNeeded(f) {
  const value = f?.extraction?.sub_review_needed ?? f?.extraction_summary?.sub_review_needed;
  return Array.isArray(value) ? value.filter(Boolean) : [];
}

export function isFileDoubtful(f) {
  if (!f || f.excluded) return false;
  if (['queued', 'retry_queued', 'parsing', 'classifying', 'extracting', 'duplicate', 'reference'].includes(f.status)) {
    return false;
  }
  if (isPhotoArchive(f)) return false;
  if (isUnreadableOriginal(f) || isFileFailed(f) || isFilePartial(f) || subReviewNeeded(f).length) return true;
  return DOUBTFUL_SUBJECT_STATES.has(f.subject_check?.status);
}

export function isFileAbnormal(f) {
  return isFileFailed(f) || isFilePartial(f);
}

export function describeFileFailure(f) {
  if (!f) return '';
  if (f.error) return businessError(f.error);
  if (isUnreadableOriginal(f)) return archiveKind(f) === 'source_quality_review'
    ? '原件识别质量不足，候选数值已保留供人工核对，未自动写入报告'
    : '原件字迹手写或模糊，文字识别无法可靠读取关键数值，已保留原件供人工核对，未自动写入报告';
  const pending = subReviewNeeded(f);
  if (pending.length) return `${pending.join('、')}关键字段未完整识别，需人工核对原件`;
  const warnings = f.extraction?.warnings || f.extraction_summary?.warnings || [];
  const joined = warnings.join(' ');
  if (/请输入|空白表单|录入界面|占位符/.test(joined)) {
    return '原件为空白录入表单（关键项均为“请输入/请选择”空占位符），无实际填写数据';
  }
  if (/dify_workflow_not_succeeded/i.test(joined)) {
    return '上游大模型连接瞬时闪断，点击右侧「重试」即可重新识别';
  }
  if (/dify_output_invalid/i.test(joined)) {
    return '文字已识别，但大模型结构化返回格式偶发异常，点击右侧「重试」即可重抽';
  }
  if (isFilePartial(f)) {
    const cov = f.extraction_coverage || f.extraction?.coverage || {};
    if (Array.isArray(cov.failed_pages) && cov.failed_pages.length > 0) {
      return `第 ${cov.failed_pages.join('、')} 页解析未完成，点击右侧「重试」可补抽`;
    }
    if (typeof cov.total_chunks === 'number' && cov.total_chunks > 0 && typeof cov.completed_chunks === 'number' && cov.completed_chunks < cov.total_chunks) {
      return `已完成 ${cov.completed_chunks}/${cov.total_chunks} 个抽取批次，存在未完成分段，点击右侧「重试」可补抽`;
    }
    return '部分内容未完整识别，点击右侧「重试」可补抽';
  }
  if (warnings.length > 0) {
    return interfaceText(String(warnings[0]).replace(/^第\d+块抽取未完成：/, ''));
  }
  if (f.status === 'interrupted') return '处理已中断，可点击右侧「重试」继续';
  if (f.status === 'needs_classification') return '未能自动判定材料类型，请核查原件内容';
  if (isFileFailed(f)) return '未从原件中提取到带原文依据的有效字段，点击查看详情';
  return '';
}

export function fileStatusMeta(f) {
  if (f.excluded) return { label: '已舍弃', cls: 'pending' };
  if (f.status === 'duplicate') return { label: '重复已跳过', cls: 'pending' };
  if (f.status === 'reference') return { label: '参考样本', cls: 'pending' };
  if (isSignatureArchive(f)) return { label: '签章/附页存证', cls: 'pending' };
  if (isPhotoArchive(f)) return { label: '影像存证', cls: 'pending' };
  if (isUnreadableOriginal(f)) return { label: '手写/模糊待核', cls: 'amber' };
  if (['queued', 'retry_queued'].includes(f.status)) return { label: '排队等待', cls: 'pending' };
  if (f.status === 'parsing') return { label: '文档解析中', cls: 'running' };
  if (f.status === 'classifying') return { label: '智能分类中', cls: 'running' };
  if (f.status === 'extracting') {
    const chunkTxt = f.total_chunks ? ` ${f.completed_chunks || 0}/${f.total_chunks}` : '';
    return { label: `抽取核验${chunkTxt}`, cls: 'running' };
  }
  if (isFileFailed(f)) return { label: '识别失败', cls: 'warn' };
  if (isFilePartial(f)) {
    return { label: '部分识别', cls: 'amber' };
  }
  const pending = subReviewNeeded(f);
  if (pending.length) return { label: `部分待核·${pending.join('、')}`, cls: 'amber' };
  const sc = f.subject_check?.status;
  if (sc === 'assumed_borrower') return { label: '默认纳入·待核归属', cls: 'amber' };
  if (sc === 'mismatch') return { label: '主体不一致', cls: 'amber' };
  if (sc === 'unverified') return { label: '归属待核', cls: 'amber' };
  const count = f.extraction?.field_count ?? f.extraction_summary?.field_count ?? f.extraction?.fields?.length;
  if (count === 0) return { label: '已归档（无结构化字段）', cls: 'pending' };
  return { label: '已识别', cls: 'done' };
}

// Session management with deduplicated promise
let sessionPromise = null;

export function ensureSession(forceRefresh = false) {
  if (forceRefresh) sessionPromise = null;
  if (!sessionPromise) {
    sessionPromise = fetch('/api/v2/session', { credentials: 'same-origin' })
      .then(async (res) => {
        if ([401, 404].includes(res.status) && ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname)) {
          const localRes = await fetch('/local', { credentials: 'same-origin' });
          if (localRes.ok) {
            return fetch('/api/v2/session', { credentials: 'same-origin' });
          }
        }
        return res;
      })
      .then(async (res) => {
        if (!res.ok) {
          let detail = '';
          try {
            const j = await res.json();
            detail = j?.detail || j?.code || '';
          } catch {
            detail = '';
          }
          throw new Error(ERROR_MAP[detail] || detail || '材料处理服务连接异常');
        }
        return res.json().catch(() => ({ ok: true }));
      })
      .catch((err) => {
        sessionPromise = null;
        throw err;
      });
  }
  return sessionPromise;
}

function extractApiError(body, fallback) {
  const detail = body?.detail;
  if (typeof detail === 'string') return ERROR_MAP[detail] || detail;
  if (Array.isArray(detail?.blockers) && detail.blockers.length) return detail.blockers.join('；');
  if (Array.isArray(detail?.fields) && detail.fields.length) {
    return `请先核对以下冲突字段：${detail.fields.map(fieldLabel).join('、')}`;
  }
  if (detail?.code) return ERROR_MAP[detail.code] || detail.code;
  return fallback;
}

export async function v2Request(path, init = {}) {
  await ensureSession();
  const opts = { credentials: 'same-origin', ...init };
  let res = await fetch(`/api/v2${path}`, opts);
  if (res.status === 401) {
    await ensureSession(true);
    res = await fetch(`/api/v2${path}`, opts);
  }
  const text = await res.text();
  let body = null;
  try {
    body = text ? JSON.parse(text) : null;
  } catch {
    body = null;
  }
  if (!res.ok) {
    throw new Error(extractApiError(body, `请求失败 (HTTP ${res.status})`));
  }
  return body;
}

// Cached static metadata & templates in browser memory
let cachedMaterialMeta = null;
const templateLayoutCache = new Map();

export async function fetchMaterialTypes() {
  if (cachedMaterialMeta) return cachedMaterialMeta;
  cachedMaterialMeta = await v2Request('/material-types');
  return cachedMaterialMeta;
}

export function fetchTaskList(deleted = false) {
  return v2Request(`/tasks?summary=true${deleted ? '&deleted=true' : ''}`);
}

export function deleteTask(tid) {
  return v2Request(`/tasks/${encodeURIComponent(tid)}`, { method: 'DELETE' });
}

export function restoreTask(tid) {
  return v2Request(`/tasks/${encodeURIComponent(tid)}/restore`, { method: 'POST' });
}

export function purgeTask(tid) {
  return v2Request(`/tasks/${encodeURIComponent(tid)}/permanent`, { method: 'DELETE' });
}

export function purgeDeletedTasks() {
  return v2Request('/tasks/deleted', { method: 'DELETE' });
}

export function fetchTaskProgress(tid) {
  return v2Request(`/tasks/${encodeURIComponent(tid)}?view=progress`);
}

export function fetchTaskWorkbench(tid) {
  return v2Request(`/tasks/${encodeURIComponent(tid)}?view=workbench`);
}

export function fetchFilePreview(tid, fid) {
  return v2Request(`/tasks/${encodeURIComponent(tid)}/files/${encodeURIComponent(fid)}/preview`);
}

export function fetchFileEvidence(tid, fid, { offset = 0, limit = 80, q = '' } = {}) {
  const params = new URLSearchParams({ offset: String(offset), limit: String(limit) });
  if (q) params.set('q', q);
  return v2Request(`/tasks/${encodeURIComponent(tid)}/files/${encodeURIComponent(fid)}/evidence?${params}`);
}

export async function fetchReviewTemplate(tid, templateCode = '') {
  if (templateCode && templateLayoutCache.has(templateCode)) {
    return templateLayoutCache.get(templateCode);
  }
  const layout = await v2Request(`/tasks/${encodeURIComponent(tid)}/review-template`);
  if (layout?.code) templateLayoutCache.set(layout.code, layout);
  return layout;
}

export function fetchFieldSources(tid, field) {
  return v2Request(`/tasks/${encodeURIComponent(tid)}/field-evidence?field=${encodeURIComponent(field)}`);
}

export function fetchFieldPreview(tid, field, index, sourceKey, page) {
  const params = new URLSearchParams({
    field,
    index: String(index),
    source_key: sourceKey,
  });
  if (page) params.set('page', String(page));
  return v2Request(`/tasks/${encodeURIComponent(tid)}/field-evidence?${params}`);
}

export function setFileInclusion(tid, fid, excluded) {
  return v2Request(`/tasks/${encodeURIComponent(tid)}/files/${encodeURIComponent(fid)}/inclusion`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ excluded }),
  });
}

export function retryFile(tid, fid) {
  return v2Request(`/tasks/${encodeURIComponent(tid)}/files/${encodeURIComponent(fid)}/retry`, {
    method: 'POST',
  });
}

export function cancelFile(tid, fid) {
  return v2Request(`/tasks/${encodeURIComponent(tid)}/files/${encodeURIComponent(fid)}/cancel`, {
    method: 'POST',
  });
}

export function saveReviewFields(tid, { revision, reviewRevision = 0, fields = {}, ackAlerts = [] }) {
  return v2Request(`/tasks/${encodeURIComponent(tid)}/review-fields`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      revision,
      review_revision: reviewRevision,
      fields: fields || {},
      ...(Array.isArray(ackAlerts) && ackAlerts.length ? { ack_alerts: ackAlerts } : {}),
    }),
  });
}

export function reassessCredit(tid, { revision, reviewRevision = 0 }) {
  return v2Request(`/tasks/${encodeURIComponent(tid)}/reassess`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ revision, review_revision: reviewRevision }),
  });
}

export function confirmReport(tid, { revision, reviewRevision = 0, fields = {}, allowIncomplete = true }) {
  return v2Request(`/tasks/${encodeURIComponent(tid)}/confirm`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      reviewed: true,
      revision,
      review_revision: reviewRevision,
      fields,
      allow_incomplete: allowIncomplete,
    }),
  });
}

export async function submitTaskFiles({
  company,
  amountWan,
  loanType,
  files,
  fileTypes,
  appendTaskId = '',
  reviewField = '',
  onBytes,
}) {
  await ensureSession(true);
  const form = new FormData();
  form.set('company', String(company).trim());
  form.set('amount_wan', String(amountWan));
  form.set('loan_type', loanType);
  form.set('file_types', JSON.stringify(fileTypes || files.map(() => 'auto')));
  if (reviewField) form.set('review_field', reviewField);
  for (const f of files) form.append('files', f);

  const url = appendTaskId
    ? `/api/v2/tasks/${encodeURIComponent(appendTaskId)}/files`
    : '/api/v2/tasks';

  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', url);
    xhr.withCredentials = true;
    if (onBytes) {
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable) onBytes(e.loaded, e.total);
      };
    }
    xhr.onload = () => {
      let data = null;
      try {
        data = JSON.parse(xhr.responseText);
      } catch {
        data = null;
      }
      if (xhr.status >= 400) {
        reject(new Error(extractApiError(data, `上传失败 (HTTP ${xhr.status})`)));
      } else if (!data?.id) {
        reject(new Error('服务未返回有效档案编号'));
      } else {
        resolve(data);
      }
    };
    xhr.onerror = () => reject(new Error('上传网络连接中断，请检查服务状态后重试'));
    xhr.onabort = () => reject(new Error('上传已中止'));
    xhr.send(form);
  });
}

export async function downloadStreamWithProgress(url, onProgress) {
  await ensureSession();
  const res = await fetch(url, { credentials: 'same-origin' });
  if (!res.ok) {
    let msg = `下载失败 (HTTP ${res.status})`;
    try {
      const errBody = await res.json();
      msg = extractApiError(errBody, msg);
    } catch {
      // ignore non-json body
    }
    throw new Error(msg);
  }

  let filename = '';
  const cd = res.headers.get('content-disposition') || '';
  const utf8Match = cd.match(/filename\*=UTF-8''([^;]+)/i);
  const plainMatch = cd.match(/filename="?([^";]+)"?/i);
  if (utf8Match) filename = decodeURIComponent(utf8Match[1]);
  else if (plainMatch) filename = plainMatch[1];

  const total = Number(res.headers.get('content-length') || 0);
  if (!res.body) {
    const blob = await res.blob();
    onProgress?.({ received: blob.size, total: blob.size, percent: 100 });
    return { blob, filename };
  }

  const reader = res.body.getReader();
  const chunks = [];
  let received = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    received += value.byteLength;
    const pct = total > 0 ? Math.min(100, Math.round((received / total) * 100)) : 75;
    onProgress?.({ received, total, percent: pct });
  }
  onProgress?.({ received, total: total || received, percent: 100 });
  const blob = new Blob(chunks, {
    type: res.headers.get('content-type') || 'application/octet-stream',
  });
  return { blob, filename };
}

const originalBlobCache = new Map();

function inferPreviewMime(filename = '', serverType = '') {
  const ext = (String(filename).match(/\.([a-z0-9]+)$/i)?.[1] || '').toLowerCase();
  const map = {
    pdf: 'application/pdf',
    jpg: 'image/jpeg',
    jpeg: 'image/jpeg',
    png: 'image/png',
    webp: 'image/webp',
    gif: 'image/gif',
    bmp: 'image/bmp',
    svg: 'image/svg+xml',
    csv: 'text/csv; charset=utf-8',
    txt: 'text/plain; charset=utf-8',
    md: 'text/plain; charset=utf-8',
  };
  return {
    ext,
    mime: map[ext] || (serverType && serverType !== 'application/octet-stream' ? serverType : 'application/octet-stream'),
  };
}

export async function fetchOriginalBlob(url, filenameHint = '') {
  if (originalBlobCache.has(url)) {
    return originalBlobCache.get(url);
  }
  await ensureSession();
  const res = await fetch(url, { credentials: 'same-origin' });
  if (!res.ok) {
    throw new Error(`加载原件失败 (HTTP ${res.status})`);
  }
  let cdName = filenameHint;
  const cd = res.headers.get('content-disposition') || '';
  const utf8Match = cd.match(/filename\*=UTF-8''([^;]+)/i);
  const plainMatch = cd.match(/filename="?([^";]+)"?/i);
  if (utf8Match) cdName = decodeURIComponent(utf8Match[1]);
  else if (plainMatch) cdName = plainMatch[1];

  const buf = await res.arrayBuffer();
  const { ext, mime } = inferPreviewMime(cdName, res.headers.get('content-type') || '');
  const blob = new Blob([buf], { type: mime });
  const blobUrl = URL.createObjectURL(blob);
  const entry = { blob, blobUrl, mime, ext, rawName: cdName };

  if (originalBlobCache.size >= 12) {
    const oldestKey = originalBlobCache.keys().next().value;
    const oldest = originalBlobCache.get(oldestKey);
    if (oldest?.blobUrl) URL.revokeObjectURL(oldest.blobUrl);
    originalBlobCache.delete(oldestKey);
  }
  originalBlobCache.set(url, entry);
  return entry;
}

export function triggerBrowserDownload(blob, filename) {
  const href = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = href;
  a.download = filename || '尽调报告.docx';
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(href), 5000);
}

export async function fetchSyntheticSamples() {
  const res = await fetch('/api/workbench-samples', { cache: 'no-cache' });
  if (!res.ok) throw new Error('测试小样本加载失败');
  const pack = await res.json();
  const fileEntries = (pack.files || []).map((item) => {
    const file = new File([item.content], item.filename, {
      type: item.mime || 'text/plain; charset=utf-8',
      lastModified: Date.now(),
    });
    return { file, typeId: item.typeId || 'auto' };
  });
  return {
    company: pack.company,
    amountWan: pack.amountWan,
    loanType: pack.loanType,
    entries: fileEntries,
  };
}

/**
 * Exact 7-stage server weight model (5% + 5% + 35% + 30% + 5% + 17% + 3% = 100%, capped at 75% before confirm)
 */
// Each response is a new object; count down between polls without mutating server data.
const timingReceived = new WeakMap();
export function estimateBatchTiming(task) {
  if (!task || !['queued', 'processing', 'uploading'].includes(task.status)) return { remaining: 0, total: 0 };
  const start = Date.parse(task.batch_started_at || task.started_at || task.created_at || '');
  const elapsed = Number.isFinite(start) ? Math.max(0, (Date.now() - start) / 1000) : 0;
  const ids = task.batch_file_ids || [];
  const files = (task.files || []).filter(f => (!ids.length || ids.includes(f.id)) && f.duplicate_of == null && f.role !== 'reference_output' && !['duplicate','reference'].includes(f.status));
  const pending = files.filter(f => !TERMINAL_FILE_STATES.has(f.status));
  if (!pending.length) return { remaining: 0, total: Math.round(elapsed) };
  const supplied = task.estimated_remaining_seconds;
  let remaining;
  if (typeof supplied === 'number' && Number.isFinite(supplied) && supplied >= 0) {
    if (!timingReceived.has(task)) timingReceived.set(task, Date.now());
    remaining = Math.max(1, Math.round(supplied - (Date.now() - timingReceived.get(task)) / 1000));
  } else {
    const num = (value, fallback = 0) => value != null && Number.isFinite(Number(value)) && Number(value) >= 0 ? Number(value) : fallback;
    const values = pending.map(f => {
      const initial = num(f.initial_estimated_seconds || f.estimated_seconds, 8) || 8;
      if (['queued','retry_queued'].includes(f.status)) return initial;
      const since = Date.parse(f.remaining_updated_at || f.started_at || '');
      const age = Number.isFinite(since) ? Math.max(0, (Date.now() - since) / 1000) : 0;
      return Math.max(3, num(f.remaining_seconds, initial) - age);
    });
    const workers = Math.max(1, Math.floor(num(task.effective_workers, 4)) || 4);
    const lanes = Array.from({length: workers}, () => 0);
    let maxSingle = 0;
    values.sort((a, b) => b - a).forEach(value => {
      maxSingle = Math.max(maxSingle, value);
      let shortest = 0;
      for (let i = 1; i < lanes.length; i++) if (lanes[i] < lanes[shortest]) shortest = i;
      lanes[shortest] += value;
    });
    let queueRem = 0;
    for (const lane of lanes) queueRem = Math.max(queueRem, lane);
    const done = files.filter(f => ['extracted','needs_review','needs_classification'].includes(f.status));
    const doneWeight = done.reduce((sum, f) => sum + num(f.initial_estimated_seconds || f.estimated_seconds), 0);
    let blended = queueRem;
    if (done.length >= 5 && elapsed >= 20 && doneWeight > 0) {
      const alpha = Math.min(.85, done.length / 15);
      blended = (1 - alpha) * queueRem + alpha * elapsed * values.reduce((a, b) => a + b, 0) / doneWeight;
    }
    remaining = Math.max(3, Math.round(Math.max(blended, maxSingle)));
  }
  return { remaining, total: Math.floor(elapsed) + remaining };
}

export function computeStageProgress(task) {
  if (!task) {
    return {
      percent: 0,
      capped: true,
      capReason: '等待建立客户档案',
      etaText: '添加材料后点击「上传并开始处理」',
      stages: [
        { code: 'BASIC_INFO', state: 'pending' },
        { code: 'UPLOAD_PRECHECK', state: 'pending' },
        { code: 'PARSING', state: 'pending' },
        { code: 'EXTRACTION_VALIDATION', state: 'pending' },
        { code: 'CONFIRMATION', state: 'pending' },
        { code: 'REPORT_GENERATION', state: 'pending' },
        { code: 'FINALIZE', state: 'pending' },
      ],
    };
  }
  const files = task.batch_file_ids?.length
    ? task.files.filter((f) => task.batch_file_ids.includes(f.id))
    : task.files || [];
  const count = Math.max(1, files.length);
  const isFinal = task.status === 'generated';
  const isReview = task.status === 'review' || isFinal;
  const isFailed = ['failed', 'rejected', 'interrupted'].includes(task.status);

  const parsedCount = files.filter(
    (f) => TERMINAL_FILE_STATES.has(f.status) || f.status === 'extracting',
  ).length;
  const extractionUnits = files.reduce((sum, f) => {
    if (TERMINAL_FILE_STATES.has(f.status)) return sum + 1;
    if (f.total_chunks) return sum + Math.min(1, (f.completed_chunks || 0) / f.total_chunks);
    return sum;
  }, 0);

  const isExtracting = !isReview && files.some((f) => f.status === 'extracting');
  const isParsing = !isReview && !isExtracting && ['queued', 'processing'].includes(task.status);

  const makeStage = (code, weight, units, total, running) => {
    const ratio = total > 0 ? Math.min(1, units / total) : 0;
    const state =
      units >= total && total > 0
        ? 'done'
        : isFailed && running
          ? 'failed'
          : running
            ? 'running'
            : 'pending';
    return { code, weight, internal: ratio * 100, state };
  };

  const stages = [
    makeStage('BASIC_INFO', 5, 1, 1, false),
    makeStage('UPLOAD_PRECHECK', 5, files.length, count, false),
    makeStage('PARSING', 35, isReview ? count : parsedCount, count, isParsing),
    makeStage('EXTRACTION_VALIDATION', 30, isReview ? count : extractionUnits, count, isExtracting),
    makeStage('CONFIRMATION', 5, isFinal ? 1 : 0, 1, isReview && !isFinal),
    makeStage('REPORT_GENERATION', 17, isFinal ? 1 : 0, 1, false),
    makeStage('FINALIZE', 3, isFinal ? 1 : 0, 1, false),
  ];

  const rawPct = stages.reduce((sum, s) => sum + (s.internal * s.weight) / 100, 0);
  const percent = Math.round(Math.min(isFinal ? 100 : 75, rawPct));

  const pendingFiles = files.filter((f) => !TERMINAL_FILE_STATES.has(f.status));
  let etaText = '材料识别已全部结束';
  if (pendingFiles.length > 0 && ['queued', 'processing'].includes(task.status)) {
    const { remaining } = estimateBatchTiming(task);
    etaText = `并行处理中（剩余 ${pendingFiles.length}/${files.length} 份 · 预计剩余约 ${formatDuration(remaining, { isEstimate: true })}）`;
  } else if (isFinal) {
    etaText = `已生成第 ${task.revision || 1} 版正式报告`;
  } else if (isReview) {
    etaText = `识别完成（耗时 ${task.actual_seconds != null ? formatDuration(task.actual_seconds) : '—'}），可进入 03 步审稿`;
  } else if (isFailed) {
    etaText = task.message || '部分材料处理中断或失败，可单独重试';
  }

  return {
    percent,
    capped: !isFinal,
    capReason: isFinal
      ? `第 ${task.revision || 1} 版双版本报告已生成归档（100%）`
      : isReview
        ? '资料解析与交叉核验完成（75% 草稿就绪，确认后达 100%）'
        : task.message || '服务端并行解析与抽取中…',
    etaText,
    stages,
  };
}

export function matchTemplateTier(amountWan, loanType) {
  if (loanType === '固定资产贷款') {
    return {
      supported: false,
      code: '',
      badge: '暂不支持生成',
      title: '固定资产贷款暂未配置自动报告模板（后端将拦截提交）',
    };
  }
  const amt = Number(amountWan);
  if (!Number.isFinite(amt) || amt <= 0 || amt > 1000) {
    return {
      supported: true,
      code: '',
      badge: '待输入有效金额',
      title: '请输入 0 ~ 1,000 万元之间的申请金额以匹配三档 Word 模板',
    };
  }
  if (amt <= 50) {
    return {
      supported: true,
      code: 'template2',
      badge: '微贷简表 · ≤50万',
      title: '自动匹配：50 万元及以下小微快审调查表模板 (template2.docx)',
    };
  }
  if (amt <= 200) {
    return {
      supported: true,
      code: 'puhui',
      badge: '普惠标准版 · 50–200万',
      title: '自动匹配：50 万至 200 万元普惠标准尽职调查表模板 (puhui.docx)',
    };
  }
  return {
    supported: true,
    code: 'template3',
    badge: '详尽调查版 · 200–1000万',
    title: '自动匹配：200 万至 1,000 万元详尽授信调查报告模板 (template3.docx)',
  };
}

export function triggerExternalQuery(tid, revision) {
  return v2Request(`/tasks/${encodeURIComponent(tid)}/external-query`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ revision }),
  });
}
