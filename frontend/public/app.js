/**
 * 赣州银行 · 一键尽调（尽调工作台 /api/v2）
 */

import {
  TERMINAL_FILE_STATES,
  businessError,
  cancelFile,
  computeStageProgress,
  estimateBatchTiming,
  confirmReport,
  deleteTask,
  describeFileFailure,
  displayFileName,
  downloadStreamWithProgress,
  ensureSession,
  fetchFieldPreview,
  fetchFieldSources,
  fetchFileEvidence,
  fetchFilePreview,
  fetchMaterialTypes,
  fetchOriginalBlob,
  fetchReviewTemplate,
  fetchSyntheticSamples,
  fetchTaskList,
  fetchTaskProgress,
  fetchTaskWorkbench,
  fieldLabel,
  fileStatusMeta,
  formatBytes,
  formatDuration,
  formatRelativeTime,
  interfaceText,
  isFileAbnormal,
  isFileDoubtful,
  isFileFailed,
  isFilePartial,
  isUnreadableOriginal,
  matchTemplateTier,
  purgeDeletedTasks,
  purgeTask,
  restoreTask,
  reassessCredit,
  retryFile,
  saveReviewFields,
  setFileInclusion,
  submitTaskFiles,
  triggerBrowserDownload,
  triggerExternalQuery,
} from './js/api.js?v=20261204d';
import {
  escapeHtml,
  getFieldStatus,
  getFieldValue,
  isManagerManualField,
  isOptionalEmptyField,
  matchesReviewFilter,
  highlightTextHtml,
  renderOriginalPreview,
  renderWordTemplateLayout,
} from './js/template-renderer.js?v=20261204d';

const $ = (id) => document.getElementById(id);

const state = {
  stage: 1,
  backendOnline: false,
  backendInfo: { profile: 'local', model: 'qwen3.8-omni-flash', maxTaskFiles: 200 },
  // Step 1 draft inputs
  company: '',
  amountWan: '150',
  loanType: '普惠小微流动资金贷款',
  // Pending local files queued in Step 2 before upload
  pendingUploads: [], // { uid, file, typeId }
  // Active server task
  taskId: '',
  task: null, // full workbench task or progress task
  templateLayout: null,
  selectedFileId: '',
  fileEvidenceCache: new Map(),
  // Step 3 review state
  edits: {},
  filterMode: 'all',
  searchQuery: '',
  activeField: '',
  reviewCursorOrder: [],
  reviewReadyNext: false,
  fieldSources: [],
  activeSourceIdx: -1,
  activeSourcePage: undefined,
  activePreview: null,
  saveTimer: 0,
  saving: false,
  confirming: false,
  uploading: false,
  pollTimer: 0,
  // Archives drawer
  activeDossiers: [],
  deletedDossiers: [],
  drawerTab: 'active',
  confirmPurgeTid: '',
  confirmPurgeAll: false,
  purgingTrash: false,
  // Operation timeline
  events: [],
};

function logEvent(message) {
  const now = new Date();
  const ts = `${String(now.getHours()).padStart(2, '0')}:${String(now.getMinutes()).padStart(2, '0')}:${String(now.getSeconds()).padStart(2, '0')}`;
  state.events.unshift({ ts, message });
  if (state.events.length > 40) state.events.pop();
  renderEventRail();
}

function showToast(text) {
  const stack = $('toastStack');
  if (!stack) return;
  const item = document.createElement('div');
  item.className = 'wb-toast';
  item.textContent = text;
  stack.appendChild(item);
  setTimeout(() => item.remove(), 3400);
}

function renderEventRail() {
  const cnt = $('railCount');
  const list = $('railList');
  if (cnt) cnt.textContent = String(state.events.length);
  if (!list) return;
  list.innerHTML = state.events
    .map((ev) => `<div class="rail-ev"><span>${escapeHtml(ev.message)}</span><em class="mono">${ev.ts}</em></div>`)
    .join('');
}

function updateBackendBadge(online, note = '') {
  state.backendOnline = online;
  const pill = $('backendStatusPill');
  if (!pill) return;
  pill.classList.toggle('is-online', online);
  pill.classList.toggle('is-offline', !online);
  pill.textContent = online
    ? `● 尽调 就绪`
    : `○ 尽调 未连接`;
  pill.title = online
    ? `已直连 尽调后端 · 模型：${note || state.backendInfo.model || 'Dify 工作流'}`
    : `后端连接异常：${note || '点击重试'}`;
}

function hasReviewableData(task) {
  if (!task || ['queued', 'processing'].includes(task.status)) return false;
  if (['review', 'generated'].includes(task.status)) return true;
  if ((task.reports || []).length > 0) return true;
  return (task.files || []).some(
    (f) => ['extracted', 'needs_review'].includes(f.status) && !isFileFailed(f),
  );
}

function canOpenStage(targetStage) {
  if (targetStage <= 1) return true;
  if (targetStage === 2) {
    return Boolean(state.taskId || (state.company.trim().length >= 2 && Number(state.amountWan) > 0));
  }
  if (targetStage === 3) {
    return hasReviewableData(state.task);
  }
  if (targetStage === 4) {
    return Boolean(state.task && (state.task.status === 'generated' || (state.task.reports || []).length > 0));
  }
  return false;
}

function syncStepNavigationUI() {
  syncActiveDossierContext();
  const s3Unlocked = canOpenStage(3);
  const s4Unlocked = canOpenStage(4);

  document.querySelectorAll('[data-step]').forEach((btn) => {
    const st = Number(btn.dataset.step);
    btn.classList.toggle('active', st === state.stage);
    if (st === 3) btn.classList.toggle('locked', !s3Unlocked);
    if (st === 4) btn.classList.toggle('locked', !s4Unlocked);
  });

  document.querySelectorAll('.ds-nav-item[data-nav="hero"]').forEach((btn) => {
    btn.classList.toggle('active', window.scrollY < 260);
  });

  document.querySelectorAll('.wb-panel').forEach((panel) => {
    const pStage = Number(panel.dataset.stage);
    panel.classList.toggle('active', pStage === state.stage);
  });

  const prog = computeStageProgress(state.task);
  const effectivePct = state.task
    ? prog.percent
    : state.stage >= 2 || state.company.trim().length >= 2
      ? 5
      : 0;
  const kicker = $('globalProgressKicker');
  if (kicker) {
    const label = state.task
      ? `${effectivePct}% · ${prog.capReason}`
      : effectivePct === 5
        ? '5% · 客户立档要素已录入，待上传材料'
        : '0% · 等待建立客户档案或打开历史档案';
    kicker.textContent = `STAGE PROGRESS · ${label}`;
  }

  window.wakeSpotlights?.();
}

function syncActiveDossierContext() {
  const bar = $('activeDossierContext');
  if (!bar) return;
  const company = state.company.trim();
  bar.classList.toggle('hidden', state.stage === 1 || !company);
  const name = $('contextCompany');
  if (name) { name.textContent = company; name.title = company; }
  if ($('contextAmount')) $('contextAmount').textContent = Number(state.amountWan) > 0 ? `${state.amountWan} 万元` : '—';
  if ($('contextLoanType')) $('contextLoanType').textContent = state.loanType || '待选择';
  if ($('contextTemplate')) $('contextTemplate').textContent = matchTemplateTier(state.amountWan, state.loanType).badge;
  if ($('contextTaskId')) $('contextTaskId').textContent = state.taskId ? `#${state.taskId.slice(0, 8)}` : '待上传建档';
}

function scrollToWorkbenchSection({ focusCompany = false } = {}) {
  const section = $('workbenchSection');
  if (!section) return;
  const startY = window.scrollY;
  const navH = Math.max(56, ($('fixedNav')?.offsetHeight || 72) - 6);
  const targetTop = Math.max(0, Math.round(section.getBoundingClientRect().top + window.scrollY - navH));
  const root = document.scrollingElement || document.documentElement;
  try {
    root.scrollTo({ top: targetTop, behavior: 'smooth' });
  } catch {
    window.scrollTo(0, targetTop);
  }
  // Fallback if OS reduced-motion or browser ignores smooth scroll
  window.setTimeout(() => {
    if (targetTop > 120 && Math.abs(window.scrollY - startY) < 12) {
      window.scrollTo(0, targetTop);
    }
  }, 140);
  if (focusCompany) {
    window.setTimeout(() => {
      $('companyInput')?.focus({ preventScroll: true });
    }, 420);
  }
}

function startCreatingCustomerDossier() {
  if (state.taskId) {
    resetToNewDossier(false);
  } else {
    state.stage = 1;
    syncStepNavigationUI();
  }
  scrollToWorkbenchSection({ focusCompany: true });
}

function goToStage(targetStage, scrollToWorkbench = true) {
  if (!canOpenStage(targetStage)) {
    if (targetStage === 2) showToast('请先在 01 步填写客户名称与有效申请金额');
    else if (targetStage === 3) showToast('请先上传材料并等待服务端完成识别（达 75%）');
    else if (targetStage === 4) showToast('请先在 03 步确认并生成正式 Word 报告');
    return;
  }
  if (targetStage !== 2) { stopElapsedTimer(); closeFileReview(); }
  state.stage = targetStage;
  syncStepNavigationUI();
  if (scrollToWorkbench) {
    scrollToWorkbenchSection({ focusCompany: false });
  }
  if (targetStage === 2) renderStep2();
  if (targetStage === 3) void ensureStep3Loaded();
  if (targetStage === 4) renderStep4();
}

/* ==================== STEP 01: BASIC INFO & RECENT DOSSIERS ==================== */
function syncStep1Preview() {
  syncActiveDossierContext();
  const company = state.company.trim();
  const amt = state.amountWan;
  const loan = state.loanType;
  const tier = matchTemplateTier(amt, loan);

  const nameEl = $('previewCompanyName');
  if (nameEl) {
    nameEl.textContent = company || '待填写企业全称';
    nameEl.classList.toggle('is-placeholder', !company);
  }
  const amtEl = $('previewAmount');
  if (amtEl) amtEl.textContent = Number(amt) > 0 ? `${amt} 万元` : '— 万元';
  const loanEl = $('previewLoanType');
  if (loanEl) loanEl.textContent = loan || '待选择';
  const tierEl = $('previewTemplateTier');
  if (tierEl) tierEl.textContent = tier.title;

  const badgeEl = $('dossierSealBadge');
  if (badgeEl) {
    const ready = company.length >= 2 && Number(amt) > 0 && Number(amt) <= 1000 && tier.supported;
    badgeEl.textContent = ready ? tier.badge : tier.badge || '待填写立档';
    badgeEl.classList.toggle('ready', ready);
  }

  document.querySelectorAll('.wb-loan-card').forEach((card) => {
    const active = card.dataset.loan === loan;
    card.classList.toggle('active', active);
    if (active && $('loanRequirementHint')) {
      $('loanRequirementHint').textContent = card.dataset.hint || '';
    }
  });

  document.querySelectorAll('.wb-preset').forEach((btn) => {
    btn.classList.toggle('active', String(btn.dataset.amt) === String(amt));
  });

  const alertEl = $('step1Alert');
  if (alertEl) {
    if (!tier.supported) {
      alertEl.textContent = '当前后端三档报告为流动资金贷款模板，「固定资产贷款」暂不支持生成报告，请切换为前两项品种。';
      alertEl.classList.remove('hidden');
    } else {
      alertEl.classList.add('hidden');
    }
  }
  syncStepNavigationUI();
}

function statusBadgeText(status, reportsCount = 0) {
  if (status === 'generated' || reportsCount > 0) return `已出报告 · 100%`;
  if (status === 'review') return `待审稿 · 75%`;
  if (['queued', 'processing', 'uploading'].includes(status)) return `识别处理中…`;
  if (status === 'interrupted') return `已中断 · 可续传`;
  if (status === 'failed') return `识别异常`;
  return status || '已建档';
}

async function refreshAllTaskLists() {
  try {
    const [active, deleted] = await Promise.all([fetchTaskList(false), fetchTaskList(true)]);
    state.activeDossiers = Array.isArray(active) ? active : [];
    state.deletedDossiers = Array.isArray(deleted) ? deleted : [];
    const cntEl = $('dossierCount');
    if (cntEl) cntEl.textContent = String(state.activeDossiers.length);
    renderInlineHistory();
    renderDrawerList();
  } catch (err) {
    updateBackendBadge(false, businessError(err));
  }
}

function renderInlineHistory() {
  const box = $('inlineHistoryList');
  if (!box) return;
  if (!state.activeDossiers.length) {
    box.innerHTML = `<div class="wb-empty-hint">当前暂无历史尽调档案，可在左侧新建客户档案并上传材料。</div>`;
    return;
  }
  box.innerHTML = state.activeDossiers
    .slice(0, 4)
    .map((d) => {
      const filesTxt = typeof d.files_count === 'number' ? `${d.files_count} 份材料` : '历史档案';
      const amtTxt = d.amount_wan ? `${d.amount_wan} 万元` : '';
      const sub = [amtTxt, d.loan_type, filesTxt, formatRelativeTime(d.completed_at || d.created_at)]
        .filter(Boolean)
        .join(' · ');
      return `
        <button type="button" class="wb-hist-row" data-open-tid="${escapeHtml(d.id)}">
          <div>
            <strong>${escapeHtml(d.company || '未命名客户')}</strong>
            <small>${escapeHtml(sub)}</small>
          </div>
          <span class="wb-hist-tag mono">${escapeHtml(statusBadgeText(d.status, d.reports_count))}</span>
        </button>
      `;
    })
    .join('');

  box.querySelectorAll('[data-open-tid]').forEach((btn) => {
    btn.addEventListener('click', () => void openExistingDossier(btn.dataset.openTid));
  });
}

function renderDrawerTrashBar() {
  const bar = $('drawerTrashBar');
  if (!bar) return;
  const deletedCount = state.deletedDossiers.length;
  const show = state.drawerTab === 'deleted' && deletedCount > 0;
  bar.classList.toggle('hidden', !show);
  bar.classList.toggle('is-confirming', show && state.confirmPurgeAll);
  if (!show) {
    bar.innerHTML = '';
    return;
  }

  if (state.confirmPurgeAll) {
    bar.innerHTML = `
      <span class="wb-trash-summary">将永久清理回收站全部已删除档案及原件材料，清理后不可恢复。</span>
      <div class="wb-trash-actions">
        <button type="button" class="wb-mini-act neutral" id="btnCancelPurgeAll" ${state.purgingTrash ? 'disabled' : ''}>取消</button>
        <button type="button" class="wb-mini-act danger-solid" id="btnConfirmPurgeAll" ${state.purgingTrash ? 'disabled' : ''}>${state.purgingTrash ? '清理中…' : '确认全部清空'}</button>
      </div>
    `;
    $('btnCancelPurgeAll')?.addEventListener('click', (e) => {
      e.stopPropagation();
      state.confirmPurgeAll = false;
      renderDrawerTrashBar();
    });
    $('btnConfirmPurgeAll')?.addEventListener('click', async (e) => {
      e.stopPropagation();
      if (state.purgingTrash) return;
      state.purgingTrash = true;
      renderDrawerTrashBar();
      try {
        const res = await purgeDeletedTasks();
        state.confirmPurgeAll = false;
        state.confirmPurgeTid = '';
        const count = Number(res?.count || 0);
        const freed = formatBytes(Number(res?.freed_bytes || 0));
        const skipped = Array.isArray(res?.skipped) ? res.skipped.length : 0;
        const msg = skipped
          ? `已彻底清理 ${count} 份旧档案（释放 ${freed}），另有 ${skipped} 份跳过`
          : `已彻底清理 ${count} 份旧档案，释放 ${freed} 空间`;
        showToast(msg);
        logEvent(msg);
        await refreshAllTaskLists();
      } catch (err) {
        showToast(businessError(err));
      } finally {
        state.purgingTrash = false;
        renderDrawerTrashBar();
      }
    });
    return;
  }

  const countLabel = deletedCount >= 30 ? `回收站已有 ${deletedCount}+ 份已删除档案` : `回收站共 ${deletedCount} 份已删除档案`;
  bar.innerHTML = `
    <span class="wb-trash-summary">${escapeHtml(countLabel)}</span>
    <button type="button" class="wb-mini-act danger-solid" id="btnPurgeAllDeleted" ${state.purgingTrash ? 'disabled' : ''}>一键彻底清空</button>
  `;
  $('btnPurgeAllDeleted')?.addEventListener('click', (e) => {
    e.stopPropagation();
    state.confirmPurgeTid = '';
    state.confirmPurgeAll = true;
    renderDrawerList();
  });
}

