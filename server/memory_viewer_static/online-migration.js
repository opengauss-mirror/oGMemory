'use strict';
const el = (id) => document.getElementById(id);
const apiBase = '/api/v1/migration/';
const embedded = typeof window !== 'undefined' && window.parent !== window;
const authHeaders = () => ({'X-API-Key':sessionStorage.getItem('ogmemory-viewer-api-key') || ''});
let maintenanceTask = null, retryableRequest = null, connectionSummary = '';
let pendingSubmission = JSON.parse(sessionStorage.getItem('ogmemory-migration-pending') || 'null');
const requestId = () => '10000000-1000-4000-8000-100000000000'.replace(/[018]/g, c => (Number(c) ^ crypto.getRandomValues(new Uint8Array(1))[0] & 15 >> Number(c) / 4).toString(16));
let downloadEndpoint = '', archiveName = '', artifactId = null, preflightId = null, activeJob = null, requestBusy = false;
let latestImportAt = 0, preflightAt = 0;
let identityRevision = 0;
let notifiedImportAt = 0;
const notifiedRecoveries = new Set();
let targetRefreshPending = false;
let checkingVisiblePlan = false;
let uncertain = false, pollGeneration = 0, statusRequest = 0, historySelection = 0;
const phases = {queued:'等待执行', validating:'预检', snapshotting:'创建快照', exporting:'打包', preparing:'准备数据', resolving:'处理记忆冲突', restoring:'写入数据', reindexing:'构建索引', verifying:'校验结果', publishing:'恢复业务', draining:'暂停目标业务', backing_up:'备份原数据', planning:'检查合并条件', merging:'合并记忆', recovering:'恢复备份', complete:'完成', interrupted:'进程中断'};
const kinds = {export:'导出', preflight:'预检', import:'导入', recover:'恢复'};
const states = {running:'进行中', succeeded:'成功', failed:'失败'};
const bytes = (value) => value >= 1048576 ? `${(value / 1048576).toFixed(1)} MiB` : `${value.toLocaleString()} 字节`;
function progress(done, total, label) {
  const bar = el('progress');
  if (Number.isFinite(total) && total > 0 && Number.isFinite(done)) bar.value = Math.min(100, done / total * 100);
  else bar.removeAttribute('value');
  el('progress-label').textContent = label;
}
let drainAnnouncementKey = null;
function showDrain(maintenance, focusTarget = el('progress-heading')) {
  const details = el('drain-details'), detail = el('drain-diagnostics'), drain = maintenance?.drain;
  if (!drain) {
    if (document.activeElement && details.contains(document.activeElement)) focusTarget.focus();
    details.hidden = true;
    details.open = false;
    detail.textContent = '';
    clearDrainAnnouncement();
    return;
  }
  details.hidden = false;
  const participants = drain.pending_participants.map(({id, pid}) => pid ? `${id}（PID ${pid}）` : id);
  const elapsed = Number.isFinite(drain.elapsed_seconds) ? `${drain.elapsed_seconds} 秒` : '未知';
  detail.textContent = `已等待 ${elapsed} · 待处理写入登记 ${drain.pending_writes} 条 · 未确认参与者：${participants.join('、') || '无'}`;
  const key = JSON.stringify([maintenance.id, drain.pending_writes, participants]);
  if (details.open && key !== drainAnnouncementKey) {
    el('drain-status').textContent = `等待目标排空。待处理写入登记 ${drain.pending_writes} 条，未确认参与者 ${participants.length} 个。`;
    drainAnnouncementKey = key;
  }
}
function clearDrainAnnouncement() {
  if (drainAnnouncementKey !== null) el('drain-status').textContent = '';
  drainAnnouncementKey = null;
}
el('drain-details').ontoggle = event => {
  if (!event.currentTarget.open) clearDrainAnnouncement();
};
function migrationBusy() {
  return requestBusy || activeJob !== null || uncertain || checkingVisiblePlan;
}
function controls() {
  const locked = migrationBusy() || pendingSubmission !== null;
  el('recover').disabled = locked || el('recover').hidden;
  const blocked = locked || maintenanceTask !== null;
  const allowRetry = pendingSubmission && pendingSubmission.request_id === retryableRequest &&
    (pendingSubmission.kind !== 'recover' || !el('recover').hidden);
  el('retry-submit').hidden = !allowRetry;
  el('retry-submit').disabled = migrationBusy() || !allowRetry;
  if (allowRetry) el('retry-submit').textContent = '重试' + kinds[pendingSubmission.kind];
  el('retry-status').disabled = requestBusy;
  el('export').disabled = blocked;
  el('inspect').disabled = blocked || (!artifactId && !el('file').files.length);
  el('inspect').textContent = artifactId ? '重新预检' : '上传并预检';
  el('file').disabled = blocked;
  el('import').disabled = blocked || !preflightId;
}
function fail(error) { el('error').textContent = error.message || String(error); }
async function api(path, options = {}, current = () => true, onStaleSuccess) {
  let response;
  try { response = await fetch(apiBase + path, {...options, headers:{...authHeaders(), ...(options.headers || {})}, credentials:'same-origin'}); }
  catch (error) { if (current()) throw error; return; }
  const data = await response.json().catch(() => ({error:`服务返回异常响应（HTTP ${response.status}）`}));
  if (!current()) {
    if (response.ok) onStaleSuccess?.(data);
    return;
  }
  if (!response.ok) {
    const error = new Error(data.error || `HTTP ${response.status}`);
    error.status = response.status;
    if (response.status === 401 || response.status === 403) {
      ++pollGeneration; uncertain = true; clearPlan();
      el('download').hidden = true;
      el('login-panel').hidden = false; el('operations').hidden = true; el('connection').textContent = '请使用实例管理员身份连接。';
      showDrain(null, el('root-key'));
      fail(error);
      controls();
    }
    throw error;
  }
  return data;
}
function sharedSummary({shared_spaces:selection, shared_space_reason:labels}, kind) {
  if (!selection?.spaces) return '';
  if (selection.action === 'import')
    return `${kind === 'preflight' ? '将迁入' : '已迁入'} ${selection.spaces} 个共享空间`;
  if (selection.action === 'skipped') {
    const reason = labels?.zh || selection.reason || '原因未知';
    return `${kind === 'preflight' ? '将整批跳过' : '已整批跳过'} ${selection.spaces} 个共享空间（${reason}）`;
  }
  return '';
}
function summary(data, kind) {
  if (!data) return '等待统计';
  const labels = {nodes:'记忆节点', relations:'关系', archives:'历史归档'};
  const parts = Object.entries(data.data || data).filter(([key]) => key in labels)
    .map(([key, value]) => `${labels[key]} ${value.count ?? value} 条`);
  if (data.index_records !== undefined) parts.push(`索引 ${data.index_records} 条`);
  if (data.archive_bytes !== undefined) parts.push(`迁移包 ${bytes(data.archive_bytes)}`);
  const shared = sharedSummary(data, kind);
  if (shared) parts.push(shared);
  return parts.join(' · ') || '等待统计';
}
function showCompatibility(info) {
  const container = el('compatibility'); container.replaceChildren();
  if (!info) return;
  const labels = {embedding:'模型', content_storage:'内容存储', vector_storage:'向量存储'};
  const fields = {provider:'提供方', model:'名称', dimension:'维度', model_version:'版本', backend:'后端', database_type:'数据库', database_version:'版本'};
  const table = document.createElement('table'); table.className = 'migration-table';
  const head = table.createTHead().insertRow();
  for (const title of ['配置', '来源', '当前目标']) { const cell = document.createElement('th'); cell.textContent = title; head.append(cell); }
  const body = table.createTBody();
  for (const [section, values] of Object.entries(info.target || {})) {
    for (const [field, after] of Object.entries(values)) {
      const row = body.insertRow();
      for (const value of [`${labels[section] || section} · ${fields[field] || field}`, info.source?.[section]?.[field] ?? '未知／不适用', after ?? '未知／不适用']) row.insertCell().textContent = value;
    }
  }
  container.append(table);
  for (const notice of info.notices || []) { const line = document.createElement('p'); line.textContent = notice; container.append(line); }
}
function selectArchive(id, name, {keepFile = false} = {}) {
  const changed = id !== artifactId;
  if (!keepFile && (changed || name === '')) el('file').value = '';
  archiveName = name ?? (changed ? '' : archiveName);
  artifactId = id;
}
function clearPlan() {
  selectArchive(null, '', {keepFile:true});
  clearPreflight();
}
function clearPreflight() {
  preflightId = null; preflightAt = 0; showCompatibility(null);
  el('plan').textContent = ''; el('plan-summary').textContent = '';
}
function expireStalePlan() {
  if (!preflightId || latestImportAt <= preflightAt) return;
  clearPreflight();
  el('upload').textContent = `目标已完成新的导入，原预检已过期。请重新预检迁移包 ${artifactId}。`;
  controls();
}
// A read can supersede another status check, including a retry after a failed
// read. Never interrupt a submission, a running job or receipt reconciliation.
function canRecheckPlan() {
  return preflightId && !requestBusy && activeJob === null && !pendingSubmission;
}
function recheckVisiblePlan() {
  if (document.hidden || !canRecheckPlan()) return;
  if (uncertain) el('error').textContent = '';
  refresh({showLatest:false}).catch(handlePollError);
}

