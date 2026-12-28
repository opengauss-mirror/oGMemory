"use strict";

window.createBotIdentity = function ({api, adminApi, state, $, el, button, option, dialog, closeDialog, query, requestId, refreshTarget, changed, embedded}) {
  let actor = {}, target = null, bindings = [], selected = "", context = null;
  let generation = 0, previewRequest = 0, previewTimer, busy = false, initialized = false, error = "";
  let activeConfigureCleanup = null;
  const cloneScope = value => ({memory_scope: "authorized", memory_owners: [...(value?.memory_owners || [])], resource_ids: [...(value?.resource_ids || [])], knowledge_base_ids: [...(value?.knowledge_base_ids || [])]});
  const targetKey = () => `${target?.account_id || ""}/${target?.user_id || ""}`;
  // 独立 /bot 与嵌入 iframe 可在同一标签页使用不同凭据，身份缓存按入口分命名空间，
  // 避免任一入口的读取校验或换 Key 清理波及另一入口仍有效的缓存。
  const entry = embedded ? "embedded" : "standalone";
  const storageKey = name => `memorybot.${entry}.${name}.${targetKey()}`;
  const binding = () => bindings.find(item => item.binding_id === selected);
  const scope = () => state.draftScope || cloneScope(binding()?.default_scope);
  const managed = () => ["ROOT", "ADMIN"].includes(String(actor.role || "").toUpperCase());
  const targetStorageKey = () => `memorybot.${entry}.target.${actor.role || ""}/${actor.account_id || ""}/${actor.user_id || ""}`;
  // 身份缓存统一携带凭据代次（API Key 的 FNV-1a 摘要，非明文）。宿主换 Key
  // 清空分区缓存后，旧 iframe 的在途写回代次不匹配，读取时判定失效并就地清除，
  // 避免恢复旧会话/绑定，也避免旧凭据残留在 sessionStorage。
  function credentialTags() {
    // 同一标签页的独立与嵌入入口可能各持一把 Key：旧缓存归属需对两把都做匹配。
    const keys = [state.key || ""];
    for (const name of ["memorybot.apiKey", "ogmemory-viewer-api-key"]) {
      const value = sessionStorage.getItem(name);
      if (value && !keys.includes(value)) keys.push(value);
    }
    return keys.map(key => {
      let hash = 0x811c9dc5;
      for (let index = 0; index < key.length; index += 1) {
        hash ^= key.charCodeAt(index);
        hash = Math.imul(hash, 0x01000193) >>> 0;
      }
      return hash.toString(16);
    });
  }
  function credentialTag() { return credentialTags()[0]; }
  // 迁移台账（按入口命名空间隔离）：记录本入口已处理过的旧键，使入口自身的
  // 后续清理（注册完成、新建会话等）在刷新后不被旧键回灌；另一入口的
  // 首次迁移使用它自己的台账，不受影响。
  const migratedLedgerKey = () => `memorybot.${entry}.migratedLegacy`;
  function migratedLedger() {
    try {
      const list = JSON.parse(sessionStorage.getItem(migratedLedgerKey()) || "[]");
      return new Set(Array.isArray(list) ? list : []);
    } catch { return new Set(); }
  }
  function rememberMigrated(legacy) {
    // 台账必须持久化成功：它是副本被入口清理后的唯一防回灌记录，写入失败
    // 时向上抛出中止本次迁移（旧键保留，下次加载重试）。
    const ledger = migratedLedger();
    ledger.add(legacy);
    sessionStorage.setItem(migratedLedgerKey(), JSON.stringify([...ledger]));
  }
  // 换 Key 黑名单（按入口命名空间隔离）：裸会话指针与凭据语义绑定（换 Key
  // 后不应恢复旧会话），凭据更换事件把当时的裸会话键记入此处，迁移跳过
  // 认领；注册草稿幂等键可安全重放，不受黑名单影响。
  const blockedLegacyKey = () => `memorybot.${entry}.blockedLegacy`;
  function blockedLegacy() {
    try {
      const list = JSON.parse(sessionStorage.getItem(blockedLegacyKey()) || "[]");
      return new Set(Array.isArray(list) ? list : []);
    } catch { return new Set(); }
  }
  function blockLegacySession(keys) {
    if (!keys.length) return;
    const blocked = blockedLegacy();
    for (const name of keys) blocked.add(name);
    sessionStorage.setItem(blockedLegacyKey(), JSON.stringify([...blocked]));
  }
  function writeCache(fullKey, value) { sessionStorage.setItem(fullKey, JSON.stringify({tag: credentialTag(), value})); }
  // 读取分区缓存当前的凭据标记（未包装/解析失败返回 undefined，视为可覆盖的过期数据）。
  function storedTag(fullKey) {
    try {
      const saved = JSON.parse(sessionStorage.getItem(fullKey) || "null");
      return saved && typeof saved === "object" && "tag" in saved ? saved.tag : undefined;
    } catch { return undefined; }
  }
  function readCache(fullKey) {
    try {
      const saved = JSON.parse(sessionStorage.getItem(fullKey) || "null");
      if (saved && saved.tag === credentialTag()) return saved.value;
    } catch {}
    sessionStorage.removeItem(fullKey);
    return null;
  }
  // 升级迁移：入口命名空间引入前的旧版身份缓存（同一 Key 刷新场景）迁入当前
  // 入口命名空间并清除旧键。必须保留在途注册草稿的恢复路径——否则重新提交
  // 注册会携带新的幂等键，服务端会创建重复身份。裸值无法区分属于哪个入口：
  // 复制（不删旧键）到当前入口分区，范围限定同一用户上下文，重放被服务端
  // 去重。分区已有一份有效标记的副本视为已迁移；过期写回（标记不符）覆盖
  // 为有效旧草稿。单键迁移失败（如配额不足）不影响其余键：旧键保留，下次
  // 加载重试。
  function migrateLegacyCache() {
    const legacyTarget = `memorybot.target.${actor.role || ""}/${actor.account_id || ""}/${actor.user_id || ""}`;
    const pairs = [[targetStorageKey(), legacyTarget, false]];
    if (target?.user_id) {
      for (const name of ["binding", "session", "registration"]) {
        pairs.push([storageKey(name), `memorybot.${name}.${targetKey()}`, name === "binding" || name === "session"]);
      }
    }
    for (const [key, legacy, stringOnly] of pairs) {
      try { migrateLegacyKey(key, legacy, stringOnly); } catch {}
    }
  }
  function migrateLegacyKey(key, legacy, stringOnly) {
    // 本入口已迁移过该旧键：跳过，避免入口自身清理后被再次导入。
    if (migratedLedger().has(legacy)) return;
    // 换 Key 后记录的遗留会话键：新凭据下不得恢复旧会话，跳过认领并终止复查。
    if (blockedLegacy().has(legacy)) { rememberMigrated(legacy); return; }
    const raw = sessionStorage.getItem(legacy);
    if (raw === null) return;
    let parsed;
    try { parsed = JSON.parse(raw); } catch { parsed = raw; }
    const tags = credentialTags();
    if (parsed && typeof parsed === "object" && "tag" in parsed && "value" in parsed) {
      // 过渡版包装自带归属标记：确认归属后再迁移/删除，避免清掉另一入口的草稿。
      if (!tags.includes(parsed.tag)) return;
      let target = key, value = parsed.value;
      if (parsed.tag !== credentialTag()) {
        // 归属另一入口：迁入该入口的命名空间（同一目标用户），保留原标记。
        target = key.replace(`memorybot.${entry}.`, `memorybot.${entry === "embedded" ? "standalone" : "embedded"}.`);
        // 该入口已有同一标记的副本视为已迁移；不同标记视为过期写回，覆盖。
        if (sessionStorage.getItem(target) !== null && storedTag(target) === parsed.tag) { sessionStorage.removeItem(legacy); return; }
        sessionStorage.setItem(target, JSON.stringify({tag: parsed.tag, value}));
        sessionStorage.removeItem(legacy);
        return;
      }
      // 分区已有有效副本视为已迁移；过期写回（标记不符）覆盖为有效旧草稿。
      if (sessionStorage.getItem(target) !== null && storedTag(target) === credentialTag()) { rememberMigrated(legacy); return; }
      if (stringOnly && typeof value !== "string") { sessionStorage.removeItem(legacy); return; }
      // 先写副本成功，再删除旧键并记台账：写入失败时旧键保留，下次加载重试。
      writeCache(target, value);
      sessionStorage.removeItem(legacy);
      return;
    }
    if (stringOnly && typeof parsed !== "string") { sessionStorage.removeItem(legacy); return; }
    // 分区已有有效副本视为已迁移；过期写回（标记不符）覆盖为有效旧草稿。
    if (sessionStorage.getItem(key) !== null && storedTag(key) === credentialTag()) { rememberMigrated(legacy); return; }
    // 副本持久化后才标记已迁移。若台账写入失败，撤销新副本并保留旧键，
    // 以免界面使用尚无防回灌记录的副本。
    writeCache(key, parsed);
    try {
      rememberMigrated(legacy);
    } catch (error) {
      sessionStorage.removeItem(key);
      throw error;
    }
  }
  function headers(result) {
    if (target?.account_id) result.set("X-Bot-Account-ID", target.account_id);
    if (target?.user_id) result.set("X-Bot-User-ID", target.user_id);
  }
  async function initialize() {
    initialized = false; render();
    const first = await api("/context");
    actor = first.actor || first;
    target = first.execution_identity || (first.registered_user && actor.user_id ? actor : null);
    context = first;
    migrateLegacyCache();
    if (managed()) {
      const saved = readCache(targetStorageKey());
      if (saved?.account_id && saved?.user_id) {
        target = saved;
        try { context = await api("/context"); }
        catch (failure) { target = first.execution_identity || null; sessionStorage.removeItem(targetStorageKey()); error = failure.message; }
      }
    }
    // 绑定/会话指针/注册草稿在 loadBindings 开头迁移（initialize 与
    // selectTarget 的公共路径，覆盖 ROOT/ADMIN 切换目标后切回的场景）。
    if (target?.user_id) await loadBindings();
    initialized = true;
    render();
    return Boolean(target?.user_id);
  }
  async function loadBindings() {
    // initialize 与 selectTarget 的公共路径：目标就绪后、读取目标缓存前迁移，
    // 覆盖 ROOT/ADMIN 升级后切回曾留有未完成注册的目标用户的场景。
    migrateLegacyCache();
    const version = ++generation;
    const result = await api("/identities");
    if (version !== generation) return;
    bindings = result.items || [];
    const saved = readCache(storageKey("binding"));
    selected = bindings.some(item => item.binding_id === saved) ? saved : result.default_binding_id || bindings.find(item => item.is_default)?.binding_id || bindings[0]?.binding_id || "";
    state.draftAgentId = binding()?.agent_id || "";
    state.draftScope = binding() ? cloneScope(binding().default_scope) : null;
    await refresh();
  }
  function reset() {
    generation += 1; previewRequest += 1; clearTimeout(previewTimer);
    actor = {}; target = null; bindings = []; selected = ""; context = null; busy = false; initialized = false; error = "";
    render();
  }
  function draftInput() {
    return {text: $("#message").value.trim(), file_ids: [...state.attachments.keys()], template_id: $("#chat-template").value || null, output_format: $("#chat-format").value || "markdown", delivery: {channel: "web"}};
  }
  function key() {
    return JSON.stringify([targetKey(), state.session?.session_id, selected, state.session?.scope || scope(), draftInput()]);
  }
  async function refresh() {
    const request = ++previewRequest, signature = key();
    clearTimeout(previewTimer);
    busy = true; error = ""; render();
    try {
      const body = {binding_id: state.session?.binding_id || selected || null, scope: state.session?.scope || scope(), input: draftInput()};
      if (state.session) body.session_id = state.session.session_id;
      const result = await api("/context-preview", {method: "POST", body});
      if (request !== previewRequest || signature !== key()) return;
      context = result.context || result;
      context.conversation_ready = result.ready ?? context.conversation_ready;
      if (result.issues?.length) context.blocking_reasons = result.issues;
    } catch (failure) {
      if (request !== previewRequest || signature !== key()) return;
      error = failure.message;
    } finally {
      if (request === previewRequest) { busy = false; render(); changed(); }
    }
    return true;
  }
  function queue() {
    previewRequest += 1; busy = true; clearTimeout(previewTimer); render();
    previewTimer = setTimeout(() => refresh(), 300);
  }
  function reason() {
    if (!state.key) return "连接工作空间后配置会话身份。";
    if (state.workspaceLoading) return "正在恢复工作空间…";
    if (state.connectionError) return state.connectionError.message;
    if (state.sessionLoading) return "正在打开会话并核对读取范围…";
    if (state.sending) return "正在提交消息…";
    if (!target?.user_id) return "请选择会话所属租户和执行用户。";
    if (!state.session && !selected) return "为当前用户创建 memoryBot 专用身份。";
    if (busy) return "正在核对身份、读取范围和消息…";
    if (error) return error;
    const reasons = context?.blocking_reasons || [];
    if (reasons.length) return reasons.map(item => item.message || item.code || String(item)).join("；");
    if (!context?.conversation_ready) return "请打开配置，核对专用身份与读取范围。";
    if (!$("#message").value.trim() && !state.attachments.size && !$("#chat-template").value) return "输入消息，或选择资料、模板后发送。";
    return "可以发送";
  }
  function canSubmit() {
    return Boolean(initialized && target?.user_id && (state.session || binding()?.state === "ready") &&
      !state.connectionError && !state.workspaceLoading && !state.sessionLoading);
  }
  function ready() { return canSubmit() && Boolean(context?.conversation_ready && !busy && !error); }
  function canCreateSession() {
    return Boolean(initialized && target?.user_id && binding()?.state === "ready" && !state.connectionError && !state.workspaceLoading && !state.sending);
  }
  function summary(current = context) {
    const identity = current?.execution_identity || target || {};
    const agent = current?.agent || (state.session ? {agent_id: state.session.agent_id, owner_user_id: identity.user_id} : binding()) || {};
    return `租户 ${identity.account_id || "待选择"} · 执行用户 ${identity.user_id || "待选择"} · 专用Agent ${agent.agent_id || "待创建"} · Agent归属 ${agent.owner_user_id || identity.user_id || "待确认"}`;
  }
  function detail(current = context) {
    const memory = current?.memory || {}, chosen = state.session?.scope || scope();
    const reads = memory.effective_owner_spaces || chosen.memory_owners || [];
    const writes = memory.write_owner_spaces || (target?.user_id && currentAgent() ? [`user:${target.user_id}`, `agent:${currentAgent()}`] : []);
    return `读取记忆：${reads.join("、") || "未选择"}；知识库 ${(chosen.knowledge_base_ids || []).length} 个\n写入归属：${writes.join("、") || "待配置"}`;
  }
  function render() {
    const region = $("#identity-summary");
    if (!region) return;
    $("#identity-owner").textContent = summary();
    $("#identity-read-write").textContent = detail();
    const message = reason(), hint = $("#composer-reason");
    hint.textContent = message;
    hint.hidden = ["可以发送", "输入消息，或选择资料、模板后发送。"].includes(message);
    $("#identity-status").textContent = busy ? "核对中" : context?.conversation_ready ? "身份就绪" : "需要配置";
    $("#identity-configure").disabled = !initialized || Boolean(state.connectionError) || state.workspaceLoading || state.sending || Boolean(state.sessionLoading);
  }
  function currentAgent() { return state.session?.agent_id || binding()?.agent_id || ""; }
  async function selectTarget(next) {
    if (targetKey() === `${next.account_id}/${next.user_id}`) return;
    generation += 1; previewRequest += 1; target = next; bindings = []; selected = ""; context = null;
    writeCache(targetStorageKey(), next);
    await refreshTarget();
    await loadBindings();
    await changed(true);
  }
  async function configure({forPlan = false, onClose} = {}) {
    const pane = el("div", null, "identity-config");
    const feedback = el("p", "", "form-error"); feedback.setAttribute("role", "alert"); feedback.hidden = true;
    let dialogVersion = 0, pending = false, activeScope = cloneScope(scope()), activeBinding = selected;
    let refreshChangedAccount, updateTargetActions;
    const catalogContext = () => {
      const active = bindings.find(item => item.binding_id === activeBinding);
      return {session: null, bindingId: active?.state === "ready" ? active.binding_id : null};
    };
    const showError = failure => { feedback.textContent = failure.message || String(failure); feedback.hidden = false; };
    const run = async callback => {
      if (pending) return;
      pending = true; feedback.hidden = true; pane.setAttribute("aria-busy", "true");
      // 页签仅切换显示、取消走统一关闭收尾，均无加载副作用：加载期间保持可用，
      // 接口慢时用户仍可退出或查看其他页签。
      for (const control of pane.querySelectorAll("button:not([data-keep-enabled])")) control.disabled = true;
      try { await callback(); } catch (failure) { showError(failure); }
      finally {
        try { await refreshChangedAccount?.(); } catch (failure) { showError(failure); }
        pending = false; pane.removeAttribute("aria-busy");
        for (const control of pane.querySelectorAll("button")) control.disabled = false;
        updateTargetActions?.();
      }
    };
    const tabs = el("div", null, "settings-tabs"), tabPanels = [];
    tabs.setAttribute("role", "tablist"); tabs.setAttribute("aria-label", "设置分类"); pane.append(tabs);
    function selectPanel(index, focus = false) {
      for (const [position, {tab, node}] of tabPanels.entries()) {
        const active = position === index;
        tab.setAttribute("aria-selected", String(active)); tab.tabIndex = active ? 0 : -1; node.hidden = !active;
      }
      if (focus) tabPanels[index].tab.focus();
    }
    function section(title) {
      const index = tabPanels.length, tab = el("button", title, "settings-tab"); tab.type = "button";
      tab.dataset.keepEnabled = ""; tab.id = `bot-settings-tab-${index}`; tab.setAttribute("role", "tab");
      const node = el("section", null, "settings-section");
      node.id = `bot-settings-panel-${index}`; node.setAttribute("role", "tabpanel"); node.setAttribute("aria-labelledby", tab.id);
      tab.setAttribute("aria-controls", node.id); tab.setAttribute("aria-selected", String(index === 0)); tab.tabIndex = index === 0 ? 0 : -1; node.hidden = index !== 0;
      tab.addEventListener("click", () => selectPanel(index));
      tab.addEventListener("keydown", event => {
        const next = {ArrowRight: (index + 1) % tabPanels.length, ArrowLeft: (index + tabPanels.length - 1) % tabPanels.length, Home: 0, End: tabPanels.length - 1}[event.key];
        if (next !== undefined) { event.preventDefault(); selectPanel(next, true); }
      });
      tabs.append(tab); tabPanels.push({tab, node});
      node.append(el("h3", title, "sr-only")); pane.append(node); return node;
    }
    const identitySection = section("会话身份");
    identitySection.append(el("p", target?.user_id ? `执行用户：${target.user_id}` : "请选择执行用户", "settings-user"));
    if (managed()) {
      const targets = el("div", null, "form-grid");
      const accountLabel = el("label", "租户"), account = el("select"); account.setAttribute("aria-label", "执行租户"); accountLabel.append(account);
      const userLabel = el("label", "执行用户"), user = el("select"); user.setAttribute("aria-label", "执行用户"); userLabel.append(user);
      const accountsMore = button("加载更多租户", "", undefined, "subtle"), usersMore = button("加载更多用户", "", undefined, "subtle");
      accountsMore.hidden = usersMore.hidden = true;
      const applyTarget = button("使用所选用户", "", undefined, "secondary");
      targets.append(accountLabel, userLabel, accountsMore, usersMore, applyTarget); identitySection.append(targets);
      let accountAfter, userAfter, accountChanged = false, usersForAccount = "";
      const validTarget = () => Boolean(account.value && account.value === usersForAccount && user.value);
      updateTargetActions = () => { applyTarget.disabled = pending || !validTarget(); };
      function clearUsers() {
        usersForAccount = "";
        userAfter = null; usersMore.hidden = true;
        user.replaceChildren(); option(user, "", "选择执行用户");
        updateTargetActions();
      }
      async function loadUsers(more = false) {
        accountChanged = false;
        const requestedAccount = account.value;
        if (!more) clearUsers();
        if (!requestedAccount) return;
        const stale = () => finished || !pane.isConnected || accountChanged || account.value !== requestedAccount;
        let result;
        try {
          result = await adminApi(`/accounts/${encodeURIComponent(requestedAccount)}/users` + query({limit: 30, after: more ? userAfter : null}));
        } catch (failure) {
          if (stale()) return;
          throw failure;
        }
        if (stale()) return;
        for (const item of result.users || []) option(user, item.user_id, item.display_name ? `${item.display_name} · ${item.user_id}` : item.user_id, item.user_id === target?.user_id);
        userAfter = result.next_after; usersMore.hidden = !userAfter;
        usersForAccount = requestedAccount;
      }
      // 当前操作收尾前补做忙碌期间的租户切换，旧请求成功或失败都走同一路径。
      refreshChangedAccount = async () => {
        while (accountChanged && !finished && pane.isConnected) await loadUsers();
      };
      async function loadAccounts(more = false) {
        const before = account.value;
        const result = await adminApi("/accounts" + query({limit: 30, after: more ? accountAfter : null}));
        for (const item of result.accounts || []) option(account, item.account_id, item.account_id, item.account_id === target?.account_id);
        accountAfter = result.next_after; accountsMore.hidden = !accountAfter;
        // 追加选项可能自动选中目标租户（程序化选中不触发 change）；翻页期间租户的
        // change 也可能被 pending 守卫丢弃。只要有效选中发生变化、或用户列表不属
        // 于当前租户，就刷新用户列表保持两者一致。
        if (!more || account.value !== before || usersForAccount !== account.value) await loadUsers();
      }
      option(account, "", "选择租户");
      if (String(actor.role).toUpperCase() === "ROOT") accountsMore.addEventListener("click", () => run(() => loadAccounts(true)));
      else { option(account, actor.account_id || target?.account_id, actor.account_id || target?.account_id, true); account.disabled = true; }
      account.addEventListener("change", () => {
        accountChanged = true;
        clearUsers();
        run(() => loadUsers());
      });
      user.addEventListener("change", updateTargetActions);
      updateTargetActions();
      usersMore.addEventListener("click", () => run(() => loadUsers(true)));
      applyTarget.addEventListener("click", () => run(async () => {
        if (!validTarget()) throw new Error("请选择当前租户的执行用户。");
        await selectTarget({account_id: account.value, user_id: user.value});
        // 加载期间取消已经 finish() 关闭：在途的 selectTarget 完成后不得再执行
        // configure 重开设置（嵌套场景还会覆盖 onClose 刚恢复的计划表单）。
        if (finished) return;
        await configure({forPlan, onClose});
      }));
      queueMicrotask(() => run(() => String(actor.role).toUpperCase() === "ROOT" ? loadAccounts() : loadUsers()));
    }
    const identityLabel = el("label", "专用 Agent"), identitySelect = el("select");
    identitySelect.setAttribute("aria-label", "memoryBot 专用身份"); identityLabel.append(identitySelect); identitySection.append(identityLabel);
    let registration;
    registration = readCache(storageKey("registration"));
    const inFlight = () => bindings.find(item => item.state === "provisioning");
    const registrationPanel = el("details", null, "settings-create-agent");
    registrationPanel.open = !bindings.length || Boolean(registration) || Boolean(inFlight());
    registrationPanel.append(el("summary", "新建 Agent"));
    const nameLabel = el("label", "Agent 名称"), name = el("input");
    name.maxLength = 64; name.value = registration?.body.display_name || (target?.user_id ? `${target.user_id} 的记忆助手` : "记忆助手"); nameLabel.append(name);
    const create = button(registration || inFlight() ? "继续注册" : "创建 Agent", "", undefined, "secondary");
    const provisioning = el("p", "", "settings-notice"); provisioning.setAttribute("role", "status"); provisioning.hidden = true;
    registrationPanel.append(nameLabel, create, provisioning); identitySection.append(registrationPanel);
    function fillBindings() {
      identitySelect.replaceChildren(); option(identitySelect, "", "选择专用 Agent");
      for (const item of bindings) option(identitySelect, item.binding_id, `${item.display_name || "记忆助手"}${item.is_default ? "（默认）" : ""}`, item.binding_id === activeBinding);
    }
    fillBindings();
    const memorySection = section("记忆来源");
    const userGroup = el("section", null, "memory-source-group"), userDescription = el("p", "", "settings-notice");
    const userSources = el("div", null, "identity-source-list");
    userGroup.setAttribute("aria-label", "用户记忆");
    userGroup.append(el("h4", "用户记忆"), userDescription, userSources);
    const agentGroup = el("section", null, "memory-source-group"), agentSources = el("div", null, "identity-source-list");
    agentGroup.setAttribute("aria-label", "Agent 记忆");
    agentGroup.append(el("h4", "Agent 记忆"), el("p", "对应主导航“记忆”页 agents 下各 Agent 的执行经验。其他已授权 Agent 仅供读取。", "settings-notice"));
    const sourceSearch = el("div", null, "identity-search"), sourceQuery = el("input");
    sourceQuery.type = "search"; sourceQuery.placeholder = "搜索 Agent"; sourceQuery.setAttribute("aria-label", "搜索记忆来源");
    const clearSource = button("×", "", undefined, "icon-button"); clearSource.setAttribute("aria-label", "清除记忆来源搜索"); clearSource.hidden = true;
    sourceSearch.append(sourceQuery, clearSource);
    const sourcesStatus = el("p", "", "settings-notice"); sourcesStatus.setAttribute("role", "status");
    const moreSources = button("加载更多来源", "", undefined, "subtle"); moreSources.hidden = true;
    agentGroup.append(sourceSearch, agentSources, moreSources);
    memorySection.append(userGroup, agentGroup, sourcesStatus);
    const knowledgeSection = section("知识库");
    const knowledgeList = el("div", null, "identity-source-list"), knowledgeStatus = el("p", "", "settings-notice"); knowledgeStatus.setAttribute("role", "status");
    knowledgeSection.append(knowledgeList, knowledgeStatus);
    pane.append(feedback);
    let sourceAfter, sourceRequest = 0, sourceTimer, composing = false;
    const sourceRows = new Map(), userRows = new Map(), knowledgeRows = new Map();
    function checkbox(container, value, label, selectedValues, onUpdate, tag = "") {
      const row = el("label", null, "identity-source"), check = el("input");
      check.type = "checkbox"; check.value = value; check.checked = selectedValues.includes(value);
      const content = el("span"); content.append(el("span", label));
      if (tag) content.append(el("span", tag, "settings-source-kind"));
      row.append(check, content); container.append(row);
      check.addEventListener("change", () => onUpdate(check.checked));
    }
    function sourceKind(item) { return item.kind || item.owner_space.split(":", 1)[0]; }
    function renderSources() {
      userSources.replaceChildren(); agentSources.replaceChildren();
      const currentBinding = bindings.find(item => item.binding_id === activeBinding), current = currentBinding?.agent_id;
      const own = `user:${target?.user_id}`, agent = `agent:${current}`;
      if (!sourceRows.has(own) && context?.memory?.authorized_owner_spaces?.includes(own)) {
        sourceRows.set(own, {owner_space: own, kind: "user", display_name: target.user_id});
      }
      const owner = sourceRows.get(own), displayName = owner?.display_name;
      const userName = displayName && displayName !== target?.user_id ? `${displayName}（${target.user_id}）` : target?.user_id || "待选择";
      userDescription.textContent = `租户 ${target?.account_id || "待选择"} · 用户 ${userName}。对应主导航“记忆”页 users 下的当前用户，包含事实、偏好与会话归档。`;
      const agentDisplayName = sourceRows.get(agent)?.display_name;
      const agentName = currentBinding?.display_name || (agentDisplayName !== current ? agentDisplayName : "");
      const agentLabel = agentName ? `${agentName}（当前 Agent）` : "当前 Agent";
      const rows = [...sourceRows.values()].sort((left, right) => Number(right.owner_space === agent) - Number(left.owner_space === agent) || left.owner_space.localeCompare(right.owner_space));
      for (const item of rows) {
        const value = item.owner_space, kind = sourceKind(item);
        const label = value === own ? "我的记忆" : value === agent ? agentLabel : item.display_name || value;
        if (kind !== "user" && kind !== "agent") continue;
        checkbox(kind === "user" ? userSources : agentSources, value, label, activeScope.memory_owners, checked => {
          activeScope.memory_owners = checked ? [...new Set([...activeScope.memory_owners, value])] : activeScope.memory_owners.filter(owner => owner !== value);
        }, kind === "agent" && value !== agent ? "只读" : "");
      }
    }
    async function loadSources(more = false) {
      if (!target?.user_id) { sourcesStatus.textContent = "选择执行用户后加载记忆来源。"; return; }
      const request = ++sourceRequest, current = dialogVersion;
      sourcesStatus.textContent = "正在加载…";
      const result = await api("/memory-sources" + query({q: sourceQuery.value.trim(), limit: 30, after: more ? sourceAfter : null, selected_owner_space: activeScope.memory_owners}), catalogContext());
      if (request !== sourceRequest || current !== dialogVersion || !pane.isConnected) return;
      if (!more) sourceRows.clear();
      for (const item of [...(result.selected || []), ...(result.items || [])]) {
        sourceRows.set(item.owner_space, item);
        if (sourceKind(item) === "user") userRows.set(item.owner_space, item);
      }
      for (const item of userRows.values()) sourceRows.set(item.owner_space, item);
      for (const item of result.unavailable || []) sourceRows.set(item.owner_space, {owner_space: item.owner_space, display_name: item.message});
      sourceAfter = result.next_after; moreSources.hidden = !sourceAfter;
      sourcesStatus.textContent = result.unavailable?.length ? "部分已选来源需要重新核对授权。" : sourceRows.size ? "" : "暂无可读记忆来源。";
      sourcesStatus.hidden = !sourcesStatus.textContent; renderSources();
    }
    function renderKnowledgeBases() {
      knowledgeList.replaceChildren();
      for (const item of knowledgeRows.values()) checkbox(knowledgeList, item.id, item.name || "未命名知识库", activeScope.knowledge_base_ids, checked => {
        activeScope.knowledge_base_ids = checked ? [...new Set([...activeScope.knowledge_base_ids, item.id])] : activeScope.knowledge_base_ids.filter(id => id !== item.id);
      }, item.visibility === "shared" || item.kind === "shared" ? "共享" : "个人");
      for (const id of activeScope.knowledge_base_ids) if (!knowledgeRows.has(id)) checkbox(knowledgeList, id, "原知识库（访问待确认）", activeScope.knowledge_base_ids, checked => {
        if (!checked) activeScope.knowledge_base_ids = activeScope.knowledge_base_ids.filter(value => value !== id);
      }, "待核对");
    }
    async function loadKnowledgeBases() {
      if (!target?.user_id) { knowledgeStatus.textContent = "选择执行用户后加载知识库。"; return; }
      const current = dialogVersion;
      knowledgeStatus.textContent = "正在加载…";
      const result = await api("/knowledge-bases", catalogContext());
      if (current !== dialogVersion || !pane.isConnected) return;
      knowledgeRows.clear();
      for (const item of result.items || []) knowledgeRows.set(item.id, item);
      knowledgeStatus.textContent = result.message || (knowledgeRows.size ? "" : "暂无可读知识库。请先在资源管理中创建或接入知识库。");
      knowledgeStatus.hidden = !knowledgeStatus.textContent; renderKnowledgeBases();
    }
    create.addEventListener("click", () => run(async () => {
      if (!target?.user_id) throw new Error("请先选择执行用户。");
      if (!registration) {
        const key = storageKey("registration");
        try {
          migrateLegacyKey(key, `memorybot.registration.${targetKey()}`, false);
          registration = readCache(key);
        } catch {
          throw new Error("暂时无法恢复旧注册草稿。请释放浏览器存储空间后重试。");
        }
      }
      // 草稿归属不明（裸格式无法确认属于哪个入口）时，若服务端已有落库的
      // 在途注册，则续接既有绑定继续轮询，不再发起新建请求，避免重复创建身份。
      const resuming = !registration && inFlight();
      let result;
      if (resuming) {
        provisioning.hidden = false; provisioning.textContent = "正在继续未完成的注册…";
        result = await api(`/identities/${encodeURIComponent(resuming.binding_id)}`);
      } else {
        registration ||= {key: requestId(), body: {mode: bindings.length ? "isolated" : "default", display_name: name.value.trim() || "记忆助手"}};
        writeCache(storageKey("registration"), registration);
        create.textContent = "继续注册"; provisioning.hidden = false; provisioning.textContent = "正在创建专用 Agent…";
        result = await api("/identities", {method: "POST", body: registration.body, key: registration.key});
      }
      const until = Date.now() + 30000;
      while (result.state === "provisioning" && Date.now() < until && pane.isConnected) {
        await new Promise(resolve => setTimeout(resolve, Math.min(2000, (result.retry_after_seconds || 2) * 1000)));
        result = await api(`/identities/${encodeURIComponent(result.binding_id)}`);
      }
      bindings = [...bindings.filter(item => item.binding_id !== result.binding_id), result]; activeBinding = result.binding_id;
      activeScope = cloneScope(result.default_scope); fillBindings(); renderKnowledgeBases(); await loadSources();
      provisioning.textContent = result.state === "ready" ? "已创建，请选择记忆来源和知识库。" : (result.blocking_reasons || []).map(item => item.message).join("；") || "注册进行中，可稍后继续。";
      if (result.state === "ready") { sessionStorage.removeItem(storageKey("registration")); registration = null; }
      create.textContent = registration || inFlight() ? "继续注册" : "创建 Agent";
    }));
    identitySelect.addEventListener("change", () => {
      activeBinding = identitySelect.value;
      activeScope = cloneScope(bindings.find(value => value.binding_id === activeBinding)?.default_scope);
      dialogVersion += 1; renderKnowledgeBases();
      Promise.all([loadSources().catch(showError), loadKnowledgeBases().catch(showError)]);
    });
    function search() { clearTimeout(sourceTimer); sourceRequest += 1; clearSource.hidden = !sourceQuery.value; if (!composing) sourceTimer = setTimeout(() => loadSources().catch(showError), 300); }
    sourceQuery.addEventListener("input", search); sourceQuery.addEventListener("compositionstart", () => { composing = true; search(); }); sourceQuery.addEventListener("compositionend", () => { composing = false; search(); });
    clearSource.addEventListener("click", () => { clearTimeout(sourceTimer); sourceQuery.value = ""; clearSource.hidden = true; sourceQuery.focus(); loadSources().catch(showError); });
    moreSources.addEventListener("click", () => run(() => loadSources(true)));
    const actions = el("div", null, "form-actions"), cancel = button("取消", "", undefined, "secondary"), save = button(forPlan ? "用于新建计划会话" : "保存并用于新会话", "", undefined, "primary");
    cancel.dataset.keepEnabled = "";
    // 取消/保存之外，× 与 Esc 会不经按钮直接关闭 <dialog>：借宿主的 close 事件
    // 统一收尾（幂等、先摘除监听），保证嵌套调用方经 onClose 回到原表单，且
    // sourceTimer 清理与在途请求失效不因关闭路径不同而遗漏。
    let finished = false;
    const detach = () => { $("#dialog").removeEventListener("close", finish); clearTimeout(sourceTimer); sourceRequest += 1; dialogVersion += 1; };
    const finish = () => { if (finished) return; finished = true; detach(); closeDialog(); if (onClose) onClose(); };
    $("#dialog").addEventListener("close", finish);
    // 重入顶替（如"使用所选用户"会再次 configure，而 dialog() 仅替换内容、不
    // 触发 close）：收尾上一实例的监听与定时器，但不执行其 onClose，避免关闭
    // 时多个实例重复恢复计划表单。
    activeConfigureCleanup?.();
    activeConfigureCleanup = () => { if (!finished) { finished = true; detach(); } };
    cancel.addEventListener("click", finish);
    save.addEventListener("click", () => run(async () => {
      const item = bindings.find(value => value.binding_id === activeBinding);
      if (!item || item.state !== "ready") throw new Error("请选择已就绪的专用 Agent。");
      const updated = await api(`/identities/${encodeURIComponent(item.binding_id)}`, {method: "PATCH", body: {expected_revision: item.revision, default_scope: activeScope}});
      bindings = bindings.map(value => value.binding_id === updated.binding_id ? updated : value);
      selected = updated.binding_id; writeCache(storageKey("binding"), selected);
      state.draftScope = cloneScope(updated.default_scope); state.draftAgentId = updated.agent_id;
      if (state.session && !forPlan) await changed("new"); else await changed(true);
      await refresh(); finish();
    }));
    actions.append(cancel, save); pane.append(actions); dialog("会话设置", pane);
    if (state.session) pane.prepend(el("p", "修改将用于新会话，当前会话保持原设置。", "settings-notice"));
    renderSources();
    await Promise.all([loadSources().catch(showError), loadKnowledgeBases().catch(failure => {
      knowledgeStatus.textContent = failure.message || "知识库加载失败，请重新打开设置重试。"; knowledgeStatus.hidden = false;
    })]);
  }
  function operationSummary(form) { form.prepend(el("p", `执行用户：${target?.user_id || "待选择"}`, "settings-user")); }
  function sessionPointer(value) {
    if (value) writeCache(storageKey("session"), value);
    else sessionStorage.removeItem(storageKey("session"));
  }
  function restoredSession() { return readCache(storageKey("session")); }
  return {initialize, reset, headers, configure, refresh, queue, ready, canSubmit, canCreateSession, reason, render, summary, detail, operationSummary, scope, currentAgent, targetKey, binding: () => binding(), bindings: () => bindings, selected: () => selected, sessionPointer, restoredSession, hasTarget: () => Boolean(target?.user_id)};
};
