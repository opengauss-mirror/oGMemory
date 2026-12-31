/*
 * Copyright (c) 2026 Huawei Technologies Co., Ltd.
 * oGMemory is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *          http://license.coscl.org.cn/MulanPSL2
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 */

import { spawn } from "node:child_process";
import { createHash, createHmac, randomUUID } from "node:crypto";
import {
  chmodSync,
  closeSync,
  constants as fsConstants,
  existsSync,
  fchmodSync,
  lstatSync,
  mkdirSync,
  openSync,
  readFileSync,
  readdirSync,
  renameSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import {
  waitForHealth,
  waitForHealthOrExit,
  quickHealthCheck,
  prepareLocalPort,
  findGoBinary,
  findPythonBin,
} from "./process.js";
import { createSessionAgentResolver } from "./session-agent.js";
import { appendTakeoverCompactionBoundary } from "./compaction-boundary.js";
import {
  isOpenClawHeartbeatMessage,
  registerOpenClawTraceHooks,
} from "./trace.js";

export { appendTakeoverCompactionBoundary } from "./compaction-boundary.js";

const __dirname = dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = dirname(dirname(__dirname));

// ---------------------------------------------------------------------------
// Service defaults
// ---------------------------------------------------------------------------

function resolveBoolean(value, fallback) {
  if (typeof value === "boolean") return value;
  if (typeof value === "string") {
    const lowered = value.trim().toLowerCase();
    if (["1", "true", "yes", "on"].includes(lowered)) return true;
    if (["0", "false", "no", "off"].includes(lowered)) return false;
  }
  return fallback;
}

function resolveInteger(value, fallback) {
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}

const FIRST_VIEW_ACTIVE_TURN_MAX_AGE_MS = 30 * 60 * 1000;
const FIRST_VIEW_SESSION_CONTEXTS_SYMBOL = Symbol.for(
  "ogmemory.openclaw.first-view-session-contexts.v1",
);

function sharedFirstViewSessionContexts() {
  if (!(globalThis[FIRST_VIEW_SESSION_CONTEXTS_SYMBOL] instanceof Map)) {
    globalThis[FIRST_VIEW_SESSION_CONTEXTS_SYMBOL] = new Map();
  }
  return globalThis[FIRST_VIEW_SESSION_CONTEXTS_SYMBOL];
}

function userMessageSemanticTurnMode(value) {
  const normalized = typeof value === "string" ? value.trim().toLowerCase() : "";
  if (normalized && normalized !== "user_message") {
    throw new Error(
      "semanticTurnMode currently supports only 'user_message'",
    );
  }
  return "user_message";
}

function resolveJsonObject(value, fallback = {}) {
  if (value && typeof value === "object" && !Array.isArray(value)) return value;
  if (typeof value === "string" && value.trim()) {
    try {
      const parsed = JSON.parse(value);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed;
    } catch {}
  }
  return fallback;
}

export function resolveConfig(pluginConfig = {}) {
  const resolved = {
    mode: pluginConfig.mode || process.env.OGMEM_MODE || "remote",
    // AGFS
    agfsServerDir:
      pluginConfig.agfsServerDir ||
      process.env.AGFS_SERVER_DIR ||
      join(PROJECT_ROOT, "agfs"),
    agfsPort: pluginConfig.agfsPort || Number(process.env.AGFS_PORT) || 1833,
    agfsDataDir:
      pluginConfig.agfsDataDir ||
      process.env.AGFS_DATA_DIR ||
      join(PROJECT_ROOT, "..", "data"),
    // ContextEngine
    contextEnginePort:
      pluginConfig.contextEnginePort || Number(process.env.CONTEXTENGINE_PORT) || 8090,
    projectRoot: pluginConfig.projectRoot || process.env.CONTEXTENGINE_PROJECT_ROOT || PROJECT_ROOT,
    // HTTP mode (remote or locally-spawned)
    memoryApiBaseUrl:
      pluginConfig.memoryApiBaseUrl || process.env.OGMEM_API_URL || "http://127.0.0.1:8090",
    // Multi-tenant auth
    authApiKey: pluginConfig.authApiKey || process.env.OG_AUTH_API_KEY || "",
    authAccountId: pluginConfig.authAccountId || process.env.OG_AUTH_ACCOUNT_ID || "",
    // Timing
    startupTimeoutMs: pluginConfig.startupTimeoutMs || 60_000,
    traceTimeoutMs: resolveInteger(pluginConfig.traceTimeoutMs, 3000),
    traceCaptureContent: pluginConfig.traceCaptureContent !== false,
    commitTokenThreshold: pluginConfig.commitTokenThreshold ?? 0,
    autoCapture: resolveBoolean(pluginConfig.autoCapture ?? process.env.OGMEM_AUTO_CAPTURE, true),
    autoRecall: resolveBoolean(pluginConfig.autoRecall ?? process.env.OGMEM_AUTO_RECALL, true),
    prefetchEnabled: resolveBoolean(
      pluginConfig.prefetchEnabled ?? process.env.OGMEM_PREFETCH_ENABLED,
      false,
    ),
    prefetchTopK: resolveInteger(
      pluginConfig.prefetchTopK ?? process.env.OGMEM_PREFETCH_TOP_K,
      5,
    ),
    toolResultExternalizationEnabled: resolveBoolean(
      pluginConfig.toolResultExternalizationEnabled ??
        process.env.OGMEM_TOOL_RESULT_EXTERNALIZATION_ENABLED,
      false,
    ),
    toolResultFirstViewExternalizationEnabled: resolveBoolean(
      pluginConfig.toolResultFirstViewExternalizationEnabled ??
        process.env.OGMEM_TOOL_RESULT_FIRST_VIEW_ENABLED,
      true,
    ),
    toolResultFirstViewMinChars: resolveInteger(
      pluginConfig.toolResultFirstViewMinChars ??
        process.env.OGMEM_TOOL_RESULT_FIRST_VIEW_MIN_CHARS,
      20_000,
    ),
    toolResultFirstViewStateDir:
      pluginConfig.toolResultFirstViewStateDir
      || process.env.OGMEM_TOOL_RESULT_FIRST_VIEW_STATE_DIR
      || join(
        process.env.OPENCLAW_STATE_DIR
          || process.env.XDG_STATE_HOME
          || join(process.env.HOME || "/tmp", ".openclaw"),
        "ogmemory-first-view",
      ),
    semanticTurnMode: userMessageSemanticTurnMode(
      pluginConfig.semanticTurnMode ??
        process.env.OGMEM_TOOL_RESULT_SEMANTIC_TURN_MODE,
    ),
    // Identity
    accountId: pluginConfig.accountId || process.env.OGMEM_ACCOUNT_ID || "",
    userId: pluginConfig.userId || process.env.OGMEM_USER_ID || "",
    agentId: pluginConfig.agentId || process.env.OGMEM_AGENT_ID || "",
    // LLM (passed as env vars to CE server)
    llmProvider: pluginConfig.llmProvider || process.env.CONTEXTENGINE_PROVIDER || "mock",
    llmApiKey:
      pluginConfig.llmApiKey || process.env.OGMEM_API_KEY || process.env.OPENAI_API_KEY || "",
    llmBaseUrl:
      pluginConfig.llmBaseUrl || process.env.OGMEM_BASE_URL || process.env.OPENAI_BASE_URL || "",
    llmModel:
      pluginConfig.llmModel || process.env.OGMEM_LLM_MODEL || process.env.OPENAI_LLM_MODEL || "gpt-4o-mini",
    llmReasoningEffort:
      pluginConfig.llmReasoningEffort || process.env.LLM_REASONING_EFFORT || "",
    llmIsReasoningModel:
      pluginConfig.llmIsReasoningModel ??
      (process.env.LLM_IS_REASONING_MODEL === undefined
        ? null
        : resolveBoolean(process.env.LLM_IS_REASONING_MODEL, null)),
    llmExtraBody: resolveJsonObject(
      pluginConfig.llmExtraBody ?? process.env.LLM_EXTRA_BODY,
    ),
    // Embedding (defaults to LLM settings if not specified)
    embeddingProvider: pluginConfig.embeddingProvider || process.env.EMBEDDING_PROVIDER || "",
    embeddingApiKey:
      pluginConfig.embeddingApiKey ||
      process.env.OGMEM_EMBEDDING_API_KEY ||
      process.env.OPENAI_EMBEDDING_API_KEY ||
      "",
    embeddingBaseUrl:
      pluginConfig.embeddingBaseUrl ||
      process.env.OGMEM_EMBEDDING_BASE_URL ||
      process.env.OPENAI_EMBEDDING_BASE_URL ||
      "",
    embeddingModel:
      pluginConfig.embeddingModel ||
      process.env.OGMEM_EMBEDDING_MODEL ||
      process.env.OPENAI_EMBEDDING_MODEL ||
      "text-embedding-ada-002",
    compactTakeoverEnabled: resolveBoolean(
      pluginConfig.compactTakeoverEnabled ?? process.env.OGMEM_COMPACT_TAKEOVER_ENABLED,
      true,
    ),
    summaryMaxChars: resolveInteger(
      pluginConfig.summaryMaxChars ?? process.env.OGMEM_SUMMARY_MAX_CHARS,
      4000,
    ),
    shortTermIndexMode: ["sync", "async", "off"].includes(pluginConfig.shortTermIndexMode)
      ? pluginConfig.shortTermIndexMode
      : ["sync", "async", "off"].includes(process.env.OGMEM_SHORT_TERM_INDEX_MODE)
        ? process.env.OGMEM_SHORT_TERM_INDEX_MODE
        : "sync",
  };
  resolved.modelConfigOverrides = Object.fromEntries(
    [
      "llmProvider",
      "llmApiKey",
      "llmBaseUrl",
      "llmModel",
      "llmReasoningEffort",
      "llmIsReasoningModel",
      "llmExtraBody",
      "embeddingProvider",
      "embeddingApiKey",
      "embeddingBaseUrl",
      "embeddingModel",
    ]
      .filter(
        (key) =>
          Object.prototype.hasOwnProperty.call(pluginConfig, key) &&
          (key === "llmIsReasoningModel" ? typeof pluginConfig[key] === "boolean" : Boolean(pluginConfig[key])),
      )
      .map((key) => [key, pluginConfig[key]]),
  );
  return resolved;
}

function secureFirstViewStateDirectory(directory) {
  mkdirSync(directory, { recursive: true, mode: 0o700 });
  const stat = lstatSync(directory);
  if (stat.isSymbolicLink() || !stat.isDirectory()) {
    throw new Error("first-view state path must be a real directory");
  }
  if (typeof process.getuid === "function" && stat.uid !== process.getuid()) {
    throw new Error("first-view state directory is not owned by this process user");
  }
  chmodSync(directory, 0o700);
  return directory;
}

function writePrivateFile(path, content) {
  const noFollow = fsConstants.O_NOFOLLOW;
  if (typeof noFollow !== "number") {
    throw new Error("secure no-follow file writes are unavailable");
  }
  const fd = openSync(
    path,
    fsConstants.O_WRONLY
      | fsConstants.O_CREAT
      | fsConstants.O_TRUNC
      | fsConstants.O_CLOEXEC
      | noFollow,
    0o600,
  );
  try {
    fchmodSync(fd, 0o600);
    writeFileSync(fd, content, "utf-8");
  } finally {
    closeSync(fd);
  }
}

const FIRST_VIEW_LOCK_WAIT = new Int32Array(new SharedArrayBuffer(4));

function firstViewStatePath(directory, sessionId) {
  const digest = createHash("sha256").update(String(sessionId)).digest("hex");
  return join(secureFirstViewStateDirectory(directory), `${digest}.json`);
}

function canonicalFirstViewStateMac(state, secret) {
  const unsigned = { ...state };
  delete unsigned.hmac_sha256;
  return createHmac("sha256", secret)
    .update(JSON.stringify(canonicalRuntimeValue(unsigned)))
    .digest("hex");
}

function validateFirstViewDiskState(state, sessionId, secret) {
  const expectedSessionHash = createHash("sha256")
    .update(String(sessionId))
    .digest("hex");
  if (
    typeof sessionId !== "string"
    || !sessionId
    || state?.schema_version !== 1
    || state?.session_id !== sessionId
    || state?.session_sha256 !== expectedSessionHash
    || !Array.isArray(state?.leases)
    || typeof state?.hmac_sha256 !== "string"
    || canonicalFirstViewStateMac(state, secret) !== state.hmac_sha256
  ) {
    throw new Error("first-view state attestation is invalid");
  }
  return state;
}

function withFirstViewStateLock(path, operation) {
  const lockPath = `${path}.lock`;
  let fd = null;
  for (let attempt = 0; attempt < 40; attempt += 1) {
    try {
      fd = openSync(
        lockPath,
        fsConstants.O_WRONLY
          | fsConstants.O_CREAT
          | fsConstants.O_EXCL
          | fsConstants.O_CLOEXEC
          | fsConstants.O_NOFOLLOW,
        0o600,
      );
      break;
    } catch (error) {
      if (error?.code !== "EEXIST") throw error;
      try {
        if (Date.now() - statSync(lockPath).mtimeMs > 30_000) unlinkSync(lockPath);
      } catch (statError) {
        if (statError?.code !== "ENOENT") throw statError;
      }
      Atomics.wait(FIRST_VIEW_LOCK_WAIT, 0, 0, 5);
    }
  }
  if (fd == null) throw new Error("first-view state lock timeout");
  try {
    return operation();
  } finally {
    closeSync(fd);
    try {
      unlinkSync(lockPath);
    } catch (error) {
      if (error?.code !== "ENOENT") throw error;
    }
  }
}

function readFirstViewDiskState(path, sessionId, secret) {
  let raw;
  try {
    raw = readFileSync(path, "utf8");
  } catch (error) {
    if (error?.code === "ENOENT") return null;
    throw error;
  }
  return validateFirstViewDiskState(JSON.parse(raw), sessionId, secret);
}

function readUnknownFirstViewDiskState(path, secret) {
  const state = JSON.parse(readFileSync(path, "utf8"));
  return validateFirstViewDiskState(state, state?.session_id, secret);
}

function writeFirstViewDiskState(path, state, secret) {
  const signed = {
    ...state,
    hmac_sha256: canonicalFirstViewStateMac(state, secret),
  };
  const temporary = `${path}.${process.pid}.${randomUUID()}.tmp`;
  try {
    writePrivateFile(
      temporary,
      `${JSON.stringify(signed)}\n`,
    );
    renameSync(temporary, path);
  } finally {
    try {
      unlinkSync(temporary);
    } catch (error) {
      if (error?.code !== "ENOENT") throw error;
    }
  }
}

// ---------------------------------------------------------------------------
// Service spawners
// ---------------------------------------------------------------------------

function spawnAgfs(cfg, logger) {
  const goCheck = findGoBinary();
  if (!goCheck.ok) {
    throw new Error(
      "Go is not installed. Install Go 1.22+ to run AGFS, or use mode=remote.\n" +
        "  → https://go.dev/dl/",
    );
  }
  logger.info(`agfs: using ${goCheck.version}`);

  // Ensure data dir exists
  mkdirSync(cfg.agfsDataDir, { recursive: true });

  const child = spawn("go", ["run", "cmd/server/main.go", "-addr", `:${cfg.agfsPort}`], {
    cwd: cfg.agfsServerDir,
    env: { ...process.env },
    stdio: ["ignore", "pipe", "pipe"],
  });

  child.stdout?.on("data", (d) => logger.debug?.(`[agfs:stdout] ${String(d).trim()}`));
  child.stderr?.on("data", (d) => logger.debug?.(`[agfs:stderr] ${String(d).trim()}`));
  child.on("exit", (code, sig) => {
    if (!child.killed) logger.warn(`agfs: exited unexpectedly (code=${code}, signal=${sig})`);
  });

  return child;
}

export function spawnContextEngine(cfg, logger, deps = {}) {
  const pythonBin = (deps.findPython || findPythonBin)(cfg.projectRoot);
  logger.info(`ce: using python=${pythonBin}`);

  const spawnFn = deps.spawnFn || spawn;
  const child = spawnFn(pythonBin, ["server/app.py"], {
    cwd: cfg.projectRoot,
    env: {
      ...process.env,
      PYTHONUNBUFFERED: "1",
      AGFS_PORT: String(cfg.agfsPort),
      AGFS_BASE_URL: `http://127.0.0.1:${cfg.agfsPort}`,
      OGMEM_CONFIG: join(cfg.projectRoot, "config", "ogmem.yaml"),
      OGMEM_MODEL_CONFIG_OVERRIDES: JSON.stringify(cfg.modelConfigOverrides || {}),
      // LLM config
      CONTEXTENGINE_PROVIDER: cfg.llmProvider,
      OGMEM_API_KEY: cfg.llmApiKey,
      OGMEM_BASE_URL: cfg.llmBaseUrl,
      OGMEM_LLM_MODEL: cfg.llmModel,
      LLM_REASONING_EFFORT: cfg.llmReasoningEffort,
      LLM_IS_REASONING_MODEL:
        cfg.llmIsReasoningModel === null ? "" : String(cfg.llmIsReasoningModel),
      LLM_EXTRA_BODY: JSON.stringify(cfg.llmExtraBody || {}),
      OPENAI_API_KEY: cfg.llmApiKey,
      OPENAI_BASE_URL: cfg.llmBaseUrl,
      OPENAI_LLM_MODEL: cfg.llmModel,
      // Embedding config (fallback to LLM settings)
      EMBEDDING_PROVIDER: cfg.embeddingProvider || cfg.llmProvider,
      OGMEM_EMBEDDING_API_KEY: cfg.embeddingApiKey || cfg.llmApiKey,
      OGMEM_EMBEDDING_BASE_URL: cfg.embeddingBaseUrl || cfg.llmBaseUrl,
      OGMEM_EMBEDDING_MODEL: cfg.embeddingModel,
      OPENAI_EMBEDDING_API_KEY: cfg.embeddingApiKey || cfg.llmApiKey,
      OPENAI_EMBEDDING_BASE_URL: cfg.embeddingBaseUrl || cfg.llmBaseUrl,
      OPENAI_EMBEDDING_MODEL: cfg.embeddingModel,
      OGMEM_PREFETCH_ENABLED: String(Boolean(cfg.prefetchEnabled)),
      OGMEM_PREFETCH_TOP_K: String(cfg.prefetchTopK),
      OGMEM_TOOL_RESULT_EXTERNALIZATION_ENABLED: String(
        Boolean(cfg.toolResultExternalizationEnabled),
      ),
      OGMEM_TOOL_RESULT_FIRST_VIEW_ENABLED: String(
        Boolean(cfg.toolResultFirstViewExternalizationEnabled),
      ),
      OGMEM_TOOL_RESULT_SEMANTIC_TURN_MODE: cfg.semanticTurnMode,
    },
    stdio: ["ignore", "pipe", "pipe"],
  });

  child.stdout?.on("data", (d) => logger.debug?.(`[ce:stdout] ${String(d).trim()}`));
  child.stderr?.on("data", (d) => logger.debug?.(`[ce:stderr] ${String(d).trim()}`));
  child.on("exit", (code, sig) => {
    if (!child.killed) logger.warn(`ce: exited unexpectedly (code=${code}, signal=${sig})`);
  });

  return child;
}

// ---------------------------------------------------------------------------
// Transport: HTTP
// ---------------------------------------------------------------------------

function buildAuthHeaders(authCfg = {}, params = {}, contentType = null) {
  const headers = {};
  if (contentType) headers["Content-Type"] = contentType;
  if (authCfg.authApiKey) headers["X-API-Key"] = authCfg.authApiKey;
  if (authCfg.authAccountId) headers["X-Account-ID"] = authCfg.authAccountId;

  const userId = typeof params?.userId === "string" ? params.userId.trim() : "";
  if (userId) headers["X-User-ID"] = userId;
  if (params?.agentId) headers["X-Agent-ID"] = params.agentId;

  return headers;
}

function degradedSourceArchived(result) {
  const sourceIds = result?.source_message_ids;
  const archivedIds = result?.archived_source_ids;
  if (!Array.isArray(sourceIds) || !sourceIds.length || !Array.isArray(archivedIds)) return false;
  const archived = new Set(archivedIds);
  return Boolean(result.request_status === "DEGRADED" && !(result.httpStatus >= 400)
    && result.semantic_status === "DEGRADED"
    && ["ARCHIVED", "RAW_ARCHIVED"].includes(result.source_status)
    && result.archive_id && new Set(sourceIds).size === archived.size
    && sourceIds.every((id) => archived.has(id)));
}

function degradedWriteSettled(result) {
  return degradedSourceArchived(result) && ["DONE", "NOT_REQUIRED"].includes(result.projection_status);
}

function isAfterTurnAcceptOnly(params) {
  return params?.wait !== true;
}

function writeSourceAccepted(result) {
  return result?.accepted === true && !((result.httpStatus ?? result.http_status) >= 400)
    && ["BUFFERED", "CHECKPOINTED", "ARCHIVED", "RAW_ARCHIVED"].includes(result.source_status);
}

function writeRequestAccepted(result, expectedRequestId) {
  return writeSourceAccepted(result) && result.request_id === expectedRequestId;
}

function writeRequestNeedsPoll(result) {
  return result.retry_action === "poll"
    || (degradedSourceArchived(result) && result.projection_status === "PENDING");
}

function writeReceiptSummary(result) {
  return Object.fromEntries([
    "request_id", "status", "request_status", "source_status", "semantic_status",
    "projection_status", "retry_action", "error_code", "error_type", "archive_id",
    "observation_status", "observation_http_status", "observation_error_type",
  ].filter((key) => result[key] != null).map((key) => [key, result[key]]));
}

function writeHttpObservation(method, path, response, result, started) {
  return {
    method, path, http_status: response.status, at: new Date().toISOString(),
    duration_ms: performance.now() - started, ...writeReceiptSummary(result),
  };
}

export async function pollWriteRequest(baseUrl, params, cfg, initial, deadline) {
  const requestId = initial.request_id || params.clientRequestId;
  const sessionId = params.sessionId || params.session_id;
  if (!requestId || !sessionId) return initial;
  const path = `/api/v1/sessions/${encodeURIComponent(sessionId)}`
    + `/write-requests?clientRequestId=${encodeURIComponent(requestId)}`;
  const observations = [...(initial.http_observations || [])];
  let result = initial;
  let interruption = { observation_status: "OBSERVATION_TIMEOUT" };
  while (writeRequestNeedsPoll(result) && performance.now() + 1000 < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    const started = performance.now();
    try {
      const response = await fetch(`${baseUrl}${path}`, {
        headers: buildAuthHeaders(cfg, params, "application/json"),
        signal: AbortSignal.timeout(Math.max(1, Math.floor(Math.min(30_000, deadline - performance.now())))),
      });
      const outcome = await response.json();
      observations.push(writeHttpObservation("GET", path, response, outcome, started));
      if (!response.ok && !["FAILED", "NEEDS_CONFIRMATION"].includes(outcome.request_status)) {
        interruption = { observation_status: "OBSERVATION_HTTP_ERROR", observation_http_status: response.status };
        break;
      }
      if (outcome.request_status === "DEGRADED" && outcome.request_id !== requestId) {
        interruption = { observation_status: "OBSERVATION_RECEIPT_MISMATCH" };
        break;
      }
      const state = outcome.request_status;
      const handled = state === "SUCCEEDED" || (state === "ACCEPTED" && outcome.retry_action === "none");
      result = state === "DEGRADED"
        ? { compacted: initial.compacted, result: initial.result, ...outcome, ok: false }
        : { ...initial, ...outcome, ok: handled && outcome.ok !== false };
    } catch (error) {
      observations.push({ method: "GET", path, request_id: requestId, at: new Date().toISOString(),
        duration_ms: performance.now() - started, http_status: null, error_type: error.name });
      interruption = {
        observation_status: error.name === "TimeoutError" ? "OBSERVATION_TIMEOUT" : "OBSERVATION_ERROR",
        observation_error_type: error.name,
      };
      break;
    }
  }
  const polling = writeRequestNeedsPoll(result);
  const { observation_status, observation_error_type, observation_http_status, ...receipt } = result;
  return {
    ...receipt,
    ok: !polling && result.ok,
    retryable: result.retry_action === "retry_same_request",
    http_observations: observations,
    ...(polling ? { retry_action: "poll", ...interruption } : {}),
  };
}

export async function callHttp(baseUrl, method, params, cfg = {}) {
  const acceptOnly = method === "after_turn" && isAfterTurnAcceptOnly(params);
  const timeoutMs = cfg.requestTimeoutMs ?? (method === "after_turn" || method === "prepare_compaction" ? 300_000
    : method === "govern_first_view_tool_result" ? 10_000 : 120_000);
  const deadline = performance.now() + timeoutMs;
  if (method === "after_turn") {
    params = { ...(params || {}), wait: !acceptOnly };
  }
  if (method === "after_turn" && !params.clientRequestId) {
    const source = JSON.stringify([params.accountId || cfg.authAccountId, params.userId,
      params.agentId, params.sessionId, params.semanticTurnId,
      params.semanticTurnSourceNamespace, params.runtimeContext?.currentMessageId,
      params.prePromptMessageCount || 0, params.messages]);
    params = { ...params, clientRequestId: "oc-" + createHash("sha256").update(source).digest("hex") };
  }
  if (method === "after_turn" && params.timeoutSeconds === undefined) {
    const confirmationMs = Math.min(10_000, timeoutMs / 10);
    params = { ...params, timeoutSeconds: (timeoutMs - confirmationMs) / 1000 };
  }
  try {
    const headers = buildAuthHeaders(cfg, params, "application/json");
    const resp = await fetch(`${baseUrl}/api/v1/${method}`, {
      method: "POST",
      headers,
      body: JSON.stringify(params),
      signal: AbortSignal.timeout(timeoutMs),
    });
    if (!resp.ok) {
      const body = await resp.text();
      let parsed = {};
      let parsedBody = false;
      try {
        parsed = body ? JSON.parse(body) : {};
        parsedBody = true;
      } catch {
        parsed = {};
      }
      if (method === "after_turn") {
        parsed.http_observations = [writeHttpObservation("POST", `/api/v1/${method}`, resp, parsed, deadline - timeoutMs)];
      }
      if (method === "after_turn" && !acceptOnly && parsed.retry_action === "poll") {
        return pollWriteRequest(baseUrl, params, cfg, parsed, deadline);
      }
      const safeErrorBody = parsedBody && parsed && typeof parsed === "object"
        ? writeReceiptSummary(parsed)
        : null;
      console.error(
        `[og-memory] HTTP ${resp.status} from ${method}, body: ${safeErrorBody
          ? JSON.stringify(safeErrorBody)
          : `<non-json response, ${body.length} chars>`}`,
      );
      if (cfg.structuredFailures === true) {
        const retryableSessionConflict = Boolean(
          resp.status === 409
          && parsed?.error_code === "session_operation_in_progress"
          && parsed?.conflict_type === "session_replaced"
          && parsed?.retryable === true
        );
        return {
          ...parsed,
          ok: false,
          retryable: parsed?.retry_action ? (
            parsed.retry_action === "retry_same_request" || (acceptOnly && parsed.retry_action === "poll")
          ) : (
            (
              retryableSessionConflict
              || [408, 425, 429].includes(resp.status)
              || resp.status >= 500
            )
            && parsed?.retryable !== false
          ),
          httpStatus: resp.status,
        };
      }
      return null;
    }
    const result = await resp.json();
    if (method === "after_turn") {
      result.http_observations = [writeHttpObservation("POST", `/api/v1/${method}`, resp, result, deadline - timeoutMs)];
      if (["DEGRADED", "FAILED", "NEEDS_CONFIRMATION"].includes(result.request_status)) result.ok = false;
      if (result.retry_action) result.retryable = result.retry_action === "retry_same_request";
    }
    if (acceptOnly) {
      if (writeRequestAccepted(result, params.clientRequestId)) return result;
      return {
        ...result, ok: false, accepted: false, retryable: true,
        observation_status: "OBSERVATION_RECEIPT_UNCONFIRMED",
      };
    }
    return (method === "after_turn" || method === "compact") && writeRequestNeedsPoll(result)
      ? pollWriteRequest(baseUrl, params, cfg, result, deadline) : result;
  } catch (err) {
    console.error(`[og-memory] HTTP ${method} error: ${err.name}`);
    if (cfg.structuredFailures === true) {
      return {
        ok: false,
        retryable: true,
        status: "transport_error",
        error_type: err.name,
        request_id: params.clientRequestId,
        observation_status: err.name === "TimeoutError" ? "OBSERVATION_TIMEOUT" : "OBSERVATION_ERROR",
      };
    }
    return null;
  }
}

async function deleteSessionHttp(baseUrl, sessionId, params, cfg = {}) {
  try {
    const headers = buildAuthHeaders(cfg, params, "application/json");
    const resp = await fetch(
      `${baseUrl}/api/v1/sessions/${encodeURIComponent(sessionId)}`,
      {
        method: "DELETE",
        headers,
        body: JSON.stringify(params),
        signal: AbortSignal.timeout(120_000),
      },
    );
    if (!resp.ok) {
      const body = await resp.text();
      console.error(
        `[og-memory] HTTP ${resp.status} from delete_session, body: ${body}`,
      );
      let parsed = {};
      try {
        parsed = body ? JSON.parse(body) : {};
      } catch {}
      return {
        ...parsed,
        ok: false,
        retryable: (
          ([408, 409, 425, 429].includes(resp.status) || resp.status >= 500)
          && parsed?.retryable !== false
        ),
        httpStatus: resp.status,
      };
    }
    return await resp.json();
  } catch (err) {
    console.error(`[og-memory] HTTP delete_session error: ${err.message}`);
    return {
      ok: false,
      retryable: true,
      status: "transport_error",
      error: err.message,
    };
  }
}

const COMPOSE_MAX_ATTEMPTS = 3;
const COMPOSE_RETRY_DELAY_MS = 250;
const COMPOSE_TIMEOUT_MS = 120_000;

async function composeWithRetry(call, params) {
  const deadline = performance.now() + COMPOSE_TIMEOUT_MS;
  let result;
  for (let attempt = 1; attempt <= COMPOSE_MAX_ATTEMPTS; attempt += 1) {
    const remainingMs = Math.floor(deadline - performance.now());
    if (remainingMs <= 0) break;
    result = await call("compose", params, remainingMs);
    if (result?.ok !== false && result?.status !== "processing" && Array.isArray(result?.messages)) {
      return result;
    }
    const processing = result?.status === "processing"
      && result?.retryable === true
      && result?.httpStatus !== 429;
    if (!processing || attempt === COMPOSE_MAX_ATTEMPTS) break;
    const delayMs = Math.min(COMPOSE_RETRY_DELAY_MS * attempt, deadline - performance.now());
    if (delayMs <= 0) break;
    await new Promise((resolve) => setTimeout(resolve, delayMs));
  }
  console.error(
    `[og-memory] compose unavailable: ${result?.error_code || result?.status || result?.httpStatus || "invalid_context"}`,
  );
  return null;
}

const DISPOSE_MAX_ATTEMPTS = 3;
const DISPOSE_RETRY_DELAY_MS = 250;
const SESSION_DELETE_MAX_ATTEMPTS = 30;
const SESSION_DELETE_RETRY_DELAY_MS = 250;

async function disposeWithRetry(call, params) {
  for (let attempt = 1; attempt <= DISPOSE_MAX_ATTEMPTS; attempt += 1) {
    const result = await call("dispose", params);
    if (result?.disposed === true && result.reason !== "thread_unavailable") {
      return result;
    }

    if (attempt < DISPOSE_MAX_ATTEMPTS) {
      await new Promise((resolve) => {
        setTimeout(resolve, DISPOSE_RETRY_DELAY_MS * attempt);
      });
    }
  }

  throw new Error(
    `[og-memory] dispose failed after ${DISPOSE_MAX_ATTEMPTS} attempts`,
  );
}

async function deleteSessionWithRetry(callDelete, params) {
  for (let attempt = 1; attempt <= SESSION_DELETE_MAX_ATTEMPTS; attempt += 1) {
    const result = await callDelete(params);
    if (result?.ok === true || result?.cleaned === true) return result;
    if (result?.retryable === false) {
      throw new Error(
        `[og-memory] session delete permanently rejected: ${result?.error_code || result?.error || "unknown"}`,
      );
    }
    if (attempt < SESSION_DELETE_MAX_ATTEMPTS) {
      await new Promise((resolve) => {
        setTimeout(
          resolve,
          Math.min(2_000, SESSION_DELETE_RETRY_DELAY_MS * attempt),
        );
      });
    }
  }
  throw new Error(
    `[og-memory] session delete failed after ${SESSION_DELETE_MAX_ATTEMPTS} attempts`,
  );
}

function firstNonEmptyString(...values) {
  for (const value of values) {
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return "";
}

function canonicalRuntimeValue(value) {
  if (Array.isArray(value)) return value.map(canonicalRuntimeValue);
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.keys(value).sort().map((key) => [key, canonicalRuntimeValue(value[key])]),
    );
  }
  return value;
}