function renderDrawerList() {
  const listEl = $('drawerList');
  if (!listEl) return;
  const items = state.drawerTab === 'deleted' ? state.deletedDossiers : state.activeDossiers;
  if (state.confirmPurgeTid && !state.deletedDossiers.some((d) => d.id === state.confirmPurgeTid)) {
    state.confirmPurgeTid = '';
  }
  if (!state.deletedDossiers.length) {
    state.confirmPurgeAll = false;
  }
  renderDrawerTrashBar();
  if (!items.length) {
    listEl.innerHTML = `<div class="wb-empty-hint">${state.drawerTab === 'deleted' ? '回收站暂无已删除档案' : '暂无最近尽调档案'}</div>`;
    return;
  }
  listEl.innerHTML = items
    .map((d) => {
      const amtTxt = d.amount_wan ? `${d.amount_wan} 万元` : '';
      const metaLeft = [amtTxt, d.loan_type || '流动资金贷款', `${d.files_count ?? 0} 份材料`]
        .filter(Boolean)
        .join(' · ');
      const companyName = d.company || '未命名客户';
      const isDeletedTab = state.drawerTab === 'deleted';
      const isConfirmingPurge = isDeletedTab && state.confirmPurgeTid === d.id;
      const metaBlock = isDeletedTab
        ? `
          <div class="wb-ditem-meta">
            <span>${escapeHtml(metaLeft)}</span>
          </div>
          <div class="wb-ditem-actions">
            ${
              isConfirmingPurge
                ? `
                  <button type="button" class="wb-mini-act neutral" data-cancel-purge="1" ${state.purgingTrash ? 'disabled' : ''}>取消</button>
                  <button type="button" class="wb-mini-act danger-solid" data-confirm-purge-tid="${escapeHtml(d.id)}" data-purge-name="${escapeHtml(companyName)}" ${state.purgingTrash ? 'disabled' : ''}>确认彻底删除</button>
                `
                : `
                  <button type="button" class="wb-mini-act restore" data-restore-tid="${escapeHtml(d.id)}" ${state.purgingTrash ? 'disabled' : ''}>恢复档案</button>
                  <button type="button" class="wb-mini-act danger" data-arm-purge-tid="${escapeHtml(d.id)}" ${state.purgingTrash ? 'disabled' : ''}>彻底删除</button>
                `
            }
          </div>
        `
        : `
          <div class="wb-ditem-meta">
            <span>${escapeHtml(metaLeft)}</span>
            <button type="button" class="wb-mini-act danger" data-del-tid="${escapeHtml(d.id)}">移入回收站</button>
          </div>
        `;
      return `
        <div class="wb-ditem" data-card-tid="${escapeHtml(d.id)}">
          <div class="wb-ditem-top mono">
            <span>#${escapeHtml(String(d.id).slice(0, 8))} · ${escapeHtml(formatRelativeTime(d.completed_at || d.created_at))}</span>
            <span>${escapeHtml(statusBadgeText(d.status, d.reports_count))}</span>
          </div>
          <div class="wb-ditem-name">${escapeHtml(companyName)}</div>
          ${metaBlock}
        </div>
      `;
    })
    .join('');

  listEl.querySelectorAll('[data-card-tid]').forEach((card) => {
    card.addEventListener('click', (e) => {
      if (e.target.closest('button')) return;
      if (state.drawerTab === 'deleted') {
        showToast('请先点击「恢复档案」后再打开审阅');
        return;
      }
      toggleDrawer(false);
      void openExistingDossier(card.dataset.cardTid);
    });
  });

  listEl.querySelectorAll('[data-del-tid]').forEach((btn) => {
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      const tid = btn.dataset.delTid;
      try {
        await deleteTask(tid);
        if (state.taskId === tid) resetToNewDossier(false);
        showToast('档案已移入回收站（可在「已删除档案」随时恢复或彻底删除）');
        await refreshAllTaskLists();
      } catch (err) {
        showToast(businessError(err));
      }
    });
  });

  listEl.querySelectorAll('[data-restore-tid]').forEach((btn) => {
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      const tid = btn.dataset.restoreTid;
      try {
        await restoreTask(tid);
        state.confirmPurgeTid = '';
        showToast('档案已恢复至最近档案列表');
        await refreshAllTaskLists();
      } catch (err) {
        showToast(businessError(err));
      }
    });
  });

  listEl.querySelectorAll('[data-arm-purge-tid]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      state.confirmPurgeAll = false;
      state.confirmPurgeTid = btn.dataset.armPurgeTid || '';
      renderDrawerList();
    });
  });

  listEl.querySelectorAll('[data-cancel-purge]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      state.confirmPurgeTid = '';
      renderDrawerList();
    });
  });

  listEl.querySelectorAll('[data-confirm-purge-tid]').forEach((btn) => {
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      if (state.purgingTrash) return;
      const tid = btn.dataset.confirmPurgeTid;
      const company = btn.dataset.purgeName || '未命名客户';
      state.purgingTrash = true;
      btn.disabled = true;
      btn.textContent = '清理中…';
      try {
        const res = await purgeTask(tid);
        state.confirmPurgeTid = '';
        const freed = formatBytes(Number(res?.freed_bytes || 0));
        const msg = `已彻底删除「${company}」，释放 ${freed} 空间`;
        showToast(msg);
        logEvent(msg);
        await refreshAllTaskLists();
      } catch (err) {
        showToast(businessError(err));
      } finally {
        state.purgingTrash = false;
        renderDrawerList();
      }
    });
  });
}

export async function openExistingDossier(tid) {
  if (!tid) return;
  closeFileReview();
  stopPolling();
  state.filterMode = 'all'; state.searchQuery = '';
  if ($('fieldSearchInput')) $('fieldSearchInput').value = '';
  document.querySelectorAll('.wb-fpill').forEach((p) => p.classList.toggle('active', p.dataset.filter === 'all'));
  showToast('正在从 尽调 后端加载真实尽调档案…');
  try {
    const task = await fetchTaskWorkbench(tid);
    state.taskId = task.id;
    state.task = task;
    state.company = task.company || '';
    state.amountWan = String(task.amount_wan || '100');
    state.loanType = task.loan_type || '普惠小微流动资金贷款';
    state.pendingUploads = [];
    state.edits = {};
    state.activeField = '';
    state.templateLayout = null;
    state.fileEvidenceCache.clear();

    if ($('companyInput')) $('companyInput').value = state.company;
    if ($('amountInput')) $('amountInput').value = state.amountWan;
    syncStep1Preview();

    const firstExtracted = (task.files || []).find((f) => ['extracted', 'needs_review'].includes(f.status));
    state.selectedFileId = firstExtracted?.id || task.files?.[0]?.id || '';

    logEvent(`打开真实档案「${task.company}」（${task.files?.length || 0} 份材料，状态：${statusBadgeText(task.status, task.reports?.length)}）`);

    if (['queued', 'processing'].includes(task.status)) {
      goToStage(2);
      startPolling(task.id);
    } else if (task.status === 'generated') {
      goToStage(3);
    } else if (task.status === 'review') {
      goToStage(3);
    } else {
      goToStage(2);
    }
  } catch (err) {
    showToast(businessError(err, '打开档案失败'));
  }
}

/* ==================== STEP 02: UPLOAD, POLLING & SPOTLIGHT LENS ==================== */
function addPendingFiles(fileList, explicitTypes = []) {
  const incoming = Array.from(fileList || []);
  if (!incoming.length) return;
  const maxFiles = state.backendInfo.maxTaskFiles || 200;
  const existingCount = (state.task?.files?.length || 0) + state.pendingUploads.length;
  if (existingCount + incoming.length > maxFiles) {
    showToast(`材料总数不能超过上限 ${maxFiles} 份`);
    return;
  }
  incoming.forEach((f, idx) => {
    if (!f.size) return;
    state.pendingUploads.push({
      uid: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
      file: f,
      typeId: explicitTypes[idx] || 'auto',
    });
  });
  logEvent(`已加入 ${incoming.length} 份待上传材料`);
  renderStep2();
}

let elapsedTimer = 0;
function stopElapsedTimer() {
  if (elapsedTimer) clearInterval(elapsedTimer);
  elapsedTimer = 0;
}
function updateElapsed() {
  const el = $('etaStatusText');
  if (!el) return;
  const task = state.task;
  if (!task) return;
  const running = state.uploading || ['queued', 'processing', 'uploading'].includes(task.status);
  const start = Date.parse(task.batch_started_at || task.started_at || task.created_at || '');
  const stored = task.batch_actual_seconds ?? task.actual_seconds;
  const end = Date.parse(task.batch_completed_at || task.completed_at || '');
  const seconds = running ? (Number.isFinite(start) ? Math.max(0, (Date.now()-start)/1000) : null)
    : (stored ?? (Number.isFinite(start) && Number.isFinite(end) ? Math.max(0, (end-start)/1000) : null));
  if (seconds == null) { el.textContent = computeStageProgress(task).etaText; return; }
  const total = Math.floor(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const label = `${hours ? `${hours}小时` : ''}${minutes}分${String(secs).padStart(2, '0')}秒`;
  if (!running) {
    const isPartialBatch = Boolean(
      task.batch_actual_seconds != null &&
      Array.isArray(task.batch_file_ids) &&
      task.batch_file_ids.length > 0 &&
      task.batch_file_ids.length < (task.files?.length || 0),
    );
    const prefix = isPartialBatch ? `本批耗时 ${label}` : `总耗时 ${label}`;
    const baseEta = computeStageProgress(task).etaText.replace(/（耗时[^）]*）/g, '');
    el.textContent = `${prefix} · ${baseEta}`;
    return;
  }
  const files = task.batch_file_ids?.length ? (task.files || []).filter(f => task.batch_file_ids.includes(f.id)) : (task.files || []);
  const pending = files.filter(f => !TERMINAL_FILE_STATES.has(f.status));
  if (state.uploading) el.textContent = `已执行 ${label} · 正在上传材料…`;
  else if (!pending.length) el.textContent = `已执行 ${label} · 正在汇总报告字段…`;
  else {
    const { remaining, total: totalEstimate } = estimateBatchTiming(task);
    el.textContent = `已执行 ${label} · 剩余 ${pending.length}/${files.length} 份 · 预计剩余约 ${formatDuration(remaining, {isEstimate: true})} · 预计总耗时约 ${formatDuration(totalEstimate, {isEstimate: true})}`;
  }
}
function renderStep2() {
  const prog = computeStageProgress(state.task);
  const isRunning = Boolean(state.task && ['queued', 'processing'].includes(state.task.status));
  const isReviewReady = hasReviewableData(state.task);

  window.setDocSpotlightScan?.(isRunning);

  if ($('pipelinePct')) $('pipelinePct').textContent = `${state.task ? prog.percent : 5}%`;
  if ($('pipelineBarFill')) $('pipelineBarFill').style.width = `${state.task ? prog.percent : 5}%`;
  if ($('capReasonLabel')) $('capReasonLabel').textContent = state.task ? prog.capReason : '当前阶段：客户与申请信息已建档（上限 75% 待审稿确认）';
  if ($('etaStatusText')) $('etaStatusText').textContent = state.uploading ? '正在上传材料…' : prog.etaText;
  updateElapsed();
  if (state.stage === 2 && (state.uploading || isRunning)) { if (!elapsedTimer) elapsedTimer = setInterval(updateElapsed, 1000); }
  else stopElapsedTimer();

  const stageWrap = $('sevenStageList');
  if (stageWrap && prog.stages) {
    prog.stages.forEach((st) => {
      const row = stageWrap.querySelector(`[data-scode="${st.code}"]`);
      if (!row) return;
      row.classList.remove('done', 'running');
      if (!state.task && st.code === 'BASIC_INFO') row.classList.add('done');
      else if (st.state === 'done') row.classList.add('done');
      else if (st.state === 'running') row.classList.add('running');
    });
  }

  const submitBtn = $('btnSubmitMaterials');
  if (submitBtn) {
    submitBtn.disabled = state.uploading || isRunning || state.pendingUploads.length === 0;
    submitBtn.textContent = state.uploading
      ? '上传中…'
      : state.taskId
        ? `追加上传 (${state.pendingUploads.length})`
        : `上传并开始处理 (${state.pendingUploads.length})`;
  }

  const goStep3Btn = $('btnGoStep3');
  if (goStep3Btn) {
    goStep3Btn.disabled = !isReviewReady || isRunning;
    goStep3Btn.textContent = isReviewReady
      ? '进入 03 报告审稿 →'
      : isRunning
        ? '服务端并行解析中…'
        : '等待资料识别完成';
  }

  renderStep2FileQueue();
  renderFileReview();
  void renderSpotlightForSelectedFile();
  syncStepNavigationUI();
}

const ACTIVE_RUNNING_STATES = new Set(['parsing', 'classifying', 'extracting']);
const QUEUED_STATES = new Set(['queued', 'retry_queued']);

function sortServerFilesForDynamicQueue(serverFiles) {
  const indexed = (serverFiles || []).map((file, origIdx) => ({ file, origIdx }));
  const bucketOf = (f) => {
    if (f.excluded) return 5;
    if (ACTIVE_RUNNING_STATES.has(f.status)) return 0; // 第一排：正在解析/分类/抽取中
    if (QUEUED_STATES.has(f.status)) return 1;         // 第二梯队：排队等待（动态上移）
    if (isFileFailed(f)) return 2;                     // 红色硬失败置顶
    if (isFileDoubtful(f)) return 3;                   // 黄色待核（部分识别/默认纳入/归属待核/主体不一致）
    return 4;                                          // 最下面：完全正常已识别沉底
  };

  indexed.sort((a, b) => {
    const ba = bucketOf(a.file);
    const bb = bucketOf(b.file);
    if (ba !== bb) return ba - bb;

    // Bucket 0 (Active running): keep earliest-started running item steadily in Row 1
    if (ba === 0) {
      const ta = Date.parse(a.file.started_at || '') || 0;
      const tb = Date.parse(b.file.started_at || '') || 0;
      if (ta !== tb && ta > 0 && tb > 0) return ta - tb;
      return a.origIdx - b.origIdx;
    }

    // Bucket 1 (Queued): retry_queued ahead of normal queued, then upload order
    if (ba === 1) {
      const ra = a.file.status === 'retry_queued' ? 0 : 1;
      const rb = b.file.status === 'retry_queued' ? 0 : 1;
      if (ra !== rb) return ra - rb;
      return a.origIdx - b.origIdx;
    }

    // Bucket 2 (Abnormal): hard failures ahead of partial extractions, then upload order
    if (ba === 2) {
      const fa = isFileFailed(a.file) ? 0 : 1;
      const fb = isFileFailed(b.file) ? 0 : 1;
      if (fa !== fb) return fa - fb;
      return a.origIdx - b.origIdx;
    }

    // Bucket 3 (Amber doubtful): assumed_borrower / partial ahead of unverified, then upload order
    if (ba === 3) {
      const rank = (f) => (f.subject_check?.status === 'assumed_borrower' ? 0 : isFilePartial(f) ? 1 : f.subject_check?.status === 'mismatch' ? 2 : 3);
      const ra = rank(a.file);
      const rb = rank(b.file);
      if (ra !== rb) return ra - rb;
      return a.origIdx - b.origIdx;
    }

    // Bucket 4 (Completed / Recognized): sink to bottom; most recently finished first inside bottom group
    if (ba === 4) {
      const ca = Date.parse(a.file.completed_at || '') || 0;
      const cb = Date.parse(b.file.completed_at || '') || 0;
      if (ca !== cb) return cb - ca;
      return a.origIdx - b.origIdx;
    }

    return a.origIdx - b.origIdx;
  });

  return indexed.map((x) => x.file);
}

function renderStep2FileQueue() {
  const listEl = $('step2FileList');
  const titleEl = $('queueTitleText');
  if (!listEl) return;

  const prevScrollTop = listEl.scrollTop;
  const serverFiles = state.task?.files || [];
  const totalCount = serverFiles.length + state.pendingUploads.length;

  let activeRunningCnt = 0;
  let queuedCnt = 0;
  let doneCnt = 0;
  let amberCnt = 0;
  let failedCnt = 0;
  let excludedCnt = 0;
  for (const f of serverFiles) {
    if (f.excluded) excludedCnt++;
    else if (ACTIVE_RUNNING_STATES.has(f.status)) activeRunningCnt++;
    else if (QUEUED_STATES.has(f.status)) queuedCnt++;
    else if (isFileFailed(f)) failedCnt++;
    else if (isFileDoubtful(f)) amberCnt++;
    else doneCnt++;
  }

  if (titleEl) {
    if (!state.task) {
      titleEl.textContent = `待提交材料清单（${state.pendingUploads.length} 份）`;
    } else {
      const activity = [];
      if (doneCnt) activity.push(`已识别 ${doneCnt}`);
      if (activeRunningCnt) activity.push(`正在解析 ${activeRunningCnt}`);
      if (queuedCnt) activity.push(`排队 ${queuedCnt}`);
      if (excludedCnt) activity.push(`已舍弃 ${excludedCnt}`);
      if (state.pendingUploads.length) activity.push(`待追加 ${state.pendingUploads.length}`);
      titleEl.textContent = `档案材料队列 · 共 ${serverFiles.length} 份${activity.length ? `（${activity.join(' · ')}）` : ''}`;
    }
  }

  for (const [id, count, label] of [['queueAmberBtn', amberCnt, '待核'], ['queueFailedBtn', failedCnt, '异常']]) {
    const btn = $(id);
    if (btn) { btn.classList.toggle('hidden', count === 0); btn.textContent = `${label} ${count} ▸`; btn.title = '点击弹窗集中核查'; }
  }

  if (totalCount === 0) {
    listEl.innerHTML = `<div class="wb-empty-hint">尚未添加材料。请拖入或点击上方区域上传客户 PDF、Word、Excel 或图片等尽调原件。</div>`;
    return;
  }

  const rowsHtml = [];

  // 1. Pending local files not yet submitted
  for (const item of state.pendingUploads) {
    rowsHtml.push(`
      <div class="wb-file-row">
        <div class="wb-file-info">
          <strong>${escapeHtml(item.file.name)}</strong>
          <small>待上传本地文件 · ${formatBytes(item.file.size)} · ${item.typeId === 'auto' ? '自动识别类型' : escapeHtml(item.typeId)}</small>
        </div>
        <div class="wb-file-right">
          <span class="wb-fst pending">待提交</span>
          <button type="button" class="wb-rm-btn" data-rm-uid="${escapeHtml(item.uid)}" title="移除">✕</button>
        </div>
      </div>
    `);
  }

  // 2. Dynamically sorted server files: [Row 1: 正在解析] -> [排队等待 #1..#N] -> [异常] -> [最底部: 已识别]
  const orderedServerFiles = sortServerFilesForDynamicQueue(serverFiles);
  let queuePosition = 0;

  for (const f of orderedServerFiles) {
    const meta = fileStatusMeta(f);
    const isRunningNow = ACTIVE_RUNNING_STATES.has(f.status);
    const isQueuedNow = QUEUED_STATES.has(f.status);
    const isFailedNow = isFileFailed(f);
    const isPartialNow = isFilePartial(f);
    const isAbnormalNow = isFailedNow || isPartialNow;
    const isDoneNow = !isRunningNow && !isQueuedNow && !isAbnormalNow;

    if (isQueuedNow) queuePosition++;

    const selected = f.id === state.selectedFileId;
    const rawReqType = f.requested_type && f.requested_type !== 'auto' ? f.requested_type : '';
    const typeName =
      f.extraction?.name ||
      f.extraction_summary?.name ||
      rawReqType ||
      (isRunningNow ? '正在自动识别类型' : isQueuedNow ? '待自动分类' : '自动分类');

    const fieldCnt = f.extraction?.field_count ?? f.extraction_summary?.field_count ?? f.extraction?.fields?.length;
    const dur = f.actual_seconds != null ? ` · 耗时 ${formatDuration(f.actual_seconds)}` : '';
    const cntTxt = typeof fieldCnt === 'number' && fieldCnt > 0 ? ` · 抽出 ${fieldCnt} 项` : '';
    const failReason = isAbnormalNow || isUnreadableOriginal(f) ? describeFileFailure(f) : '';

    const canRetry = isAbnormalNow && (f.retry_count || 0) < 3;
    const canCancel = isRunningNow || isQueuedNow;

    const statusBadgeText = isRunningNow
      ? `● ${meta.label}`
      : isQueuedNow
        ? `排队等待 #${queuePosition}`
        : isDoneNow && meta.cls === 'done'
          ? `✓ ${meta.label}`
          : meta.label;

    const isDoubtfulNow = isFileDoubtful(f);
    const showInclusionBtn = !['queued', 'processing', 'uploading'].includes(state.task?.status) && !canCancel && (Boolean(f.excluded) || isDoubtfulNow);

    const rowStateCls = [
      selected ? 'selected' : '',
      isRunningNow ? 'is-active-running' : '',
      meta.cls === 'amber' ? 'is-amber-row' : '',
      isDoneNow && !isDoubtfulNow ? 'is-done-row' : '',
      f.excluded ? 'is-excluded' : '',
    ]
      .filter(Boolean)
      .join(' ');

    rowsHtml.push(`
      <div class="wb-file-row ${rowStateCls}" data-sel-fid="${escapeHtml(f.id)}">
        <div class="wb-file-info">
          <strong>${escapeHtml(f.display_name || displayFileName(f.name))}</strong>
          <small>${escapeHtml(typeName)} · ${formatBytes(f.size_bytes || 0)}${cntTxt}${dur}</small>
          ${failReason ? `<span class="wb-file-err">⚠ ${escapeHtml(failReason)}</span>` : ''}
        </div>
        <div class="wb-file-right">
          <span class="wb-fst ${meta.cls}">${escapeHtml(statusBadgeText)}</span>
          ${showInclusionBtn ? `<button type="button" class="wb-mini-act ${f.excluded ? 'restore' : meta.cls === 'amber' ? 'assumed-action' : ''}" data-inclusion-fid="${escapeHtml(f.id)}">${f.excluded ? '恢复纳入' : '舍弃'}</button>` : ''}
          ${canRetry && !f.excluded ? `<button type="button" class="wb-mini-act" data-retry-fid="${escapeHtml(f.id)}">重试</button>` : ''}
          ${canCancel ? `<button type="button" class="wb-mini-act danger" data-cancel-fid="${escapeHtml(f.id)}">中断</button>` : ''}
        </div>
      </div>
    `);
  }

  listEl.innerHTML = rowsHtml.join('');
  // Keep Row 1 (active parsing) pinned in view unless user manually scrolled down the queue
  if (prevScrollTop > 24) {
    listEl.scrollTop = prevScrollTop;
  } else {
    listEl.scrollTop = 0;
  }

  listEl.querySelectorAll('[data-rm-uid]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      state.pendingUploads = state.pendingUploads.filter((x) => x.uid !== btn.dataset.rmUid);
      renderStep2();
    });
  });

  listEl.querySelectorAll('[data-sel-fid]').forEach((row) => {
    row.addEventListener('click', (e) => {
      if (e.target.closest('button')) return;
      state.selectedFileId = row.dataset.selFid;
      renderStep2FileQueue();
      void renderSpotlightForSelectedFile();
    });
  });

  listEl.querySelectorAll('[data-inclusion-fid]').forEach(btn => btn.addEventListener('click', e => { e.stopPropagation(); void changeFileInclusion(btn.dataset.inclusionFid, btn); }));

  listEl.querySelectorAll('[data-retry-fid]').forEach((btn) => {
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      try {
        await retryFile(state.taskId, btn.dataset.retryFid);
        showToast('已重新提交该文件进行解析识别');
        startPolling(state.taskId);
      } catch (err) {
        showToast(businessError(err));
      }
    });
  });

  listEl.querySelectorAll('[data-cancel-fid]').forEach((btn) => {
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      try {
        await cancelFile(state.taskId, btn.dataset.cancelFid);
        showToast('已中断该文件处理');
        await pollOnce(state.taskId);
      } catch (err) {
        showToast(businessError(err));
      }
    });
  });
}

