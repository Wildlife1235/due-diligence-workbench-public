/**
 * Authentic Ganzhou Bank Word Template Table & Multi-Format Original Evidence Renderer
 * Renders /api/v2/tasks/{tid}/review-template & /api/v2/tasks/{tid}/field-evidence
 */

import { fieldLabel, interfaceText } from './api.js?v=20261203g';

export function escapeHtml(str = '') {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

export function highlightTextHtml(rawText = '', needles = []) {
  const text = String(rawText || '');
  if (!text) return '';
  const validNeedles = (needles || [])
    .map((n) => String(n || '').trim())
    .filter((n) => n.length >= 2);
  if (!validNeedles.length) return escapeHtml(text);

  // Alphanumeric/CJK normalized index mapping (mirrors ReportTableReview.tsx)
  const positions = [];
  let norm = '';
  for (let i = 0; i < text.length; i++) {
    if (/[\p{L}\p{N}]/u.test(text[i])) {
      positions.push(i);
      norm += text[i].toLowerCase();
    }
  }
  for (const rawNeedle of validNeedles) {
    const needle = rawNeedle.replace(/[^\p{L}\p{N}]/gu, '').toLowerCase();
    if (needle.length < 2) continue;
    let from = 0;
    let prev = 0;
    const chunks = [];
    while ((from = norm.indexOf(needle, from)) >= 0) {
      const start = positions[from];
      const end = positions[from + needle.length - 1] + 1;
      chunks.push(escapeHtml(text.slice(prev, start)));
      chunks.push(`<mark>${escapeHtml(text.slice(start, end))}</mark>`);
      prev = end;
      from += needle.length;
    }
    if (chunks.length) {
      chunks.push(escapeHtml(text.slice(prev)));
      return chunks.join('');
    }
  }
  return escapeHtml(text);
}

export function getFieldStatus(task, edits, name) {
  if (name === '__credit_assessment') return 'readonly';
  const f = task?.fields?.[name];
  const edited = edits?.[name];
  if (f?.readonly) return 'readonly';
  if (f?.source === 'conflict' && (!edited || !edited.trim())) return 'conflict';
  if (f?.source === 'not_applicable' && edited === undefined) return 'unused';
  const currentVal = edited !== undefined ? edited : (f?.value ?? '');
  if (!String(currentVal).trim() || (f?.source === 'missing' && edited === undefined)) {
    return 'missing';
  }
  if (edited !== undefined && edited !== f?.value) return 'manual';
  if (f?.source === 'manual') return 'manual';
  return 'filled';
}

const MANAGER_MANUAL_FIELDS = new Set([
  '主办调查人', '协办调查人', '授信综述_年', '授信综述_月', '授信综述_日',
  '不良嗜好情况', '从事本行业年限', '集团限额', '资金需求测算及还款来源分析',
  '最高额授信额度测算', '授信金额', '授信结论期限', '授信结论利率',
  '授信结论担保方式', '还款方式', '详细用信条件',
]);

export function isManagerManualField(task, fieldName) {
  const field = task?.fields?.[fieldName];
  if (fieldName === '__credit_assessment' || field?.readonly || field?.source === 'not_applicable') return false;
  return field?.gap?.status === 'manual_required' || MANAGER_MANUAL_FIELDS.has(fieldName)
    || /^主要结算情况.*(?:账户用途|备注)\d*$/.test(fieldName);
}

export function isOptionalEmptyField(task, edits, key) {
  if (getFieldStatus(task, edits, key) !== 'missing' || isManagerManualField(task, key)) return false;
  const val = (name) => {
    const f = task?.fields?.[name];
    if (!f || (f.source === 'conflict' && edits?.[name] === undefined) || f.source === 'not_applicable') return '';
    return String(edits?.[name] ?? f.value ?? '').trim();
  };
  if (/^(主要股东|股权比例)[2-6]$/.test(key)) {
    const ratios = [];
    for (let i = 0; i <= 6; i++) {
      const suffix = i ? String(i) : '';
      const raw = val(`股权比例${suffix}`);
      if (raw) {
        if (!val(`主要股东${suffix}`) || !/^\d+(?:\.\d+)?[%％]?$/.test(raw)) return false;
        ratios.push(Number(raw.replace(/[%％]$/, '')));
      }
    }
    const total = ratios.reduce((a, b) => a + b, 0);
    return ratios.length > 0 && total >= 99.9 && total <= 100.1;
  }
  if (/^(与借款人有实质经营的关联企业客户名称|与借款人或实际控制人关系|经营情况简述|与借款人关联交易情况)[13]$/.test(key)) {
    return Boolean((task?.external_data?.mode && task.external_data.mode !== 'disabled') || val('与借款人有实质经营的关联企业客户名称'));
  }
  if (key === '流动资金循环贷款') {
    const product = val('申请产品');
    return Boolean(product && !product.includes('流动资金循环贷款') && !/[、，,;\/＋+]|组合|多产品/.test(product));
  }
  if (['担保对象','担保期限','风险描述','本行担保金额','他行担保金额','其他或有负债'].includes(key)) {
    const statement = val('借款人对外担保具体情况') + val('借款人征信情况及不良记录');
    return /无对外担保|未提供对外保证|对外担保为0|无担保/.test(statement)
      && !(task?.files || []).some((f) => !f.excluded && f.extraction?.type_id === 'M23');
  }
  const match = key.match(/^(.+)（(本期|上期|上两期)）$/);
  if (match) {
    const balance = ['预收款项','短期私人借款','其他流动资产','其他短期债务','非流动负债合计','其他资产合计','其他负债合计','其他经营资产','其他非经营资产'];
    const profit = ['营业税金及附加','营业费用','资产减值损失','加：公允价值变动收益','投资收益','加：营业外收入','减：营业外支出','减：所得税'];
    const core = balance.includes(match[1]) ? ['资产总计','负债合计'] : profit.includes(match[1]) ? ['营业收入','净利润'] : [];
    return core.length > 0 && core.every((name) => Boolean(val(`${name}（${match[2]}）`)));
  }
  return false;
}

export function matchesReviewFilter(task, edits, key, mode) {
  const st = getFieldStatus(task, edits, key);
  if (st === 'unused') return false;
  if (mode === 'all') return true;
  if (mode === 'alert') return st !== 'manual' && Array.isArray(task?.fields?.[key]?.review_alerts)
    && task.fields[key].review_alerts.some((a) => a.level === 'warn');
  if (mode === 'manual_entry') return st === 'missing' && isManagerManualField(task, key);
  if (mode === 'optional_empty') return isOptionalEmptyField(task, edits, key);
  if (mode === 'missing') return st === 'missing' && !isManagerManualField(task, key) && !isOptionalEmptyField(task, edits, key);
  return (st === 'manual' || st === 'readonly' ? 'filled' : st) === mode;
}

export function getFieldValue(task, edits, name) {
  if (name === '__credit_assessment') {
    return task?.credit_assessment?.text || '系统根据当前已识别材料自动生成初步授信审查建议。';
  }
  if (edits && edits[name] !== undefined) return edits[name];
  return task?.fields?.[name]?.value ?? '';
}

const BADGE_LABELS = {
  filled: '已取证',
  manual: '人工修订',
  conflict: '冲突待定',
  missing: '待补充',
  readonly: '自动派生',
  unused: '不适用',
};

/**
 * Render Word document layout blocks (paragraphs + nested colSpan/rowSpan tables) into DOM
 */
export function renderWordTemplateLayout({
  container,
  layout,
  task,
  edits,
  activeField,
  filterMode = 'all',
  searchQuery = '',
  onSelectField,
}) {
  if (!container) return { counts: { all: 0, filled: 0, conflict: 0, alert: 0, manualEntry: 0, missing: 0, optionalEmpty: 0 }, firstEditable: '' };
  container.innerHTML = '';

  const counts = { all: 0, filled: 0, conflict: 0, alert: 0, manualEntry: 0, missing: 0, optionalEmpty: 0 };
  const seenFields = new Set();
  let firstEditable = '';
  let firstConflict = '';
  const q = searchQuery.trim().toLowerCase();

  // Compute counts across all mapped template fields
  for (const key of Object.keys(task?.fields || {})) {
    const st = getFieldStatus(task, edits, key);
    if (st === 'unused') continue;
    counts.all++;
    const hasAlert = Array.isArray(task?.fields?.[key]?.review_alerts)
      && task.fields[key].review_alerts.some((a) => a.level === 'warn')
      && st !== 'manual';
    if (hasAlert) counts.alert++;
    if (st === 'conflict') {
      counts.conflict++;
      if (!firstConflict) firstConflict = key;
    } else if (st === 'missing') {
      if (isManagerManualField(task, key)) counts.manualEntry++;
      else if (isOptionalEmptyField(task, edits, key)) counts.optionalEmpty++;
      else counts.missing++;
    } else {
      counts.filled++;
    }
    if (!firstEditable && st !== 'readonly') firstEditable = key;
  }

  if (!layout?.blocks?.length) {
    // Fallback grouped key-value table if layout hasn't loaded yet
    const table = document.createElement('table');
    table.className = 'wb-report-table';
    const tbody = document.createElement('tbody');
    for (const [key, fieldObj] of Object.entries(task?.fields || {})) {
      const st = getFieldStatus(task, edits, key);
      if (st === 'unused') continue;
      const val = getFieldValue(task, edits, key);
      if (q && !`${fieldLabel(key)} ${val}`.toLowerCase().includes(q)) continue;

      const tr = document.createElement('tr');
      const th = document.createElement('th');
      th.textContent = fieldLabel(key);
      const td = document.createElement('td');
      if (key === activeField) td.classList.add('is-selected');
      if (st === 'conflict') td.classList.add('st-conflict');
      if (st === 'missing') td.classList.add('st-missing');

      const btn = buildFieldButton({ key, val, st, fieldObj, task, edits, q, filterMode, isSelected: key === activeField, onSelectField });
      td.appendChild(btn);
      tr.append(th, td);
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    container.appendChild(table);
    return { counts, firstEditable: firstConflict || firstEditable };
  }

  function renderBlocks(blocks, isInsideCell = false) {
    const frag = document.createDocumentFragment();
    for (const block of blocks || []) {
      if (block.kind === 'p') {
        const p = document.createElement('div');
        p.className = isInsideCell ? 'wb-word-cell-p' : 'wb-word-doc-p';
        if (block.align === 'center') p.style.textAlign = 'center';
        else if (block.align === 'right') p.style.textAlign = 'right';

        if (!block.parts || block.parts.length === 0) {
          if (!isInsideCell) continue;
          p.innerHTML = '&nbsp;';
        } else {
          for (const part of block.parts) {
            if (part.field) {
              const fname = part.field;
              seenFields.add(fname);
              const st = getFieldStatus(task, edits, fname);
              const val = getFieldValue(task, edits, fname);
              const btn = buildFieldButton({
                key: fname,
                val,
                st,
                fieldObj: task?.fields?.[fname],
                task,
                edits,
                q,
                filterMode,
                isSelected: fname === activeField,
                onSelectField,
              });
              p.appendChild(btn);
            } else if (part.text) {
              const span = document.createElement('span');
              span.className = 'wb-word-static';
              span.textContent = interfaceText(part.text);
              p.appendChild(span);
            }
          }
        }
        frag.appendChild(p);
      } else if (block.kind === 'table') {
        const wrap = document.createElement('div');
        wrap.className = 'wb-word-table-wrap';
        const tbl = document.createElement('table');
        tbl.className = 'wb-report-table wb-word-grid';

        if (Array.isArray(block.widths) && block.widths.length) {
          const totalW = block.widths.reduce((a, b) => a + b, 0) || 1;
          const colgroup = document.createElement('colgroup');
          for (const w of block.widths) {
            const col = document.createElement('col');
            col.style.width = `${((w / totalW) * 100).toFixed(2)}%`;
            colgroup.appendChild(col);
          }
          tbl.appendChild(colgroup);
        }

        const tbody = document.createElement('tbody');
        for (const row of block.rows || []) {
          const tr = document.createElement('tr');
          for (const cell of row || []) {
            const td = document.createElement('td');
            if (cell.span > 1) td.colSpan = cell.span;
            if (cell.rowspan > 1) td.rowSpan = cell.rowspan;
            if (cell.heading) td.classList.add('wb-word-heading-cell');
            td.appendChild(renderBlocks(cell.blocks, true));
            tr.appendChild(td);
          }
          tbody.appendChild(tr);
        }
        tbl.appendChild(tbody);
        wrap.appendChild(tbl);
        frag.appendChild(wrap);
      }
    }
    return frag;
  }

  container.appendChild(renderBlocks(layout.blocks, false));
  return { counts, firstEditable: firstConflict || firstEditable };
}

function buildFieldButton({
  key,
  val,
  st,
  fieldObj,
  task,
  edits,
  q = '',
  filterMode = 'all',
  isSelected = false,
  onSelectField,
}) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.dataset.field = key;
  btn.dataset.status = st;

  const alerts = st !== 'manual' && st !== 'unused' && Array.isArray(fieldObj?.review_alerts) ? fieldObj.review_alerts : [];
  const hasWarnAlert = alerts.some((a) => a.level === 'warn');
  const hasAlert = hasWarnAlert;

  const dimmedByFilter = !isSelected && !matchesReviewFilter(task, edits, key, filterMode);
  const hitBySearch = Boolean(q && `${fieldLabel(key)} ${val}`.toLowerCase().includes(q));

  btn.className = [
    'wb-cell-btn',
    'wb-word-field',
    `is-${st}`,
    isSelected ? 'is-active-field' : '',
    hasAlert ? 'has-review-alert' : '',
    hasWarnAlert ? 'has-review-warn' : '',
    isOptionalEmptyField(task, edits, key) ? 'is-optional-empty' : '',
    dimmedByFilter ? 'is-dimmed' : '',
    hitBySearch ? 'is-search-hit' : '',
  ]
    .filter(Boolean)
    .join(' ');

  if (st === 'unused') {
    btn.disabled = true;
    btn.innerHTML = `<span class="muted-val">不适用</span>`;
    return btn;
  }

  const labelTitle = fieldLabel(key);
  const alertTip = hasAlert ? `｜提醒：${(alerts.find((a) => a.level === 'warn') || alerts[0]).message}` : '';
  btn.title = `${labelTitle}（${BADGE_LABELS[st] || st}）${alertTip} · 点击查看原件依据与修订`;

  const displayStr = String(val || '').trim();
  const truncated =
    displayStr.length > 160 ? `${displayStr.slice(0, 160)}…` : displayStr;

  const valSpan = document.createElement('span');
  valSpan.className = displayStr ? 'wb-field-val-text' : 'wb-field-placeholder';
  valSpan.textContent = displayStr ? truncated : `[待填：${labelTitle}]`;

  const badgeWrap = document.createElement('span');
  badgeWrap.className = 'cell-badge-wrap';

  if (hasAlert && st !== 'conflict') {
    const alertBadge = document.createElement('span');
    alertBadge.className = `cell-alert-dot ${hasWarnAlert ? 'is-warn' : 'is-info'}`;
    alertBadge.textContent = hasWarnAlert ? '⚠ 复核' : 'ℹ 核对';
    badgeWrap.appendChild(alertBadge);
  }

  const badge = document.createElement('span');
  badge.className = `cell-badge ${st === 'unused' ? 'readonly' : st}`;
  badge.textContent = st === 'missing' && isManagerManualField(task, key) ? '手工录入' : isOptionalEmptyField(task, edits, key) ? '无/预留' : (BADGE_LABELS[st] || '待核');
  badgeWrap.appendChild(badge);

  btn.append(valSpan, badgeWrap);
  btn.addEventListener('click', () => onSelectField?.(key));
  return btn;
}

/**
 * Render multi-modal source preview inside right-hand dark provenance inspector
 */
export function renderOriginalPreview({
  quoteEl,
  previewData,
  fallbackQuote = '',
  onPageChange,
  onOpenModal,
}) {
  if (!quoteEl) return;
  if (!previewData) {
    quoteEl.innerHTML = fallbackQuote
      ? `<div class="ev-text-snippet">${highlightTextHtml(fallbackQuote, [fallbackQuote])}</div>`
      : `<div class="ev-empty-note">当前字段暂无关联原件片段，可直接在下方录入采用值，或点击「+ 针对此项补传材料」补充上传。</div>`;
    return;
  }

  const parts = [];

  // Top toolbar: page switcher & in-page QuickLook modal trigger (never forces file download!)
  const navBits = [];
  if (previewData.pages && previewData.pages > 1) {
    const cur = previewData.page || 1;
    navBits.push(
      `<div class="ev-page-nav mono">
        <button type="button" class="ev-pg-btn" data-pg="${Math.max(1, cur - 1)}" ${cur <= 1 ? 'disabled' : ''}>‹ 上一页</button>
        <span>第 ${cur} / ${previewData.pages} 页</span>
        <button type="button" class="ev-pg-btn" data-pg="${Math.min(previewData.pages, cur + 1)}" ${cur >= previewData.pages ? 'disabled' : ''}>下一页 ›</button>
      </div>`,
    );
  }
  if (previewData.original_url || previewData.image || previewData.rows || previewData.text || previewData.blocks) {
    navBits.push(
      `<button type="button" class="ev-orig-modal-btn mono" data-open-ql="btn">⤢ 弹窗查看原件</button>`,
    );
  }
  if (navBits.length) {
    parts.push(`<div class="ev-preview-toolbar">${navBits.join('')}</div>`);
  }

  // Verbatim quote banner
  const quoteStr = previewData.quote || fallbackQuote;
  if (quoteStr) {
    parts.push(
      `<div class="ev-quote-callout">
        <span class="mono ev-q-tag">原文逐字摘录</span>
        <div>${highlightTextHtml(quoteStr, previewData.needles || [quoteStr])}</div>
      </div>`,
    );
  }

  // Kind-specific visual preview
  if (previewData.kind === 'image' && previewData.image) {
    const boxesHtml = (previewData.boxes || [])
      .map(([x, y, w, h]) => {
        const left = (x * 100).toFixed(2);
        const top = (y * 100).toFixed(2);
        const width = Math.max(1.2, w * 100).toFixed(2);
        const height = Math.max(1.4, h * 100).toFixed(2);
        return `<span class="ev-hl-box" style="left:${left}%;top:${top}%;width:${width}%;height:${height}%"></span>`;
      })
      .join('');
    parts.push(
      `<div class="ev-img-stage is-clickable" data-open-ql="img" title="点击打开高清弹窗放大查看原件">
        <span class="ev-zoom-hint mono">⤢ 点击放大查看</span>
        <div class="ev-img-inner">
          <img src="${previewData.image}" alt="${escapeHtml(previewData.name || '原件页预览')}" loading="lazy" />
          ${boxesHtml}
        </div>
      </div>`,
    );
  } else if (previewData.kind === 'sheet' && Array.isArray(previewData.rows)) {
    const startRow = previewData.start_row || 1;
    const rowsHtml = previewData.rows
      .map((r, idx) => {
        const cells = r
          .slice(0, 8)
          .map((c) => `<td>${highlightTextHtml(String(c ?? ''), previewData.needles || [])}</td>`)
          .join('');
        return `<tr><th class="mono">${startRow + idx}</th>${cells}</tr>`;
      })
      .join('');
    parts.push(
      `<div class="ev-sheet-wrap">
        <div class="ev-sheet-caption mono">工作表：${escapeHtml(previewData.sheet || 'Sheet1')}</div>
        <table class="ev-mini-sheet"><tbody>${rowsHtml}</tbody></table>
      </div>`,
    );
  } else if (previewData.kind === 'text' && previewData.text) {
    parts.push(
      `<pre class="ev-raw-pre">${highlightTextHtml(previewData.text.slice(0, 1800), previewData.needles || [])}</pre>`,
    );
  } else if (previewData.kind === 'document' && Array.isArray(previewData.blocks)) {
    const flatLines = [];
    const collect = (blks) => {
      for (const b of blks || []) {
        if (b.kind === 'p') {
          const line = (b.parts || []).map((pt) => pt.text || '').join('').trim();
          if (line) flatLines.push(line);
        } else if (b.kind === 'table') {
          for (const row of b.rows || []) {
            const cells = row
              .map((c) => {
                const sub = [];
                for (const sb of c.blocks || []) {
                  if (sb.kind === 'p') sub.push((sb.parts || []).map((pt) => pt.text || '').join('').trim());
                }
                return sub.filter(Boolean).join(' ');
              })
              .filter(Boolean);
            if (cells.length) flatLines.push(cells.join(' ｜ '));
          }
        }
        if (flatLines.length >= 35) break;
      }
    };
    collect(previewData.blocks);
    parts.push(
      `<pre class="ev-raw-pre">${highlightTextHtml(flatLines.join('\n'), previewData.needles || [])}</pre>`,
    );
  } else if (previewData.message) {
    parts.push(`<div class="ev-empty-note">${escapeHtml(previewData.message)}</div>`);
  }

  quoteEl.innerHTML = parts.join('');
  quoteEl.querySelectorAll('.ev-pg-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      const targetPg = Number(btn.dataset.pg);
      if (targetPg > 0) onPageChange?.(targetPg);
    });
  });
  quoteEl.querySelectorAll('[data-open-ql]').forEach((el) => {
    el.addEventListener('click', () => onOpenModal?.());
  });
}