function runtimeMessageFingerprint(message) {
  return createHash("sha256")
    .update(JSON.stringify(canonicalRuntimeValue(message)))
    .digest("hex");
}

function runtimeMessageVersion(message) {
  if (!message || typeof message !== "object" || Array.isArray(message)) return null;
  const seen = new WeakSet();
  seen.add(message);
  const capture = (value) => {
    if (value == null || typeof value !== "object") {
      return { kind: "primitive", value };
    }
    if (seen.has(value)) return { kind: "reference", value };
    seen.add(value);
    return {
      kind: "object",
      value,
      entries: Object.keys(value).sort().map((key) => [key, capture(value[key])]),
    };
  };
  return Object.keys(message).sort().map((key) => [key, capture(message[key])]);
}

function sameRuntimeMessageVersion(previous, message) {
  if (!previous || previous.message !== message) return false;
  const entries = previous.entries;
  if (!Array.isArray(entries)) return false;
  const keys = Object.keys(message).sort();
  if (entries.length !== keys.length) return false;
  const same = (version, value) => {
    if (!version || typeof version !== "object") return false;
    if (version.kind === "primitive" || version.kind === "reference") {
      return version.value === value;
    }
    if (version.kind !== "object" || version.value !== value) return false;
    const nestedEntries = version.entries;
    if (!Array.isArray(nestedEntries)) return false;
    const nestedKeys = Object.keys(value).sort();
    if (nestedEntries.length !== nestedKeys.length) return false;
    return nestedEntries.every(([key, child], index) => (
      key === nestedKeys[index] && same(child, value[key])
    ));
  };
  return entries.every(([key, version], index) => (
    key === keys[index] && same(version, message[key])
  ));
}

