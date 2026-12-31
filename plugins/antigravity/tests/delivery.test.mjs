import test from "node:test";
import assert from "node:assert/strict";
import { join } from "node:path";
import { tmpdir } from "node:os";
import fs from "node:fs/promises";
import { setTimeout as sleep } from "node:timers/promises";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { createServer } from "node:http";
import { once } from "node:events";
import { sendTrace, state } from "../scripts/delivery.mjs";

async function temp(t) {
  const dir = await fs.mkdtemp(join(tmpdir(), "agy test "));
  t.after(() => fs.rm(dir, { recursive: true, force: true, maxRetries: 5 }));
  return dir;
}

test("only a positive Trace receipt succeeds, failures log once without payloads", async t => {
  const log = t.mock.method(console, "error", () => {});
  for (const [status, ok] of [[200, true], [503, true], [200, "true"], [200, undefined]]) {
    await sendTrace(async () => ({ status, data: { ok } }), {});
  }
  await sendTrace(async () => { throw Error("private"); }, { prompt: "private" });
  assert.equal(log.mock.callCount(), 4);
  for (const call of log.mock.calls) assert.deepEqual(call.arguments, ["Trace delivery failed"]);
});

test("a slow failed SessionStart never holds the parent open or replays on the next hook", async t => {
  const root = await temp(t), events = [];
  let replied = false;
  const server = createServer(async (req, res) => {
    assert.equal(req.url, "/api/v1/trace/events");
    let raw = "";
    req.setEncoding("utf8");
    for await (const chunk of req) raw += chunk;
    events.push(JSON.parse(raw));
    if (events.length === 1) await sleep(800);
    replied = true;
    res.writeHead(503).end("private");
  }).listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());
  const config = { url: "http://127.0.0.1:" + server.address().port,
    account_id: "tenant", user_id: "u", agent_id: "agent" };
  const path = join(root, "config.json"), dir = state(config, root);
  await fs.writeFile(path, JSON.stringify(config));
  async function run(conversationId, auto = "1") {
    const proc = promisify(execFile)(process.execPath, ["scripts/ogmemory_antigravity_hook.mjs"], {
      cwd: new URL("../", import.meta.url), timeout: 5000,
      env: { SystemRoot: process.env.SystemRoot, PLUGIN_DATA: root,
        OG_MEMORY_ANTIGRAVITY_CONFIG: path, OGMEM_AUTO_TRACE: auto },
    });
    proc.child.stdin.end(JSON.stringify({ hookEventName: "SessionStart", conversationId }));
    assert.deepEqual(JSON.parse((await proc).stdout), {});
  }
  await run("first");
  assert.equal(replied, false);
  const logs = () => fs.readFile(join(dir, "delivery.log"), "utf8");
  for (let i = 0; i < 80 && !(await logs()).length; i++) await sleep(50);
  await run("disabled", "0");
  await run("second");
  for (let i = 0; i < 80 && (await logs()).trim().split("\n").length < 2; i++) await sleep(50);
  assert.deepEqual(events.map(e => e.session_id), ["first", "second"]);
  assert.ok(events.every(e => e.event.event_type === "session_start" && e.request_id));
  assert.deepEqual(await fs.readdir(dir), ["delivery.log"]);
  assert.equal((await logs()).trim().split(/\r?\n/).join(","), "Trace delivery failed,Trace delivery failed");
});

test("linked entries run the hook and importing it stays silent", async t => {
  const dir = await temp(t), run = promisify(execFile);
  const scripts = join(import.meta.dirname, "../scripts"), linked = join(dir, "linked");
  const name = "ogmemory_antigravity_hook.mjs";
  await fs.symlink(scripts, linked, "junction");
  const paths = [join(linked, name)];
  if (process.platform !== "win32") {
    paths.push(join(dir, name));
    await fs.symlink(join(scripts, name), paths[1]);
  }
  for (const path of paths) for (const flags of [[], ["--preserve-symlinks-main"]]) {
    if (flags.length && path === paths[1]) continue; // Node resolves imports relative to the link.
    const child = run(process.execPath, [...flags, path], { timeout: 5000 });
    child.child.stdin.end("{}");
    assert.deepEqual(JSON.parse((await child).stdout), {});
  }
  const url = new URL("../scripts/" + name, import.meta.url);
  const imported = await run(process.execPath, ["-e", "import('" + url.href + "')", "missing"]);
  assert.equal(imported.stdout, "");
});
