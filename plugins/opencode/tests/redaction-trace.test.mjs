import test from "node:test";
import assert from "node:assert/strict";
import { redact, redactString } from "../lib/redaction.mjs";
import { createTraceAdapter, stableEventId } from "../lib/trace-adapter.mjs";

const config = {
  accountId: "acct",
  userId: "user",
  agentId: "opencode",
  traceCaptureContent: true,
};

test("Trace identifiers are stable for duplicate lifecycle delivery", () => {
  assert.equal(
    stableEventId("turn_end", "session", "message", "ok"),
    stableEventId("turn_end", "session", "message", "ok"),
  );
  assert.notEqual(
    stableEventId("turn_end", "session", "message", "ok"),
    stableEventId("turn_end", "session", "message", "error"),
  );
});

test("Trace content is redacted before HTTP delivery", async () => {
  const sent = [];
  const trace = createTraceAdapter({
    config,
    http: { trace: async (event) => sent.push(event) },
  });
  trace.emit("tool_start", "s1", {
    objectId: "call",
    content: { apiKey: "secret-value", command: "--token abcdefghijklmnop" },
    metadata: { tool: "bash" },
  });
  await trace.flush();
  const serialized = JSON.stringify(sent[0]);
  assert.doesNotMatch(serialized, /secret-value|abcdefghijklmnop/);
  assert.match(serialized, /REDACTED/);
});

test("parent session identity is preserved as bounded canonical metadata", async () => {
  const sent = [];
  const trace = createTraceAdapter({
    config,
    http: { trace: async (event) => sent.push(event) },
  });
  trace.emit("session_start", "child", { objectId: "child", metadata: { parent_session_id: "parent" } });
  await trace.flush();
  assert.equal(sent[0].event.parent_session_id, "parent");
});

test("Trace delivery failures are fail-open and observable", async () => {
  const warnings = [];
  const trace = createTraceAdapter({
    config,
    http: { trace: async () => { throw new Error("offline"); } },
    logger: { warn: (message) => warnings.push(message) },
  });
  assert.equal(trace.emit("session_start", "s1", { objectId: "s1" }), true);
  await trace.flush();
  assert.match(warnings[0], /failed open/);
});

test("session flush completes its submitted snapshot while later deliveries continue", async () => {
  const releases = new Map();
  const delivered = [];
  const trace = createTraceAdapter({
    config,
    http: { trace: (envelope) => new Promise((resolve) => {
      releases.set(envelope.event.reasoning, () => {
        delivered.push(envelope.event.reasoning);
        resolve();
      });
    }) },
  });
  trace.emit("assistant_reasoning", "busy", { objectId: "b1", content: "busy" });
  trace.emit("assistant_reasoning", "ready", { objectId: "a1", content: "submitted" });
  const flushed = trace.flush("ready");
  trace.emit("assistant_reasoning", "ready", { objectId: "a2", content: "later" });
  await new Promise((resolve) => setImmediate(resolve));
  let timer;
  try {
    releases.get("submitted")();
    await Promise.race([
      flushed,
      new Promise((_, reject) => { timer = setTimeout(() => reject(new Error("snapshot flush timed out")), 1000); }),
    ]);
    assert.deepEqual(delivered, ["submitted"]);
  } finally {
    clearTimeout(timer);
    releases.get("busy")();
    releases.get("later")();
    await trace.flush();
  }
  assert.deepEqual(delivered, ["submitted", "busy", "later"]);
});

test("Trace in-flight work is bounded and drops excess events fail-open", async () => {
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  const warnings = [];
  let calls = 0;
  const trace = createTraceAdapter({
    config,
    http: { trace: async () => { calls += 1; await gate; } },
    logger: { warn: (message) => warnings.push(message) },
    maxPending: 2,
  });

  assert.equal(trace.emit("session_start", "s1"), true);
  assert.equal(trace.emit("session_start", "s2"), true);
  assert.equal(trace.emit("session_start", "s3"), false);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(calls, 2);
  assert.equal(warnings.length, 1);
  release();
  await trace.flush();
});

