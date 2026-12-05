import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from cli.commands.plugin_config import Connection, build_artifacts

SCRIPTS = Path(__file__).resolve().parents[3] / "plugins/zcode/scripts"
ROOT = SCRIPTS.parents[2]
with pytest.MonkeyPatch.context() as imports:
    imports.syspath_prepend(str(SCRIPTS))
    script_modules = ("capture", "ogmemory_zcode_hook", "ogm_plugin_request", "recall", "state")
    for module in script_modules:
        # Restore any same-named module from the Claude plugin after these imports.
        imports.setitem(sys.modules, module, None)
        del sys.modules[module]
    from capture import capture
    import ogmemory_zcode_hook as hook
    from ogm_plugin_request import Client as HookClient
    from recall import recall
    from state import Queue, deliver


@pytest.mark.parametrize("url,allowed", [
    ("https://memory.example.com", True),
    ("http://localhost:8090", True),
    ("http://127.0.0.1:8090", True),
    ("http://[::1]:8090", True),
    ("http://memory.example.com", False),
    ("http://127.0.0.2:8090", False),
])
def test_zcode_export_and_runtime_agree_on_http_scope(monkeypatch, url, allowed):
    monkeypatch.setenv("OG_MEMORY_URL", url)
    connection = Connection(url, "", "a", "u", "g")
    if allowed:
        assert json.loads(build_artifacts("zcode", connection)["zcode-plugin.json"])["url"] == HookClient().url
    else:
        with pytest.raises(ValueError, match="HTTPS"):
            build_artifacts("zcode", connection)
        with pytest.raises(ValueError, match="HTTPS"):
            HookClient()


@pytest.mark.parametrize("channel", ["write", "observe"])
def test_buffered_receipt_with_none_finishes_delivery(tmp_path, channel):
    queue = Queue(tmp_path / "state.sqlite", "partition")
    payload = {"sessionId": "s", "client_request_id": "one"}
    with queue.transaction() as db:
        queue.enqueue(db, "s", channel, {"write": payload} if channel == "observe" else payload)

    class Client:
        calls = []

        def request(self, endpoint, body=None, timeout=3):
            self.calls.append(endpoint)
            return (202 if body else 200), {
                "accepted": True, "request_status": "ACCEPTED", "source_status": "BUFFERED",
                "semantic_status": "PENDING", "retry_action": "none", "terminal": False,
            }, None

    client = Client()
    deliver(queue, client, queue.claim(), lambda _: None)
    assert queue.next_due() is None
    assert client.calls == (["after_turn"] if channel == "write" else ["sessions/s/write-requests/one"])
    with queue.transaction() as db:
        assert db.execute("SELECT channel,state FROM delivery").fetchall() == [(channel, "done")]
        assert json.loads(db.execute("SELECT summary FROM receipt").fetchone()[0])["source_status"] == "BUFFERED"


def test_hook_wakeups_share_one_worker_during_retry_after(tmp_path, monkeypatch):
    queue = Queue(tmp_path / "state.sqlite", "partition")

    class RateLimitedClient:
        def request(self, *args, **kwargs):
            return 429, {}, "60"

    with queue.transaction() as db:
        queue.enqueue(db, "s", "trace", {"event": {"event_type": "tool_start"}})
    deliver(queue, RateLimitedClient(), queue.claim(), lambda _: None)
    launches = []
    monkeypatch.setattr(hook.subprocess, "Popen", lambda args, **kwargs: launches.append(args))
    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(lambda _: hook.start_worker(queue), range(20)))
    assert len(launches) == 1

    other = Queue(queue.path, "other")
    with other.transaction() as db:
        other.enqueue(db, "s", "trace", {})
    hook.start_worker(other)
    assert len(launches) == 2


def test_failed_launch_and_expired_worker_allow_recovery(tmp_path, monkeypatch):
    queue = Queue(tmp_path / "state.sqlite", "partition")
    with queue.transaction() as db:
        queue.enqueue(db, "s", "trace", {})

    def fail(*args, **kwargs):
        raise OSError("spawn failed")

    monkeypatch.setattr(hook.subprocess, "Popen", fail)
    with pytest.raises(OSError):
        hook.start_worker(queue)
    first = queue.reserve_worker(65)
    assert first
    now = hook.time.time()
    monkeypatch.setattr(hook.time, "time", lambda: now + 600)
    replacement = queue.reserve_worker(65)
    assert replacement and replacement != first
    assert not queue.renew_worker(first)
    queue.release_worker(first)
    assert queue.reserve_worker(65) is None