async function changeFileInclusion(fid, button) {
  const file = state.task?.files?.find(f => f.id === fid);
  if (!file || !state.taskId) return;
  const tid = state.taskId, excluded = !file.excluded;
  button.disabled = true;
  try {
    const result = await setFileInclusion(tid, fid, excluded);
    if (tid !== state.taskId) return;
    file.excluded = result.excluded;
    file.subject_check = result.subject_check;
    for (const key of ['fields','credit_assessment','diligence','mapping_receipt','generation_blockers','review_revision','status','warnings']) state.task[key] = result[key];
    state.activePreview = null;
    state.fieldSources = [];
    renderStep2();
    showToast(excluded ? `已舍弃「${file.display_name || displayFileName(file.name)}」，报告字段与财务指标已重算` : '已恢复纳入报告并重算');
  } catch (err) { showToast(businessError(err, '更新纳入状态失败')); }
  finally { button.disabled = false; }
}

const GENERIC_EMPTY_REASON = '没有识别到有原文证据的有效字段，请检查材料类型与解析文字';

function normalizeReviewMessage(value) {
  if (!value) return '';
  return interfaceText(businessError(value)).replace(/^[\s。；;．.]+|[\s。；;．.]+$/g, '').trim();
}

function uniqueReviewMessages(values) {
  const messages = [...new Set(values.map(normalizeReviewMessage).filter(Boolean))];
  return messages.length > 1 ? messages.filter(message => message !== GENERIC_EMPTY_REASON) : messages;
}

function isStructuralFailure(file) {
  const text = [file.error, describeFileFailure(file), ...(file.extraction?.warnings || file.extraction_summary?.warnings || [])].filter(Boolean).join(' ');
  return /mixed_material_requires_split|包含不同证件类型|出现多个身份证号码|空白(?:录入)?表单|空白模板/i.test(text);
}

// Counts match the queue: failures take precedence; partially recognized files are待核.
const fileReviewState = { open: false, tab: 'failed', taskId: '', discarded: new Map(), returnFocus: null };

function closeFileReview() {
  if (!fileReviewState.open) return;
  fileReviewState.open = false;
  $('fileReviewModal')?.classList.add('hidden');
  if (!qlState.open) document.body.style.overflow = '';
  fileReviewState.returnFocus?.focus();
}

function openFileReview(tab) {
  if (!state.taskId) return;
  fileReviewState.open = true;
  fileReviewState.tab = tab;
  fileReviewState.taskId = state.taskId;
  fileReviewState.discarded.clear();
  fileReviewState.returnFocus = document.activeElement;
  $('fileReviewModal')?.classList.remove('hidden');
  document.body.style.overflow = 'hidden';
  renderFileReview();
  $(tab === 'failed' ? 'fileReviewFailedTab' : 'fileReviewAmberTab')?.focus();
}

function renderFileReview() {
  if (!fileReviewState.open) return;
  if (state.taskId !== fileReviewState.taskId) { closeFileReview(); return; }
  const files = state.task?.files || [];
  const failed = files.filter(isFileFailed);
  const amber = files.filter(f => !isFileFailed(f) && isFileDoubtful(f));
  for (const [tab, count] of [['failed', failed.length], ['amber', amber.length]]) {
    const btn = $(tab === 'failed' ? 'fileReviewFailedTab' : 'fileReviewAmberTab');
    if (!btn) continue;
    btn.textContent = `${tab === 'failed' ? '异常失败' : '待核归属'} (${count})`;
    btn.setAttribute('aria-selected', String(fileReviewState.tab === tab));
    btn.tabIndex = fileReviewState.tab === tab ? 0 : -1;
  }
  const list = $('fileReviewList');
  if (!list) return;
  const previousScroll = list.scrollTop;
  list.setAttribute('aria-labelledby', fileReviewState.tab === 'failed' ? 'fileReviewFailedTab' : 'fileReviewAmberTab');
  const active = fileReviewState.tab === 'failed' ? failed : amber;
  // Keep files discarded during this visit available for an immediate undo.
  const discarded = files.filter(f => f.excluded && fileReviewState.discarded.get(f.id) === fileReviewState.tab);
  const busy = state.uploading || ['queued', 'processing', 'uploading'].includes(state.task?.status);
  const renderRow = (f) => {
    const meta = fileStatusMeta(f);
    const type = f.extraction?.name || f.extraction_summary?.name || (f.requested_type !== 'auto' && f.requested_type) || '待确认类型';
    const subjectReason = ['assumed_borrower', 'unverified', 'mismatch'].includes(f.subject_check?.status)
      && !/该类型不仅凭单一主体名称判定归属|文件未完成识别/.test(f.subject_check?.reason || '') ? f.subject_check.reason : '';
    const reasons = uniqueReviewMessages([isFileDoubtful(f) ? describeFileFailure(f) : '', subjectReason,
      ...(f.extraction?.warnings || f.extraction_summary?.warnings || [])]);
    const reason = reasons[0] || (f.excluded ? '已舍弃，不参与报告；可恢复纳入' : '请查看原件并核对材料归属');
    const details = reasons.slice(1);
    const canRetry = !f.excluded && isFileAbnormal(f) && !isStructuralFailure(f) && (f.retry_count || 0) < 3;
    return `<article class="wb-review-row">
      <div class="wb-review-row-main">
        <div class="wb-review-row-title"><strong>${escapeHtml(f.display_name || displayFileName(f.name))}</strong><span class="wb-fst ${meta.cls}">${escapeHtml(meta.label)}</span></div>
        <div class="wb-review-row-meta">${escapeHtml(type)} · ${escapeHtml(formatBytes(f.size_bytes || 0))}</div>
        <p class="wb-review-reason">${escapeHtml(reason)}</p>
        ${details.length ? `<details class="wb-review-details"><summary>展开详细说明（${details.length} 条）</summary><ul>${details.map(item => `<li>${escapeHtml(item)}</li>`).join('')}</ul></details>` : ''}
      </div>
      <div class="wb-review-actions">
        <button type="button" data-review-action="original" data-fid="${escapeHtml(f.id)}">查看原件</button>
        ${canRetry ? `<button type="button" data-review-action="retry" data-fid="${escapeHtml(f.id)}" ${busy ? 'disabled' : ''}>重试</button>` : ''}
        <button type="button" data-review-action="inclusion" data-fid="${escapeHtml(f.id)}" ${busy ? 'disabled' : ''}>${f.excluded ? '恢复纳入' : '舍弃'}</button>
      </div>
    </article>`;
  };
  list.innerHTML = (active.length ? active.map(renderRow).join('') : '<div class="wb-review-empty">当前分类已全部处理完毕</div>') +
    (discarded.length ? `<div class="wb-review-discarded-title">本次已舍弃，可恢复纳入</div>${discarded.map(renderRow).join('')}` : '');
  list.scrollTop = previousScroll;
}

async function handleFileReviewAction(event) {
  const button = event.target.closest('[data-review-action]');
  if (!button) return;
  const fid = button.dataset.fid;
  if (button.dataset.reviewAction === 'original') { await openQuickLookFromStep2(fid); return; }
  if (button.dataset.reviewAction === 'inclusion') {
    const wasExcluded = Boolean(state.task?.files?.find(f => f.id === fid)?.excluded);
    const tab = fileReviewState.tab;
    await changeFileInclusion(fid, button);
    const file = state.task?.files?.find(f => f.id === fid);
    if (file && file.excluded !== wasExcluded) {
      if (file.excluded) fileReviewState.discarded.set(fid, tab);
      else fileReviewState.discarded.delete(fid);
    }
    renderFileReview();
    return;
  }
  if (button.dataset.reviewAction === 'retry') {
    button.disabled = true;
    try {
      const tid = state.taskId;
      await retryFile(tid, fid);
      if (tid !== state.taskId) return;
      showToast('已重新提交该文件进行解析识别');
      startPolling(tid);
      await pollOnce(tid);
    } catch (err) { showToast(businessError(err)); button.disabled = false; }
  }
}

async function renderSpotlightForSelectedFile() {
  const lockedEl = $('spotLockedState');
  const viewEl = $('docInspectorView');
  const nameEl = $('spotDocName');
  const confEl = $('matDetailConf');
  const warnEl = $('spotWarnBanner');
  const tableWrapEl = $('spotTableWrap');
  const tbodyEl = $('fileExtractedRows');
  const origLinkEl = $('spotOriginalLink');
  const inclusionBtn = $('spotInclusionBtn');
  if (!lockedEl || !viewEl) return;

  const serverFiles = state.task?.files || [];
  let file = serverFiles.find((f) => f.id === state.selectedFileId);
  if (!file || ACTIVE_RUNNING_STATES.has(file.status) || QUEUED_STATES.has(file.status)) {
    file =
      serverFiles.find((f) => ['extracted', 'needs_review'].includes(f.status) && !isFileFailed(f)) ||
      serverFiles.find((f) => isFileFailed(f));
    if (file) state.selectedFileId = file.id;
  }

  if (!file || ACTIVE_RUNNING_STATES.has(file.status) || QUEUED_STATES.has(file.status)) {
    lockedEl.classList.remove('hidden');
    viewEl.classList.add('hidden');
    if (nameEl) nameEl.textContent = state.task ? '等待首份材料完成识别…' : '等待上传材料…';
    if (confEl) confEl.textContent = state.task ? '正在并行解析中' : '尚未开始解析';
    return;
  }

  const cleanTitle = file.display_name || displayFileName(file.name);
  const failed = isFileFailed(file);
  let fields = file.extraction?.fields;
  let totalCount = file.extraction?.field_count ?? file.extraction_summary?.field_count ?? fields?.length ?? 0;
  let typeName = file.extraction?.name || file.extraction_summary?.name || (failed ? '识别异常材料' : '已识别材料');

  if (!fields && !failed && state.taskId) {
    const cacheKey = `${state.taskId}:${file.id}`;
    if (state.fileEvidenceCache.has(cacheKey)) {
      const cached = state.fileEvidenceCache.get(cacheKey);
      fields = cached.items;
      totalCount = cached.total;
      typeName = cached.type_name || typeName;
    } else {
      try {
        const ev = await fetchFileEvidence(state.taskId, file.id, { offset: 0, limit: 60 });
        state.fileEvidenceCache.set(cacheKey, ev);
        fields = ev.items || [];
        totalCount = ev.total || fields.length;
        typeName = ev.type_name || typeName;
      } catch {
        fields = [];
      }
    }
  }

  lockedEl.classList.add('hidden');
  viewEl.classList.remove('hidden');

  if (nameEl) nameEl.textContent = cleanTitle;
  if (confEl) {
    confEl.textContent = failed ? `${typeName} · 未抽出有效字段` : `${typeName} · 抽出 ${totalCount} 项证据`;
  }
  const stampEl = $('rawDocStamp');
  if (stampEl) {
    stampEl.textContent = typeName;
    stampEl.classList.toggle('is-warn', failed);
  }
  if ($('matRouteSummary')) {
    const durTxt = file.actual_seconds != null ? `耗时 ${formatDuration(file.actual_seconds)}` : '';
    $('matRouteSummary').textContent = failed
      ? [formatBytes(file.size_bytes || 0), durTxt].filter(Boolean).join(' · ')
      : [`共 ${totalCount} 项字段`, durTxt].filter(Boolean).join(' · ');
  }
  if (origLinkEl && state.taskId) {
    origLinkEl.dataset.fid = file.id;
    origLinkEl.classList.remove('hidden');
  }

  if (inclusionBtn) {
    const showSpotInclusion = !['queued', 'processing', 'uploading'].includes(state.task?.status) && (Boolean(file.excluded) || isFileDoubtful(file));
    inclusionBtn.classList.toggle('hidden', !showSpotInclusion);
    inclusionBtn.textContent = file.excluded ? '恢复纳入报告' : '舍弃此文件';
    inclusionBtn.onclick = () => void changeFileInclusion(file.id, inclusionBtn);
  }
  const warnings = file.extraction?.warnings || [];
  const displayWarnings = [...warnings];
  if (isUnreadableOriginal(file)) displayWarnings.unshift(describeFileFailure(file));
  if ((file.extraction?.archive_kind || file.extraction_summary?.archive_kind) === 'signature_or_appendix') {
    displayWarnings.unshift('该页为合同/材料签章尾页或附页，无独立交易明细，已作为签章存证归档保留。');
  }
  if (file.subject_check?.status === 'assumed_borrower') displayWarnings.unshift('原件未注明企业名称，已默认按当前客户纳入报告；如确认不属于本客户，点击「舍弃此文件」即可剔除并自动重算报告。');
  if (file.excluded) displayWarnings.unshift('此文件已舍弃，不参与报告；可随时恢复纳入。');
  const partial = isFilePartial(file);
  const isAbnormal = failed || partial;
  if (warnEl) {
    if (isAbnormal || displayWarnings.length > 0) {
      warnEl.classList.toggle('is-info', !isAbnormal);
      const rejectPrefix = '原文证据不匹配，已拒绝字段：';
      const rejectedCounts = new Map();
      const hasAutoApplied = displayWarnings.some((w) => String(w).includes('已将有原文依据的模型补抽字段直接填入报告草稿'));
      const otherWarnings = [];
      const seenOther = new Set();
      for (const rawW of displayWarnings) {
        const w = normalizeReviewMessage(rawW);
        if (!w) continue;
        if (hasAutoApplied && w.includes('关键字段未取得明确原文')) continue;
        if (w.startsWith(rejectPrefix)) {
          const fld = w.slice(rejectPrefix.length).trim() || '未知字段';
          rejectedCounts.set(fld, (rejectedCounts.get(fld) || 0) + 1);
          continue;
        }
        if (!seenOther.has(w)) {
          seenOther.add(w);
          otherWarnings.push(w);
        }
      }

      const totalRejected = Array.from(rejectedCounts.values()).reduce((sum, n) => sum + n, 0);
      let rejectSummary = '';
      if (totalRejected > 0) {
        const topFields = Array.from(rejectedCounts.entries())
          .sort((a, b) => b[1] - a[1])
          .slice(0, 4)
          .map(([k, n]) => (n > 1 ? `${k}×${n}` : k))
          .join('、');
        const more = rejectedCounts.size > 4 ? ' 等' : '';
        rejectSummary = `已自动过滤 ${totalRejected} 项原文逐字未命中的候选值（${topFields}${more}），其余字段均带原文依据。`;
      }

      if (isAbnormal) {
        const messages = uniqueReviewMessages([describeFileFailure(file), ...otherWarnings]);
        const mainReason = messages[0] || '请查看原件并核对材料内容';
        const extras = messages.slice(1)
          .slice(0, 3)
          .map((w) => `<div>• ${escapeHtml(w)}</div>`)
          .join('');
        const rejHtml = rejectSummary ? `<div>• ${escapeHtml(rejectSummary)}</div>` : '';
        const title = failed ? '⚠ 该文件未提取出有效字段的原因说明' : '⚠ 该文件仅完成部分识别';
        warnEl.innerHTML = `<strong>${title}</strong><div>${escapeHtml(mainReason)}</div>${extras}${rejHtml}`;
      } else {
        const summaryLines = [];
        if (otherWarnings.length > 0) summaryLines.push(otherWarnings[0]);
        if (rejectSummary) summaryLines.push(rejectSummary);
        const hiddenLines = otherWarnings.slice(1, 6);
        const primaryHtml = summaryLines.map((ln) => `<div>${escapeHtml(ln)}</div>`).join('');
        const detailsHtml = hiddenLines.length
          ? `<details><summary>查看更多核验说明（${hiddenLines.length} 条）</summary>${hiddenLines.map((w) => `<div>• ${escapeHtml(w)}</div>`).join('')}</details>`
          : '';
        if (primaryHtml || detailsHtml) {
          warnEl.innerHTML = `<strong>识别核验说明</strong>${primaryHtml}${detailsHtml}`;
          warnEl.classList.remove('hidden');
        } else {
          warnEl.innerHTML = '';
          warnEl.classList.add('hidden');
        }
      }
      if (isAbnormal) warnEl.classList.remove('hidden');
    } else {
      warnEl.classList.remove('is-info');
      warnEl.classList.add('hidden');
    }
  }

  if (tableWrapEl && tbodyEl) {
    if (!fields || !fields.length) {
      tableWrapEl.classList.add('hidden');
      tbodyEl.innerHTML = '';
    } else {
      tableWrapEl.classList.remove('hidden');
      tbodyEl.innerHTML = fields
        .slice(0, 60)
        .map((it) => {
          const lbl = `${it.sub_type_name ? `[${it.sub_type_name}] ` : ''}${fieldLabel(it.field || '字段')}`;
          const valStr = String(it.value ?? '').trim() || '—';
          const pg = it.page ? `第 ${it.page} 页` : it.locator || '';
          const evSnippet = typeof it.evidence === 'string' && it.evidence.trim() && it.evidence.trim() !== valStr
            ? String(it.evidence).trim().slice(0, 68)
            : '';
          const rightCol = [pg, evSnippet].filter(Boolean).join(' · ') || '原件核验';
          return `
            <tr>
              <td>${escapeHtml(lbl)}</td>
              <td class="wb-finsp-val">${escapeHtml(valStr)}</td>
              <td class="wb-finsp-ev">${escapeHtml(rightCol)}</td>
            </tr>
          `;
        })
        .join('');
    }
  }
}