function messageProjectionRecord(message, { ignoreUserContent = false } = {}) {
  if (!message || typeof message !== "object" || Array.isArray(message)) return message;
  const record = {};
  for (const key of Object.keys(message).sort()) {
    if (key === "_ogmem_source" || key === "__openclawTranscriptPromptText") continue;
    if (ignoreUserContent && message.role === "user" && key === "content") continue;
    record[key] = message[key];
  }
  return record;
}

function messageProjectionFingerprint(message, options = {}) {
  return createHash("sha256")
    .update(JSON.stringify(canonicalRuntimeValue(messageProjectionRecord(message, options))))
    .digest("hex");
}

function projectionSignatureFromFingerprints(fingerprints) {
  return createHash("sha256")
    .update(JSON.stringify(fingerprints))
    .digest("hex");
}

function assistantHasToolCall(message) {
  if (Array.isArray(message?.toolCalls) && message.toolCalls.length) return true;
  if (Array.isArray(message?.tool_calls) && message.tool_calls.length) return true;
  if (Array.isArray(message?.functionCall) && message.functionCall.length) return true;
  if (Array.isArray(message?.function_call) && message.function_call.length) return true;
  if (message?.toolCall && typeof message.toolCall === "object") return true;
  if (message?.tool_call && typeof message.tool_call === "object") return true;
  if (message?.functionCall && typeof message.functionCall === "object") return true;
  if (message?.function_call && typeof message.function_call === "object") return true;
  const stopReason = firstNonEmptyString(message?.stopReason, message?.stop_reason)
    .toLowerCase()
    .replace(/[\s-]+/gu, "_");
  if ([
    "function_call",
    "function_calls",
    "functioncall",
    "functioncalls",
    "tool_call",
    "tool_calls",
    "tooluse",
    "tool_use",
  ].includes(stopReason)) return true;
  const blocks = Array.isArray(message?.content)
    ? message.content
    : message?.content && typeof message.content === "object"
      ? [message.content]
      : [];
  return blocks.some((block) => {
    if (!block || typeof block !== "object") return false;
    const type = firstNonEmptyString(block.type)
      .toLowerCase()
      .replace(/[.\s-]+/gu, "_");
    return [
      "function_call",
      "function_calls",
      "functioncall",
      "functioncalls",
      "toolcall",
      "tool_call",
      "tool_calls",
      "tooluse",
      "tool_use",
    ].includes(type);
  });
}

function assistantHasTerminalContent(message) {
  const content = message?.content;
  if (typeof content === "string") return Boolean(content.trim());
  if (!Array.isArray(content)) return false;
  return content.some((block) => {
    if (typeof block === "string") return Boolean(block.trim());
    if (!block || typeof block !== "object") return false;
    const type = firstNonEmptyString(block.type)
      .toLowerCase()
      .replace(/[.\s-]+/gu, "_");
    if (["toolcall", "tool_call", "tool_calls", "tooluse", "tool_use"].includes(type)) {
      return false;
    }
    if (typeof block.text === "string") return Boolean(block.text.trim());
    return Boolean(type);
  });
}

function semanticCheckpointComplete(messages, prePromptMessageCount, runtimeContext = {}) {
  const delta = messages.slice(prePromptMessageCount);
  if (!delta.length) return false;
  const last = delta.at(-1);
  if (!last || last.role !== "assistant") return false;
  if (last.isError === true || last.error || last.errorMessage) return false;
  if (assistantHasToolCall(last)) return false;
  const stopReason = firstNonEmptyString(last.stopReason, last.stop_reason).toLowerCase();
  if (stopReason && /(error|abort|cancel|tool|fail)/u.test(stopReason)) return false;
  const currentTokenCount = Number(runtimeContext?.currentTokenCount);
  return assistantHasTerminalContent(last) || (
    Number.isFinite(currentTokenCount) && currentTokenCount > 0
  );
}

function semanticTurnSourceNamespace(sessionKey, semanticTurnId, generation = 0) {
  const digest = createHash("sha256")
    .update(`${sessionKey}\0${semanticTurnId}\0${generation}`)
    .digest("hex")
    .slice(0, 24);
  return `ogmem-openclaw-${digest}`;
}

function normalizedMessageCount(value, fallback = 0) {
  const parsed = Number(value);
  return Number.isInteger(parsed) && parsed >= 0 ? parsed : fallback;
}

export function updateSemanticTurnState(previous, params = {}, options = {}) {
  const messages = Array.isArray(params.messages) ? params.messages : [];
  const semanticTurnId = firstNonEmptyString(
    params?.runtimeContext?.currentMessageId == null
      ? ""
      : String(params.runtimeContext.currentMessageId),
  );
  if (!semanticTurnId) return null;

  const sessionKey = firstNonEmptyString(params.sessionId, params.sessionKey);
  if (!sessionKey) return null;

  const prePromptMessageCount = Math.min(
    messages.length,
    normalizedMessageCount(params.prePromptMessageCount, messages.length),
  );
  let start = prePromptMessageCount;
  let previousFingerprints = [];
  let previousVersions = [];
  let generation = 0;
  if (previous?.semanticTurnId === semanticTurnId) {
    start = normalizedMessageCount(previous.semanticTurnStartMessageCount, prePromptMessageCount);
    previousFingerprints = Array.isArray(previous.messageFingerprints)
      ? previous.messageFingerprints
      : [];
    previousVersions = Array.isArray(previous.messageVersions)
      ? previous.messageVersions
      : [];
    generation = normalizedMessageCount(previous.generation, 0);
  }

  const boundaryValid = start <= prePromptMessageCount && start <= messages.length;
  const semanticMessages = boundaryValid ? messages.slice(start) : [];
  const fingerprintMessage = options.fingerprintMessage || runtimeMessageFingerprint;
  const currentFingerprints = semanticMessages.map((message, index) => (
    sameRuntimeMessageVersion(previousVersions[index], message)
      ? previousFingerprints[index]
      : fingerprintMessage(message)
  ));
  const appendOnly = boundaryValid && previousFingerprints.every(
    (fingerprint, index) => currentFingerprints[index] === fingerprint,
  );
  if (!appendOnly) {
    // A rewritten/truncated transcript cannot safely reuse relative positions.
    // Restart at this checkpoint, preserving only the bounded new batch.
    start = prePromptMessageCount;
    generation += 1;
  }
  const finalMessages = messages.slice(start);
  const canReuseCurrentFingerprints = boundaryValid && start === (
    previous?.semanticTurnId === semanticTurnId
      ? normalizedMessageCount(previous.semanticTurnStartMessageCount, prePromptMessageCount)
      : prePromptMessageCount
  );
  const messageFingerprints = canReuseCurrentFingerprints
    ? currentFingerprints
    : finalMessages.map(fingerprintMessage);
  return {
    semanticTurnId,
    semanticTurnStartMessageCount: start,
    semanticTurnSourceNamespace: semanticTurnSourceNamespace(
      sessionKey,
      semanticTurnId,
      generation,
    ),
    semanticTurnAppendOnlyVerified: true,
    semanticTurnComplete: semanticCheckpointComplete(
      messages,
      prePromptMessageCount,
      params.runtimeContext,
    ),
    messageFingerprints,
    messageVersions: finalMessages.map((message) => ({
      message,
      entries: runtimeMessageVersion(message),
    })),
    expectedMessageCount: messages.length,
    generation,
  };
}

function semanticTurnTransportFields(state) {
  if (!state) return {};
  return {
    semanticTurnId: state.semanticTurnId,
    semanticTurnStartMessageCount: state.semanticTurnStartMessageCount,
    semanticTurnSourceNamespace: state.semanticTurnSourceNamespace,
    semanticTurnAppendOnlyVerified: state.semanticTurnAppendOnlyVerified === true,
    semanticTurnComplete: state.semanticTurnComplete === true,
  };
}

export function withSemanticTurnParams(params, state, enabled = false) {
  return enabled ? { ...params, ...semanticTurnTransportFields(state) } : params;
}

function normalizedRole(message) {
  return firstNonEmptyString(message?.role)
    .toLowerCase()
    .replace(/[.\s-]+/gu, "_");
}

export function withExternalizationSemanticTurnModeParams(
  params,
  enabled = false,
) {
  if (!enabled) return params;
  return {
    ...params,
    semanticTurnMode: "user_message",
  };
}