def test_worker_exit_rechecks_work_enqueued_before_release(tmp_path, monkeypatch):
    queue = Queue(tmp_path / "state.sqlite", "partition")
    with queue.transaction() as db:
        queue.enqueue(db, "s", "trace", {"event": {"event_type": "turn_end"}})
    launches = []
    monkeypatch.setattr(hook.subprocess, "Popen", lambda args, **kwargs: launches.append(args))
    current = queue.reserve_worker(65)

    class Client:
        def request(self, *args, **kwargs):
            return 200, {"ok": True}, None

    release = queue.release_worker

    def enqueue_and_release(token):
        with queue.transaction() as db:
            queue.enqueue(db, "s", "write", {"sessionId": "s", "client_request_id": "one"})
        hook.start_worker(queue)
        assert not launches
        release(token)

    monkeypatch.setattr(queue, "release_worker", enqueue_and_release)
    hook.run_worker(queue, Client(), current)
    assert len(launches) == 1


def test_continued_stop_keeps_trace_and_only_writes_user_once(tmp_path):
    queue = Queue(tmp_path / "state.sqlite", "partition")
    identity = {"accountId": "a", "userId": "u", "agentId": "g", "sessionId": "s"}
    base = {"sessionId": "s", "turnId": "t", "traceId": "source"}
    for i, (name, fields) in enumerate([
        ("UserPromptSubmit", {"prompt": "remember x"}),
        ("PreToolUse", {"toolCallId": "c", "toolName": "Read"}),
        ("PostToolUseFailure", {"toolCallId": "c", "error": "missing"}),
        ("Stop", {"responseText": "first"}),
        ("Stop", {"responseText": "second", "stopHookActive": True}),
    ]):
        event = dict(base, hookEventName=name, timestamp=str(i), **fields)
        for _ in range(2):
            capture(queue, event, identity, trace_enabled=True, write_enabled=True, trace_content=True, force_extract=False)
    with sqlite3.connect(queue.path) as db:
        rows = db.execute("SELECT channel, payload FROM delivery ORDER BY seq").fetchall()
    traces = [json.loads(body)["event"] for channel, body in rows if channel == "trace"]
    writes = [json.loads(body) for channel, body in rows if channel == "write"]
    assert [e["event_type"] for e in traces] == [
        "user_message", "tool_start", "tool_failure", "turn_end", "turn_end"
    ]
    assert traces[1]["object_id"] == traces[2]["object_id"] == "c"
    assert [[m["role"] for m in w["messages"]] for w in writes] == [
        ["user", "assistant"], ["assistant"]
    ]
    assert len({w["client_request_id"] for w in writes}) == 2
    assert writes[0]["forceExtract"]
    assert traces[0]["trace_id"] == "source"


def test_full_trace_queue_marks_next_stop_incomplete(tmp_path):
    queue = Queue(tmp_path / "state.sqlite", "partition", limit=2)
    identity = dict(accountId="a", userId="u", agentId="g", sessionId="s")
    event = dict(sessionId="s", turnId="t", hookEventName="PreToolUse")
    options = dict(trace_enabled=True, write_enabled=False, trace_content=False, force_extract=False)
    capture(queue, event, identity, **options)
    assert capture(queue, dict(event, toolCallId="skipped"), identity, **options) is False
    queue.finish(queue.claim(), "done")
    capture(queue, dict(event, hookEventName="Stop", responseText="reply"), identity, **options)
    stop = json.loads(queue.claim().payload)["event"]
    assert stop["capture_incomplete"] is True
    assert "assistant_message" not in stop