async function handleUploadAndStart() {
  if (!state.pendingUploads.length || state.uploading) return;
  const tier = matchTemplateTier(state.amountWan, state.loanType);
  if (!tier.supported) {
    showToast(tier.title);
    return;
  }
  if (state.company.trim().length < 2) {
    showToast('请先填写客户名称（至少 2 个字符）');
    goToStage(1);
    return;
  }

  state.uploading = true;
  renderStep2();

  const files = state.pendingUploads.map((x) => x.file);
  const fileTypes = state.pendingUploads.map((x) => x.typeId || 'auto');
  const isAppend = Boolean(state.taskId);

  try {
    const res = await submitTaskFiles({
      company: state.company.trim(),
      amountWan: state.amountWan,
      loanType: state.loanType,
      files,
      fileTypes,
      appendTaskId: state.taskId,
      onBytes: (loaded, total) => {
        const pct = Math.round((loaded / Math.max(1, total)) * 100);
        if ($('etaStatusText')) {
          $('etaStatusText').textContent = `正在上传至 尽调 后端：${formatBytes(loaded)} / ${formatBytes(total)} (${pct}%)`;
        }
      },
    });

    state.taskId = res.id;
    syncActiveDossierContext();
    state.pendingUploads = [];
    state.uploading = false;
    logEvent(`${isAppend ? '追加上传' : '创建档案并上传'} ${files.length} 份材料，后端任务 #${res.id.slice(0, 8)} 开始并行处理`);
    await refreshAllTaskLists();
    await pollOnce(res.id);
    startPolling(res.id);
  } catch (err) {
    state.uploading = false;
    renderStep2();
    showToast(businessError(err, '材料上传失败'));
  }
}

function stopPolling() {
  stopElapsedTimer();
  if (state.pollTimer) {
    clearTimeout(state.pollTimer);
    state.pollTimer = 0;
  }
}

async function pollOnce(tid, { external = false } = {}) {
  if (!tid || tid !== state.taskId) return false;
  const progressTask = await fetchTaskProgress(tid);
  if (tid !== state.taskId) return false;

  if (!['queued', 'processing'].includes(progressTask.status)) {
    const fullTask = await fetchTaskWorkbench(tid);
    state.task = fullTask;
    window.setDocSpotlightScan?.(false);
    renderStep2();
    await refreshAllTaskLists();
    if (fullTask.status === 'review' || fullTask.status === 'generated') {
      const duration = fullTask.batch_actual_seconds ?? fullTask.actual_seconds;
      const durLabel = duration != null ? formatDuration(duration) : '—';
      logEvent(`材料识别全部完成（耗时 ${durLabel}），75% 报告审稿已解锁`);
      showToast(external ? '✓ 外数核验与报告重算已完成' : `✓ 材料识别完成（耗时 ${durLabel}）！已解锁 03 报告审稿`);
    } else {
      showToast(fullTask.message || '任务处理已结束，请查看各文件状态');
    }
    return false;
  }

  state.task = progressTask;
  renderStep2();
  return true;
}

function startPolling(tid) {
  stopPolling();
  const loop = async () => {
    try {
      const keepGoing = await pollOnce(tid);
      if (keepGoing && tid === state.taskId) {
        const interval = document.hidden ? 2600 : 850;
        state.pollTimer = window.setTimeout(loop, interval);
      }
    } catch (err) {
      if (tid === state.taskId) {
        state.pollTimer = window.setTimeout(loop, 2800);
      }
    }
  };
  state.pollTimer = window.setTimeout(loop, 500);
}

/* ==================== STEP 03: REPORT TABLE REVIEW & PROVENANCE ==================== */
async function ensureStep3Loaded(autoSelectFirst = true) {
  if (!state.taskId) return;
  try {
    const needFull = !state.task?.fields || Object.keys(state.task.fields).length === 0;
    const [fullTask, layout] = await Promise.all([
      needFull ? fetchTaskWorkbench(state.taskId) : Promise.resolve(state.task),
      state.templateLayout?.code === state.task?.template && state.templateLayout
        ? Promise.resolve(state.templateLayout)
        : fetchReviewTemplate(state.taskId, state.task?.template),
    ]);
    state.task = fullTask;
    state.templateLayout = layout;
    renderStep3(autoSelectFirst);
    if (!state.autoAssessedTasks) state.autoAssessedTasks = new Set();
    const ca = fullTask?.credit_assessment;
    if (
      state.stage === 3
      && ['review', 'generated'].includes(fullTask?.status)
      && ca?.mode !== 'llm'
      && !state.autoAssessedTasks.has(fullTask.id)
      && !state.reassessing
    ) {
      state.autoAssessedTasks.add(fullTask.id);
      void reassessActiveCredit({ showModal: true, autoInitial: true });
    }
  } catch (err) {
    showToast(businessError(err, '加载报告模板失败'));
  }
}

function renderAssessmentCard() {
  const ca = state.task?.credit_assessment;
  const badgeEl = $('assessStatusBadge');
  const ratiosEl = $('assessRatiosText');
  const timeEl = $('assessUpdatedTime');
  const bodyEl = $('assessBodyText');
  const flagsEl = $('assessFlagsRow');
  const modeEl = $('assessModeTag');
  const industryEl = $('assessIndustryLine');
  const reassessEl = $('btnReassessCredit');
  if (!bodyEl) return;

  if (!ca) {
    bodyEl.textContent = '当前档案暂无自动授信评估摘要。';
    if (badgeEl) badgeEl.textContent = '暂无评估';
    if (ratiosEl) ratiosEl.textContent = '';
    if (timeEl) timeEl.textContent = '';
    if (flagsEl) flagsEl.innerHTML = '';
    return;
  }

  if (badgeEl) {
    badgeEl.textContent = ca.title || '初步授信审查建议';
    badgeEl.className = 'wb-assess-badge ' + (
      ca.status === 'review_ready' ? 'pass' : ca.status === 'conditional' ? 'conditional' : ca.status === 'risk_review' ? 'warn' : 'insufficient'
    );
  }

  // Show key derived financial fields from real task.fields if present
  const f = state.task?.fields || {};
  const ratioBits = [];
  for (const k of ['资产负债率', '流动比率', '速动比率', '营业收入', '净利润']) {
    const value = (f[`${k}（本期）`] || f[k])?.value;
    if (value) ratioBits.push(`${k}：${value}${['营业收入','净利润'].includes(k) && !String(value).includes('万元') ? '万元' : ''}`);
  }
  if (ratiosEl) {
    ratiosEl.textContent = ratioBits.length
      ? ratioBits.join(' · ')
      : `模板档位：${state.templateLayout?.range || state.task?.template || '标准调查表'}`;
  }
  if (timeEl) timeEl.textContent = formatRelativeTime(ca.updated_at);
  bodyEl.textContent = ca.text || '';
  if (modeEl) modeEl.textContent = ca.mode === 'llm' ? 'AI 综合评估' : '规则基线';
  if (industryEl) { industryEl.textContent = ca.industry_profile || ''; industryEl.classList.toggle('hidden', !ca.industry_profile); }
  if (reassessEl && !state.reassessing) {
    const canRun = canTriggerReassess();
    reassessEl.disabled = !canRun;
    reassessEl.classList.toggle('is-ready', canRun);
    reassessEl.classList.toggle('is-up-to-date', !canRun && ca.mode === 'llm');
    if (!canRun && ca.mode === 'llm') {
      reassessEl.textContent = '✓ 已按最新数据评估';
      reassessEl.title = '当前数据无变动，无需重复调用模型；修改字段、更新材料或重查外数后可重新评估';
    } else if (ca.mode === 'llm') {
      reassessEl.textContent = '⟳ 数据已更新 · 重新评估';
      reassessEl.title = '检测到新数据变动，点击调用大模型实时重新评估';
    } else {
      reassessEl.textContent = '⟳ 立即智能评估';
      reassessEl.title = '点击调用大模型生成实时综合审查建议';
    }
  }


  if (flagsEl) {
    const chips = [
      ...(ca.strengths || []).map((t) => `<span class="assess-chip strength">核心亮点：${escapeHtml(t)}</span>`),
      ...(ca.conditions || []).map((t) => `<span class="assess-chip condition">建议落实：${escapeHtml(t)}</span>`),
      ...(ca.risks || []).map((t) => `<span class="assess-chip risk">风险关注：${escapeHtml(t)}</span>`),
      ...(ca.conflicts || []).map((t) => `<span class="assess-chip conflict">数据冲突：${escapeHtml(t)}</span>`),
      ...(ca.gaps || []).slice(0, 6).map((t) => `<span class="assess-chip gap">待补要素：${escapeHtml(t)}</span>`),
    ];
    flagsEl.innerHTML = chips.join('');
  }
}

function renderExternalData() {
  const ext = state.task?.external_data;
  const mode = ext?.mode || 'disabled';
  const serviceMode = state.task?.external_service_mode || mode;
  const labels = {disabled: '本地未启用外数查询', dify_mock: '外部信息查询已连接', dify_workflow: 'Dify 外数工作流', intranet: '内网 AgentMate 外数'};
  const badge = $('externalMode');
  if (badge) {
    badge.textContent = mode === 'disabled' && serviceMode !== 'disabled'
      ? `历史档案未查 · 可点击下方按钮启用${labels[serviceMode] || serviceMode}`
      : (labels[mode] || mode);
    badge.classList.toggle('wb-external-mock', mode === 'dify_mock' || (mode === 'disabled' && serviceMode === 'dify_mock'));
  }
  const status = {success:'已取得，待核对', no_data:'无数据', blocked:'主体待核对', disabled:'未启用', business_error:'业务失败', transport_error:'连接失败', schema_error:'响应异常', stale:'主体已变更', submission_unknown:'查询结果未知', pending:'查询中', contract_missing:'未接入'};
  if ($('externalResults')) $('externalResults').innerHTML = (ext?.results || []).map(r => {
    const detail = r.status === 'success' ? [r.summary || '已取得查询明细', r.reason].filter(Boolean).join(' · ') : r.reason;
    return `<div class="req-item"><span>${escapeHtml(r.label || r.key)}：${escapeHtml(status[r.status] || r.status || '')}</span><span>${escapeHtml(detail || '')}</span></div>`;
  }).join('');
  const canQuery = mode !== 'disabled' || serviceMode !== 'disabled';
  const queryDisabled = !canQuery || !state.taskId || !['review','generated'].includes(state.task?.status);
  const runExternalRecheck = async () => {
    const btns = [$('externalRetry'), $('btnTopExternalQuery')].filter(Boolean);
    btns.forEach((b) => { b.disabled = true; });
    try {
      await triggerExternalQuery(state.taskId, state.task.revision);
      showToast('正在查询外数并重算报告…');
      const tid = state.taskId;
      const refresh = async () => {
        if (tid !== state.taskId) return;
        const running = await pollOnce(tid, { external: true });
        if (running) window.setTimeout(refresh, 1200);
        else { renderStep3(); if (state.activeField) await selectReviewField(state.activeField, false); }
      };
      window.setTimeout(refresh, 800);
    } catch (err) { showToast(businessError(err)); renderExternalData(); }
  };
  const btn = $('externalRetry');
  if (btn) {
    btn.disabled = queryDisabled;
    btn.onclick = runExternalRecheck;
  }
  const topBtn = $('btnTopExternalQuery');
  if (topBtn) {
    topBtn.disabled = queryDisabled;
    if (!canQuery) topBtn.textContent = '外数未启用';
    else if (mode === 'disabled') topBtn.textContent = '核验外数';
    else topBtn.textContent = '重查外数';
    topBtn.onclick = runExternalRecheck;
  }
}

function renderDiligenceDisclosures() {
  const reqBox = $('diligenceReqList');
  if (reqBox) {
    const reqs = state.task?.diligence?.requirements || [];
    const diligence = state.task?.diligence || {};
    if (!reqs.length) {
      reqBox.innerHTML = `<div>已完成当前上传材料的路由映射。</div>`;
    } else {
      const blockers = [...(diligence.missing_required || []), ...(diligence.partial_required || []), ...(diligence.unresolved_fields || []), ...(diligence.unresolved_files || [])];
      reqBox.innerHTML = (!diligence.formal_ready ? `<div class="req-item">当前只能生成草稿；待核实：${escapeHtml(blockers.slice(0, 5).join('、') || '材料、冲突或授信建议尚未满足要求')}${blockers.length > 5 ? `等 ${blockers.length} 项` : ''}</div>` : '') + reqs
        .map((r) => {
          const labels = {complete:'✓ 已满足', mismatch:'⚠ 主体不一致', processing_failed:'⚠ 处理失败', pending_classification:'待确认分类', unverified:'待核实归属', partial:'部分满足', missing:'待补充'};
          const ok = r.status === 'complete';
          return `
            <div class="req-item">
              <span><strong>${escapeHtml(r.label || r.id)}</strong>（${r.level === 'required' ? '核心必传' : '视情况提供'}） · ${escapeHtml(r.reason || '')}</span>
              <em class="mono" style="color:${ok ? '#15803d' : '#b45309'}">${escapeHtml(labels[r.status] || '待核对')}</em>
            </div>
          `;
        })
        .join('');
    }
  }
}

function renderStep3(autoSelectFirst = false) {
  renderExternalData();
  const t = state.task;
  if (!t) return;

  // Preserve current viewport anchor so re-rendering tables/assessment card never causes accidental jump
  const prevScrollY = window.scrollY;
  const prevActiveEl = !autoSelectFirst && state.activeField
    ? document.querySelector(`#reportTablesContainer .wb-word-field[data-field="${CSS.escape(state.activeField)}"]`)
    : null;
  const prevAnchorTop = prevActiveEl ? prevActiveEl.getBoundingClientRect().top : null;
  const anchorInView = prevAnchorTop !== null && prevAnchorTop >= -160 && prevAnchorTop <= window.innerHeight + 160;

  if ($('reviewReportTitle')) {
    $('reviewReportTitle').textContent = '报告审稿与溯源';
  }
  if ($('paperDocTitle')) {
    const rangeTxt = state.templateLayout?.range ? `（${state.templateLayout.range}档）` : '';
    $('paperDocTitle').textContent = `赣州银行${t.loan_type || '流动资金贷款'}尽职调查报告${rangeTxt}`;
  }
  if ($('paperDocMeta')) {
    $('paperDocMeta').textContent = `客户：${t.company} ｜ 申请金额：${t.amount_wan} 万元 ｜ 材料：${t.files?.length || 0} 份 ｜ 点击任意带色块栏位查看原件页码高亮与在线修订`;
  }

  renderAssessmentCard();
  renderDiligenceDisclosures();

  const { counts, firstEditable } = renderWordTemplateLayout({
    container: $('reportTablesContainer'),
    layout: state.templateLayout,
    task: t,
    edits: state.edits,
    activeField: state.activeField,
    filterMode: state.filterMode,
    searchQuery: state.searchQuery,
    onSelectField: (fname) => void selectReviewField(fname),
  });
  if ($('mappingReceiptNote')) $('mappingReceiptNote').textContent = `报告字段：已有信息 ${counts.filled} / ${counts.all}（含人工、外数及派生字段）`;

  if ($('cntAll')) $('cntAll').textContent = String(counts.all);
  if ($('cntFilled')) $('cntFilled').textContent = String(counts.filled);
  if ($('cntConflict')) $('cntConflict').textContent = String(counts.conflict);
  if ($('cntAlert')) $('cntAlert').textContent = String(counts.alert ?? 0);
  if ($('cntMissing')) $('cntMissing').textContent = String(counts.missing);
  if ($('cntManualEntry')) $('cntManualEntry').textContent = String(counts.manualEntry);
  if ($('cntOptionalEmpty')) $('cntOptionalEmpty').textContent = String(counts.optionalEmpty || 0);
  renderReviewQueue();

  if ((autoSelectFirst || !state.activeField) && firstEditable) {
    void selectReviewField(firstEditable, false);
  } else if (state.activeField) {
    syncActiveFieldHighlightOnly();
    if (!autoSelectFirst) {
      const nextActiveEl = document.querySelector(`#reportTablesContainer .wb-word-field[data-field="${CSS.escape(state.activeField)}"]`);
      if (anchorInView && nextActiveEl) {
        const delta = nextActiveEl.getBoundingClientRect().top - prevAnchorTop;
        if (Math.abs(delta) > 1) window.scrollBy(0, delta);
      } else if (Math.abs(window.scrollY - prevScrollY) > 1) {
        window.scrollTo(0, prevScrollY);
      }
    }
  }
}