export function createSemanticTurnTracker({
  maxSessions = 1024,
  fingerprintMessage = runtimeMessageFingerprint,
} = {}) {
  if (!Number.isInteger(maxSessions) || maxSessions < 1) {
    throw new Error("semantic turn tracker maxSessions must be positive");
  }
  const semanticTurns = new Map();
  const pendingSemanticAssembles = new Map();
  const projectionFingerprintCache = new WeakMap();
  const projectionFingerprints = (messages) => messages.map((message) => {
    if (!message || typeof message !== "object" || Array.isArray(message)) {
      const exact = messageProjectionFingerprint(message);
      return { exact, compatible: exact };
    }
    const cached = projectionFingerprintCache.get(message);
    if (cached && sameRuntimeMessageVersion(cached.version, message)) return cached;
    const exact = messageProjectionFingerprint(message);
    const compatible = message.role === "user"
      ? messageProjectionFingerprint(message, { ignoreUserContent: true })
      : exact;
    const value = {
      exact,
      compatible,
      version: { message, entries: runtimeMessageVersion(message) },
    };
    projectionFingerprintCache.set(message, value);
    return value;
  });
  const resolveSessionKey = (params = {}) => firstNonEmptyString(
    params.sessionId,
    params.sessionKey,
  );
  const enforceCapacity = () => {
    while (semanticTurns.size > maxSessions) {
      const oldestKey = semanticTurns.keys().next().value;
      semanticTurns.delete(oldestKey);
      pendingSemanticAssembles.delete(oldestKey);
    }
  };
  return {
    update(params = {}) {
      const key = resolveSessionKey(params);
      if (!key) return null;
      const next = updateSemanticTurnState(semanticTurns.get(key), params, { fingerprintMessage });
      if (!next) {
        semanticTurns.delete(key);
        pendingSemanticAssembles.delete(key);
        return null;
      }
      semanticTurns.delete(key);
      const projection = projectionFingerprints(Array.isArray(params.messages) ? params.messages : []);
      next.exactProjectionSignature = projectionSignatureFromFingerprints(
        projection.map((item) => item.exact),
      );
      next.compatibleProjectionSignature = projectionSignatureFromFingerprints(
        projection.map((item) => item.compatible),
      );
      next.exactProjectionFingerprints = projection.map((item) => item.exact);
      next.compatibleProjectionFingerprints = projection.map((item) => item.compatible);
      semanticTurns.set(key, next);
      enforceCapacity();
      return next;
    },
    enqueue(params = {}, state) {
      if (!state) return;
      const key = resolveSessionKey(params);
      if (!key) return;
      const queue = pendingSemanticAssembles.get(key) || [];
      const logicalKey = [
        state.semanticTurnId,
        state.generation,
        state.semanticTurnStartMessageCount,
        state.semanticTurnSourceNamespace,
        state.expectedMessageCount,
        state.exactProjectionSignature,
      ].join("\0");
      const existing = queue.findIndex((candidate) => ([
        candidate?.semanticTurnId,
        candidate?.generation,
        candidate?.semanticTurnStartMessageCount,
        candidate?.semanticTurnSourceNamespace,
        candidate?.expectedMessageCount,
        candidate?.exactProjectionSignature,
      ].join("\0") === logicalKey));
      if (existing >= 0) queue[existing] = state;
      else queue.push(state);
      pendingSemanticAssembles.set(key, queue.slice(-8));
    },
    take(params = {}) {
      const key = resolveSessionKey(params);
      if (!key) return null;
      const queue = pendingSemanticAssembles.get(key) || [];
      const messages = Array.isArray(params.messages) ? params.messages : [];
      const messageCount = messages.length;
      const countMatches = queue
        .map((candidate, index) => ({ candidate, index }))
        .filter(({ candidate }) => candidate?.expectedMessageCount === messageCount);
      const projection = projectionFingerprints(messages);
      const exactSignature = projectionSignatureFromFingerprints(
        projection.map((item) => item.exact),
      );
      const compatibleSignature = projectionSignatureFromFingerprints(
        projection.map((item) => item.compatible),
      );
      const exactMatches = countMatches.filter(({ candidate }) => (
        candidate?.exactProjectionSignature === exactSignature
      ));
      const lastUserIndex = messages.findLastIndex((message) => message?.role === "user");
      const compatibleMatches = countMatches.filter(({ candidate }) => {
        if (candidate?.compatibleProjectionSignature !== compatibleSignature) return false;
        const candidateExact = candidate?.exactProjectionFingerprints;
        const candidateCompatible = candidate?.compatibleProjectionFingerprints;
        if (
          !Array.isArray(candidateExact)
          || !Array.isArray(candidateCompatible)
          || candidateExact.length !== projection.length
        ) return false;
        const differing = projection
          .map((item, index) => item.exact === candidateExact[index] ? -1 : index)
          .filter((index) => index >= 0);
        if (differing.length !== 1 || differing[0] !== lastUserIndex) return false;
        const current = messages[lastUserIndex];
        if (projection[lastUserIndex].compatible !== candidateCompatible[lastUserIndex]) {
          return false;
        }
        // OpenClaw removes its private transcript marker before assemble. The
        // remaining safe discriminator is the active user's stable runtime
        // identity; compatibleProjectionFingerprint already proves every
        // non-content field (including this identity) matches the candidate.
        return [
          current?.id,
          current?.messageId,
          current?.message_id,
          current?.entryId,
          current?.entry_id,
          current?.timestamp,
        ].some((value) => (
          (typeof value === "string" && value.trim())
          || (typeof value === "number" && Number.isFinite(value))
        ));
      });
      const matches = exactMatches.length ? exactMatches : compatibleMatches;
      const logicalKeys = new Set(matches.map(({ candidate }) => [
        candidate?.semanticTurnId,
        candidate?.generation,
        candidate?.semanticTurnStartMessageCount,
        candidate?.semanticTurnSourceNamespace,
      ].join("\0")));
      const selected = matches.length && logicalKeys.size === 1 ? matches[0] : null;
      const state = selected ? queue.splice(selected.index, 1)[0] : null;
      if (queue.length) pendingSemanticAssembles.set(key, queue);
      else pendingSemanticAssembles.delete(key);
      if (!state) return null;
      const start = normalizedMessageCount(
        state.semanticTurnStartMessageCount,
        Number.MAX_SAFE_INTEGER,
      );
      return start <= messageCount ? state : null;
    },
    clear(params = {}) {
      const key = resolveSessionKey(params);
      if (!key) return;
      const previous = semanticTurns.get(key);
      semanticTurns.delete(key);
      pendingSemanticAssembles.delete(key);
      return previous;
    },
    clearAll() {
      semanticTurns.clear();
      pendingSemanticAssembles.clear();
    },
  };
}

export function attachOgmemSource(messages, params = {}, enabled = false) {
  if (!Array.isArray(messages)) return [];
  if (!enabled) return messages;
  const turnId = firstNonEmptyString(
    params?.turnId,
    params?.turn_id,
    params?.runtimeTurnId,
  );
  const semanticTurnId = firstNonEmptyString(params?.semanticTurnId);
  const semanticStart = normalizedMessageCount(
    params?.semanticTurnStartMessageCount,
    messages.length,
  );
  const semanticNamespace = firstNonEmptyString(params?.semanticTurnSourceNamespace);
  const canSynthesizeSemanticIds = Boolean(
    semanticTurnId
      && semanticNamespace
      && params?.semanticTurnAppendOnlyVerified === true
      && semanticStart <= messages.length,
  );
  return messages.map((message, index) => {
    if (!message || typeof message !== "object" || Array.isArray(message)) return message;
    const { _ogmem_source: _untrustedSource, ...cleanMessage } = message;
    const semanticIndex = index - semanticStart;
    if (canSynthesizeSemanticIds && semanticIndex >= 0) {
      return {
        ...cleanMessage,
        _ogmem_source: {
          source_message_id: `${semanticNamespace}-${semanticIndex}`,
          turn_id: semanticTurnId,
          semantic_turn_attested: true,
        },
      };
    }
    const sourceMessageId = firstNonEmptyString(
      message.id,
      message.messageId,
      message.message_id,
      message.entryId,
      message.entry_id,
    );
    const sourceTurnId = firstNonEmptyString(
      turnId,
    );
    if (!sourceMessageId && !sourceTurnId) return cleanMessage;
    return {
      ...cleanMessage,
      _ogmem_source: {
        ...(sourceMessageId ? { source_message_id: sourceMessageId } : {}),
        ...(sourceTurnId ? { turn_id: sourceTurnId } : {}),
      },
    };
  });
}

function withOgmemSourceParams(params = {}, enabled = false) {
  if (!enabled) return params;
  const result = { ...params };
  if (Array.isArray(params.messages)) {
    result.messages = attachOgmemSource(params.messages, params, true);
  }
  if (params.message && typeof params.message === "object") {
    result.message = attachOgmemSource([params.message], params, true)[0];
  }
  return result;
}

export async function loadRuntimeCompactionDelegate() {
  for (const specifier of ["openclaw/plugin-sdk", "openclaw/plugin-sdk/core"]) {
    try {
      const mod = await import(specifier);
      if (typeof mod.delegateCompactionToRuntime === "function") {
        return mod.delegateCompactionToRuntime;
      }
    } catch {
      // The plugin can still run its preflight JS path when the runtime SDK is absent.
    }
  }
  return null;
}

function buildCompactionParams(params, cfg) {
  return {
    ...withOgmemSourceParams(params, cfg.toolResultExternalizationEnabled),
    accountId: params?.accountId || cfg.accountId,
    userId: params?.userId || cfg.userId,
    agentId: params?.agentId || cfg.agentId,
    summaryMaxChars: cfg.summaryMaxChars,
    shortTermIndexMode: cfg.shortTermIndexMode,
  };
}

// OpenClaw quarantines the engine for the whole process if compact rejects.
// Report backend failures as failed operations without replaying the write.
function compactionFailure(method, result, reason) {
  const { code, component } = result?.error_detail ?? {};
  const errorDetail = typeof code === "string" && code
    ? { code, ...(typeof component === "string" ? { component } : {}) }
    : null;
  const detail = reason || errorDetail?.code || result?.error_code || result?.error_type
    || (result?.httpStatus ? `HTTP ${result.httpStatus}` : result?.status)
    || result?.request_status || "invalid response";
  return {
    ...writeReceiptSummary(result ?? {}),
    ...(errorDetail ? { error_detail: errorDetail } : {}),
    ...(result?.httpStatus != null ? { httpStatus: result.httpStatus } : {}),
    ...(typeof result?.retryable === "boolean" ? { retryable: result.retryable } : {}),
    ok: false,
    compacted: false,
    reason: `og-memory ${method} failed: ${detail}`,
  };
}

function compactionTransportFailed(result) {
  return !result || typeof result !== "object" || Array.isArray(result)
    || result.error || result.httpStatus >= 400 || result.status === "transport_error";
}

export async function prepareCompactionWithTransport({ call, params }) {
  params.abortSignal?.throwIfAborted();
  const result = await call("prepare_compaction", params);
  params.abortSignal?.throwIfAborted();
  return result;
}

export async function delegateCompactionToRuntimeOrThrow({
  params,
  runtimeDelegate,
  loadDelegate = loadRuntimeCompactionDelegate,
}) {
  const delegate = runtimeDelegate ?? (await loadDelegate());
  if (typeof delegate === "function") {
    const result = await delegate(params);
    if (!result) {
      throw new Error("delegateCompactionToRuntime failed: empty runtime response");
    }
    return result;
  }
  throw new Error("delegateCompactionToRuntime unavailable");
}

export async function runCompactControlFlow({
  cfg,
  params,
  call,
  runtimeDelegate,
  loadDelegate = loadRuntimeCompactionDelegate,
  persistTakeoverCompactionBoundary = appendTakeoverCompactionBoundary,
}) {
  const enhancedParams = buildCompactionParams(params, cfg);
  const prepared = await prepareCompactionWithTransport({ call, params: enhancedParams });

  const extractionPending = prepared?.reason === "agent_extraction_pending";
  if (compactionTransportFailed(prepared) || (prepared.ok !== true && !extractionPending)) {
    return compactionFailure("prepare_compaction", prepared);
  }
  if (!cfg.compactTakeoverEnabled || extractionPending) {
    return delegateCompactionToRuntimeOrThrow({
      params,
      runtimeDelegate,
      loadDelegate,
    });
  }
  if (!prepared.prepareToken) {
    return compactionFailure("prepare_compaction", prepared, "missing prepare token");
  }

  const successfulResult = await call("compact", {
    ...enhancedParams,
    prepareToken: prepared.prepareToken,
  });
  params.abortSignal?.throwIfAborted();
  const degraded = degradedWriteSettled(successfulResult);
  if (!degraded && (compactionTransportFailed(successfulResult) || successfulResult.ok !== true)) {
    return compactionFailure("compact", successfulResult);
  }
  const summary = successfulResult.result?.summary;
  if (successfulResult.compacted && degraded && (typeof summary !== "string" || !summary.trim())) {
    return delegateCompactionToRuntimeOrThrow({ params, runtimeDelegate, loadDelegate });
  }
  if ((successfulResult.ok || degraded) && successfulResult.compacted) {
    try {
      const boundary = await persistTakeoverCompactionBoundary({
        sessionFile: params?.sessionFile,
        summary: successfulResult.result?.summary,
        tokensBefore: successfulResult.result?.tokensBefore,
        details: successfulResult.result?.details,
        params,
        upstreamFirstKeptEntryId: successfulResult.result?.firstKeptEntryId,
      });
      if (!boundary?.firstKeptEntryId || !boundary?.compactionEntryId) {
        throw new Error("Compaction boundary persistence was not confirmed");
      }
      successfulResult.result = {
        ...(successfulResult.result ?? {}),
        firstKeptEntryId: boundary.firstKeptEntryId,
      };
    } catch (error) {
      console.error("[og-memory] takeover compaction boundary failed:", error);
      return {
        ok: false,
        compacted: false,
        reason: `oGMemory backend compact completed; local compaction boundary failed: ${error.message}`,
      };
    }
  }
  return degraded && successfulResult.compacted ? { ...successfulResult, ok: true } : successfulResult;
}

export function buildLayeredComposeMessages(result, fallbackMessages = []) {
  const layeredMessages = [];
  if (result?.identityContext) {
    layeredMessages.push({
      role: "user",
      content: `[User Profile - background, identity, preferences, and stable traits]\n${result.identityContext}`,
    });
  }
  if (result?.episodicContext) {
    layeredMessages.push({
      role: "user",
      content: `[Episodic Memory - past conversations, events, and experiences]\n${result.episodicContext}`,
    });
  }
  layeredMessages.push(
    ...(result?.messages ?? fallbackMessages ?? []).filter((message) => !message?._ogmem),
  );
  if (result?.sessionContext) {
    layeredMessages.push({
      role: "user",
      content: `[Current Session - recent messages and context from this conversation]\n${result.sessionContext}`,
    });
  }
  if (result?.retrievedEvidence) {
    layeredMessages.push({
      role: "user",
      content: `[Retrieved Memories - relevant facts recalled from long-term memory]\n${result.retrievedEvidence}`,
    });
  }
  return layeredMessages;
}