def test_lost_write_response_checks_receipt_and_advances_queue(tmp_path):
    queue = Queue(tmp_path / "state.sqlite", "partition")
    with queue.transaction() as db:
        for request in ("one", "two"):
            queue.enqueue(db, "s", "write", {"sessionId": "s", "client_request_id": request})

    class Client:
        calls = []

        def request(self, endpoint, payload=None, timeout=3):
            self.calls.append(endpoint)
            if len(self.calls) == 1:
                raise TimeoutError()
            if endpoint.startswith("sessions"):
                return 200, {"request_status": "ACCEPTED", "accepted": True, "status": "accumulating"}, None
            return 200, {"status": "accumulating"}, None

    client = Client()
    deliver(queue, client, queue.claim(), lambda _: None)
    assert queue.claim() is None
    with queue.transaction() as db:
        db.execute("UPDATE delivery SET due=0")
    deliver(queue, client, queue.claim(), lambda _: None)
    deliver(queue, client, queue.claim(), lambda _: None)
    assert queue.claim() is None
    assert client.calls == ["after_turn", "sessions/s/write-requests/one", "after_turn"]


def test_blocked_trace_preserves_order_without_blocking_write(tmp_path):
    queue = Queue(tmp_path / "state.sqlite", "partition")
    with queue.transaction() as db:
        queue.enqueue(db, "s", "trace", {"event": "tool_start"})
        queue.enqueue(db, "s", "trace", {"event": "turn_end"})
        queue.enqueue(db, "s", "write", {"sessionId": "s", "client_request_id": "one"})
    first = queue.claim()
    queue.finish(first, "blocked")
    assert queue.claim().channel == "write"
    assert queue.claim() is None


def test_schedule_and_claim_share_channel_order_and_observation_exception(tmp_path, monkeypatch):
    queue = Queue(tmp_path / "state.sqlite", "partition")
    monkeypatch.setattr(hook.time, "time", lambda: 1000)
    with queue.transaction() as db:
        queue.enqueue(db, "s", "trace", {})
        queue.enqueue(db, "s", "trace", {})
        queue.enqueue(db, "s", "observe", {})
        queue.enqueue(db, "s", "observe", {})
        db.execute("UPDATE delivery SET state='blocked' WHERE seq IN (1,3)")
        db.execute("UPDATE delivery SET due=1060 WHERE seq=4")
    assert queue.next_due() == 1060
    assert queue.claim() is None
    monkeypatch.setattr(hook.time, "time", lambda: 1060)
    observation = queue.claim()
    assert observation.channel == "observe"
    queue.finish(observation, "done")
    assert queue.next_due() is None
    assert queue.claim() is None


def test_projecting_receipt_releases_submission_and_observes_success(tmp_path):
    queue = Queue(tmp_path / "state.sqlite", "partition")
    with queue.transaction() as db:
        queue.enqueue(db, "s", "write", {"sessionId": "s", "client_request_id": "one"})

    class Client:
        def request(self, endpoint, payload=None, timeout=3):
            if endpoint == "after_turn":
                return 202, {"accepted": True, "request_status": "PROJECTING", "retry_action": "poll"}, None
            return 200, {"accepted": True, "request_status": "SUCCEEDED", "terminal": True}, None

    client = Client()
    write = queue.claim()
    deliver(queue, client, write, lambda _: None)
    queue.observe_write(write, {})
    with queue.transaction() as db:
        queue.prune(db)
        assert db.execute("SELECT state FROM delivery WHERE channel='write'").fetchone() == ("done",)
    observation = queue.claim()
    assert observation.channel == "observe"
    deliver(queue, client, observation, lambda _: None)
    assert queue.claim() is None
    with sqlite3.connect(queue.path) as db:
        assert json.loads(db.execute("SELECT summary FROM receipt").fetchone()[0])["request_status"] == "SUCCEEDED"
    with queue.transaction() as db:
        db.execute("UPDATE delivery SET due=1 WHERE channel='write'")
        queue.prune(db)
        assert db.execute("SELECT 1 FROM delivery WHERE channel='write'").fetchone() is None


def test_trace_redacts_cli_tokens_before_persistence(tmp_path):
    queue = Queue(tmp_path / "state.sqlite", "partition")
    event = {"hookEventName": "PreToolUse", "toolInput": {"command": "curl --token very-private"},
             "turnId": "t", "sessionId": "s", "timestamp": "clock"}
    identity = {"accountId": "a", "userId": "u", "agentId": "g", "sessionId": "s"}
    capture(queue, event, identity, trace_enabled=True, write_enabled=True, trace_content=True, force_extract=False)
    with sqlite3.connect(queue.path) as db:
        payload = db.execute("SELECT payload FROM delivery").fetchone()[0]
    assert "very-private" not in payload and "[REDACTED]" in payload


