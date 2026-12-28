// Run with node --test; provide puppeteer through NODE_PATH and Chrome through CHROME_PATH.
const assert = require("node:assert/strict");
const {test} = require("node:test");
const http = require("node:http");
const fs = require("node:fs/promises");
const path = require("node:path");
const puppeteer = require("puppeteer");

for (const scenario of ["missing-session", "timeout", "refresh-error"]) {
  test(`memoryBot recovers from ${scenario}`, {timeout: 90000}, async () => {
    const requests = [], errors = [], sessions = [];
    let healthy = scenario === "missing-session", contextAborted;
    const aborted = new Promise(resolve => {contextAborted = resolve;});
    const scope = {memory_scope: "authorized", memory_owners: ["user:alice", "agent:mb_alice"], resource_ids: [], knowledge_base_ids: []};
    const binding = {binding_id: "bi_alice", agent_id: "mb_alice", user_id: "alice", state: "ready", is_default: true, default_scope: scope};
    const context = {actor: {role: "MEMBER", account_id: "acme", user_id: "alice"}, registered_user: true,
      execution_identity: {account_id: "acme", user_id: "alice"}, conversation_ready: true, blocking_reasons: [], memory: {}};
    const server = http.createServer(async (req, res) => {
      const url = new URL(req.url, "http://localhost");
      const json = (status, body) => {res.writeHead(status, {"Content-Type": "application/json"}); res.end(JSON.stringify(body));};
      try {
        if (url.pathname === "/favicon.ico") {res.writeHead(204); res.end(); return;}
        if (url.pathname === "/viewer") {
          res.writeHead(200, {"Content-Type": "text/html"});
          res.end('<button id="refresh">刷新</button><iframe title="memoryBot" src="/bot?embedded=1" style="width:100%;height:90vh;border:0"></iframe><script>document.querySelector("button").onclick=()=>document.querySelector("iframe").contentWindow.postMessage({type:"memorybot:refresh"},location.origin)</script>'); return;
        }
        if (url.pathname.startsWith("/api/v1/bot/")) {
          let raw = ""; for await (const chunk of req) raw += chunk;
          const body = raw ? JSON.parse(raw) : undefined;
          const entry = {method: req.method, path: url.pathname, body}; requests.push(entry);
          const started = Date.now();
          res.on("finish", () => {entry.status = res.statusCode;});
          if (!healthy) {
            if (scenario === "timeout" && url.pathname.endsWith("/context")) {
              res.on("close", () => {entry.status = "client-aborted"; entry.elapsed_ms = Date.now() - started; contextAborted();}); return;
            }
            return json(503, {error: {code: "DEPENDENCY_UNAVAILABLE", message: "服务暂时不可用", details: {retry_after_seconds: 5}}});
          }
          const route = url.pathname.replace("/api/v1/bot", "");
          if (route === "/context") return json(200, {data: context});
          if (route === "/identities") return json(200, {data: {items: [binding], default_binding_id: binding.binding_id}});
          if (route === "/context-preview") return json(200, {data: {ready: true, issues: [], context}});
          if (route === "/sessions/missing-session") return json(404, {error: {code: "NOT_FOUND", message: "对象不存在或不可访问"}});
          if (route === "/sessions" && req.method === "POST") {
            const session = {...body, session_id: "new-session", agent_id: "mb_alice", revision: 1}; sessions.push(session);
            return json(201, {data: session});
          }
          if (route === "/sessions/new-session/tasks") return json(202, {data: {task_id: "task_1", session_id: "new-session", kind: "chat", seq: 1, input: body,
            state: "succeeded", result: {text: "已整理发布记录", citations: [], file_ids: []}, memory_status: "unchanged", steps: []}});
          return json(200, {data: {items: route === "/sessions" ? sessions : [], next_cursor: null}});
        }
        const name = url.pathname === "/bot" ? "memorybot/static/index.html" : url.pathname === "/memory-viewer/theme.css" ? "server/memory_viewer_static/theme.css" : `memorybot/static/${path.basename(url.pathname)}`;
        const content = await fs.readFile(path.join(__dirname, "../..", name));
        res.writeHead(200, {"Content-Type": name.endsWith(".js") ? "application/javascript" : name.endsWith(".css") ? "text/css" : "text/html"}); res.end(content);
      } catch (error) {errors.push(error.message); json(500, {error: {message: error.message}});}
    });
    await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
    const browser = await puppeteer.launch({headless: true, executablePath: process.env.CHROME_PATH, args: ["--no-sandbox", "--disable-dev-shm-usage"]});
    try {
      const page = await browser.newPage(); page.on("pageerror", error => errors.push(error.message));
      await page.setViewport({width: 1280, height: 900});
      await page.evaluateOnNewDocument(kind => {
        sessionStorage.setItem("memorybot.apiKey", "viewer-key"); sessionStorage.setItem("ogmemory-viewer-api-key", "viewer-key");
        if (kind === "missing-session") sessionStorage.setItem("memorybot.standalone.session.acme/alice", JSON.stringify({tag: "ab0aeedd", value: "missing-session"}));
      }, scenario);
      await page.goto(`http://127.0.0.1:${server.address().port}/${scenario === "timeout" ? "viewer" : "bot"}`);
      const frame = scenario === "timeout" ? await (await page.$("iframe")).contentFrame() : page.mainFrame();
      if (scenario === "timeout") {
        await aborted;
        await frame.waitForFunction(() => document.querySelector("#welcome h2").textContent !== "正在连接 MemoryBot");
      }
      else await frame.waitForFunction(() => !document.querySelector("#status-banner").hidden);
      if (scenario === "refresh-error") {
        await frame.click('[data-action="refresh-sessions"]');
        await frame.waitForFunction(() => document.querySelector("#status-banner").textContent.includes("服务暂时不可用"));
        await new Promise(resolve => setTimeout(resolve, 100));
      }
      const observed = await frame.evaluate(() => ({banner: document.querySelector("#status-banner").textContent,
        title: document.querySelector("#welcome h2").textContent, connection: document.querySelector("#connection-label").textContent,
        startDisabled: document.querySelector('[data-action="new-session"]').disabled,
        reconnect: Boolean(document.querySelector('[data-action="reconnect"]'))}));
      console.log(JSON.stringify({scenario, phase: "observed", requests, ...observed}));
      if (scenario === "missing-session") {
        await frame.waitForFunction(() => !document.querySelector('[data-action="new-session"]').disabled, {timeout: 2500});
        assert.equal(observed.connection, "工作空间已连接");
      } else {
        assert.equal(observed.title, "MemoryBot 暂时不可用");
        assert.equal(observed.reconnect, true);
        healthy = true;
        if (scenario === "timeout") await page.click("#refresh");
        else await frame.click('[data-action="reconnect"]');
        await frame.waitForFunction(() => !document.querySelector('[data-action="new-session"]').disabled);
      }
      await frame.type("#message", "整理发布记录");
      await frame.waitForFunction(() => !document.querySelector("#send-button").disabled);
      await frame.click("#send-button");
      await frame.waitForFunction(() => document.querySelector("#conversation").textContent.includes("已整理发布记录"));
      assert.equal(sessions.length, 1);
      assert.equal(sessions[0].binding_id, binding.binding_id);
      assert.deepEqual(errors, []);
      console.log(JSON.stringify({scenario, phase: "recovered", requests}));
    } finally {await browser.close(); server.closeAllConnections(); await new Promise(resolve => server.close(resolve));}
  });
}