export function stripPrivateOgmemSource(messages, enabled = false) {
  if (!Array.isArray(messages) || !enabled) return messages;
  return messages.map((message) => {
    if (!message || typeof message !== "object" || Array.isArray(message)) return message;
    if (!Object.hasOwn(message, "_ogmem_source")) return message;
    const { _ogmem_source: _privateSource, ...publicMessage } = message;
    return publicMessage;
  });
}

export function toolResultModelTextChars(result) {
  const content = Array.isArray(result?.content) ? result.content : [];
  return content.reduce((total, block) => (
    block?.type === "text" && typeof block.text === "string"
      ? total + block.text.length
      : total
  ), 0);
}

export function createFirstViewToolResultMiddleware({
  cfg,
  call,
  rankingPromptForSession = () => "",
  sessionContextForSession = () => ({}),
  soleActiveSessionContext = () => ({}),
  logger = console,
}) {
  return async (event, context = {}) => {
    if (
      !cfg.toolResultExternalizationEnabled
      || !cfg.toolResultFirstViewExternalizationEnabled
      || toolResultModelTextChars(event?.result) < cfg.toolResultFirstViewMinChars
    ) {
      return undefined;
    }
    // OpenClaw 2026.6.10 constructs the middleware runner with only
    // `{ runtime: "openclaw" }`; the trusted session identity is carried by
    // the host-produced event.threadId. Keep the richer context fields first
    // for forward compatibility, then use that real runtime shape.
    const contextSessionId = firstNonEmptyString(
      context.sessionId,
      context.sessionKey,
    );
    const eventSessionId = firstNonEmptyString(event?.threadId);
    if (
      contextSessionId
      && eventSessionId
      && contextSessionId !== eventSessionId
    ) {
      logger.warn?.(
        "og-memory: first-view externalization skipped because trusted "
          + "session identities conflict",
      );
      return undefined;
    }
    let sessionId = firstNonEmptyString(contextSessionId, eventSessionId);
    let trustedSession = sessionId
      ? sessionContextForSession(sessionId) || {}
      : soleActiveSessionContext() || {};
    if (!sessionId) sessionId = firstNonEmptyString(trustedSession.sessionId);
    if (trustedSession.ambiguous === true) {
      logger.warn?.(
        "og-memory: first-view externalization skipped because trusted "
          + "session owner identity is ambiguous",
      );
      return undefined;
    }
    if (trustedSession.stale === true) {
      logger.warn?.(
        "og-memory: first-view externalization skipped because trusted "
          + "session Turn identity is stale",
      );
      return undefined;
    }
    const runtimeAgentId = firstNonEmptyString(context.agentId);
    if (
      runtimeAgentId
      && trustedSession.agentId
      && runtimeAgentId !== trustedSession.agentId
    ) {
      logger.warn?.(
        "og-memory: first-view externalization skipped because trusted "
          + "agent identities conflict",
      );
      return undefined;
    }
    const turnId = firstNonEmptyString(
      event?.turnId,
      context.runId,
      trustedSession.adapterTurnNonce,
    );
    const toolCallId = firstNonEmptyString(event?.toolCallId);
    const toolName = firstNonEmptyString(event?.toolName);
    if (!sessionId || !turnId || !toolCallId || !toolName) {
      logger.warn?.(
        "og-memory: first-view externalization skipped because trusted "
          + "session/turn/tool identity is incomplete",
      );
      return undefined;
    }

    const response = await call("govern_first_view_tool_result", {
      sessionId,
      adapterId: "openclaw",
      turnId,
      toolCallId,
      toolName,
      content: event.result.content,
      rankingPrompt: firstNonEmptyString(
        trustedSession.rankingPrompt,
        rankingPromptForSession(sessionId),
      ),
      userId: firstNonEmptyString(trustedSession.userId, cfg.userId),
      accountId: firstNonEmptyString(trustedSession.accountId, cfg.accountId),
      agentId: firstNonEmptyString(
        runtimeAgentId,
        trustedSession.agentId,
        cfg.agentId,
      ),
    });
    if (
      !response
      || response.ok === false
      || Number(response.externalized || 0) < 1
      || !Array.isArray(response.content)
    ) {
      if (response?.ok === false || Number(response?.failed || 0) > 0) {
        logger.warn?.(
          "og-memory: first-view externalization failed open; using raw tool result",
        );
      }
      return undefined;
    }
    return {
      result: {
        ...event.result,
        content: response.content,
      },
    };
  };
}

const ARTIFACT_RECALL_TOOL_NAMES = new Set([
  "list_tool_result_artifacts",
  "read_tool_result_artifact",
  "search_tool_result_artifacts",
  "ogmemory__list_tool_result_artifacts",
  "ogmemory__read_tool_result_artifact",
  "ogmemory__search_tool_result_artifacts",
]);

export function bindTrustedArtifactRecallSession(toolName, params, sessionId) {
  if (!ARTIFACT_RECALL_TOOL_NAMES.has(String(toolName || ""))) return null;
  const trustedSessionId = firstNonEmptyString(sessionId);
  if (!trustedSessionId) return null;
  const source = params && typeof params === "object" && !Array.isArray(params)
    ? params
    : {};
  const { sessionId: _untrustedCamelSessionId, ...rest } = source;
  return {
    ...rest,
    session_id: trustedSessionId,
  };
}

// ---------------------------------------------------------------------------
// Plugin entry
// ---------------------------------------------------------------------------