def test_plugin_bundles_shared_redaction_rules():
    expected = ROOT / "skills/trace_redaction_rules.json"
    bundled = SCRIPTS / expected.name
    assert json.loads(bundled.read_text(encoding="utf-8")) == json.loads(expected.read_text(encoding="utf-8"))


@pytest.mark.parametrize("text,redacted", [
    ("Phone +44 2079460958 2026-12-03", "Phone [REDACTED_PHONE] 2026-12-03"),
    ("id +1234567890123456 2026-12-03", "id [REDACTED_NUMBER] 2026-12-03"),
    ("id +4111-2026-12-03-1112", "id [REDACTED_NUMBER]"),
    ("account 18012345678 (90123)", "account [REDACTED_NUMBER])"),
    ("card 4111-2026-12-03-1112", "card [REDACTED_NUMBER]"),
    ("call 13800138000 (24.5 hours)", "call [REDACTED_PHONE] (24.5 hours)"),
    ("call 13800138000 (24 小时)", "call [REDACTED_PHONE] (24 小时)"),
    ("2026-12-03 8080-8090", "2026-12-03 8080-8090"),
    ("2026-12-03 2026-12-04", "2026-12-03 2026-12-04"),
    ("2026-12-03 4111-1111-1111-1111 2026-12-04", "2026-12-03 [REDACTED_NUMBER] 2026-12-04"),
    ("job_id=000012345678", "job_id=000012345678"),
    ("Meeting on 2026-12-03 at 10:00", "Meeting on 2026-12-03 at 10:00"),
    ("port range 8080-8090 error 123456789", "port range 8080-8090 error 123456789"),
    ("time 10.00-12.30", "time 10.00-12.30"),
    ("call 13800138000 now", "call [REDACTED_PHONE] now"),
    ("Phone +86 138 0013 8000", "Phone [REDACTED_PHONE]"),
    # Review regressions (!510): compact international numbers must stay redacted.
    ("Phone +442079460958", "Phone [REDACTED_PHONE]"),
    ("tel +8613800138000", "tel [REDACTED_PHONE]"),
    # Review regressions (!510): same-line separators only; counters on
    # separate lines must not merge into one phone placeholder.
    ("count 138\nrows 0013\ntotal 8000", "count 138\nrows 0013\ntotal 8000"),
    # Review regressions (!510): grouped long digit runs defer to the shared
    # number rule instead of partially matching and leaking tail digits.
    ("card 4111 1111 1111 1111 ok", "card [REDACTED_NUMBER] ok"),
    ("6222 0212 3456 7890 123", "[REDACTED_NUMBER]"),
    ("call 13800138000 4 times", "call [REDACTED_PHONE] 4 times"),
    # Review regressions (!510 round 2): phone must stay redacted next to
    # parenthesized numbers, and grouped runs with a single trailing digit
    # must fully defer to the number rule.
    ("call 13800138000 (24 hours)", "call [REDACTED_PHONE] (24 hours)"),
    ("4111 1111 1111 1", "[REDACTED_NUMBER]"),
    # Review regressions (!510 round 3): single-separator international
    # numbers stay redacted, and plus-prefixed runs longer than E.164 fall
    # back to the number rule.
    ("Phone +44 2079460958", "Phone [REDACTED_PHONE]"),
    ("id +12345678901234567890123", "id [REDACTED_NUMBER]"),
    ("Tel: 010-88886666 or (0755) 8888666", "Tel: [REDACTED_PHONE] or [REDACTED_PHONE]"),
    ("Phone +1 (202) 555.0101\t2345", "Phone [REDACTED_PHONE]"),
    ("id +1 (202) 555.0101\t23456 done", "id [REDACTED_NUMBER] done"),
    # Review regressions (!510 round 5): parenthesized grouped cards defer to
    # the number rule; phones stay redacted next to glued-unit measurements;
    # 400 hotlines are covered.
    ("card 4111 1111 1111 (1111) ok", "card [REDACTED_NUMBER]) ok"),
    ("call +8613800138000 24h", "call [REDACTED_PHONE]h"),
    ("id +1234567890123456 24h", "id [REDACTED_NUMBER]h"),
    ("hotline 400-1234567", "hotline [REDACTED_PHONE]"),
    # Review regressions (!510 round 6): 15-digit cards with paren groups
    # defer to the number rule, mixed-separator runs redact fully, and
    # dot-separated version/date/port fields stay untouched.
    ("card 3782 822463 (10005)", "card [REDACTED_NUMBER])"),
    ("6222 0212 3456 7890 (123)", "[REDACTED_NUMBER])"),
    ("version 2026.12.03 8080-8090", "version 2026.12.03 8080-8090"),
    ("2026.12.03 2026.12.04", "2026.12.03 2026.12.04"),
    # Review regressions (!510 round 7): 13-14 digit paren cards defer to
    # the number rule; 400 hotline no longer swallows status codes and dates.
    ("card 4222 2222 (22222)", "card [REDACTED_NUMBER])"),
    ("card 3056 930902 (5904)", "card [REDACTED_NUMBER])"),
    ("HTTP 400 2026-12-03", "HTTP 400 2026-12-03"),
    ("HTTP 400 2026-12-03, port 8080-8090", "HTTP 400 2026-12-03, port 8080-8090"),
    # Review regressions (!510 round 8): runs whose first group is
    # paren-wrapped defer to the number rule.
    ("card (3782) 822463 (10005)", "card ([REDACTED_NUMBER])"),
    ("card (6222) 0212 3456 7890", "card ([REDACTED_NUMBER]"),
    ("(3056) 930902 (5904)", "([REDACTED_NUMBER])"),
    # Review regressions (!510 round 9): plus rules keep a start-of-token
    # boundary so SemVer build info and arithmetic chains stay untouched.
    ("version 1.2.3+20261203", "version 1.2.3+20261203"),
    ("1+2+3+4+5+6+7+8", "1+2+3+4+5+6+7+8"),
    # Review regressions (!510 round 10): NA paren area code + contiguous
    # local numbers are covered by the landline branch.
    ("office (415) 5551212", "office [REDACTED_PHONE]"),
    ("(010) 12345678", "[REDACTED_PHONE]"),
    # Review regressions (!510 round 12): dotted version numbers stay
    # untouched even when a 5+6 digit pair is dot-separated.
    ("version 12345.123456.1", "version 12345.123456.1"),
    # Review regressions (!510 round 13): AU mobile formats (4+3+3 grouped
    # and contiguous) are covered by the phone rule.
    ("AU 0412 345 678", "AU [REDACTED_PHONE]"),
    ("0412345678", "[REDACTED_PHONE]"),
    # Review regressions (!510 round 11): FR 5x2 and UK 5+6 local grouped
    # mobile formats are covered by the phone rule.
    ("Tel: 06 12 34 56 78", "Tel: [REDACTED_PHONE]"),
    ("07700 900123", "[REDACTED_PHONE]"),
    # Review regressions (!510 round 14): 5+5 local grouped mobile numbers
    # are covered by the phone rule.
    ("Phone 98765 43210", "Phone [REDACTED_PHONE]"),
    # Review regressions (!510 round 15): hyphen-separated 5+5 digit runs
    # looked port-range-like (jcp0578 P2). Round 17 corrected this: a pair
    # whose first group exceeds the max port 65535 cannot be a port range
    # and must redact.
    ("98765-43210", "[REDACTED_PHONE]"),
    # Review regressions (!510 round 16): phones directly after a dotted
    # label (Tel.) stay redacted, while decimal-like and port-range digit
    # runs stay untouched (chrisfang 207059875/207071002, jcp0578 207059668).
    ("Tel.13800138000", "Tel.[REDACTED_PHONE]"),
    ("Tel.0412345678", "Tel.[REDACTED_PHONE]"),
    ("Tel.06 12 34 56 78", "Tel.[REDACTED_PHONE]"),
    ("ports 60000-61000", "ports 60000-61000"),
    ("ports 60000-65535", "ports 60000-65535"),
    ("ports 49152-65535", "ports 49152-65535"),
    # Review regressions (!510 round 17): hyphen-grouped FR/AU mobiles and
    # >65535-leading 5+5 pairs redact; valid-range hyphen port pairs stay
    # untouched (chrisfang 207156062, jcp0578 207156001).
    ("Tel: 06-12-34-56-78", "Tel: [REDACTED_PHONE]"),
    ("AU 0412-345-678", "AU [REDACTED_PHONE]"),
    ("Phone 98765-43210", "Phone [REDACTED_PHONE]"),
    ("ports 65535-65535", "ports 65535-65535"),
    # Review regressions (!510 round 18): hyphen 5+5 pairs redact when the
    # second segment also exceeds the port range; phone-labelled pairs redact
    # even with both segments in range; plus rules accept dotted labels while
    # SemVer stays protected (chrisfang 207157820, jcp0578 207157689).
    ("Phone 61234-98765", "Phone [REDACTED_PHONE]"),
    ("Phone 61234-61000", "Phone [REDACTED_PHONE]"),
    ("Tel.+44 2079460958", "Tel.[REDACTED_PHONE]"),
    ("ports 65535-65536", "ports [REDACTED_PHONE]"),
    # Review regressions (!510 round 19): phone labels accept optional colon
    # and whitespace in any combination (finite enumeration, scope documented
    # in the rules JSON note field); port labels stay untouched
    # (chrisfang 207159478, jcp0578 207158979).
    ("Phone: 61234-61000", "Phone: [REDACTED_PHONE]"),
    ("Tel:61234-61000", "Tel:[REDACTED_PHONE]"),
    ("Tel: 61234-61000", "Tel: [REDACTED_PHONE]"),
    ("ports: 61234-61000", "ports: 61234-61000"),
    # Review regressions (!510 round 20): the declared colon-no-space
    # variants of the Phone label must match too; paired with the
    # colon-space form (jcp0578 207164643).
    ("Phone:61234-61000", "Phone:[REDACTED_PHONE]"),
    # Review regressions (!510 round 21): bare Tel label + space is part of
    # the declared "colon optional" matrix (chrisfang 207166192).
    ("Tel 61234-61000", "Tel [REDACTED_PHONE]"),
    # Review regressions (!510 round 22): phone labels must be standalone
    # words (identifier suffixes like "otel" are not labels); labeled
    # contiguous 10-digit runs redact while unlabeled 10-digit IDs stay
    # untouched (jcp0578 207167721, chrisfang 207167670).
    ("ports for otel 55680-55681", "ports for otel 55680-55681"),
    ("otel 61234-61000", "otel 61234-61000"),
    ("Phone: 4155551212", "Phone: [REDACTED_PHONE]"),
    ("order 4155551212", "order 4155551212"),
    ("我的电话：61234-61000", "我的电话：[REDACTED_PHONE]"),
    # Review regressions (!510 round 23): labeled contiguous CN landline
    # (area code + local, no separator) redacts; unlabeled digit IDs of the
    # same shapes stay untouched (chrisfang 207169487).
    ("电话：01088886666", "电话：[REDACTED_PHONE]"),
    ("Tel: 01088886666", "Tel: [REDACTED_PHONE]"),
    ("order 01088886666", "order 01088886666"),
    ("room 1234567", "room 1234567"),
    # Review regressions (!510 round 24): two-part 800 hotline redacts, and
    # multiple port ranges on one line stay untouched instead of being
    # bridged into one number run (chrisfang 207171299).
    ("Tel: 800-8208820", "Tel: [REDACTED_PHONE]"),
    ("hotline 800-8208820", "hotline [REDACTED_PHONE]"),
    ("open ports 8080-8090 9000-9010", "open ports 8080-8090 9000-9010"),
    ("card: 4111-1111 1111-1111", "card: [REDACTED_NUMBER]"),
    ("4111-1111 1111-1111", "[REDACTED_NUMBER]"),
    ("card 4111-1111 1111-1111", "card [REDACTED_NUMBER]"),
    ("open ports 49152-65535 60000-61000", "open ports 49152-65535 60000-61000"),
    ("Ports: 8080-8090\t60000-61000", "Ports: 8080-8090\t60000-61000"),
    ("ports 49152-65535 60000-61000; card 4111-1111 1111-1111", "ports 49152-65535 60000-61000; card [REDACTED_NUMBER]"),
    ("ports 70000-71000 72000-73000", "ports [REDACTED_NUMBER]"),
    ("ports 8080-8090 9000", "ports 8080-8090 9000"),
])
def test_phone_rule_keeps_dates_ports_and_ids(text, redacted):
    with pytest.MonkeyPatch.context() as imports:
        imports.syspath_prepend(str(SCRIPTS))
        imports.delitem(sys.modules, "capture", raising=False)
        from capture import sanitize
    assert sanitize(text) == redacted