test("redaction handles secret keys, credentials, and cycles", () => {
  const value = { token: "abc", nested: { password: "xyz" } };
  value.self = value;
  const result = redact(value);
  assert.equal(result.token, "[REDACTED]");
  assert.equal(result.nested.password, "[REDACTED]");
  assert.equal(result.self, "[REPEATED_REFERENCE]");
  assert.doesNotMatch(redactString("https://user:pass@example.com"), /user:pass/);
});

test("phone redaction keeps dates, ports, times, and long identifiers", () => {
  const keep = [
    "Meeting on 2026-12-03 at 10:00",
    "port range 8080-8090 and error 123456789",
    "time 10.00-12.30",
    "order 12345678901",
  ];
  for (const text of keep) assert.equal(redactString(text), text);
});

test("phone redaction keeps counters on separate lines separate", () => {
  assert.equal(redactString("count 138\nrows 0013\ntotal 8000"), "count 138\nrows 0013\ntotal 8000");
});

test("phone redaction still covers formatted and Chinese mobile numbers", () => {
  assert.equal(redactString("Phone +86 138 0013 8000"), "Phone [REDACTED_PHONE]");
  assert.equal(redactString("call 13800138000 now"), "call [REDACTED_PHONE] now");
  assert.equal(redactString("office (415) 555-1212"), "office ([REDACTED_PHONE]");
});

test("compact international numbers stay redacted", () => {
  assert.equal(redactString("Phone +442079460958"), "Phone [REDACTED_PHONE]");
  assert.equal(redactString("tel +8613800138000"), "tel [REDACTED_PHONE]");
  assert.equal(redactString("call 13800138000 4 times"), "call [REDACTED_PHONE] 4 times");
});

test("single-separator international numbers stay redacted", () => {
  assert.equal(redactString("Phone +44 2079460958"), "Phone [REDACTED_PHONE]");
});

test("plus-prefixed runs longer than E.164 fall back to the number rule", () => {
  assert.equal(redactString("id +12345678901234567890123"), "id [REDACTED_NUMBER]");
  assert.equal(redactString("id +1 (202) 555.0101\t23456 done"), "id [REDACTED_NUMBER] done");
  assert.equal(redactString("Phone +1 (202) 555.0101\t2345"), "Phone [REDACTED_PHONE]");
});

test("two-part domestic landlines redact the area code and subscriber number", () => {
  assert.equal(redactString("Tel: 010-88886666 or (0755) 8888666"), "Tel: [REDACTED_PHONE] or [REDACTED_PHONE]");
});

test("grouped long digit runs defer to the number rule without leaking tails", () => {
  assert.equal(redactString("card 4111 1111 1111 1111 ok"), "card [REDACTED_NUMBER] ok");
  assert.equal(redactString("6222 0212 3456 7890 123"), "[REDACTED_NUMBER]");
  assert.equal(redactString("4111 1111 1111 1"), "[REDACTED_NUMBER]");
  assert.equal(redactString("card 4111 1111 1111 (1111) ok"), "card [REDACTED_NUMBER]) ok");
  assert.equal(redactString("card 3782 822463 (10005)"), "card [REDACTED_NUMBER])");
  assert.equal(redactString("6222 0212 3456 7890 (123)"), "[REDACTED_NUMBER])");
});

test("dot-separated version, date, and port fields stay untouched", () => {
  assert.equal(redactString("version 2026.12.03 8080-8090"), "version 2026.12.03 8080-8090");
  assert.equal(redactString("2026.12.03 2026.12.04"), "2026.12.03 2026.12.04");
  assert.equal(redactString("HTTP 400 2026-12-03"), "HTTP 400 2026-12-03");
});

test("13-14 digit cards with paren groups defer to the number rule", () => {
  assert.equal(redactString("card 4222 2222 (22222)"), "card [REDACTED_NUMBER])");
  assert.equal(redactString("card 3056 930902 (5904)"), "card [REDACTED_NUMBER])");
  assert.equal(redactString("card (3782) 822463 (10005)"), "card ([REDACTED_NUMBER])");
  assert.equal(redactString("card (6222) 0212 3456 7890"), "card ([REDACTED_NUMBER]");
});