if (typeof window !== 'undefined') {
  document.addEventListener('visibilitychange', recheckVisiblePlan);
  window.addEventListener('pageshow', event => {
    if (event.persisted) recheckVisiblePlan();
  });
  if (window.parent === window) {
    window.addEventListener('focus', recheckVisiblePlan);
  } else {
    // Hiding the containing frame does not change document.visibilityState.
    const visibility = new IntersectionObserver(entries => {
      if (entries.at(-1).isIntersecting) recheckVisiblePlan();
    });
    visibility.observe(document.documentElement);
  }
}

function observeImport(job) {
  if (job.kind === 'import' && job.status === 'succeeded' && Number.isFinite(job.created_at)) {
    latestImportAt = Math.max(latestImportAt, job.created_at);
    expireStalePlan();
  }
}
function observeStaleStatus(data) {
  if (!embedded || !Array.isArray(data?.jobs)) return;
  let importedAt = Number.isFinite(data.latest_successful_import_at) ? data.latest_successful_import_at : 0;
  for (const job of data.jobs) {
    if (job.kind === 'import' && job.status === 'succeeded' && Number.isFinite(job.created_at))
      importedAt = Math.max(importedAt, job.created_at);
  }
  // Stale reads only invalidate cached data. They cannot open the current gate.
  notifyTargetChange(data.jobs, false, importedAt);
}

