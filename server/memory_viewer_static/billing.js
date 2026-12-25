/* Memory Viewer: Billing & Quota panel controller */
window.billingPanel = (() => {
  const statusEl = $('#billing-status');
  const disabledEl = $('#billing-disabled');
  const bodyEl = $('#billing-body');
  const rangeButtons = [...document.querySelectorAll('[data-billing-range]')];
  const chartButtons = [...document.querySelectorAll('[data-billing-chart]')];
  const groupEl = $('#billing-group-by');
  const granEl = $('#billing-trend-granularity');
  const meterFilterEl = $('#billing-usage-meter');
  const exportCsvBtn = $('#billing-export-csv');
  const exportJsonBtn = $('#billing-export-json');
  const detailDialog = $('#billing-detail-dialog');
  const detailFields = $('#billing-detail-fields');
  const tabButtons = Array.from(document.querySelectorAll('[data-billing-tab]'));
  const panels = {
    overview: $('#billing-panel-overview'),
    usage: $('#billing-panel-usage'),
    wallet: $('#billing-panel-wallet'),
    pricing: $('#billing-panel-pricing'),
  };

  const CAPABILITIES = {
    'op.memory.write': '记忆写入与抽取', 'op.memory.search': '记忆检索与召回',
    'op.memory.compact': '会话上下文压缩', 'op.memory.read': '记忆直接读取',
    'op.memory.delete': '记忆遗忘与删除', 'op.skill.sediment': '技能自动沉淀',
    'op.trace.ingest': '执行轨迹采集', 'storage.memory': '长期记忆存储',
    'storage.vector': '向量索引存储', 'storage.trace': '轨迹归档存储',
  };
  const STAGES = {
    after_turn: '轮次提交 (after_turn)', write: '显式写入 (write)',
    ingest_batch: '批量摄入 (ingest_batch)', compact: '会话压缩 (compact)',
    prepare_compaction: '压缩预抽取 (prepare_compaction)', compose: '上下文组装 (compose)',
    prefetch: '预取召回 (prefetch)', mcp_query: 'MCP 检索 (mcp_query)',
    mcp_read: 'MCP 读取 (mcp_read)', mcp_write: 'MCP 写入 (mcp_write)',
    trace_ingest: '轨迹上报 (trace_ingest)', skill_sediment: '技能沉淀 (skill_sediment)',
    delete: '记忆遗忘 (delete)',
  };
  const TRANSPORTS = { http: 'HTTP API', mcp: 'MCP 工具', worker: '后台任务', sdk: 'Python SDK' };
  const OVERAGES = { degrade: '超额降级', reject: '超额拦截', warn: '仅告警' };
  const LEDGERS = { topup: '充值', grant: '赠送', deduct: '扣减', refund: '退款', expire: '过期', adjust: '调账' };
  const STATUSES = { active: '正常', degraded: '超额降级', suspended: '已暂停' };
  const UNITS = { chars: '字符', events: '条轨迹', call: '次调用', calls: '次', skill: '个技能', bytes: '字节', files: '份文档', items: '条记忆' };

  let activeTab = 'overview';
  let selectedRange = '30d';
  let periodEnd = null;
  let chartType = 'bar';
  let currentTrend = null;
  let usagePage = 0;
  let usageCursors = [''];
  let usageEvents = [];
  let reqId = 0;
  let directorySuspension = null;
  let loadedTab = null;
  let carriedTab = null;
  let policyCatalog = null;
  const defaultMeterOptions = meterFilterEl?.innerHTML;
  const defaultGroupOptions = groupEl?.innerHTML;

  const roleName = () => (state.tenantScope?.role_control_active ? String(state.tenantScope.role || '').toUpperCase() : '');
  const isAdminOrRoot = () => { const r = roleName(); return r === 'ADMIN' || r === 'ROOT'; };
  const isRoot = () => roleName() === 'ROOT';
  const currentAccount = () => state.accountId || state.tenantScope?.account_id;
  const accountParams = () => isRoot() && currentAccount() ? { account_id: currentAccount() } : {};
  const catalogMatches = (entry) => entry && entry.account === currentAccount()
    && entry.credential === state.apiKey && entry.role === roleName();
  const currentCatalog = () => catalogMatches(policyCatalog) ? policyCatalog.data : null;
  const capabilityName = (k) => currentCatalog()?.capabilities?.find((cap) => cap.id === k)?.label
    || CAPABILITIES[k] || k || '其他操作';
  const resetUsagePaging = () => { usagePage = 0; usageCursors = ['']; };
  const topupStorageKey = (scope, account) => 'ogmemory-viewer-topup:' + JSON.stringify([scope.account_id, scope.user_id, account]);

  function restoreTopup(draft) {
    $('#billing-topup-type').value = draft.entry_type;
    $('#billing-topup-amount').value = draft.delta_credits;
    $('#billing-topup-note').value = draft.note;
    setStatus('有一笔待确认的入账，请重试原请求。');
  }

  function periodParams() {
    const now = new Date(periodEnd ??= Date.now());
    const val = selectedRange;
    const start = val === 'month'
      ? new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), 1, 0, 0, 0))
      : new Date(now.getTime() - (val === '7d' ? 7 : 30) * 86400 * 1000);
    return { from: start.toISOString(), to: now.toISOString(), ...accountParams() };
  }

  function fmtCredits(val, digits = 1) {
    const n = Number(val || 0);
    if (!Number.isFinite(n)) return '—';
    return `${n.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits })} Credits`;
  }

  function setStatus(text, kind = '') {
    if (!statusEl) return;
    statusEl.hidden = !!directorySuspension || !text;
    statusEl.textContent = text;
    statusEl.className = 'billing-status' + (kind ? ` ${kind}` : '');
  }

  function reflectRoleVisibility() {
    const admin = isAdminOrRoot();
    $('#billing-kpi-plan-card').hidden = !admin;
    if (exportCsvBtn) exportCsvBtn.hidden = !admin;
    if (exportJsonBtn) exportJsonBtn.hidden = !admin;
    if ($('#billing-tab-wallet')) $('#billing-tab-wallet').hidden = !admin;
    if ($('#billing-wallet-admin')) $('#billing-wallet-admin').hidden = !isRoot();
    if (activeTab === 'wallet' && !admin) selectTab('overview', false);
    if (activeTab === 'wallet' && isRoot() && currentAccount() && !$('#billing-topup-amount').value) {
      const stored = sessionStorage.getItem(topupStorageKey(state.tenantScope, currentAccount()));
      if (stored) restoreTopup(JSON.parse(stored));
    }
  }

  function selectTab(name, fetchNow = true) {
    if (carriedTab && carriedTab !== name) markTabStale(carriedTab);
    activeTab = name;
    tabButtons.forEach((btn) => {
      const selected = btn.dataset.billingTab === name;
      btn.setAttribute('aria-selected', String(selected));
      btn.tabIndex = selected ? 0 : -1;
      if (selected) btn.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    });
    Object.entries(panels).forEach(([key, panel]) => {
      if (!panel) return;
      if (key === name) panel.removeAttribute('hidden');
      else panel.setAttribute('hidden', 'until-found');
    });
    if (fetchNow) load();
  }

  function renderTable(container, headers, rows, emptyText) {
    if (!container) return;
    if (!rows.length) {
      container.innerHTML = `<div class="billing-empty">${escapeHtml(emptyText)}</div>`;
      return;
    }
    const thead = headers.map((h) => `<th scope="col" class="${h.num ? 'num' : ''}">${escapeHtml(h.label)}</th>`).join('');
    const tbody = rows.map((row) => `<tr>${row.map((cell, idx) => {
      const h = headers[idx];
      if (cell && typeof cell === 'object' && cell.html) {
        return `<td class="${h.num ? 'num' : ''}" data-label="${escapeHtml(h.label)}">${cell.html}</td>`;
      }
      if (idx === 0) return `<th scope="row">${escapeHtml(cell)}</th>`;
      return `<td class="${h.num ? 'num' : ''}" data-label="${escapeHtml(h.label)}">${escapeHtml(cell)}</td>`;
    }).join('')}</tr>`).join('');
    container.innerHTML = `<table class="billing-table"><thead><tr>${thead}</tr></thead><tbody>${tbody}</tbody></table>`;
  }

  function renderLineChart(chart, series, period, granularity) {
    const hour = granularity === 'hour';
    const step = hour ? 3600000 : 86400000;
    const bucket = (iso) => Math.floor(Date.parse(iso) / step) * step;
    const first = bucket(period.from);
    const last = bucket(period.to);
    const points = new Map(series.map((row) => [Date.parse(row.bucket_start), Number(row.credits)]));
    const width = 760, height = 208, left = 62, right = 718, top = 12, bottom = 174;
    const max = Math.max(0.001, ...points.values());
    const x = (at) => first === last ? (left + right) / 2 : left + (at - first) * (right - left) / (last - first);
    const y = (credit) => bottom - credit / max * (bottom - top);
    const stamp = (at) => new Date(at).toISOString();
    const scale = [0, 0.25, 0.5, 0.75, 1].map((ratio) => {
      const credit = ratio * max;
      const row = y(credit).toFixed(2);
      const label = credit.toLocaleString('en-US', { maximumFractionDigits: 5 });
      return '<line class="billing-line-grid" x1="' + left + '" x2="' + right + '" y1="' + row + '" y2="' + row + '"/>'
        + '<text class="billing-line-axis" x="' + (left - 7) + '" y="' + (Number(row) + 3)
        + '" text-anchor="end">' + label + '</text>';
    }).join('');
    const marks = [];
    const coordinates = [];
    const count = (last - first) / step;
    const stride = Math.ceil(count / 5) || 1;
    for (let i = 0; i <= count; i += 1) {
      const at = first + i * step;
      const credit = points.get(at) ?? 0;
      coordinates.push(x(at).toFixed(2) + ',' + y(credit).toFixed(2));
      if (i === count || (i % stride === 0 && count - i >= Math.ceil(stride / 2))) {
        const iso = stamp(at);
        const label = hour ? iso.slice(5, 16).replace('T', ' ') : iso.slice(5, 10);
        const anchor = count === 0 ? 'middle' : i === 0 ? 'start' : i === count ? 'end' : 'middle';
        marks.push('<text class="billing-line-axis" x="' + x(at).toFixed(2) + '" y="195" text-anchor="'
          + anchor + '">' + label + '</text>');
      }
      if (points.has(at)) {
        marks.push('<circle class="billing-line-dot" cx="' + x(at).toFixed(2) + '" cy="' + y(credit).toFixed(2)
          + '" r="4" data-bucket="' + stamp(at) + '"><title>' + stamp(at).slice(0, 16).replace('T', ' ')
          + ' UTC · ' + fmtCredits(credit, 3) + '</title></circle>');
      }
    }
    chart.innerHTML = '<svg class="billing-line-svg" viewBox="0 0 ' + width + ' ' + height
      + '" role="img" aria-label="Credits 消耗折线图（UTC）">' + scale
      + '<polyline class="billing-line-path" points="' + coordinates.join(' ') + '"/>'
      + marks.join('') + '<text class="billing-line-axis" x="727" y="195">UTC</text></svg>';
  }

  function renderTrend(result) {
    const series = result?.series;
    currentTrend = result;
    const chart = $('#billing-trend-chart');
    if (!chart) return;
    chart.classList.toggle('is-line', chartType === 'line');
    if (!series?.length) {
      chart.innerHTML = '<div class="billing-empty">暂无消耗记录</div>';
      return;
    }
    if (chartType === 'line') {
      renderLineChart(chart, series, result.period, result.granularity);
      return;
    }
    const maxVal = Math.max(0.001, ...series.map((s) => Number(s.credits || 0)));
    chart.innerHTML = series.map((item) => {
      const val = Number(item.credits || 0);
      const pct = Math.max(3, Math.round((val / maxVal) * 100));
      const rawLabel = String(item.bucket_start || '');
      const lbl = result.granularity === 'hour' ? rawLabel.slice(5, 16).replace('T', ' ') : rawLabel.slice(5, 10);
      return `<div class="billing-bar-col" title="${escapeHtml(rawLabel)}: ${val.toFixed(1)} Credits">`
        + `<span class="billing-bar-val">${val.toFixed(1)}</span>`
        + `<div class="billing-bar-track"><div class="billing-bar-fill" style="height:${pct}%"></div></div>`
        + `<span class="billing-bar-lbl">${escapeHtml(lbl)}</span></div>`;
    }).join('');
  }

  const apiGet = (path, params) => fetchJson(apiUrl(path, params), { signal: AbortSignal.timeout(VIEWER_REQUEST_TIMEOUT_MS) });

  const GROUP_FIELDS = { meter: 'meter_key', stage: 'stage', user: 'user_id', agent: 'agent_id', session: 'session_id' };
  const unitMeta = (unit) => currentCatalog()?.metric_units?.[unit];

  function resetCatalog() {
    policyCatalog = null;
    if (meterFilterEl) meterFilterEl.innerHTML = defaultMeterOptions;
    if (groupEl) groupEl.innerHTML = defaultGroupOptions;
  }

  function replaceOptions(select, choices, preferred) {
    if (!select || !choices.length) return;
    const previous = select.value;
    select.replaceChildren(...choices.map(([key, label]) => new Option(label, key)));
    select.value = choices.some(([key]) => key === previous) ? previous : preferred;
    if (!select.selectedOptions.length) select.selectedIndex = 0;
  }

  async function loadCatalog(currentId, refresh = false) {
    const cached = currentCatalog();
    if (cached && !refresh) return cached;
    const scope = { account: currentAccount(), credential: state.apiKey, role: roleName() };
    const data = await apiGet('/api/v1/billing/pricing', accountParams());
    if (currentId !== reqId || !catalogMatches(scope)) return null;
    policyCatalog = { ...scope, data };
    const meterLabels = new Map(Object.entries(CAPABILITIES));
    for (const cap of data.capabilities || []) {
      if (cap.id && cap.label) meterLabels.set(cap.id, cap.label);
    }
    replaceOptions(meterFilterEl, [['', '全部能力'], ...meterLabels], '');
    const dimensions = (data.analytics_dimensions || [])
      .filter((item) => Object.hasOwn(GROUP_FIELDS, item.key))
      .map((item) => [item.key, item.key === 'session' && !item.label.endsWith('（仅操作费用）')
        ? item.label + '（仅操作费用）' : item.label]);
    replaceOptions(groupEl, dimensions, 'meter');
    return data;
  }

  function fmtMetricScale(units, name) {
    const n = Number(units || 0);
    if (!Number.isFinite(n)) return '—';
    const meta = unitMeta(name);
    const divisor = Number(meta?.display_divisor || (name === 'duration_ms' ? 1000 : 1));
    const label = meta?.label || (name === 'duration_ms' ? '秒（不含重试）' : UNITS[name] || name || '次');
    return (n / (Number.isFinite(divisor) && divisor > 0 ? divisor : 1)).toLocaleString('en-US', {
      maximumFractionDigits: name === 'duration_ms' ? 2 : 3,
    }) + ' ' + label;
  }

  async function loadOverview(currentId) {
    const baseParams = periodParams();
    const groupBy = groupEl?.value || 'meter';
    const [summary, trend, quota] = await Promise.all([
      apiGet('/api/v1/billing/summary', { ...baseParams, group_by: groupBy }),
      apiGet('/api/v1/billing/usage', { ...baseParams, granularity: granEl?.value || 'day' }),
      apiGet('/api/v1/billing/quota', baseParams.account_id ? { account_id: baseParams.account_id } : {}),
    ]);
    if (currentId !== reqId) return;

    const totalCredits = Number(trend.total_credits || 0);
    const eventCount = (trend.series || []).reduce((total, bucket) => total + Number(bucket.events || 0), 0);
    $('#billing-kpi-credits').textContent = fmtCredits(totalCredits);
    $('#billing-kpi-events').textContent = `${eventCount.toLocaleString('en-US')} 条`;

    const admin = isAdminOrRoot();
    const limited = admin && quota.limit_credits > 0;
    const pct = Number(quota.usage_pct || 0);
    const actions = { degrade: '已降级', reject: '额度受限' };
    const status = quota.reason === 'quota_unavailable'
      ? '状态暂不可用'
      : actions[quota.action] || (quota.warning ? '已触发额度预警' : '正常');
    $('#billing-kpi-quota-label').textContent = admin ? '本月额度' : '配额状态';
    $('#billing-kpi-quota').textContent = limited ? pct.toFixed(1) + '%' : status;
    $('#billing-kpi-quota-meta').textContent = limited
      ? fmtCredits(quota.used_credits, 3) + ' / ' + fmtCredits(quota.limit_credits, 3)
      : admin && quota.reason !== 'quota_unavailable' ? '未设上限' : '';
    const fill = $('#billing-quota-fill');
    const bar = fill.parentElement;
    bar.hidden = !limited;
    bar.classList.toggle('warn', Boolean(quota.warning) && pct < 100);
    bar.classList.toggle('exceeded', pct >= 100);
    fill.style.width = Math.min(100, Math.max(0, pct)) + '%';

    if (admin) {
      $('#billing-kpi-plan').textContent = quota.plan_name || quota.plan_id || '按量计费';
      $('#billing-kpi-policy').textContent = OVERAGES[quota.overage_action] || STATUSES[quota.status] || '';
      $('#billing-kpi-balance').textContent = '余额 ' + fmtCredits(quota.balance_credits, 3);
    }

    renderTrend(trend);

    const keyField = GROUP_FIELDS[groupBy] || 'meter_key';
    const dimTitle = groupEl?.selectedOptions[0]?.textContent || '记忆能力';
    const rows = (summary.breakdown || []).map((r) => {
      const credits = Number(r.credits || 0);
      const rawKey = r[keyField] || '';
      const label = groupBy === 'meter' ? capabilityName(rawKey) : (rawKey || '租户级');
      return [label, Number(r.events ?? 0).toLocaleString('en-US'), fmtCredits(credits, 2), totalCredits > 0 ? `${((credits / totalCredits) * 100).toFixed(1)}%` : '0.0%'];
    });
    renderTable(
      $('#billing-breakdown-wrap'),
      [{ label: dimTitle }, { label: '计费记录', num: true }, { label: '消耗 Credits', num: true }, { label: '占全账期', num: true }],
      rows,
      groupBy === 'session' ? '该账期暂无会话操作费用' : '暂无账单构成记录',
    );
  }

  function openEventDetail(idx) {
    const ev = usageEvents[idx];
    if (!ev || !detailDialog || !detailFields) return;
    const unitStr = fmtMetricScale(ev.input_units, ev.unit_name);
    const metadata = ev.metadata || {};
    const rows = [
      ['记忆能力', capabilityName(ev.meter_key)],
      ['执行阶段', STAGES[ev.stage] || ev.stage || '—'],
      ['消耗 Credits', fmtCredits(ev.credits, 3)],
      ['调用入口', TRANSPORTS[ev.transport] || ev.transport || '—'],
      ['计量规模', unitStr],
      ['用户 / Agent', `${ev.user_id || '—'} / ${ev.agent_id || '—'}`],
      ['会话 ID', ev.session_id ? `<code>${escapeHtml(ev.session_id)}</code>` : '—', true],
      ['时间 (UTC)', String(ev.occurred_at || '').replace('T', ' ').slice(0, 19)],
      ['费率版本', `v${ev.rate_card_version ?? 1}`],
      ['流水编号', ev.event_id ? `<code>${escapeHtml(ev.event_id)}</code>` : '—', true],
    ];
    if (metadata.effective_duration_ms != null) {
      const duration = fmtMetricScale(metadata.effective_duration_ms, 'duration_ms');
      const retry = Number(metadata.retry_count || 0);
      const excluded = retry > 0 ? ' · 排除 ' + retry + ' 次重试（'
        + (Number(metadata.retry_excluded_ms || 0) / 1000).toFixed(2) + ' 秒）' : '';
      rows.push(['有效耗时', duration + excluded]);
    }
    detailFields.innerHTML = rows.map(([k, v, raw]) => `<dt>${escapeHtml(k)}</dt><dd>${raw ? v : escapeHtml(v)}</dd>`).join('');
    detailDialog.showModal();
  }

  async function loadUsage(currentId, page = usagePage) {
    const params = { ...periodParams(), granularity: 'raw', limit: 50 };
    if (meterFilterEl?.value) params.meter_key = meterFilterEl.value;
    if (usageCursors[page]) params.cursor = usageCursors[page];
    const prev = $('#billing-usage-prev'), next = $('#billing-usage-next');
    prev.disabled = next.disabled = true;
    let data;
    try {
      data = await apiGet('/api/v1/billing/usage', params);
      if (currentId !== reqId) return;
      usagePage = page;
      usageCursors.length = page + 1;
      if (data.next_cursor) usageCursors.push(data.next_cursor);
    } finally {
      if (currentId === reqId) {
        prev.disabled = usagePage === 0;
        next.disabled = !usageCursors[usagePage + 1];
      }
    }
    setStatus('');
    usageEvents = data.events || [];
    const rows = usageEvents.map((ev, idx) => {
      const time = String(ev.occurred_at || '').replace('T', ' ').slice(0, 19);
      const cap = capabilityName(ev.meter_key);
      return [
        time,
        cap,
        ev.user_id || '—',
        fmtCredits(ev.credits, 2),
        { html: `<button type="button" class="billing-detail-btn" data-event-idx="${idx}" aria-label="查看 ${escapeHtml(cap)} ${escapeHtml(time)} 详情">详情</button>` },
      ];
    });
    renderTable(
      $('#billing-usage-wrap'),
      [{ label: '时间 (UTC)' }, { label: '操作' }, { label: '用户' }, { label: '消耗 Credits', num: true }, { label: '详情', num: true }],
      rows,
      '暂无操作明细',
    );
    $('#billing-usage-page').textContent = `第 ${usagePage + 1} 页`;
  }

  const ledgerWrap = $('#billing-ledger-wrap');
  ledgerWrap.insertAdjacentHTML('afterend', '<div class="billing-pager" hidden><span aria-live="polite"></span><div>'
    + '<button class="secondary-button" type="button">上一页</button>'
    + '<button class="secondary-button" type="button">下一页</button></div></div>');
  const ledgerPager = ledgerWrap.nextElementSibling;
  const [ledgerPrev, ledgerNext] = ledgerPager.querySelectorAll('button');
  let ledgerPage = 0;
  let ledgerCursors = [''];
  ledgerPrev.addEventListener('click', () => load(ledgerPage - 1));
  ledgerNext.addEventListener('click', () => load(ledgerPage + 1));

  async function loadWallet(currentId, page = ledgerPage) {
    const data = await apiGet('/api/v1/billing/ledger', { ...accountParams(), cursor: ledgerCursors[page] });
    if (currentId !== reqId) return;
    ledgerPage = page;
    ledgerCursors.length = page + 1;
    if (data.ledger?.truncated && data.ledger.next_cursor) ledgerCursors.push(data.ledger.next_cursor);
    ledgerPrev.disabled = page === 0;
    ledgerNext.disabled = !ledgerCursors[page + 1];
    ledgerPager.hidden = ledgerPrev.disabled && ledgerNext.disabled;
    ledgerPager.firstElementChild.textContent = '第 ' + (page + 1) + ' 页';
    const quota = data.quota || {};

    $('#billing-wallet-plan').textContent = quota.plan_name || quota.plan_id || '按量计费';
    $('#billing-wallet-limit').textContent = quota.limit_credits > 0 ? fmtCredits(quota.limit_credits, 3) + ' / 月' : '';
    $('#billing-wallet-balance').textContent = fmtCredits(quota.balance_credits, 3);
    $('#billing-wallet-status').textContent = STATUSES[quota.status] || '正常';
    const overage = OVERAGES[quota.overage_action] || '';
    $('#billing-wallet-policy').textContent = quota.alert_threshold_pct == null
      ? overage : quota.alert_threshold_pct + '% 预警 · ' + overage;

    const rows = (data.ledger?.entries || []).map((e) => {
      const delta = Number(e.delta_credits || 0);
      return [
        String(e.created_at || '').replace('T', ' ').slice(0, 19),
        LEDGERS[e.entry_type] || e.entry_type || '—',
        `${delta > 0 ? '+' : ''}${fmtCredits(delta, 3)}`,
        fmtCredits(e.balance_after_credits, 3),
        e.note || '—',
      ];
    });
    renderTable(
      ledgerWrap,
      [{ label: '时间 (UTC)' }, { label: '类型' }, { label: '变动 Credits', num: true }, { label: '变动后余额', num: true }, { label: '备注' }],
      rows,
      '暂无额度变动记录',
    );
  }

  function formatRuleFormula(r) {
    const base = Number(r.base_credits || 0);
    const step = Number(r.step_credits || 0);
    const unitStep = Number(r.unit_step || 1);
    if (base === 0 && step === 0) return '免费（0 Credits）';
    if (step === 0) return `${base} Credits / 次`;
    const metric = r.metric || (r.meter_key === 'op.trace.ingest' ? 'events' : 'chars');
    const stepSize = metric === 'duration_ms' ? unitStep / 1000 : unitStep;
    const unitTxt = `${stepSize.toLocaleString('en-US')} ${metric === 'duration_ms' ? '秒' : UNITS[metric] || metric}`;
    const formula = base > 0 ? `基础 ${base} Credits + 每 ${unitTxt} ${step} Credits` : `每 ${unitTxt} ${step} Credits`;
    return `${formula}（合计四舍五入至 0.001 Credits）`;
  }

  const rateForm = $('#billing-rate-form');
  const rateSelect = $('#billing-rate-rule');
  const rateMetric = $('#billing-rate-metric');
  const rateGovernance = $('#billing-rate-governance');
  const rateLabel = $('#billing-rate-label');
  const rateExempt = $('#billing-rate-exempt');
  const rateBase = $('#billing-rate-base');
  const rateUnits = $('#billing-rate-step-units');
  const rateStep = $('#billing-rate-step-price');
  const rateSave = $('#billing-rate-save');
  let editRules = new Map();
  let pendingEdit = null;

  function governanceFor(rule) {
    return rule.editable_governance === true
      ? currentCatalog()?.capabilities?.find((cap) => cap.id === rule.meter_key)
      : null;
  }

  function showRateRule() {
    const rule = editRules.get(rateSelect.value);
    if (!rule) return;
    const metric = rule.metric || rule.unit_name || '';
    const choices = rule.editable_metrics || [];
    const labels = (name) => (name === metric && rule.unit_label) || unitMeta(name)?.label || name || '按规则配置';
    rateMetric.replaceChildren(...choices.map((name) => new Option(labels(name), name)));
    if (!choices.includes(metric)) {
      const current = new Option(labels(metric), metric);
      current.disabled = true;
      rateMetric.prepend(current);
    }
    rateMetric.value = metric;
    rateMetric.disabled = !choices.some((name) => name !== metric);
    $('#billing-rate-metric-help').textContent = rateMetric.disabled
      ? '此规则使用固定计量指标。可调整价格和计量步长。'
      : '选择该能力已支持的计量指标，计量步长按所选指标生效。';
    $('#billing-rate-scope').textContent = '费率卡 ' + rule.rate_card_id + ' · v' + rule.version + ' · 影响使用该费率卡的租户';
    const governed = governanceFor(rule);
    rateGovernance.hidden = rateGovernance.disabled = !governed;
    rateLabel.value = governed?.label || '';
    rateExempt.value = String(Boolean(governed?.quota_exempt));
    rateBase.value = rule.base_credits_decimal;
    rateUnits.value = rule.unit_step_decimal;
    rateStep.value = rule.step_credits_decimal;
  }

  function renderPolicyEditor(data) {
    editRules = new Map();
    rateForm.hidden = true;
    if (!isRoot()) return;
    for (const rule of data?.rules || []) {
      if (rule.editable !== true) continue;
      const id = JSON.stringify([rule.rate_card_id, rule.meter_key, rule.billing_mode, rule.sub_operation]);
      editRules.set(id, rule);
    }
    replaceOptions(rateSelect, [...editRules].map(([id, rule]) => {
      const operation = rule.display_sub_operation ?? rule.sub_operation;
      const label = rule.tag || (operation === '*' ? '默认' : STAGES[operation] || operation);
      return [id, [capabilityName(rule.meter_key), rule.rate_card_id, rule.billing_mode, label,
        ...(rule.transports || []).map(entry => TRANSPORTS[entry] || entry),
        ...(rule.stages || []).map(stage => STAGES[stage] || stage),
      ].join(' · ')];
    }), '');
    if (!editRules.size) return;
    rateForm.hidden = false;
    showRateRule();
  }

  async function submitRate(ev) {
    ev.preventDefault();
    const rule = editRules.get(rateSelect.value);
    if (migrationTreeInvalidated() || rateForm.hidden || !isRoot() || !rule || pendingEdit || !rateForm.reportValidity()) return;
    const scope = { account: currentAccount(), credential: state.apiKey, role: roleName() };
    pendingEdit = scope;
    const isCurrent = () => pendingEdit === scope && catalogMatches(scope);
    const params = accountParams();
    const body = {
      rate_card_id: rule.rate_card_id,
      meter_key: rule.meter_key,
      billing_mode: rule.billing_mode,
      sub_operation: rule.sub_operation,
      expected_version: rule.version,
      base_credits: rateBase.value,
      unit_step: rateUnits.value,
      step_credits: rateStep.value,
    };
    if (!rateMetric.disabled && rateMetric.value !== rule.metric && rule.editable_metrics?.includes(rateMetric.value)) {
      body.metric = rateMetric.value;
    }
    const governed = governanceFor(rule);
    if (governed) {
      if (rateLabel.value !== governed.label) body.label = rateLabel.value.trim();
      const exempt = rateExempt.value === 'true';
      if (exempt !== governed.quota_exempt) body.quota_exempt = exempt;
    }
    rateSave.disabled = true;
    try {
      await fetchJson(apiUrl('/api/v1/admin/billing/policy', params), {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(VIEWER_REQUEST_TIMEOUT_MS),
      });
      if (!isCurrent()) return;
      policyCatalog = null;
      markWriteStale('pricing');
      setStatus('已发布费率。');
      if (activeTab === 'pricing') await load();
    } catch (err) {
      if (!isCurrent()) return;
      if (err.status === 409) {
        policyCatalog = null;
        markWriteStale('pricing');
        setStatus('费率已更新。已重新加载最新版本，请核对后再提交。', 'error');
        if (activeTab === 'pricing') await load();
      } else {
        setStatus(err.message || '发布失败。', 'error');
      }
    } finally {
      if (pendingEdit === scope) {
        pendingEdit = null;
        rateSave.disabled = false;
      }
    }
  }

  async function loadPricing(currentId) {
    const data = await loadCatalog(currentId, true);
    if (!data) return;
    const policy = data.policy_id && data.policy_id !== 'default' ? data.policy_id + ' · ' : '';
    renderPolicyEditor(data);
    if ($('#billing-pricing-version')) $('#billing-pricing-version').textContent = policy + 'v' + (data.rate_card_version ?? 1);

    const grouped = new Map();
    for (const rule of data.rules || []) {
      if (String(rule.meter_key).startsWith('storage.')) continue;
      const rows = grouped.get(rule.meter_key) || [];
      grouped.set(rule.meter_key, [...rows, rule]);
    }
    const rows = Array.from(grouped.entries()).map(([meter, rules]) => {
      const units = [...new Set(rules.map((rule) => rule.unit_label).filter(Boolean))];
      const formula = rules.map((rule) => {
        const operation = rule.display_sub_operation ?? rule.sub_operation;
        const stageLabels = (rule.stages || []).map(stage => STAGES[stage] || stage);
        const entryLabels = (rule.transports || []).map(entry => TRANSPORTS[entry] || entry);
        const routeLabel = [...entryLabels, ...stageLabels].join(' / ');
        const name = operation?.startsWith('metric:') ? (rule.tag ? '' : rule.unit_label) : operation === '*'
          ? (rules.length > 1 && !routeLabel ? '默认' : '') : operation;
        const labels = [routeLabel, rule.tag, name, rule.billing_mode === '*' ? '' : rule.billing_mode];
        const qualifier = [...new Set(labels.filter(Boolean))].join(' · ');
        return [qualifier, rule.formula || formatRuleFormula(rule)].filter(Boolean).join(' ');
      }).join('；');
      return [capabilityName(meter), units.join(' / ') || '—', formula];
    });
    renderTable($('#billing-pricing-wrap'), [{ label: '记忆能力' }, { label: '计量单位' }, { label: '计费规则' }], rows, '暂无计费标准');
  }

  function showDisabled() {
    bodyEl.hidden = true;
    disabledEl.hidden = false;
    setStatus('');
  }

  async function load(pageTarget) {
    if (migrationTreeInvalidated()) { retryMigrationDirectory(); return; }
    reflectRoleVisibility();
    const currentId = ++reqId;
    const credential = state.apiKey;
    if (state.tenantScope?.billing_enabled === false) return showDisabled();
    if (!roleName()) {
      if (state.apiKey && !state.tenantScope) return loadTree();
      bodyEl.hidden = disabledEl.hidden = true;
      return setStatus('需要授权的 API Key 才能查看计费。');
    }
    try {
      disabledEl.hidden = true;
      if (policyCatalog && !catalogMatches(policyCatalog)) resetCatalog();
      if (activeTab === 'overview' || activeTab === 'usage') {
        await loadCatalog(currentId).catch(() => null);
        if (currentId !== reqId) return;
      }
      if (activeTab === 'overview') await loadOverview(currentId);
      else if (activeTab === 'usage') await loadUsage(currentId, pageTarget);
      else if (activeTab === 'wallet') await loadWallet(currentId, pageTarget);
      else if (activeTab === 'pricing') await loadPricing(currentId);
      if (currentId === reqId) { bodyEl.hidden = false; loadedTab = activeTab; carriedTab = null; }
    } catch (err) {
      if (currentId !== reqId) return;
      if (err.status === 401 && credential === state.apiKey) {
        setConnection(false);
        openSettings('API Key 无效，请重新填写。');
      }
      if (err.code === 'BILLING_DISABLED' || (err.status === 503 && String(err.message || '').toLowerCase().includes('disabled'))) {
        return showDisabled();
      }
      setStatus(err.status === 403 ? '当前角色无权访问该计费视图。' : (err.message || '加载失败。'), 'error');
    }
  }

  async function triggerExport(fmt) {
    if (migrationTreeInvalidated() || !isAdminOrRoot() || (isRoot() && $('#account-select').value !== currentAccount())) return;
    const scope = state.tenantScope;
    const account = currentAccount();
    const revision = state.migrationRevision;
    const isCurrent = () => scope === state.tenantScope && account === currentAccount() && revision === state.migrationRevision;
    try {
      const url = apiUrl('/api/v1/billing/export', { ...periodParams(), format: fmt });
      const res = await fetch(url, { headers: requestHeaders(), signal: AbortSignal.timeout(VIEWER_REQUEST_TIMEOUT_MS) });
      if (!res.ok) throw new Error(`导出失败 (HTTP ${res.status})`);
      const blob = await res.blob();
      if (!isCurrent()) return;
      const dlUrl = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = dlUrl;
      a.download = `ogmemory-billing-${state.accountId || 'account'}.${fmt}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(dlUrl);
      setStatus(`已导出 ${fmt.toUpperCase()} 账单。`);
    } catch (err) {
      if (isCurrent()) setStatus(err.message || '导出失败。', 'error');
    }
  }

  async function submitTopup(ev) {
    ev.preventDefault();
    if (migrationTreeInvalidated() || !isRoot() || $('#account-select').value !== currentAccount()) return;
    const acct = currentAccount();
    const input = $('#billing-topup-amount');
    const amount = input.value;
    if (!acct || !input.checkValidity()) return setStatus('请输入大于 0 的 Credits 数量，精确到小数点后三位。', 'error');
    const entryType = $('#billing-topup-type').value;
    const note = $('#billing-topup-note').value.trim();
    const storageKey = topupStorageKey(state.tenantScope, acct);
    const sameTopup = () => isRoot() && storageKey === topupStorageKey(state.tenantScope, currentAccount());
    const stored = sessionStorage.getItem(storageKey);
    const draft = stored ? JSON.parse(stored) : {
      entry_type: entryType, delta_credits: amount, note,
      idempotency_key: 'viewer:' + crypto.getRandomValues(new Uint32Array(4)).join('-'),
    };
    if (draft.entry_type !== entryType || draft.delta_credits !== amount || draft.note !== note) return restoreTopup(draft);
    const btn = $('#billing-topup-submit');
    if (btn?.disabled) return;
    if (btn) btn.disabled = true;
    try {
      if (!stored) sessionStorage.setItem(storageKey, JSON.stringify(draft));
      const result = await fetchJson(apiUrl(`/api/v1/admin/billing/accounts/${encodeURIComponent(acct)}/credits`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(draft),
        signal: AbortSignal.timeout(VIEWER_REQUEST_TIMEOUT_MS),
      });
      if (result.entry?.idempotency_key !== draft.idempotency_key) throw new Error('入账结果待确认，请重试原请求。');
      sessionStorage.removeItem(storageKey);
      if (!sameTopup()) return;
      input.value = $('#billing-topup-note').value = '';
      markWriteStale('wallet');
      setStatus(`已为 ${acct} 入账 ${fmtCredits(amount, 3)}。`);
      if (state.view === 'billing' && activeTab === 'wallet' && acct === $('#account-select').value) await load(0);
    } catch (err) {
      if (err.status === 400) sessionStorage.removeItem(storageKey);
      if (sameTopup()) {
        setStatus(err.message || '入账失败。', 'error');
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function markWriteStale(tab) {
    // Normal writes already reload their tab. Fence interrupted reloads
    // without changing ordinary write presentation outside migration.
    if (directorySuspension || carriedTab === tab) markTabStale(tab);
    else if (loadedTab === tab) loadedTab = null;
  }

  function markTabStale(tab) {
    if (loadedTab === tab) loadedTab = null;
    if (carriedTab === tab) carriedTab = null;
    const fields = {
      overview: ['kpi-credits', 'kpi-events', 'kpi-quota', 'kpi-quota-meta', 'kpi-plan',
        'kpi-policy', 'kpi-balance', 'trend-chart', 'breakdown-wrap'],
      usage: ['usage-wrap', 'usage-page', 'detail-fields'],
      wallet: ['wallet-plan', 'wallet-limit', 'wallet-balance', 'wallet-status', 'wallet-policy', 'ledger-wrap'],
      pricing: ['pricing-wrap', 'pricing-version'],
    };
    for (const field of fields[tab]) $('#billing-' + field).replaceChildren();
    if (tab === 'overview') {
      currentTrend = null;
      const fill = $('#billing-quota-fill');
      fill.style.width = '0%';
      fill.parentElement.hidden = true;
    } else if (tab === 'usage') {
      resetUsagePaging();
      usageEvents = [];
      $('#billing-usage-prev').disabled = $('#billing-usage-next').disabled = true;
    } else if (tab === 'wallet') {
      ledgerPage = 0;
      ledgerCursors = [''];
      ledgerPager.firstElementChild.replaceChildren();
      ledgerPager.hidden = true;
      ledgerPrev.disabled = ledgerNext.disabled = true;
    } else if (tab === 'pricing') {
      // Keep form values, but never show or submit an unverified editor.
      rateForm.hidden = true;
      policyCatalog = null;
    }
  }

  // Migration replaces business data, not billing policies/ledger/usage.
  // Hide the view until its account/role is verified; do not erase a draft.
  function suspendDirectory() {
    if (!directorySuspension) directorySuspension = {
      visible: state.view === 'billing' && !bodyEl.hidden,
      tab: activeTab,
    };
    reqId += 1;
    const keep = directorySuspension.visible && directorySuspension.tab === loadedTab
      && ['pricing', 'wallet'].includes(loadedTab) ? loadedTab : null;
    for (const tab of Object.keys(panels)) if (tab !== keep) markTabStale(tab);
    const restoreFocus = detailDialog?.open && state.view === 'billing' && !$('#billing-view').hidden;
    bodyEl.hidden = disabledEl.hidden = statusEl.hidden = true;
    exportCsvBtn.hidden = exportJsonBtn.hidden = true;
    if (detailDialog?.open) detailDialog.close();
    if (restoreFocus) $('#billing-refresh').focus({ preventScroll: true });
  }

  function resumeDirectory() {
    const previous = directorySuspension;
    directorySuspension = null;
    if (!previous || state.view !== 'billing' || !previous.visible
        || !['pricing', 'wallet'].includes(activeTab) || previous.tab !== activeTab || loadedTab !== activeTab
        || state.tenantScope?.billing_enabled === false) return false;
    reflectRoleVisibility();
    bodyEl.hidden = false;
    carriedTab = activeTab;
    statusEl.hidden = !statusEl.textContent;
    return true;
  }

  function reset() {
    directorySuspension = null;
    loadedTab = carriedTab = null;
    reqId += 1;
    ledgerPage = 0;
    ledgerCursors = [''];
    ledgerPager.hidden = true;
    currentTrend = null;
    pendingEdit = null;
    rateSave.disabled = false;
    renderPolicyEditor(null);
    rateForm.reset();
    rateSelect.replaceChildren();
    rateMetric.replaceChildren();
    $('#billing-rate-scope').replaceChildren();
    bodyEl.hidden = true;
    if (detailDialog?.open) detailDialog.close();
    $('#billing-topup-form').reset();
    const details = [
      'kpi-credits', 'kpi-events', 'kpi-quota', 'kpi-quota-meta', 'kpi-plan', 'kpi-policy', 'kpi-balance',
      'trend-chart', 'breakdown-wrap', 'usage-wrap', 'detail-fields', 'pricing-wrap', 'pricing-version',
      'wallet-plan', 'wallet-limit', 'wallet-balance', 'wallet-status', 'wallet-policy', 'ledger-wrap',
    ];
    for (const id of details) $('#billing-' + id).replaceChildren();
    resetUsagePaging();
    usageEvents = [];
    resetCatalog();
    setStatus('');
  }

  tabButtons.forEach((btn) => {
    btn.addEventListener('click', () => selectTab(btn.dataset.billingTab));
    btn.addEventListener('keydown', (ev) => {
      const visible = tabButtons.filter((b) => !b.hidden);
      const idx = visible.indexOf(btn);
      if (idx < 0) return;
      const next = ev.key === 'ArrowRight' ? (idx + 1) % visible.length
        : ev.key === 'ArrowLeft' ? (idx - 1 + visible.length) % visible.length
        : ev.key === 'Home' ? 0 : ev.key === 'End' ? visible.length - 1 : -1;
      if (next >= 0) { ev.preventDefault(); visible[next].focus(); selectTab(visible[next].dataset.billingTab); }
    });
  });
  Object.entries(panels).forEach(([key, panel]) => panel?.addEventListener('beforematch', () => selectTab(key)));

  $('#billing-usage-wrap')?.addEventListener('click', (ev) => {
    const btn = ev.target.closest('[data-event-idx]');
    if (btn) openEventDetail(Number(btn.dataset.eventIdx));
  });
  if (detailDialog && !('closedBy' in HTMLDialogElement.prototype)) {
    const isOutside = (e) => {
      const r = detailDialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOut = false;
    detailDialog.addEventListener('pointerdown', (e) => { pressedOut = isOutside(e); });
    detailDialog.addEventListener('pointerup', (e) => { if (pressedOut && isOutside(e)) detailDialog.close(); });
  }
  for (const button of rangeButtons) {
    button.addEventListener('click', () => {
      if (selectedRange === button.dataset.billingRange) return;
      selectedRange = button.dataset.billingRange;
      periodEnd = Date.now();
      for (const item of rangeButtons) item.setAttribute('aria-pressed', String(item === button));
      resetUsagePaging();
      load(0);
    });
  }
  for (const button of chartButtons) {
    button.addEventListener('click', () => {
      chartType = button.dataset.billingChart;
      for (const item of chartButtons) item.setAttribute('aria-pressed', String(item === button));
      renderTrend(currentTrend);
    });
  }
  rateSelect.addEventListener('change', showRateRule);
  rateForm.addEventListener('submit', submitRate);
  groupEl?.addEventListener('change', () => load());
  granEl?.addEventListener('change', () => load());
  meterFilterEl?.addEventListener('change', () => { resetUsagePaging(); load(0); });
  $('#billing-refresh')?.addEventListener('click', () => {
    periodEnd = Date.now();
    resetUsagePaging();
    policyCatalog = null;
    setStatus('');
    load(0);
  });
  exportCsvBtn?.addEventListener('click', () => triggerExport('csv'));
  exportJsonBtn?.addEventListener('click', () => triggerExport('json'));
  $('#billing-topup-form')?.addEventListener('submit', submitTopup);
  $('#billing-usage-prev')?.addEventListener('click', () => load(usagePage - 1));
  $('#billing-usage-next')?.addEventListener('click', () => load(usagePage + 1));

  return { load, reset, selectTab, suspendDirectory, resumeDirectory };
})();
