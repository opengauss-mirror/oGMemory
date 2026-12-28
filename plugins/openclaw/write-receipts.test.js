import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:http";
import test from "node:test";
import plugin, { callHttp, runCompactControlFlow } from "./index.js";

async function receiptServer(t, buffered = false, requestId = "server-receipt", replies = []) {
  const calls = [];
  const server = createServer(async (req, res) => {
    let rawBody = "";
    for await (const chunk of req) rawBody += chunk;
    const body = JSON.parse(rawBody || "{}");
    calls.push({ method: req.method, path: req.url, headers: req.headers, body });
    const accepted = req.method === "POST";
    const reply = typeof replies === "function"
      ? (accepted ? replies : undefined)
      : replies[calls.length - 1];
    const [status, response] = (typeof reply === "function" ? reply(body) : reply) ?? [accepted ? 202 : 200, {
      ok: true, request_id: requestId, request_status: accepted ? "ACCEPTED" : "SUCCEEDED",
      source_status: buffered ? "BUFFERED" : "ARCHIVED",
      retry_action: accepted && !buffered ? "poll" : "none",
    }];
    if (status === null) {
      req.socket.destroy();
      return;
    }
    res.writeHead(status, { "Content-Type": "application/json" });
    res.end(JSON.stringify(response));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(async () => {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  });
  return { url: `http://127.0.0.1:${server.address().port}`, calls };
}

function acceptedReceiptReply(requestId, { retryAction, semanticStatus }) {
  const build = (resolvedRequestId) => [202, {
    ok: true,
    accepted: true,
    request_id: resolvedRequestId,
    request_status: "ACCEPTED",
    source_status: "BUFFERED",
    ...(semanticStatus === undefined ? {} : { semantic_status: semanticStatus }),
    retry_action: retryAction,
  }];
  return typeof requestId === "function" ? (body) => build(requestId(body)) : build(requestId);
}

test("accepted write follows its server receipt through HTTP GET", async (t) => {
  const { url, calls } = await receiptServer(t);
  const result = await callHttp(url, "after_turn", {
    sessionId: "session one", wait: true, userId: "alice", agentId: "worker",
    messages: [{ role: "user", content: "Remember the deployment command." }],
  }, { authApiKey: "fixture-key", authAccountId: "acme", requestTimeoutMs: 5000 });

  assert.equal(result.request_status, "SUCCEEDED");
  assert.equal(result.ok, true);
  assert.deepEqual(calls.map(({ method }) => method), ["POST", "GET"]);
  assert.equal(calls[0].body.wait, true);
  assert.equal(calls[1].path, "/api/v1/sessions/session%20one/write-requests?clientRequestId=server-receipt");
  assert.match(calls[0].body.clientRequestId, /^oc-[a-f0-9]{64}$/);
  assert.equal(calls[0].body.timeoutSeconds, 4.5);
  assert.equal(calls[1].headers["x-agent-id"], "worker");
  assert.equal(calls[1].headers["x-api-key"], "fixture-key");
  assert.deepEqual(result.http_observations.map(({ method, http_status, request_id }) => (
    [method, http_status, request_id]
  )), [["POST", 202, "server-receipt"], ["GET", 200, "server-receipt"]]);
});

test("receipt polling preserves slash and percent characters", async (t) => {
  const requestId = "/turn/%2F";
  const { url, calls } = await receiptServer(t, false, requestId);
  const result = await callHttp(url, "after_turn", {
    sessionId: "session", wait: true, clientRequestId: requestId, timeoutSeconds: 3,
    messages: [{ role: "user", content: "Remember blue." }],
  }, { requestTimeoutMs: 5000 });

  assert.equal(result.request_status, "SUCCEEDED");
  assert.equal(calls[0].body.clientRequestId, requestId);
  assert.equal(calls[0].body.timeoutSeconds, 3);
  const query = new URL(calls[1].path, url);
  assert.equal(query.pathname, "/api/v1/sessions/session/write-requests");
  assert.equal(query.searchParams.get("clientRequestId"), requestId);
});

for (const { name, sessionId, rawWait } of [
  { name: "omitted wait accepts the write without polling its receipt", sessionId: "accepted" },
  {
    name: "non-true wait normalizes outbound wait to false without polling",
    sessionId: "non-true-wait", rawWait: "true",
  },
]) {
  test(name, async (t) => {
    const { url, calls } = await receiptServer(t, false, undefined, [
      acceptedReceiptReply((body) => body.clientRequestId, { retryAction: "poll", semanticStatus: "PENDING" }),
    ]);
    const params = {
      sessionId, ...(rawWait === undefined ? {} : { wait: rawWait }),
      messages: [{ role: "user", content: "Remember blue." }],
    };
    const result = await callHttp(url, "after_turn", params, { requestTimeoutMs: 5000 });

    assert.equal(result.ok, true);
    assert.equal(result.accepted, true);
    assert.equal(result.request_status, "ACCEPTED");
    assert.deepEqual(calls.map(({ method }) => method), ["POST"]);
    assert.equal(calls[0].body.wait, false);
    assert.match(calls[0].body.clientRequestId, /^oc-[a-f0-9]{64}$/);
    assert.equal(calls[0].body.timeoutSeconds, 4.5);
    if (rawWait === undefined) {
      assert.equal("wait" in params, false);
    } else {
      assert.equal(params.wait, rawWait);
    }
  });
}

test("buffered write keeps its accepted receipt for normal session flush", async (t) => {
  const { url, calls } = await receiptServer(t, true, "stable-client-id", [
    acceptedReceiptReply("stable-client-id", { retryAction: "none" }),
  ]);
  const result = await callHttp(url, "after_turn", {
    sessionId: "buffered", userId: "alice", agentId: "worker", clientRequestId: "stable-client-id",
    messages: [{ role: "user", content: "Remember blue." }],
  });

  assert.equal(result.ok, true);
  assert.equal(result.source_status, "BUFFERED");
  assert.equal(result.request_status, "ACCEPTED");
  assert.equal(result.retry_action, "none");
  assert.deepEqual(calls.map(({ method }) => method), ["POST"]);
  assert.equal(calls[0].body.wait, false);
  assert.equal(result.http_observations[0].request_id, "stable-client-id");
  assert.equal(calls[0].body.timeoutSeconds, 290);
});

test("compaction completes after a source-only receipt finishes projection", async (t) => {
  const receipt = {
    ok: false, request_id: "compact-1", request_status: "DEGRADED", source_status: "ARCHIVED",
    semantic_status: "DEGRADED", archive_id: "archive-1", source_message_ids: ["msg-1"],
    archived_source_ids: ["msg-1"], recovery_mode: "source_only", retry_action: "manual_review",
  };
  const { url, calls } = await receiptServer(t, false, "compact-1", [
    [200, { ok: true, prepareToken: "prepared-1" }],
    [200, { ...receipt, projection_status: "PENDING", compacted: true,
      result: { summary: "Alice saved the deployment command.", tokensBefore: 12 } }],
    [200, { ...receipt, projection_status: "DONE" }],
  ]);
  const boundaries = [];
  const result = await runCompactControlFlow({
    cfg: { compactTakeoverEnabled: true },
    params: { sessionId: "compact-session", userId: "alice" },
    call: (method, params) => callHttp(url, method, params, { requestTimeoutMs: 5000 }),
    persistTakeoverCompactionBoundary: async (boundary) => {
      boundaries.push(boundary);
      return { firstKeptEntryId: "msg-1", compactionEntryId: "compaction-1" };
    },
  });

  assert.equal(result.ok, true);
  assert.equal(result.compacted, true);
  assert.equal(result.request_status, "DEGRADED");
  assert.equal(result.projection_status, "DONE");
  assert.equal(boundaries[0].summary, "Alice saved the deployment command.");
  assert.deepEqual(calls.map(({ method }) => method), ["POST", "POST", "GET"]);
  assert.equal(calls[1].body.prepareToken, "prepared-1");
  assert.equal(calls[2].path, "/api/v1/sessions/compact-session/write-requests?clientRequestId=compact-1");
});

test("compaction reports local persistence failure after backend settlement", async (t) => {
  const { url, calls } = await receiptServer(t, false, "compact-1", [
    [200, { ok: true, prepareToken: "prepared-1" }],
    [200, { ok: true, compacted: true, result: { summary: "Saved fact.", tokensBefore: 12 } }],
  ]);
  const result = await runCompactControlFlow({
    cfg: { compactTakeoverEnabled: true },
    params: { sessionId: "compact-session" },
    call: (method, params) => callHttp(url, method, params),
    persistTakeoverCompactionBoundary: async () => { throw new Error("EACCES: session transcript"); },
  });
  assert.deepEqual(result, {
    ok: false, compacted: false,
    reason: "oGMemory backend compact completed; local compaction boundary failed: EACCES: session transcript",
  });
  assert.deepEqual(calls.map(({ path }) => path), ["/api/v1/prepare_compaction", "/api/v1/compact"]);
});

function receiptEngine(url, toolResultExternalizationEnabled = false, autoCapture = true, runtime = {}, on = () => {}) {
  let factory;
  plugin.register({
    runtime,
    pluginConfig: { mode: "remote", memoryApiBaseUrl: url, autoCapture,
      prefetchEnabled: false, toolResultExternalizationEnabled },
    logger: { info() {}, warn() {}, error() {} },
    on,
    registerService() {},
    registerContextEngine(_id, create) { factory = create; },
  });
  return factory();
}

const acceptedTurn = {
  sessionId: "notes", sessionKey: "agent:worker:notes", advancementKey: "first",
  messages: [{ role: "user", content: "Remember blue." }, { role: "assistant", content: "OK" }],
};

test("commitTurn distinguishes identical turns and replays the same request after recreation", async (t) => {
  const seen = new Set();
  const { url, calls } = await receiptServer(t, false, "fixture", ({ clientRequestId }) => {
    const status = seen.has(clientRequestId) ? "duplicate" : "accumulating";
    seen.add(clientRequestId);
    return [202, { accepted: true, source_status: "BUFFERED", request_id: clientRequestId, status }];
  });
  const engine = receiptEngine(url);
  assert.equal(engine.info.transcriptSemantics.turnAdvancementIdempotency, "atomic-idempotent-v1");
  assert.deepEqual(await engine.commitTurn(acceptedTurn), { status: "committed" });
  assert.deepEqual(await receiptEngine(url).commitTurn(acceptedTurn), { status: "duplicate" });
  assert.deepEqual(await engine.commitTurn({ ...acceptedTurn, advancementKey: "second" }), { status: "committed" });
  const [first, replay, second] = calls.map(({ body }) => body);
  assert.equal(first.clientRequestId, replay.clientRequestId);
  assert.notEqual(first.clientRequestId, second.clientRequestId);
  assert.equal(first.agentId, "worker");
  assert.equal(first.prePromptMessageCount, 0);
  assert.equal(first.wait, false);
  assert.deepEqual(first.messages, acceptedTurn.messages);
});

test("afterTurn keeps a caller-supplied request ID in the plugin retry queue", async (t) => {
  const { url, calls } = await receiptServer(t, false, "fixture", [
    [503, { ok: false }], acceptedReceiptReply("legacy-id", {}),
  ]);
  const engine = receiptEngine(url);
  await engine.afterTurn({
    sessionId: "notes", messages: acceptedTurn.messages, clientRequestId: "legacy-id", wait: false,
  });
  assert.equal(calls.length, 1);
  await engine.dispose();
  assert.deepEqual(calls.map(call => call.body.clientRequestId), ["legacy-id", "legacy-id"]);
});

test("commitTurn retries the original snapshot before handing a failure back to the host", async (t) => {
  const { url, calls } = await receiptServer(t, false, "fixture", [
    [503, { ok: false }], acceptedReceiptReply((body) => body.clientRequestId, {}),
  ]);
  const engine = receiptEngine(url, false, true, {
    state: { openKeyedStoreV2: () => ({ lookup: async () => undefined }) },
  });
  const turn = structuredClone(acceptedTurn);
  turn.wait = true;
  const pending = engine.commitTurn(turn);
  turn.messages[0].content = "changed by host";
  assert.deepEqual(await pending, { status: "committed" });
  assert.equal(calls.length, 2);
  assert.equal(calls[0].body.wait, false);
  assert.deepEqual(calls[0].body.messages, acceptedTurn.messages);
  assert.deepEqual(calls[1].body, calls[0].body);
});

test("commitTurn preserves submission order when the second receipt is ready first", async (t) => {
  const accept = acceptedReceiptReply(body => body.clientRequestId, {});
  const { url, calls } = await receiptServer(t, false, "fixture", accept);
  let releaseFirst;
  const firstLookup = new Promise(resolve => { releaseFirst = resolve; });
  let lookups = 0;
  const engine = receiptEngine(url, false, true, {
    state: { openKeyedStoreV2: () => ({
      lookup: async () => ++lookups === 1 ? firstLookup : undefined,
    }) },
  });
  const first = engine.commitTurn(acceptedTurn);
  const next = {
    ...acceptedTurn, advancementKey: "next", messages: [{ role: "user", content: "second" }],
    sessionTarget: { sessionId: "notes", agentId: "worker" },
  };
  const second = engine.commitTurn(next);
  next.messages[0].content = "changed by host";
  next.sessionTarget.agentId = "changed by host";
  try {
    // An unrelated session can finish while the first session waits for its receipt.
    await engine.commitTurn({
      ...acceptedTurn, sessionId: "other", sessionKey: "agent:worker:other", advancementKey: "other",
    });
  } finally {
    releaseFirst();
  }
  assert.deepEqual(await Promise.all([first, second]), [{ status: "committed" }, { status: "committed" }]);
  assert.deepEqual(calls.map(({ body }) => body.sessionId), ["other", "notes", "notes"]);
  assert.deepEqual(calls.slice(1).map(({ body }) => body.messages[0].content), ["Remember blue.", "second"]);
  assert.equal(calls[2].body.sessionTarget.agentId, "worker");
});

test("session_end waits for a queued commitTurn before disposing and deleting", async (t) => {
  const { url, calls } = await receiptServer(t, false, "fixture", body =>
    body.messages ? acceptedReceiptReply(body.clientRequestId, {}) : [200, { disposed: true }]);
  let endSession, release, started;
  const blocked = new Promise(resolve => { release = resolve; });
  const ready = new Promise(resolve => { started = resolve; });
  const engine = receiptEngine(url, false, true, {
    state: { openKeyedStoreV2: () => ({
      lookup: () => { started(); return blocked; },
    }) },
  }, (name, handler) => {
    if (name === "session_end") endSession = handler;
  });
  const commit = engine.commitTurn(acceptedTurn);
  await ready;
  const ending = endSession({ sessionId: "notes", reason: "deleted" }, {});
  release();
  await Promise.all([commit, ending]);
  assert.deepEqual(calls.map(call => call.path), [
    "/api/v1/after_turn", "/api/v1/dispose", "/api/v1/sessions/notes",
  ]);
  assert.equal(calls[2].method, "DELETE");
  assert.deepEqual(calls.map(call => call.body.agentId), ["worker", "worker", "worker"]);
});

test("commitTurn leaves exhausted writes to the host, never the legacy retry queue", async (t) => {
  const failures = [[503, { ok: false }], acceptedReceiptReply("another-turn", {}), [200, { ok: true }]];
  const { url, calls } = await receiptServer(t, false, "fixture", [
    ...failures.flatMap((failure) => [failure, failure]),
    acceptedReceiptReply((body) => body.clientRequestId, {}),
  ]);
  const engine = receiptEngine(url, true);
  for (let i = 0; i < failures.length; i++) {
    await assert.rejects(engine.commitTurn(acceptedTurn), /did not confirm/);
    assert.equal(calls.length, 2 * (i + 1));
  }
  await engine.dispose();
  assert.equal(calls.filter(({ path }) => path === "/api/v1/after_turn").length, 6);
  assert.deepEqual(await receiptEngine(url, true).commitTurn(acceptedTurn), { status: "committed" });
});

test("commitTurn uses the authorized original snapshot only for the failed turn", async (t) => {
  const token = "a".repeat(64);
  const failure = { ok: false, retryable: true, status: "tool_result_governance_pending" };
  const accept = acceptedReceiptReply((body) => body.clientRequestId, {});
  const { url, calls } = await receiptServer(t, false, "fixture", [
    [503, { ...failure, toolResultGovernanceFallbackToken: token }], [503, failure], accept, accept,
  ]);
  const engine = receiptEngine(url, true);
  const turn = { ...acceptedTurn, messages: [{ role: "toolResult", content: "original payload" }] };
  const results = await Promise.all([engine.commitTurn(turn), engine.commitTurn({ ...acceptedTurn, advancementKey: "next" })]);
  assert.deepEqual(results, [{ status: "committed" }, { status: "committed" }]);
  assert.deepEqual(calls.map(({ body }) => body.toolResultGovernanceFallbackToken),
    [undefined, undefined, token, undefined]);
  assert.deepEqual(calls[2].body, { ...calls[0].body, toolResultGovernanceFallbackToken: token });
  assert.notEqual(calls[3].body.clientRequestId, calls[0].body.clientRequestId);
});

test("commitTurn rejects session keys without an ID before sending any writes", async (t) => {
  const { url, calls } = await receiptServer(t);
  const engine = receiptEngine(url);
  for (const key of ["a", "b"]) {
    await assert.rejects(engine.commitTurn({
      ...acceptedTurn, advancementKey: key, sessionKey: "agent:worker:" + key, sessionId: undefined,
    }), /Missing OpenClaw session ID/);
  }
  assert.equal(calls.length, 0);
});

test("commitTurn forwards the session ID from admission or sessionTarget", async (t) => {
  const { url, calls } = await receiptServer(t, false, "fixture", acceptedReceiptReply(body => body.clientRequestId, {}));
  const engine = receiptEngine(url);
  for (const field of ["admission", "sessionTarget"]) {
    await engine.commitTurn({
      ...acceptedTurn, advancementKey: field, sessionId: " ", [field]: { sessionId: field },
    });
  }
  assert.deepEqual(calls.map(call => call.body.sessionId), ["admission", "sessionTarget"]);
});

test("commitTurn uses the host agent for global sessions without a cached identity", async (t) => {
  const { url, calls } = await receiptServer(t, false, "fixture", acceptedReceiptReply(body => body.clientRequestId, {}));
  for (const field of ["admission", "sessionTarget"]) {
    await receiptEngine(url).commitTurn({
      ...acceptedTurn, sessionKey: "global", advancementKey: field, [field]: { agentId: "worker" },
    });
    assert.equal(calls.at(-1).headers["x-agent-id"], "worker");
    assert.equal(calls.at(-1).body.agentId, "worker");
  }
});

function readOnlyReceiptStore(receipts, beforeRegister) {
  return {
    openKeyedStoreV2: () => ({
      lookup: async key => receipts.get(key),
      async registerIfAbsent(key, value) {
        beforeRegister?.();
        if (receipts.has(key)) return false;
        receipts.set(key, value);
        return true;
      },
    }),
  };
}

test("commitTurn keeps failed writes pending across read-only QA until capture resumes", async (t) => {
  const { url, calls } = await receiptServer(t, false, "fixture", [
    [503, {}], [503, {}], [200, { messages: [] }], acceptedReceiptReply(body => body.clientRequestId, {}),
  ]);
  const replay = {
    ...acceptedTurn,
    admission: { logicalTurnId: "first", sessionId: "notes" },
    terminal: { sessionId: "notes", sessionKey: acceptedTurn.sessionKey, entryId: "answer-first" },
  };
  await assert.rejects(receiptEngine(url).commitTurn(replay), /did not confirm/);
  let notify;
  const receipts = new Map();
  let failStore = true;
  const runtime = {
    events: {
      onSessionTranscriptUpdate(listener) {
        notify = listener;
        return () => { notify = undefined; };
      },
    },
    state: readOnlyReceiptStore(receipts, () => {
      if (failStore) throw new Error("receipt storage failed");
    }),
  };
  const reader = receiptEngine(url, false, false, runtime);
  await assert.rejects(reader.commitTurn(replay), /capture is disabled/);
  const qa = {
    ...acceptedTurn,
    advancementKey: "qa",
    admission: { logicalTurnId: "qa", sessionId: "notes", entryId: "question-qa" },
    terminal: { ...replay.terminal, entryId: "answer-qa" },
  };
  await reader.assemble({ sessionId: qa.sessionId, sessionKey: qa.sessionKey, messages: [] });
  await assert.rejects(reader.commitTurn(replay), /capture is disabled/);
  const update = {
    target: { sessionId: qa.sessionId, sessionKey: qa.sessionKey },
    messageId: qa.terminal.entryId,
    message: { role: "assistant" },
  };
  notify({ ...update, target: { ...update.target, sessionId: "other" } });
  await assert.rejects(reader.commitTurn(qa), /capture is disabled/);
  notify(update);
  await assert.rejects(reader.commitTurn({ ...replay, sessionId: "other" }), /capture is disabled/);
  await assert.rejects(reader.commitTurn(replay), /capture is disabled/);
  await assert.rejects(reader.commitTurn({ ...qa, advancementKey: "first" }), /capture is disabled/);
  await assert.rejects(reader.commitTurn(qa), /receipt storage failed/);
  assert.equal(receipts.size, 0);
  failStore = false;
  assert.deepEqual(await reader.commitTurn(qa), { status: "committed" });
  assert.equal(notify, undefined);
  assert.deepEqual(await reader.commitTurn(structuredClone(qa)), { status: "duplicate" });
  await assert.rejects(reader.commitTurn(replay), /capture is disabled/);
  await reader.dispose();
  const restored = receiptEngine(url, false, false, runtime);
  assert.deepEqual(await restored.commitTurn(qa), { status: "duplicate" });
  await assert.rejects(restored.commitTurn(replay), /capture is disabled/);
  for (const field of ["admission", "terminal"]) {
    await assert.rejects(restored.commitTurn({
      ...qa, [field]: { ...qa[field], entryId: "different" },
    }), /conflicting/i);
  }
  const writer = receiptEngine(url, false, true, runtime);
  assert.deepEqual(await writer.commitTurn(qa), { status: "duplicate" });
  assert.equal(calls.filter(c => c.path === "/api/v1/after_turn").length, 2);
  assert.deepEqual(await writer.commitTurn(replay), { status: "committed" });
  assert.equal(calls.at(-1).body.clientRequestId, calls[0].body.clientRequestId);
});

test("read-only turns normalize session IDs across assembly, events, commit and replay", async (t) => {
  const { url, calls } = await receiptServer(t, false, "fixture", () => [200, { messages: [] }]);
  let notify;
  const receipts = new Map();
  const reader = receiptEngine(url, false, false, {
    events: {
      onSessionTranscriptUpdate(listener) {
        notify = listener;
        return () => { notify = undefined; };
      },
    },
    state: readOnlyReceiptStore(receipts),
  });
  const { sessionKey, advancementKey } = acceptedTurn;
  const turn = {
    ...acceptedTurn, sessionId: " notes ",
    admission: { logicalTurnId: advancementKey, sessionId: "notes ", entryId: "question" },
    terminal: { sessionId: " notes", sessionKey, entryId: "answer" },
  };
  await reader.assemble({ sessionId: turn.sessionId, sessionKey, messages: [] });
  notify({ target: { sessionId: "notes  ", sessionKey }, messageId: "answer", message: { role: "assistant" } });
  await assert.rejects(reader.commitTurn({
    ...turn, terminal: { ...turn.terminal, sessionId: "other" },
  }), /capture is disabled/);
  assert.deepEqual(await reader.commitTurn(turn), { status: "committed" });
  assert.equal(notify, undefined);
  assert.deepEqual(await reader.commitTurn({
    ...turn, sessionId: "notes",
    admission: { ...turn.admission, sessionId: "notes" },
    terminal: { ...turn.terminal, sessionId: "notes" },
  }), { status: "duplicate" });
  assert.equal(calls.some(c => c.path === "/api/v1/after_turn"), false);
  await reader.dispose();
});

for (const scenario of ["sessionTarget only", "reassembly while queued"]) {
  test(`read-only commit and replay: ${scenario}`, { timeout: 5000 }, async (t) => {
    const { url, calls } = await receiptServer(t, false, "fixture", () => [200, { messages: [] }]);
    const store = readOnlyReceiptStore(new Map()).openKeyedStoreV2();
    let notify;
    const reader = receiptEngine(url, false, false, {
      events: {
        onSessionTranscriptUpdate(listener) {
          notify = listener;
          return () => { notify = undefined; };
        },
      },
      state: { openKeyedStoreV2: () => store },
    });
    const { sessionId, sessionKey } = acceptedTurn;
    const target = { sessionId, sessionKey };
    const turn = key => ({
      ...acceptedTurn, advancementKey: key,
      admission: { sessionId, logicalTurnId: key, entryId: `question-${key}` },
      terminal: { ...target, entryId: `answer-${key}` },
    });
    const answer = key => notify({ target, messageId: `answer-${key}`, message: { role: "assistant" } });
    const queued = scenario === "reassembly while queued";
    await reader.assemble({ ...(queued ? target : { sessionTarget: target }), messages: [] });
    answer("current");
    if (queued) {
      let signalStarted, release;
      const started = new Promise(resolve => { signalStarted = resolve; });
      const blocked = new Promise(resolve => { release = resolve; });
      const lookup = store.lookup;
      store.lookup = async key => {
        signalStarted();
        await blocked;
        return lookup(key);
      };
      const rejected = assert.rejects(reader.commitTurn(turn("old")), /capture is disabled/);
      await started;
      const pending = reader.commitTurn(turn("current"));
      await reader.assemble({ ...target, messages: [] });
      release();
      await rejected;
      assert.deepEqual(await pending, { status: "committed" });
      answer("next");
      assert.deepEqual(await reader.commitTurn(turn("next")), { status: "committed" });
    } else {
      assert.deepEqual(await reader.commitTurn(turn("current")), { status: "committed" });
    }
    assert.deepEqual(await reader.commitTurn(turn("current")), { status: "duplicate" });
    await assert.rejects(reader.commitTurn(turn("old")), /capture is disabled/);
    assert.equal(calls.some(call => call.path.endsWith("/after_turn")), false);
    await reader.dispose();
  });
}

test("read-only assembly releases unfinished transcript listeners on reassembly and disposal", async (t) => {
  const { url } = await receiptServer(t);
  const listeners = new Set();
  const events = {
    onSessionTranscriptUpdate(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
  const reader = receiptEngine(url, false, false, { events });
  const params = { sessionId: "notes", sessionKey: acceptedTurn.sessionKey, messages: [] };
  await reader.assemble(params);
  await reader.assemble({ ...params, sessionId: " notes " });
  assert.equal(listeners.size, 1);
  await reader.assemble({ sessionKey: params.sessionKey, sessionTarget: { sessionId: " notes " }, messages: [] });
  assert.equal(listeners.size, 1);
  await reader.dispose();
  assert.equal(listeners.size, 0);
});

test("session_end releases the read-only listener and disposes the normalized session", async (t) => {
  const { url, calls } = await receiptServer(t, false, "fixture", [
    [200, { messages: [], estimatedTokens: 0 }],
    [200, { disposed: true }],
  ]);
  let endSession;
  let released = false;
  const events = { onSessionTranscriptUpdate: () => () => { released = true; } };
  const reader = receiptEngine(url, false, false, { events }, (name, handler) => {
    if (name === "session_end") endSession = handler;
  });
  await reader.assemble({ sessionId: " notes ", sessionKey: acceptedTurn.sessionKey, messages: [] });
  assert.equal(released, false);
  await endSession({ sessionId: " notes " }, {});
  assert.equal(released, true);
  assert.equal(calls.find(call => call.path === "/api/v1/dispose").body.sessionId, "notes");
});

test("commitTurn skips empty and heartbeat turns without retrying", async (t) => {
  const { url, calls } = await receiptServer(t);
  const engine = receiptEngine(url);
  await assert.rejects(engine.commitTurn({ ...acceptedTurn, advancementKey: "" }), /advancement key/);
  for (const messages of [[], [{ role: "user", content: "[OpenClaw heartbeat poll]" }]]) {
    assert.deepEqual(await engine.commitTurn({ ...acceptedTurn, messages }), { status: "committed" });
  }
  assert.equal(calls.length, 0);
});

for (const method of ["prepare_compaction", "compact"]) {
  test(`native ${method} preserves structured failure codes without logging error details`, async (t) => {
    const log = t.mock.method(console, "error", () => {});
    for (const [code, component] of [["WRITE_NOT_STARTED", "memory"], ["MODEL_TEMPORARILY_UNAVAILABLE", "model"]]) {
      const replies = method === "compact" ? [[200, { ok: true, prepareToken: "prepared" }]] : [];
      const { url } = await receiptServer(t, false, "failed-write", [
        ...replies, [503, { ok: false, retry_action: "retry_same_request",
          error_detail: { code, component, cause: { message: "private diagnostic" } } }],
      ]);
      const result = await receiptEngine(url).compact({ sessionId: "failed-write" });
      assert.equal(result.ok, false);
      assert.equal(result.compacted, false);
      assert.equal(result.httpStatus, 503);
      assert.equal(result.retryable, true);
      assert.deepEqual(result.error_detail, { code, component });
      assert.equal(result.reason, `og-memory ${method} failed: ${code}`);
      assert.doesNotMatch(JSON.stringify(result), /private diagnostic/);
      const message = log.mock.calls.at(-1).arguments.join(" ");
      assert.match(message, /HTTP 503/);
      assert.doesNotMatch(message, /error_detail|private diagnostic|WRITE_NOT_STARTED|MODEL_TEMPORARILY_UNAVAILABLE/);
    }
  });

  test(`native ${method} reports failure without disabling subsequent compactions`, async (t) => {
    const failure = { ok: false, error: "compaction extraction write failed",
      error_code: "extraction_failed", request_id: "compact-error" };
    const replies = method === "compact" ? [[200, { ok: true, prepareToken: "prepared" }]] : [];
    const { url, calls } = await receiptServer(t, false, "compact-error", [
      ...replies, [502, failure],
      [200, { ok: true, prepareToken: "next" }], [200, { ok: true, compacted: false, reason: "empty" }],
    ]);
    const engine = receiptEngine(url);
    const result = await engine.compact({ sessionId: "compact-session" });
    assert.equal(result.ok, false);
    assert.equal(result.compacted, false);
    assert.match(result.reason, new RegExp(method));
    assert.equal(result.error_code, failure.error_code);
    assert.equal(result.request_id, failure.request_id);
    assert.equal(result.httpStatus, 502);
    assert.equal(result.retryable, true);
    assert.equal(calls.length, replies.length + 1);
    assert.equal((await engine.compact({ sessionId: "next-session" })).reason, "empty");
    assert.equal(calls.at(-1).body.prepareToken, "next");
  });
}

test("a disconnected prepare request does not fall through to compact", async (t) => {
  const { url, calls } = await receiptServer(t, false, "lost", [[null]]);
  const result = await receiptEngine(url).compact({ sessionId: "lost" });
  assert.equal(result.status, "transport_error");
  assert.equal(result.ok, false);
  assert.equal(result.compacted, false);
  assert.equal(calls.length, 1);
});

test("failed preparation never delegates or persists a compaction boundary", async () => {
  for (const response of [null, { ok: false, status: "needs_confirmation" },
    { ok: false, status: "transport_error", error_type: "TimeoutError" }]) {
    const result = await runCompactControlFlow({
      cfg: { compactTakeoverEnabled: false }, params: {},
      call: async () => response,
      runtimeDelegate: assert.fail, persistTakeoverCompactionBoundary: assert.fail,
    });
    assert.equal(result.ok, false);
    assert.equal(result.compacted, false);
  }
});

test("compaction does not hide cancellation or unexpected errors", async () => {
  const controller = new AbortController();
  await assert.rejects(runCompactControlFlow({
    cfg: { compactTakeoverEnabled: true }, params: { abortSignal: controller.signal },
    call: async () => {
      controller.abort();
      return { ok: true, prepareToken: "unused" };
    },
  }), { name: "AbortError" });
  for (const error of [new DOMException("cancelled", "AbortError"), new TypeError("unexpected")]) {
    await assert.rejects(runCompactControlFlow({
      cfg: {}, params: {}, call: async () => { throw error; },
    }), (thrown) => thrown === error);
  }
});

test("an unsettled degraded receipt cannot advance the local boundary", async () => {
  const result = await runCompactControlFlow({
    cfg: { compactTakeoverEnabled: true }, params: {},
    call: async (method) => method === "prepare_compaction" ? { ok: true, prepareToken: "p" } : {
      ok: false, compacted: true, request_id: "pending", request_status: "DEGRADED",
      source_status: "ARCHIVED", semantic_status: "DEGRADED", archive_id: "archive-1",
      source_message_ids: ["msg-1"], archived_source_ids: ["msg-1"],
      projection_status: "PENDING", retry_action: "poll",
    },
    persistTakeoverCompactionBoundary: assert.fail,
  });
  assert.equal(result.ok, false);
  assert.equal(result.compacted, false);
  assert.equal(result.projection_status, "PENDING");
  assert.equal(result.retry_action, "poll");
  assert.equal(result.request_id, "pending");
});

test("compaction delegates to the runtime while the session is extracting", async (t) => {
  const { url, calls } = await receiptServer(t, false, "unused", [
    [200, { ok: false, status: "processing", reason: "agent_extraction_pending", retryable: true }],
  ]);
  const result = await runCompactControlFlow({
    cfg: { compactTakeoverEnabled: true },
    params: { sessionId: "live-session" },
    call: (method, params) => callHttp(url, method, params),
    runtimeDelegate: async () => ({ ok: true, compacted: true }),
  });

  assert.equal(result.compacted, true);
  assert.deepEqual(calls.map(({ path }) => path), ["/api/v1/prepare_compaction"]);
});

test("ordinary turns continue through assemble on a durable source receipt", async (t) => {
  const accept = (body) => [202, {
    ok: true, accepted: true, request_id: body.clientRequestId,
    request_status: "ACCEPTED", source_status: "BUFFERED",
    semantic_status: "PENDING", terminal: false, retry_action: "poll",
  }];
  const { url, calls } = await receiptServer(t, false, "fixture", [
    accept, [200, { messages: [], estimatedTokens: 0 }], accept,
  ]);
  const engine = receiptEngine(url, true);
  const first = {
    sessionId: "field-notes", userId: "alice", agentId: "worker",
    messages: [
      { role: "user", content: "I recorded an outage in the maintenance log." },
      { role: "assistant", content: "I will include that in the handoff." },
    ],
    runtimeContext: { currentMessageId: "turn-1" },
  };
  const next = {
    ...first, messages: [...first.messages, { role: "user", content: "When did it start?" }],
    runtimeContext: { currentMessageId: "turn-2" },
  };
  const firstReceipt = await engine.afterTurn(first);
  await engine.assemble(next);
  const nextReceipt = await engine.afterTurn({
    ...next, messages: [...next.messages, { role: "assistant", content: "I will check the log." }],
  });

  assert.deepEqual(calls.map(({ method, path }) => [method, path]), [
    ["POST", "/api/v1/after_turn"],
    ["POST", "/api/v1/compose"],
    ["POST", "/api/v1/after_turn"],
  ]);
  assert.equal(firstReceipt.source_status, "BUFFERED");
  assert.equal(firstReceipt.semantic_status, "PENDING");
  assert.deepEqual([calls[0].body.wait, calls[2].body.wait], [false, false]);
  assert.equal(firstReceipt.request_id, calls[0].body.clientRequestId);
  assert.equal(nextReceipt.request_id, calls[2].body.clientRequestId);
});

const pendingSourceReceipt = {
  ok: false, request_id: "original-request", request_status: "DEGRADED",
  source_status: "ARCHIVED", semantic_status: "DEGRADED", projection_status: "PENDING",
  archive_id: "archive-1", source_message_ids: ["msg-1"], archived_source_ids: ["msg-1"],
  retry_action: "manual_review",
};

for (const [name, reply, observationStatus] of [
  ["unrelated receipt", [200, { ...pendingSourceReceipt, request_id: "other-request",
    archive_id: "archive-2", projection_status: "DONE" }],
    "OBSERVATION_RECEIPT_MISMATCH"],
  ["HTTP 503", [503, {}], "OBSERVATION_HTTP_ERROR"],
  ["closed connection", [null], "OBSERVATION_ERROR"],
]) {
  test(`after_turn resumes receipt polling after ${name}`, async (t) => {
    const { url, calls } = await receiptServer(t, false, "next-request", [
      [200, pendingSourceReceipt],
      reply,
      [200, { ...pendingSourceReceipt, projection_status: "DONE" }],
      [200, { ok: true, request_id: "next-request", request_status: "SUCCEEDED", retry_action: "none" }],
    ]);
    const engine = receiptEngine(url, true);
    const snapshot = { sessionId: "resume-poll", userId: "alice", agentId: "worker", wait: true,
      prePromptMessageCount: 0, messages: [{ role: "user", content: "Remember blue." }] };
    const pending = await engine.afterTurn({
      ...snapshot, runtimeContext: { currentMessageId: "inbound-1" },
    });
    const next = await engine.afterTurn({
      ...snapshot, runtimeContext: { currentMessageId: "inbound-2" },
    });
    const receiptPath = "/api/v1/sessions/resume-poll/write-requests?clientRequestId=original-request";

    assert.deepEqual(calls.map(({ method, path }) => [method, path]), [
      ["POST", "/api/v1/after_turn"],
      ["GET", receiptPath],
      ["GET", receiptPath],
      ["POST", "/api/v1/after_turn"],
    ], JSON.stringify({ pending, next }));
    assert.equal(pending.request_id, pendingSourceReceipt.request_id);
    assert.equal(pending.archive_id, pendingSourceReceipt.archive_id);
    assert.equal(pending.projection_status, "PENDING");
    assert.equal(pending.retry_action, "poll");
    assert.equal(pending.observation_status, observationStatus);
    assert.equal(next.request_id, "next-request");
    assert.equal(next.request_status, "SUCCEEDED");
  });
}

test("missing write receipt stays unconfirmed and the next queued turn completes", async (t) => {
  const { url, calls } = await receiptServer(t, false, "server-receipt", [
    [202, { ok: true, accepted: true, request_id: "server-receipt", request_status: "ACCEPTED",
      source_status: "CHECKPOINTED", retry_action: "poll" }],
    [200, { request_id: "server-receipt", request_status: "UNKNOWN", source_status: "UNKNOWN",
      semantic_status: "UNKNOWN", projection_status: "UNKNOWN", accepted: false, terminal: false,
      retry_action: "manual_review", http_status: 200 }],
    [200, { ok: true, request_id: "next-receipt", request_status: "SUCCEEDED",
      source_status: "ARCHIVED", retry_action: "none" }],
  ]);
  const errors = [];
  t.mock.method(console, "error", (line) => errors.push(line));
  const engine = receiptEngine(url, true);
  const snapshot = { sessionId: "receipt-missing", userId: "alice", agentId: "worker", wait: true,
    prePromptMessageCount: 0, messages: [{ role: "user", content: "Remember blue." }] };
  const unresolved = await engine.afterTurn({ ...snapshot, runtimeContext: { currentMessageId: "inbound-1" } });
  const next = await engine.afterTurn({ ...snapshot, runtimeContext: { currentMessageId: "inbound-2" } });

  assert.equal(unresolved.request_id, "server-receipt");
  assert.equal(unresolved.request_status, "UNKNOWN");
  assert.equal(unresolved.retry_action, "manual_review");
  assert.equal(unresolved.ok, false);
  assert.equal(unresolved.retryable, false);
  assert.equal(next.request_status, "SUCCEEDED");
  assert.equal(next.ok, true);
  assert.deepEqual(calls.map(({ method, path }) => [method, path]), [
    ["POST", "/api/v1/after_turn"],
    ["GET", "/api/v1/sessions/receipt-missing/write-requests?clientRequestId=server-receipt"],
    ["POST", "/api/v1/after_turn"],
  ]);
  assert.notEqual(calls[0].body.clientRequestId, calls[2].body.clientRequestId);
  assert.match(errors.join("\n"), /"request_id":"server-receipt".*"request_status":"UNKNOWN".*"retry_action":"manual_review"/);
});

const echoAcceptedReceipt = acceptedReceiptReply((body) => body.clientRequestId, { retryAction: "none" });

test("identical dialogue in distinct runtime turns has separate stable receipts", async (t) => {
  const { url, calls } = await receiptServer(t, true, undefined, echoAcceptedReceipt);
  const engine = receiptEngine(url);
  const snapshot = { sessionId: "repeated-dialogue", userId: "alice", agentId: "worker",
    prePromptMessageCount: 0, messages: [
      { role: "user", content: "Remember that my preferred color is blue." },
      { role: "assistant", content: "I will remember that." },
    ] };
  for (const currentMessageId of ["inbound-1", "inbound-2", "inbound-2"]) {
    await engine.afterTurn({ ...snapshot, runtimeContext: { currentMessageId } });
  }
  const requestIds = calls.map(({ body }) => body.clientRequestId);
  assert.equal(new Set(requestIds).size, 2);
  assert.equal(requestIds[1], requestIds[2]);
});

for (const field of ["semanticTurnId", "semanticTurnSourceNamespace"]) {
  test(`receipt identity preserves ${field} across repeated snapshots`, async (t) => {
    const { url, calls } = await receiptServer(t, true, undefined, echoAcceptedReceipt);
    const snapshot = { sessionId: "semantic-dialogue", userId: "alice", agentId: "worker",
      prePromptMessageCount: 0, messages: [{ role: "user", content: "Remember blue." }] };
    for (const identity of ["turn-1", "turn-2", "turn-2"]) {
      const result = await callHttp(url, "after_turn", { ...snapshot, [field]: identity });
      assert.equal(result.ok, true);
      assert.equal(result.accepted, true);
    }
    const requestIds = calls.map(({ body }) => body.clientRequestId);
    assert.equal(new Set(requestIds).size, 2);
    assert.equal(requestIds[1], requestIds[2]);
    assert.deepEqual(calls.map(({ body }) => body.wait), [false, false, false]);
  });
}