function notifyTargetChange(jobs, targetReady, importedAt = latestImportAt) {
  if (!embedded) return;
  const newImport = importedAt > notifiedImportAt;
  const newRecoveries = jobs.filter(job => job.kind === 'recover' && job.status === 'succeeded'
    && !notifiedRecoveries.has(job.id));
  if (newImport || newRecoveries.length) {
    notifiedImportAt = Math.max(notifiedImportAt, importedAt);
    for (const job of newRecoveries) notifiedRecoveries.add(job.id);
    targetRefreshPending = !targetReady;
    window.parent.postMessage({ type: 'memory-migration:target-updated', targetReady }, location.origin);
  } else if (targetRefreshPending && targetReady) {
    targetRefreshPending = false;
    window.parent.postMessage({ type: 'memory-migration:target-ready' }, location.origin);
  }
}
function applyPlan(job) {
  selectArchive(job.result.artifact_id, job.archive_name);
  preflightId = job.id; preflightAt = job.created_at || 0;
  el('upload').textContent = `预检通过，待导入迁移包 ID：${artifactId}。请核对目标配置后确认导入。`;
  el('plan').textContent = JSON.stringify(job.result, null, 2);
  showCompatibility(job.result.compatibility); el('plan-summary').textContent = summary(job.result, job.kind) + (job.result.counts ? ` · 新增 ${job.result.counts.new} · 重复 ${job.result.counts.unchanged} · 冲突 ${job.result.counts.conflicts}` : '');
  expireStalePlan(); selectTab('import'); controls();
}
function selectTab(name) {
  for (const key of ['export', 'import']) {
    el(`tab-${key}`).tabIndex = name === key ? 0 : -1;
    el(`tab-${key}`).setAttribute('aria-selected', String(name === key));
    el(`${key}-panel`).hidden = name !== key;
  }
}
function jobError(job) {
  if (job.error_hint) return job.kind === 'export' ? '导出失败：' + job.error_hint : job.error_hint;
  if (job.error_summary) return job.kind === 'export' ? '导出失败：' + job.error_summary : job.error_summary;
  const diagnostic = (job.error || '请查看完整报告。').trim().split('\n');
  const reason = diagnostic.find(line => /^[\w.]+(?:Error|Exception):/.test(line)) || diagnostic.at(-1);
  return job.kind === 'export' ? '导出失败：' + reason : reason;
}
function archiveLabel(job) {
  return job.archive_name || job.result?.export_path?.split(/[\\/]/).pop() || '';
}
function startTaskDisplay(label, progressLabel) {
  el('task-context').textContent = el('task-error').textContent = el('result-summary').textContent = el('result').textContent = '';
  el('download').hidden = el('copy-path').hidden = true;
  el('phase').textContent = label;
  progress(null, null, progressLabel);
}
function showJob(job) {
  el('task-context').textContent = [archiveLabel(job), job.id?.slice(0,8)].filter(Boolean).join(' · ');
  el('task-error').textContent = job.status === 'failed' ? jobError(job) : '';
  const downloadable = job.kind === 'export' && job.status === 'succeeded';
  el('download').hidden = !downloadable;
  el('copy-path').hidden = !downloadable || !job.result?.export_path;
  if (downloadable) offerDownload(job);
  el('phase').textContent = `${kinds[job.kind] || job.kind} · ${phases[job.phase] || job.phase} · ${states[job.status] || job.status}`;
  el('result-summary').textContent = summary(job.result || job.counts || {index_records:job.index_records}, job.kind);
  el('result').textContent = job.error || JSON.stringify(job.result || job.counts || {index_records:job.index_records || 0}, null, 2);
  if (job.status === 'running') {
    const done = job.completed ?? job.index_records;
    progress(done, job.total, job.total ? `${done || 0} / ${job.total}` : done ? `已处理 ${done} 条，任务仍在进行` : '处理中，请稍候…');
  } else if (job.status === 'succeeded') progress(1, 1, job.result?.export_path ? '已保存到服务端：' + job.result.export_path : '此任务已完成');
  else { el('progress').value = 0; el('progress-label').textContent = job.maintenance?.data_phase === 'restored' ? '导入失败，原数据已恢复。' : maintenanceTask ? '目标仍在维护，请查看任务失败原因。' : '任务失败，请查看原因。'; }
  if (!job.maintenance?.drain && job.maintenance_started_at && job.status === 'running') el('progress-label').textContent += ` · 目标维护 ${Math.floor(Date.now()/1000-job.maintenance_started_at)} 秒`;
  if (job.error_action === 'replace_archive') el('progress-label').textContent = '请选择其他迁移包。';
  if (job.status === 'succeeded' && job.result?.outcome === 'restored') el('phase').textContent = '该任务的原数据已恢复';
}
async function resolveMissingSubmission(submission, current) {
  // A receipt can fall outside the recent-jobs list; check it before retrying.
  try { return await api('jobs/' + submission.request_id, {}, current); }
  catch (error) { if (error.status !== 404) throw error; }
  if (!current()) return;
  if (submission.kind === 'recover' && maintenanceTask !== submission.recover_task) {
    pendingSubmission = null;
    sessionStorage.removeItem('ogmemory-migration-pending');
    return;
  }
  if (submission.kind !== 'recover' && maintenanceTask) return;
  retryableRequest = submission.request_id;
  if (submission.kind !== 'import') return;
  const preview = await api('jobs/' + submission.preflight_id, {}, current);
  if (current() && preview.kind === 'preflight' && preview.status === 'succeeded') {
    if (preview.created_at < latestImportAt) {
      pendingSubmission = null;
      sessionStorage.removeItem('ogmemory-migration-pending');
    }
    applyPlan(preview);
  }
}
async function refresh({resume = true, showLatest = true, key, recheckGate = true} = {}) {
  const generation = pollGeneration, request = ++statusRequest, selectionAtStart = historySelection;
  const previousKey = sessionStorage.getItem('ogmemory-viewer-api-key');
  if (canRecheckPlan()) {
    checkingVisiblePlan = true;
    controls();
  }
  const current = () => generation === pollGeneration && request === statusRequest
    && (!embedded || previousKey === sessionStorage.getItem('ogmemory-viewer-api-key'));
  const options = {signal:AbortSignal.timeout(30000)};
  if (key !== undefined) options.headers = {'X-API-Key':key};
  let data;
  try { data = await api('status', options, current, observeStaleStatus); }
  catch (error) {
    if (recheckGate) throw error;
    if (current()) handlePollError(error);
    return;
  }
  if (!current()) {
    if (data) observeStaleStatus(data);
    return;
  }
  if (key !== undefined && key !== sessionStorage.getItem('ogmemory-viewer-api-key')) {
    if (embedded) {
      window.parent.postMessage({ type: 'memory-migration:login', apiKey: key, previousKey }, location.origin);
      return;
    }
    sessionStorage.setItem('ogmemory-viewer-api-key', key);
  }
  el('reconnect').hidden = true;
  el('login-panel').hidden = true;
  uncertain = false;
  checkingVisiblePlan = false;
  el('operations').hidden = false;
  el('export-directory').textContent = data.export_directory ? '服务端导出目录：' + data.export_directory : '';
  connectionSummary = `已连接 · ${data.storage.toUpperCase()} 内容存储 · ${data.vector === 'none' ? '无 Embedding 检索' : data.vector + ' 向量存储'}`;
  el('connection').textContent = connectionSummary;
  showDrain(data.maintenance);
  const previousGate = maintenanceTask;
  maintenanceTask = data.maintenance?.id || null;
  el('operations').setAttribute('data-gate', data.maintenance?.mode || '');
  if (!maintenanceTask && (previousGate || (data.jobs[0]?.kind === 'recover' && data.jobs[0]?.status === 'succeeded')))
    el('connection').textContent += ' · 迁移维护已解除，业务已开放';
  if (data.maintenance?.mode === 'import') {
    el('connection').textContent += data.maintenance.data_phase === 'restored'
      ? ' · 原数据已恢复，仍在维护中' : ' · 目标维护中，业务读写已暂停';
  } else if (maintenanceTask) {
    el('connection').textContent += ' · 维护中，请等待维护结束。';
  }
  const importGate = data.maintenance?.mode === 'import' && maintenanceTask;
  el('recover').hidden = true;
  retryableRequest = null;
  controls();
  if (Number.isFinite(data.latest_successful_import_at)) {
    latestImportAt = Math.max(latestImportAt, data.latest_successful_import_at);
    expireStalePlan();
  }
  data.jobs.forEach(observeImport);
  notifyTargetChange(data.jobs, data.maintenance === null);
  const trackedId = pendingSubmission?.job_id || pendingSubmission?.request_id;
  let tracked = data.jobs.find(job => job.id === trackedId);
  let owner = data.jobs.find(job => job.id === importGate);
  let running = data.jobs.find(job => job.status === 'running');
  try {
    if (!tracked && pendingSubmission?.job_id) {
      tracked = await api('jobs/' + trackedId, {}, current);
    } else if (!tracked && pendingSubmission) {
      tracked = await resolveMissingSubmission(pendingSubmission, current);
    }
    if (!current()) return;
    if (tracked?.status === 'running') running = tracked;
    if (importGate && !running && !owner) {
      owner = tracked?.id === importGate ? tracked : await api('jobs/' + importGate, {}, current);
      if (!current()) return;
      if (owner.maintenance?.id !== importGate) {
        uncertain = true;
        controls();
        el('connection').textContent = '已连接 · 维护状态待确认';
        if (recheckGate) return refresh({resume, showLatest:showLatest && selectionAtStart === historySelection, recheckGate:false});
        throw new Error('维护状态已变化');
      }
      if (owner.status === 'running') running = owner;
    }
  } catch (error) {
    if (!current()) return;
    handlePollError(error);
    return;
  }
  if (!current()) return;
  const canRecover = importGate && !running && owner?.kind === 'import' && owner.status === 'failed';
  el('recover').hidden = !canRecover;
  const deferred = maintenanceTask && pendingSubmission && !tracked && pendingSubmission.kind !== 'recover';
  if (importGate) {
    el('connection').textContent += ` · 原导入任务 ${importGate.slice(0,8)}`;
    if (running) el('connection').textContent += '，请等待当前任务结束。';
    else if (!canRecover) {
      el('connection').textContent += '，请刷新任务状态确认进度。';
    } else if (deferred) el('connection').textContent += '，可在新标签页打开迁移页面恢复维护任务。';
    else el('connection').textContent += '，请先恢复维护任务。';
  }
  if (deferred) el('connection').textContent += ' 原请求已保留。维护结束后请刷新任务状态。';
  activeJob = running?.id || null;
  if (tracked && tracked.status !== 'running') finishJob(tracked, {targetReady:tracked.target_ready ?? !maintenanceTask});
  if (!running && importGate && showLatest && selectionAtStart === historySelection) {
    if (owner?.kind === 'import') showJob(owner);
    else {
      startTaskDisplay('正在确认维护任务', '请刷新任务状态确认进度。');
    }
  } else if (!running && !importGate && !tracked && resume && showLatest && selectionAtStart === historySelection && data.jobs.length) {
    showJob(data.jobs[0]);
  }
  el('history').replaceChildren();
  if (!data.jobs.length) el('history').textContent = '还没有迁移任务';
  for (const entry of data.jobs) {
    const button = document.createElement('button'); button.type = 'button';
    const parts = [kinds[entry.kind] || entry.kind, states[entry.status] || entry.status];
    if (Number.isFinite(entry.created_at)) {
      parts.push(new Date(entry.created_at * 1000).toLocaleString());
      const end = entry.status === 'running' ? Date.now() / 1000 : entry.updated_at;
      if (Number.isFinite(end)) parts.push(`耗时 ${Math.max(0, Math.round(end - entry.created_at))} 秒`);
    }
    const filename = archiveLabel(entry);
    if (filename) parts.push(filename);
    parts.push(entry.id.slice(0,8));
    button.textContent = parts.join(' · ');
    button.onclick = async () => {
      if (migrationBusy() || pendingSubmission?.kind === 'import') { fail(new Error('请先等待当前任务结束，或刷新任务状态。')); return; }
      const selection = ++historySelection, generation = pollGeneration;
      const selected = () => selection === historySelection && generation === pollGeneration;
      let job;
      try { job = await api('jobs/' + entry.id, {}, selected); } catch (error) {
        if (selected()) fail(error);
        return;
      }
      if (!selected()) return;
      presentJob(job, {selectPreflight:true});
    };
    el('history').append(button);
  }
  controls();
  if (running && resume) watch(running.id).catch(handlePollError);
  return true;
}
function offerDownload({id, result}) {
  downloadEndpoint = apiBase + 'jobs/' + encodeURIComponent(id) + '/download';
  const copy = el('copy-path');
  copy.textContent = '复制服务端路径';
  async function copyPath() {
    try {
      await navigator.clipboard.writeText(result.export_path);
      if (!copy.hidden && copy.onclick === copyPath) copy.textContent = '已复制';
    } catch {
      if (!copy.hidden && copy.onclick === copyPath) window.prompt('复制服务端归档路径', result.export_path);
    }
  }
  copy.onclick = copyPath;
  const button = el('download');
  button.hidden = false;
  button.onclick = () => {
    // A native attachment download streams to disk even on plain HTTP.
    const form = document.createElement('form');
    el('task-error').textContent = '';
    form.method = 'post'; form.action = downloadEndpoint;
    form.target = 'archive-download';
    const key = document.createElement('input');
    key.type = 'hidden'; key.name = 'key'; key.value = authHeaders()['X-API-Key'];
    form.append(key); document.body.append(form);
    try { form.submit(); } finally { form.remove(); }
  };
}
el('download-frame').onload = () => {
  const doc = el('download-frame').contentDocument;
  if (el('operations').hidden || el('download').hidden || !doc || doc.URL !== location.origin + downloadEndpoint) return;
  const body = doc.body?.textContent;
  if (body) {
    let message;
    try { message = JSON.parse(body).error; } catch {}
    el('task-error').textContent = message || '下载失败，请重新检查连接。';
  }
};
function handlePollError(error) { uncertain = true; showDrain(null); controls(); fail(new Error(`${error.message}。任务状态尚未确认，请刷新任务状态，勿重复提交。`)); }
function presentJob(job, {selectPreflight, submittedArtifact}) {
  observeImport(job);
  showJob(job);
  if (selectPreflight && job.kind === 'preflight' && job.status === 'failed') {
    const retained = job.artifact_id || submittedArtifact;
    clearPreflight();
    if (job.error_action === 'replace_archive' || !retained) {
      clearPlan(); el('file').value = '';
      el('upload').textContent = '请选择其他迁移包后重新预检。';
    } else {
      selectArchive(retained, job.archive_name);
      el('upload').textContent = `预检失败，迁移包 ${artifactId} 已保留。请查看原因后再操作。`;
    }
    controls();
  }
  if (job.status !== 'succeeded') return;
  if (job.kind === 'preflight' && selectPreflight) applyPlan(job);
  else if (job.kind === 'import') el('phase').textContent = '导入与校验完成';
}
function finishJob(job, {targetReady = false} = {}) {
  const submittedHere = job.id === (pendingSubmission?.job_id || pendingSubmission?.request_id);
  if (submittedHere) ++historySelection;
  presentJob(job, {selectPreflight:submittedHere, submittedArtifact:pendingSubmission?.artifact_id});
  // A terminal target receipt proves the change, but only an instance-wide
  // gate snapshot proves readiness for the host's business-data refresh.
  if (job.status === 'succeeded' && ['import', 'recover'].includes(job.kind))
    notifyTargetChange([job], targetReady === true);
  if (submittedHere) {
    if (job.kind === 'import') {
      clearPlan();
      if (job.status === 'succeeded') el('upload').textContent = '本次导入已完成。';
    }
    if (job.status === 'failed') preflightId = null;
    pendingSubmission = null;
    sessionStorage.removeItem('ogmemory-migration-pending');
  }
}
// A completed write still invalidates host data after the poll loses its UI
// owner. Never present the old job or use a duplicate receipt to reopen a gate.
function observeStaleReceipt(job) {
  if (job?.status === 'succeeded') observeStaleStatus({jobs:[job]});
}