function syncReviewFilterCounts() {
  const t = state.task;
  if (!t) return;
  const counts = { all: 0, filled: 0, conflict: 0, alert: 0, manualEntry: 0, missing: 0, optionalEmpty: 0 };
  for (const key of Object.keys(t.fields || {})) {
    const st = getFieldStatus(t, state.edits, key);
    if (st === 'unused') continue;
    counts.all++;
    const hasAlert = Array.isArray(t.fields?.[key]?.review_alerts)
      && t.fields[key].review_alerts.some((a) => a.level === 'warn')
      && st !== 'manual';
    if (hasAlert) counts.alert++;
    if (st === 'conflict') counts.conflict++;
    else if (st === 'missing') {
      if (isManagerManualField(t, key)) counts.manualEntry++;
      else if (isOptionalEmptyField(t, state.edits, key)) counts.optionalEmpty++;
      else counts.missing++;
    } else counts.filled++;
  }
  if ($('mappingReceiptNote')) $('mappingReceiptNote').textContent = `报告字段：已有信息 ${counts.filled} / ${counts.all}（含人工、外数及派生字段）`;
  if ($('cntAll')) $('cntAll').textContent = String(counts.all);
  if ($('cntFilled')) $('cntFilled').textContent = String(counts.filled);
  if ($('cntConflict')) $('cntConflict').textContent = String(counts.conflict);
  if ($('cntAlert')) $('cntAlert').textContent = String(counts.alert);
  if ($('cntMissing')) $('cntMissing').textContent = String(counts.missing);
  if ($('cntManualEntry')) $('cntManualEntry').textContent = String(counts.manualEntry);
  if ($('cntOptionalEmpty')) $('cntOptionalEmpty').textContent = String(counts.optionalEmpty || 0);
}

function refreshActiveFieldInspectorMeta() {
  const fieldName = state.activeField;
  if (!state.task || !fieldName) return;
  const st = getFieldStatus(state.task, state.edits, fieldName);
  const fObj = state.task.fields?.[fieldName];
  if ($('evStatusBadge')) {
    const map = { filled: '已有依据', manual: '人工修订', conflict: '多源冲突', missing: '待补充', readonly: '系统只读派生' };
    $('evStatusBadge').textContent = st === 'missing' && isManagerManualField(state.task, fieldName) ? '客户经理手工录入' : (map[st] || st);
  }
  const alertBox = $('evReviewAlertsBox');
  if (alertBox) {
    const fieldAlerts = st !== 'manual' && Array.isArray(fObj?.review_alerts) ? fObj.review_alerts : [];
    if (fieldAlerts.length > 0) {
      const hasWarn = fieldAlerts.some((a) => a.level === 'warn');
      alertBox.className = `wb-ev-alerts ${hasWarn ? 'is-warn' : 'is-info'}`;
      alertBox.innerHTML = `
        <strong>${hasWarn ? '⚠ 原件核验提醒' : 'ℹ 摘录口径说明'}（${fieldAlerts.length} 条）</strong>
        <ul>${fieldAlerts.map((a) => `<li>${a.filename ? `<span class="ev-alert-file">[${escapeHtml(a.filename)}]</span> ` : ''}${escapeHtml(a.message)}</li>`).join('')}</ul>
        ${hasWarn ? '<button type="button" id="btnAckFieldAlert" class="wb-ack-alert">✓ 核对无误</button>' : ''}
      `;
    } else {
      alertBox.className = 'wb-ev-alerts hidden';
      alertBox.innerHTML = '';
    }
  }
  const conflictBox = $('evConflictBox');
  const conflictDesc = $('evConflictDesc');
  if (conflictBox && conflictDesc) {
    if ($('evConflictTitle')) $('evConflictTitle').textContent = st === 'conflict' ? '⚡ 多源材料冲突待决' : 'ℹ 待补充说明';
    if (st === 'conflict') {
      conflictBox.classList.remove('hidden');
      conflictDesc.textContent = '多份原始材料对该指标给出不同数值，请切换上方来源标签比对原件高亮，点击「采用当前来源值」或手动输入审定值。';
    } else if (fObj?.gap?.reason && st === 'missing') {
      conflictBox.classList.remove('hidden');
      conflictDesc.textContent = fObj.gap.reason;
    } else {
      conflictBox.classList.add('hidden');
    }
  }
  if ($('btnAdoptCurrentSource')) {
    $('btnAdoptCurrentSource').classList.toggle('hidden', !canAdoptCurrentSource());
  }
  renderReviewQueue();
}

const REVIEW_QUEUE_LABELS = { conflict: '有冲突', manual_entry: '客户经理手工录入', alert: '需复核', missing: '待补充', optional_empty: '无发生额/预留行' };
const REVIEW_QUEUE_PRIORITY = ['conflict', 'manual_entry', 'alert', 'missing'];

function reviewFieldsInOrder() {
  return [...new Set([...document.querySelectorAll('#reportTablesContainer .wb-word-field')]
    .map((el) => el.dataset.field).filter((key) => key && state.task?.fields?.[key]))];
}
function reviewQueue(mode = state.filterMode) {
  return reviewFieldsInOrder().filter((key) => matchesReviewFilter(state.task, state.edits, key, mode));
}
function renderReviewQueue() {
  const select = $('evQueueSelect');
  if (!select || !state.task) return;
  const mode = state.filterMode;
  const todo = Object.hasOwn(REVIEW_QUEUE_LABELS, mode);
  const queue = todo ? reviewQueue(mode) : [];
  const idx = queue.indexOf(state.activeField);
  const nextMode = REVIEW_QUEUE_PRIORITY.find((name) => name !== mode && reviewQueue(name).length);
  select.innerHTML = `<option value="all">自由浏览全部字段</option><option value="filled">已有信息</option>`
    + ['conflict', 'alert', 'manual_entry', 'missing', 'optional_empty'].map((name) =>
      `<option value="${name}">${REVIEW_QUEUE_LABELS[name]} (${reviewQueue(name).length})</option>`).join('');
  select.value = mode;
  const progress = $('evQueueProgress');
  progress.textContent = !todo ? '选择队列开始审稿' : !queue.length ? '✓ 本类已全部处理'
    : idx >= 0 ? `第 ${idx + 1} / ${queue.length} 项` : `本项已处理 · 剩余 ${queue.length} 项`;
  progress.classList.toggle('is-complete', todo && !queue.length);
  $('btnPrevQueue').disabled = !todo || !queue.length;
  const next = $('btnNextQueue');
  const readyNext = todo && (state.reviewReadyNext || (idx < 0 && state.reviewCursorOrder.includes(state.activeField)));
  const nextLabel = todo && !queue.length && nextMode ? `进入「${REVIEW_QUEUE_LABELS[nextMode]}」(${reviewQueue(nextMode).length}) →` : '下一项 →';
  next.disabled = !todo || (!queue.length && !nextMode);
  next.textContent = nextLabel;
  next.classList.toggle('is-ready-next', readyNext);
  const prevFieldBtn = $('btnPrevQueueField');
  if (prevFieldBtn) {
    prevFieldBtn.classList.toggle('hidden', !todo || !queue.length);
    prevFieldBtn.disabled = !todo || !queue.length;
  }
  const nextFieldBtn = $('btnNextQueueField');
  if (nextFieldBtn) {
    nextFieldBtn.classList.toggle('hidden', !todo || (!queue.length && !nextMode));
    nextFieldBtn.textContent = nextLabel;
    nextFieldBtn.classList.toggle('is-ready-next', readyNext);
  }
}
async function focusReviewField(fieldName, { focusInput = false } = {}) {
  const el = [...document.querySelectorAll('#reportTablesContainer .wb-word-field')].find((item) => item.dataset.field === fieldName);
  if (!el) return;
  el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  el.classList.remove('is-jump-pulse');
  void el.offsetWidth;
  el.classList.add('is-jump-pulse');
  el.addEventListener('animationend', () => el.classList.remove('is-jump-pulse'), { once: true });
  const pending = selectReviewField(fieldName, false);
  if (focusInput && window.innerWidth >= 980 && !$('evEditInput').disabled) $('evEditInput').focus({ preventScroll: true });
  await pending;
}
async function setReviewFilter(mode) {
  if (!(await flushPendingEdits())) return;
  state.filterMode = mode;
  state.reviewCursorOrder = [];
  state.reviewReadyNext = false;
  document.querySelectorAll('.wb-fpill').forEach((p) => p.classList.toggle('active', p.dataset.filter === mode));
  renderStep3(false);
  const first = reviewQueue(mode)[0];
  if (first) await focusReviewField(first);
}
async function moveReviewQueue(direction) {
  if (!(await flushPendingEdits())) return;
  const mode = state.filterMode;
  if (!Object.hasOwn(REVIEW_QUEUE_LABELS, mode)) return;
  const queue = reviewQueue(mode);
  if (!queue.length) {
    if (direction > 0) {
      const nextMode = REVIEW_QUEUE_PRIORITY.find((name) => name !== mode && reviewQueue(name).length);
      if (nextMode) await setReviewFilter(nextMode);
    }
    return;
  }
  const idx = queue.indexOf(state.activeField);
  let target;
  let wrapped = false;
  if (idx >= 0) {
    target = queue[(idx + direction + queue.length) % queue.length];
    wrapped = direction > 0 && idx === queue.length - 1;
  } else {
    const order = state.reviewCursorOrder;
    const oldIndex = order.indexOf(state.activeField);
    const candidates = direction > 0 ? order.slice(oldIndex + 1) : order.slice(0, oldIndex).reverse();
    target = candidates.find((key) => queue.includes(key));
    if (!target) { target = direction > 0 ? queue[0] : queue[queue.length - 1]; wrapped = direction > 0; }
  }
  if (wrapped) showToast(`已回到本类第 1 项，仍有 ${queue.length} 项待处理`);
  await focusReviewField(target, { focusInput: direction > 0 && (mode === 'manual_entry' || mode === 'missing') });
}

function syncActiveFieldHighlightOnly() {
  document.querySelectorAll('#reportTablesContainer .wb-word-field').forEach((btn) => {
    btn.classList.toggle('is-active-field', btn.dataset.field === state.activeField);
  });
}

async function selectReviewField(fieldName, scrollInspector = false) {
  if (!state.task || !fieldName) return;
  state.activeField = fieldName;
  state.reviewCursorOrder = reviewFieldsInOrder();
  state.reviewReadyNext = false;
  renderReviewQueue();
  state.fieldSources = [];
  state.activeSourceIdx = -1;
  state.activeSourcePage = undefined;
  state.activePreview = null;
  syncActiveFieldHighlightOnly();

  const st = getFieldStatus(state.task, state.edits, fieldName);
  const val = getFieldValue(state.task, state.edits, fieldName);
  const fObj = state.task.fields?.[fieldName];
  const isReadonly = fieldName === '__credit_assessment' || Boolean(fObj?.readonly);

  if ($('evFieldTitle')) $('evFieldTitle').textContent = fieldLabel(fieldName);
  if ($('evStatusBadge')) {
    const map = { filled: '已有依据', manual: '人工修订', conflict: '多源冲突', missing: '待补充', readonly: '系统只读派生' };
    $('evStatusBadge').textContent = st === 'missing' && isManagerManualField(state.task, fieldName) ? '客户经理手工录入' : (map[st] || st);
  }

  const editInput = $('evEditInput');
  if (editInput) {
    editInput.value = st === 'missing' && state.edits[fieldName] === undefined ? '' : val;
    editInput.disabled = isReadonly || state.confirming;
    editInput.placeholder = isReadonly
      ? '该栏位由服务端规则自动派生重算，无需直接手改'
      : '输入经客户经理核实后的采用内容（停止输入 1.2s 自动保存并重算）…';
  }

  const alertBox = $('evReviewAlertsBox');
  if (alertBox) {
    const fieldAlerts = st !== 'manual' && Array.isArray(fObj?.review_alerts) ? fObj.review_alerts : [];
    if (fieldAlerts.length > 0) {
      const hasWarn = fieldAlerts.some((a) => a.level === 'warn');
      alertBox.className = `wb-ev-alerts ${hasWarn ? 'is-warn' : 'is-info'}`;
      alertBox.innerHTML = `
        <strong>${hasWarn ? '⚠ 原件核验提醒' : 'ℹ 摘录口径说明'}（${fieldAlerts.length} 条）</strong>
        <ul>${fieldAlerts.map((a) => `<li>${a.filename ? `<span class="ev-alert-file">[${escapeHtml(a.filename)}]</span> ` : ''}${escapeHtml(a.message)}</li>`).join('')}</ul>
        ${hasWarn ? '<button type="button" id="btnAckFieldAlert" class="wb-ack-alert">✓ 核对无误</button>' : ''}
      `;
    } else {
      alertBox.className = 'wb-ev-alerts hidden';
      alertBox.innerHTML = '';
    }
  }

  const conflictBox = $('evConflictBox');
  const conflictDesc = $('evConflictDesc');
  if (conflictBox && conflictDesc) {
    if ($('evConflictTitle')) $('evConflictTitle').textContent = st === 'conflict' ? '⚡ 多源材料冲突待决' : 'ℹ 待补充说明';
    if (st === 'conflict') {
      conflictBox.classList.remove('hidden');
      conflictDesc.textContent = '多份原始材料对该指标给出不同数值，请切换上方来源标签比对原件高亮，点击「采用当前来源值」或手动输入审定值。';
    } else if (fObj?.gap?.reason && st === 'missing') {
      conflictBox.classList.remove('hidden');
      conflictDesc.textContent = fObj.gap.reason;
    } else {
      conflictBox.classList.add('hidden');
    }
  }

  if ($('evSourceTabs')) $('evSourceTabs').innerHTML = '';
  if ($('evQuickAdoptBar')) $('evQuickAdoptBar').classList.add('hidden');
  if ($('btnAdoptCurrentSource')) $('btnAdoptCurrentSource').classList.add('hidden');
  if ($('evSourceDoc')) $('evSourceDoc').textContent = '正在检索原件溯源锚点…';
  if ($('evSourcePage')) $('evSourcePage').textContent = '';
  if ($('evQuoteText')) $('evQuoteText').innerHTML = `<div class="ev-empty-note">正在加载原件定位预览…</div>`;

  if (scrollInspector && window.innerWidth < 980) {
    $('evidenceInspector')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }

  if (fieldName === '__credit_assessment') {
    if ($('evSourceDoc')) $('evSourceDoc').textContent = '系统规则引擎派生结论';
    if ($('evSourcePage')) $('evSourcePage').textContent = '实时联动';
    renderOriginalPreview({
      quoteEl: $('evQuoteText'),
      previewData: null,
      fallbackQuote: state.task.credit_assessment?.text || '',
    });
    return;
  }

  try {
    const res = await fetchFieldSources(state.taskId, fieldName);
    if (state.activeField !== fieldName) return;
    state.fieldSources = res?.sources || [];
    renderSourceTabs();

    if (state.fieldSources.length > 0) {
      await selectFieldSourceTab(0);
    } else {
      if ($('evSourceDoc')) $('evSourceDoc').textContent = fObj?.source === 'user_input' ? '建档录入' : '暂无直接原文摘录';
      if ($('evSourcePage')) $('evSourcePage').textContent = st === 'manual' || fObj?.source === 'user_input' ? '人工录入' : '待补充';
      renderOriginalPreview({ quoteEl: $('evQuoteText'), previewData: null, fallbackQuote: '' });
    }
  } catch (err) {
    if (state.activeField === fieldName) {
      if ($('evSourceDoc')) $('evSourceDoc').textContent = '原件检索提示';
      renderOriginalPreview({ quoteEl: $('evQuoteText'), previewData: null, fallbackQuote: businessError(err) });
    }
  }
}