export default {
  id: "og-memory-context-engine",
  name: "oG-Memory Context Engine",
  description: "oG-Memory integration: semantic search with hierarchical retrieval",
  kind: "context-engine",

  register(api) {
    const cfg = resolveConfig(api.pluginConfig);
    const isLocal = cfg.mode === "local";

    api.logger.info(
      `og-memory: mode=${isLocal ? "local" : "remote"}, url=${cfg.memoryApiBaseUrl}`,
    );
    if (
      cfg.toolResultExternalizationEnabled
      && cfg.toolResultFirstViewExternalizationEnabled
    ) {
      api.logger.info(
        "og-memory: first-view Turn state="
          + `${cfg.authApiKey ? "hmac" : "memory-only"}, dir_sha256=`
          + createHash("sha256")
            .update(String(cfg.toolResultFirstViewStateDir || ""))
            .digest("hex")
            .slice(0, 16),
      );
    }

    // =======================================================================
    // Service lifecycle — start/stop AGFS + ContextEngine
    // =======================================================================

    let agfsProcess = null;
    let ceProcess = null;

    api.registerService({
      id: "contextengine-backend",
      start: async () => {
        if (!isLocal) {
          // Remote mode: just verify connectivity
          api.logger.info("og-memory: remote mode — verifying service connectivity...");
          const healthUrl = cfg.memoryApiBaseUrl
            ? `${cfg.memoryApiBaseUrl}/api/v1/health`
            : `http://127.0.0.1:${cfg.contextEnginePort}/api/v1/health`;
          const ceOk = await quickHealthCheck(
            healthUrl,
            5000,
          );
          if (!ceOk) {
            throw new Error(
              `Cannot reach ContextEngine at ${cfg.memoryApiBaseUrl || `http://127.0.0.1:${cfg.contextEnginePort}`}. ` +
              `Ensure the server is running, or switch to mode=local.`,
            );
          }
          api.logger.info("og-memory: remote services verified ✓");
          return;
        }

        // --- Local mode: spawn AGFS then ContextEngine ---

        // Check if AGFS server dir exists
        if (!existsSync(cfg.agfsServerDir)) {
          throw new Error(
            `AGFS server directory not found: ${cfg.agfsServerDir}\n` +
            `  Set agfsServerDir in plugin config or AGFS_SERVER_DIR env var.\n` +
            `  Or check that the agfs/ directory exists in the project.`,
          );
        }

        // 1. Start AGFS
        const agfsPort = await prepareLocalPort(
          cfg.agfsPort,
          (p) => `http://127.0.0.1:${p}/`,
          api.logger,
        );
        api.logger.info(`agfs: spawning on :${agfsPort} (dir: ${cfg.agfsServerDir})`);
        agfsProcess = spawnAgfs({ ...cfg, agfsPort }, api.logger);

        try {
          await waitForHealthOrExit(
            `http://127.0.0.1:${agfsPort}/`,
            cfg.startupTimeoutMs,
            500,
            agfsProcess,
            true, // AGFS returns 404 for / — accept any HTTP response
          );
          api.logger.info(`agfs: ready (port ${agfsPort}, pid ${agfsProcess.pid})`);
        } catch (err) {
          agfsProcess.kill("SIGTERM");
          agfsProcess = null;
          throw new Error(`AGFS failed to start: ${err.message}`);
        }

        // 2. Start ContextEngine
        const cePort = await prepareLocalPort(
          cfg.contextEnginePort,
          (p) => `http://127.0.0.1:${p}/api/v1/health`,
          api.logger,
        );
        const ceCfg = { ...cfg, agfsPort, contextEnginePort: cePort };
        api.logger.info(`ce: spawning on :${cePort} (root: ${cfg.projectRoot})`);
        ceProcess = spawnContextEngine(ceCfg, api.logger);

        try {
          await waitForHealthOrExit(
            `http://127.0.0.1:${cePort}/api/v1/health`,
            cfg.startupTimeoutMs,
            500,
            ceProcess,
          );
          api.logger.info(`ce: ready (port ${cePort}, pid ${ceProcess.pid})`);
        } catch (err) {
          ceProcess.kill("SIGTERM");
          ceProcess = null;
          agfsProcess.kill("SIGTERM");
          agfsProcess = null;
          throw new Error(`ContextEngine failed to start: ${err.message}`);
        }

        // Update port in config if auto-selected
        if (agfsPort !== cfg.agfsPort) cfg.agfsPort = agfsPort;
        if (cePort !== cfg.contextEnginePort) {
          cfg.contextEnginePort = cePort;
          cfg.memoryApiBaseUrl = `http://127.0.0.1:${cePort}`;
        }

        api.logger.info("og-memory: all services ready ✓");
      },

      stop: () => {
        if (ceProcess) {
          ceProcess.kill("SIGTERM");
          api.logger.info(`ce: stopped (pid ${ceProcess.pid})`);
          ceProcess = null;
        }
        if (agfsProcess) {
          agfsProcess.kill("SIGTERM");
          api.logger.info(`agfs: stopped (pid ${agfsProcess.pid})`);
          agfsProcess = null;
        }
        api.logger.info("og-memory: services stopped");
      },
    });

    // =======================================================================
    // Transport helpers
    // =======================================================================

    const ogmemUrl = cfg.memoryApiBaseUrl || (isLocal ? `http://127.0.0.1:${cfg.contextEnginePort}` : "");

    const authCfg = {
      authApiKey: cfg.authApiKey,
      authAccountId: cfg.authAccountId,
    };

    function call(method, params) {
      return callHttp(ogmemUrl, method, params, {
        ...authCfg,
        structuredFailures: method === "prepare_compaction" || method === "compact",
      });
    }

    function callAsync(method, params, requestTimeoutMs) {
      return callHttp(ogmemUrl, method, params, {
        ...authCfg,
        structuredFailures: true,
        requestTimeoutMs,
      });
    }

    function deleteSession(params) {
      return deleteSessionHttp(
        ogmemUrl,
        params.sessionId,
        params,
        authCfg,
      );
    }

    // OpenClaw 2026.6.10 can register the context engine and the agent
    // tool-result middleware through separate plugin registry passes. Keep
    // their small trusted identity ledger process-global so assemble and the
    // post-tool middleware see the same active user-message Turn.
    const firstViewSessionContexts = sharedFirstViewSessionContexts();
    const firstViewDiskStateEnabled = Boolean(
      cfg.authApiKey
      && cfg.toolResultFirstViewStateDir,
    );
    const firstViewBucketFromState = (state) => ({
      leases: new Map(
        Array.isArray(state?.leases)
          ? state.leases
            .filter((value) => (
              value
              && typeof value.leaseKey === "string"
              && value.leaseKey
            ))
            .map((value) => [value.leaseKey, value])
          : [],
      ),
    });
    const firstViewStateFromBucket = (sessionKey, bucket) => ({
      schema_version: 1,
      session_id: sessionKey,
      session_sha256: createHash("sha256")
        .update(String(sessionKey))
        .digest("hex"),
      leases: [...bucket.leases.entries()].map(([leaseKey, value]) => ({
        ...value,
        leaseKey,
      })),
    });
    const loadFirstViewDiskBucket = (sessionKey) => {
      if (!firstViewDiskStateEnabled || !sessionKey) return null;
      const path = firstViewStatePath(cfg.toolResultFirstViewStateDir, sessionKey);
      const state = readFirstViewDiskState(path, sessionKey, cfg.authApiKey);
      return state ? firstViewBucketFromState(state) : null;
    };
    const mutateFirstViewDiskBucket = (sessionKey, operation) => {
      if (!firstViewDiskStateEnabled || !sessionKey) return null;
      const path = firstViewStatePath(cfg.toolResultFirstViewStateDir, sessionKey);
      return withFirstViewStateLock(path, () => {
        const current = readFirstViewDiskState(path, sessionKey, cfg.authApiKey);
        const bucket = current
          ? firstViewBucketFromState(current)
          : { leases: new Map() };
        const result = operation(bucket);
        if (!bucket.leases.size) {
          try {
            unlinkSync(path);
          } catch (error) {
            if (error?.code !== "ENOENT") throw error;
          }
        } else {
          writeFirstViewDiskState(
            path,
            firstViewStateFromBucket(sessionKey, bucket),
            cfg.authApiKey,
          );
        }
        return { bucket, result };
      });
    };
    const sessionOwnerIdentity = (params = {}) => ({
      accountId: firstNonEmptyString(params?.accountId, cfg.accountId),
      userId: firstNonEmptyString(params?.userId, cfg.userId),
      agentId: firstNonEmptyString(params?.agentId, cfg.agentId),
    });
    const sessionOwnerKey = (identity) => createHash("sha256")
      .update([
        identity.accountId,
        identity.userId,
        identity.agentId,
      ].join("\0"))
      .digest("hex");
    const touchFirstViewSessionBucket = (sessionKey, bucket) => {
      firstViewSessionContexts.delete(sessionKey);
      firstViewSessionContexts.set(sessionKey, bucket);
      while (firstViewSessionContexts.size > 1024) {
        firstViewSessionContexts.delete(firstViewSessionContexts.keys().next().value);
      }
    };
    const rememberFirstViewSessionContext = (
      sessionKey,
      params = {},
      leaseKey = "",
    ) => {
      if (
        !sessionKey
        || !leaseKey
        || !cfg.toolResultExternalizationEnabled
        || !cfg.toolResultFirstViewExternalizationEnabled
      ) return null;
      const now = Date.now();
      const identity = sessionOwnerIdentity(params);
      const ownerKey = sessionOwnerKey(identity);
      const mutate = (bucket) => {
        const previous = bucket.leases.get(leaseKey);
        if (previous) {
          if (previous.ownerKey !== ownerKey) previous.ambiguous = true;
          if (
            !Number.isFinite(previous.lastActiveAt)
            || now - previous.lastActiveAt > FIRST_VIEW_ACTIVE_TURN_MAX_AGE_MS
          ) {
            // Without a host Turn id it is unsafe to replace an expired lease:
            // a delayed afterTurn for the old Turn could otherwise delete the
            // newly armed identity. Stay fail-open until that lifecycle closes.
            previous.stale = true;
          } else if (!previous.ambiguous) {
            previous.rankingPrompt = typeof params?.prompt === "string"
              ? params.prompt.slice(0, 32_768)
              : previous.rankingPrompt;
            previous.lastActiveAt = now;
          }
        } else {
          bucket.leases.set(leaseKey, {
            rankingPrompt: typeof params?.prompt === "string"
              ? params.prompt.slice(0, 32_768)
              : "",
            ...identity,
            ownerKey,
            adapterTurnNonce: firstNonEmptyString(
              params?.turnId,
              params?.runtimeContext?.currentMessageId == null
                ? ""
                : String(params.runtimeContext.currentMessageId),
              `ogmfv-host-${randomUUID()}`,
            ),
            lastActiveAt: now,
            stale: false,
            ambiguous: false,
          });
        }
        return { leaseKey, ownerKey };
      };
      try {
        if (firstViewDiskStateEnabled) {
          const persisted = mutateFirstViewDiskBucket(sessionKey, mutate);
          touchFirstViewSessionBucket(sessionKey, persisted.bucket);
          return persisted.result;
        }
        const bucket = firstViewSessionContexts.get(sessionKey) || { leases: new Map() };
        const result = mutate(bucket);
        touchFirstViewSessionBucket(sessionKey, bucket);
        return result;
      } catch (error) {
        api.logger.warn?.(
          `og-memory: first-view Turn state failed open during assemble: ${error.message}`,
        );
        return null;
      }
    };
    const projectFirstViewBucket = (bucket) => {
      if (!bucket || !(bucket.leases instanceof Map)) return {};
      const now = Date.now();
      for (const value of bucket.leases.values()) {
        if (
          !Number.isFinite(value?.lastActiveAt)
          || now - value.lastActiveAt > FIRST_VIEW_ACTIVE_TURN_MAX_AGE_MS
        ) {
          value.stale = true;
        }
      }
      if (bucket.leases.size !== 1) return { ambiguous: true };
      const value = bucket.leases.values().next().value;
      if (value.stale === true) return { stale: true };
      if (value.ambiguous === true) return { ambiguous: true };
      return value;
    };
    const firstViewSessionContext = (sessionKey) => {
      let bucket;
      try {
        bucket = firstViewDiskStateEnabled
          ? loadFirstViewDiskBucket(sessionKey)
          : firstViewSessionContexts.get(sessionKey);
      } catch (error) {
        api.logger.warn?.(
          `og-memory: first-view Turn state failed open during middleware: ${error.message}`,
        );
        return {};
      }
      if (bucket) touchFirstViewSessionBucket(sessionKey, bucket);
      const projected = projectFirstViewBucket(bucket);
      return projected && !projected.ambiguous && !projected.stale
        ? { ...projected, sessionId: sessionKey }
        : projected;
    };
    const soleActiveFirstViewSessionContext = () => {
      if (!firstViewDiskStateEnabled) return {};
      try {
        const directory = secureFirstViewStateDirectory(
          cfg.toolResultFirstViewStateDir,
        );
        const candidates = [];
        for (const name of readdirSync(directory)) {
          if (!/^[a-f0-9]{64}\.json$/u.test(name)) continue;
          const state = readUnknownFirstViewDiskState(
            join(directory, name),
            cfg.authApiKey,
          );
          const projected = projectFirstViewBucket(
            firstViewBucketFromState(state),
          );
          if (projected.ambiguous || projected.stale) continue;
          if (projected.adapterTurnNonce) {
            candidates.push({ ...projected, sessionId: state.session_id });
          }
        }
        if (candidates.length === 1) return candidates[0];
        return candidates.length > 1 ? { ambiguous: true } : {};
      } catch (error) {
        api.logger.warn?.(
          `og-memory: first-view active Turn discovery failed open: ${error.message}`,
        );
        return {};
      }
    };
    const clearFirstViewSessionContext = (sessionKey, leaseKey) => {
      if (!sessionKey || !leaseKey) return;
      try {
        if (firstViewDiskStateEnabled) {
          const persisted = mutateFirstViewDiskBucket(sessionKey, (bucket) => {
            bucket.leases.delete(leaseKey);
          });
          if (persisted.bucket.leases.size) {
            touchFirstViewSessionBucket(sessionKey, persisted.bucket);
          } else {
            firstViewSessionContexts.delete(sessionKey);
          }
          return;
        }
        const bucket = firstViewSessionContexts.get(sessionKey);
        if (!bucket || !(bucket.leases instanceof Map)) return;
        bucket.leases.delete(leaseKey);
        if (!bucket.leases.size) {
          firstViewSessionContexts.delete(sessionKey);
          return;
        }
        touchFirstViewSessionBucket(sessionKey, bucket);
      } catch (error) {
        firstViewSessionContexts.delete(sessionKey);
        api.logger.warn?.(
          `og-memory: first-view Turn state cleanup failed open: ${error.message}`,
        );
      }
    };

    if (
      cfg.toolResultExternalizationEnabled
      && cfg.toolResultFirstViewExternalizationEnabled
    ) {
      if (typeof api.registerAgentToolResultMiddleware !== "function") {
        api.logger.warn?.(
          "og-memory: OpenClaw host lacks agent tool-result middleware; "
            + "first-view externalization is unavailable",
        );
      } else {
        api.registerAgentToolResultMiddleware(
          createFirstViewToolResultMiddleware({
            cfg,
            call: callAsync,
            rankingPromptForSession: (sessionId) => (
              firstViewSessionContext(sessionId)?.rankingPrompt || ""
            ),
            sessionContextForSession: (sessionId) => (
              firstViewSessionContext(sessionId)
            ),
            soleActiveSessionContext: soleActiveFirstViewSessionContext,
            logger: api.logger,
          }),
          { runtimes: ["openclaw"] },
        );
      }
    }

    function isHeartbeatContextRun(params) {
      if (params?.isHeartbeat) return true;
      return isOpenClawHeartbeatMessage(params?.message);
    }

    function withoutHeartbeatTurns(messages, prePromptMessageCount) {
      const prefixCount = Number.isInteger(prePromptMessageCount)
        ? Math.max(0, Math.min(prePromptMessageCount, messages.length))
        : 0;
      const filtered = messages.slice(0, prefixCount);
      let skippingHeartbeatTurn = false;
      for (let index = prefixCount; index < messages.length; index += 1) {
        const message = messages[index];
        if (message?.role === "user") {
          skippingHeartbeatTurn = isOpenClawHeartbeatMessage(message);
        }
        if (!skippingHeartbeatTurn) filtered.push(message);
      }
      return { messages: filtered, prefixCount };
    }

    // =======================================================================
    // Context engine registration
    // =======================================================================

    const sessions = new Map();
    // A reset can leave retries owned by another engine. Do not keep that engine alive.
    const detachedRetries = new Set();
    function pruneDetachedRetries(deleted) {
      const owner = deleted && sessionOwnerKey(sessionOwnerIdentity(deleted));
      for (const ref of detachedRetries) {
        const registration = ref.deref();
        if (!registration) detachedRetries.delete(ref);
        else if (deleted && registration.sessionKey === deleted.sessionId) {
          const { queue } = registration;
          for (let i = queue.length - 1; i >= 0; i--) {
            if (sessionOwnerKey(sessionOwnerIdentity(queue[i].params)) === owner) queue.splice(i, 1);
          }
          if (!queue.length) registration.release();
        }
      }
    }
    const sessionFor = (sessionId) => {
      if (!sessions.has(sessionId)) sessions.set(sessionId, { registrations: new Set(), nextSequence: 0 });
      return sessions.get(sessionId);
    };
    // Keep missing identity distinct from an explicit agent equal to the default.
    const agentAliases = createSessionAgentResolver("");
    const sessionAgents = {
      ...agentAliases,
      resolve: (params, ctx) => agentAliases.resolve(params, ctx) || cfg.agentId,
    };
    const withSessionAgent = (params) => ({
      ...params,
      agentId: sessionAgents.resolve(params),
    });
    registerOpenClawTraceHooks(api, cfg, { sessionAgents });

    if (cfg.toolResultExternalizationEnabled) {
      api.on("before_tool_call", (event, ctx) => {
        const toolName = event?.toolName || ctx?.toolName || "";
        if (!ARTIFACT_RECALL_TOOL_NAMES.has(String(toolName))) return;
        const trustedSessionId = firstNonEmptyString(ctx?.sessionId);
        if (!trustedSessionId) {
          return {
            block: true,
            blockReason: "oGMemory Artifact recall requires a trusted OpenClaw session ID",
          };
        }
        return {
          params: bindTrustedArtifactRecallSession(
            toolName,
            event?.params,
            trustedSessionId,
          ),
        };
      });
    }

    // Different engine instances can drain the same host outbox.
    const afterTurnFlushChains = new Map();
    const serializeAfterTurnFlush = (sessionKey, operation) => {
      const previous = afterTurnFlushChains.get(sessionKey) || Promise.resolve();
      const run = previous.then(operation, operation);
      const tail = run.catch(() => null);
      afterTurnFlushChains.set(sessionKey, tail);
      void tail.then(() => {
        if (afterTurnFlushChains.get(sessionKey) === tail) {
          afterTurnFlushChains.delete(sessionKey);
        }
      });
      return run;
    };
    // The host drains pending commits before starting the next turn. Keep the
    // reset boundary open for that drain, even when dispose already succeeded.
    let lifecycle;
    const pendingDeletions = new Map();
    const boundaryStore = () => lifecycle ??= api.runtime.state.openKeyedStoreV2({
      namespace: "session-boundaries", retention: "retained",
    });
    function boundary(params, deleting = false) {
      if (!params.sessionId || !api.runtime?.state?.openKeyedStoreV2) return;
      const identity = sessionOwnerIdentity(params);
      const key = createHash("sha256").update(sessionOwnerKey(identity)).update(params.sessionId).digest("hex");
      // Opening the store can itself fail. Never let that prevent a backend DELETE.
      if (!deleting && !pendingDeletions.has(key) &&
          (!boundaryStore()?.register || !lifecycle.delete)) return;
      async function mark(value) {
        try {
          await boundaryStore().register(key, value);
          pendingDeletions.delete(key);
        } catch (err) {
          if (!value.deleting && !value.deleted) throw err;
          pendingDeletions.set(key, value);
          console.error(`[og-memory] deletion protected in memory only, sessionId=${params.sessionId}: ${err.message}`);
        }
      }
      return {
        async read() {
          const pending = pendingDeletions.get(key);
          if (!pending) return boundaryStore().lookup(key);
          await mark(pending);
          return pending;
        },
        mark,
        clear: () => boundaryStore().delete(key),
        target: { ...identity, sessionId: params.sessionId },
      };
    }
    const settled = result => result?.disposed && (result.flushed === true ||
      ["session_not_found", "no_pending_messages", "below_token_threshold", "no_user_messages"].includes(result.reason));
    async function finishReset(fence) {
      if (!settled(await disposeWithRetry(call, fence.target))) throw new Error("oGMemory reset still pending");
    }
    async function enterSession(params, startTurn = false) {
      const fence = boundary(params);
      if (!fence) return;
      await serializeAfterTurnFlush(params.sessionId, async () => {
        const state = await fence.read();
        if (!state) return;
        if (state.deleted || state.deleting) throw new Error("oGMemory session removed");
        if (state === "dirty" || state === "isolating") {
          // OpenClaw can still deliver commitTurn when assemble throws.
          if (startTurn && state === "dirty") await fence.mark("isolating");
          await finishReset(fence);
          if (!startTurn && state === "dirty") await fence.mark("closed");
        }
        if (startTurn || state === "isolating") await fence.clear();
      });
    }
    api.on("session_end", async (event, ctx) => {
      const sessionId = firstNonEmptyString(event?.sessionId, ctx?.sessionId);
      if (!sessionId) {
        sessionAgents.forget(event, ctx);
        return;
      }
      // Detach before waiting. A reset may immediately reuse both the key and ID.
      const session = sessionFor(sessionId);
      sessions.delete(sessionId);
      for (const registration of session.registrations) registration.detach();
      session.endingAgent = agentAliases.resolve(event, ctx);
      sessionAgents.forget(event, ctx);
      if (session.identity && session.endingAgent) session.identity.agentId = session.endingAgent;
      return serializeAfterTurnFlush(sessionId, () => endSession(sessionId, session, event?.reason));
    });

    // Run inside the session chain. Each engine keeps its own snapshots and
    // lifecycle state, but only the earliest ready write can make progress.
    async function drainSessionWrites(session, { through, cleanup = false } = {}) {
      const pending = [...session.registrations].flatMap(registration =>
        registration.queue.filter(item => item.ready && (!through || item.sequence <= through.sequence))
          .map(item => ({ registration, item })));
      pending.sort((a, b) => a.item.sequence - b.item.sequence);
      for (const { registration, item } of pending) {
        if (registration.queue[0] !== item) continue; // Replaced while awaiting an earlier write.
        const result = await registration.retry(item, cleanup);
        if (!cleanup && item === through) return result;
        if (registration.queue[0] === item) {
          if (cleanup) return result;
          // Never report the preceding turn's receipt as the caller's.
          return { ok: false, retryable: true, status: "earlier_write_pending" };
        }
      }
      if (cleanup) return { ok: true };
    }

    async function flushDetachedSession(session, reason) {
      try {
        return await drainSessionWrites(session, { cleanup: true });
      } finally {
        for (const registration of session.registrations) {
          registration.previousTurn = null;
          registration.finish(reason);
        }
      }
    }

    async function endSession(sessionId, session, reason = "unknown") {
      console.log(
        `[og-memory] session_end dispose called, sessionId=${sessionId}, reason=${reason}`,
      );
      let flushed = false;
      try {
        const result = await flushDetachedSession(session, reason);
        flushed = result.ok !== false;
        if (!flushed) console.error(`[og-memory] session_end deferred, sessionId=${sessionId}: unconfirmed write`);
      } catch (err) {
        console.error(`[og-memory] session_end flush failed, sessionId=${sessionId}: ${err.message}`);
      }
      // An admitted commit may have supplied its identity while we were waiting.
      const sessionParams = {
        sessionId,
        accountId: cfg.accountId,
        userId: cfg.userId,
        agentId: session.endingAgent || cfg.agentId,
        ...session.identity,
      };
      const fence = ["new", "reset", "deleted"].includes(reason) && boundary(sessionParams, reason === "deleted");
      const removed = { requestId: session.lastAttempt || null };
      if (fence) await fence.mark(reason === "deleted" ? { ...removed, deleting: true } : "dirty");
      let disposeResult;
      try {
        if (flushed) disposeResult = await disposeWithRetry(call, sessionParams);
        if (fence && reason !== "deleted" && settled(disposeResult)) await fence.mark("closed");
      } catch (err) {
        console.error(`[og-memory] session_end dispose failed, sessionId=${sessionId}: ${err.message}`);
      }
      try {
        if (reason === "deleted") {
          pruneDetachedRetries(sessionParams);
          const deleteResult = await deleteSessionWithRetry(deleteSession, sessionParams);
          if (fence) await fence.mark({ ...removed, deleted: true });
          return { dispose: disposeResult, sessionDelete: deleteResult };
        }
        return disposeResult;
      } catch (err) {
        console.error(
          `[og-memory] session delete cleanup failed, sessionId=${sessionId}: ${err.message}`,
        );
      }
    }

    api.registerContextEngine("og-memory-context-engine", () => {
      const readOnlyTurns = new Map();
      let readOnlyReceipts;
      const clearReadOnlyTurn = (sessionId) => {
        readOnlyTurns.get(sessionId)?.unsubscribe?.();
        readOnlyTurns.delete(sessionId);
      };
      const instanceSessionFlushers = new Map();
      // A session ID selects the current registration, but disposal owns all unreleased ones.
      const ownedRegistrations = new Set();
      const engineFirstViewLeaseId = randomUUID();
      const instanceFirstViewLeases = new Map();
      const semanticTurnTracker = createSemanticTurnTracker();
      const semanticTrackingEnabled = Boolean(
        cfg.toolResultExternalizationEnabled,
      );
      const maxPendingAfterTurnsPerSession = 8;
      const maxAfterTurnGovernanceRetries = 1;

      const resolveTurnIdentity = (params, admission = params.admission) => {
        const target = params.sessionTarget ?? params.runtimeContext?.sessionTarget;
        return {
          sessionId: firstNonEmptyString(params.sessionId, admission?.sessionId, target?.sessionId) || undefined,
          sessionKey: params.sessionKey ?? target?.sessionKey,
          agentId: firstNonEmptyString(admission?.agentId, params.agentId, target?.agentId),
        };
      };
      const normalizeTurnAnchor = (anchor) => typeof anchor?.sessionId === "string"
        ? { ...anchor, sessionId: anchor.sessionId.trim() }
        : anchor;
      const afterTurnSessionKey = (params = {}) => firstNonEmptyString(
        params.sessionId,
        params.sessionKey,
      );
      const afterTurnCheckpointKey = (params = {}) => firstNonEmptyString(
        params.semanticTurnSourceNamespace,
        params.semanticTurnId,
      );
      const afterTurnConfirmed = (result, params) => isAfterTurnAcceptOnly(params)
        ? writeSourceAccepted(result)
        : degradedWriteSettled(result) || Boolean(result && result.ok !== false
          && !["DEGRADED", "FAILED", "NEEDS_CONFIRMATION"].includes(result.request_status));
      const enqueuePendingAfterTurn = ({ sessionKey, session, queue }, snapshot) => {
        const checkpointKey = afterTurnCheckpointKey(snapshot);
        const existing = checkpointKey
          ? queue.findIndex((item) => item.checkpointKey === checkpointKey)
          : -1;
        const previousAttempts = existing >= 0
          ? Number(queue[existing]?.attempts || 0)
          : 0;
        const item = {
          sequence: session.nextSequence++,
          checkpointKey,
          ready: false,
          params: snapshot,
          attempts: previousAttempts,
          fallbackToken: "",
          receipt: existing >= 0 && JSON.stringify(queue[existing].params) === JSON.stringify(snapshot)
            ? queue[existing].receipt : null,
        };
        // A replacement belongs to the new submission's position in the chain.
        if (existing >= 0) queue.splice(existing, 1);
        queue.push(item);
        while (queue.length > maxPendingAfterTurnsPerSession) {
          queue.shift();
          console.error(
            `[og-memory] after_turn retry queue overflow for session=${sessionKey}; `
              + "dropped oldest Turn snapshot",
          );
        }
        return item;
      };
      const drainAfterTurns = async (sessionKey, queue) => {
        let lastResult = null;
        // The next snapshot may belong to a different engine.
        const attempted = queue[0];
        while (attempted && queue[0] === attempted && attempted.ready !== false) {
          attempted.attempts = Number(attempted.attempts || 0) + 1;
          const acceptOnly = isAfterTurnAcceptOnly(attempted.params);
          lastResult = !acceptOnly && attempted.receipt?.retry_action === "poll"
            ? await pollWriteRequest(ogmemUrl, attempted.params, authCfg, attempted.receipt, performance.now() + 300_000)
            : await callAsync("after_turn", attempted.params);
          if (!acceptOnly && lastResult?.retry_action === "poll") {
            attempted.receipt = lastResult;
            break;
          }
          attempted.fallbackToken = firstNonEmptyString(
            lastResult?.toolResultGovernanceFallbackToken,
            attempted.fallbackToken,
          );
          if (afterTurnConfirmed(lastResult, attempted.params)) {
            // A concurrent Turn snapshot can supersede the same semantic-turn
            // slot while this request is in flight. Never remove that newer
            // snapshot merely because the older request succeeded.
            if (queue[0] !== attempted) break;
            queue.shift();
            continue;
          }
          if (acceptOnly && lastResult?.observation_status) break;
          if (lastResult?.retryable === false) {
            if (queue[0] !== attempted) break;
            queue.shift();
            console.error(
              `[og-memory] ending after_turn Turn retry for session=${sessionKey}, `
                + `checkpoint=${attempted.checkpointKey || "unknown"}, `
                + `receipt=${JSON.stringify(writeReceiptSummary(lastResult))}`,
            );
            continue;
          }
          if (attempted.attempts > maxAfterTurnGovernanceRetries) {
            if (queue[0] !== attempted) break;
            const fallbackToken = firstNonEmptyString(
              lastResult?.toolResultGovernanceFallbackToken,
              attempted.fallbackToken,
            );
            if (fallbackToken) {
              const fallbackResult = await callAsync("after_turn", {
                ...attempted.params,
                toolResultGovernanceFallbackToken: fallbackToken,
              });
              if (queue[0] !== attempted) break;
              if (afterTurnConfirmed(fallbackResult, attempted.params)) {
                queue.shift();
                lastResult = fallbackResult;
                console.error(
                  `[og-memory] persisted original Turn snapshot after `
                    + `${maxAfterTurnGovernanceRetries} externalization retries `
                    + `for session=${sessionKey}, `
                    + `checkpoint=${attempted?.checkpointKey || "unknown"}; `
                    + "later checkpoints remain eligible for externalization",
                );
                continue;
              }
              if (acceptOnly && fallbackResult?.observation_status) {
                lastResult = fallbackResult;
                break;
              }
              queue.shift();
              lastResult = {
                ok: false,
                retryable: false,
                status: "tool_result_governance_fallback_failed",
                abandoned: true,
                abandonedCheckpoints: 1,
                attempts: attempted.attempts,
                retries: maxAfterTurnGovernanceRetries,
                lastStatus: fallbackResult?.status || "fallback_unavailable",
              };
              console.error(
                `[og-memory] original-Turn-snapshot fallback failed after `
                  + `${maxAfterTurnGovernanceRetries} externalization retries `
                  + `for session=${sessionKey}, `
                  + `checkpoint=${attempted?.checkpointKey || "unknown"}`,
              );
              continue;
            }
            queue.shift();
            const abandonedStatus = lastResult?.status || "store_unavailable";
            lastResult = {
              ok: false,
              retryable: false,
              status: "tool_result_governance_abandoned",
              abandoned: true,
              abandonedCheckpoints: 1,
              attempts: attempted.attempts,
              retries: maxAfterTurnGovernanceRetries,
              lastStatus: abandonedStatus,
            };
            console.error(
              `[og-memory] abandoning after_turn Turn snapshot after `
                + `${maxAfterTurnGovernanceRetries} retries `
                + `(${attempted.attempts} total attempts) for session=${sessionKey}, `
                + `checkpoint=${attempted?.checkpointKey || "unknown"}; `
                + "server did not authorize original-Turn-snapshot fallback",
            );
            continue;
          }
          break;
        }
        return lastResult;
      };
      const clearFirstViewLeasesForSession = (sessionKey) => {
        const leases = instanceFirstViewLeases.get(sessionKey);
        if (!leases) return;
        for (const leaseKey of leases.values()) {
          clearFirstViewSessionContext(sessionKey, leaseKey);
        }
        instanceFirstViewLeases.delete(sessionKey);
      };
      // Both session_end and engine disposal invoke this inside the shared chain.
      const flushPendingItem = async (sessionKey, queue, item) => {
        let pendingResult = null;
        // A snapshot blocked by another engine may still need its first attempt.
        const budget = maxAfterTurnGovernanceRetries + (item.attempts === 0 ? 1 : 0);
        for (let retry = 1; retry <= budget && queue[0] === item; retry += 1) {
          pendingResult = await drainAfterTurns(sessionKey, queue);
          if (pendingResult?.retryable !== true) break;
        }
        if (queue[0] !== item) return { ok: true };
        if (pendingResult?.observation_status && isAfterTurnAcceptOnly(item.params)) {
          return pendingResult;
        }
        queue.shift();
        console.error(
          `[og-memory] abandoning after_turn snapshot after cleanup exhausted its retry budget `
            + `for session=${sessionKey}; an authorized original-Turn-snapshot `
            + "fallback could not be completed",
        );
        return { ok: true };
      };
      const releaseRegistration = (sessionKey, registration) => {
        ownedRegistrations.delete(registration);
        registration.session.registrations.delete(registration);
        detachedRetries.delete(registration.retryRef);
        // A newer assemble may already own the same ID and transcript listener.
        if (instanceSessionFlushers.get(sessionKey) !== registration) return;
        semanticTurnTracker.clear({ sessionId: sessionKey });
        clearFirstViewLeasesForSession(sessionKey);
        instanceSessionFlushers.delete(sessionKey);
        clearReadOnlyTurn(sessionKey);
        if (!registration.session.registrations.size && !registration.session.identity
            && sessions.get(sessionKey) === registration.session) sessions.delete(sessionKey);
      };
      const registerInstanceSession = (sessionKey) => {
        if (!sessionKey) return;
        const session = sessionFor(sessionKey);
        const existing = instanceSessionFlushers.get(sessionKey);
        if (existing?.session === session) return existing;
        // A reset may reuse the ID while the old registration still has retries.
        const queue = [];
        const registration = {
          sessionKey, session, queue,
          retry(item, cleanup) {
            return cleanup ? flushPendingItem(sessionKey, queue, item) : drainAfterTurns(sessionKey, queue);
          },
          async flush() {
            if (registration.retryRef && queue.length) return flushDetachedSession(session);
            try {
              const through = queue.findLast(item => item.ready);
              if (through) return await drainSessionWrites(session, { through, cleanup: true });
              return { ok: true };
            } finally {
              registration.finish();
            }
          },
          finish(reason) {
            // A queued dispose may still hold this registration after DELETE.
            if (reason === "deleted") queue.length = 0;
            if (!queue.length) registration.release();
            else if (Object.hasOwn(session, "endingAgent") && !registration.retryRef) {
              pruneDetachedRetries();
              registration.retryRef = new WeakRef(registration);
              detachedRetries.add(registration.retryRef);
            }
          },
          release: () => releaseRegistration(sessionKey, registration),
          detach() {
            // Queued commits already captured their evidence. Later replays must not reuse it.
            if (instanceSessionFlushers.get(sessionKey) === registration) clearReadOnlyTurn(sessionKey);
            // Pending commits still need their original semantic generation.
            registration.previousTurn = semanticTurnTracker.clear({ sessionId: sessionKey });
            clearFirstViewLeasesForSession(sessionKey);
          },
        };
        instanceSessionFlushers.set(sessionKey, registration);
        ownedRegistrations.add(registration);
        session.registrations.add(registration);
        return registration;
      };
      const clearAllInstanceState = () => {
        semanticTurnTracker.clearAll();
        for (const sessionKey of instanceFirstViewLeases.keys()) {
          clearFirstViewLeasesForSession(sessionKey);
        }
      };

      function resolveCommitAgent(params, session) {
        if (!Object.hasOwn(session, "endingAgent")) return withSessionAgent(params);
        // A delayed commit must not rebind the next session's live aliases.
        const agentId = params.agentId || session.endingAgent || createSessionAgentResolver(cfg.agentId).resolve(params);
        return { ...params, agentId };
      }

      async function handleAfterTurn(params, { hostManaged, registration }) {
        const session = registration?.session;
        const method = hostManaged ? "commitTurn" : "afterTurn";
        const detached = session && Object.hasOwn(session, "endingAgent");
        if (!hostManaged) params = withSessionAgent(params);
        if (isHeartbeatContextRun(params)) return;
        const messages = params?.messages || [];
        const filtered = withoutHeartbeatTurns(
          messages,
          params?.prePromptMessageCount,
        );
        if (
          filtered.messages.length < messages.length
          && filtered.messages.length <= filtered.prefixCount
        ) return;
        const lifecycleParams = filtered.messages.length === messages.length
          ? params
          : {
              ...params,
              messages: filtered.messages,
              prePromptMessageCount: filtered.prefixCount,
            };
        if (!detached) clearFirstViewLeasesForSession(afterTurnSessionKey(lifecycleParams));
        // Session cleanup still needs the host identity when capture is disabled.
        const identity = {
          accountId: lifecycleParams?.accountId || cfg.accountId,
          userId: lifecycleParams?.userId || cfg.userId,
          agentId: lifecycleParams?.agentId || cfg.agentId,
        };
        if (lifecycleParams?.sessionId) {
          if (!detached) sessionAgents.retain(lifecycleParams.sessionId);
          (session ?? sessionFor(lifecycleParams.sessionId)).identity = identity;
        }
        // Only capture work is skipped; local lifecycle bookkeeping remains active.
        if (!cfg.autoCapture || !filtered.messages.length) return;
        let semanticTurn = null;
        if (semanticTrackingEnabled) {
          if (detached) {
            semanticTurn = updateSemanticTurnState(registration.previousTurn, lifecycleParams);
            registration.previousTurn = semanticTurn;
          } else {
            semanticTurn = semanticTurnTracker.update(lifecycleParams);
            semanticTurnTracker.enqueue(lifecycleParams, semanticTurn);
          }
        }
        const semanticParams = withSemanticTurnParams(
          lifecycleParams,
          semanticTurn,
          semanticTrackingEnabled,
        );
        const externalizationParams = withExternalizationSemanticTurnModeParams(
          semanticParams,
          cfg.toolResultExternalizationEnabled,
        );

        console.log(`[og-memory] ${method} called, sessionId=${lifecycleParams?.sessionId || "unknown"}, messages=${filtered.messages.length}, userId=${lifecycleParams?.userId || cfg.userId || "(none)"}`);

        // Always route through server's after_turn endpoint
        // It handles: session buffer → memory extraction → write AGFS → index → archive
        const enhancedParams = {
          ...withOgmemSourceParams(externalizationParams, cfg.toolResultExternalizationEnabled),
          ...identity,
          commitTokenThreshold: cfg.commitTokenThreshold,
          wait: hostManaged ? false : !isAfterTurnAcceptOnly(lifecycleParams),
        };

        const sessionKey = afterTurnSessionKey(enhancedParams);
        if (hostManaged) {
          // commitTurn already cloned the input. OpenClaw redelivers unconfirmed turns.
          const result = await callAsync("after_turn", enhancedParams);
          if (result?.status !== "tool_result_governance_pending" || !result.retryable) return result;
          // Only the server-authorized artifact fallback needs a local retry.
          return drainAfterTurns(sessionKey, [{
            params: enhancedParams, attempts: 1, checkpointKey: enhancedParams.clientRequestId,
            fallbackToken: result.toolResultGovernanceFallbackToken,
          }]);
        }
        if (!sessionKey) {
          return call("after_turn", enhancedParams);
        }
        // Snapshot before waiting for earlier writes. OpenClaw may mutate nested blocks.
        let snapshot;
        try {
          snapshot = JSON.parse(JSON.stringify(enhancedParams));
        } catch (error) {
          console.error(`[og-memory] cannot queue non-JSON after_turn Turn snapshot for session=${sessionKey}: ${error.message}`);
          return { ok: false, retryable: false, status: "invalid_after_turn_payload" };
        }
        const legacy = registerInstanceSession(sessionKey);
        const { queue } = legacy;
        if (!cfg.toolResultExternalizationEnabled && enhancedParams.wait) {
          return serializeAfterTurnFlush(sessionKey, async () => {
            const blocked = await drainSessionWrites(legacy.session);
            return blocked ?? call("after_turn", snapshot);
          });
        }
        const item = enqueuePendingAfterTurn(legacy, snapshot);
        return serializeAfterTurnFlush(sessionKey, () => {
          if (!queue.includes(item)) return; // Superseded or evicted.
          item.ready = true;
          return drainSessionWrites(legacy.session, { through: item });
        });
      }

      return ({
      info: {
        id: "og-memory-context-engine",
        name: "oG-Memory Context Engine",
        version: "1.0.0",
        ownsCompaction: cfg.compactTakeoverEnabled,
        transcriptSemantics: {
          currentTurnFence: "before-current-turn-entry-v1",
          turnAdvancementIdempotency: "atomic-idempotent-v1",
        },
      },

      async ingest(params) {
        params = withSessionAgent(params);
        if (!cfg.autoCapture) return { ingested: false };
        if (isHeartbeatContextRun(params)) return { ingested: false };
        await enterSession(params);
        return call(
          "ingest",
          withOgmemSourceParams(params, cfg.toolResultExternalizationEnabled),
        );
      },

      async assemble(params) {
        params = withSessionAgent({ ...params, ...resolveTurnIdentity(params) });
        if (api.runtime?.state?.openKeyedStoreV2) await enterSession(params, true);
        const { sessionId } = params;
        const messages = params?.messages || [];
        const sessionKey = afterTurnSessionKey(params);
        const registration = registerInstanceSession(sessionKey);
        const queue = registration?.queue;
        if (!cfg.autoCapture && sessionId && api.runtime?.events?.onSessionTranscriptUpdate) {
          // assemble has no advancement key. Match the live assistant entry to
          // the host's terminal anchor instead of acknowledging the whole session.
          clearReadOnlyTurn(sessionId);
          const turn = { sessionKey: params.sessionKey };
          turn.unsubscribe = api.runtime.events.onSessionTranscriptUpdate(({ target, message, messageId }) => {
            if (firstNonEmptyString(target?.sessionId) !== sessionId || target.sessionKey !== turn.sessionKey) return;
            if (message?.role === "assistant") turn.entryId = messageId;
          });
          readOnlyTurns.set(sessionId, turn);
        }
        if (cfg.toolResultExternalizationEnabled && queue?.length) {
          await serializeAfterTurnFlush(sessionKey, () => {
            const through = queue.findLast(item => item.ready);
            if (through) return drainSessionWrites(registration.session, { through });
          });
        }
        const active = registration && sessions.get(sessionKey) === registration.session;
        if (active && !queue.length) {
          const ownerKey = sessionOwnerKey(sessionOwnerIdentity(params));
          const leases = instanceFirstViewLeases.get(sessionKey) || new Map();
          const leaseKey = leases.get(ownerKey)
            || `${engineFirstViewLeaseId}:${randomUUID()}`;
          const remembered = rememberFirstViewSessionContext(
            sessionKey,
            params,
            leaseKey,
          );
          if (remembered) {
            leases.set(ownerKey, leaseKey);
            instanceFirstViewLeases.set(sessionKey, leases);
          }
        }
        // First-view tool externalization needs session context even without recall.
        if (!cfg.autoRecall) {
          return { messages, estimatedTokens: 0, systemPromptAddition: "" };
        }
        const semanticTurn = semanticTrackingEnabled && active
          ? semanticTurnTracker.take(params)
          : null;
        const semanticParams = withSemanticTurnParams(
          params,
          semanticTurn,
          semanticTrackingEnabled,
        );
        const externalizationParams = withExternalizationSemanticTurnModeParams(
          semanticParams,
          cfg.toolResultExternalizationEnabled,
        );

        const enhancedParams = {
          ...withOgmemSourceParams(externalizationParams, cfg.toolResultExternalizationEnabled),
          // Identity must come from the trusted host/configuration boundary.
          // Conversation text is untrusted and must never select an owner.
          userId: params?.userId || cfg.userId,
          accountId: params?.accountId || cfg.accountId,
          agentId: params?.agentId || cfg.agentId,
        };

        if (cfg.prefetchEnabled) {
          try {
            await call("prefetch", {
              ...enhancedParams,
              prefetchTopK: cfg.prefetchTopK,
            });
          } catch (err) {
            console.error(`[og-memory] prefetch skipped: ${err.message}`);
          }
        }

        const result = await composeWithRetry(callAsync, enhancedParams);

        console.log(`[og-memory] compose result keys: ${Object.keys(result || {}).join(',')}`);
        console.log(`[og-memory] assemble: identity=${(result?.identityContext||'').length}b, episodic=${(result?.episodicContext||'').length}b, session=${(result?.sessionContext||'').length}b, ws=${(result?.retrievedEvidence||'').length}b, msgs=${(result?.messages||[]).length}`);

        // Handle null result from callHttp errors
        if (!result) {
          console.error(`[og-memory] compose returned null, sessionKey=${params.sessionKey}, sessionId=${sessionId} - check CE server logs`);
          return {
            messages: params.messages || [],
            estimatedTokens: 0,
            systemPromptAddition: "",
          };
        }

        // All context layers as "user" role messages for KV-cache efficiency.
        // systemPromptAddition is empty — profile in user msg avoids invalidating
        // the stable system prompt KV-cache when profile updates.
        // OpenClaw's convertMessagesToInputItems drops "system" role messages,
        // so context must use "user" role to reach the LLM.

        // Build layered messages for KV-cache efficiency:
        // Stable prefix (profile, episodic) -> conversation history -> dynamic suffix (session, WS)
        // This maximizes KV-cache reuse: stable prefix + conversation prefix cached across turns.
        const publicResult = cfg.toolResultExternalizationEnabled
          ? {
              ...result,
              // _ogmem_source is an oGMemory transport envelope. Even if an
              // older/misconfigured server echoes it, it must not become part
              // of OpenClaw's model-facing transcript. Trusted source and
              // attestation fields remain intact.
              messages: stripPrivateOgmemSource(result.messages, true),
            }
          : result;
        const layeredMessages = buildLayeredComposeMessages(
          publicResult,
          params.messages ?? [],
        );

        console.log(`[og-memory] assemble return: ${layeredMessages.length} msgs, ws_injected=${!!result.retrievedEvidence}, first_3_roles=${layeredMessages.slice(0,3).map(m=>m.role).join(',')}`);
        console.log(`[og-memory] assemble params keys: ${Object.keys(params || {}).join(',')}, sessionKey=${params?.sessionKey}, sessionId=${params?.sessionId}`);

        return {
          messages: layeredMessages,
          estimatedTokens: result.estimatedTokens ?? 0,
          systemPromptAddition: "",
        };
      },

      async compact(params) {
        params = withSessionAgent({ ...params, ...resolveTurnIdentity(params) });
        await enterSession(params);
        return runCompactControlFlow({
          cfg,
          params,
          call,
        });
      },

      async commitTurn({ advancementKey, admission, terminal, ...params }) {
        if (typeof advancementKey !== "string" || !advancementKey.trim()) {
          throw new Error("Missing OpenClaw turn advancement key");
        }
        const identity = resolveTurnIdentity(params, admission);
        const { sessionId } = identity;
        if (!sessionId) throw new Error("Missing OpenClaw session ID");
        // Normalize each anchor independently for both matching and receipt fingerprints.
        admission = normalizeTurnAnchor(admission);
        terminal = normalizeTurnAnchor(terminal);
        const clientRequestId = "oc-" + createHash("sha256").update(advancementKey).digest("hex");
        // The host can replay a committed turn in a new engine, even after
        // capture resumes, if completing its outbox entry failed.
        readOnlyReceipts ??= api.runtime?.state?.openKeyedStoreV2?.({
          namespace: "readonly-turn-receipts",
          retention: "retained",
        });
        const turn = readOnlyTurns.get(sessionId);
        const fingerprint = readOnlyReceipts && runtimeMessageFingerprint({ sessionId, admission, terminal });
        const currentReadOnly = !cfg.autoCapture && turn?.entryId && terminal?.entryId === turn.entryId
          && terminal.sessionId === sessionId && terminal.sessionKey === turn.sessionKey
          && admission?.sessionId === sessionId && admission.logicalTurnId === advancementKey;
        const input = {
          ...structuredClone(params),
          ...identity,
          prePromptMessageCount: 0,
          clientRequestId,
        };
        // Reserve the session order before any asynchronous receipt lookup.
        const registration = registerInstanceSession(sessionId);
        return serializeAfterTurnFlush(sessionId, async () => {
          if (readOnlyReceipts) {
            // A later assemble can replace the listener, not the evidence verified at enqueue.
            if (currentReadOnly && await readOnlyReceipts.registerIfAbsent(clientRequestId, fingerprint)) {
              if (readOnlyTurns.get(sessionId) === turn) clearReadOnlyTurn(sessionId);
            } else {
              const previous = await readOnlyReceipts.lookup(clientRequestId);
              if (previous === fingerprint) return { status: "duplicate" };
              if (previous !== undefined) throw new Error("Conflicting OpenClaw read-only turn receipt");
              if (!cfg.autoCapture) {
                throw new Error("Cannot confirm a replayed OpenClaw turn while capture is disabled");
              }
            }
          } else if (!cfg.autoCapture) {
            throw new Error("OpenClaw read-only receipt store unavailable");
          }
          const resolved = resolveCommitAgent(input, registration.session);
          const fence = boundary(resolved);
          const state = await fence?.read();
          if (state?.deleted || state?.deleting) {
            if (state.requestId !== clientRequestId) throw new Error("Cannot confirm unknown turn for removed session");
            if (state.deleting) {
              await deleteSessionWithRetry(deleteSession, fence.target);
              await fence.mark({ deleted: true, requestId: clientRequestId });
            }
            console.warn("[og-memory] discarded obsolete turn after confirmed deletion", clientRequestId);
            return { status: "committed" };
          }
          registration.session.lastAttempt = clientRequestId;
          if (state === "isolating") {
            await finishReset(fence);
            await fence.clear();
          }
          if (state === "closed") await fence.mark("dirty");
          const result = await handleAfterTurn(resolved, { hostManaged: true, registration });
          if (result === undefined) return { status: "committed" }; // Intentionally excluded from capture.
          if (!writeRequestAccepted(result, clientRequestId)) {
            throw new Error("oGMemory did not confirm the turn write");
          }
          return { status: result.status === "duplicate" ? "duplicate" : "committed" };
        });
      },

      afterTurn(params) {
        return handleAfterTurn({ ...params, ...resolveTurnIdentity(params) }, { hostManaged: false });
      },

      async dispose() {
        const registrations = [...ownedRegistrations];
        let deferredResult = null;
        let cleanupError = null;
        for (const registration of registrations) {
          const sessionId = registration.sessionKey;
          console.log(`[og-memory] dispose called, sessionId=${sessionId}`);
          try {
            const cleanupResult = await serializeAfterTurnFlush(sessionId, registration.flush);
            if (cleanupResult?.ok === false && deferredResult == null) {
              console.error(
                `[og-memory] dispose deferred for session=${sessionId}; `
                  + "retryable after_turn checkpoints remain",
              );
              deferredResult = cleanupResult;
            }
          } catch (error) {
            cleanupError ||= error;
          }
        }
        if (ownedRegistrations.size === 0) clearAllInstanceState();
        if (cleanupError) throw cleanupError;
        if (deferredResult) return deferredResult;
        return { disposed: true, flushed: false, reason: "run_cleanup" };
      },
    })});
  },
};