async function watch(id) {
  const generation = ++pollGeneration;
  const key = sessionStorage.getItem('ogmemory-viewer-api-key');
  const current = () => generation === pollGeneration && key === sessionStorage.getItem('ogmemory-viewer-api-key');
  activeJob = id; controls();
  while (current()) {
    const job = await api('jobs/' + id, {}, current, observeStaleReceipt);
    if (!current()) {
      if (job) observeStaleReceipt(job);
      return;
    }
    if (job.status !== 'running') {
      activeJob = null;
      finishJob(job, {targetReady:job.target_ready === true});
      await refresh({showLatest:false}); controls(); return;
    }
    if (job.maintenance?.id === maintenanceTask && job.maintenance?.data_phase === 'restored')
      el('connection').textContent = connectionSummary + ' · 原数据已恢复，仍在维护中，请等待业务开放。';
    showDrain(job.maintenance);
    showJob(job);
    await new Promise((resolve) => setTimeout(resolve, 1500));
  }
}
async function submit(kind, {retry = false} = {}) {
  if (pendingSubmission && !retry) throw new Error('上次提交尚未确认，请先刷新任务状态。');
  if (requestBusy && kind !== 'preflight') return;
  if (kind === 'recover' && !confirm('将使用恢复点恢复目标原数据，确认接管此任务？')) return;
  if (kind === 'import') {
    const archive = pendingSubmission?.artifact_id ?? artifactId;
    const description = [`目标实例：${location.origin}`, archiveName && `文件：${archiveName}`,
      `迁移包 ID：${archive}`, el('plan-summary').textContent,
      '确认导入？目标业务读写将暂停。系统会先备份原数据，失败时恢复。'];
    if (!confirm(description.filter(Boolean).join('\n'))) return;
  }
  const revision = identityRevision;
  retryableRequest = null;
  el('error').textContent = ''; ++pollGeneration; requestBusy = true; controls();
  startTaskDisplay(`正在提交${kinds[kind]}任务`, '正在等待服务端受理…');
  try {
    const payload = {kind, request_id:requestId(), artifact_id:artifactId, preflight_id:preflightId, recover_task:maintenanceTask, maintenance_confirmed:true};
    if (!pendingSubmission && kind === 'preflight' && archiveName) payload.archive_name = archiveName;
    if (pendingSubmission) {
      if (kind !== pendingSubmission.kind) throw new Error('上次提交尚未确认，请先刷新任务状态。');
      Object.assign(payload, pendingSubmission);
      if (kind === 'preflight') selectArchive(payload.artifact_id, payload.archive_name ?? '');
    }
    else { pendingSubmission=payload; sessionStorage.setItem('ogmemory-migration-pending',JSON.stringify(payload)); }
    // Only bound acknowledgement time. A timed-out job may still be running.
    const signal = AbortSignal.timeout(30000);
    const result = await api('jobs', {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload), signal,
    }, () => revision === identityRevision);
    if (revision !== identityRevision) return;
    signal.throwIfAborted();
    if (!result?.job_id) throw new Error('未收到有效的任务回执。');
    pendingSubmission.job_id = result.job_id;
    sessionStorage.setItem('ogmemory-migration-pending', JSON.stringify(pendingSubmission));
    activeJob = result.job_id;
    if (kind === 'import') preflightId = null;
  } catch (error) {
    if (revision !== identityRevision) return;
    const rejected = [400,401,403,404,409,413,422].includes(error.status);
    if (kind === 'preflight' && artifactId) {
      el('upload').textContent = rejected ? `预检提交失败，迁移包 ${artifactId} 已保留。` :
        `迁移包 ${artifactId} 的预检提交待确认，请刷新任务状态。`;
    }
    if (rejected) {
      pendingSubmission = null; sessionStorage.removeItem('ogmemory-migration-pending');
      if (error.status === 409 || kind !== 'export') uncertain = true;
      el('phase').textContent = kinds[kind] + '请求被拒绝';
      progress(0, 1, '未启动' + kinds[kind] + '任务' + (uncertain ? '，请刷新任务状态。' : ''));
      fail(error);
      return;
    }
    el('phase').textContent = kinds[kind] + '提交结果待确认';
    progress(null, null, '请刷新任务状态核对原请求。');
    uncertain = true;
    if (error.name === 'TimeoutError') throw new Error('提交超时，请刷新任务状态核对原请求。');
    throw error;
  }
  finally {
    if (revision === identityRevision) { requestBusy = false; controls(); }
  }
  return watch(activeJob);
}
function upload(file, revision) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest(); xhr.open('POST', apiBase + 'uploads'); for (const [key,value] of Object.entries(authHeaders())) xhr.setRequestHeader(key,value); xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.upload.onprogress = event => {
      if (revision !== identityRevision) return;
      progress(event.loaded, event.lengthComputable ? event.total : null, `上传 ${bytes(event.loaded)} / ${bytes(file.size)}`);
    };
    xhr.onerror = () => reject(new Error('上传连接中断，请重新上传。'));
    xhr.onload = () => {
      let data; try { data = JSON.parse(xhr.responseText); } catch { reject(new Error('上传返回异常响应。')); return; }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data); else reject(new Error(data.error || `上传失败（HTTP ${xhr.status}）`));
    };
    xhr.send(file);
  });
}
el('export').onclick = () => submit('export').catch(handlePollError);
el('import').onclick = () => submit('import').catch(handlePollError);
el('file').onchange = () => { ++pollGeneration; clearPlan(); el('upload').textContent = el('file').files[0]?.name || '尚未选择文件'; controls(); if (el('file').files.length) el('inspect').click(); };
el('inspect').onclick = async () => {
  if (artifactId) {
    clearPreflight();
    el('upload').textContent = `正在重新预检迁移包 ${artifactId}…`;
    try { await submit('preflight'); } catch (error) { fail(error); }
    return;
  }
  const file = el('file').files[0]; if (!file) return;
  ++pollGeneration; clearPlan(); requestBusy = true; controls(); el('error').textContent = ''; startTaskDisplay('上传迁移包', '正在上传…');
  let result;
  const revision = identityRevision;
  try {
    result = await upload(file, revision);
    if (revision !== identityRevision) return;
  }
  catch (error) {
    if (revision !== identityRevision) return;
    el('phase').textContent = '上传失败';
    el('progress').value = 0;
    el('progress-label').textContent = '上传已停止，请重新上传。';
    el('upload').textContent = `上传失败：${file.name}`;
    fail(error);
    return;
  }
  finally {
    if (revision === identityRevision) { requestBusy = false; controls(); }
  }
  selectArchive(result.artifact_id, file.name, {keepFile:true});
  el('upload').textContent = `已上传 ${bytes(result.size)}，正在预检…`;
  try { await submit('preflight'); } catch (error) { fail(error); }
};
el('retry-status').onclick = async () => {
  el('error').textContent = '';
  try { await refresh(); }
  catch (error) { handlePollError(error); }
};
el('retry-submit').onclick = () => {
  if (el('retry-submit').disabled || !pendingSubmission || pendingSubmission.request_id !== retryableRequest) return;
  return submit(pendingSubmission.kind, {retry:true}).catch(handlePollError);
};
for (const name of ['export', 'import']) {
  const tab = el(`tab-${name}`);
  tab.onclick = () => selectTab(name);
  tab.onkeydown = event => {
    let next;
    if (event.key === 'Home') next = 'export';
    else if (event.key === 'End') next = 'import';
    else if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') next = name === 'export' ? 'import' : 'export';
    else return;
    event.preventDefault();
    selectTab(next);
    el(`tab-${next}`).focus();
  };
}
function showKey(visible) {
  el('root-key').type = visible ? 'text' : 'password';
  const label = visible ? '隐藏' : '显示';
  el('toggle-key').textContent = label;
  el('toggle-key').setAttribute('aria-label', label + ' ROOT 密钥');
}
el('toggle-key').onclick = () => showKey(el('root-key').type === 'password');
if (!embedded) document.documentElement.dataset.theme = localStorage.getItem('ogmemory-viewer-theme') || 'light';
el('recover').onclick = () => submit('recover').catch(handlePollError);
el('login-panel').onsubmit = async event => {
  event.preventDefault();
  const input = el('root-key'), key = input.value.trim();
  input.value = ''; showKey(false); el('error').textContent = '';
  try { await refresh({key}); } catch (error) { fail(error); }
};
async function connect() {
  el('reconnect').hidden = true;
  el('connection').textContent = '正在连接当前实例';
  el('error').textContent = '';
  try { await refresh(); }
  catch (error) {
    if (error.status !== 401 && error.status !== 403) {
      el('connection').textContent = '连接失败，请重新连接。';
      el('reconnect').hidden = false;
    }
    fail(error);
  }
}
function resetIdentityView() {
  ++identityRevision;
  ++pollGeneration;
  ++historySelection;
  // Preserve the durable request ID for reconciliation after authentication.
  uncertain = true;
  activeJob = maintenanceTask = retryableRequest = null;
  requestBusy = checkingVisiblePlan = false;
  el('operations').hidden = true;
  el('login-panel').hidden = true;
  el('root-key').value = '';
  showKey(false);
  clearPlan();
  el('file').value = '';
  el('upload').textContent = '尚未选择文件';
  el('history').replaceChildren();
  el('export-directory').textContent = connectionSummary = downloadEndpoint = '';
  el('download').onclick = el('copy-path').onclick = null;
  el('recover').hidden = true;
  showDrain(null);
  startTaskDisplay('等待操作', '尚无运行中的任务');
  controls();
}

el('reconnect').onclick = connect;
if (embedded) {
  window.addEventListener('message', event => {
    if (event.origin !== location.origin || event.source !== window.parent) return;
    if (event.data?.type === 'memory-migration:theme' && ['light', 'dark'].includes(event.data.theme)) {
      document.documentElement.dataset.theme = event.data.theme;
    }
  });
  window.addEventListener('storage', event => {
    if (event.storageArea !== sessionStorage || event.key !== 'ogmemory-viewer-api-key') return;
    resetIdentityView();
    connect();
  });
}
controls(); connect();