test("semver build info and arithmetic chains stay untouched", () => {
  assert.equal(redactString("version 1.2.3+20261203"), "version 1.2.3+20261203");
  assert.equal(redactString("1+2+3+4+5+6+7+8"), "1+2+3+4+5+6+7+8");
  assert.equal(redactString("version 12345.123456.1"), "version 12345.123456.1");
});

test("AU mobile formats redact", () => {
  assert.equal(redactString("AU 0412 345 678"), "AU [REDACTED_PHONE]");
  assert.equal(redactString("0412345678"), "[REDACTED_PHONE]");
});

test("NA paren area code with contiguous local numbers redacts", () => {
  assert.equal(redactString("office (415) 5551212"), "office [REDACTED_PHONE]");
  assert.equal(redactString("(010) 12345678"), "[REDACTED_PHONE]");
});

test("FR 5x2 and UK 5+6 grouped mobile numbers redact", () => {
  assert.equal(redactString("Tel: 06 12 34 56 78"), "Tel: [REDACTED_PHONE]");
  assert.equal(redactString("UK 07700 900123"), "UK [REDACTED_PHONE]");
  assert.equal(redactString("Phone 98765 43210"), "Phone [REDACTED_PHONE]");
});

test("dotted-label phones redact; hyphen port ranges stay untouched", () => {
  assert.equal(redactString("Tel.13800138000"), "Tel.[REDACTED_PHONE]");
  assert.equal(redactString("Tel.0412345678"), "Tel.[REDACTED_PHONE]");
  assert.equal(redactString("Tel.06 12 34 56 78"), "Tel.[REDACTED_PHONE]");
  assert.equal(redactString("ports 60000-61000"), "ports 60000-61000");
  assert.equal(redactString("ports 60000-65535"), "ports 60000-65535");
  assert.equal(redactString("ports 49152-65535"), "ports 49152-65535");
});

test("hyphen-grouped mobiles redact; valid-range port pairs stay untouched", () => {
  assert.equal(redactString("Tel: 06-12-34-56-78"), "Tel: [REDACTED_PHONE]");
  assert.equal(redactString("AU 0412-345-678"), "AU [REDACTED_PHONE]");
  assert.equal(redactString("Phone 98765-43210"), "Phone [REDACTED_PHONE]");
  assert.equal(redactString("ports 65535-65535"), "ports 65535-65535");
});

test("hyphen 5+5 checks both bounds; phone labels force redact; dotted labels before plus numbers redact", () => {
  assert.equal(redactString("Phone 61234-98765"), "Phone [REDACTED_PHONE]");
  assert.equal(redactString("Phone 61234-61000"), "Phone [REDACTED_PHONE]");
  assert.equal(redactString("Tel.+44 2079460958"), "Tel.[REDACTED_PHONE]");
  assert.equal(redactString("ports 65535-65536"), "ports [REDACTED_PHONE]");
  assert.equal(redactString("version 1.2.3+20261203"), "version 1.2.3+20261203");
});

test("phone labels allow optional colon/whitespace; port labels stay untouched", () => {
  assert.equal(redactString("Phone: 61234-61000"), "Phone: [REDACTED_PHONE]");
  assert.equal(redactString("Phone:61234-61000"), "Phone:[REDACTED_PHONE]");
  assert.equal(redactString("Tel:61234-61000"), "Tel:[REDACTED_PHONE]");
  assert.equal(redactString("Tel: 61234-61000"), "Tel: [REDACTED_PHONE]");
  assert.equal(redactString("Tel 61234-61000"), "Tel [REDACTED_PHONE]");
  assert.equal(redactString("ports: 61234-61000"), "ports: 61234-61000");
});