function normalizedCandidate(value) {
  return String(value || '').replace(/\s+/g, '').replace(/[（]/g, '(').replace(/[）]/g, ')')
    .replace(/(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?/g, (_, y, m, d) => `${y}-${Number(m)}-${Number(d)}`);
}
function candidateIsContained(field, current, candidate) {
  if (field === '成立时间') {
    const parts = (s) => {
      const m = String(s || '').trim().match(/^(\d{4})(?:[-/.年](\d{1,2})(?:[-/.月](\d{1,2})日?)?月?)?年?$/);
      return m ? [Number(m[1]), ...(m[2] ? [Number(m[2])] : []), ...(m[3] ? [Number(m[3])] : [])] : null;
    };
    const full = parts(current), short = parts(candidate);
    return Boolean(full && short && full.length >= short.length && short.every((part, i) => part === full[i]));
  }
  if (field === '经营地址') {
    const full = normalizedCandidate(current), short = normalizedCandidate(candidate);
    return Boolean(short.length >= 5 && full.includes(short));
  }
  return false;
}
function canAdoptCurrentSource(src = state.fieldSources[state.activeSourceIdx]) {
  if (src?.source_role === 'reference_check') return false;
  const f = state.task?.fields?.[state.activeField];
  const candidates = state.fieldSources.filter((s) => s?.adoptable === true && String(s.value || '').trim());
  const distinct = new Set(candidates.map((s) => normalizedCandidate(s.value)));
  if (f?.source !== 'conflict' && String(f?.value || '').trim() && candidates.length &&
      candidates.every((s) => candidateIsContained(state.activeField, f.value, s.value))) return false;
  return Boolean(f && !f.readonly && state.activeField !== '__credit_assessment' && src?.adoptable === true && String(src.value || '').trim() &&
    (f.source === 'conflict' || !String(f.value || '').trim() || distinct.size > 1));
}
function renderSourceTabs() {
  const tabsEl = $('evSourceTabs');
  const quickBar = $('evQuickAdoptBar');
  const selectEl = $('evSourceSelect');
  const fObj = state.task?.fields?.[state.activeField];
  const isReadonly = state.activeField === '__credit_assessment' || Boolean(fObj?.readonly);

  if (tabsEl) {
    if (!state.fieldSources.length) {
      tabsEl.innerHTML = '';
    } else {
      tabsEl.innerHTML = state.fieldSources.slice(0, state.fieldSources.length > 6 ? 5 : 6)
        .map((src, idx) => {
          const active = idx === state.activeSourceIdx;
          const cleanVal = src.value ? `：${String(src.value).replace(/\s+/g, ' ').slice(0, 16)}` : '';
          return `<button type="button" class="src-tab ${active ? 'active' : ''}" data-sidx="${idx}">${src.source_role === 'reference_check' ? '参考' : '来源'} ${idx + 1} · ${escapeHtml(src.name.slice(0, 12))}${escapeHtml(cleanVal)}</button>`;
        })
        .join('');

      if (state.fieldSources.length > 6) {
        const selector = document.createElement('select');
        selector.setAttribute('aria-label', `共 ${state.fieldSources.length} 处证据`);
        selector.innerHTML = state.fieldSources.map((src, idx) => `<option value="${idx}">${escapeHtml(`${src.source_role === 'reference_check' ? '参考' : '来源'} ${idx + 1} · ${src.name}`)}</option>`).join('');
        selector.value = String(Math.max(0, state.activeSourceIdx));
        selector.addEventListener('change', () => void selectFieldSourceTab(Number(selector.value)));
        tabsEl.appendChild(selector);
      }

      tabsEl.querySelectorAll('[data-sidx]').forEach((btn) => {
        btn.addEventListener('click', () => void selectFieldSourceTab(Number(btn.dataset.sidx)));
      });
    }
  }

  const adoptableSources = state.fieldSources
    .map((src, idx) => ({ src, idx }))
    .filter(({ src }) => src?.adoptable === true && String(src.value || '').trim());
  const needsAdoptChoice = adoptableSources.some(({src}) => canAdoptCurrentSource(src));
  $('btnAdoptCurrentSource')?.classList.toggle('hidden', !canAdoptCurrentSource());

  if (quickBar && selectEl) {
    if (!isReadonly && adoptableSources.length > 0 && needsAdoptChoice) {
      selectEl.innerHTML = adoptableSources
        .map(({ src, idx }) => {
          const singleLineVal = String(src.value || '').replace(/\s+/g, ' ').trim();
          const label = `来源 ${idx + 1}（${src.name}）：${singleLineVal.slice(0, 42)}${singleLineVal.length > 42 ? '…' : ''}`;
          return `<option value="${idx}" ${idx === state.activeSourceIdx ? 'selected' : ''}>${escapeHtml(label)}</option>`;
        })
        .join('');
      quickBar.classList.remove('hidden');
    } else {
      quickBar.classList.add('hidden');
      selectEl.innerHTML = '';
    }
  }
}

async function adoptSelectedSourceValue() {
  const src = state.fieldSources[state.activeSourceIdx];
  if (!state.activeField || !src || !canAdoptCurrentSource(src)) {
    showToast('当前来源无可直接采用的单一字段值，可在下方文本框核实录入');
    return;
  }
  let cleanVal = String(src.value).trim();
  if (/名称|地址/.test(state.activeField)) cleanVal = cleanVal.replace(/\s*\n\s*/g, '');
  if (state.activeField === '授信期限') cleanVal = cleanVal.replace(/个月\s*$/, '').trim();
  if (normalizedCandidate(cleanVal) === normalizedCandidate(state.task?.fields?.[state.activeField]?.value) && state.task?.fields?.[state.activeField]?.source !== 'conflict') return;
  const editEl = $('evEditInput');
  if (editEl && !editEl.disabled) {
    editEl.value = cleanVal;
    state.edits[state.activeField] = cleanVal;
    syncReviewFilterCounts();
    refreshActiveFieldInspectorMeta();
    if (await flushPendingEdits()) {
      state.reviewReadyNext = true;
      renderReviewQueue();
      showToast(`已采纳并保存，点击「下一项 →」继续处理剩余 ${reviewQueue().length} 项`);
    }
  }
}

async function selectFieldSourceTab(idx, customPage) {
  const src = state.fieldSources[idx];
  if (!src || !state.taskId) return;
  state.activeSourceIdx = idx;
  state.activeSourcePage = customPage;
  renderSourceTabs();

  const fieldName = state.activeField;
  if ($('evSourceDoc')) $('evSourceDoc').textContent = src.name || '关联材料';
  if ($('evSourcePage')) {
    const loc = customPage ? `第 ${customPage} 页` : src.page ? `第 ${src.page} 页` : src.locator || '原件定位';
    $('evSourcePage').textContent = loc;
  }

  try {
    const preview = await fetchFieldPreview(state.taskId, fieldName, src.index, src.source_key, customPage);
    if (state.activeField !== fieldName || state.activeSourceIdx !== idx) return;
    state.activePreview = preview;
    if ($('evSourcePage') && preview.page) {
      $('evSourcePage').textContent = preview.pages
        ? `第 ${preview.page} / ${preview.pages} 页`
        : `第 ${preview.page} 页`;
    }
    renderOriginalPreview({
      quoteEl: $('evQuoteText'),
      previewData: preview,
      fallbackQuote: src.quote || src.value || '',
      onPageChange: (nextPg) => void selectFieldSourceTab(idx, nextPg),
      onOpenModal: () => void openQuickLookFromStep3(),
    });
  } catch (err) {
    if (state.activeField === fieldName) {
      renderOriginalPreview({
        quoteEl: $('evQuoteText'),
        previewData: null,
        fallbackQuote: src.quote || src.value || businessError(err),
      });
    }
  }
}

function scheduleDebouncedSave() {
  if (state.saveTimer) clearTimeout(state.saveTimer);
  const banner = $('saveStatusBanner');
  if (banner) banner.textContent = '检测到字段修订，1.2 秒后自动同步至 尽调 后端并重算财务比率与授信建议…';
  state.saveTimer = window.setTimeout(() => {
    void flushPendingEdits();
  }, 1200);
}

let reviewSaveInFlight = null;
async function acknowledgeActiveFieldAlert() {
  const key = state.activeField;
  if (!key || state.acknowledgingAlert) return;
  state.acknowledgingAlert = true;
  const button = $('btnAckFieldAlert');
  if (button) button.disabled = true;
  try {
    if (!(await flushPendingEdits()) || state.activeField !== key) return;
    const updated = await saveReviewFields(state.taskId, {
      revision: state.task.revision, reviewRevision: state.task.review_revision ?? 0,
      fields: {}, ackAlerts: [key],
    });
    state.task = { ...state.task, ...updated };
    state.reviewReadyNext = true;
    renderStep3(false);
    refreshActiveFieldInspectorMeta();
    showToast(reviewQueue('alert').length ? `已确认「${fieldLabel(key)}」核对无误，点击「下一项 →」继续复核` : '✓ 全部需复核项已确认完成');
  } catch (err) {
    showToast(businessError(err, '确认失败'));
  } finally {
    state.acknowledgingAlert = false;
    const currentButton = $('btnAckFieldAlert');
    if (currentButton) currentButton.disabled = false;
  }
}
document.addEventListener('click', (event) => {
  if (event.target.closest('#btnAckFieldAlert')) void acknowledgeActiveFieldAlert();
});

function hasUnsavedReviewEdits() {
  if (!state.task?.fields) return false;
  return Object.entries(state.edits || {}).some(
    ([k, v]) => v !== (state.task.fields?.[k]?.value ?? ''),
  );
}

function canTriggerReassess() {
  const ca = state.task?.credit_assessment;
  if (!ca || !state.taskId || !['review', 'generated'].includes(state.task?.status)) return false;
  if (ca.mode !== 'llm') return true;
  if (ca.ai_stale === true) return true;
  if (hasUnsavedReviewEdits()) return true;
  return false;
}

function setAssessModalVisible(visible, { title, desc } = {}) {
  const modal = $('aiAssessModal');
  if (!modal) return;
  if (title && $('aiAssessModalTitle')) $('aiAssessModalTitle').textContent = title;
  if (desc && $('aiAssessModalDesc')) $('aiAssessModalDesc').textContent = desc;
  modal.classList.toggle('hidden', !visible);
}

async function reassessActiveCredit({ showModal = false, autoInitial = false } = {}) {
  if (state.reassessing || !state.taskId || !state.task) return;
  if (!autoInitial && !canTriggerReassess()) {
    showToast('当前数据暂无变化，已是最新评估结果');
    renderAssessmentCard();
    return;
  }
  if (!(await flushPendingEdits())) return;
  const taskId = state.taskId;
  state.reassessing = true;
  const button = $('btnReassessCredit');
  if (button) {
    button.disabled = true;
    button.classList.remove('is-ready', 'is-up-to-date');
    button.textContent = '⟳ 正在智能评估…';
  }
  if (showModal) {
    setAssessModalVisible(true, {
      title: '正在调用大模型生成初步授信审查建议…',
      desc: '系统正在汇总当前已识别材料、财务比率与外部查询结果，结合行业特征实时分析，通常需要 10–15 秒，请稍候。',
    });
  }
  try {
    const updated = await reassessCredit(taskId, { revision: state.task.revision, reviewRevision: state.task.review_revision ?? 0 });
    if (state.taskId !== taskId) return;
    state.task = { ...state.task, ...updated };
    renderAssessmentCard();
    renderStep3(false);
    const ca = updated.credit_assessment;
    if (ca?.reused) {
      showToast('当前数据无变化，已保持最新 AI 综合评估');
    } else {
      showToast(ca?.mode === 'llm' ? 'AI 综合评估已更新' : '模型暂不可用，已按最新数据完成规则重算');
    }
  } catch (err) {
    showToast(businessError(err, '重新评估失败'));
  } finally {
    state.reassessing = false;
    setAssessModalVisible(false);
    renderAssessmentCard();
  }
}
$('btnReassessCredit')?.addEventListener('click', () => void reassessActiveCredit());
$('btnHideAssessModal')?.addEventListener('click', () => setAssessModalVisible(false));

async function flushPendingEdits() {
  while (reviewSaveInFlight) {
    if (!(await reviewSaveInFlight)) return false;
  }
  const currentSave = savePendingEdits();
  reviewSaveInFlight = currentSave;
  try { return await currentSave; } finally { if (reviewSaveInFlight === currentSave) reviewSaveInFlight = null; }
}
async function savePendingEdits() {
  if (state.saveTimer) {
    clearTimeout(state.saveTimer);
    state.saveTimer = 0;
  }
  if (!state.task || !state.taskId) return false;
  const diff = {};
  for (const [k, v] of Object.entries(state.edits)) {
    if (v !== (state.task.fields?.[k]?.value ?? '')) {
      diff[k] = v;
    }
  }
  if (!Object.keys(diff).length) return true;

  state.saving = true;
  const banner = $('saveStatusBanner');
  if (banner) banner.textContent = '⟳ 正在保存修改并由后端规则引擎重算关联财务比率与初步授信建议…';

  try {
    const updated = await saveReviewFields(state.taskId, {
      revision: state.task.revision,
      reviewRevision: state.task.review_revision ?? 0,
      fields: diff,
    });
    state.task = { ...state.task, ...updated };
    for (const [key, value] of Object.entries(diff)) {
      if (state.edits[key] === value) delete state.edits[key];
    }
    state.saving = false;
    if (banner) {
      banner.textContent = updated.credit_assessment?.changed
        ? `✓ 已保存修订（r${updated.review_revision}），初步授信审查建议与关联指标已实时重算更新！`
        : `✓ 已保存修订（r${updated.review_revision}），关联指标已同步核对。`;
    }
    logEvent(`保存 ${Object.keys(diff).length} 项报告字段修订（复核版本 r${updated.review_revision}）`);
    const savedOrder = state.reviewCursorOrder;
    const ready = state.reviewReadyNext;
    renderStep3(false);
    state.reviewCursorOrder = savedOrder;
    state.reviewReadyNext = ready;
    if (state.activeField) {
      refreshActiveFieldInspectorMeta();
    }
    return true;
  } catch (err) {
    state.saving = false;
    const msg = businessError(err, '自动保存失败');
    if (banner) banner.textContent = `⚠ ${msg}`;
    showToast(msg);
    return false;
  }
}

async function handleTargetedSupplementUpload(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length || !state.taskId || !state.activeField) return;
  const targetField = state.activeField;
  showToast(`正在针对「${fieldLabel(targetField)}」补充上传 ${files.length} 份材料…`);
  try {
    await submitTaskFiles({
      company: state.task.company,
      amountWan: state.task.amount_wan,
      loanType: state.task.loan_type || '普惠小微流动资金贷款',
      files,
      fileTypes: files.map(() => 'auto'),
      appendTaskId: state.taskId,
      reviewField: targetField,
    });
    logEvent(`针对字段「${fieldLabel(targetField)}」补传 ${files.length} 份材料，转入增量识别`);
    goToStage(2);
    await pollOnce(state.taskId);
    startPolling(state.taskId);
  } catch (err) {
    showToast(businessError(err, '补传材料失败'));
  }
}

/* ==================== STEP 04: CONFIRM & REAL STREAMING EXPORT ==================== */
async function handleConfirmAndGenerateReport() {
  if (!state.taskId || !state.task || state.confirming) return;
  const btn = $('btnConfirmGenerate');
  state.confirming = true;
  if (btn) {
    btn.disabled = true;
    btn.textContent = '正在渲染双版本 Word 报告…';
  }

  try {
    const flushed = await flushPendingEdits();
    if (!flushed) throw new Error('修订尚未成功保存，请核对后重试');

    const conflicts = Object.values(state.task.fields || {}).some((field) => field.source === 'conflict');
    const allowIncomplete = !state.task.diligence?.formal_ready || !!state.task.generation_blockers?.length || conflicts;
    if (allowIncomplete) showToast('材料或字段尚未就绪，将按草稿生成报告');
    const res = await confirmReport(state.taskId, {
      revision: state.task.revision,
      reviewRevision: state.task.review_revision ?? 0,
      fields: {},
      allowIncomplete,
    });

    const refreshed = await fetchTaskWorkbench(state.taskId);
    state.task = refreshed;
    state.confirming = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = '确认并生成 Word 报告 →';
    }

    const statusLabel = res.status === 'formal' ? '正式报告' : '草稿';
    logEvent(`生成第 ${res.version} 版${statusLabel}，已填字段 ${res.filled_count}/${res.total_count}`);
    showToast(`✓ 第 ${res.version} 版${statusLabel}已生成，已填字段 ${res.filled_count}/${res.total_count}`);
    await refreshAllTaskLists();
    goToStage(4);
  } catch (err) {
    state.confirming = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = '确认并生成 Word 报告 →';
    }
    showToast(businessError(err, '生成 Word 报告失败'));
  }
}

function renderStep4() {
  const t = state.task;
  if (!t) return;
  const latest = (t.reports || []).at(-1);
  const ver = latest?.version || t.revision || 1;
  const provNotes = latest?.checks?.provenance?.notes ?? Object.values(t.fields || {}).filter((x) => x.value).length;

  const filled = latest?.filled_count ?? Object.values(t.fields || {}).filter((x) => String(x.value || '').trim()).length;
  const total = latest?.total_count ?? Object.keys(t.fields || {}).length;
  const statusLabel = latest?.status === 'formal' ? '正式报告' : latest?.status === 'draft' ? '草稿' : '状态未知';
  if ($('exportVersionBadge')) $('exportVersionBadge').textContent = `第 ${ver} 版 · ${statusLabel} · ${filled}/${total}`;
  if ($('exportStatusLabel')) $('exportStatusLabel').textContent = statusLabel;
  if ($('exportCompanyName')) $('exportCompanyName').textContent = `${t.company || '尽调报告'}.docx`;
  if ($('exportLoanSummary')) $('exportLoanSummary').textContent = `${t.loan_type || '流动资金贷款'} · 申请 ${t.amount_wan} 万元`;
  if ($('exportProvCount')) $('exportProvCount').textContent = `${provNotes} 处`;
  if ($('exportFileCount')) $('exportFileCount').textContent = `${t.files?.length || 0} 份`;
  syncStepNavigationUI();
}

async function runStreamingDownload(url, fallbackName, label) {
  const box = $('downloadProgressBox');
  const txt = $('downloadProgressText');
  const pctEl = $('downloadProgressPct');
  const bar = $('downloadProgressBar');
  if (box) box.classList.remove('hidden');
  if (txt) txt.textContent = `正在从 尽调 后端流式接收${label}…`;
  if (pctEl) pctEl.textContent = '0%';
  if (bar) bar.style.width = '8%';

  try {
    const { blob, filename } = await downloadStreamWithProgress(url, ({ received, total, percent }) => {
      if (pctEl) pctEl.textContent = `${percent}%`;
      if (bar) bar.style.width = `${percent}%`;
      if (txt) {
        txt.textContent = total
          ? `正在接收${label}：${formatBytes(received)} / ${formatBytes(total)}`
          : `已接收${label}：${formatBytes(received)}`;
      }
    });
    const rawName = (filename || fallbackName || '尽调报告.docx')
      .replace(/^report-v\d+-evidence\.json$/i, fallbackName)
      .replace(/[_\-]v\d+(?=\.[^.]+$)/i, '');
    const finalName = rawName;
    triggerBrowserDownload(blob, finalName);
    logEvent(`已下载「${finalName}」（${formatBytes(blob.size)}）`);
    showToast(`✓ 下载完成：${finalName}`);
  } catch (err) {
    showToast(businessError(err, '下载失败'));
  } finally {
    setTimeout(() => box?.classList.add('hidden'), 1800);
  }
}

function resetToNewDossier(scrollUp = true) {
  closeFileReview();
  stopPolling();
  state.taskId = '';
  state.task = null;
  state.templateLayout = null;
  state.pendingUploads = [];
  state.edits = {};
  state.activeField = '';
  state.selectedFileId = '';
  state.company = '';
  state.amountWan = '150';
  state.loanType = '普惠小微流动资金贷款';
  if ($('companyInput')) $('companyInput').value = '';
  if ($('amountInput')) $('amountInput').value = '150';
  if ($('amountRange')) $('amountRange').value = '150';
  syncStep1Preview();
  goToStage(1, scrollUp);
}

function toggleDrawer(open) {
  if (!open) {
    state.confirmPurgeTid = '';
    state.confirmPurgeAll = false;
  }
  $('drawerBackdrop')?.classList.toggle('hidden', !open);
  $('dossierDrawer')?.classList.toggle('hidden', !open);
  if (open) void refreshAllTaskLists();
}

