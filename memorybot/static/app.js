"use strict";

(() => {
  const API = "/api/v1/bot";
  const embedded = new URLSearchParams(location.search).get("embedded") === "1" && window.parent !== window;
  document.documentElement.classList.toggle("embedded", embedded);
  if (embedded) document.documentElement.dataset.theme = localStorage.getItem("ogmemory-viewer-theme") || "light";
  const $ = (selector, root = document) => root.querySelector(selector);
  const labels = {
    queued: "已接收", running: "执行中", retry_wait: "等待重试", waiting_confirmation: "待核对",
    succeeded: "已完成", cancelled: "已停止", failed: "执行失败", processing: "处理中",
    ready: "可用", active: "已启用", paused: "已暂停", completed: "已结束", pending: "待处理",
    stored: "已保存，建立检索中",
    searchable: "记忆可用于后续问答", unchanged: "本次记忆无变化", not_requested: "未触发记忆整理",
  };
  const pageTitles = {chat: "对话", files: "资料与成果", plans: "计划", memories: "记忆"};
  const memoryCategoryLabels = {
    profile: "用户画像", preference: "偏好", entity: "实体", event: "事件", case: "案例",
    pattern: "模式", tool: "工具记忆", tool_memory: "工具记忆", tool_evidence: "工具证据",
    experience: "经验", session_summary: "会话摘要", session_archive: "会话归档", document: "资料", skill: "技能",
  };
  const terminal = new Set(["succeeded", "cancelled", "failed"]);
  const state = {
    key: sessionStorage.getItem(embedded ? "ogmemory-viewer-api-key" : "memorybot.apiKey") || "", page: "chat", config: {}, session: null,
    sessions: [], files: [], plans: [], memories: [], templates: [], agents: [], draftAgentId: "",
    cursors: {}, collectionRequests: {}, collectionParams: {},
    tasks: new Map(), drafts: new Map(), progress: new Map(), streams: new Map(),
    attachments: new Map(), historyCursor: null, previewTask: null, sendRequest: null, sessionRequest: null,
    draftTitle: "", draftScope: null, sending: false, pendingSend: null, sessionListRequest: 0,
    workspaceVersion: 0, connectionVersion: 0, connectionError: null, renderScheduled: false, followBottom: true, workspaceLoading: false, sessionLoading: false, templateUnavailable: false,
  };
  const iconPaths = {
    plus: "M12 5v14M5 12h14", close: "m6 6 12 12M6 18 18 6", up: "M12 19V5m-6 6 6-6 6 6",
    down: "M12 5v14m-6-6 6 6 6-6", stop: "M6 6h12v12H6z",
    chat: "M21 11.5a8.4 8.4 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.4 8.4 0 0 1-3.8-.9L3 21l1.9-5.7a8.4 8.4 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.4 8.4 0 0 1 3.8-.9h.5a8.5 8.5 0 0 1 8 8v.5Z",
    grid: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
    send: "m22 2-7 20-4-9-9-4 20-7ZM22 2 11 13",
    search: "M21 21l-4.3-4.3M19 11a8 8 0 1 1-16 0 8 8 0 0 1 16 0Z",
    refresh: "M20 7v5h-5M4 17v-5h5M6 7a7 7 0 0 1 11.5-2L20 8M4 16l2.5 3A7 7 0 0 0 18 17",
    settings: "M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8ZM12 2v3m0 14v3M2 12h3m14 0h3M5 5l2 2m10 10 2 2M5 19l2-2M17 7l2-2",
    panel: "M3 3h18v18H3zM9 3v18", more: "M5 12h.01M12 12h.01M19 12h.01",
    file: "M14 2H5v20h14V7l-5-5Zm0 0v6h5M8 12h8m-8 4h8",
    clock: "M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0ZM12 6v6l4 2",
    memory: "M12 3a4 4 0 0 0-7 3 4 4 0 0 0-2 7 4 4 0 0 0 4 6 3 3 0 0 0 5 1V3Zm0 0a4 4 0 0 1 7 3 4 4 0 0 1 2 7 4 4 0 0 1-4 6 3 3 0 0 1-5 1M7 7l2 2m8-2-2 2M7 15l2-2m8 2-2-2",
    bot: "M7 6h10a3 3 0 0 1 3 3v8a3 3 0 0 1-3 3H7a3 3 0 0 1-3-3V9a3 3 0 0 1 3-3ZM12 3v3M8 11v2m8-2v2M9 17h6M1 10v6m22-6v6",
    sliders: "M4 21v-7m0-4V3m8 18v-9m0-4V3m8 18v-5m0-4V3M1 14h6m2-6h6m2 8h6",
    copy: "M8 8h13v13H8zM16 8V3H3v13h5", archive: "M3 3h18v5H3zM5 8v13h14V8M10 12h4",
    edit: "m15 5 4 4M4 20l4-1L20 7a2.8 2.8 0 0 0-4-4L4 15l-1 6Z",
  };
  function icon(name) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    node.setAttribute("viewBox", "0 0 24 24"); node.setAttribute("fill", "none");
    node.setAttribute("stroke", "currentColor"); node.setAttribute("stroke-width", name === "more" ? "3.5" : "1.7");
    node.setAttribute("stroke-linecap", "round"); node.setAttribute("stroke-linejoin", "round");
    node.setAttribute("aria-hidden", "true"); node.classList.add("icon");
    const path = document.createElementNS(node.namespaceURI, "path");
    path.setAttribute("d", iconPaths[name] || iconPaths.chat); node.append(path); return node;
  }
  function iconButton(name, label, action, value, className = "icon-button") {
    const node = button("", action, value, className);
    node.append(icon(name)); node.setAttribute("aria-label", label); node.title = label; return node;
  }
  function setSidebar(open) {
    const sidebar = $("#session-sidebar"), backdrop = $("#sidebar-backdrop");
    const toggle = $('[data-action="open-sidebar"]');
    const restoreFocus = sidebar.contains(document.activeElement) || document.activeElement === backdrop;
    document.body.classList.toggle("sidebar-open", open);
    backdrop.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
    if (open) $('[data-action="close-sidebar"]', sidebar).focus({preventScroll: true});
    else if (restoreFocus && toggle.getClientRects().length) toggle.focus({preventScroll: true});
  }
  // Keep completed blocks mounted while the current Markdown block grows.
  const markdownBlocks = new WeakMap();
  function patchMarkdownNode(current, incoming) {
    if (!current || current.nodeType !== incoming.nodeType || current.nodeName !== incoming.nodeName) {
      if (current) current.replaceWith(incoming);
      return incoming;
    }
    if (current.isEqualNode(incoming)) return current;
    if (current.nodeType === Node.TEXT_NODE) { current.data = incoming.data; return current; }
    for (const attribute of [...current.attributes]) if (!incoming.hasAttribute(attribute.name)) current.removeAttribute(attribute.name);
    for (const attribute of [...incoming.attributes]) if (current.getAttribute(attribute.name) !== attribute.value) current.setAttribute(attribute.name, attribute.value);
    const before = [...current.childNodes], after = [...incoming.childNodes];
    for (let index = 0; index < after.length; index += 1) {
      const child = patchMarkdownNode(before[index], after[index]);
      if (!before[index]) current.append(child);
    }
    for (const child of before.slice(after.length)) child.remove();
    return current;
  }
  function renderMarkdown(node, text) {
    if (node.dataset.text === text) return;
    const selection = window.getSelection();
    // 划词期间跳过渲染并落标记：选区取消后由 selectionchange 定向补渲。
    if (selection && !selection.isCollapsed && node.contains(selection.anchorNode)) { node.dataset.deferredRender = ""; return; }
    node.dataset.text = text;
    if (!window.marked || !window.DOMPurify) { node.textContent = text; return; }
    const tokens = marked.lexer(text, {gfm: true, breaks: true});
    const linkSignature = JSON.stringify(tokens.links), previous = markdownBlocks.get(node) || [];
    const blocks = [];
    let preceding = null;
    for (const token of tokens) {
      if (token.type === "space") continue;
      const prior = previous[blocks.length];
      let nodes;
      if (prior?.raw === token.raw && prior.linkSignature === linkSignature) nodes = prior.nodes;
      else {
        const fragment = document.createElement("template"), blockTokens = [token]; blockTokens.links = tokens.links;
        fragment.innerHTML = DOMPurify.sanitize(marked.parser(blockTokens, {gfm: true, breaks: true}), {
          ALLOWED_TAGS: ["p", "br", "strong", "em", "del", "a", "code", "pre", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "table", "thead", "tbody", "tr", "th", "td", "hr"],
          ALLOWED_ATTR: ["href", "title", "class", "start", "align"],
        });
        decorateMarkdown(fragment.content);
        const incoming = [...fragment.content.childNodes];
        nodes = incoming.map((child, index) => patchMarkdownNode(prior?.nodes[index], child));
        for (const child of prior?.nodes.slice(incoming.length) || []) child.remove();
      }
      for (const child of nodes) {
        const position = preceding ? preceding.nextSibling : node.firstChild;
        if (position !== child) node.insertBefore(child, position);
        preceding = child;
      }
      blocks.push({raw: token.raw, linkSignature, nodes});
    }
    for (const block of previous.slice(blocks.length)) for (const child of block.nodes) child.remove();
    const retained = new Set(blocks.flatMap(block => block.nodes));
    for (const child of [...node.childNodes]) if (!retained.has(child)) child.remove();
    markdownBlocks.set(node, blocks);
  }
  function clearDeferredRenders(root) { for (const node of root.querySelectorAll("[data-deferred-render]")) delete node.dataset.deferredRender; }
  function decorateMarkdown(node) {
    for (const link of node.querySelectorAll("a")) {
      try {
        const url = new URL(link.getAttribute("href") || "", location.origin);
        if (["https:", "http:", "mailto:"].includes(url.protocol)) { link.target = "_blank"; link.rel = "noopener noreferrer"; }
        else link.removeAttribute("href");
      } catch { link.removeAttribute("href"); }
    }
    for (const pre of node.querySelectorAll("pre")) {
      const code = $("code", pre);
      if (code) { const copy = iconButton("copy", "复制代码", "copy-code"); pre.append(copy); }
    }
    for (const table of node.querySelectorAll("table")) { const wrap = el("div", null, "table-scroll"); table.before(wrap); wrap.append(table); }
  }

  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }
  function button(text, action, id, className = "secondary") {
    const node = el("button", text, className);
    node.type = "button";
    node.dataset.action = action;
    if (id !== undefined) node.dataset.id = id;
    return node;
  }
  function badge(value, override) {
    return el("span", override || labels[value] || value, `status ${Object.hasOwn(labels, value) ? value : ""}`);
  }
  function formatTime(value, timezone) {
    if (!value) return "—";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString("zh-CN", {timeZone: timezone || undefined, hour12: false});
  }
  function empty(container, text) {
    container.replaceChildren(el("div", text, "empty"));
  }
  function toast(message) {
    const node = $("#toast");
    node.textContent = message;
    node.hidden = false;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { node.hidden = true; }, 4500);
  }
  function report(error) {
    if (error.name === "AbortError") return;
    const current = state.connectionError || error;
    const message = current.message || String(current);
    const banner = $("#status-banner");
    banner.replaceChildren(el("span", message));
    if (current === state.connectionError && current.status !== 401) banner.append(button("重新检查", "reconnect"));
    else if (embedded) banner.append(button("身份与 API Key", "connect"));
    banner.hidden = false;
  }
  function requestId() {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    return Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
  }
  function headers(key) {
    const result = new Headers();
    if (state.key) result.set("Authorization", `Bearer ${state.key}`);
    if (key) result.set("Idempotency-Key", key);
    identity.headers(result);
    return result;
  }
  async function decodeError(response) {
    let body;
    try { body = await response.json(); } catch { body = {}; }
    const error = new Error(body.error?.message || `请求未完成（HTTP ${response.status}）`);
    error.status = response.status;
    error.details = body.error?.details || {};
    error.code = body.error?.code;
    error.requestId = body.request_id;
    return error;
  }
  async function api(path, {method = "GET", body, key, signal, timeout = 60000, session = state.session, bindingId = session?.binding_id || identity.selected()} = {}) {
    const connection = state.connectionVersion;
    const controller = signal ? null : new AbortController();
    const timer = controller ? setTimeout(() => controller.abort(), timeout) : null;
    const auth = headers(method === "GET" ? null : key || requestId());
    const form = body instanceof FormData;
    if (body !== undefined && !form) auth.set("Content-Type", "application/json");
    try {
      const explicitBinding = Boolean(body?.binding_id || /[?&]binding_id=/.test(path));
      const requestBinding = body?.binding_id || bindingId;
      if (requestBinding && !/[?&]binding_id=/.test(path) && !/^\/(identities|context)(?:[/?-]|$)/.test(path)) path += (path.includes("?") ? "&" : "?") + "binding_id=" + id(requestBinding);
      if (session && !explicitBinding && /^\/(templates|memories|files|memory-actions)(?:[/?]|$)/.test(path)) path += (path.includes("?") ? "&" : "?") + "context_session_id=" + id(session.session_id);
      const response = await fetch(API + path, {method, headers: auth, signal: signal || controller.signal,
        body: body === undefined ? undefined : form ? body : JSON.stringify(body), credentials: "same-origin"});
      if (!response.ok) throw await decodeError(response);
      const result = await response.json();
      if (connection !== state.connectionVersion) throw new DOMException("连接已更新", "AbortError");
      return result.data;
    } catch (error) {
      if (connection !== state.connectionVersion) throw new DOMException("连接已更新", "AbortError");
      if (controller?.signal.aborted) {
        const timeoutError = new Error("请求超时，请稍后重试。");
        timeoutError.name = "TimeoutError";
        throw timeoutError;
      }
      throw error;
    } finally { if (timer) clearTimeout(timer); }
  }
  function query(values) {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(values)) {
      if (Array.isArray(value)) { for (const item of value) params.append(key, item); }
      else if (value !== null && value !== undefined && value !== "") params.set(key, value);
    }
    return params.toString() ? `?${params}` : "";
  }
  const id = value => encodeURIComponent(value);
  const defaultScope = () => identity.scope();
  async function adminApi(path) {
    const response = await fetch("/api/v1/admin" + path, {headers: headers(), credentials: "same-origin"});
    if (!response.ok) throw await decodeError(response);
    const result = await response.json(); return result.data || result;
  }
  const identity = window.createBotIdentity({api, adminApi, state, $, el, button, option, dialog, closeDialog, query, requestId, embedded,
    refreshTarget: async () => { stopStreams(); clearWorkspace(true); },
    changed: async reload => {
      if (reload === "new") newSession();
      if (reload) {
        state.agents = identity.bindings().map(item => ({...item, owner_user_id: item.user_id}));
        await Promise.all([loadSessions(), loadCollection("templates"), loadCollection("files")]);
      }
      updateComposer();
    },
  });

  function dialog(title, content) {
    state.previewTask = null;
    $("#dialog-title").textContent = title;
    $("#dialog-body").replaceChildren(content);
    if (!$("#dialog").open) $("#dialog").showModal();
  }
  function closeDialog() {
    state.previewTask = null;
    $("#dialog").close();
  }
  // 预览正文随弹窗关闭（含 Esc 原生关闭）不再被 renderPreview 更新：清掉
  // 划词延迟标记，避免残留节点持续命中 selectionchange 的补渲判定。
  $("#dialog").addEventListener("close", () => { clearDeferredRenders($("#dialog-body")); });
  function formDialog(title, markup, submitLabel, submit) {
    const form = el("form");
    form.noValidate = true;
    const fields = el("div", null, "form-grid");
    fields.innerHTML = markup;
    const error = el("p", "", "form-error");
    error.id = `form-error-${requestId()}`;
    error.setAttribute("role", "alert");
    error.hidden = true;
    const actions = el("div", null, "form-actions");
    actions.append(button("取消", "close-dialog"));
    const save = el("button", submitLabel, "primary");
    save.type = "submit";
    actions.append(save);
    form.append(fields, error, actions);
    for (const input of fields.querySelectorAll("input,select,textarea")) {
      input.setAttribute("aria-describedby", error.id);
      input.addEventListener("input", () => input.removeAttribute("aria-invalid"));
      if (input.matches("textarea")) input.addEventListener("input", () => {
        input.style.height = "auto";
        input.style.height = `${Math.min(280, Math.max(95, input.scrollHeight))}px`;
      });
      if (input.type === "password") {
        const reveal = el("button", "显示密钥", "subtle secret-reveal");
        reveal.type = "button";
        reveal.setAttribute("aria-pressed", "false");
        reveal.addEventListener("click", () => {
          const show = input.type === "password";
          input.type = show ? "text" : "password";
          reveal.textContent = show ? "隐藏密钥" : "显示密钥";
          reveal.setAttribute("aria-pressed", String(show));
        });
        input.after(reveal);
      }
    }
    form.addEventListener("input", () => { delete form.dataset.requestId; });
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (save.disabled) return;
      const invalid = [...fields.querySelectorAll("input,select,textarea")].find(input => input.willValidate && !input.validity.valid);
      if (invalid) {
        invalid.setAttribute("aria-invalid", "true");
        error.textContent = invalid.validity.valueMissing ? "请填写必填信息。" : invalid.type === "url" ? "请输入完整网页地址。" : "请检查输入格式和取值范围。";
        error.hidden = false;
        invalid.focus();
        return;
      }
      save.disabled = true;
      save.setAttribute("aria-busy", "true");
      error.hidden = true;
      form.dataset.requestId ||= requestId();
      try { await submit(form, form.dataset.requestId); }
      catch (failure) { error.textContent = failure.message || String(failure); error.hidden = false; }
      finally { save.disabled = false; save.removeAttribute("aria-busy"); }
    });
    dialog(title, form);
    return form;
  }
  function option(select, value, text, selected = false) {
    const item = el("option", text);
    item.value = value;
    item.selected = selected;
    select.append(item);
  }
  function populateTemplates(select, selected = "") {
    select.replaceChildren();
    option(select, "", "自由对话", !selected);
    for (const item of state.templates) option(select, item.id, item.name || item.id, item.id === selected);
  }
  function populateFormats(select, templateId, preferred = "markdown") {
    const formats = state.templates.find(item => item.id === templateId)?.output?.formats || ["markdown"];
    select.closest("label").hidden = !templateId;
    select.replaceChildren();
    for (const format of formats) option(select, format, format.toUpperCase(), format === preferred);
  }
  function connectDialog() {
    if (embedded) {
      window.parent.postMessage({type: "memorybot:open-settings"}, location.origin);
      return;
    }
    const form = formDialog("连接工作空间", '<label class="full">用户 API Key<input name="api_key" type="password" autocomplete="off" required placeholder="输入你的用户 API Key"></label><p class="form-help full">密钥保存在当前浏览器标签页，关闭标签页后清除。</p>', "连接", async form => {
      stopStreams();
      const nextKey = form.elements.api_key.value.trim();
      if (nextKey !== state.key) clearWorkspace();
      state.key = nextKey;
      sessionStorage.setItem("memorybot.apiKey", state.key);
      closeDialog();
      await connect();
      toast("已连接工作空间");
    });
    form.elements.api_key.value = state.key;
    if (state.key) $(".form-actions", form).prepend(button("清除连接", "disconnect"));
  }
  let connectionAttempt = null;
  function connect() {
    const version = state.connectionVersion;
    if (connectionAttempt?.version === version) return connectionAttempt.promise;
    const attempt = {version};
    connectionAttempt = attempt;
    attempt.promise = connectWorkspace().finally(() => {
      if (connectionAttempt === attempt) connectionAttempt = null;
    });
    return attempt.promise;
  }
  async function connectWorkspace() {
    const version = state.workspaceVersion, connection = state.connectionVersion;
    state.connectionError = null; state.workspaceLoading = true; updateComposer();
    try {
      const hasTarget = await identity.initialize();
      const binding = identity.binding();
      const canLoadWorkspace = hasTarget && (!binding || binding.state === "ready");
      if (canLoadWorkspace) {
        state.config = await api("/config", {session: null});
        state.agents = identity.bindings().map(item => ({...item, owner_user_id: item.user_id}));
        await Promise.all([loadSessions(false, null), loadCollection("templates", false, null), loadCollection("files", false, null)]);
      }
      if (version !== state.workspaceVersion) return;
      $("#connection-dot").classList.add("connected");
      $("#connection-label").textContent = "工作空间已连接";
      $("#status-banner").hidden = true;
      if (canLoadWorkspace && state.page !== "chat") await loadCollection(state.page, false, null);
      const selected = hasTarget && identity.restoredSession();
      if (selected) {
        try { await openSession(selected); }
        catch (error) {
          if (connection !== state.connectionVersion || error.name === "AbortError" || error.status === 401) throw error;
          if ([403, 404].includes(error.status)) {
            newSession();
            error.message = "历史会话已失效，已切换到新会话。";
          }
          report(error);
        }
      }
      else renderConversation();
      if (!hasTarget || !identity.selected()) await identity.configure();
    } catch (error) {
      if (connection !== state.connectionVersion || error.name === "AbortError") throw error;
      if (error.code === "DEPENDENCY_UNAVAILABLE" && error.details?.reason === "BOT_DISABLED") {
        error.connectionTitle = "MemoryBot 未启用";
        error.message = "当前部署未启用 MemoryBot，请联系管理员开启";
      } else if (error.status === 401) {
        error.connectionTitle = "API Key 无效";
        error.message = "API Key 无效或已失效，请更新连接设置。";
      } else if (error.status === 403) {
        error.connectionTitle = "无权访问 MemoryBot";
      } else {
        error.connectionTitle = "MemoryBot 暂时不可用";
        error.message = "memoryBot 服务暂时不可用，请稍后重试。";
      }
      state.connectionError = error;
      $("#connection-dot").classList.remove("connected");
      $("#connection-label").textContent = error.connectionTitle;
      report(error);
      throw error;
    } finally {
      if (connection === state.connectionVersion) { state.workspaceLoading = false; updateComposer(); }
    }
  }
  function disconnect() {
    stopStreams();
    sessionStorage.removeItem("memorybot.apiKey");
    state.key = "";
    clearWorkspace();
    $("#connection-dot").classList.remove("connected");
    $("#connection-label").textContent = "连接你的工作空间";
    closeDialog();
    toast("已清除连接");
  }
  // 身份、会话指针等按入口 + 目标分区保存在 memorybot.<entry>.* 下；独立入口凭据
  // 更换时只清理自己的分区与凭据，嵌入入口的 memorybot.embedded.* 归宿主管辖。
  // 无命名空间的旧版键归属不明（可能是嵌入入口仍可恢复的注册草稿），保留给
  // identity 迁移按凭据归属处置，不在凭据更换时删除；其中裸会话指针与凭据
  // 语义绑定，记入黑名单供迁移跳过认领（换 Key 后不应恢复旧会话）。
  function clearBotStorage() {
    const blockedSession = [];
    for (const name of Object.keys(sessionStorage)) {
      // 已处理的旧键可能仍供嵌入入口迁移，换 Key 后也不能重新导入本入口。
      if (name === "memorybot.standalone.migratedLegacy") continue;
      if (name === "memorybot.apiKey" || /^memorybot\.standalone\./.test(name)) sessionStorage.removeItem(name);
      else if (/^memorybot\.session\./.test(name)) blockedSession.push(name);
    }
    if (blockedSession.length) {
      const key = "memorybot.standalone.blockedLegacy";
      let known;
      try { known = JSON.parse(sessionStorage.getItem(key) || "[]"); } catch { known = []; }
      if (!Array.isArray(known)) known = [];
      sessionStorage.setItem(key, JSON.stringify([...new Set([...known, ...blockedSession])]));
    }
  }
  function clearWorkspace(keepIdentity = false) {
    state.workspaceVersion += 1;
    state.connectionVersion += 1;
    state.connectionError = null;
    if (!keepIdentity) { identity.reset(); clearBotStorage(); }
    state.session = null;
    state.tasks.clear();
    state.drafts.clear();
    state.progress.clear();
    state.cursors = {};
    state.collectionParams = {};
    state.historyCursor = null;
    state.sendRequest = null;
    state.sessionRequest = null;
    state.sessions = [];
    state.files = [];
    state.plans = [];
    state.memories = [];
    state.templates = [];
    state.agents = []; state.draftAgentId = "";
    state.attachments.clear();
    state.pendingSend = null; state.sending = false; state.workspaceLoading = false; state.sessionLoading = false; state.draftTitle = ""; state.draftScope = null;
    state.templateUnavailable = false;
    $("#chat-template").value = "";
    $("#message").value = "";
    $("#session-search").value = "";
    $("#memory-query").value = "";
    $("#clear-memory-query").hidden = true;
    $("#clear-session-search").hidden = true;
    $("#conversation").replaceChildren();
    renderSessions();
    renderConversation();
    for (const name of ["files", "plans", "memories", "templates"]) renderCollection(name);
  }
  function resetPagination(name, moreButton) {
    state.cursors[name] = null;
    if (moreButton) moreButton.hidden = true;
  }
  async function loadSessions(more = false, session = state.session) {
    const moreButton = $("#session-more"), cursor = more ? state.cursors.sessions : null;
    if (more && (!cursor || moreButton.disabled)) return;
    if (!more) {
      resetPagination("sessions", moreButton);
      state.collectionParams.sessions = {limit: 30, q: $("#session-search").value.trim(), archived: $("#session-filter").value};
    }
    const request = ++state.sessionListRequest;
    moreButton.disabled = true;
    try {
      const result = await api("/sessions" + query({...state.collectionParams.sessions, cursor}), {session});
      if (request !== state.sessionListRequest) return;
      state.sessions = more ? [...new Map([...state.sessions, ...result.items].map(item => [item.session_id, item])).values()] : result.items;
      state.cursors.sessions = result.next_cursor;
      renderSessions();
    } catch (error) {
      if (request === state.sessionListRequest) throw error;
    } finally {
      if (request === state.sessionListRequest) moreButton.disabled = false;
    }
  }
  function renderSessions() {
    const list = $("#session-list");
    list.replaceChildren();
    let previousGroup = "";
    for (const session of state.sessions) {
      const date = new Date(session.updated_at || session.created_at);
      const today = new Date(); today.setHours(0, 0, 0, 0);
      const age = Math.floor((today - date) / 86400000);
      const group = age < 0 ? "今天" : age === 0 ? "昨天" : age < 7 ? "过去 7 天" : "更早";
      if (group !== previousGroup) { list.append(el("p", group, "session-group")); previousGroup = group; }
      const row = el("div", null, "session-row");
      row.classList.toggle("selected", state.session?.session_id === session.session_id);
      const item = button("", "open-session", session.session_id, "session-item");
      const title = el("span", session.title, "session-title");
      const time = el("time", date.toLocaleString("zh-CN", {month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false}), "session-time");
      time.dateTime = date.toISOString();
      item.append(icon("chat"), title, time); item.title = session.title;
      if (state.session?.session_id === session.session_id) item.setAttribute("aria-current", "true");
      const menu = el("details", null, "session-menu");
      const toggle = el("summary"); toggle.append(icon("more")); toggle.setAttribute("aria-label", `${session.title}，更多操作`);
      const actions = el("div", null, "session-menu-items");
      actions.append(button("重命名", "rename-session", session.session_id), button(session.archived ? "恢复会话" : "归档会话", "archive-session", session.session_id));
      menu.append(toggle, actions); row.append(item, menu); list.append(row);
    }
    if (!state.sessions.length) empty(list, $("#session-search").value.trim() ? "暂无匹配会话" : $("#session-filter").value === "true" ? "暂无归档会话" : "从一条消息开始");
    $("#session-more").hidden = !state.cursors.sessions;
  }
  async function openSession(sessionId, more = false) {
    if (state.sending) return;
    const sameSession = state.session?.session_id === sessionId;
    const version = more ? state.workspaceVersion : ++state.workspaceVersion;
    const scroll = $("#chat-scroll"), beforeHeight = scroll.scrollHeight, beforeTop = scroll.scrollTop;
    if (!more) { stopStreams(); state.sessionLoading = true; updateComposer(); }
    try {
      const result = await api(`/sessions/${id(sessionId)}` + query({limit: 100, history_order: "desc", cursor: more ? state.historyCursor : null}));
      if (version !== state.workspaceVersion) throw new DOMException("会话已切换", "AbortError");
      if (!more) {
        state.tasks.clear(); state.drafts.clear(); state.progress.clear();
        state.pendingSend = null; state.sending = false; state.followBottom = true;
        $("#conversation").replaceChildren();
        if (!sameSession) { $("#message").value = ""; state.attachments.clear(); }
      }
      state.session = result.session;
      state.historyCursor = result.next_cursor;
      identity.sessionPointer(sessionId);
      for (const task of result.messages) state.tasks.set(task.task_id, task);
      state.sessionLoading = false;
      showPage("chat"); setSidebar(false); renderSessions(); renderConversation();
      if (more) { scroll.scrollTop = beforeTop + scroll.scrollHeight - beforeHeight; state.followBottom = nearBottom(); }
      else scrollBottom();
      for (const task of result.messages) if (!settled(task)) watchTask(task);
      await Promise.all([loadCollection("templates"), identity.refresh()]).catch(error => {
        if (version === state.workspaceVersion) report(error);
      });
    } catch (error) {
      if (version !== state.workspaceVersion) throw new DOMException("会话已切换", "AbortError");
      throw error;
    } finally {
      if (version === state.workspaceVersion) { state.sessionLoading = false; updateComposer(); }
    }
  }
  function newSession() {
    state.workspaceVersion += 1;
    stopStreams(); state.session = null; state.tasks.clear(); state.drafts.clear(); state.progress.clear();
    state.draftAgentId = identity.binding()?.agent_id || "";
    state.sessionLoading = false;
    state.attachments.clear(); state.pendingSend = null; state.sending = false; state.historyCursor = null;
    state.sendRequest = null; state.sessionRequest = null; state.draftTitle = ""; state.draftScope = identity.binding()?.default_scope || null; state.followBottom = true;
    identity.sessionPointer(null);
    $("#message").value = ""; $("#message").style.height = ""; $("#conversation").replaceChildren();
    $("#status-banner").hidden = true; showPage("chat"); renderSessions(); renderConversation(); setSidebar(false);
    state.templates = []; renderCollection("templates");
    if (state.key && identity.hasTarget()) { loadCollection("templates").catch(report); identity.refresh(); }
    $("#message").focus();
  }
  function sessionSettings(sessionId = null) {
    const selected = sessionId ? state.sessions.find(item => item.session_id === sessionId) : state.session;
    if (!selected) return identity.configure();
    const form = formDialog("重命名会话", '<label class="full">名称<input name="title" maxlength="128" required></label>', "保存", async (form, key) => {
      const title = form.elements.title.value.trim();
      if (!title) throw new Error("请填写会话名称");
      const updated = await api(`/sessions/${id(selected.session_id)}`, {method: "PATCH", key, body: {expected_revision: selected.revision, title}});
      if (state.session?.session_id === updated.session_id) state.session = updated;
      await loadSessions(); closeDialog(); showPage(state.page);
    });
    form.elements.title.value = selected.title;
  }
  async function archiveSession(sessionId) {
    // 列表并发刷新可能已移除目标：仅接受命中的会话或与目标同 ID 的当前会话，
    // 避免 null 崩溃，也避免用错 expected_revision 打到其他对象。
    const session = state.sessions.find(item => item.session_id === sessionId) || (state.session?.session_id === sessionId ? state.session : null);
    if (!session) return toast("会话已不存在，请刷新列表。");
    const updated = await api(`/sessions/${id(sessionId)}`, {method: "PATCH", body: {expected_revision: session.revision, archived: !session.archived}});
    if (state.session?.session_id === sessionId) { state.session = updated; if (updated.archived) newSession(); }
    await loadSessions(); renderSessions(); showPage(state.page); toast(updated.archived ? "会话已归档" : "会话已恢复");
  }
  function showPage(name) {
    state.page = name;
    for (const page of document.querySelectorAll(".page")) page.hidden = page.id !== `page-${name}`;
    for (const nav of document.querySelectorAll("[data-page]")) {
      nav.classList.toggle("active", nav.dataset.page === name);
      if (nav.dataset.page === name) nav.setAttribute("aria-current", "page");
      else nav.removeAttribute("aria-current");
    }
    $("#session-settings").hidden = name !== "chat";
    identity.render();
    $("#page-title").textContent = name === "chat" ? state.session?.title || state.draftTitle || "新会话" : pageTitles[name];
    document.title = `${$("#page-title").textContent} · memoryBot`;
  }
  async function navigate(name) {
    showPage(name);
    setSidebar(false);
    if (state.key && name !== "chat") await loadPage();
  }
  async function loadPage() {
    if (state.page === "chat") {
      if (state.session) await openSession(state.session.session_id);
      else await loadSessions();
    } else await loadCollection(state.page);
  }
  function renderAttachments() {
    const list = $("#attachments");
    list.replaceChildren();
    for (const [fileId, name] of state.attachments) {
      const item = el("span", name, "attachment");
      const remove = button("×", "remove-attachment", fileId, "");
      remove.setAttribute("aria-label", `移除 ${name}`);
      item.append(remove);
      list.append(item);
    }
  }
  function taskNode(task, includeInput = true) {
    const card = el("article", null, "task-card"); card.dataset.taskId = task.task_id;
    if (includeInput && task.input) {
      const user = el("div", null, "user-turn"), bubble = el("div", null, "user-message");
      bubble.append(el("div", task.input.text || "处理指定资料", "user-text"));
      if (task.input.file_ids?.length) bubble.append(el("small", `${task.input.file_ids.length} 份资料`, "message-files"));
      user.append(bubble, iconButton("copy", "复制提问", "copy-input", task.task_id)); card.append(user);
    }
    const turn = el("div", null, "assistant-turn"), avatar = el("span", null, "assistant-avatar"); avatar.append(icon("bot"));
    const answer = el("div", null, "assistant-message");
    answer.append(el("div", null, "answer-text markdown-body"), el("div", null, "answer-status"), el("div", null, "answer-resources"), el("div", null, "answer-meta"));
    turn.append(avatar, answer); card.append(turn); patchTaskNode(card, task); return card;
  }
  function patchTaskNode(card, task) {
    const body = $(".answer-text", card), streaming = !terminal.has(task.state);
    // 每轮 patch 重置划词延迟标记（结束态/思考态分支不经过 renderMarkdown）：
    // 仅当本轮 renderMarkdown 又因选区跳过时重新置位，避免残留开关常开。
    delete body.dataset.deferredRender;
    const draft = state.drafts.get(task.task_id);
    const text = streaming && draft?.attempt !== undefined ? draft.text : task.result?.text || draft?.text || "";
    body.setAttribute("aria-label", streaming ? "正在回复" : "回复内容");
    if (text) { body.classList.remove("thinking"); renderMarkdown(body, text); }
    else if (!streaming) { body.classList.remove("thinking"); body.textContent = task.confirmation?.reason || task.error?.message || labels[task.state] || "已结束"; delete body.dataset.text; }
    else if (!body.classList.contains("thinking")) {
      body.replaceChildren(el("span"), el("span"), el("span")); body.classList.add("thinking"); body.setAttribute("aria-label", "正在回复"); delete body.dataset.text;
      markdownBlocks.delete(body);
    }
    const progress = state.progress.get(task.task_id);
    const pendingMemory = task.pending_memory_confirmations || [];
    const statusKey = JSON.stringify([task.state, task.cancel_requested, task.error, task.confirmation, progress, task.memory_status, task.steps, pendingMemory]);
    const status = $(".answer-status", card);
    if (status.dataset.signature !== statusKey) {
      const wasOpen = $("details", status)?.open; status.replaceChildren(); status.dataset.signature = statusKey;
      const steps = (task.steps || []).slice().sort((a, b) => a.step_no - b.step_no);
      const running = steps.find(step => step.state === "running"), latest = steps.at(-1);
      const finalPhase = {succeeded: task.kind === "chat" ? "回复已完成" : "已完成", failed: "执行失败", cancelled: "已停止"}[task.state];
      const phase = finalPhase || (task.cancel_requested ? "正在停止…" : running ? running.label : progress || (latest ? latest.label : "已接收，等待开始"));
      const detail = el("details", null, "task-details"); detail.open = Boolean(wasOpen);
      const summary = el("summary");
      summary.append(el("span", "执行过程", "execution-title"), el("span", `${steps.length ? steps.length + " 步 · " : ""}${phase}`, "execution-phase"));
      const path = steps.length > 5 ? [steps[0].label, steps[1].label, "…", steps.at(-2).label, latest.label] : steps.map(step => step.label);
      const memoryLabel = pendingMemory.length ? "记忆待核对" : task.memory_status === "pending" ? "记忆整理中" : labels[task.memory_status] || task.memory_status;
      if (pendingMemory.length) summary.append(el("span", memoryLabel, "execution-memory"));
      const list = el("ol", null, "execution-steps");
      for (const step of steps) {
        const item = el("li", null, "execution-step"); item.dataset.stepId = step.step_id; item.dataset.state = step.state;
        const head = el("div", null, "step-heading");
        head.append(el("span", step.label, "step-label"), badge(step.state, step.state === "running" ? "进行中" : null));
        const duration = el("time", null, "step-duration");
        if (step.state === "running" && step.started_at) duration.dataset.startedAt = step.started_at;
        duration.textContent = formatDuration(step.elapsed_ms ?? (step.finished_at && step.started_at ? new Date(step.finished_at) - new Date(step.started_at) : null));
        head.append(duration); item.append(head);
        const text = stepSummary(step.summary || {});
        if (text) item.append(el("p", text, "step-result"));
        if (step.summary?.sources?.length) {
          const sources = step.summary.sources, sourceText = el("p", null, "step-sources");
          for (const source of sources.slice(0, 2)) {
            const title = Array.from((source.title || source.uri || "来源").replace(/\s+/g, " ").trim());
            if (sourceText.childNodes.length) sourceText.append(" · ");
            sourceText.append(el("span", title.length > 40 ? title.slice(0, 39).join("") + "…" : title.join(""), "step-source-title"));
          }
          const total = step.summary.source_count ?? sources.length;
          if (total > 2) sourceText.append(` 等 ${total} 项来源`);
          item.append(sourceText);
        }
        list.append(item);
      }
      const info = el("div", null, "task-detail-content");
      if (path.length) info.append(el("p", path.join(" → "), "execution-path"));
      if (task.memory_status && task.memory_status !== "not_requested" && !pendingMemory.length) {
        info.append(el("p", memoryLabel, "execution-memory"));
      }
      if (task.error) info.append(el("p", task.error.message, "step-result"));
      if (task.confirmation) {
        info.append(button("核对结果", "confirm-task", task.task_id), button("停止任务", "cancel-confirmation", task.task_id));
      } else if (streaming && task.task_id !== "pending" && task.kind !== "chat") {
        const stop = button(task.cancel_requested ? "正在停止…" : "停止任务", "cancel-task", task.task_id);
        stop.disabled = Boolean(task.cancel_requested); info.append(stop);
      }
      if (task.task_id !== "pending") info.append(button("刷新进度", "refresh-task", task.task_id, "subtle"));
      for (const child of pendingMemory) {
        info.append(el("p", child.confirmation.reason, "step-result"));
        const recheck = button("核对记忆", "confirm-task", task.task_id);
        const cancel = button("停止记忆整理", "cancel-confirmation", task.task_id);
        recheck.dataset.confirmationTask = cancel.dataset.confirmationTask = child.task_id;
        info.append(recheck, cancel);
      }
      detail.append(summary, list, info); status.append(detail); updateExecutionTimes();
    }
    const resources = $(".answer-resources", card), resourceKey = JSON.stringify([task.result?.citations, task.result?.file_ids]);
    if (resources.dataset.signature !== resourceKey) {
      const opened = $(".citations", resources)?.open; resources.replaceChildren(); resources.dataset.signature = resourceKey;
      if (task.result?.citations?.length) { const citations = citationNode(task.result.citations); citations.open = Boolean(opened); resources.append(citations); }
      if (task.result?.file_ids?.length) {
        const files = el("div", null, "result-files");
        for (const fileId of task.result.file_ids) { const file = state.files.find(item => item.file_id === fileId); const link = button(file?.name || "下载成果", "download", fileId); link.prepend(icon("file")); files.append(link); }
        resources.append(files);
      }
    }
    const meta = $(".answer-meta", card), metaKey = JSON.stringify([task.state, Boolean(text), task.created_at]);
    if (meta.dataset.signature !== metaKey) {
      meta.dataset.signature = metaKey; meta.replaceChildren();
      if (text && task.task_id !== "pending") meta.append(iconButton("copy", "复制回复", "copy-answer", task.task_id));
      const time = el("time", task.created_at ? new Date(task.created_at).toLocaleTimeString("zh-CN", {hour: "2-digit", minute: "2-digit", hour12: false}) : ""); time.title = formatTime(task.created_at); meta.append(time);
      if (task.kind === "chat" && ["failed", "cancelled"].includes(task.state)) meta.append(button("重试", "retry-task", task.task_id, "subtle"));
    }
  }
  function formatDuration(milliseconds) {
    if (milliseconds === null || milliseconds === undefined || !Number.isFinite(Number(milliseconds))) return "";
    const seconds = Math.max(0, Number(milliseconds)) / 1000;
    return seconds < 60 ? `${seconds.toFixed(1)} 秒` : `${Math.floor(seconds / 60)} 分 ${Math.floor(seconds % 60)} 秒`;
  }
  function updateExecutionTimes() {
    for (const node of document.querySelectorAll(".step-duration[data-started-at]")) node.textContent = formatDuration(Date.now() - new Date(node.dataset.startedAt));
  }
  function stepSummary(summary) {
    const parts = [];
    if (summary.tool_name) parts.push(`工具：${summary.tool_name}`);
    if (summary.source_count !== undefined || summary.sources?.length) parts.push(`${summary.source_count ?? summary.sources.length} 项来源`);
    if (summary.schedule_count !== undefined) parts.push(`找到 ${summary.schedule_count} 项计划`);
    if (summary.file_name) parts.push(summary.file_name);
    if (summary.file_count !== undefined) parts.push(`${summary.file_count} 份资料`);
    if (summary.character_count !== undefined) parts.push(`${summary.character_count} 字`);
    if (summary.tool_call_count !== undefined) parts.push(`${summary.tool_call_count} 次工具调用`);
    if (summary.completed !== undefined && summary.total !== undefined) parts.push(`已处理 ${summary.completed} / ${summary.total} ${summary.unit === "file" ? "份资料" : "段"}`);
    if (summary.memory_status) parts.push(labels[summary.memory_status] || summary.memory_status);
    if (summary.confirmed) parts.push("已核对结果");
    return parts.join(" · ");
  }
  function mergeSteps(previous = [], incoming = []) {
    const steps = new Map(previous.map(step => [step.step_id, step]));
    for (const step of incoming) {
      const current = steps.get(step.step_id);
      if (!current || (step.event_seq || 0) >= (current.event_seq || 0)) steps.set(step.step_id, step);
    }
    return [...steps.values()].sort((a, b) => a.step_no - b.step_no);
  }
  function citationNode(citations) {
    const section = el("details", null, "citations");
    section.append(el("summary", `${citations.length} 项来源`));
    for (const citation of citations) {
      const item = el("div", null, "citation");
      item.append(el("strong", `${citation.id ? "[" + citation.id + "] " : ""}${citation.title || "来源"}`), el("blockquote", citation.quote || ""));
      if (citation.source_time) item.append(el("small", formatTime(citation.source_time)));
      item.append(el("code", citation.uri));
      if (/^https?:\/\//i.test(citation.uri || "")) {
        const link = el("a", "打开原文");
        link.href = citation.uri;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        item.append(link);
      } else if (citation.file_id) item.append(button("下载来源", "download", citation.file_id, "subtle"));
      else if (citation.task_id) item.append(button("查看来源任务", "open-task", citation.task_id, "subtle"));
      else item.append(button("查看来源", "source-memory", citation.uri, "subtle"));
      section.append(item);
    }
    return section;
  }
  function nearBottom() { const scroll = $("#chat-scroll"); return scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 100; }
  function scrollBottom() { const scroll = $("#chat-scroll"); scroll.scrollTop = scroll.scrollHeight; state.followBottom = true; $("#jump-latest").hidden = true; }
  function activeTask() { return [...state.tasks.values()].find(task => task.kind === "chat" && task.session_id === state.session?.session_id && !terminal.has(task.state)); }
  function updateComposer() {
    const active = activeTask();
    for (const control of document.querySelectorAll('[data-action="new-session"]')) control.disabled = !identity.canCreateSession();
    $("#welcome h2").textContent = state.connectionError?.connectionTitle || (state.workspaceLoading ? "正在连接 MemoryBot" : "开始一段对话");
    $("#welcome p").textContent = state.connectionError?.message || "检索记忆、整理资料，或安排下一步。";
    $("#welcome .suggestions").hidden = Boolean(state.connectionError);
    $("#stop-button").hidden = !active; $("#stop-button").disabled = Boolean(active?.cancel_requested);
    $("#send-button").hidden = Boolean(active);
    $("#send-button").disabled = state.sending || !identity.canSubmit() || state.templateUnavailable || !($("#message").value.trim() || state.attachments.size || $("#chat-template").value);
    identity.render();
    if (active) $("#composer-reason").hidden = true;
    else if (state.templateUnavailable) {
      $("#composer-reason").textContent = "所选模板当前不可用，请重新选择模板或自由对话。";
      $("#composer-reason").hidden = false;
    }
    $("#composer-mode").textContent = $("#chat-template").value ? $("#chat-template").selectedOptions[0]?.textContent || "" : "";
  }
  function currentAgentId() { return identity.currentAgent(); }
  function populateAgents(select, selected) {
    select.replaceChildren();
    for (const agent of state.agents) option(select, agent.agent_id, agent.agent_id, agent.agent_id === selected);
    if (selected && !state.agents.some(agent => agent.agent_id === selected)) option(select, selected, selected, true);
    if (!select.options.length) option(select, "", "暂无可用 Agent");
  }
  function renderAgentPicker() { identity.render(); }
  function resizeComposer() { const input = $("#message"); input.style.height = "auto"; input.style.height = `${Math.min(200, Math.max(44, input.scrollHeight))}px`; updateComposer(); }
  const pendingReplyRenders = new Set();
  let fullConversationRender = false;
  function scheduleRender(taskId) {
    if (taskId) pendingReplyRenders.add(taskId); else fullConversationRender = true;
    if (state.renderScheduled) return;
    state.renderScheduled = true;
    requestAnimationFrame(() => {
      state.renderScheduled = false;
      if (fullConversationRender) renderConversation();
      else {
        for (const card of $("#conversation").children) {
          const task = state.tasks.get(card.dataset.taskId);
          if (task && pendingReplyRenders.has(card.dataset.taskId)) patchTaskNode(card, task);
        }
        renderPreview();
        if (state.followBottom) scrollBottom(); else $("#jump-latest").hidden = nearBottom();
      }
      pendingReplyRenders.clear(); fullConversationRender = false;
    });
  }
  // 仅在存在因保护划词而跳过的渲染时补渲：每次点击与在输入框内移动光标都会触发
  // isCollapsed 的 selectionchange，无差别全量重渲染代价过高。
  document.addEventListener("selectionchange", () => {
    if (window.getSelection()?.isCollapsed && document.querySelector("[data-deferred-render]")) scheduleRender();
  });
  function renderConversation() {
    const tasks = [...state.tasks.values()].filter(task => task.kind === "chat" && task.session_id === state.session?.session_id).sort((a, b) => a.seq - b.seq);
    if (state.pendingSend) tasks.push(state.pendingSend);
    const list = $("#conversation"), wanted = new Set(tasks.map(task => task.task_id));
    for (const node of [...list.children]) if (!wanted.has(node.dataset.taskId)) node.remove();
    let preceding = null;
    for (const task of tasks) {
      let node = [...list.children].find(item => item.dataset.taskId === task.task_id);
      if (!node) node = taskNode(task); else patchTaskNode(node, task);
      const position = preceding ? preceding.nextElementSibling : list.firstElementChild;
      if (position !== node) list.insertBefore(node, position);
      preceding = node;
    }
    $("#welcome").hidden = tasks.length > 0;
    $("#history-more").hidden = !state.historyCursor;
    renderAttachments(); showPage(state.page); renderPreview(); updateComposer();
    if (state.followBottom) scrollBottom(); else $("#jump-latest").hidden = nearBottom();
  }
  function updateTask(task) {
    const current = state.tasks.get(task.task_id);
    if (Number.isInteger(task.last_event_seq) && task.last_event_seq < current?.last_event_seq) return current;
    const updated = {...current, ...task, steps: mergeSteps(current?.steps, task.steps)};
    state.tasks.set(task.task_id, updated);
    renderConversation();
    return updated;
  }
  async function getTask(taskId) {
    const version = state.workspaceVersion;
    const task = await api(`/tasks/${id(taskId)}`);
    return version === state.workspaceVersion ? updateTask(task) : task;
  }
  function renderPreview() {
    if (state.previewTask && $("#dialog").open) {
      const task = state.tasks.get(state.previewTask);
      if (task) {
        const existing = $(".task-card", $("#dialog-body"));
        if (existing?.dataset.taskId === task.task_id) patchTaskNode(existing, task);
        else $("#dialog-body").replaceChildren(taskNode(task, !!task.input));
      } else {
        // 预览任务已被清理（切换会话/重置工作区）：正文不再更新，同步清掉划词延迟标记。
        clearDeferredRenders($("#dialog-body"));
      }
    }
  }
  async function openTask(taskId) {
    const task = await getTask(taskId);
    if (task.session_id && task.kind === "chat") {
      closeDialog();
      if (state.session?.session_id !== task.session_id) await openSession(task.session_id);
      updateTask(task); showPage("chat");
      const card = [...$("#conversation").children].find(node => node.dataset.taskId === taskId);
      card?.scrollIntoView({block: "center", behavior: "smooth"});
      if (!settled(task)) watchTask(task);
      return;
    }
    dialog("任务进度与结果", taskNode(task, !!task.input));
    state.previewTask = taskId;
    if (!settled(task)) watchTask(task);
  }
  function stopStreams() {
    for (const controller of state.streams.values()) controller.abort();
    state.streams.clear();
  }
  function wait(ms, signal) {
    return new Promise(resolve => {
      if (signal.aborted) return resolve();
      const timer = setTimeout(done, ms);
      function done() { clearTimeout(timer); signal.removeEventListener("abort", done); resolve(); }
      signal.addEventListener("abort", done, {once: true});
    });
  }
  function settled(task) {
    return terminal.has(task.state) && !["pending", "stored"].includes(task.memory_status);
  }
  async function handleEvent(taskId, block) {
    let type = "message", data = "";
    for (const line of block.split("\n")) {
      if (line.startsWith("event:")) type = line.slice(6).trim();
      if (line.startsWith("data:")) data += (data ? "\n" : "") + line.slice(5).trimStart();
    }
    if (!data) return null;
    const event = JSON.parse(data), payload = event.payload || {};
    if (type.startsWith("step.") && payload.step_id) {
      const task = state.tasks.get(taskId);
      if (task) task.steps = mergeSteps(task.steps, [{...payload, event_seq: payload.event_seq || event.event_seq}]);
    }
    if (type === "answer.reset") state.drafts.set(taskId, {attempt: payload.attempt, text: ""});
    if (type === "answer.delta") {
      let draft = state.drafts.get(taskId);
      // 410 重放场景（见 watchTask）：草稿已丢弃，首个增量直接作为新基线，
      // 不依赖可能已被事件窗口裁剪的 answer.reset，正文从下限继续流式显示。
      if (!draft || draft.attempt < payload.attempt) draft = {attempt: payload.attempt, text: ""};
      if (draft.attempt === payload.attempt) draft.text += payload.text || "";
      state.drafts.set(taskId, draft);
    }
    if (type === "progress") state.progress.set(taskId, payload.message + (payload.total ? ` (${payload.completed || 0}/${payload.total})` : ""));
    if (type === "memory.updated") {
      const task = state.tasks.get(taskId);
      if (task?.pending_memory_confirmations?.length) await getTask(taskId);
      else if (task) updateTask({
        ...task, last_event_seq: event.event_seq, memory_status: payload.memory_status,
        memory_operation_id: payload.memory_operation_id,
      });
    }
    if (type === "task.completed" || type === "task.updated") await getTask(taskId);
    scheduleRender(type === "answer.delta" || type === "answer.reset" ? taskId : undefined);
    return event;
  }
  async function watchTask(task) {
    if (state.streams.has(task.task_id)) return;
    const controller = new AbortController();
    state.streams.set(task.task_id, controller);
    let after = 0, backoff = 1000;
    try {
      while (!controller.signal.aborted) {
        try {
          const auth = headers();
          auth.set("Accept", "text/event-stream");
          if (after) auth.set("Last-Event-ID", `${task.task_id}:${after}`);
          const response = await fetch(`${API}/tasks/${id(task.task_id)}/events?after=${after}`, {headers: auth, signal: controller.signal, credentials: "same-origin"});
          if (response.status === 410) {
            // 事件窗口已裁剪：本地草稿与重放无法衔接（中间段缺失），丢弃后以
            // 重放的首个增量为新基线；若 reset 已被裁剪也不会永久丢正文。
            state.drafts.delete(task.task_id);
            const snapshot = await getTask(task.task_id);
            if (settled(snapshot) || snapshot.state === "waiting_confirmation") return;
            after = terminal.has(snapshot.state) ? snapshot.last_event_seq : snapshot.event_floor_seq - 1;
            continue;
          }
          if (!response.ok) throw await decodeError(response);
          const reader = response.body.getReader(), decoder = new TextDecoder();
          let buffer = "";
          try {
            while (!controller.signal.aborted) {
              const chunk = await reader.read();
              if (chunk.done) break;
              buffer += decoder.decode(chunk.value, {stream: true});
              buffer = buffer.replace(/\r\n/g, "\n");
              let boundary;
              while ((boundary = buffer.indexOf("\n\n")) >= 0) {
                const block = buffer.slice(0, boundary);
                buffer = buffer.slice(boundary + 2);
                const raw = block.split("\n").find(line => line.startsWith("id:"));
                const seq = raw ? Number(raw.slice(raw.lastIndexOf(":") + 1)) : null;
                if (seq && seq <= after) continue;
                const event = await handleEvent(task.task_id, block);
                if (event) { after = event.event_seq; backoff = 1000; }
                const current = state.tasks.get(task.task_id);
                // 切换会话/清理工作区会移除任务并与在途事件竞态：目标不在即终止本流。
                if (!current) return;
                if (current.state === "waiting_confirmation") return;
                if (event && settled(current)) return;
              }
            }
          } finally { await reader.cancel().catch(() => {}); }
          if (controller.signal.aborted) return;
          const snapshot = await getTask(task.task_id);
          if (settled(snapshot) || snapshot.state === "waiting_confirmation") return;
          await wait(1500, controller.signal);
        } catch (error) {
          if (controller.signal.aborted) return;
          if ([400, 401, 403, 404].includes(error.status)) { report(error); return; }
          state.progress.set(task.task_id, "正在重新连接，已保存的进度会继续显示…");
          renderConversation();
          await wait(backoff, controller.signal);
          backoff = Math.min(backoff * 2, 15000);
        }
      }
    } finally {
      if (state.streams.get(task.task_id) === controller) state.streams.delete(task.task_id);
      if (state.page === "files") loadCollection("files").catch(report);
    }
  }

  const collectionPaths = {files: "/files", plans: "/schedules", memories: "/memories", templates: "/templates"};
  async function loadCollection(name, more = false, session = state.session) {
    const moreButton = $(`#${name}-more`);
    const cursor = more ? state.cursors[name] : null;
    if (more && (!cursor || moreButton?.disabled)) return;
    const request = state.collectionRequests[name] = (state.collectionRequests[name] || 0) + 1;
    if (!more) {
      resetPagination(name, moreButton);
      const params = {limit: 100};
      if (name === "files") params.purpose = $("#file-filter").value;
      if (name === "memories") {
        params.q = $("#memory-query").value.trim();
        params.memory_scope = $("#memory-scope").value;
      }
      if (name === "templates") {
        const agentId = session?.agent_id || identity.binding()?.agent_id;
        if (!agentId) { state.templates = []; renderCollection(name); return; }
        params.agent_id = agentId;
        const scope = session?.scope || state.draftScope || defaultScope();
        params.memory_scope = scope.memory_scope; params.memory_owner = scope.memory_owners || []; params.resource_uri = scope.resource_ids || [];
        params.knowledge_base_id = scope.knowledge_base_ids || [];
      }
      state.collectionParams[name] = params;
    }
    const loading = $(`#${name}-loading`);
    const list = $({files: "#file-list", plans: "#plan-list", memories: "#memory-list"}[name] || "#chat-template");
    if (loading) loading.hidden = false;
    if (moreButton) moreButton.disabled = true;
    list.setAttribute("aria-busy", "true");
    try {
      const result = await api(collectionPaths[name] + query({...state.collectionParams[name], cursor}), {session});
      if (request !== state.collectionRequests[name]) return;
      state[name] = more ? [...state[name], ...result.items] : result.items;
      state.cursors[name] = result.next_cursor;
      renderCollection(name);
      if (name === "templates" && result.next_cursor) return loadCollection(name, true, session);
    } catch (error) {
      if (request === state.collectionRequests[name]) throw error;
    } finally {
      if (request === state.collectionRequests[name]) {
        if (loading) loading.hidden = true;
        if (moreButton) moreButton.disabled = false;
        list.setAttribute("aria-busy", "false");
      }
    }
  }
  function baseCard(title, status) {
    const card = el("article", null, "card"), head = el("div", null, "card-header");
    head.append(el("h3", title));
    if (status) head.append(badge(status));
    card.append(head);
    return card;
  }
  function renderCollection(name) {
    if (name === "templates") {
      const selectedTemplate = $("#chat-template").value;
      populateTemplates($("#chat-template"), selectedTemplate);
      state.templateUnavailable = Boolean(selectedTemplate && !state.templates.some(item => item.id === selectedTemplate));
      if (state.templateUnavailable) option($("#chat-template"), selectedTemplate, "原模板（当前不可用）", true);
      populateFormats($("#chat-format"), $("#chat-template").value, $("#chat-format").value);
      updateTemplateDescription(); return;
    }
    const targets = {files: "file-list", plans: "plan-list", memories: "memory-list"};
    const container = $("#" + targets[name]);
    container.replaceChildren();
    $(`#${name}-count`).textContent = `已载入 ${state[name].length} 项${state.cursors[name] ? " · 还有更多" : ""}`;
    const memoryScope = $("#memory-scope").selectedOptions[0].textContent, memoryQuery = state.collectionParams.memories?.q;
    if (name === "memories") $("#memory-results-label").textContent = `${memoryScope} · ${memoryQuery ? "相关结果" : "记忆列表"}`;
    if (!state[name].length) empty(container, state.key ? {files: "暂无资料。上传文件或收录网页后，可用于对话。", plans: "暂无计划。创建提醒或周期任务，结果会回到会话。", memories: memoryQuery ? `${memoryScope}中暂无相关结果。` : `${memoryScope}中暂无记忆，可以先记住一条信息。`}[name] : "连接工作空间后查看。");
    for (const item of state[name]) {
      let card;
      if (name === "files") {
        card = baseCard(item.name, item.state);
        card.append(el("p", item.metadata?.summary || (item.purpose === "source" ? item.state === "ready" ? "资料已就绪" : "资料处理中" : "工作成果"), "card-text"));
        card.append(el("p", `${item.purpose === "source" ? "资料" : "成果"} · ${item.size_bytes === null ? "计算大小中" : `${Math.ceil(item.size_bytes / 1024)} KB`} · ${formatTime(item.created_at)}`, "meta"));
        if (item.metadata?.parsed_ranges?.length) card.append(el("p", "读取范围：" + item.metadata.parsed_ranges.map(range => `${range.unit} ${range.start}–${range.end}`).join("，"), "meta"));
        if (item.previous_file_id) card.append(el("p", `修订自 ${item.previous_file_id}`, "meta"));
        const actions = el("div", null, "actions");
        if (item.state === "ready") actions.append(button("用于对话", "attach", item.file_id), button("下载", "download", item.file_id));
        actions.append(button("处理记录", "open-task", item.task_id));
        card.append(actions);
      } else if (name === "plans") {
        card = baseCard(item.name, item.state);
        card.append(el("p", item.task_input?.text, "card-text"));
        card.append(el("p", ruleLabel(item), "meta"), el("p", `下次：${formatTime(item.next_run_at, item.timezone)} · ${item.timezone}`, "meta"));
        const actions = el("div", null, "actions");
        if (["active", "paused"].includes(item.state)) {
          actions.append(button("编辑", "edit-plan", item.schedule_id), button(item.state === "active" ? "暂停" : "恢复", item.state === "active" ? "pause-plan" : "resume-plan", item.schedule_id), button("取消计划", "cancel-plan", item.schedule_id, "subtle danger"));
        }
        actions.append(button("打开会话", "open-session", item.session_id), button("执行记录", "plan-runs", item.schedule_id));
        card.append(actions);
      } else if (name === "memories") {
        card = baseCard(item.title || "记忆");
        const owner = item.owner_space || "";
        const ownerLabel = owner.startsWith("user:") ? `用户 ${owner.slice(5)}` : owner.startsWith("agent:") ? `Agent ${owner.slice(6)}` : owner;
        card.append(el("p", [memoryCategoryLabels[item.category] || item.category, ownerLabel].filter(Boolean).join(" · "), "memory-identity"));
        card.append(el("p", item.text, "card-text"), el("p", formatTime(item.updated_at), "meta"));
        if (item.source_refs?.length) card.append(citationNode(item.source_refs.map(ref => ({...ref, title: ref.file_id ? `资料 ${ref.file_id}` : "记忆来源", uri: ref.uri || ref.file_id || ref.task_id}))));
        const actions = el("div", null, "actions");
        if (item.can_correct !== false) actions.append(button("更正", "correct-memory", item.uri));
        if (item.can_forget === true) actions.append(button("遗忘", "forget-memory", item.uri, "subtle danger"));
        card.append(actions);
      }
      const content = el("div", null, "record-content");
      const actions = $(".actions", card);
      const marker = el("div", null, "record-marker");
      marker.append(icon({files: "file", plans: "clock", memories: "memory"}[name]));
      card.classList.add("record");
      card.dataset.kind = name;
      for (const child of [...card.childNodes]) if (child !== actions) content.append(child);
      card.append(marker, content, actions);
      container.append(card);
    }
    $("#" + name + "-more").hidden = !state.cursors[name];
  }
  function updateTemplateDescription() {
    const template = state.templates.find(item => item.id === $("#chat-template").value);
    $("#template-description").textContent = template ? `${template.description || template.instruction || template.name} 成果会显示在当前会话。` : "选择模板可生成周报、交接稿等成果，结果会显示在当前会话。";
    updateComposer();
  }
  function uploadDialog(isUrl = false) {
    const form = formDialog(isUrl ? "收录网页" : "上传资料", isUrl
      ? '<label class="full">网页地址<input name="url" type="url" required placeholder="https://…"></label>'
      : '<label class="full">选择文件<input name="file" type="file" accept=".txt,.md,.csv,text/plain,text/markdown,text/csv" required></label><p class="form-help full">支持 TXT、Markdown、CSV，每份最大 50 MiB。处理完成后可用于问答。</p>', isUrl ? "收录" : "上传并处理", async (form, key) => {
      let body;
      const scope = state.session?.scope || defaultScope();
      if (isUrl) body = {source_kind: "url", source_url: form.elements.url.value, scope};
      else {
        const file = form.elements.file.files[0];
        if (file.size > 50 * 1024 * 1024) throw new Error("请选择 50 MiB 以内的文件");
        body = new FormData(); body.append("file", file); body.append("scope", JSON.stringify(scope));
      }
      const result = await api("/files" + query({agent_id: currentAgentId()}), {method: "POST", body, key, timeout: 120000});
      closeDialog();
      await navigate("files");
      if (result.task) { updateTask(result.task); watchTask(result.task); }
      toast("资料已接收，正在处理");
    });
    identity.operationSummary(form);
  }
  async function download(fileId) {
    const file = state.files.find(item => item.file_id === fileId) || await api(`/files/${id(fileId)}`);
    const response = await fetch(`${API}/files/${id(fileId)}/content`, {headers: headers(), credentials: "same-origin"});
    if (!response.ok) throw await decodeError(response);
    const url = URL.createObjectURL(await response.blob());
    const link = el("a");
    link.href = url; link.download = file.name || fileId;
    document.body.append(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  }
  function ruleLabel(plan) {
    const rule = plan.rule;
    if (rule.type === "once") return `一次提醒 · ${formatTime(rule.at, plan.timezone)}`;
    if (rule.type === "interval") return `每 ${rule.interval_seconds} 秒执行`;
    return `每周 ${rule.weekdays.map(day => ["一", "二", "三", "四", "五", "六", "日"][day - 1]).join("、")} ${rule.local_time}`;
  }
  function localDatetime(value) {
    const date = value ? new Date(value) : new Date(Date.now() + 5 * 60 * 1000);
    return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, value ? 19 : 16);
  }
  async function planDialog(scheduleId) {
    const connection = state.connectionVersion;
    const plan = scheduleId ? await api(`/schedules/${id(scheduleId)}`) : null;
    const originalAt = plan?.rule?.at;
    const firstPage = plan ? {items: [], next_cursor: null} : await api("/sessions?limit=100");
    const sessions = new Map(firstPage.items.map(session => [session.session_id, session]));
    let sessionCursor = firstPage.next_cursor;
    const selectedSessionId = plan?.session_id || state.session?.session_id;
    // 引用资料/归属会话失效不应阻断编辑：确认失效（404）的资料提示后随保存移除
    // 引用并同步清出本地缓存；暂时性失败（5xx/网络/超时）保留引用，避免误删。
    const requestedFileIds = plan?.task_input?.file_ids || [];
    const [selectedSession, fileResults] = await Promise.all([
      selectedSessionId && !sessions.has(selectedSessionId) ? api(`/sessions/${id(selectedSessionId)}?limit=1`).catch(() => null) : null,
      Promise.allSettled(requestedFileIds.map(fileId => api(`/files/${id(fileId)}`))),
    ]);
    // 连接代次变化（如换 Key）：挂起响应已属旧连接，终止整次编辑加载，不再
    // 用旧数据弹出表单（AbortError 由 report 静默忽略，与 api() 的检查一致）。
    if (connection !== state.connectionVersion) throw new DOMException("连接已更新", "AbortError");
    if (selectedSession) sessions.set(selectedSessionId, selectedSession.session);
    else if (plan && selectedSessionId && !sessions.has(selectedSessionId)) sessions.set(selectedSessionId, {session_id: selectedSessionId, title: "会话已不可访问", unreachable: true});
    const availableFiles = new Map(state.files.filter(item => item.state === "ready").map(file => [file.file_id, file]));
    const missingFileIds = [], unreachableFileIds = [];
    for (const [index, result] of fileResults.entries()) {
      const fileId = requestedFileIds[index];
      if (result.status === "fulfilled") availableFiles.set(result.value.file_id, result.value);
      else if (result.reason?.status === 404) { missingFileIds.push(fileId); availableFiles.delete(fileId); }
      else { unreachableFileIds.push(fileId); availableFiles.set(fileId, {file_id: fileId, name: `${fileId}（暂时无法访问）`}); }
    }
    let planTemplates = [];
    const form = formDialog(plan ? "编辑计划" : "新建计划", '<label class="full">计划名称<input name="name" required maxlength="128" placeholder="例如：周五工作周报"></label><label class="full">归属会话<select name="session_id" required></select></label><label class="full" data-plan-agent>新会话专用身份<select name="binding_id"></select></label><label class="full">任务内容<textarea name="text" placeholder="到点需要完成什么？"></textarea></label><label>执行模板<select name="template_id"></select></label><label>成果格式<select name="output_format"><option value="markdown">Markdown</option><option value="csv">CSV</option></select></label><label class="full">引用资料（可多选）<select name="file_ids" multiple size="3"></select></label><label>执行频率<select name="rule_type"><option value="once">一次提醒</option><option value="weekly">每周</option><option value="interval">固定间隔</option></select></label><label>时区<input name="timezone" required></label><label class="full" data-rule="once">一次时间（本机时区）<input name="at" type="datetime-local"></label><label class="full" data-rule="interval" hidden>间隔秒数<input name="interval_seconds" type="number" min="60" max="31536000" value="3600"></label><div class="full" data-rule="weekly" hidden><p class="form-help">星期</p><div class="weekdays"></div><label class="form-field">当地时间<input name="local_time" type="time" value="09:00"></label></div><p class="form-help full">执行结果会显示在所选会话，可在会话中继续追问。</p>', plan ? "保存修改" : "创建计划", async (form, key) => {
      const fields = form.elements;
      if (plan && sessions.get(plan.session_id)?.unreachable) {
        // 归属会话不可访问：后端仅支持纯名称修改（免会话校验路径），其余字段已禁用。
        const name = fields.name.value.trim();
        if (!name) throw new Error("请填写计划名称。");
        await api(`/schedules/${id(plan.schedule_id)}`, {method: "PATCH", body: {action: "update", expected_revision: plan.revision, name}, key});
        closeDialog(); await navigate("plans"); toast("计划已更新");
        return;
      }
      const taskInput = {
        text: fields.text.value, file_ids: [...fields.file_ids.selectedOptions].map(item => item.value),
        template_id: fields.template_id.value || null, output_format: fields.output_format.value,
      };
      const template = planTemplates.find(item => item.id === taskInput.template_id);
      const templateUnavailable = taskInput.template_id && !template;
      if (templateUnavailable) {
        const previous = plan?.task_input;
        const previousFiles = previous?.file_ids || [];
        const sameInputs = taskInput.template_id === previous?.template_id && taskInput.text === (previous.text || "") &&
          taskInput.output_format === (previous.output_format || "markdown") &&
          taskInput.file_ids.length === previousFiles.length && previousFiles.every(fileId => taskInput.file_ids.includes(fileId));
        if (!sameInputs) throw new Error("原执行模板不可用。修改任务内容时，请选择其他模板或自由对话。");
      }
      if (!taskInput.text && !taskInput.file_ids.length && !taskInput.template_id) throw new Error("请填写任务内容、选择资料或选择执行模板。");
      if (template?.input?.text_required && !taskInput.text.trim()) throw new Error("所选模板需要填写任务内容。");
      let rule;
      if (fields.rule_type.value === "once") {
        if (!fields.at.value) throw new Error("请选择提醒时间");
        const at = originalAt && fields.at.value === initialAtValue ? originalAt : new Date(fields.at.value).toISOString();
        rule = {type: "once", at};
      } else if (fields.rule_type.value === "interval") rule = {type: "interval", interval_seconds: Number(fields.interval_seconds.value)};
      else {
        const weekdays = [...form.querySelectorAll('[name="weekday"]:checked')].map(item => Number(item.value));
        if (!weekdays.length) throw new Error("请选择执行星期");
        rule = {type: "weekly", weekdays, local_time: fields.local_time.value.length === 5 ? fields.local_time.value + ":00" : fields.local_time.value};
      }
      const body = {name: fields.name.value.trim(), rule, timezone: fields.timezone.value};
      if (!templateUnavailable) body.task_input = taskInput;
      if (plan) { body.action = "update"; body.expected_revision = plan.revision; }
      else if (fields.session_id.value === "new") {
        const session = await api("/sessions", {method: "POST", key: key + "-session", body: {title: fields.name.value.trim(), binding_id: fields.binding_id.value, scope: identity.bindings().find(item => item.binding_id === fields.binding_id.value)?.default_scope || defaultScope()}});
        body.session_id = session.session_id;
      } else body.session_id = fields.session_id.value;
      await api(plan ? `/schedules/${id(plan.schedule_id)}` : "/schedules", {method: plan ? "PATCH" : "POST", body, key});
      closeDialog(); await navigate("plans"); toast(plan ? "计划已更新" : "计划已创建");
    });
    const fields = form.elements;
    function renderSessionOptions(selected) {
      fields.session_id.replaceChildren();
      for (const session of sessions.values()) {
        option(fields.session_id, session.session_id, session.title, session.session_id === selected);
      }
      if (!plan) option(fields.session_id, "new", "新建计划会话", selected === "new" || !sessions.size);
    }
    renderSessionOptions(selectedSessionId);
    fields.session_id.disabled = !!plan;
    if (sessionCursor) {
      const loadMore = el("button", "加载更多会话", "subtle full");
      loadMore.type = "button";
      loadMore.dataset.planMoreSessions = "";
      fields.session_id.closest("label").after(loadMore);
      loadMore.addEventListener("click", async () => {
        loadMore.disabled = true;
        try {
          const page = await api("/sessions" + query({limit: 100, cursor: sessionCursor}));
          for (const session of page.items) sessions.set(session.session_id, session);
          sessionCursor = page.next_cursor;
          renderSessionOptions(fields.session_id.value);
          loadMore.hidden = !sessionCursor;
          loadMore.textContent = "加载更多会话";
        } catch {
          loadMore.textContent = "重试加载会话";
        } finally { loadMore.disabled = false; }
      });
    }
    const planIdentity = el("div", null, "identity-operation-summary full");
    const planSummary = el("p"); planSummary.setAttribute("role", "status");
    const configurePlan = button("配置专用身份与读取范围", "", undefined, "subtle");
    planIdentity.append(planSummary, configurePlan); fields.binding_id.closest("label").after(planIdentity);
    function populatePlanIdentities() {
      const selected = fields.binding_id.value || identity.selected(); fields.binding_id.replaceChildren();
      for (const item of identity.bindings()) option(fields.binding_id, item.binding_id, `${item.display_name || item.agent_id}${item.is_default ? " · 默认" : ""} · ${item.agent_id}`, item.binding_id === selected);
    }
    populatePlanIdentities();
    const planTarget = identity.targetKey();
    configurePlan.addEventListener("click", () => identity.configure({forPlan: true, onClose: () => {
      if (planTarget !== identity.targetKey()) { planDialog().catch(report); return; }
      populatePlanIdentities(); dialog(plan ? "编辑计划" : "新建计划", form); refreshPlanTemplates();
    }}).catch(report));
    const save = $("button[type=submit]", form);
    const templateFeedback = el("div", null, "full");
    const templateError = el("p", "模板加载失败。", "form-error");
    templateError.setAttribute("role", "alert");
    const retryTemplates = el("button", "重试加载模板", "subtle");
    retryTemplates.type = "button";
    retryTemplates.dataset.planRetryTemplates = "";
    templateFeedback.hidden = true;
    templateFeedback.append(templateError, retryTemplates);
    fields.output_format.closest("label").after(templateFeedback);
    let planTemplatesRequest = 0;
    async function refreshPlanTemplates() {
      const request = ++planTemplatesRequest;
      save.disabled = fields.template_id.disabled = true;
      templateFeedback.hidden = true;
      $("[data-plan-agent]", form).hidden = fields.session_id.value !== "new";
      const session = sessions.get(fields.session_id.value);
      if (session?.unreachable && plan) {
        // 归属会话不可访问：模板上下文无法解析（http 层会校验 context_session_id
        // 指向的会话），且后端仅支持纯名称修改——跳过模板加载，直接放开保存。
        planSummary.textContent = "归属会话已不可访问，仅可修改计划名称。";
        configurePlan.hidden = true;
        save.disabled = false;
        return;
      }
      const planBinding = identity.bindings().find(item => item.binding_id === fields.binding_id.value);
      const agentId = session?.agent_id || planBinding?.agent_id;
      const scope = session?.scope || planBinding?.default_scope || defaultScope();
      configurePlan.hidden = fields.session_id.value !== "new";
      const selectedIdentity = identity.bindings().find(item => item.agent_id === agentId);
      planSummary.textContent = `${selectedIdentity?.display_name || "会话助手"} · ${scope.memory_owners?.length || 0} 个记忆来源 · ${scope.knowledge_base_ids?.length || 0} 个知识库`;
      if (!agentId) { templateError.textContent = "请配置已就绪的专用身份。"; templateFeedback.hidden = false; return; }
      const selected = fields.template_id.value || plan?.task_input?.template_id;
      const templates = []; let cursor = null;
      try {
        do {
          const page = await api("/templates" + query({context_session_id: session?.session_id, binding_id: session ? session.binding_id : planBinding?.binding_id, agent_id: agentId, memory_scope: scope.memory_scope, resource_uri: scope.resource_ids || [], memory_owner: scope.memory_owners || [], knowledge_base_id: scope.knowledge_base_ids || [], limit: 100, cursor}));
          if (request !== planTemplatesRequest) return;
          templates.push(...page.items); cursor = page.next_cursor;
        } while (cursor);
      } catch {
        if (request !== planTemplatesRequest) return;
        templateFeedback.hidden = false;
        return;
      }
      planTemplates = templates;
      fields.template_id.replaceChildren(); option(fields.template_id, "", "自由对话", !selected);
      for (const item of templates) option(fields.template_id, item.id, item.name || item.id, item.id === selected);
      if (selected && selected === plan?.task_input?.template_id && fields.template_id.value !== selected) {
        option(fields.template_id, selected, "原执行模板（不可用）", true);
        fields.template_id.selectedOptions[0].disabled = true;
      }
      fields.template_id.disabled = save.disabled = false;
      updatePlanFormats();
    }
    function updatePlanFormats() {
      const preferred = fields.output_format.value || plan?.task_input?.output_format;
      const template = planTemplates.find(item => item.id === fields.template_id.value);
      fields.output_format.closest("label").hidden = !template;
      fields.output_format.replaceChildren();
      const originalFormat = fields.template_id.value && plan?.task_input?.output_format;
      for (const format of template?.output?.formats || [originalFormat || "markdown"]) {
        option(fields.output_format, format, format.toUpperCase(), format === preferred);
      }
    }
    retryTemplates.addEventListener("click", refreshPlanTemplates);
    fields.binding_id.addEventListener("change", refreshPlanTemplates);
    fields.session_id.addEventListener("change", refreshPlanTemplates);
    fields.template_id.addEventListener("change", updatePlanFormats);
    for (const file of availableFiles.values()) option(fields.file_ids, file.file_id, file.name, plan?.task_input?.file_ids?.includes(file.file_id));
    const fileNotices = [];
    if (missingFileIds.length) fileNotices.push(el("p", `有 ${missingFileIds.length} 份引用资料已不可访问，保存后将移除其引用。`, "form-help full"));
    if (unreachableFileIds.length) fileNotices.push(el("p", `有 ${unreachableFileIds.length} 份引用资料暂时无法访问，已保留引用；如需移除请稍后重试编辑。`, "form-help full"));
    for (const notice of fileNotices) notice.setAttribute("role", "status");
    if (fileNotices.length) fields.file_ids.closest("label").after(...fileNotices);
    for (const [index, day] of ["一", "二", "三", "四", "五", "六", "日"].entries()) {
      const label = el("label", day), check = el("input"); check.type = "checkbox"; check.name = "weekday"; check.value = index + 1;
      check.checked = (plan?.rule?.weekdays || [5]).includes(index + 1); label.prepend(check); $(".weekdays", form).append(label);
    }
    fields.name.value = plan?.name || ""; fields.text.value = plan?.task_input?.text || "";
    fields.output_format.value = plan?.task_input?.output_format || "markdown";
    fields.timezone.value = plan?.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || "Asia/Shanghai";
    fields.rule_type.value = plan?.rule?.type || "once";
    fields.at.step = "1";
    fields.at.value = localDatetime(originalAt);
    const initialAtValue = fields.at.value;
    fields.interval_seconds.value = plan?.rule?.interval_seconds || 3600;
    fields.local_time.step = "1";
    fields.local_time.value = plan?.rule?.local_time || "09:00";
    const ruleGroups = form.querySelectorAll("[data-rule]");
    const showRule = () => {
      for (const group of ruleGroups) {
        group.hidden = group.dataset.rule !== fields.rule_type.value;
        for (const input of group.querySelectorAll("input")) input.disabled = group.hidden;
      }
    };
    fields.rule_type.addEventListener("change", showRule); showRule();
    if (plan && sessions.get(selectedSessionId)?.unreachable) {
      // 归属会话不可访问：后端仅支持纯名称修改（service 层免会话校验路径），
      // 其余输入全部禁用，避免构造出注定失败或丢字段的提交。置于 showRule()
      // 之后，防止其重启用激活规则组的输入。
      for (const field of [fields.text, fields.template_id, fields.output_format, fields.file_ids, fields.rule_type, fields.timezone, fields.at, fields.interval_seconds, fields.local_time, ...form.querySelectorAll('[name="weekday"]')]) field.disabled = true;
      const unreachableNotice = el("p", "归属会话已不可访问，仅可修改计划名称；恢复会话访问后可再调整其他内容。", "form-help full");
      unreachableNotice.setAttribute("role", "status");
      fields.name.closest("label").after(unreachableNotice);
    }
    await refreshPlanTemplates();
  }
  async function changePlan(scheduleId, action) {
    const plan = state.plans.find(item => item.schedule_id === scheduleId) || await api(`/schedules/${id(scheduleId)}`);
    await api(`/schedules/${id(scheduleId)}`, {method: "PATCH", body: {action, expected_revision: plan.revision}});
    await loadCollection("plans");
    toast({pause: "计划已暂停", resume: "计划已恢复", cancel: "计划已取消"}[action]);
  }
  async function planRuns(scheduleId, cursor = null, existing = []) {
    const page = await api(`/schedules/${id(scheduleId)}/runs` + query({cursor, limit: 30}));
    const list = el("div", null, "runs-list");
    const items = [...existing, ...page.items];
    for (const task of items) {
      state.tasks.set(task.task_id, task);
      const row = button("", "open-task", task.task_id, "run-row");
      row.append(el("span", formatTime(task.scheduled_at || task.created_at)), badge(task.state)); list.append(row);
    }
    if (!items.length) list.append(el("p", "首次执行后，这里会显示任务结果。", "form-help"));
    if (page.next_cursor) {
      const more = el("button", "加载更多", "secondary"); more.type = "button";
      more.onclick = () => planRuns(scheduleId, page.next_cursor, items).catch(report); list.append(more);
    }
    dialog("计划执行记录", list);
  }
  function memoryDialog(action, uri) {
    const memory = state.memories.find(item => item.uri === uri);
    const markup = action === "forget" ? '<p class="form-help full">遗忘后，该条记忆将从后续问答、上下文和自动整理中排除。原始资料继续保留，处理结果可在任务中查看。</p>' : '<label class="full">信息内容<textarea name="text" required maxlength="32768" placeholder="填写需要记住的事实或新的正确内容"></textarea></label><label class="full">来源 URI（可选）<input name="source" placeholder="ctx://…"></label>' + (action === "remember" ? '<label class="full">重新记住的原记忆 URI（可选）<input name="memory_uri" placeholder="填写已遗忘条目的 ctx://… 地址"></label>' : '');
    const form = formDialog({remember: "记住信息", correct: "更正记忆", forget: "遗忘记忆"}[action], markup, action === "forget" ? "确认遗忘" : "保存", async (form, key) => {
      const body = {action, source_refs: [], fact_scope: {mode: "entry"}};
      if (uri) body.memory_uri = uri;
      if (action === "remember" && form.elements.memory_uri.value.trim()) body.memory_uri = form.elements.memory_uri.value.trim();
      if (action !== "forget") {
        body.new_text = form.elements.text.value;
        if (form.elements.source.value.trim()) body.source_refs = [{file_id: null, task_id: null, uri: form.elements.source.value.trim(), quote: ""}];
      }
      const result = await api("/memory-actions" + query({agent_id: currentAgentId()}), {method: "POST", body, key});
      closeDialog(); updateTask(result.task); await openTask(result.task.task_id);
      toast("记忆操作已接收");
    });
    identity.operationSummary(form);
    if (memory && action === "correct") form.elements.text.value = memory.text;
    if (uri && action === "forget") form.prepend(el("code", uri, "form-help full"));
  }
  async function sendMessage(event) {
    event.preventDefault();
    if (state.sending || activeTask()) return;
    if (!state.key) { connectDialog(); return; }
    if (state.connectionError) { report(state.connectionError); return; }
    if (!identity.canSubmit() || state.templateUnavailable) { report(new Error(state.templateUnavailable ? "请选择可用模板。" : identity.reason())); return; }
    const submittedText = $("#message").value;
    const submittedAttachments = new Map(state.attachments);
    const input = {text: submittedText.trim(), file_ids: [...submittedAttachments.keys()], template_id: $("#chat-template").value || null, output_format: $("#chat-format").value};
    if (!input.text && !input.file_ids.length && !input.template_id) return;
    const version = state.workspaceVersion;
    state.sending = true; state.followBottom = true;
    updateComposer();
    try {
      const previewApplied = await identity.refresh();
      if (version !== state.workspaceVersion) return;
      if (!previewApplied) throw new Error("消息或会话已更改，请重新发送。");
      if (!identity.ready()) {
        state.sending = false;
        throw new Error(identity.reason());
      }
      state.pendingSend = {task_id: "pending", state: "queued", kind: "chat", input, created_at: new Date().toISOString()};
      renderConversation();
      if (!state.session) {
        const title = state.draftTitle || (input.text || "资料处理").slice(0, 32);
        const body = {title, scope: state.draftScope || defaultScope(), binding_id: identity.selected()};
        const fingerprint = JSON.stringify(body);
        if (state.sessionRequest?.fingerprint !== fingerprint) state.sessionRequest = {fingerprint, key: requestId()};
        const session = await api("/sessions", {method: "POST", key: state.sessionRequest.key, body});
        if (version !== state.workspaceVersion) return;
        state.sessionRequest = null; state.session = session; identity.sessionPointer(session.session_id);
        renderAgentPicker();
      }
      const fingerprint = JSON.stringify({session: state.session.session_id, input});
      if (state.sendRequest?.fingerprint !== fingerprint) state.sendRequest = {fingerprint, key: requestId()};
      const task = await api(`/sessions/${id(state.session.session_id)}/tasks`, {method: "POST", body: input, key: state.sendRequest.key});
      if (version !== state.workspaceVersion) return;
      state.sendRequest = null; state.pendingSend = null;
      if ($("#message").value === submittedText) $("#message").value = "";
      for (const [fileId, name] of submittedAttachments) if (state.attachments.get(fileId) === name) state.attachments.delete(fileId);
      updateTask(task); watchTask(task); $("#status-banner").hidden = true; resizeComposer();
      await loadSessions();
    } catch (error) { if (version === state.workspaceVersion) report(error); }
    finally { if (version === state.workspaceVersion) { state.sending = false; state.pendingSend = null; renderConversation(); } }
  }
  async function copyText(text) {
    const value = text || "";
    if (navigator.clipboard?.writeText) {
      try { await navigator.clipboard.writeText(value); toast("已复制"); return; } catch {}
    }
    // navigator.clipboard 仅在安全上下文可用；内网按 IP + HTTP 访问时回退到 execCommand。
    const restore = document.activeElement;
    const field = el("textarea", null, "sr-only");
    field.value = value;
    document.body.append(field);
    try {
      field.select();
      if (!document.execCommand("copy")) throw new Error("copy failed");
      toast("已复制");
    } catch { toast("复制失败，请手动复制"); }
    finally {
      field.remove();
      if (restore?.isConnected) restore.focus({ preventScroll: true });
    }
  }
  function retryTask(taskId) {
    const task = state.tasks.get(taskId); if (!task?.input || activeTask()) return;
    const template = $("#chat-template"), templateId = task.input.template_id;
    if (templateId && !state.templates.some(item => item.id === templateId)) {
      report(new Error("原执行模板不可用。请选择可用模板后重新发送。"));
      return;
    }
    $("#message").value = task.input.text || ""; state.attachments.clear();
    for (const fileId of task.input.file_ids || []) state.attachments.set(fileId, state.files.find(item => item.file_id === fileId)?.name || "资料");
    template.value = templateId || ""; populateFormats($("#chat-format"), templateId, task.input.output_format);
    updateTemplateDescription(); resizeComposer(); renderAttachments(); $("#composer").requestSubmit();
  }
  async function action(name, target) {
    const value = target.dataset.id;
    if (name === "connect") return connectDialog();
    if (name === "close-dialog") return closeDialog();
    if (name === "disconnect") return disconnect();
    if (name === "open-sidebar") return setSidebar(true);
    if (name === "close-sidebar") return setSidebar(false);
    if (name === "toggle-options") { const options = $("#composer-options"); options.hidden = !options.hidden; target.setAttribute("aria-expanded", String(!options.hidden)); return; }
    if (name === "jump-latest") return scrollBottom();
    if (name === "copy-code") return copyText($("code", target.closest("pre"))?.textContent);
    if (name === "copy-input") return copyText(state.tasks.get(value)?.input?.text);
    if (name === "copy-answer") return copyText(state.tasks.get(value)?.result?.text || state.drafts.get(value)?.text);
    if (name === "new-session" && identity.canCreateSession()) return newSession();
    if (name === "reconnect") return connect();
    if (!state.key) return connectDialog();
    if (name === "configure-identity") return identity.configure();
    if (name === "session-settings") return sessionSettings();
    if (name === "rename-session") return sessionSettings(value);
    if (name === "archive-session") return archiveSession(value);
    if (name === "retry-task") return retryTask(value);
    if (name === "stop-current") { const task = activeTask(); if (task) return action("cancel-task", {dataset: {id: task.task_id}}); return; }
    if (name === "open-session") return openSession(value);
    if (name === "refresh-sessions") return loadSessions();
    if (name === "more-sessions") return loadSessions(true);
    if (name === "more-history") { if (state.session) return openSession(state.session.session_id, true); return; }
    if (name === "refresh") return loadPage();
    if (name.startsWith("more-")) return loadCollection(name.slice(5), true);
    if (name === "suggest") { showPage("chat"); $("#message").value = target.dataset.text; resizeComposer(); $("#message").focus(); return; }
    if (name === "upload") return uploadDialog();
    if (name === "add-url") return uploadDialog(true);
    if (name === "download") return download(value);
    if (name === "attach") { const file = state.files.find(item => item.file_id === value); if (!file) return toast("资料已不可用，请刷新后重试。"); state.attachments.set(value, file.name); showPage("chat"); renderAttachments(); identity.queue(); updateComposer(); toast("资料已加入下一条消息"); return; }
    if (name === "remove-attachment") { state.attachments.delete(value); renderAttachments(); identity.queue(); updateComposer(); return; }
    if (name === "open-task") return openTask(value);
    if (name === "refresh-task") return getTask(value);
    if (name === "cancel-task") { const task = await api(`/tasks/${id(value)}/cancel`, {method: "POST", body: {}}); updateTask(task); watchTask(task); return; }
    if (name === "confirm-task" || name === "cancel-confirmation") {
      const task = state.tasks.get(value);
      const child = task?.pending_memory_confirmations?.find(item => item.task_id === target.dataset.confirmationTask);
      const confirmation = (target.dataset.confirmationTask ? child : task)?.confirmation;
      if (!confirmation) return;
      target.disabled = true;
      try {
        const decision = name === "confirm-task" ? "recheck" : "cancel";
        const updated = await api(`/tasks/${id(child?.task_id || value)}/confirm`, {method: "POST", body: {operation_id: confirmation.operation_id, decision}});
        watchTask(child ? await getTask(value) : updateTask(updated));
      } finally { target.disabled = false; }
      return;
    }
    if (name === "new-plan") return planDialog();
    if (name === "edit-plan") return planDialog(value);
    if (["pause-plan", "resume-plan", "cancel-plan"].includes(name)) return changePlan(value, name.split("-")[0]);
    if (name === "plan-runs") return planRuns(value);
    if (name === "remember") return memoryDialog("remember");
    if (name === "correct-memory") return memoryDialog("correct", value);
    if (name === "forget-memory") return memoryDialog("forget", value);
    if (name === "source-memory") {
      const content = el("div"), status = el("p", "正在读取来源…", "form-help");
      status.setAttribute("role", "status"); content.setAttribute("aria-busy", "true");
      content.append(status); dialog("来源内容", content);
      try {
        const result = await api("/memories" + query({uri: value, limit: 100}));
        if (!content.isConnected) return;
        content.replaceChildren();
        for (const source of result.items) content.append(el("h3", source.title || "来源"), el("p", source.text, "answer-text"), el("p", source.uri, "meta"));
        if (!result.items.length) content.append(el("p", "来源内容已更新，请重新检索。", "form-help"));
      } catch (failure) {
        if (content.isConnected) content.replaceChildren(el("p", failure.message, "form-error"), button("重试", "source-memory", value, "secondary"));
      } finally { content.removeAttribute("aria-busy"); }
      return;
    }
  }

  document.addEventListener("click", event => {
    const target = event.target.closest("[data-action],[data-page]");
    if (!target) return;
    event.preventDefault();
    Promise.resolve(target.dataset.page ? navigate(target.dataset.page) : action(target.dataset.action, target)).catch(report);
  });
  $("#composer").addEventListener("submit", sendMessage);
  $("#message").addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); $("#composer").requestSubmit(); }
  });
  $("#file-filter").addEventListener("change", () => loadCollection("files").catch(report));
  $("#memory-search").addEventListener("submit", event => { event.preventDefault(); loadCollection("memories").catch(report); });
  $("#memory-scope").addEventListener("change", () => loadCollection("memories").catch(report));
  $("#chat-template").addEventListener("change", () => {
    state.templateUnavailable = false; populateFormats($("#chat-format"), $("#chat-template").value); updateTemplateDescription(); identity.queue();
  });
  $("#message").addEventListener("input", () => { identity.queue(); resizeComposer(); });
  $("#chat-format").addEventListener("change", () => identity.queue());
  $("#chat-scroll").addEventListener("scroll", () => { state.followBottom = nearBottom(); $("#jump-latest").hidden = state.followBottom; }, {passive: true});
  let searchTimer;
  let searchComposing = false;
  function queueSessionSearch() {
    clearTimeout(searchTimer);
    state.sessionListRequest += 1;
    resetPagination("sessions", $("#session-more"));
    $("#clear-session-search").hidden = !$("#session-search").value;
    if (searchComposing) return;
    searchTimer = setTimeout(() => loadSessions().catch(report), 180);
  }
  $("#session-search").addEventListener("input", queueSessionSearch);
  $("#session-search").addEventListener("compositionstart", () => { searchComposing = true; queueSessionSearch(); });
  $("#session-search").addEventListener("compositionend", () => { searchComposing = false; queueSessionSearch(); });
  $("#clear-session-search").addEventListener("click", () => {
    clearTimeout(searchTimer);
    $("#session-search").value = "";
    $("#clear-session-search").hidden = true;
    $("#session-search").focus();
    if (state.key) loadSessions().catch(report);
  });
  $("#memory-query").addEventListener("input", () => { $("#clear-memory-query").hidden = !$("#memory-query").value; });
  $("#clear-memory-query").addEventListener("click", () => {
    $("#memory-query").value = "";
    $("#clear-memory-query").hidden = true;
    $("#memory-query").focus();
    if (state.key) loadCollection("memories").catch(report);
  });
  $("#session-filter").addEventListener("change", () => loadSessions().catch(report));
  document.addEventListener("keydown", event => { if (event.key === "Escape") setSidebar(false); });
  for (const node of document.querySelectorAll("[data-icon]")) node.replaceWith(icon(node.dataset.icon));
  resizeComposer();
  const executionTimer = setInterval(updateExecutionTimes, 1000);
  window.addEventListener("pagehide", () => clearInterval(executionTimer));
  window.addEventListener("pagehide", stopStreams);
  window.addEventListener("message", event => {
    if (!embedded || event.origin !== location.origin || event.source !== window.parent) return;
    if (event.data?.type === "memorybot:theme" && ["light", "dark"].includes(event.data.theme)) {
      document.documentElement.dataset.theme = event.data.theme;
    }
    if (event.data?.type === "memorybot:refresh") {
      const refresh = state.connectionError ? connect : loadPage;
      Promise.resolve(state.key ? refresh() : connectDialog()).catch(report);
    }
  });
  if (state.key) connect().catch(error => { report(error); if (!embedded && error.status === 401) connectDialog(); });
  else {
    renderConversation();
    for (const name of Object.keys(collectionPaths)) renderCollection(name);
    if (embedded) report(new Error("在「身份与 API Key」中填写用户 Key，开始使用 memoryBot。"));
  }
})();
