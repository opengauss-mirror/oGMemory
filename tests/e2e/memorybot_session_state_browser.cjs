// Run with node --test; provide puppeteer through NODE_PATH and Chrome through CHROME_PATH.
const assert = require("node:assert/strict");
const {test} = require("node:test");
const http = require("node:http");
const fs = require("node:fs/promises");
const path = require("node:path");
const puppeteer = require("puppeteer");

const firstSendScenarios = ["first-send-click", "first-send-enter", "first-send-blocked"];
for (const scenario of [...firstSendScenarios, "invalid-scope", "concurrent-reconnect", "stale-history", "template-error", "stale-pointer-tag", "sse-gap-replay", "selection-deferred-render", "preview-deferred-render", "connection-key-change", "legacy-session-key-change", "legacy-session-blocked", "reconnect-deleted", "reconnect-revoked", "reconnect-binding", "reconnect-files", "setup-provisioning", "setup-legacy-registration", "setup-legacy-registration-ledger-failure", "setup-legacy-registration-copy-failure", "setup-wrapped-registration", "setup-stale-copy", "setup-action-required"]) {
  test(`memoryBot session state ${scenario}`, {timeout: 30000}, async () => {
    const requests = [], errors = [];
    const reconnecting = ["concurrent-reconnect", "connection-key-change"].includes(scenario);
    let phase = reconnecting ? "broken" : "healthy", pending, pendingStarted;
    const started = new Promise(resolve => {pendingStarted = resolve;});
    const scope = {memory_scope: "authorized", memory_owners: ["user:alice", "agent:mb_alice"], resource_ids: [], knowledge_base_ids: []};
    const binding = {binding_id: "bi_alice", agent_id: "mb_alice", user_id: "alice", state: "ready", is_default: true, default_scope: scope};
    const setup = scenario.startsWith("setup-");
    const legacyRegistration = scenario.startsWith("setup-legacy-registration");
    const registrationWriteFailure = legacyRegistration && scenario.endsWith("-failure");
    const retryRegistrationWithoutReload = scenario === "setup-legacy-registration-ledger-failure";
    const pendingBinding = {...binding, binding_id: "bi_pending", agent_id: "mb_pending", display_name: "待配置身份", state: legacyRegistration || ["setup-provisioning", "setup-wrapped-registration", "setup-stale-copy"].includes(scenario) ? "provisioning" : "action_required"};
    const session = id => ({session_id: id, title: id === "old" ? "旧会话" : "有效会话", agent_id: id === "old" && scenario === "reconnect-binding" ? "mb_old" : "mb_alice",
      binding_id: id === "old" && ["template-error", "reconnect-binding"].includes(scenario) ? "bi_old" : binding.binding_id, revision: 1,
      scope: id === "old" && scenario === "invalid-scope" ? {...scope, resource_ids: ["ctx://acme/resources/retired"]} : scope,
      created_at: "2026-11-30T08:00:00Z"});
    const context = ready => ({actor: {role: "MEMBER", account_id: "acme", user_id: "alice"}, registered_user: true,
      execution_identity: {account_id: "acme", user_id: "alice"}, conversation_ready: ready,
      blocking_reasons: ready ? [] : [{code: "NOT_FOUND", message: "会话资料或身份已不可访问"}], memory: {}});
    const server = http.createServer(async (req, res) => {
      const url = new URL(req.url, "http://localhost");
      const json = (status, body) => {res.writeHead(status, {"Content-Type": "application/json"}); res.end(JSON.stringify(body));};
      try {
        if (url.pathname === "/favicon.ico") {res.writeHead(204); res.end(); return;}
        if (url.pathname.startsWith("/api/v1/bot/")) {
          let raw = ""; for await (const chunk of req) raw += chunk;
          const body = raw ? JSON.parse(raw) : undefined;
          const entry = {method: req.method, path: url.pathname, query: Object.fromEntries(url.searchParams), body, key: req.headers["idempotency-key"]}; requests.push(entry);
          res.on("finish", () => {entry.status = res.statusCode;});
          const route = url.pathname.replace("/api/v1/bot", "");
          if (phase === "expired" && ["/templates", "/files", "/sessions/old"].includes(route) &&
              (route === "/sessions/old" || url.searchParams.has("context_session_id") || url.searchParams.get("binding_id") === "bi_old")) {
            if (scenario !== "reconnect-binding" || route !== "/sessions/old") return json(scenario === "reconnect-revoked" ? 403 : 404, {error: {code: "NOT_FOUND", message: "历史会话或身份已失效"}});
          }
          if (route === "/context") {
            if (phase === "broken") return json(503, {error: {code: "DEPENDENCY_UNAVAILABLE", message: "连接暂时不可用"}});
            if (phase === "checking" && !req.headers.authorization?.includes("new-key") && !pending) {
              pending = () => json(503, {error: {code: "DEPENDENCY_UNAVAILABLE", message: "迟到的连接故障"}}); pendingStarted(); return;
            }
            return json(200, {data: context(true)});
          }
          if (setup && url.searchParams.get("binding_id") === pendingBinding.binding_id) return json(409, {error: {code: "IDENTITY_SETUP_REQUIRED", message: "请先完成专用Agent注册"}});
          if (route === "/identities" && req.method === "POST") return json(201, {data: binding});
          if (route === "/identities") return json(200, {data: {items: setup && !retryRegistrationWithoutReload ? [pendingBinding, binding] : [binding], default_binding_id: binding.binding_id}});
          if (route === "/identities/bi_alice" && req.method === "PATCH") return json(200, {data: binding});
          // 裸草稿无法确认归属时的兜底：续接服务端已在途的注册。
          if (route === "/identities/bi_pending" && req.method === "GET") return json(200, {data: binding});
          if (route === "/context-preview") {
            if (firstSendScenarios.includes(scenario) && body.input.text && !pending) {
              const ready = scenario !== "first-send-blocked";
              pending = () => json(200, {data: {ready, context: context(ready)}});
              pendingStarted();
              return;
            }
            const ready = body.binding_id !== pendingBinding.binding_id && (body.session_id !== "old" || !["invalid-scope", "template-error"].includes(scenario));
            return json(200, {data: {ready, issues: context(ready).blocking_reasons, context: context(ready)}});
          }
          if (route === "/sessions/old" && scenario === "stale-history") {
            pending = () => json(404, {error: {code: "NOT_FOUND", message: "旧会话已删除"}}); pendingStarted(); return;
          }
          if (route === "/templates" && scenario === "template-error" && url.searchParams.get("context_session_id") === "old") {
            return json(404, {error: {code: "NOT_FOUND", message: "历史身份无法加载模板"}});
          }
          if (route === "/templates" && scenario.startsWith("reconnect-") && !url.searchParams.has("context_session_id")) {
            return json(200, {data: {items: [], next_cursor: url.searchParams.has("cursor") ? null : "page2"}});
          }
          if (["/sessions/old", "/sessions/good"].includes(route)) {
            const id = route.split("/").at(-1);
            if (["sse-gap-replay", "selection-deferred-render"].includes(scenario)) {
              // 在途任务触发 watchTask 的 SSE 消费路径。
              return json(200, {data: {session: session(id), next_cursor: null, messages: [{task_id: "t_run", session_id: id, kind: "chat", seq: 2,
                state: "running", input: {text: "历史问题"}, memory_status: "unchanged", steps: []}]}});
            }
            return json(200, {data: {session: session(id), next_cursor: null, messages: [{task_id: `history_${id}`, session_id: id, kind: "chat", seq: 1,
              state: "succeeded", input: {text: "历史问题"}, result: {text: "历史答复保留", citations: [], file_ids: []}, memory_status: "unchanged", steps: []}]}});
          }
          if (route === "/tasks/t_run") return json(200, {data: phase === "selected" ? {task_id: "t_run", session_id: "old", kind: "chat", seq: 2,
            state: "succeeded", input: {text: "历史问题"}, memory_status: "unchanged", steps: [], event_floor_seq: 6, last_event_seq: 6,
            result: {text: "已接收部分正文选区期间到达的增量", citations: [], file_ids: []}} : {task_id: "t_run", session_id: "old", kind: "chat", seq: 2,
            state: "running", input: {text: "历史问题"}, memory_status: "unchanged", steps: [], event_floor_seq: 4, last_event_seq: 4}});
          // 预览弹窗用非聊天任务：openTask 对无会话/非 chat 任务走弹窗分支而非回到会话。
          if (route === "/tasks/t_prev") return json(200, {data: phase === "selected" ? {task_id: "t_prev", session_id: null, kind: "organize", seq: 1,
            state: "succeeded", input: {file_ids: ["f1"]}, memory_status: "unchanged", steps: [], event_floor_seq: 6, last_event_seq: 6,
            result: {text: "已接收部分正文选区期间到达的增量", citations: [], file_ids: []}} : {task_id: "t_prev", session_id: null, kind: "organize", seq: 1,
            state: "running", input: {file_ids: ["f1"]}, memory_status: "unchanged", steps: [], event_floor_seq: 2, last_event_seq: 2}});
          if (route === "/files" && scenario === "preview-deferred-render") return json(200, {data: {items: [{file_id: "f1", name: "发布记录.txt", state: "ready",
            purpose: "source", size_bytes: 2048, created_at: "2026-11-30T08:00:00Z", task_id: "t_prev", metadata: {}}], next_cursor: null}});
          if (route.startsWith("/tasks/") && route.endsWith("/events")) {
            const after = Number(url.searchParams.get("after") || 0);
            // gap 相位模拟服务端裁剪：after 低于事件下限时返回 410。
            if (phase === "gap" && after < 3) { res.writeHead(410); res.end(); return; }
            res.writeHead(200, {"Content-Type": "text/event-stream", "Cache-Control": "no-store"});
            if (phase === "gap") {
              // 重放不含 answer.reset：回归增量被 awaitingReset 永久丢弃的问题。
              if (after < 4) res.write('id: t_run:4\nevent: answer.delta\ndata: {"event_seq":4,"payload":{"attempt":1,"text":"恢复后的增量正文"}}\n\n');
              res.end(); return;
            }
            if (phase === "selected") {
              // 划词保护回归：选区存在期间到达的增量不得打断选择；随后的完成事件
              // 让 watchTask 退出轮询，断言窗口不再有后台全量渲染。
              if (after < 5) {
                res.write('id: t_run:5\nevent: answer.delta\ndata: {"event_seq":5,"payload":{"attempt":1,"text":"选区期间到达的增量"}}\n\n');
                res.write('id: t_run:6\nevent: task.completed\ndata: {"event_seq":6,"payload":{"state":"succeeded"}}\n\n');
              }
              res.end(); return;
            }
            res.write('id: t_run:1\nevent: answer.reset\ndata: {"event_seq":1,"payload":{"attempt":1}}\n\n');
            res.write('id: t_run:2\nevent: answer.delta\ndata: {"event_seq":2,"payload":{"attempt":1,"text":"已接收部分正文"}}\n\n');
            res.end(); return;
          }
          if (route === "/sessions" && req.method === "POST") return json(201, {data: {...body, session_id: "new", agent_id: "mb_alice", revision: 1}});
          if (route === "/sessions/new/tasks") return json(202, {data: {task_id: "task_new", session_id: "new", kind: "chat", seq: 1, input: body,
            state: "succeeded", result: {text: "新会话内容已整理", citations: [], file_ids: []}, memory_status: "unchanged", steps: []}});
          return json(200, {data: {items: route === "/sessions" ? [session("old"), session("good")] : [], next_cursor: null}});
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
        // 仅首个文档注入初始状态：刷新回归（setup-legacy-registration）依赖
        // 刷新前持久化的真实状态，重新播种会让绑定缓存回到未就绪的 bi_pending。
        if (sessionStorage.getItem("memorybot.seeded")) return;
        sessionStorage.setItem("memorybot.seeded", "1");
        sessionStorage.setItem("memorybot.apiKey", "viewer-key");
        // FNV-1a("viewer-key") = ab0aeedd，与 identity.js credentialTag() 的代次标记一致。
        if (kind.startsWith("setup-")) sessionStorage.setItem("memorybot.standalone.binding.acme/alice", JSON.stringify({tag: "ab0aeedd", value: "bi_pending"}));
        if (kind === "setup-provisioning") sessionStorage.setItem("memorybot.standalone.registration.acme/alice", JSON.stringify({tag: "ab0aeedd", value: {key: "registration-request", body: {mode: "default", display_name: "记忆助手"}}}));
        // 升级迁移回归：裸草稿无法确认归属（两把 Key 均可能在场）——复制到
        // 当前入口分区且保留旧键，任意入口的重放都携带原幂等键，服务端按
        // 请求标识去重，不会重复创建身份。
        if (kind.startsWith("setup-legacy-registration")) sessionStorage.setItem("memorybot.registration.acme/alice", JSON.stringify({key: "registration-request", body: {mode: "default", display_name: "记忆助手"}}));
        if (kind.endsWith("-failure")) {
          const failKey = kind.endsWith("-ledger-failure") ? "memorybot.standalone.migratedLegacy" : "memorybot.standalone.registration.acme/alice";
          const setItem = Storage.prototype.setItem;
          Storage.prototype.setItem = function (name, value) {
            if (this === sessionStorage && name === failKey && !window.allowMigrationWrites) {
              window.migrationWriteFailed = true;
              throw new DOMException("Simulated storage quota", "QuotaExceededError");
            }
            return setItem.call(this, name, value);
          };
        }
        // 过渡版本已使用 {tag, value} 包装：迁移需解包，二次包装会让 configure 读不到 body 抛错。
        if (kind === "setup-wrapped-registration") sessionStorage.setItem("memorybot.registration.acme/alice", JSON.stringify({tag: "ab0aeedd", value: {key: "registration-request", body: {mode: "default", display_name: "记忆助手"}}}));
        // 延迟分支回归：分区里的过期写回（标记失效）不得顶掉有效旧草稿——
        // 迁移需校验分区副本标记，失效则覆盖迁入。
        if (kind === "setup-stale-copy") {
          sessionStorage.setItem("memorybot.registration.acme/alice", JSON.stringify({tag: "ab0aeedd", value: {key: "registration-request", body: {mode: "default", display_name: "记忆助手"}}}));
          sessionStorage.setItem("memorybot.standalone.registration.acme/alice", JSON.stringify({tag: "deadbeef", value: {key: "stale-operation", body: {mode: "default", display_name: "过期写回"}}}));
        }
        if (["invalid-scope", "stale-history", "template-error"].includes(kind) || kind.startsWith("reconnect-")) sessionStorage.setItem("memorybot.standalone.session.acme/alice", JSON.stringify({tag: "ab0aeedd", value: "old"}));
        if (kind === "stale-pointer-tag") sessionStorage.setItem("memorybot.standalone.session.acme/alice", JSON.stringify({tag: "f3185a40", value: "old"}));
        if (kind === "legacy-session-key-change") sessionStorage.setItem("memorybot.session.acme/alice", "old");
      }, scenario);
      await page.goto(`http://127.0.0.1:${server.address().port}/bot`);
      const observe = () => page.evaluate(() => ({title: document.querySelector("#page-title").textContent,
        banner: document.querySelector("#status-banner").textContent, connection: document.querySelector("#connection-label").textContent,
        startDisabled: document.querySelector('[data-action="new-session"]').disabled, draft: document.querySelector("#message").value,
        pointer: (() => { const raw = sessionStorage.getItem("memorybot.standalone.session.acme/alice"); if (!raw) return null;
          try { const parsed = JSON.parse(raw); return typeof parsed === "object" && parsed ? (parsed.value ?? null) : parsed; } catch { return raw; } })(),
        history: document.querySelector("#conversation").textContent}));
      if (firstSendScenarios.includes(scenario)) {
        const draft = "请整理首条消息";
        const submissions = suffix => requests.filter(row => row.method === "POST" && row.path.endsWith(suffix));
        await page.waitForFunction(() => !document.querySelector('[data-action="new-session"]').disabled);
        if (scenario === "first-send-enter") {
          await page.focus("#message");
          await page.keyboard.sendCharacter(draft);
          await page.keyboard.press("Enter");
        } else {
          await page.evaluate(text => {
            const field = document.querySelector("#message");
            field.value = text;
            field.dispatchEvent(new InputEvent("input", {bubbles: true, inputType: "insertFromPaste"}));
            document.querySelector("#send-button").click();
          }, draft);
        }
        await started;
        assert.equal(submissions("/sessions").length, 0);
        if (scenario === "first-send-click") {
          await page.focus("#message");
          await page.keyboard.press("Enter");
        }
        pending();
        try {
          if (scenario === "first-send-blocked") {
            await page.waitForFunction(() => document.querySelector("#status-banner").textContent.includes("会话资料或身份已不可访问"), {timeout: 2000});
            assert.equal((await observe()).draft, draft);
            assert.equal(submissions("/sessions").length, 0);
            assert.equal(submissions("/tasks").length, 0);
          } else {
            await page.waitForFunction(() => document.querySelector("#conversation").textContent.includes("新会话内容已整理"), {timeout: 2000});
            assert.deepEqual(submissions("/sessions").map(row => row.status), [201]);
            assert.deepEqual(submissions("/tasks").map(row => [row.status, row.body.text]), [[202, draft]]);
          }
        } finally {
          console.log(JSON.stringify({scenario, requests, ...await observe()}));
        }
        assert.deepEqual(errors, []);
        return;
      }
      if (setup) {
        await page.waitForFunction(() => /工作空间已连接|MemoryBot 暂时不可用/.test(document.querySelector("#connection-label").textContent));
        if (registrationWriteFailure) {
          assert.deepEqual(await page.evaluate(() => ({
            failed: window.migrationWriteFailed,
            legacyKey: JSON.parse(sessionStorage.getItem("memorybot.registration.acme/alice"))?.key,
            copy: sessionStorage.getItem("memorybot.standalone.registration.acme/alice"),
            processed: JSON.parse(sessionStorage.getItem("memorybot.standalone.migratedLegacy") || "[]").includes("memorybot.registration.acme/alice"),
          })), {failed: true, legacyKey: "registration-request", copy: null, processed: false});
          if (!retryRegistrationWithoutReload) {
            await page.reload();
            await page.waitForFunction(() => document.querySelector("#connection-label").textContent === "工作空间已连接");
            assert.equal(await page.evaluate(() =>
              JSON.parse(sessionStorage.getItem("memorybot.standalone.registration.acme/alice"))?.value.key), "registration-request");
          }
        }
        const settingsEnabled = await page.$eval("#identity-configure", button => !button.disabled);
        console.log(JSON.stringify({scenario, phase: "setup", settingsEnabled, requests, ...await observe()}));
        assert.equal(settingsEnabled, true);
        await page.click("#identity-configure");
        await page.waitForSelector("#dialog[open]");
        if (retryRegistrationWithoutReload) {
          await page.click("#dialog .settings-create-agent summary");
          const create = page.locator("#dialog .settings-create-agent button");
          await create.click();
          await page.waitForFunction(() => document.querySelector("#dialog").textContent.includes("暂时无法恢复旧注册草稿"), {timeout: 5000});
          assert.equal(requests.some(row => row.method === "POST" && row.path.endsWith("/identities")), false);
          await page.evaluate(() => { window.allowMigrationWrites = true; });
          await create.click();
        } else if (scenario === "setup-provisioning" || legacyRegistration || scenario === "setup-wrapped-registration" || scenario === "setup-stale-copy") {
          await page.waitForFunction(() => [...document.querySelectorAll("#dialog button")].some(button => button.textContent === "继续注册" && !button.disabled));
          await page.evaluate(() => [...document.querySelectorAll("#dialog button")].find(button => button.textContent === "继续注册").click());
        } else await page.select('[aria-label="memoryBot 专用身份"]', binding.binding_id);
        await page.waitForFunction(() => document.querySelector('[aria-label="memoryBot 专用身份"]').value === "bi_alice" && [...document.querySelectorAll("#dialog button")].some(button => button.textContent === "保存并用于新会话" && !button.disabled));
        await page.evaluate(() => [...document.querySelectorAll("#dialog button")].find(button => button.textContent === "保存并用于新会话").click());
        await page.waitForSelector("#dialog[open]", {hidden: true});
        assert.equal((await observe()).startDisabled, false);
        if (legacyRegistration || scenario === "setup-wrapped-registration" || scenario === "setup-stale-copy") {
          const leftover = await page.evaluate(() => ({legacy: sessionStorage.getItem("memorybot.registration.acme/alice"),
            draft: sessionStorage.getItem("memorybot.standalone.registration.acme/alice")}));
          // 包装草稿归属可确认：迁移消费后不留残留。裸草稿为复制语义：旧键
          // 保留供其他入口认领，副本携带原幂等键完成同一服务端注册。
          if (scenario === "setup-wrapped-registration" || scenario === "setup-stale-copy") assert.equal(leftover.legacy, null);
          else assert.notEqual(leftover.legacy, null);
          assert.equal(leftover.draft, null);
          if (legacyRegistration) {
            // 服务端已落库但响应丢失的情形：重放必须携带原请求标识与原请求体。
            const posts = requests.filter(row => row.method === "POST" && row.path.endsWith("/identities"));
            assert.equal(posts.length, 1);
            assert.equal(posts[0].key, "registration-request");
            assert.deepEqual(posts[0].body, {mode: "default", display_name: "记忆助手"});
            // 注册完成清掉入口副本后刷新：迁移台账防止旧键回灌，不再复活「继续注册」。
            await page.reload();
            await page.waitForFunction(() => !document.querySelector('[data-action="new-session"]').disabled);
            const after = await page.evaluate(() => ({legacy: sessionStorage.getItem("memorybot.registration.acme/alice"),
              draft: sessionStorage.getItem("memorybot.standalone.registration.acme/alice"),
              ledger: sessionStorage.getItem("memorybot.standalone.migratedLegacy")}));
            assert.match(after.ledger || "", /registration\.acme/);
            assert.notEqual(after.legacy, null);
            assert.equal(after.draft, null);
            assert.equal(requests.filter(row => row.method === "POST" && row.path.endsWith("/identities")).length, 1);
          }
          if (scenario === "setup-stale-copy") {
            // 分区的过期写回不得顶掉有效旧草稿：重放仍是原幂等键与原请求体。
            const posts = requests.filter(row => row.method === "POST" && row.path.endsWith("/identities"));
            assert.equal(posts.length, 1);
            assert.equal(posts[0].key, "registration-request");
            assert.deepEqual(posts[0].body, {mode: "default", display_name: "记忆助手"});
          }
        }
      } else if (scenario === "legacy-session-key-change") {
        await page.waitForFunction(() => document.querySelector("#page-title").textContent === "旧会话" && !document.querySelector('[data-action="new-session"]').disabled);
        await page.click('[data-action="new-session"]');
        assert.equal((await observe()).pointer, null);
        const start = requests.length;
        await page.click('[data-action="connect"]');
        await page.waitForSelector("#dialog[open] form");
        await page.locator('#dialog input[name="api_key"]').fill("new-key");
        await page.click('#dialog form button[type="submit"]');
        await page.waitForFunction(() => sessionStorage.getItem("memorybot.apiKey") === "new-key" &&
          !document.querySelector('[data-action="new-session"]').disabled);
        assert.equal((await observe()).pointer, null);
        assert.equal(requests.slice(start).some(row => row.path === "/api/v1/bot/sessions/old"), false);
      } else if (scenario === "legacy-session-blocked") {
        await page.waitForFunction(() => !document.querySelector('[data-action="new-session"]').disabled);
        // 升级残留出现在首次迁移之后：换 Key 事件把裸会话指针记入黑名单，
        // 新凭据下的迁移不得再认领并自动打开旧会话（注册草稿不受黑名单影响）。
        await page.evaluate(() => sessionStorage.setItem("memorybot.session.acme/alice", "old"));
        await page.click('[data-action="connect"]'); await page.waitForSelector("#dialog[open] form");
        await page.locator('#dialog input[name="api_key"]').fill("new-key");
        await page.click('#dialog form button[type="submit"]');
        await page.waitForFunction(() => sessionStorage.getItem("memorybot.apiKey") === "new-key" && !document.querySelector('[data-action="new-session"]').disabled);
        const observed = await observe(); console.log(JSON.stringify({scenario, requests, ...observed}));
        assert.equal(observed.title, "新会话");
        assert.ok(!requests.some(row => row.path === "/api/v1/bot/sessions/old"));
        const blocked = await page.evaluate(() => JSON.parse(sessionStorage.getItem("memorybot.standalone.blockedLegacy") || "[]"));
        assert.ok(blocked.includes("memorybot.session.acme/alice"));
        assert.equal((await observe()).pointer, null);
      } else if (scenario.startsWith("reconnect-")) {
        await page.waitForFunction(() => document.querySelector("#page-title").textContent === "旧会话" && !document.querySelector('[data-action="new-session"]').disabled);
        if (scenario === "reconnect-files") await page.click('[data-page="files"]');
        phase = "expired";
        const start = requests.length;
        await page.click('[data-action="connect"]'); await page.waitForSelector("#dialog[open] form");
        await page.click('#dialog button[type="submit"]');
        await page.waitForFunction(() => !document.querySelector("#composer-reason").textContent.includes("正在恢复工作空间"));
        const observed = await observe(); console.log(JSON.stringify({scenario, phase: "reconnected", requests: requests.slice(start), ...observed}));
        assert.equal(observed.connection, "工作空间已连接"); assert.equal(observed.startDisabled, false);
        const initialization = requests.slice(start).filter(row => ["/templates", "/files"].some(route => row.path.endsWith(route)) && row.query.binding_id === "bi_alice");
        assert.ok(initialization.some(row => row.query.cursor === "page2"));
        for (const row of initialization) {assert.equal(row.query.context_session_id, undefined); if (row.path.endsWith("/templates")) assert.equal(row.query.agent_id, "mb_alice");}
        if (scenario === "reconnect-binding") {assert.equal(observed.pointer, "old"); assert.match(observed.history, /历史答复保留/);}
        else assert.equal(observed.pointer, null);
        await page.click('[data-action="new-session"]');
      } else if (scenario === "stale-history") {
        await started;
        await page.click('[data-action="open-session"][data-id="good"]');
        await page.waitForFunction(() => document.querySelector("#page-title").textContent === "有效会话");
        await page.type("#message", "保留这条草稿");
        const response = page.waitForResponse(reply => reply.url().includes("/sessions/old") && reply.status() === 404);
        pending(); await (await response).text();
        await new Promise(resolve => setTimeout(resolve, 100));
        const observed = await observe(); console.log(JSON.stringify({scenario, requests, ...observed}));
        assert.equal(observed.title, "有效会话"); assert.equal(observed.draft, "保留这条草稿"); assert.equal(observed.pointer, "good");
      } else if (scenario === "stale-pointer-tag") {
        // 宿主换 Key 清空分区缓存后旧 iframe 在途请求写回的指针：凭据代次不匹配，
        // 不得恢复旧会话，且失效记录应被就地清除、不残留旧代次内容。
        await page.waitForFunction(() => !document.querySelector('[data-action="new-session"]').disabled);
        const observed = await observe(); console.log(JSON.stringify({scenario, requests, ...observed}));
        assert.ok(!requests.some(row => row.path === "/api/v1/bot/sessions/old"));
        assert.equal(observed.title, "新会话");
        assert.equal(observed.pointer, null);
      } else if (scenario === "sse-gap-replay") {
        await page.waitForFunction(() => !document.querySelector('[data-action="new-session"]').disabled);
        await page.click('[data-action="open-session"][data-id="old"]');
        await page.waitForFunction(() => document.querySelector("#conversation").textContent.includes("已接收部分正文"));
        phase = "gap";
        // 410 后 answer.reset 已被裁剪：重放增量仍须显示（回归 awaitingReset 永久丢正文）。
        await page.waitForFunction(() => document.querySelector("#conversation").textContent.includes("恢复后的增量正文"), {timeout: 20000});
      } else if (scenario === "selection-deferred-render") {
        await page.waitForFunction(() => !document.querySelector('[data-action="new-session"]').disabled);
        await page.click('[data-action="open-session"][data-id="old"]');
        await page.waitForFunction(() => document.querySelector("#conversation").textContent.includes("已接收部分正文"));
        // 划词保护：选区内到达的增量不得打断选择（回归 selectionchange 无差别全量重渲染）。
        await page.evaluate(() => {
          const range = document.createRange();
          range.selectNodeContents(document.querySelector("#conversation .answer-text"));
          const selection = window.getSelection();
          selection.removeAllRanges(); selection.addRange(range);
        });
        phase = "selected";
        await page.waitForFunction(() => document.querySelector("#conversation .answer-text")?.dataset.deferredRender !== undefined);
        assert.ok(!(await page.evaluate(() => document.querySelector("#conversation").textContent.includes("选区期间到达的增量"))));
        // 取消选区后补渲一次（#page-title 每次全量渲染都会重设文本）；其后点击与打字不得再触发全局重渲染。
        await page.evaluate(() => {
          window.fullRenders = 0;
          new MutationObserver(() => { window.fullRenders += 1; }).observe(document.querySelector("#page-title"), {childList: true});
        });
        await page.evaluate(() => window.getSelection().removeAllRanges());
        await page.waitForFunction(() => document.querySelector("#conversation").textContent.includes("选区期间到达的增量"));
        await page.click("#message");
        await page.type("#message", "光标移动");
        await new Promise(resolve => setTimeout(resolve, 400));
        assert.equal(await page.evaluate(() => window.fullRenders), 1);
      } else if (scenario === "preview-deferred-render") {
        await page.waitForFunction(() => !document.querySelector('[data-action="new-session"]').disabled);
        await page.click('[data-page="files"]');
        // 资料列表重绘会替换按钮节点：locator 点击自带重试，避免命中已脱离 DOM 的节点。
        await page.locator('[data-action="open-task"]').click();
        await page.waitForFunction(() => document.querySelector("#dialog .answer-text")?.textContent.includes("已接收部分正文"));
        // 预览正文划词：任务完成写入延迟标记后关闭弹窗（Esc 原生关闭），
        // 残留标记不得让回到输入框后的每次按键都触发全局重渲染。
        await page.evaluate(() => {
          const range = document.createRange();
          range.selectNodeContents(document.querySelector("#dialog .answer-text"));
          const selection = window.getSelection();
          selection.removeAllRanges(); selection.addRange(range);
        });
        phase = "selected";
        await page.waitForFunction(() => document.querySelector("#dialog .answer-text")?.dataset.deferredRender !== undefined);
        assert.ok(!(await page.evaluate(() => document.querySelector("#dialog").textContent.includes("选区期间到达的增量"))));
        await page.keyboard.press("Escape");
        // close 事件异步于 open=false：弹窗关闭与标记清除两个条件都满足后才继续。
        await page.waitForFunction(() => !document.querySelector("#dialog").open && !document.querySelector("[data-deferred-render]"));
        await page.click('[data-page="chat"]');
        await page.waitForFunction(() => !document.querySelector('[data-action="new-session"]').disabled);
        await page.evaluate(() => {
          window.fullRenders = 0;
          new MutationObserver(() => { window.fullRenders += 1; }).observe(document.querySelector("#page-title"), {childList: true});
        });
        await page.click("#message");
        await page.type("#message", "回到输入框");
        await new Promise(resolve => setTimeout(resolve, 400));
        assert.equal(await page.evaluate(() => window.fullRenders), 0);
      } else if (reconnecting) {
        await page.waitForSelector('[data-action="reconnect"]'); phase = "checking";
        await page.click('[data-action="reconnect"]'); await started;
        if (scenario === "connection-key-change") {
          await page.click('[data-action="connect"]'); await page.waitForSelector("#dialog[open] form");
          await page.$eval('[name="api_key"]', node => {node.value = "new-key";}); await page.click('#dialog button[type="submit"]');
          await page.waitForFunction(() => document.querySelector("#connection-label").textContent === "工作空间已连接");
        } else await page.click('[data-action="reconnect"]');
        await new Promise(resolve => setTimeout(resolve, 200));
        if (scenario === "concurrent-reconnect" && requests.filter(row => row.path === "/api/v1/bot/context").length > 2) {
          await page.waitForFunction(() => document.querySelector("#connection-label").textContent === "工作空间已连接");
        }
        const beforeLate = await observe();
        const response = page.waitForResponse(reply => reply.url().endsWith("/context") && reply.status() === 503);
        pending(); await (await response).text();
        await new Promise(resolve => setTimeout(resolve, 100));
        const observed = await observe(); console.log(JSON.stringify({scenario, phase: "late-response", requests, beforeLate, ...observed}));
        if (scenario === "concurrent-reconnect") {
          assert.equal(requests.filter(row => row.path === "/api/v1/bot/context").length, 2);
          phase = "healthy"; await page.click('[data-action="reconnect"]');
        }
        await page.waitForFunction(() => !document.querySelector('[data-action="new-session"]').disabled);
      } else {
        await page.waitForFunction(() => document.querySelector("#composer-reason").textContent.includes("会话资料或身份") || !document.querySelector("#status-banner").hidden);
        const observed = await observe(); console.log(JSON.stringify({scenario, requests, ...observed}));
        if (scenario === "template-error") {
          assert.equal(observed.title, "旧会话"); assert.equal(observed.pointer, "old"); assert.match(observed.history, /历史答复保留/);
        }
        assert.equal(observed.startDisabled, false);
        await page.click('[data-action="new-session"]');
      }
      if (scenario !== "stale-history" && scenario !== "sse-gap-replay" && scenario !== "selection-deferred-render" && scenario !== "preview-deferred-render") {
        await page.type("#message", "新会话整理进度");
        await page.waitForFunction(() => !document.querySelector("#send-button").disabled);
        await page.click("#send-button");
        await page.waitForFunction(() => document.querySelector("#conversation").textContent.includes("新会话内容已整理"));
      }
      assert.deepEqual(errors, []);
      console.log(JSON.stringify({scenario, phase: "completed", requests, ...await observe()}));
    } finally {await browser.close(); server.closeAllConnections(); await new Promise(resolve => server.close(resolve));}
  });
}
