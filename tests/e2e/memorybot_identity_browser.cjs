// Run with node --test; provide puppeteer through NODE_PATH and Chrome through CHROME_PATH.
const assert = require("node:assert/strict");
const {test} = require("node:test");
const http = require("node:http");
const fs = require("node:fs/promises");
const path = require("node:path");
const puppeteer = require("puppeteer");

for (const role of ["MEMBER", "ADMIN", "ROOT"]) test(`memoryBot ${role} dedicated identity, sources, conversation and plans`, {timeout: 120000}, async () => {
  const bindings = [], sessions = [], writes = [], previews = [], errors = [], sources = [], templates = [];
  let sequence = 0, slowIdentities = false;
  const owner = "user:alice", knowledgeBase = "6363f4f3-41f9-492f-b72c-bf70db287c21";
  // 含失效/暂时不可访问引用资料与已删除归属会话的存量计划：编辑弹窗不得因此打不开。
  const planFixture = {schedule_id: "schedule_9", session_id: "session_1", revision: 1, state: "active", name: "存量周报",
    rule: {type: "weekly", weekdays: [5], local_time: "09:00"}, timezone: "Asia/Shanghai", next_run_at: "2026-12-04T01:00:00Z",
    task_input: {text: "汇总周报", file_ids: ["f_ok", "f_gone", "f_flaky"], output_format: "markdown"}};
  const orphanFixture = {schedule_id: "schedule_8", session_id: "session_dead", revision: 1, state: "active", name: "孤儿计划",
    rule: {type: "once", at: "2026-12-05T01:00:00Z"}, timezone: "Asia/Shanghai", next_run_at: "2026-12-05T01:00:00Z",
    task_input: {text: "孤儿任务", file_ids: [], template_id: "weekly", output_format: "markdown"}};
  const schedules = [planFixture, orphanFixture];
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, "http://localhost");
    const json = data => { res.writeHead(200, {"Content-Type": "application/json"}); res.end(JSON.stringify({data})); };
    try {
      if (url.pathname === "/bot" || url.pathname.startsWith("/bot/static/") || url.pathname === "/memory-viewer/theme.css") {
        const name = url.pathname === "/bot" ? "memorybot/static/index.html" : url.pathname === "/memory-viewer/theme.css" ? "server/memory_viewer_static/theme.css" : `memorybot/static/${path.basename(url.pathname)}`;
        const content = await fs.readFile(path.join(__dirname, "../..", name));
        res.writeHead(200, {"Content-Type": name.endsWith(".js") ? "application/javascript" : name.endsWith(".css") ? "text/css" : "text/html"}); res.end(content); return;
      }
      if (url.pathname === "/_slow-identities") { slowIdentities = !slowIdentities; return json({slowIdentities}); }
      if (url.pathname === "/api/v1/admin/accounts") {
        // 三页租户：后两页延迟返回，用于"加载更多租户"期间按钮可用性、用户列表
        // 保持与一致性校验（翻页中被丢弃的租户切换）断言。
        const after = url.searchParams.get("after");
        if (after === "p2") { await new Promise(resolve => setTimeout(resolve, 800)); return json({accounts: [{account_id: "beta"}], next_after: "p3"}); }
        if (after === "p3") { await new Promise(resolve => setTimeout(resolve, 800)); return json({accounts: [{account_id: "gamma"}], next_after: null}); }
        return json({accounts: [{account_id: "acme"}], next_after: "p2"});
      }
      if (url.pathname === "/api/v1/admin/accounts/acme/users") {
        if (url.searchParams.get("after") === "acme-p2") {
          await new Promise(resolve => setTimeout(resolve, 800));
          res.writeHead(503, {"Content-Type": "application/json"});
          res.end(JSON.stringify({error: {message: "用户分页暂时不可用"}})); return;
        }
        return json({users: [{user_id: "alice"}], next_after: "acme-p2"});
      }
      // 延迟返回：覆盖"用户查询在途期间再切租户，旧响应不得写入新租户列表"。
      if (url.pathname === "/api/v1/admin/accounts/beta/users") { await new Promise(resolve => setTimeout(resolve, 800)); return json({users: [{user_id: "bob"}], next_after: null}); }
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
      if (route === "/identities" && req.method === "GET") { if (slowIdentities) await new Promise(resolve => setTimeout(resolve, 800)); return json({items: bindings, default_binding_id: bindings[0]?.binding_id}); }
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
        sources.push(url.searchParams.get("q"));
        const rows = [{owner_space: owner, display_name: "Alice", kind: "user"}, ...bindings.map(item => ({owner_space: `agent:${item.agent_id}`, display_name: item.display_name, kind: "agent"})), {owner_space: "agent:delivery", display_name: "发布经验", kind: "agent"}];
        return json({items: rows.filter(item => item.display_name.includes(url.searchParams.get("q") || "")), selected: rows.filter(item => url.searchParams.getAll("selected_owner_space").includes(item.owner_space)), unavailable: [], next_after: null});
      }
      if (route === "/knowledge-bases") return json({available: true, items: [{id: knowledgeBase, name: "发布资料库", visibility: "private", permissions: {read: true}}, {id: "a3724839-328b-4d13-9141-e8f1c5d8be6a", name: "值班规范", visibility: "shared", permissions: {read: true}}]});
      if (route === "/templates") {
        templates.push(url.pathname + url.search);
        // 对齐 http 层：context_session_id 指向已删除会话时请求失败。
        if (url.searchParams.get("context_session_id") === "session_dead") { res.writeHead(404, {"Content-Type": "application/json"}); res.end(JSON.stringify({error: {code: "NOT_FOUND", message: "会话不存在或不可访问"}})); return; }
        return json({items: [{id: "weekly", name: "周报", output: {formats: ["markdown"]}}], next_cursor: null});
      }
      // 列表缓存里仍留着已被删除的 f_gone：回归"确认失效需同步清出本地缓存"。
      if (route === "/files") return json({items: [{file_id: "f_gone", name: "过期资料.txt", state: "ready"}], next_cursor: null});
      if (route === "/files/f_ok") return json({file_id: "f_ok", name: "发布记录.txt", state: "ready"});
      if (route === "/files/f_gone") { res.writeHead(404, {"Content-Type": "application/json"}); res.end(JSON.stringify({error: {code: "NOT_FOUND", message: "文件不存在或不可访问"}})); return; }
      if (route === "/files/f_flaky") { res.writeHead(503, {"Content-Type": "application/json"}); res.end(JSON.stringify({error: {code: "DEPENDENCY_UNAVAILABLE", message: "服务暂时不可用"}})); return; }
      if (route === "/sessions/session_dead") { res.writeHead(404, {"Content-Type": "application/json"}); res.end(JSON.stringify({error: {code: "NOT_FOUND", message: "会话不存在或不可访问"}})); return; }
      if (route === "/schedules" && req.method === "GET") return json({items: schedules, next_cursor: null});
      if (route === "/schedules" && req.method === "POST") {
        const item = {schedule_id: "schedule_1", state: "active", next_run_at: new Date().toISOString(), ...body}; schedules.push(item); return json(item);
      }
      if (route === "/schedules/schedule_9" && req.method === "GET") return json(planFixture);
      if (route === "/schedules/schedule_9" && req.method === "PATCH") { planFixture.revision += 1; Object.assign(planFixture, {name: body.name, rule: body.rule, task_input: body.task_input}); return json(planFixture); }
      if (route === "/schedules/schedule_8" && req.method === "GET") return json(orphanFixture);
      if (route === "/schedules/schedule_8" && req.method === "PATCH") {
        // 对齐 service 层：归属会话不存在时仅纯名称修改可跳过会话校验。
        if (Object.keys(body).some(key => !["action", "expected_revision", "name"].includes(key))) {
          res.writeHead(404, {"Content-Type": "application/json"}); res.end(JSON.stringify({error: {code: "NOT_FOUND", message: "归属会话不存在或不可访问"}})); return;
        }
        orphanFixture.revision += 1; orphanFixture.name = body.name; return json(orphanFixture);
      }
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

    if (role === "ROOT") {
      // 翻页（无切换）：追加选项期间取消键与页签保持可用，且不重置已选用户。
      await page.click("#identity-configure");
      await page.waitForSelector("#dialog[open] .identity-config");
      await page.waitForFunction(() => [...document.querySelector('[aria-label="执行租户"]').options].some(option => option.value === "acme"));
      await page.select('[aria-label="执行租户"]', "acme");
      await page.waitForFunction(() => [...document.querySelector('[aria-label="执行用户"]').options].some(option => option.value === "alice"));
      await page.select('[aria-label="执行用户"]', "alice");
      await clickText("加载更多租户");
      await page.waitForFunction(() => document.querySelector("#dialog .identity-config").getAttribute("aria-busy") === "true");
      const duringBusy = await page.evaluate(() => ({
        cancelEnabled: [...document.querySelectorAll("#dialog button")].find(button => button.textContent === "取消")?.disabled !== true,
        tabEnabled: document.querySelector("#bot-settings-tab-0")?.disabled !== true,
      }));
      assert.equal(duringBusy.cancelEnabled, true);
      assert.equal(duringBusy.tabEnabled, true);
      await page.waitForFunction(() => [...document.querySelector('[aria-label="执行租户"]').options].some(option => option.value === "beta"));
      const afterMore = await page.evaluate(() => ({
        userValue: document.querySelector('[aria-label="执行用户"]').value,
        userOptions: [...document.querySelector('[aria-label="执行用户"]').options].map(option => option.value),
      }));
      assert.equal(afterMore.userValue, "alice");
      assert.deepEqual(afterMore.userOptions, ["", "alice"]);
      // 翻页期间手动切换租户（change 被 pending 丢弃）：结束后用户列表须与当前租户一致。
      await clickText("加载更多租户");
      await page.waitForFunction(() => document.querySelector("#dialog .identity-config").getAttribute("aria-busy") === "true");
      await page.select('[aria-label="执行租户"]', "beta");
      await page.waitForFunction(() => [...document.querySelector('[aria-label="执行租户"]').options].some(option => option.value === "gamma"));
      await page.waitForFunction(() => [...document.querySelector('[aria-label="执行用户"]').options].some(option => option.value === "bob"), {timeout: 5000});
      const afterSwitch = await page.evaluate(() => [...document.querySelector('[aria-label="执行用户"]').options].map(option => option.value));
      assert.deepEqual(afterSwitch, ["", "bob"]);
      // 用户查询在途期间再切租户（change 被 pending 丢弃）：beta 的延迟响应
      // 返回时当前租户已是 acme，须被丢弃并按 acme 重载，不得出现"acme 租户 + bob 用户"。
      await page.select('[aria-label="执行租户"]', "acme");
      await page.waitForFunction(() => [...document.querySelector('[aria-label="执行用户"]').options].some(option => option.value === "alice"), {timeout: 5000});
      await page.select('[aria-label="执行租户"]', "beta");
      await page.select('[aria-label="执行租户"]', "acme");
      await page.waitForFunction(() => [...document.querySelector('[aria-label="执行用户"]').options].some(option => option.value === "alice"), {timeout: 8000});
      const afterRace = await page.evaluate(() => ({
        userOptions: [...document.querySelector('[aria-label="执行用户"]').options].map(option => option.value),
        tenantValue: document.querySelector('[aria-label="执行租户"]').value,
      }));
      assert.equal(afterRace.tenantValue, "acme");
      assert.deepEqual(afterRace.userOptions, ["", "alice"]);
      // 旧租户的用户分页失败也必须重新加载当前租户，且切换时立即清除旧选择。
      await page.select('[aria-label="执行用户"]', "alice");
      const oldPage = url => {
        const parsed = new URL(url);
        return parsed.pathname.endsWith("/acme/users") && parsed.searchParams.get("after") === "acme-p2";
      };
      const pageRequested = page.waitForRequest(request => oldPage(request.url()));
      const pageFailed = page.waitForResponse(response => oldPage(response.url()) && response.status() === 503);
      await clickText("加载更多用户");
      await pageRequested;
      await page.select('[aria-label="执行租户"]', "beta");
      const cleared = await page.evaluate(() => ({
        userOptions: [...document.querySelector('[aria-label="执行用户"]').options].map(option => option.value),
        applyDisabled: [...document.querySelectorAll("#dialog button")].find(button => button.textContent === "使用所选用户").disabled,
        paginationHidden: [...document.querySelectorAll("#dialog button")].find(button => button.textContent === "加载更多用户").hidden,
      }));
      await pageFailed;
      assert.deepEqual(cleared, {userOptions: [""], applyDisabled: true, paginationHidden: true});
      await page.waitForFunction(() => [...document.querySelector('[aria-label="执行用户"]').options].some(option => option.value === "bob"), {timeout: 8000});
      await page.waitForFunction(() => !document.querySelector("#dialog .identity-config").hasAttribute("aria-busy"));
      assert.deepEqual(await page.$eval('[aria-label="执行用户"]', node => [...node.options].map(option => option.value)), ["", "bob"]);
      assert.equal(await page.evaluate(() => [...document.querySelectorAll("#dialog button")].find(button => button.textContent === "使用所选用户").disabled), true);
      // 在途 selectTarget（loadBindings 拉取 /identities）期间取消：finish 已关闭
      // 弹窗，回调完成后不得再 configure 重开。
      await page.select('[aria-label="执行用户"]', "bob");
      await fetch(`http://127.0.0.1:${server.address().port}/_slow-identities`);
      await clickText("使用所选用户");
      await page.waitForFunction(() => document.querySelector("#dialog .identity-config").getAttribute("aria-busy") === "true");
      await clickText("取消");
      await page.waitForFunction(() => !document.querySelector("#dialog").open);
      await new Promise(resolve => setTimeout(resolve, 1500));
      assert.equal(await page.evaluate(() => document.querySelector("#dialog").open), false);
      await fetch(`http://127.0.0.1:${server.address().port}/_slow-identities`);
    }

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

    // 编辑存量计划：确认失效（404）的附件移除引用并清出本地缓存；暂时不可访问
    // （503）的附件保留引用；弹窗必须能打开，等"编辑计划"真正渲染后再断言。
    await page.locator('[data-action="edit-plan"][data-id="schedule_9"]').click();
    await page.waitForFunction(() => document.querySelector("#dialog").open && document.querySelector("#dialog-title").textContent === "编辑计划");
    await page.waitForSelector('#dialog [name="file_ids"]');
    assert.match(await page.$eval("#dialog form", node => node.textContent), /1 份引用资料已不可访问/);
    assert.match(await page.$eval("#dialog form", node => node.textContent), /1 份引用资料暂时无法访问/);
    assert.deepEqual(await page.$$eval('#dialog [name="file_ids"] option', nodes => nodes.map(node => node.value)), ["f_ok", "f_flaky"]);
    await page.click('#dialog button[type="submit"]');
    await page.waitForFunction(() => !document.querySelector("#dialog").open);
    const planUpdate = writes.find(item => item.route === "/schedules/schedule_9");
    assert.deepEqual(planUpdate.body.task_input.file_ids, ["f_ok", "f_flaky"]);

    // 编辑归属会话已删除的计划：弹窗打开、会话占位展示、仅名称可编辑；
    // 保存走后端纯名称修改路径（不带 rule/task_input，免会话校验）。
    await page.locator('[data-action="edit-plan"][data-id="schedule_8"]').click();
    await page.waitForFunction(() => document.querySelector("#dialog").open && document.querySelector("#dialog-title").textContent === "编辑计划");
    assert.equal(await page.$eval('#dialog [name="session_id"]', node => node.selectedOptions[0]?.textContent), "会话已不可访问");
    assert.match(await page.$eval("#dialog form", node => node.textContent), /仅可修改计划名称/);
    assert.equal(await page.$eval('#dialog [name="text"]', node => node.disabled), true);
    assert.equal(await page.$eval('#dialog [name="name"]', node => node.disabled), false);
    await page.waitForFunction(() => !document.querySelector('#dialog button[type="submit"]').disabled);
    await page.click('#dialog button[type="submit"]');
    await page.waitForFunction(() => !document.querySelector("#dialog").open);
    const orphanUpdate = writes.find(item => item.route === "/schedules/schedule_8");
    assert.deepEqual(Object.keys(orphanUpdate.body).sort(), ["action", "expected_revision", "name"]);

    // 新建计划内嵌套会话设置后按 Esc：应清理搜索防抖定时器并经 onClose 回到计划表单。
    await page.locator('[data-action="new-plan"]').click();
    await page.waitForFunction(() => document.querySelector("#dialog").open && document.querySelector("#dialog-title").textContent === "新建计划" && document.querySelector('#dialog [name="binding_id"]'));
    await page.select('#dialog [name="session_id"]', "new");
    await page.waitForFunction(() => [...document.querySelectorAll("#dialog button")].some(node => node.textContent === "配置专用身份与读取范围" && !node.disabled && node.offsetParent !== null));
    await clickText("配置专用身份与读取范围");
    await page.waitForSelector("#dialog[open] .identity-config");
    // 搜索框在"记忆来源"页签（默认显示"会话身份"）：先切页签再输入。
    await clickText("记忆来源");
    await page.waitForSelector('[aria-label="搜索记忆来源"]', {visible: true});
    // 等打开弹窗触发的初始 /memory-sources 落账并稳定，避免与后续计数混淆。
    let lastSources = -1;
    while (sources.length !== lastSources) { lastSources = sources.length; await new Promise(resolve => setTimeout(resolve, 200)); }
    await page.type('[aria-label="搜索记忆来源"]', "发布计划");
    await page.waitForFunction(() => document.querySelector('[aria-label="搜索记忆来源"]').value === "发布计划");
    // type=search 的首次 Esc 仅清空搜索词：先移出焦点再按 Esc 关闭弹窗，
    // 防抖仍在计时中，随关闭被清理。
    await page.$eval('[aria-label="搜索记忆来源"]', node => node.blur());
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => document.querySelector("#dialog").open && document.querySelector("#dialog-title").textContent === "新建计划" && document.querySelector('#dialog [name="binding_id"]'));
    // 防抖定时器已随关闭清理：不得再发出带该查询的 /memory-sources 请求。
    await new Promise(resolve => setTimeout(resolve, 600));
    assert.ok(!sources.includes("发布计划"));
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.querySelector("#dialog").open);

    if (role !== "MEMBER") {
      // 重入收尾回归：嵌套设置内"使用所选用户"会再次 configure（dialog 仅替换内
      // 容不触发 close），其后 Esc 只应执行一次 onClose——恢复表单只发一轮模板请求。
      await page.locator('[data-action="new-plan"]').click();
      await page.waitForFunction(() => document.querySelector("#dialog").open && document.querySelector("#dialog-title").textContent === "新建计划" && document.querySelector('#dialog [name="binding_id"]'));
      await page.select('#dialog [name="session_id"]', "new");
      await page.waitForFunction(() => [...document.querySelectorAll("#dialog button")].some(node => node.textContent === "配置专用身份与读取范围" && !node.disabled && node.offsetParent !== null));
      await clickText("配置专用身份与读取范围");
      await page.waitForSelector("#dialog[open] .identity-config");
      if (role === "ROOT") {
        await page.waitForFunction(() => [...document.querySelector('[aria-label="执行租户"]').options].some(option => option.value === "acme"));
        await page.select('[aria-label="执行租户"]', "acme");
      }
      await page.waitForFunction(() => [...document.querySelector('[aria-label="执行用户"]').options].some(option => option.value === "alice"));
      await page.select('[aria-label="执行用户"]', "alice");
      const sourcesAtReconfigure = sources.length;
      await clickText("使用所选用户");
      // 新面板挂载的确定性信号：重入的 configure 会再次触发初始 /memory-sources。
      while (sources.length <= sourcesAtReconfigure) await new Promise(resolve => setTimeout(resolve, 50));
      const templatesBefore = templates.length;
      await page.keyboard.press("Escape");
      await page.waitForFunction(() => document.querySelector("#dialog").open && document.querySelector("#dialog-title").textContent === "新建计划" && document.querySelector('#dialog [name="binding_id"]'));
      await new Promise(resolve => setTimeout(resolve, 400));
      assert.equal(templates.length, templatesBefore + 1);
      await page.keyboard.press("Escape");
      await page.waitForFunction(() => !document.querySelector("#dialog").open);
    }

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
