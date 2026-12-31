import { randomUUID } from "node:crypto";
import { injected, reference } from "./reference.mjs";
import { hash, sendTrace, start, state } from "./delivery.mjs";
import { readFileSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { open } from "node:fs/promises";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { text } from "node:stream/consumers";

const script = fileURLToPath(import.meta.url);
const parse = data => JSON.parse(data.replace(/^\uFEFF/, ""));

export function loadConfig(env = process.env) {
  const path = env.OG_MEMORY_ANTIGRAVITY_CONFIG;
  let cfg = {};
  try {
    cfg = parse(readFileSync(path || join(homedir(), ".ogmemory", "antigravity-plugin.json"), "utf8"));
  } catch (e) {
    if (path || e.code !== "ENOENT") throw e;
  }
  if (!cfg || typeof cfg !== "object" || Array.isArray(cfg)) throw Error("invalid config");
  const url = (env.OG_MEMORY_URL ?? cfg.url ?? "http://127.0.0.1:8090").replace(/\/+$/, "");
  const u = new URL(url);
  const authority = /^https?:\/\/([^/]+)/i.exec(url)?.[1];
  if (!authority || authority.includes("@") || /[?#\s\\\x00-\x1f\x7f]/.test(url) ||
      u.port === "0" || u.pathname.endsWith("/api/v1"))
    throw Error("invalid server URL");
  if (u.protocol === "http:" && !/^(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?$/i.test(authority))
    throw Error("non-loopback HTTP");
  const config = { api_key: env.OG_AUTH_API_KEY ?? cfg.api_key ?? "",
    account_id: env.OG_MEMORY_ACCOUNT_ID ?? cfg.account_id ?? "acct-demo",
    user_id: env.OG_MEMORY_USER_ID ?? cfg.user_id ?? "u-antigravity",
    agent_id: env.OG_MEMORY_AGENT_ID ?? cfg.agent_id ?? "antigravity" };
  for (const [key, value] of Object.entries(config)) {
    if (key === "api_key" && value === "") continue;
    if (typeof value !== "string" || !/^[!-~](?:[ -~]*[!-~])?$/.test(value)) throw Error("Invalid ASCII header");
  }
  config.url = url;
  for (const key of ["auto_recall", "auto_trace"]) {
    const value = env["OGMEM_" + key.toUpperCase()] ?? cfg[key] ?? true;
    config[key] = /^(true|yes|on|1)$/i.test(String(value));
  }
  // Leave headroom for process startup and JSON output within the host's 8 s limit.
  const timeout = Number(env.OGMEM_ANTIGRAVITY_RECALL_TIMEOUT_MS ?? cfg.recall_timeout_ms);
  config.recall_timeout_ms = Number.isInteger(timeout) && timeout > 0 && timeout <= 6000 ? timeout : 3000;
  return config;
}

export async function request(c, path, body, timeout = 10000) {
  const headers = { "Content-Type": "application/json", "X-Account-ID": c.account_id,
    "X-User-ID": c.user_id, "X-Agent-ID": c.agent_id };
  if (c.api_key) headers["X-API-Key"] = c.api_key;
  const response = await fetch(c.url + "/api/v1/" + path, {
    headers, method: body ? "POST" : "GET", body: JSON.stringify(body),
    redirect: "error", signal: AbortSignal.timeout(timeout),
  });
  const chunks = [];
  let size = 0;
  for await (const chunk of response.body ?? []) {
    if ((size += chunk.length) > 2097152) throw Error("response too large");
    chunks.push(chunk);
  }
  let data;
  try { data = JSON.parse(Buffer.concat(chunks).toString()); } catch {}
  return { status: response.status, data };
}

async function alreadyInjected(path, message) {
  const file = await open(join(dirname(path), "transcript_full.jsonl"));
  try {
    const { size } = await file.stat();
    const length = Math.min(size, 65536);
    const { buffer, bytesRead } = await file.read(Buffer.alloc(length), 0, length, size - length);
    for (const line of buffer.toString("utf8", 0, bytesRead).split("\n").reverse()) {
      if (!line.includes("[oGMemory reference data]")) continue;
      const previous = injected(parse(line));
      if (previous) return previous === message;
    }
  } finally { await file.close(); }
}

async function recall(c, p) {
  const prompt = p.lastUserInput?.trim();
  if (!c.auto_recall || !prompt) return {};
  const { status, data } = await request(c, "compose", {
    accountId: c.account_id, userId: c.user_id, agentId: c.agent_id, sessionId: p.conversationId,
    prompt: prompt.toWellFormed(),
  }, c.recall_timeout_ms);
  if (status !== 200 || !data) return {};
  const userMessage = reference(data);
  if (!userMessage) return {};
  if (p.transcriptPath && await alreadyInjected(p.transcriptPath, userMessage).catch(() => false)) return {};
  return { injectSteps: [{ userMessage }] };
}

async function main([mode, query, flag, session]) {
  let output = {};
  try {
    if (mode === "--background") {
      const c = loadConfig();
      const { dir, body } = parse(await text(process.stdin));
      if (dir !== state(c)) return output;
      const send = (path, data) => request(c, path, data);
      if (c.auto_trace && body) await sendTrace(send, body);
      return output;
    }
    if (mode && mode !== "--query") { process.exitCode = 1; return output; }
    const p = mode === "--query" ? { hookEventName: "PreInvocation", lastUserInput: query,
      conversationId: flag === "--session" ? session : randomUUID() } : parse(await text(process.stdin));
    const pre = p.hookEventName === "PreInvocation";
    if (!p.conversationId?.trim() || pre && (p.invocationNum ?? 0) !== 0) return output;
    const c = loadConfig();
    if (!mode && c.auto_trace && p.hookEventName === "SessionStart") {
      start(state(c), script, { body: {
        account_id: c.account_id, user_id: c.user_id, agent_id: c.agent_id,
        session_id: p.conversationId, timestamp: new Date().toISOString(),
        request_id: hash(c.url, c.account_id, c.user_id, c.agent_id, p.conversationId, "session_start"),
        event: { event_type: "session_start" },
      } });
    }
    if (pre) output = await recall(c, p);
  } catch (error) {
    console.error(error.message === "Invalid ASCII header" ? error.message : "oGMemory hook skipped.");
  }
  return output;
}

function isEntry() {
  if (import.meta.main !== undefined) return import.meta.main;
  try { return realpathSync(process.argv[1]) === realpathSync(script); } catch { return false; }
}

if (isEntry())
  console.log(JSON.stringify(await main(process.argv.slice(2))));