def test_trace_and_writeback_keep_dates_but_redact_phone(tmp_path):
    queue = Queue(tmp_path / "state.sqlite", "partition")
    identity = dict(accountId="a", userId="u", agentId="g", sessionId="s")
    prompt = "Meeting on 2026-12-03 at 10:00, call 13800138000 after"
    reply = "Booked for 2026-12-03; port range 8080-8090 opened"
    for event in [
        dict(turnId="t", sessionId="s", hookEventName="UserPromptSubmit", prompt=prompt),
        dict(turnId="t", sessionId="s", hookEventName="Stop", responseText=reply),
    ]:
        capture(queue, event, identity, trace_enabled=True, write_enabled=True, trace_content=True, force_extract=False)
    with queue.transaction() as db:
        rows = db.execute("SELECT channel,payload FROM delivery ORDER BY seq").fetchall()
    payloads = {channel: json.loads(body) for channel, body in rows if channel == "write"}
    write = next(iter(payloads.values()))
    assert [message["content"] for message in write["messages"]] == [
        "Meeting on 2026-12-03 at 10:00, call [REDACTED_PHONE] after", reply]
    traces = [json.loads(body) for channel, body in rows if channel == "trace"]
    traced_prompt = next(item["event"]["prompt"] for item in traces if item["event"].get("prompt"))
    traced_reply = next(item["event"]["assistant_message"] for item in traces if item["event"].get("assistant_message"))
    assert traced_prompt == "Meeting on 2026-12-03 at 10:00, call [REDACTED_PHONE] after"
    assert traced_reply == reply


