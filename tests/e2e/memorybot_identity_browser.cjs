// Run with node --test; provide puppeteer through NODE_PATH and Chrome through CHROME_PATH.
const assert = require("node:assert/strict");
const {test} = require("node:test");
const http = require("node:http");
const fs = require("node:fs/promises");
const path = require("node:path");
const puppeteer = require("puppeteer");

for (const role of ["MEMBER", "ADMIN", "ROOT"]) test(`memoryBot ${role} dedicated identity, sources, conversation and plans`, {timeout: 120000}, async () => {
  const bindings = [], sessions = [], writes = [], previews = [], errors = [];
  let sequence = 0;
  const owner = "user:alice", knowledgeBase = "6363f4f3-41f9-492f-b72c-bf70db287c21";
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, "http://localhost");
    const json = data => { res.writeHead(200, {"Content-Type": "application/json"}); res.end(JSON.stringify({data})); };
    try {
      if (url.pathname === "/bot" || url.pathname.startsWith("/bot/static/") || url.pathname === "/memory-viewer/theme.css") {
        const name = url.pathname === "/bot" ? "memorybot/static/index.html" : url.pathname === "/memory-viewer/theme.css" ? "server/memory_viewer_static/theme.css" : `memorybot/static/${path.basename(url.pathname)}`;
        const content = await fs.readFile(path.join(__dirname, "../..", name));
        res.writeHead(200, {"Content-Type": name.endsWith(".js") ? "application/javascript" : name.endsWith(".css") ? "text/css" : "text/html"}); res.end(content); return;
      }
      if (url.pathname === "/api/v1/admin/accounts") return json({accounts: [{account_id: "acme"}], next_after: null});
      if (url.pathname === "/api/v1/admin/accounts/acme/users") return json({users: [{user_id: "alice"}], next_after: null});
      let raw = ""; for await (const chunk of req) raw += chunk;
      const body = raw ? JSON.parse(raw) : {};
      const route = url.pathname.replace("/api/v1/bot", "");
      if (req.method !== "GET") writes.push({route, body, headers: req.headers});
      const execution = role !== "ROOT" || req.headers["x-bot-user-id"] ? {account_id: "acme", user_id: "alice", role: "MEMBER"} : null;
      const context = binding => ({actor: {role, account_id: "acme", user_id: role !== "ROOT" ? "alice" : "root"}, registered_user: role !== "ROOT", execution_identity: execution,
        binding_id: binding?.binding_id, agent: binding ? {agent_id: binding.agent_id, display_name: binding.display_name, owner_user_id: "alice"} : null,
        memory: {authorized_owner_spaces: [owner, ...bindings.map(item => `agent:${item.agent_id}`), "agent:delivery"], effective_owner_spaces: binding?.default_scope.memory_owners || [], selected_resource_count: 0, selected_knowledge_base_count: binding?.default_scope.knowledge_base_ids.length || 0, write_owner_spaces: binding ? [owner, `agent:${binding.agent_id}`] : []},
        conversation_ready: Boolean(binding), blocking_reasons: []});
      if (route === "/context") return json(context(bindings[0]));
      if (route === "/context-preview") {
        previews.push(body);
        const session = sessions.find(item => item.session_id === body.session_id);
        const binding = bindings.find(item => item.binding_id === (session?.binding_id || body.binding_id));
        const result = context(binding); result.memory.effective_owner_spaces = body.scope.memory_owners; result.memory.selected_knowledge_base_count = body.scope.knowledge_base_ids.length;
        return json({ready: Boolean(binding), issues: [], context: result});
      }
      if (route === "/config") return json({});
      if (route === "/identities" && req.method === "GET") return json({items: bindings, default_binding_id: bindings[0]?.binding_id});
      if (route === "/identities" && req.method === "POST") {
        sequence += 1; const agent_id = `mb_${sequence}`;
        const item = {binding_id: `bi_${sequence}`, account_id: "acme", user_id: "alice", agent_id, display_name: body.display_name, state: "ready", revision: 1, is_default: body.mode === "default", default_scope: {memory_scope: "authorized", memory_owners: body.mode === "default" ? [owner, `agent:${agent_id}`] : [`agent:${agent_id}`], resource_ids: [], knowledge_base_ids: []}};
        bindings.push(item); return json(item);
      }
      if (route.startsWith("/identities/") && req.method === "PATCH") {
        const item = bindings.find(entry => route.endsWith(entry.binding_id)); assert.equal(body.expected_revision, item.revision);
        item.default_scope = body.default_scope; item.revision += 1; return json(item);
      }
      if (route === "/memory-sources") {
        const rows = [{owner_space: owner, display_name: "Alice", kind: "user"}, ...bindings.map(item => ({owner_space: `agent:${item.agent_id}`, display_name: item.display_name, kind: "agent"})), {owner_space: "agent:delivery", display_name: "发布经验", kind: "agent"}];
        return json({items: rows.filter(item => item.display_name.includes(url.searchParams.get("q") || "")), selected: rows.filter(item => url.searchParams.getAll("selected_owner_space").includes(item.owner_space)), unavailable: [], next_after: null});
      }
      if (route === "/knowledge-bases") return json({available: true, items: [{id: knowledgeBase, name: "发布资料库", visibility: "private", permissions: {read: true}}, {id: "a3724839-328b-4d13-9141-e8f1c5d8be6a", name: "值班规范", visibility: "shared", permissions: {read: true}}]});
      if (route === "/templates") return json({items: [{id: "weekly", name: "周报", output: {formats: ["markdown"]}}], next_cursor: null});
      if (route === "/files") return json({items: [], next_cursor: null});
      if (route === "/schedules" && req.method === "GET") return json({items: [], next_cursor: null});
      if (route === "/schedules" && req.method === "POST") return json({schedule_id: "schedule_1", ...body});
      if (route === "/sessions" && req.method === "GET") return json({items: sessions, next_cursor: null});
      if (route === "/sessions" && req.method === "POST") {
        const binding = bindings.find(item => item.binding_id === body.binding_id);
        const item = {session_id: `session_${sessions.length + 1}`, title: body.title, binding_id: binding.binding_id, agent_id: binding.agent_id, scope: body.scope || binding.default_scope, revision: 1, created_at: new Date().toISOString()}; sessions.push(item); return json(item);
      }
      if (/^\/sessions\/[^/]+$/.test(route)) return json({session: sessions.find(item => route.endsWith(item.session_id)), messages: [], next_cursor: null});
      if (route.endsWith("/tasks")) return json({task_id: "task_1", session_id: sessions[0].session_id, kind: "chat", seq: 1, input: body, state: "succeeded", result: {text: "资料整理完成"}, memory_status: "unchanged", steps: []});
      if (route.endsWith("/events")) { res.writeHead(200, {"Content-Type": "text/event-stream"}); res.end(); return; }
      if (route === "/tasks/task_1") return json({task_id: "task_1", session_id: sessions[0].session_id, kind: "chat", seq: 1, state: "succeeded", memory_status: "unchanged"});
      return json({items: [], next_cursor: null});
    } catch (error) { errors.push(error.message); res.writeHead(500); res.end(JSON.stringify({error: {message: error.message}})); }
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const browser = await puppeteer.launch({headless: true, executablePath: process.env.CHROME_PATH || "C:/Program Files/Google/Chrome/Application/chrome.exe", args: ["--no-sandbox"]});
  try {
    const page = await browser.newPage(); page.on("pageerror", error => errors.push(error.message));
    await page.evaluateOnNewDocument(() => sessionStorage.setItem("memorybot.apiKey", "test-key"));
    await page.setViewport({width: 1280, height: 900}); await page.goto(`http://127.0.0.1:${server.address().port}/bot`);
    const clickText = async text => { await page.waitForFunction(value => [...document.querySelectorAll("#dialog button")].some(node => node.textContent === value && !node.disabled), {}, text); await page.evaluate(value => [...document.querySelectorAll("#dialog button")].find(node => node.textContent === value).click(), text); };
    await page.waitForSelector("#dialog[open] .identity-config");
    if (role === "ROOT") {
      await page.waitForSelector('[aria-label="执行租户"] option[value="acme"]'); await page.select('[aria-label="执行租户"]', "acme");
      await page.waitForSelector('[aria-label="执行用户"] option[value="alice"]'); await page.select('[aria-label="执行用户"]', "alice"); await clickText("使用所选用户");
    }
    if (role === "ADMIN") {
      assert.equal(await page.$eval('[aria-label="执行租户"]', node => node.value), "acme");
      await page.select('[aria-label="执行用户"]', "alice"); await clickText("使用所选用户");
    }
    await page.waitForFunction(() => document.querySelector(".settings-user")?.textContent === "执行用户：alice" && !document.querySelector(".identity-config").hasAttribute("aria-busy"));
    const nameInput = ".settings-create-agent input";
    await page.click(nameInput, {clickCount: 3}); await page.type(nameInput, "发布助手");
    await clickText("创建 Agent");
    await page.waitForFunction(() => document.querySelector('[aria-label="memoryBot 专用身份"]').value === "bi_1");
    await clickText("记忆来源");
    assert.match(await page.$eval('[aria-label="用户记忆"]', node => node.textContent), /租户 acme.*Alice（alice）.*users.*事实、偏好与会话归档/s);
    assert.match(await page.$eval('[aria-label="Agent 记忆"]', node => node.textContent), /agents.*发布助手（当前 Agent）/s);
    await Promise.all([
      page.waitForResponse(response => new URL(response.url()).searchParams.get("q") === "发布"),
      page.type('[aria-label="搜索记忆来源"]', "发布"),
    ]);
    await page.click('input[value="agent:delivery"]');
    assert.equal(await page.$$eval('input[value="agent:delivery"]', nodes => nodes.length), 1);
    assert.match(await page.$eval('input[value="agent:delivery"]', node => node.closest("label").textContent), /只读/);
    await Promise.all([
      page.waitForResponse(response => new URL(response.url()).pathname.endsWith("/memory-sources") && !new URL(response.url()).searchParams.get("q")),
      page.click('[aria-label="清除记忆来源搜索"]'),
    ]);
    await clickText("知识库"); await page.waitForSelector(`input[value="${knowledgeBase}"]`, {visible: true});
    await page.click(`input[value="${knowledgeBase}"]`);
    assert.match(await page.$eval(`input[value="${knowledgeBase}"]`, node => node.closest("label").textContent), /发布资料库.*个人/);
    await page.focus("#bot-settings-tab-2"); await page.keyboard.press("Home");
    await page.waitForSelector('#bot-settings-tab-0[aria-selected="true"]');
    await clickText("记忆来源");
    assert.equal(await page.$eval('input[value="agent:delivery"]', node => node.checked), true);
    await clickText("知识库");
    assert.equal(await page.$eval(`input[value="${knowledgeBase}"]`, node => node.checked), true);
    await clickText("保存并用于新会话");
    await page.waitForFunction(() => !document.querySelector("#dialog").open);
    assert.deepEqual(bindings[0].default_scope, {memory_scope: "authorized", memory_owners: [owner, "agent:mb_1", "agent:delivery"], resource_ids: [], knowledge_base_ids: [knowledgeBase]});

    await page.type("#message", "整理发布事项");
    await page.waitForFunction(() => !document.querySelector("#send-button").disabled); await page.click("#send-button");
    await page.waitForFunction(() => document.querySelector("#conversation").textContent.includes("资料整理完成"));
    assert.equal(sessions[0].binding_id, "bi_1");
    assert.deepEqual(sessions[0].scope.knowledge_base_ids, [knowledgeBase]);
    assert.ok(previews.some(item => item.input.text === "整理发布事项" && item.scope.knowledge_base_ids.includes(knowledgeBase)));

    await page.click('[data-action="new-session"]'); await page.click("#identity-configure");
    await page.click(".settings-create-agent>summary");
    await page.click(nameInput, {clickCount: 3}); await page.type(nameInput, "交接助手");
    await clickText("创建 Agent");
    await page.waitForFunction(() => document.querySelector('[aria-label="memoryBot 专用身份"]').value === "bi_2");
    await clickText("记忆来源");
    assert.match(await page.$eval('[aria-label="Agent 记忆"]', node => node.textContent), /交接助手（当前 Agent）/);
    await clickText("保存并用于新会话"); await page.waitForFunction(() => !document.querySelector("#dialog").open);
    assert.deepEqual(bindings[1].default_scope.memory_owners, ["agent:mb_2"]);

    await page.reload(); await page.waitForFunction(() => !document.querySelector("#identity-configure").disabled);
    await page.click("#identity-configure");
    await page.waitForSelector('#dialog[open] [aria-label="memoryBot 专用身份"]');
    assert.equal(await page.$eval('[aria-label="memoryBot 专用身份"]', node => node.value), "bi_2");
    await page.select('[aria-label="memoryBot 专用身份"]', "bi_1");
    await clickText("知识库");
    await page.waitForFunction(value => document.querySelector(`input[value="${value}"]`)?.checked, {}, knowledgeBase);
    await clickText("记忆来源");
    await page.waitForFunction(() => document.querySelector('[aria-label="Agent 记忆"]').textContent.includes("发布助手（当前 Agent）"));
    assert.equal(await page.$eval('input[value="agent:delivery"]', node => node.checked), true);
    await clickText("保存并用于新会话"); await page.waitForFunction(() => !document.querySelector("#dialog").open);

    await page.click('[data-page="plans"]'); await page.click('[data-action="new-plan"]');
    await page.waitForSelector('#dialog [name="binding_id"]');
    assert.equal(await page.$eval('#dialog [name="binding_id"]', node => node.value), "bi_1");
    await page.waitForFunction(() => !document.querySelector('#dialog button[type="submit"]').disabled);
    const historicalTemplates = page.waitForResponse(response => new URL(response.url()).pathname.endsWith("/templates"));
    await page.select('#dialog [name="session_id"]', "session_1");
    const historicalQuery = new URL((await historicalTemplates).url()).searchParams;
    assert.equal(historicalQuery.get("context_session_id"), "session_1");
    assert.deepEqual(historicalQuery.getAll("knowledge_base_id"), [knowledgeBase]);
    await page.select('#dialog [name="session_id"]', "new");
    await page.waitForFunction(() => !document.querySelector('#dialog button[type="submit"]').disabled);
    assert.match(await page.$eval('#dialog form', node => node.textContent), /发布助手 · 3 个记忆来源 · 1 个知识库/);
    await page.type('#dialog [name="name"]', "发布计划"); await page.type('#dialog [name="text"]', "整理进展");
    await page.click('#dialog button[type="submit"]'); await page.waitForFunction(() => !document.querySelector("#dialog").open);
    assert.equal(writes.find(item => item.route === "/schedules").body.session_id, "session_2");
    assert.equal(sessions[1].binding_id, "bi_1"); assert.deepEqual(sessions[1].scope.knowledge_base_ids, [knowledgeBase]);

    await page.click('[data-page="chat"]'); await page.click('[data-action="open-session"][data-id="session_1"]');
    await page.waitForFunction(() => document.querySelector("#page-title").textContent === "整理发布事项");
    await page.click("#session-settings");
    assert.equal(await page.$eval("#dialog-title", node => node.textContent), "重命名会话");
    assert.equal(await page.$eval('#dialog [name="title"]', node => node.value), "整理发布事项");
    await page.click('#dialog [data-action="close-dialog"]');
    await page.setViewport({width: 390, height: 844}); await page.click("#identity-configure");
    await page.waitForSelector("#dialog[open] .identity-config"); await clickText("记忆来源");
    assert.equal(await page.$eval('[aria-label="memoryBot 专用身份"]', node => node.value), "bi_1");
    await page.waitForFunction(() => document.querySelector('input[value="agent:delivery"]')?.checked);
    await clickText("知识库");
    await page.waitForFunction(value => document.querySelector(`input[value="${value}"]`)?.checked, {}, knowledgeBase);
    await clickText("记忆来源");
    const layout = await page.evaluate(() => ({width: innerWidth, body: document.body.scrollWidth, dialog: document.querySelector("#dialog").getBoundingClientRect().width}));
    assert.ok(layout.body <= layout.width); assert.ok(layout.dialog <= layout.width);
    assert.deepEqual(errors, []);
    if (role !== "MEMBER") assert.ok(writes.some(item => item.headers["x-bot-user-id"] === "alice" && item.headers["x-bot-account-id"] === "acme"));
    if (process.env.BOT_UI_EVIDENCE) {
      const directory = process.env.BOT_UI_EVIDENCE;
      await fs.mkdir(directory, {recursive: true});
      await page.screenshot({path: path.join(directory, `identity-${role.toLowerCase()}-mobile.png`)});
      const requests = writes.map(({route, body, headers}) => ({route, body, execution_account: headers["x-bot-account-id"], execution_user: headers["x-bot-user-id"]}));
      await fs.writeFile(path.join(directory, `identity-${role.toLowerCase()}.json`), JSON.stringify({role, bindings, sessions, requests, previews, layout}, null, 2));
    }
  } finally { await browser.close(); await new Promise(resolve => server.close(resolve)); }
});
