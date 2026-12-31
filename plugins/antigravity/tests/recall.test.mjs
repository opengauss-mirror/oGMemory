import { reference } from "../scripts/reference.mjs";
import { fileURLToPath } from "node:url";
import test from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { createServer } from "node:http";
import { once } from "node:events";
import { mkdtempSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

test("only first invocation injects bounded reference data", async t => {
  const dir = mkdtempSync(join(tmpdir(), "记忆 test "));
  t.after(() => rmSync(dir, { recursive: true }));
  const config = join(dir, "私有.json");
  writeFileSync(config, '\ufeff{"auto_trace":false,"auto_capture":false}');
  const calls = [];
  let failure;
  const server = createServer(async (req, res) => {
    let data = "";
    for await (const part of req) data += part;
    calls.push([req.url, req.headers["x-api-key"], JSON.parse(data)]);
    if (failure === "timeout") return;
    if (failure) res.writeHead(500);
    res.end(JSON.stringify({ identityContext: "画像".repeat(1500),
      retrievedEvidence: "你好🙂 project-2026123112345678-build suffix" }));
  }).listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());
  function run(patch, env = {}, ...args) {
    return new Promise((resolve, reject) => {
      const proc = execFile(process.execPath, ["scripts/ogmemory_antigravity_hook.mjs", ...args], {
        cwd: new URL("../", import.meta.url), env: { SystemRoot: process.env.SystemRoot,
          OG_MEMORY_ANTIGRAVITY_CONFIG: config, OG_AUTH_API_KEY: "sample",
          OG_MEMORY_URL: "http://127.0.0.1:" + server.address().port, ...env },
      }, (err, out) => err ? reject(err) : resolve(JSON.parse(out)));
      proc.stdin.end("\ufeff" + JSON.stringify({ hookEventName: "PreInvocation",
        conversationId: "session", lastUserInput: "你好🙂", ...patch }));
    });
  }
  const result = await run({});
  const message = result.injectSteps[0].userMessage;
  assert.deepEqual(result, { injectSteps: [{ userMessage: message }] });
  assert.ok(message.startsWith("[oGMemory reference data]\n") && message.length <= 2400);
  assert.match(message, /你好🙂/);
  assert.ok(message.endsWith("[End oGMemory reference data]"));
  assert.match(message, /project-2026123112345678-build/);
  assert.match(message, /suffix/);
  assert.deepEqual(calls, [["/api/v1/compose", "sample", { accountId: "acct-demo",
    userId: "u-antigravity", agentId: "antigravity", sessionId: "session", prompt: "你好🙂" }]]);
  for (const patch of [{ invocationNum: 1 }, { conversationId: " " }, { lastUserInput: "" }])
    assert.deepEqual(await run(patch), {});
  assert.deepEqual(await run({}, { OGMEM_AUTO_RECALL: "false" }), {});
  assert.equal(calls.length, 1);
  const long = "x".repeat(12000) + "末尾问题🙂";
  await run({ lastUserInput: long });
  assert.equal(calls.pop()[2].prompt, long);
  const transcriptPath = join(dir, "transcript.jsonl");
  const previous = { type: "USER_INPUT", source: "SYSTEM_SDK",
    content: "<USER_REQUEST>\n" + message + "\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime" };
  writeFileSync(join(dir, "transcript_full.jsonl"), JSON.stringify(previous));
  assert.deepEqual(await run({ transcriptPath }), {});
  writeFileSync(join(dir, "transcript_full.jsonl"), JSON.stringify({ ...previous, source: "USER_EXPLICIT" }));
  assert.deepEqual(await run({ transcriptPath }), result);
  writeFileSync(join(dir, "transcript_full.jsonl"), [previous,
    { ...previous, content: previous.content.replace("你好", "不同") }].map(row => JSON.stringify(row)).join("\n"));
  assert.deepEqual(await run({ transcriptPath }), result);
  assert.deepEqual(await run({}, {}, "--query", "你好🙂"), result);
  await run({}, {}, "--query", "你好🙂");
  await run({}, {}, "--query", "你好🙂", "--session", "manual");
  const [first, second, explicit] = calls.slice(-3).map(([, , body]) => body.sessionId);
  assert.ok(first && second && first !== second);
  assert.equal(explicit, "manual");
  failure = "error";
  assert.deepEqual(await run({ invocationNum: 0 }), {});
  assert.equal(calls.length, 8);
  failure = "timeout";
  const started = Date.now();
  assert.deepEqual(await run({}), {});
  assert.ok(Date.now() - started < 4500);
  assert.equal(calls.length, 9);
  assert.deepEqual(await run({}, { OG_MEMORY_URL: "http://127.0.0.1:1" }), {});
  writeFileSync(config, "{");
  assert.deepEqual(await run({ hookEventName: "SessionStart" }), {});
  assert.deepEqual(await run({ hookEventName: "PreInvocation" }), {});
});

test("accept only loopback HTTP or private HTTPS base URLs", async () => {
  const { loadConfig } = await import("../scripts/ogmemory_antigravity_hook.mjs");
  const config = fileURLToPath(new URL("../plugin.json", import.meta.url));
  assert.throws(() => loadConfig({ OG_MEMORY_ANTIGRAVITY_CONFIG: config, OG_MEMORY_USER_ID: "示例" }), /ASCII/);
  const read = url => loadConfig({ OG_MEMORY_ANTIGRAVITY_CONFIG: config, OG_MEMORY_URL: url });
  for (const url of ["https://example.org/team", "http://[::1]", "http://127.0.0.1", "http://localhost"])
    assert.equal(read(url).url, url);
  for (const url of ["http://example.org", "https://key@host", "https://host?q", "https://host/#x",
    "https://host/api/v1/", "http://127.1", "http://localhost:0", "https://host/a b"])
    assert.throws(() => read(url), undefined, url);
});

test("remote bridge may opt into a longer bounded recall without changing the default", async () => {
  const { loadConfig } = await import("../scripts/ogmemory_antigravity_hook.mjs");
  const path = fileURLToPath(new URL("../plugin.json", import.meta.url));
  const timeout = value => loadConfig({ OG_MEMORY_ANTIGRAVITY_CONFIG: path,
    OGMEM_ANTIGRAVITY_RECALL_TIMEOUT_MS: value }).recall_timeout_ms;
  assert.equal(timeout(), 3000);
  assert.equal(timeout("5000"), 5000);
  for (const invalid of ["60000", "0", "junk", "1.5"]) assert.equal(timeout(invalid), 3000);
});

test("stop reading Compose fields when the reference budget is spent", () => {
  const message = reference({ retrievedEvidence: "x".repeat(3000), get taskContext() { assert.fail(); } });
  assert.equal(message.length, 2400);
  assert.equal(reference({ taskContext: " ", sessionContext: 123 }), undefined);
});