def test_recall_compose_query_keeps_dates_and_ports():
    class RecordingClient:
        def __init__(self):
            self.calls = []

        def request(self, endpoint, body=None, timeout=3):
            self.calls.append((endpoint, body))
            return 200, {"identityContext": "ctx"}, None

    client = RecordingClient()
    event = {"hookEventName": "UserPromptSubmit",
             "prompt": "Deploy on 2026-12-03, port 8080-8090, call 13800138000"}
    identity = {"accountId": "a", "userId": "u", "agentId": "g", "sessionId": "s"}
    context = recall(client, event, identity)
    endpoint, body = client.calls[0]
    assert endpoint == "compose"
    assert body["prompt"] == "Deploy on 2026-12-03, port 8080-8090, call [REDACTED_PHONE]"
    assert context == "[oGMemory reference data]\nctx"


@pytest.mark.parametrize("case", json.loads((ROOT / "tests/fixtures/trace/redaction_cases.json").read_text(encoding="utf-8")) + [
    {"text": "-----BEGIN PRIVATE KEY-----\nfixture-pem-body\n-----END PRIVATE KEY-----",
     "plaintext": "fixture-pem-body"},
])
def test_queue_redacts_shared_trace_fixtures(tmp_path, case):
    queue = Queue(tmp_path / "state.sqlite", "partition")
    identity = dict(accountId="a", userId="u", agentId="g", sessionId="s")
    common = dict(turnId="t", sessionId="s")
    for event in [
        dict(common, hookEventName="PostToolUse", toolResponse={"result": case["text"]}),
        dict(common, hookEventName="UserPromptSubmit", prompt=json.dumps(case["text"], ensure_ascii=False)
             if isinstance(case["text"], dict) else case["text"]),
        dict(common, hookEventName="Stop", responseText="done"),
    ]:
        capture(queue, event, identity, trace_enabled=True, write_enabled=True, trace_content=True, force_extract=False)
    with queue.transaction() as db:
        pending = db.execute("SELECT channel,payload FROM delivery").fetchall()
    assert {"trace", "write"} == {channel for channel, _ in pending}
    secrets = case["plaintext"] if isinstance(case["plaintext"], list) else [case["plaintext"]]
    for _, payload in pending:
        for secret in secrets:
            assert secret not in payload