test("labels must be standalone words; labeled 10-digit runs redact; unlabeled IDs stay", () => {
  assert.equal(redactString("ports for otel 55680-55681"), "ports for otel 55680-55681");
  assert.equal(redactString("otel 61234-61000"), "otel 61234-61000");
  assert.equal(redactString("Phone: 4155551212"), "Phone: [REDACTED_PHONE]");
  assert.equal(redactString("order 4155551212"), "order 4155551212");
  assert.equal(redactString("我的电话：61234-61000"), "我的电话：[REDACTED_PHONE]");
  assert.equal(redactString("电话：01088886666"), "电话：[REDACTED_PHONE]");
  assert.equal(redactString("Tel: 01088886666"), "Tel: [REDACTED_PHONE]");
  assert.equal(redactString("order 01088886666"), "order 01088886666");
  assert.equal(redactString("room 1234567"), "room 1234567");
  assert.equal(redactString("Tel: 800-8208820"), "Tel: [REDACTED_PHONE]");
  assert.equal(redactString("open ports 8080-8090 9000-9010"), "open ports 8080-8090 9000-9010");
  assert.equal(redactString("card: 4111-1111 1111-1111"), "card: [REDACTED_NUMBER]");
  assert.equal(redactString("4111-1111 1111-1111"), "[REDACTED_NUMBER]");
  assert.equal(redactString("card 4111-1111 1111-1111"), "card [REDACTED_NUMBER]");
  assert.equal(redactString("open ports 49152-65535 60000-61000"), "open ports 49152-65535 60000-61000");
  assert.equal(redactString("Ports: 8080-8090\t60000-61000"), "Ports: 8080-8090\t60000-61000");
  assert.equal(redactString("ports 49152-65535 60000-61000; card 4111-1111 1111-1111"), "ports 49152-65535 60000-61000; card [REDACTED_NUMBER]");
  assert.equal(redactString("ports 70000-71000 72000-73000"), "ports [REDACTED_NUMBER]");
  assert.equal(redactString("ports 8080-8090 9000"), "ports 8080-8090 9000");
});

test("phone stays redacted next to glued-unit measurements", () => {
  assert.equal(redactString("call +8613800138000 24h"), "call [REDACTED_PHONE]h");
  assert.equal(redactString("id +1234567890123456 24h"), "id [REDACTED_NUMBER]h");
});

test("400 hotlines are redacted", () => {
  assert.equal(redactString("hotline 400-1234567"), "hotline [REDACTED_PHONE]");
  assert.equal(redactString("400 123 4567"), "[REDACTED_PHONE]");
});

test("phone stays redacted next to parenthesized numbers", () => {
  assert.equal(redactString("call 13800138000 (24 hours)"), "call [REDACTED_PHONE] (24 hours)");
  assert.equal(redactString("call 13800138000 (24.5 hours)"), "call [REDACTED_PHONE] (24.5 hours)");
  assert.equal(redactString("call 13800138000 (24 小时)"), "call [REDACTED_PHONE] (24 小时)");
  assert.equal(redactString("account 18012345678 (90123)"), "account [REDACTED_NUMBER])");
});

test("ISO dates split numeric candidates without suppressing neighboring redactions", () => {
  assert.equal(redactString("Phone +44 2079460958 2026-12-03"), "Phone [REDACTED_PHONE] 2026-12-03");
  assert.equal(redactString("id +1234567890123456 2026-12-03"), "id [REDACTED_NUMBER] 2026-12-03");
  assert.equal(redactString("id +4111-2026-12-03-1112"), "id [REDACTED_NUMBER]");
  assert.equal(redactString("2026-12-03 8080-8090"), "2026-12-03 8080-8090");
  assert.equal(redactString("8080-8090 2026-12-03"), "8080-8090 2026-12-03");
  assert.equal(redactString("2026-12-03 2026-12-04"), "2026-12-03 2026-12-04");
  assert.equal(redactString("2026-12-03 4111-1111-1111-1111 2026-12-04"), "2026-12-03 [REDACTED_NUMBER] 2026-12-04");
  assert.equal(redactString("card 4111-2026-12-03-1112"), "card [REDACTED_NUMBER]");
});

