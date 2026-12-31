import { createHash } from "node:crypto";
import { spawn } from "node:child_process";
import { closeSync, mkdirSync, openSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

export const hash = (...parts) => createHash("sha256").update(parts.join("\0")).digest("hex");
export const state = (c, root = process.env.PLUGIN_DATA) => join(root || join(homedir(), ".ogmemory", "antigravity"),
  hash(c.url, c.account_id, c.user_id, c.agent_id).slice(0, 24));

// Use a private pipe, never command-line arguments or a second on-disk conversation.
export function start(dir, script, payload) {
  let fd;
  try {
    try {
      mkdirSync(dir, { recursive: true, mode: 0o700 });
      fd = openSync(join(dir, "delivery.log"), "a", 0o600);
    } catch { /* A read-only log directory must not prevent delivery. */ }
    const child = spawn(process.execPath, [script, "--background"], {
      detached: true, windowsHide: true, stdio: ["pipe", "ignore", fd ?? "ignore"],
    });
    const warn = () => console.error("Background hook unavailable");
    child.on("error", warn);
    child.stdin.on("error", warn);
    child.stdin.end(JSON.stringify({ dir, ...payload }));
    child.unref();
  } finally { if (fd !== undefined) closeSync(fd); }
}

export async function sendTrace(send, body) {
  try {
    const { status, data } = await send("trace/events", body);
    if (status >= 200 && status < 300 && data?.ok === true) return;
  } catch { /* Best effort only. */ }
  console.error("Trace delivery failed");
}