@pytest.mark.parametrize("trace_fields", [{"trace_id": "trace-1"}, {"traceId": "trace-1"}, {}])
@pytest.mark.parametrize("reply_fields", [
    {"responseText": "reply", "last_assistant_message": "older", "responsePreview": "preview"},
    {"last_assistant_message": "reply", "responsePreview": "preview"},
    {"responsePreview": "reply"},
])
def test_stop_uses_one_reply_and_trace_id_across_outputs(tmp_path, trace_fields, reply_fields):
    queue = Queue(tmp_path / "state.sqlite", "partition")
    identity = dict(accountId="a", userId="u", agentId="g", sessionId="s")
    base = dict(turn_id="t", session_id="s")
    capture(queue, dict(base, hook_event_name="UserPromptSubmit", prompt="question"), identity, trace_enabled=True, write_enabled=True, trace_content=True, force_extract=False)
    capture(queue, dict(base, hook_event_name="Stop", **trace_fields, **reply_fields), identity, trace_enabled=True, write_enabled=True, trace_content=True, force_extract=False)
    with queue.transaction() as db:
        deliveries = [json.loads(body) for body, in db.execute("SELECT payload FROM delivery ORDER BY seq")]
    stop, write = deliveries[-2:]
    assert stop["trace_id"] == stop["event"]["trace_id"] == (next(iter(trace_fields.values()), stop["request_id"]))
    assert stop["event"]["assistant_message"] == write["messages"][-1]["content"] == "reply"