async function runQuickEndToEndSample() {
  try {
    stopPolling();
    resetToNewDossier(false);
    const sample = await fetchSyntheticSamples();
    state.company = sample.company;
    state.amountWan = String(sample.amountWan);
    state.loanType = sample.loanType;
    if ($('companyInput')) $('companyInput').value = state.company;
    if ($('amountInput')) $('amountInput').value = state.amountWan;
    syncStep1Preview();

    state.pendingUploads = sample.entries.map((e, i) => ({
      uid: `sample-${Date.now()}-${i}`,
      file: e.file,
      typeId: e.typeId,
    }));
    goToStage(2, true);
    showToast('已装填 4 份合成测试材料，正在提交至 尽调 后端实跑解析…');
    await handleUploadAndStart();
  } catch (err) {
    showToast(businessError(err, '快速实跑启动失败'));
  }
}

/* ==================== IN-PAGE QUICKLOOK ORIGINAL DOCUMENT MODAL ==================== */
const qlState = {
  open: false,
  context: 'step3', // 'step3' | 'step2'
  mode: 'evidence', // 'evidence' | 'original'
  zoom: 1,
  rotation: 0,
  title: '',
  badge: '原件审阅',
  meta: '',
  originalUrl: '',
  filenameHint: '',
  preview: null,
  quote: '',
  canAdopt: false,
  step2File: null,
};

function closeQuickLookModal() {
  qlState.open = false;
  $('docQuickLookModal')?.classList.add('hidden');
  document.body.style.overflow = fileReviewState.open ? 'hidden' : '';
  if (fileReviewState.open) $('fileReviewClose')?.focus();
}

function updateQuickLookZoomTransform() {
  const pctEl = $('qlZoomReset');
  if (pctEl) pctEl.textContent = `${Math.round(qlState.zoom * 100)}%`;
  const box = document.querySelector('#qlStage .ql-canvas-box');
  const stage = $('qlStage');
  if (!box || !stage) return;
  const baseWidthPct = Math.round(qlState.zoom * 100);
  box.style.width = `min(${Math.round(920 * qlState.zoom)}px, ${Math.max(60, baseWidthPct)}%)`;
  const imgInner = box.querySelector('.ql-rotatable');
  if (imgInner) {
    imgInner.style.transform = qlState.rotation ? `rotate(${qlState.rotation}deg)` : '';
  }
  stage.classList.toggle('is-pannable', qlState.zoom > 1.05);
}

function parseCsvToTableHtml(csvText = '') {
  const lines = String(csvText || '')
    .split(/\r?\n/)
    .filter((l) => l.trim().length > 0)
    .slice(0, 200);
  if (!lines.length) return `<div class="ev-empty-note">文件内容为空</div>`;
  const rows = lines.map((line) => line.split(','));
  const body = rows
    .map((cols, idx) => {
      const tag = idx === 0 ? 'th' : 'td';
      return `<tr>${cols.map((c) => `<${tag}>${escapeHtml(c)}</${tag}>`).join('')}</tr>`;
    })
    .join('');
  return `<div class="ql-doc-paper"><table class="ql-wide-sheet"><tbody>${body}</tbody></table></div>`;
}

function buildEvidenceRichStageHtml(preview) {
  if (!preview) {
    return `<div class="ql-loading">暂无可视化预览片段</div>`;
  }
  if (preview.kind === 'image' && preview.image) {
    const boxesHtml = (preview.boxes || [])
      .map(([x, y, w, h]) => {
        const left = (x * 100).toFixed(2);
        const top = (y * 100).toFixed(2);
        const width = Math.max(1.2, w * 100).toFixed(2);
        const height = Math.max(1.4, h * 100).toFixed(2);
        return `<span class="ev-hl-box" style="left:${left}%;top:${top}%;width:${width}%;height:${height}%"></span>`;
      })
      .join('');
    return `
      <div class="ql-canvas-box" id="qlCanvasBox">
        <div class="ev-img-inner ql-rotatable" style="transition: transform 0.2s ease;">
          <img src="${preview.image}" alt="${escapeHtml(qlState.title)}" />
          ${boxesHtml}
        </div>
      </div>
    `;
  }
  if (preview.kind === 'sheet' && Array.isArray(preview.sheets)) {
    return preview.sheets.map(sheet => buildEvidenceRichStageHtml({kind: 'sheet', ...sheet}) + (sheet.truncated ? '<p class="ql-loading">预览仅显示前 500 行、40 列，请下载原件查看全部内容。</p>' : '')).join('');
  }
  if (preview.kind === 'sheet' && Array.isArray(preview.rows)) {
    const startRow = preview.start_row || 1;
    const rowsHtml = preview.rows
      .map((r, idx) => {
        const cells = r
          .map((c) => `<td>${highlightTextHtml(String(c ?? ''), preview.needles || [])}</td>`)
          .join('');
        return `<tr><th class="mono">${startRow + idx}</th>${cells}</tr>`;
      })
      .join('');
    return `
      <div class="ql-doc-paper">
        <div style="font-size:12px;color:#64748b;margin-bottom:10px;" class="mono">工作表：${escapeHtml(preview.sheet || 'Sheet1')}</div>
        <div style="overflow-x:auto;"><table class="ql-wide-sheet"><tbody>${rowsHtml}</tbody></table></div>
      </div>
    `;
  }
  if (preview.kind === 'document' && Array.isArray(preview.blocks)) {
    const htmlParts = [];
    for (const b of preview.blocks) {
      if (b.kind === 'p') {
        const txt = (b.parts || []).map((pt) => pt.text || '').join('').trim();
        if (txt) htmlParts.push(`<p style="margin:8px 0;line-height:1.75;font-size:14px;">${highlightTextHtml(txt, preview.needles || [])}</p>`);
      } else if (b.kind === 'table') {
        const tRows = (b.rows || [])
          .map((row) => {
            const tds = (row || [])
              .map((cell) => {
                const cText = (cell.blocks || [])
                  .map((sb) => (sb.parts || []).map((pt) => pt.text || '').join('').trim())
                  .filter(Boolean)
                  .join('<br/>');
                return `<td ${cell.span > 1 ? `colspan="${cell.span}"` : ''} ${cell.rowspan > 1 ? `rowspan="${cell.rowspan}"` : ''}>${highlightTextHtml(cText, preview.needles || [])}</td>`;
              })
              .join('');
            return `<tr>${tds}</tr>`;
          })
          .join('');
        htmlParts.push(`<div style="overflow-x:auto;margin:12px 0;"><table class="ql-wide-sheet"><tbody>${tRows}</tbody></table></div>`);
      }
    }
    return `<div class="ql-doc-paper">${htmlParts.join('') || '<p>暂无正文内容</p>'}</div>`;
  }
  if (preview.text) {
    return `<div class="ql-doc-paper"><pre style="margin:0;white-space:pre-wrap;word-break:break-word;font-size:13.5px;line-height:1.7;">${highlightTextHtml(preview.text, preview.needles || [])}</pre></div>`;
  }
  return `<div class="ql-loading">${escapeHtml(preview.message || '该格式暂不支持高亮切片，请切换至「完整原件全文」查看')}</div>`;
}

async function renderQuickLookModal() {
  const modal = $('docQuickLookModal');
  const stage = $('qlStage');
  const modeSwitch = $('qlModeSwitch');
  const pageNav = $('qlPageNav');
  const zoomBar = $('qlZoomBar');
  const footer = $('qlFooter');
  const adoptBtn = $('qlAdoptBtn');
  if (!modal || !stage) return;

  modal.classList.remove('hidden');
  $('qlDownloadBtn')?.classList.remove('is-highlighted');
  if ($('qlDownloadBtn')) $('qlDownloadBtn').disabled = !qlState.originalUrl;
  document.body.style.overflow = 'hidden';

  if ($('qlBadge')) $('qlBadge').textContent = qlState.badge;
  if ($('qlTitle')) $('qlTitle').textContent = qlState.title || '原件高清审阅';
  if ($('qlMeta')) $('qlMeta').textContent = qlState.meta || '';

  // Toggle segmented switch if both evidence slice and full original exist
  const hasBothModes = Boolean(qlState.preview && qlState.originalUrl);
  if (modeSwitch) {
    modeSwitch.classList.toggle('hidden', !hasBothModes);
    modeSwitch.querySelectorAll('[data-ql-mode]').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.qlMode === qlState.mode);
    });
  }

  // Footer quote & one-click adopt
  if (footer) {
    if (qlState.context === 'step3' && qlState.quote) {
      footer.classList.remove('hidden');
      if ($('qlQuoteBody')) {
        const needles = qlState.preview?.needles || [qlState.quote];
        $('qlQuoteBody').innerHTML = highlightTextHtml(qlState.quote, needles);
      }
      if (adoptBtn) adoptBtn.classList.toggle('hidden', !qlState.canAdopt);
    } else {
      footer.classList.add('hidden');
    }
  }

  // Mode A: Evidence highlighted view (from Step 03)
  if (qlState.mode === 'evidence' && qlState.preview) {
    stage.classList.remove('is-pdf-mode');
    const pv = qlState.preview;
    const isImg = pv.kind === 'image' && Boolean(pv.image);
    const hasPages = Boolean(pv.pages && pv.pages > 1);

    if (pageNav) {
      pageNav.classList.toggle('hidden', !hasPages);
      if (hasPages) {
        const cur = pv.page || 1;
        if ($('qlPageLabel')) $('qlPageLabel').textContent = `第 ${cur} / ${pv.pages} 页`;
        if ($('qlPrevPage')) $('qlPrevPage').disabled = cur <= 1;
        if ($('qlNextPage')) $('qlNextPage').disabled = cur >= pv.pages;
      }
    }
    if (zoomBar) zoomBar.classList.toggle('hidden', !isImg);

    stage.innerHTML = buildEvidenceRichStageHtml(pv);
    if (isImg) updateQuickLookZoomTransform();
    return;
  }

  // Mode B: Full Original File view (PDF native reader, high-res image, CSV/TXT, or structured fallback)
  if (pageNav) pageNav.classList.add('hidden');
  if (zoomBar) zoomBar.classList.add('hidden');
  stage.classList.remove('is-pdf-mode');

  if (!qlState.originalUrl) {
    stage.innerHTML = `<div class="ql-loading">未找到原件访问路径</div>`;
    return;
  }

  stage.innerHTML = `<div class="ql-loading">正在加载高清原件内容…</div>`;
  try {
    const entry = await fetchOriginalBlob(qlState.originalUrl, qlState.filenameHint);
    if (!qlState.open) return;

    if (entry.mime === 'application/pdf' || entry.ext === 'pdf') {
      stage.classList.add('is-pdf-frame-host', 'is-pdf-mode');
      const targetPg = qlState.preview?.page || 1;
      stage.innerHTML = `<iframe class="ql-pdf-frame" src="${entry.blobUrl}#page=${targetPg}&view=FitH" title="${escapeHtml(qlState.title)}"></iframe>`;
      return;
    }

    if (entry.mime.startsWith('image/')) {
      if (zoomBar) zoomBar.classList.remove('hidden');
      stage.innerHTML = `
        <div class="ql-canvas-box" id="qlCanvasBox">
          <div class="ev-img-inner ql-rotatable" style="transition: transform 0.2s ease;">
            <img src="${entry.blobUrl}" alt="${escapeHtml(qlState.title)}" />
          </div>
        </div>
      `;
      updateQuickLookZoomTransform();
      return;
    }

    if (entry.ext === 'csv' || entry.mime.startsWith('text/csv')) {
      const txt = await entry.blob.text();
      stage.innerHTML = parseCsvToTableHtml(txt);
      return;
    }

    if (entry.mime.startsWith('text/') || ['txt', 'md', 'json'].includes(entry.ext)) {
      const txt = await entry.blob.text();
      stage.innerHTML = `<div class="ql-doc-paper"><pre style="margin:0;white-space:pre-wrap;word-break:break-word;font-size:13.5px;line-height:1.7;">${escapeHtml(txt.slice(0, 60000))}</pre></div>`;
      return;
    }

    const pv = qlState.step2File && state.taskId ? await fetchFilePreview(state.taskId, qlState.step2File.id) : qlState.preview;
    if (!qlState.open) return;
    if (pv && ['document', 'sheet'].includes(pv.kind)) stage.innerHTML = buildEvidenceRichStageHtml(pv);
    else {
      stage.innerHTML = `<div class="ql-loading">${escapeHtml(pv?.message || '该格式暂不支持在线预览，请下载原件查看。')}<br>请点击右上角「↓ 下载原件」</div>`;
      $('qlDownloadBtn')?.classList.add('is-highlighted');
    }

  } catch (err) {
    stage.innerHTML = `<div class="ql-loading">⚠ ${escapeHtml(businessError(err, '原件加载异常'))}</div>`;
  }
}

async function openQuickLookFromStep3() {
  const src = state.fieldSources[state.activeSourceIdx];
  const pv = state.activePreview;
  if (!src && !pv) return;

  const fObj = state.task?.fields?.[state.activeField];
  const isReadonly = state.activeField === '__credit_assessment' || Boolean(fObj?.readonly);

  qlState.open = true;
  qlState.context = 'step3';
  qlState.mode = pv ? 'evidence' : 'original';
  qlState.zoom = 1;
  qlState.rotation = 0;
  qlState.badge = '原件溯源审阅';
  qlState.title = src?.name || pv?.name || '关联原始材料';
  const pgInfo = pv?.page ? (pv.pages ? `第 ${pv.page} / ${pv.pages} 页` : `第 ${pv.page} 页`) : src?.locator || '';
  qlState.meta = [`核对字段：${fieldLabel(state.activeField)}`, pgInfo].filter(Boolean).join(' · ');
  qlState.originalUrl = pv?.original_url || (src?.file_id && state.taskId ? `/api/v2/tasks/${encodeURIComponent(state.taskId)}/files/${encodeURIComponent(src.file_id)}/original` : '');
  qlState.filenameHint = src?.name || '';
  qlState.preview = pv;
  qlState.quote = pv?.quote || src?.quote || src?.value || '';
  qlState.canAdopt = canAdoptCurrentSource(src);
  qlState.step2File = null;

  await renderQuickLookModal();
}

async function openQuickLookFromStep2(fileId) {
  if (!state.taskId || !fileId) return;
  const file = (state.task?.files || []).find((f) => f.id === fileId);
  if (!file) return;

  const typeName = file.extraction?.name || file.extraction_summary?.name || '原始尽调材料';
  qlState.open = true;
  qlState.context = 'step2';
  qlState.mode = 'original';
  qlState.zoom = 1;
  qlState.rotation = 0;
  qlState.badge = typeName;
  qlState.title = file.display_name || displayFileName(file.name);
  qlState.meta = `${formatBytes(file.size_bytes || 0)}${file.actual_seconds != null ? ` · 识别耗时 ${formatDuration(file.actual_seconds)}` : ''}`;
  qlState.originalUrl = `/api/v2/tasks/${encodeURIComponent(state.taskId)}/files/${encodeURIComponent(file.id)}/original`;
  qlState.filenameHint = file.name || '';
  qlState.preview = null;
  qlState.quote = '';
  qlState.canAdopt = false;
  qlState.step2File = file;

  await renderQuickLookModal();
}

async function flipQuickLookPage(delta) {
  if (!qlState.open || qlState.mode !== 'evidence' || !qlState.preview?.pages) return;
  const cur = qlState.preview.page || 1;
  const nextPg = Math.max(1, Math.min(qlState.preview.pages, cur + delta));
  if (nextPg === cur) return;
  await selectFieldSourceTab(state.activeSourceIdx, nextPg);
  qlState.preview = state.activePreview;
  const pgInfo = qlState.preview?.page
    ? `第 ${qlState.preview.page} / ${qlState.preview.pages} 页`
    : '';
  qlState.meta = [`核对字段：${fieldLabel(state.activeField)}`, pgInfo].filter(Boolean).join(' · ');
  qlState.quote = qlState.preview?.quote || qlState.quote;
  await renderQuickLookModal();
}

