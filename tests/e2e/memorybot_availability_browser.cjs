// Run with node --test; provide puppeteer through NODE_PATH and Chrome through CHROME_PATH.
const assert = require("node:assert/strict");
const {test} = require("node:test");
const http = require("node:http");
const fs = require("node:fs/promises");
const path = require("node:path");
const puppeteer = require("puppeteer");

const failures = {
  disabled: {status: 503, error: {code: "DEPENDENCY_UNAVAILABLE", message: "请配置机器人开启", details: {reason: "BOT_DISABLED"}}, title: "MemoryBot 未启用", message: "当前部署未启用 MemoryBot，请联系管理员开启"},
  unauthorized: {status: 401, error: {code: "UNAUTHENTICATED", message: "用户凭据无效"}, title: "API Key 无效", message: "API Key 无效或已失效，请更新连接设置。"},
  unavailable: {status: 503, error: {code: "DEPENDENCY_UNAVAILABLE", message: "服务暂时不可用", details: {retry_after_seconds: 5}}, title: "MemoryBot 暂时不可用", message: "memoryBot 服务暂时不可用，请稍后重试。"},
};

for (const embedded of [false, true]) for (const [kind, failure] of Object.entries(failures)) {
  test(`memoryBot ${embedded ? "embedded" : "standalone"} ${kind} state and recovery`, {timeout: 30000}, async () => {
    let healthy = false;
    const errors = [];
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
          res.end('<iframe title="memoryBot" src="/bot?embedded=1" style="width:100%;height:95vh;border:0"></iframe>'); return;
        }
        if (url.pathname.startsWith("/api/v1/bot/")) {
          if (!healthy) return json(failure.status, {error: failure.error});
          const route = url.pathname.replace("/api/v1/bot", "");
          const data = route === "/context" ? context : route === "/identities" ? {items: [binding], default_binding_id: binding.binding_id}
            : route === "/context-preview" ? {ready: true, issues: [], context} : {items: [], next_cursor: null};
          return json(200, {data});
        }
        const name = url.pathname === "/bot" ? "memorybot/static/index.html" : url.pathname === "/memory-viewer/theme.css" ? "server/memory_viewer_static/theme.css" : `memorybot/static/${path.basename(url.pathname)}`;
        const content = await fs.readFile(path.join(__dirname, "../..", name));
        res.writeHead(200, {"Content-Type": name.endsWith(".js") ? "application/javascript" : name.endsWith(".css") ? "text/css" : "text/html"}); res.end(content);
      } catch (error) {errors.push(error.message); json(500, {error: {message: error.message}});}
    });
    await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
    const browser = await puppeteer.launch({headless: true, executablePath: process.env.CHROME_PATH || "C:/Program Files/Google/Chrome/Application/chrome.exe", args: ["--no-sandbox"]});
    try {
      const page = await browser.newPage();
      page.on("pageerror", error => errors.push(error.message));
      await page.setViewport({width: embedded ? 390 : 1280, height: 900});
      await page.evaluateOnNewDocument(() => {
        sessionStorage.setItem("memorybot.apiKey", "viewer-key");
        sessionStorage.setItem("ogmemory-viewer-api-key", "viewer-key");
      });
      await page.goto(`http://127.0.0.1:${server.address().port}/${embedded ? "viewer" : "bot"}`);
      let frame = embedded ? page.frames().find(frame => frame.url().includes("/bot?")) : page.mainFrame();
      await frame.waitForFunction(() => !document.querySelector("#status-banner").hidden);
      await frame.evaluate(() => {if (document.querySelector("#dialog").open) document.querySelector("#dialog").close();});
      const observed = await frame.evaluate(() => ({title: document.querySelector("#welcome h2").textContent, message: document.querySelector("#welcome p").textContent,
        banner: document.querySelector("#status-banner").textContent,
        startDisabled: document.querySelector('[data-action="new-session"]').disabled,
        sendDisabled: document.querySelector("#send-button").disabled}));
      console.log(JSON.stringify({kind, embedded, ...observed}));
      assert.equal(observed.title, failure.title);
      assert.equal(observed.message, failure.message);
      assert.equal(observed.startDisabled, true);
      assert.equal(observed.sendDisabled, true);
      assert.match(observed.banner, new RegExp(failure.message.replace(/[。]/g, ".")));
      healthy = true;
      if (kind === "unauthorized") {
        if (embedded) {await page.reload(); frame = page.frames().find(frame => frame.url().includes("/bot?"));}
        else {await frame.click('[data-action="connect"]'); await frame.waitForSelector("#dialog[open] form"); await frame.click('#dialog button[type="submit"]');}
      } else await frame.click('[data-action="reconnect"]');
      await frame.waitForFunction(() => !document.querySelector('[data-action="new-session"]').disabled);
      await frame.type("#message", "整理发布记录");
      await frame.waitForFunction(() => !document.querySelector("#send-button").disabled);
      assert.equal(await frame.$eval("#connection-label", node => node.textContent), "工作空间已连接");
      assert.deepEqual(errors, []);
    } finally {await browser.close(); await new Promise(resolve => server.close(resolve));}
  });
}