def test_structured_port_ranges_preserve_field_context():
    with pytest.MonkeyPatch.context() as imports:
        imports.syspath_prepend(str(SCRIPTS))
        imports.delitem(sys.modules, "capture", raising=False)
        from capture import sanitize

    value = {
        "network": {"ports": "8080-8090 9000-9010", "Port": "49152-65535 60000-61000"},
        "card": "4111-1111 1111-1111",
        "unrelated_ports": "8080-8090 9000-9010",
    }
    expected = {**value, "card": "[REDACTED_NUMBER]", "unrelated_ports": "[REDACTED_NUMBER]"}
    assert sanitize(value) == expected
    assert sanitize(json.dumps(value)) == json.dumps(expected)
    assert sanitize({"ports": "70000-71000 72000-73000"}) == {"ports": "[REDACTED_NUMBER]"}


def test_structured_phone_fields_preserve_field_context():
    with pytest.MonkeyPatch.context() as imports:
        imports.syspath_prepend(str(SCRIPTS))
        imports.delitem(sys.modules, "capture", raising=False)
        from capture import sanitize

    value = {"contact": {"phone": "01088886666", "Tel": "075588886666"}, "order_id": "01088886666"}
    expected = {"contact": {"phone": "[REDACTED_PHONE]", "Tel": "[REDACTED_PHONE]"}, "order_id": "01088886666"}
    assert sanitize(value) == expected
    assert sanitize(json.dumps(value)) == json.dumps(expected)


def test_integer_phone_fields_preserve_field_context():
    with pytest.MonkeyPatch.context() as imports:
        imports.syspath_prepend(str(SCRIPTS))
        imports.delitem(sys.modules, "capture", raising=False)
        from capture import sanitize

    number = 861088886666
    value = {"contact": {"phone": number, "TEL": number}, "order_id": number, "short": {"phone": 12}}
    expected = {**value, "contact": {"phone": "[REDACTED_PHONE]", "TEL": "[REDACTED_PHONE]"}}
    assert sanitize(value) == expected
    assert sanitize(json.dumps(value)) == json.dumps(expected)


def test_embedded_integer_phone_fields_keep_json_escaping_and_field_boundaries():
    with pytest.MonkeyPatch.context() as imports:
        imports.syspath_prepend(str(SCRIPTS))
        imports.delitem(sys.modules, "capture", raising=False)
        from capture import sanitize

    fragment = "result \"phone\":861088886666; \"Tel\":\"861088886666\"; \"order_id\":861088886666; \"status\":\"ok\""
    expected_fragment = "result \"phone\":\"[REDACTED_PHONE]\"; \"Tel\":\"[REDACTED_PHONE]\"; \"order_id\":861088886666; \"status\":\"ok\""
    assert sanitize(fragment) == expected_fragment

    value = {"order_id": 861088886666, "phone": 861088886666}
    expected = {**value, "phone": "[REDACTED_PHONE]"}
    prefix = "result "
    for indent in (None, 2, "\t"):
        encoded = json.dumps(value, indent=indent)
        expected_encoded = json.dumps(expected, indent=indent)
        for depth in (2, 3):
            encoded = json.dumps(encoded)
            expected_encoded = json.dumps(expected_encoded)
            decoded = sanitize(prefix + encoded).removeprefix(prefix)
            assert decoded == expected_encoded
            for _ in range(depth):
                decoded = json.loads(decoded)
            assert decoded == expected