test("an unparenthesized area code requires a separator", () => {
  assert.equal(redactString("job_id=000012345678"), "job_id=000012345678");
  assert.equal(redactString("office 010-88886666"), "office [REDACTED_PHONE]");
  assert.equal(redactString("office (415)5551212"), "office [REDACTED_PHONE]");
});

test("credential-like and private key fields are redacted by key name", () => {
  assert.equal(redact({ credential: "super-secret-value" }).credential, "[REDACTED]");
  assert.equal(redact({ credentials: "super-secret-value" }).credentials, "[REDACTED]");
  assert.equal(redact({ private_key: "raw-key-material" }).private_key, "[REDACTED]");
});


test("structured port fields keep range lists while other fields are redacted", () => {
  const input = {
    network: { ports: "8080-8090 9000-9010", Port: "49152-65535 60000-61000" },
    card: "4111-1111 1111-1111",
    unrelated_ports: "8080-8090 9000-9010",
  };
  const expected = { ...input, card: "[REDACTED_NUMBER]", unrelated_ports: "[REDACTED_NUMBER]" };
  assert.deepEqual(redact(input), expected);
  assert.equal(redactString(JSON.stringify(input)), JSON.stringify(expected));
  assert.deepEqual(redact({ ports: "70000-71000 72000-73000" }), { ports: "[REDACTED_NUMBER]" });
  assert.deepEqual(redact({ ports: "4111-1111 1111-1111 extra" }), { ports: "[REDACTED_NUMBER] extra" });
});


test("structured telephone fields redact contiguous landlines without changing numeric IDs", () => {
  const input = {"contact": {"phone": "01088886666", "Tel": "075588886666"}, "order_id": "01088886666"};
  const expected = {"contact": {"phone": "[REDACTED_PHONE]", "Tel": "[REDACTED_PHONE]"}, "order_id": "01088886666"};
  assert.deepEqual(redact(input), expected);
  assert.equal(redactString(JSON.stringify(input)), JSON.stringify(expected));
  assert.equal(redactString("result \"ports\":\"8080-8090 9000-9010\"; \"telephone_id\":\"01088886666\"; \"phone\":\"01088886666\""), "result \"ports\":\"8080-8090 9000-9010\"; \"telephone_id\":\"01088886666\"; \"phone\":\"[REDACTED_PHONE]\"");
});


test("integer telephone fields redact without changing the same number in ID fields", () => {
  const number = 861088886666;
  const input = { contact: { phone: number, TEL: number }, order_id: number, short: { phone: 12 } };
  const expected = { ...input, contact: { phone: "[REDACTED_PHONE]", TEL: "[REDACTED_PHONE]" } };
  assert.deepEqual(redact(input), expected);
  assert.equal(redactString(JSON.stringify(input)), JSON.stringify(expected));
});


test("integer telephone fields redact in semicolon-delimited diagnostic text", () => {
  assert.equal(redactString("result \"phone\":861088886666; \"Tel\":\"861088886666\"; \"order_id\":861088886666; \"status\":\"ok\""), "result \"phone\":\"[REDACTED_PHONE]\"; \"Tel\":\"[REDACTED_PHONE]\"; \"order_id\":861088886666; \"status\":\"ok\"");
});

test("embedded JSON containing integer telephone fields stays decodable at each level", () => {
  const number = 861088886666;
  const value = { order_id: number, phone: number };
  const expected = { ...value, phone: "[REDACTED_PHONE]" };
  const prefix = "result ";
  for (const indent of [undefined, 2, "\t"]) {
    let encoded = JSON.stringify(value, null, indent);
    let expectedEncoded = JSON.stringify(expected, null, indent);
    for (let depth = 2; depth <= 3; depth++) {
      encoded = JSON.stringify(encoded);
      expectedEncoded = JSON.stringify(expectedEncoded);
      let decoded = redactString(prefix + encoded).slice(prefix.length);
      assert.equal(decoded, expectedEncoded);
      for (let layer = 0; layer < depth; layer++) decoded = JSON.parse(decoded);
      assert.deepEqual(decoded, expected);
    }
  }
});