/* ==================== EVENT BINDINGS & BOOTSTRAP ==================== */
function bindEvents() {
  $('queueAmberBtn')?.addEventListener('click', () => openFileReview('amber'));
  $('queueFailedBtn')?.addEventListener('click', () => openFileReview('failed'));
  $('fileReviewClose')?.addEventListener('click', closeFileReview);
  $('fileReviewBackdrop')?.addEventListener('click', closeFileReview);
  $('fileReviewList')?.addEventListener('click', event => void handleFileReviewAction(event));
  document.querySelectorAll('[data-review-tab]').forEach(btn => btn.addEventListener('click', () => {
    fileReviewState.tab = btn.dataset.reviewTab;
    renderFileReview();
  }));
  $('qlDownloadBtn')?.addEventListener('click', async () => {
    try { const entry = await fetchOriginalBlob(qlState.originalUrl, qlState.filenameHint); triggerBrowserDownload(entry.blob, entry.rawName); }
    catch (err) { showToast(businessError(err, '下载原件失败')); }
  });
  // Hero & Nav actions
  $('btnStartUncovering')?.addEventListener('click', (e) => {
    e.preventDefault();
    startCreatingCustomerDossier();
  });
  $('btnMobileStart')?.addEventListener('click', () => {
    $('mobileOverlay')?.setAttribute('aria-hidden', 'true');
    $('mobileOverlay')?.classList.remove('open');
    startCreatingCustomerDossier();
  });
  $('btnMobileDrawer')?.addEventListener('click', () => {
    $('mobileOverlay')?.classList.remove('open');
    toggleDrawer(true);
  });
  $('btnMobileQuickDemo')?.addEventListener('click', () => {
    $('mobileOverlay')?.classList.remove('open');
    void runQuickEndToEndSample();
  });
  $('btnScrollHint')?.addEventListener('click', () => {
    scrollToWorkbenchSection({ focusCompany: false });
  });
  document.querySelectorAll('[data-nav="hero"]').forEach((btn) => {
    btn.addEventListener('click', () => {
      $('mobileOverlay')?.classList.remove('open');
      window.scrollTo({ top: 0, behavior: 'smooth' });
    });
  });
  document.querySelectorAll('[data-step]').forEach((btn) => {
    btn.addEventListener('click', () => {
      $('mobileOverlay')?.classList.remove('open');
      goToStage(Number(btn.dataset.step), true);
    });
  });

  // Mobile menu
  $('btnMobileMenu')?.addEventListener('click', () => {
    $('mobileOverlay')?.classList.toggle('open');
  });
  $('mobileBackdrop')?.addEventListener('click', () => {
    $('mobileOverlay')?.classList.remove('open');
  });

  // Drawer
  $('btnDrawerOpen')?.addEventListener('click', () => toggleDrawer(true));
  $('btnContextSwitch')?.addEventListener('click', () => toggleDrawer(true));
  $('btnDrawerClose')?.addEventListener('click', () => toggleDrawer(false));
  $('drawerBackdrop')?.addEventListener('click', () => toggleDrawer(false));
  document.querySelectorAll('.wb-dtab').forEach((tab) => {
    tab.addEventListener('click', () => {
      state.drawerTab = tab.dataset.dtab || 'active';
      state.confirmPurgeTid = '';
      state.confirmPurgeAll = false;
      document.querySelectorAll('.wb-dtab').forEach((t) => t.classList.toggle('active', t === tab));
      renderDrawerList();
    });
  });

  // Top quick live run button & backend status badge retry
  $('btnQuickDemo')?.addEventListener('click', () => void runQuickEndToEndSample());
  $('backendStatusPill')?.addEventListener('click', () => void bootstrapBackendConnection());

  // Step 1 inputs
  $('companyInput')?.addEventListener('input', (e) => {
    state.company = e.target.value;
    syncStep1Preview();
  });
  $('amountInput')?.addEventListener('input', (e) => {
    state.amountWan = e.target.value;
    if ($('amountRange') && Number(e.target.value) >= 10 && Number(e.target.value) <= 1000) {
      $('amountRange').value = e.target.value;
    }
    syncStep1Preview();
  });
  $('amountRange')?.addEventListener('input', (e) => {
    state.amountWan = e.target.value;
    if ($('amountInput')) $('amountInput').value = e.target.value;
    syncStep1Preview();
  });
  document.querySelectorAll('.wb-preset').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.amountWan = btn.dataset.amt;
      if ($('amountInput')) $('amountInput').value = state.amountWan;
      if ($('amountRange')) $('amountRange').value = state.amountWan;
      syncStep1Preview();
    });
  });
  document.querySelectorAll('.wb-loan-card').forEach((card) => {
    card.addEventListener('click', () => {
      state.loanType = card.dataset.loan;
      syncStep1Preview();
    });
  });
  $('btnFillSampleStep1')?.addEventListener('click', () => {
    state.company = '赣州竹海生态新材料有限公司';
    state.amountWan = '150';
    state.loanType = '普惠小微流动资金贷款';
    if ($('companyInput')) $('companyInput').value = state.company;
    if ($('amountInput')) $('amountInput').value = state.amountWan;
    if ($('amountRange')) $('amountRange').value = state.amountWan;
    syncStep1Preview();
    showToast('已填入建档要素，可点击下一步上传材料');
  });
  $('step1Form')?.addEventListener('submit', (e) => {
    e.preventDefault();
    const tier = matchTemplateTier(state.amountWan, state.loanType);
    if (state.company.trim().length < 2) {
      showToast('请输入至少 2 个字符的客户全称');
      $('companyInput')?.focus();
      return;
    }
    if (!Number.isFinite(Number(state.amountWan)) || Number(state.amountWan) <= 0 || Number(state.amountWan) > 1000) {
      showToast('申请金额须在 0 ~ 1,000 万元之间');
      $('amountInput')?.focus();
      return;
    }
    if (!tier.supported) {
      showToast(tier.title);
      return;
    }
    // If switching to a brand new company while an old task was loaded, reset task context cleanly
    if (state.task && state.task.company !== state.company.trim()) {
      state.taskId = '';
      state.task = null;
      state.templateLayout = null;
      state.edits = {};
    }
    logEvent(`完成客户立档录入：${state.company.trim()}（${state.amountWan} 万元 · ${state.loanType}）`);
    goToStage(2, true);
  });

  // Step 2 upload & sample actions
  $('btnBackStep1')?.addEventListener('click', () => goToStage(1, true));
  $('btnGoStep3')?.addEventListener('click', () => goToStage(3, true));
  $('btnSubmitMaterials')?.addEventListener('click', () => void handleUploadAndStart());
  $('btnAddSampleFiles')?.addEventListener('click', async () => {
    try {
      const sample = await fetchSyntheticSamples();
      if (!state.company.trim()) {
        state.company = sample.company;
        state.amountWan = String(sample.amountWan);
        state.loanType = sample.loanType;
        if ($('companyInput')) $('companyInput').value = state.company;
        if ($('amountInput')) $('amountInput').value = state.amountWan;
        syncStep1Preview();
      }
      addPendingFiles(
        sample.entries.map((e) => e.file),
        sample.entries.map((e) => e.typeId),
      );
      showToast('已加入 4 份真实可解析测试小样本，点击「上传并开始处理」即可送交 尽调 后端');
    } catch (err) {
      showToast(businessError(err));
    }
  });

  const fileInput = $('hiddenFileInput');
  const dropzone = $('fileDropzone');
  fileInput?.addEventListener('change', () => {
    if (fileInput.files?.length) addPendingFiles(fileInput.files);
    fileInput.value = '';
  });
  if (dropzone) {
    ['dragenter', 'dragover'].forEach((evName) =>
      dropzone.addEventListener(evName, (e) => {
        e.preventDefault();
        dropzone.classList.add('dragover');
      }),
    );
    ['dragleave', 'drop'].forEach((evName) =>
      dropzone.addEventListener(evName, (e) => {
        e.preventDefault();
        dropzone.classList.remove('dragover');
      }),
    );
    dropzone.addEventListener('drop', (e) => {
      if (e.dataTransfer?.files?.length) addPendingFiles(e.dataTransfer.files);
    });
  }

  // Step 3 filters, search, editing, targeted upload, confirm
  $('btnBackStep2')?.addEventListener('click', () => goToStage(2, true));
  $('btnConfirmGenerate')?.addEventListener('click', () => void handleConfirmAndGenerateReport());

  document.querySelectorAll('.wb-fpill').forEach((pill) => {
    pill.addEventListener('click', () => void setReviewFilter(pill.dataset.filter || 'all'));
  });
  $('evQueueSelect')?.addEventListener('change', (e) => void setReviewFilter(e.target.value));
  $('btnPrevQueue')?.addEventListener('click', () => void moveReviewQueue(-1));
  $('btnNextQueue')?.addEventListener('click', () => void moveReviewQueue(1));
  $('btnPrevQueueField')?.addEventListener('click', () => void moveReviewQueue(-1));
  $('btnNextQueueField')?.addEventListener('click', () => void moveReviewQueue(1));
  const scrollBackToTop = () => {
    const section = $('workbenchSection');
    const navH = Math.max(56, ($('fixedNav')?.offsetHeight || 72) - 6);
    const wbTop = section ? Math.max(0, Math.round(section.getBoundingClientRect().top + window.scrollY - navH)) : 0;
    const targetTop = section && window.scrollY > wbTop + 120 ? wbTop : 0;
    try {
      window.scrollTo({ top: targetTop, behavior: 'smooth' });
    } catch {
      window.scrollTo(0, targetTop);
    }
    $('evidenceInspector')?.scrollTo({ top: 0, behavior: 'smooth' });
  };
  $('btnBackTopQueue')?.addEventListener('click', scrollBackToTop);
  $('btnFloatingBackTop')?.addEventListener('click', scrollBackToTop);
  const syncFloatingBackTop = () => {
    const btn = $('btnFloatingBackTop');
    if (!btn) return;
    const section = $('workbenchSection');
    const navH = Math.max(56, ($('fixedNav')?.offsetHeight || 72) - 6);
    const wbTop = section ? Math.max(0, Math.round(section.getBoundingClientRect().top + window.scrollY - navH)) : 0;
    btn.classList.toggle('is-visible', window.scrollY > wbTop + 360);
  };
  window.addEventListener('scroll', syncFloatingBackTop, { passive: true });
  syncFloatingBackTop();
  window.addEventListener('keydown', (e) => {
    if (state.stage !== 3 || qlState.open || fileReviewState.open || e.isComposing) return;
    if ((e.metaKey || e.ctrlKey) && !e.altKey && e.key === 'Enter' && e.target === $('evEditInput')) {
      e.preventDefault(); void moveReviewQueue(1);
    } else if (e.altKey && !e.metaKey && !e.ctrlKey && (e.key === 'ArrowRight' || e.key === 'ArrowLeft')) {
      e.preventDefault(); void moveReviewQueue(e.key === 'ArrowRight' ? 1 : -1);
    }
  });

  $('fieldSearchInput')?.addEventListener('input', (e) => {
    state.searchQuery = e.target.value;
    renderStep3(false);
    if (state.searchQuery.trim().length >= 2) {
      const hit = document.querySelector('#reportTablesContainer .wb-word-field.is-search-hit');
      hit?.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  });

  $('evEditInput')?.addEventListener('input', (e) => {
    if (!state.activeField || !state.task) return;
    state.edits[state.activeField] = e.target.value;
    // Update visible button text inline immediately without re-rendering whole table or jumping viewport
    const activeBtn = document.querySelector(
      `#reportTablesContainer .wb-word-field[data-field="${CSS.escape(state.activeField)}"]`,
    );
    if (activeBtn) {
      const span = activeBtn.querySelector('span:first-child');
      if (span) {
        span.textContent = e.target.value.trim() || `[待填：${fieldLabel(state.activeField)}]`;
        span.className = e.target.value.trim() ? 'wb-field-val-text' : 'wb-field-placeholder';
      }
    }
    syncReviewFilterCounts();
    refreshActiveFieldInspectorMeta();
    renderAssessmentCard();
    scheduleDebouncedSave();
  });

  $('evSourceSelect')?.addEventListener('change', (e) => {
    const idx = Number(e.target.value);
    if (Number.isFinite(idx)) void selectFieldSourceTab(idx);
  });
  $('btnQuickAdoptTop')?.addEventListener('click', () => adoptSelectedSourceValue());
  $('btnAdoptCurrentSource')?.addEventListener('click', () => adoptSelectedSourceValue());

  $('btnTargetedUpload')?.addEventListener('click', () => {
    if (!state.taskId || !state.activeField) {
      showToast('请先在左侧调查表中选中一个需要补充证据的栏位');
      return;
    }
    $('targetedFileInput')?.click();
  });
  $('targetedFileInput')?.addEventListener('change', (e) => {
    const input = e.target;
    if (input.files?.length) void handleTargetedSupplementUpload(input.files);
    input.value = '';
  });

  // Step 4 exports
  $('btnExportProvenance')?.addEventListener('click', () => {
    if (!state.taskId || !state.task) return;
    const ver = state.task.reports?.at(-1)?.version || state.task.revision || 1;
    void runStreamingDownload(
      `/api/v2/tasks/${encodeURIComponent(state.taskId)}/reports/${ver}?variant=source`,
      `${state.task.company}_溯源版.docx`,
      '溯源核对版 Word 报告',
    );
  });
  $('btnExportClean')?.addEventListener('click', () => {
    if (!state.taskId || !state.task) return;
    const ver = state.task.reports?.at(-1)?.version || state.task.revision || 1;
    void runStreamingDownload(
      `/api/v2/tasks/${encodeURIComponent(state.taskId)}/reports/${ver}?variant=clean`,
      `${state.task.company}.docx`,
      '纯净业务版 Word 报告',
    );
  });
  $('btnExportBundle')?.addEventListener('click', () => {
    if (!state.taskId || !state.task) return;
    const ver = state.task.reports?.at(-1)?.version || state.task.revision || 1;
    void runStreamingDownload(
      `/api/v2/tasks/${encodeURIComponent(state.taskId)}/reports/${ver}/bundle`,
      `${state.task.company}_尽调报告及原始资料.zip`,
      '双版本报告及原件完整资料包',
    );
  });
  $('btnExportJson')?.addEventListener('click', () => {
    if (!state.taskId || !state.task) return;
    const ver = state.task.reports?.at(-1)?.version || state.task.revision || 1;
    void runStreamingDownload(
      `/api/v2/tasks/${encodeURIComponent(state.taskId)}/reports/${ver}/evidence`,
      `${state.task.company}_证据与复核记录.json`,
      '证据快照 JSON',
    );
  });
  $('btnBackToReview')?.addEventListener('click', () => goToStage(3, true));
  $('btnStartNewDossier')?.addEventListener('click', () => resetToNewDossier(true));

  // Event timeline rail
  $('btnToggleRail')?.addEventListener('click', () => {
    const list = $('railList');
    const btn = $('btnToggleRail');
    if (!list || !btn) return;
    const hidden = list.classList.toggle('hidden');
    btn.setAttribute('aria-expanded', String(!hidden));
  });

  // Step 2 single-file QuickLook button
  $('spotOriginalLink')?.addEventListener('click', () => {
    const fid = $('spotOriginalLink')?.dataset.fid || state.selectedFileId;
    if (fid) void openQuickLookFromStep2(fid);
  });

  // QuickLook Modal controls, zoom, rotate, drag-to-pan & keyboard shortcuts
  $('qlCloseBtn')?.addEventListener('click', () => closeQuickLookModal());
  $('qlBackdrop')?.addEventListener('click', () => closeQuickLookModal());
  document.querySelectorAll('#qlModeSwitch [data-ql-mode]').forEach((btn) => {
    btn.addEventListener('click', () => {
      qlState.mode = btn.dataset.qlMode || 'evidence';
      qlState.zoom = 1;
      qlState.rotation = 0;
      void renderQuickLookModal();
    });
  });
  $('qlPrevPage')?.addEventListener('click', () => void flipQuickLookPage(-1));
  $('qlNextPage')?.addEventListener('click', () => void flipQuickLookPage(1));
  $('qlZoomIn')?.addEventListener('click', () => {
    qlState.zoom = Math.min(3.5, Number((qlState.zoom + 0.25).toFixed(2)));
    updateQuickLookZoomTransform();
  });
  $('qlZoomOut')?.addEventListener('click', () => {
    qlState.zoom = Math.max(0.5, Number((qlState.zoom - 0.25).toFixed(2)));
    updateQuickLookZoomTransform();
  });
  $('qlZoomReset')?.addEventListener('click', () => {
    qlState.zoom = 1;
    qlState.rotation = 0;
    updateQuickLookZoomTransform();
  });
  $('qlRotateBtn')?.addEventListener('click', () => {
    qlState.rotation = (qlState.rotation + 90) % 360;
    updateQuickLookZoomTransform();
  });
  $('qlAdoptBtn')?.addEventListener('click', () => {
    adoptSelectedSourceValue();
    closeQuickLookModal();
  });

  // Double-click image in QuickLook to toggle 100% <-> 200%, Ctrl/Cmd+Wheel to zoom, drag to pan
  const qlStage = $('qlStage');
  if (qlStage) {
    qlStage.addEventListener('dblclick', (e) => {
      if (!e.target.closest('.ql-canvas-box')) return;
      qlState.zoom = qlState.zoom > 1.2 ? 1 : 2;
      updateQuickLookZoomTransform();
    });
    qlStage.addEventListener(
      'wheel',
      (e) => {
        if (!qlState.open || (!e.ctrlKey && !e.metaKey)) return;
        if (!qlStage.querySelector('.ql-canvas-box')) return;
        e.preventDefault();
        const delta = e.deltaY < 0 ? 0.18 : -0.18;
        qlState.zoom = Math.min(3.5, Math.max(0.5, Number((qlState.zoom + delta).toFixed(2))));
        updateQuickLookZoomTransform();
      },
      { passive: false },
    );

    let panning = false;
    let panStartX = 0;
    let panStartY = 0;
    let startScrollLeft = 0;
    let startScrollTop = 0;
    qlStage.addEventListener('mousedown', (e) => {
      if (qlState.zoom <= 1.05 || !e.target.closest('.ql-canvas-box')) return;
      panning = true;
      panStartX = e.clientX;
      panStartY = e.clientY;
      startScrollLeft = qlStage.scrollLeft;
      startScrollTop = qlStage.scrollTop;
      qlStage.classList.add('is-panning');
    });
    window.addEventListener('mousemove', (e) => {
      if (!panning) return;
      qlStage.scrollLeft = startScrollLeft - (e.clientX - panStartX);
      qlStage.scrollTop = startScrollTop - (e.clientY - panStartY);
    });
    window.addEventListener('mouseup', () => {
      if (panning) {
        panning = false;
        qlStage.classList.remove('is-panning');
      }
    });
  }

  window.addEventListener('keydown', (e) => {
    if (!qlState.open) {
      if (fileReviewState.open && e.key === 'Escape') { e.preventDefault(); closeFileReview(); }
      else if (fileReviewState.open && e.key === 'Tab') {
        const buttons = [...document.querySelectorAll('#fileReviewModal button:not([disabled]):not([tabindex="-1"])')];
        if (buttons.length && (e.shiftKey ? document.activeElement === buttons[0] : document.activeElement === buttons[buttons.length - 1])) {
          e.preventDefault(); (e.shiftKey ? buttons[buttons.length - 1] : buttons[0]).focus();
        }
      }
      return;
    }
    if (e.key === 'Escape') {
      e.preventDefault();
      closeQuickLookModal();
    } else if (e.key === 'ArrowLeft') {
      void flipQuickLookPage(-1);
    } else if (e.key === 'ArrowRight') {
      void flipQuickLookPage(1);
    }
  });
}

async function bootstrapBackendConnection() {
  try {
    await ensureSession();
    const meta = await fetchMaterialTypes();
    state.backendInfo = {
      profile: meta.profile || 'local',
      model: meta.model || 'qwen3.8-omni-flash',
      maxTaskFiles: meta.max_task_files || 200,
    };
    if (state.backendInfo.profile === 'intranet') {
      for (const id of ['btnQuickDemo', 'btnMobileQuickDemo', 'btnLoadSample', 'btnFillSampleStep1', 'btnAddSampleFiles']) {
        const button = $(id);
        if (button) button.hidden = true;
      }
    }
    if ($('previewMaxFiles')) $('previewMaxFiles').textContent = `最多 ${state.backendInfo.maxTaskFiles} 份`;
    if ($('dropMaxFiles')) $('dropMaxFiles').textContent = String(state.backendInfo.maxTaskFiles);
    updateBackendBadge(true, `${state.backendInfo.model}`);
    await refreshAllTaskLists();
    logEvent(`已直连 尽调 真实尽调后端（模型：${state.backendInfo.model}，已有档案 ${state.activeDossiers.length} 份）`);
  } catch (err) {
    updateBackendBadge(false, businessError(err));
    logEvent(`后端连接异常：${businessError(err)}`);
  }
}

function init() {
  if ($('amountInput')) $('amountInput').value = state.amountWan;
  if ($('amountRange')) $('amountRange').value = state.amountWan;
  bindEvents();
  syncStep1Preview();
  logEvent('工作台前端已就绪，正在握手 尽调 尽调服务…');
  void bootstrapBackendConnection();
}

init();
