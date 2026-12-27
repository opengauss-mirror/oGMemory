import io
import socket
import ssl
import time
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore, Event, Thread
from time import sleep
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler

import pytest

import core.operation_deadline as deadline
import providers.decision.client as module
from core.errors import OperationDeadlineExceededError
from extraction.jev_tool_selector import JevToolSelector
from providers.decision import DecisionConfig, DecisionError, JevDecisionClient
from retrieval.decision_reranker import rerank_evidence

QUESTION = {"q": {"type": "noul", "instructions": "Relevant?"}}

RESPONSE = b'{"answers":{"q":{"type":"noul","noul":0.8}}}'


def pinned_client(serve_at=None, **kwargs):
    endpoint = (
        "https://api.typesafe.ai" if serve_at is None
        else f"http://127.0.0.1:{serve_at.server_port}"
    )
    return JevDecisionClient(DecisionConfig(endpoint, "jev-1.14.0", **kwargs))


def client(url="http://example.invalid", **kwargs):
    return JevDecisionClient(DecisionConfig(base_url=url, model="test", **kwargs))


@pytest.mark.parametrize("remaining,configured,expected", [(1, 30, 1), (10, 2, 2), (None, 7, 7)])
def test_timeout_is_bounded(monkeypatch, remaining, configured, expected):
    monkeypatch.setattr(deadline, "monotonic", lambda: 100.0)
    monkeypatch.setattr(module.time, "monotonic", lambda: 100.0)
    send = Mock(return_value=io.BytesIO(RESPONSE))
    monkeypatch.setattr("providers.decision.client._open_once", send)
    with deadline.operation_deadline(remaining):
        client(timeout_seconds=configured).evaluate({}, QUESTION)
    assert send.call_args.kwargs["timeout"] == expected


@pytest.mark.parametrize("expired_before_request", [False, True])
def test_deadline_prevents_or_classifies_network_failure(monkeypatch, expired_before_request):
    clock = [100.0]
    monkeypatch.setattr(deadline, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])

    def fail(*args, **kwargs):
        clock[0] = 102.0
        raise TimeoutError("synthetic timeout")

    send = Mock(side_effect=fail)
    monkeypatch.setattr("providers.decision.client._open_once", send)
    with deadline.operation_deadline(1), pytest.raises(OperationDeadlineExceededError):
        if expired_before_request:
            clock[0] = 102.0
        client().evaluate({}, QUESTION)
    assert send.call_count == (0 if expired_before_request else 1)


@pytest.fixture
def serve():
    servers = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.server.received.append((self.path, self.headers.get("Authorization")))
            location = self.server.location if self.path == "/v1/systemone" else None
            body, encoding = (
                self.server.responses.pop(0) if self.server.responses else (RESPONSE, None)
            )
            self.send_response(
                self.server.redirect_status if location
                else getattr(self.server, "response_status", 200)
            )
            if getattr(self.server, "retry_after", None):
                self.send_header("Retry-After", self.server.retry_after)
            if location:
                self.send_header("Location", location)
            if encoding:
                self.send_header("Content-Encoding", encoding)
            self.send_header("Content-Length", str(0 if location else len(body)))
            self.end_headers()
            if not location and getattr(self.server, "drip_delay", None):
                try:
                    for offset in range(0, len(body), 3):
                        self.wfile.write(body[offset:offset + 3])
                        self.wfile.flush()
                        sleep(self.server.drip_delay)
                except OSError:
                    pass
            elif not location:
                self.wfile.write(body)

        def do_POST(self):
            self.server.request_bodies.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.do_GET()

        def log_message(self, *args):
            pass

    def start(handler=Handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.received, server.location = [], None
        server.request_bodies, server.responses = [], []
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        servers.append((server, thread))
        return server

    yield start
    for server, thread in reversed(servers):
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


@pytest.mark.parametrize(
    "status,cross_origin", [(code, True) for code in (301, 302, 303, 307, 308)] + [(303, False)]
)
def test_redirect_is_not_replayed_or_forwarded(serve, status, cross_origin):
    source = serve()
    target = serve() if cross_origin else source
    source.location = f"http://127.0.0.1:{target.server_port}/target"
    source.redirect_status = status
    url = f"http://127.0.0.1:{source.server_port}"
    with pytest.raises(DecisionError) as caught:
        client(url, api_key="synthetic-key").evaluate({}, QUESTION)
    assert source.received == [("/v1/systemone", "Bearer synthetic-key")]
    if cross_origin:
        assert target.received == []
    assert caught.value.status_code == status and "synthetic-key" not in str(caught.value)


@pytest.mark.parametrize(
    "raw",
    [
        {"answers": {}},
        {"answers": {"q": {"type": "noul", "noul": 0.8}}, "usage": {"truncated": True}},
    ],
)
def test_late_protocol_error_propagates_deadline(monkeypatch, raw):
    clock = [100.0]
    monkeypatch.setattr(deadline, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])

    def respond(payload):
        clock[0] = 102.0
        return raw

    obj = JevDecisionClient(
        DecisionConfig(base_url="http://example.invalid", model="test"), transport=respond
    )
    with deadline.operation_deadline(1), pytest.raises(OperationDeadlineExceededError):
        obj.evaluate({}, QUESTION)
    assert obj.token_tracker.snapshot().llm_calls == 1


@pytest.mark.parametrize("phase", ["body", "headers", "chunk_size", "trailers"])
def test_explicit_timeout_bounds_progressive_http_response(serve, phase):
    class SlowHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            try:
                if phase == "headers":
                    prefix, slow = b"HTTP/1.1 200 OK\r\nX-Slow: ", b"x" * 60
                elif phase == "body":
                    prefix = (
                        b"HTTP/1.1 200 OK\r\nContent-Length: "
                        + str(len(RESPONSE)).encode() + b"\r\n\r\n"
                    )
                    slow = RESPONSE
                else:
                    prefix = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                    if phase == "trailers":
                        prefix += (
                            hex(len(RESPONSE))[2:].encode()
                            + b"\r\n" + RESPONSE + b"\r\n0\r\nX-Slow: "
                        )
                    slow = b"0" * 60 if phase == "chunk_size" else b"x" * 60
                self.connection.sendall(prefix)
                for byte in slow:
                    self.connection.sendall(bytes([byte]))
                    time.sleep(0.03)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    server = serve(SlowHandler)
    started = time.monotonic()
    with pytest.raises(DecisionError):
        client(f"http://127.0.0.1:{server.server_port}").evaluate({}, QUESTION, timeout=0.2)
    assert time.monotonic() - started < 0.8


@pytest.fixture
def proxies(monkeypatch):
    original_build = module.build_opener
    monkeypatch.setattr("urllib.request.proxy_bypass", lambda host: False)
    def install(mapping):
        monkeypatch.setattr(module, "build_opener", lambda *handlers: original_build(
            ProxyHandler(mapping), *handlers))
    return install


@pytest.mark.parametrize("phase", ["connect", "tls"])
@pytest.mark.parametrize("outer_deadline", [False, True])
def test_https_proxy_stalls_obey_absolute_deadline(proxies, phase, outer_deadline):
    """Exercise native CONNECT and real TLS against a controlled local proxy."""

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    stopped, handshake_seen = Event(), Event()
    errors = []

    def proxy():
        try:
            with listener.accept()[0] as peer:
                peer.settimeout(2)
                request = b""
                while b"\r\n\r\n" not in request:
                    data = peer.recv(4096)
                    if not data:
                        raise EOFError("client closed before CONNECT headers")
                    request += data
                assert request.startswith(b"CONNECT target.invalid:443 ")
                if phase == "tls":
                    # Spend most of the request budget before TLS starts.
                    time.sleep(0.25)
                    peer.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    if peer.recv(4096):
                        handshake_seen.set()
                stopped.wait(2)
        except BaseException as exc:
            errors.append(exc)

    thread = Thread(target=proxy, daemon=True)
    thread.start()
    proxies({"https": f"http://127.0.0.1:{listener.getsockname()[1]}"})
    obj = client("https://target.invalid")
    try:
        started = time.monotonic()
        expected = OperationDeadlineExceededError if outer_deadline else DecisionError
        with deadline.operation_deadline(0.5 if outer_deadline else None):
            with pytest.raises(expected) as caught:
                obj.evaluate({}, QUESTION, timeout=2 if outer_deadline else 0.5)
        assert time.monotonic() - started < 0.7
        if not outer_deadline:
            # A stalled proxy is still a retryable request timeout, not a refusal.
            assert_request_timeout(caught.value)
        assert obj.token_tracker.snapshot().llm_calls == 1
        if phase == "tls":
            assert handshake_seen.is_set()
    finally:
        stopped.set()
        listener.close()
        thread.join(timeout=3)
    assert not thread.is_alive()
    assert not errors



@pytest.mark.parametrize(
    "status,reason,retry_after",
    [
        (407, "Proxy Authentication Required", None),
        (401, "Unauthorized", None),
        (403, "Forbidden", None),
        (429, "Too Many Requests", "7"),
        (502, "Bad Gateway", None),
        (503, "Service Unavailable", "3"),
    ],
)
@pytest.mark.parametrize("method", ["evaluate", "submit_noul"])
def test_https_proxy_connect_refusal_keeps_http_status(
    proxies, status, reason, retry_after, method,
):
    """A proxy refusing CONNECT answered over HTTP; it is not a transport failure."""

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    requests, errors = [], []

    def proxy():
        try:
            with listener.accept()[0] as peer:
                peer.settimeout(2)
                request = b""
                while b"\r\n\r\n" not in request:
                    data = peer.recv(4096)
                    if not data:
                        raise EOFError("client closed before CONNECT headers")
                    request += data
                requests.append(request)
                head = f"HTTP/1.1 {status} {reason}\r\n"
                if status == 407:
                    head += 'Proxy-Authenticate: Basic realm="proxy"\r\n'
                if retry_after is not None:
                    head += f"Retry-After: {retry_after}\r\n"
                peer.sendall((head + "Content-Length: 0\r\n\r\n").encode())
                peer.recv(4096)
        except BaseException as exc:
            errors.append(exc)

    thread = Thread(target=proxy, daemon=True)
    thread.start()
    proxies({"https": f"http://127.0.0.1:{listener.getsockname()[1]}"})
    obj = client("https://target.invalid")
    try:
        with pytest.raises(DecisionError) as caught:
            invoke_noul(obj, method, deadline=time.monotonic() + 2)
    finally:
        listener.close()
        thread.join(timeout=3)
    assert not thread.is_alive()
    assert not errors
    assert len(requests) == 1
    assert requests[0].startswith(b"CONNECT target.invalid:443 ")
    assert type(caught.value) is DecisionError
    assert caught.value.status_code == status
    assert caught.value.retry_after == retry_after
    assert caught.value.retryable_transport is False
    assert reason not in str(caught.value)
    assert obj.token_tracker.snapshot().llm_calls == 1
    assert obj.token_tracker.decision_status()["failed_calls"] == 1


def test_tcp_address_attempts_share_remaining_budget(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    targets = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port))
               for port in (1, 2)]
    monkeypatch.setattr(module.socket, "getaddrinfo", Mock(return_value=targets))
    first, second = Mock(), Mock()
    def fail(target):
        clock[0] = 100.7
        raise OSError("first address failed")
    first.connect.side_effect = fail
    factory = Mock(side_effect=[first, second])
    monkeypatch.setattr(module.socket, "socket", factory)
    owner = module._SocketDeadline(101.0)
    assert owner.create_connection(("test.invalid", 443), source_address=("127.0.0.1", 0)) is second
    assert second.settimeout.call_args.args[0] == pytest.approx(0.3)
    second.connect.assert_called_once_with(targets[1][4])
    first.close.assert_called_once()
    second.bind.assert_called_once_with(("127.0.0.1", 0))


@pytest.mark.parametrize(
    "timeout", [False, True, 0, -1.0, float("nan"), float("inf"), "5", 10**500]
)
@pytest.mark.parametrize("questions", [{}, QUESTION], ids=["empty", "nonempty"])
def test_evaluate_rejects_invalid_timeout(timeout, questions):
    with pytest.raises(DecisionError):
        client().evaluate({}, questions, timeout=timeout)


@pytest.mark.parametrize("outer_deadline", [False, True])
@pytest.mark.parametrize("proxy", [False, True])
def test_blocking_dns_obeys_explicit_deadline(monkeypatch, proxies, outer_deadline, proxy):
    # Load the trust store before measuring the DNS deadline.
    context = ssl.create_default_context()
    monkeypatch.setattr(ssl, "_create_default_https_context", lambda: context)
    slots = BoundedSemaphore(1)
    monkeypatch.setattr(module, "_DNS_SLOTS", slots)
    entered, release, finished = Event(), Event(), Event()
    resolved = []
    def resolve(host, port, *args):
        resolved.append(host)
        entered.set()
        try:
            release.wait()
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port))]
        finally:
            finished.set()
    monkeypatch.setattr(module.socket, "getaddrinfo", resolve)
    connect = Mock(side_effect=AssertionError("late DNS result must not connect"))
    monkeypatch.setattr(module.socket, "socket", connect)
    proxies({"https": "http://proxy.invalid:8080"} if proxy else {})
    done, errors = Event(), []
    obj = client("https://target.invalid")
    def evaluate():
        try:
            with deadline.operation_deadline(0.06 if outer_deadline else None):
                obj.evaluate({}, QUESTION, timeout=1 if outer_deadline else 0.06)
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()
    caller = Thread(target=evaluate, daemon=True)
    caller.start()
    try:
        assert entered.wait(1)
        assert done.wait(0.4), "evaluate remained blocked in OS DNS past its budget"
        expected = OperationDeadlineExceededError if outer_deadline else DecisionError
        assert len(errors) == 1 and isinstance(errors[0], expected)
        assert "invalid" not in str(errors[0])
        assert resolved == ["proxy.invalid" if proxy else "target.invalid"]
        assert obj.token_tracker.snapshot().llm_calls == 1
        # An abandoned resolver retains its slot until the OS lookup returns.
        with pytest.raises(DecisionError):
            obj.evaluate({}, QUESTION, timeout=0.06)
        assert len(resolved) == 1 and not slots.acquire(blocking=False)
    finally:
        release.set()
        caller.join(1)
        assert finished.wait(1)
    connect.assert_not_called()
    assert slots.acquire(timeout=1)
    slots.release()
@pytest.mark.parametrize("kind", ["noul", "choice"])
def test_generic_call_timeout_covers_a_trickling_response(serve, kind):
    from time import monotonic

    source = serve()
    source.drip_delay = 0.06
    obj = client(f"http://127.0.0.1:{source.server_port}", timeout_seconds=0.2)
    started = monotonic()
    with pytest.raises(DecisionError) as caught:
        if kind == "noul":
            obj.evaluate({}, QUESTION)
        else:
            obj.evaluate_choice({}, {"q": {"type": "choice", "instructions": "Choose",
                                          "criteria": {"yes": "Useful", "no": "Unrelated"}}})
    assert caught.value.retryable_transport
    assert monotonic() - started < 0.9
    assert obj.token_tracker.snapshot().llm_calls == 1


@pytest.mark.parametrize(
    ("bad_body", "encoding"),
    [
        (b"not gzip", "gzip"),
        (b"[" * 10000 + b"0" + b"]" * 10000, None),
    ],
    ids=["invalid-gzip", "excessive-json-nesting"],
)
def test_undecodable_response_is_classified_without_automatic_retry(
    serve, bad_body, encoding,
):
    source = serve()
    source.responses = [(bad_body, encoding)]
    decision = pinned_client(source, api_key="synthetic-key")
    with pytest.raises(module.InvalidDecisionResponseError):
        decision.evaluate({}, QUESTION)
    assert source.received == [("/v1/systemone", "Bearer synthetic-key")]
    assert decision.token_tracker.snapshot().llm_calls == 1
    assert decision.token_tracker.decision_status()["failed_calls"] == 1


@pytest.mark.parametrize("status", [401, 403, 404, 429])
@pytest.mark.parametrize("kind", ["noul", "choice"])
def test_http_response_errors_are_not_transport_failures(serve, status, kind):
    source = serve()
    source.response_status = status
    source.retry_after = "0"
    decision = pinned_client(source)
    with pytest.raises(DecisionError) as caught:
        if kind == "noul":
            decision.evaluate({}, QUESTION)
        else:
            decision.evaluate_choice({}, {"q": {
                "type": "choice", "instructions": "Choose",
                "criteria": {"yes": "Useful", "no": "Unrelated"},
            }})
    assert len(source.received) == 1
    assert caught.value.status_code == status
    assert caught.value.retry_after == "0"
    assert caught.value.retryable_transport is False


@pytest.mark.parametrize("blocked", ["http", "certificate"])
@pytest.mark.parametrize("wrapper", ["direct", "cause", "context", "reason"])
def test_non_transport_error_chains_are_not_retryable(blocked, wrapper):
    error = (
        HTTPError("http://example.invalid", 401, "Unauthorized", None, None)
        if blocked == "http" else ssl.SSLCertVerificationError("certificate rejected")
    )
    if wrapper == "reason":
        error = URLError(error)
    elif wrapper != "direct":
        outer = OSError("wrapped error")
        if wrapper == "cause":
            outer.__cause__ = error
        else:
            outer.__context__ = error
        error = outer

    def fail(_):
        raise error

    decision = JevDecisionClient(
        DecisionConfig("https://api.typesafe.ai", "jev-1.14.0"), transport=fail,
    )
    with pytest.raises(DecisionError) as caught:
        decision.evaluate({}, QUESTION)
    assert caught.value.retryable_transport is False


def test_real_connection_disconnect_remains_retryable(serve):
    class DisconnectHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.server.received.append(self.path)
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()

        def log_message(self, *args):
            pass

    source = serve(DisconnectHandler)
    decision = pinned_client(source)
    with pytest.raises(DecisionError) as caught:
        decision.evaluate({}, QUESTION)
    assert caught.value.status_code is None
    assert caught.value.retry_after is None
    assert caught.value.retryable_transport is True
    assert len(source.received) == 1


@pytest.mark.parametrize("error", [TimeoutError(), ConnectionResetError(), IncompleteRead(b"x", 2)])
def test_transport_failures_remain_retryable(error):
    assert module._retryable_transport(error) is True


@pytest.mark.parametrize("status", [401, 403, 404, 429])
def test_legacy_reranker_preserves_single_request_on_http_errors(serve, status):
    source = serve()
    source.response_status = status
    decision = pinned_client(source)
    items = [{"uri": "a", "content": "alpha"}, {"uri": "b", "content": "beta"}]
    result, stats = rerank_evidence("query", items, decision)
    assert result == items
    assert stats["fallback"] and stats["status_code"] == status
    assert stats["request_count"] == len(source.received) == 1
    assert decision.token_tracker.snapshot().llm_calls == 1


@pytest.mark.parametrize("method", ["evaluate", "submit_noul"])
@pytest.mark.parametrize(
    "explicit,outer,expected",
    [(20, None, 2), (1, None, 1), (20, 0.5, 0.5), (None, None, 2)],
)
def test_request_uses_earliest_deadline(monkeypatch, method, explicit, outer, expected):
    monkeypatch.setattr(deadline, "monotonic", lambda: 100.0)
    monkeypatch.setattr(module.time, "monotonic", lambda: 100.0)
    send = Mock(return_value=io.BytesIO(RESPONSE))
    monkeypatch.setattr(module, "_open_once", send)
    decision = client(timeout_seconds=2)
    end = None if explicit is None else 100.0 + explicit
    with deadline.operation_deadline(outer):
        if method == "evaluate":
            decision.evaluate({}, QUESTION, deadline=end)
        else:
            decision.submit_noul(
                decision.prepare_noul({}, QUESTION), QUESTION,
                deadline=end, on_attempt=None, on_response=None,
            )
    assert send.call_args.kwargs["timeout"] == expected


@pytest.mark.parametrize("failure", [None, "http", "protocol"])
def test_response_callback_error_preserves_usage_and_primary_error(serve, failure):
    source = serve()
    source.responses = [(
        b'{"answers":{"q":{"type":"noul","noul":0.8}},'
        b'"usage":{"input_tokens":11,"output_tokens":3}}', None,
    )]
    if failure == "http":
        source.response_status = 429
    elif failure == "protocol":
        source.responses = [(
            b'{"answers":{},"usage":{"input_tokens":11,"output_tokens":3}}', None,
        )]
    decision = pinned_client(source)
    callback_error = RuntimeError("response callback failed")
    callback = Mock(side_effect=callback_error)
    expected = DecisionError if failure else RuntimeError
    with pytest.raises(expected) as caught:
        decision.submit_noul(
            decision.prepare_noul({}, QUESTION), QUESTION,
            deadline=None, on_attempt=None, on_response=callback,
        )
    snapshot = decision.token_tracker.snapshot()
    assert snapshot.llm_calls == 1
    assert (snapshot.input_tokens, snapshot.output_tokens) == (
        (0, 0) if failure == "http" else (11, 3)
    )
    assert decision.token_tracker.decision_status()["failed_calls"] == int(bool(failure))
    assert len(source.received) == callback.call_count == 1
    if failure == "http":
        assert caught.value.status_code == 429
    elif failure == "protocol":
        assert isinstance(caught.value, module.InvalidDecisionResponseError)
    else:
        assert caught.value is callback_error


@pytest.mark.parametrize("injected", [False, True])
@pytest.mark.parametrize("callback_name", ["on_attempt", "validate"])
@pytest.mark.parametrize(
    "error_type",
    [OSError, TimeoutError, RuntimeError, DecisionError, OperationDeadlineExceededError],
)
def test_local_callback_failure_is_not_a_transport_attempt(
    monkeypatch, injected, callback_name, error_type,
):
    send = Mock(return_value=io.BytesIO(RESPONSE))
    monkeypatch.setattr(module, "_open_once", send)
    transport = Mock(return_value={"answers": {"q": {"type": "noul", "noul": 0.8}}})
    decision = client()
    if injected:
        decision._transport = transport
    error = error_type("local callback failed")
    callback = Mock(side_effect=error)
    on_response = Mock()
    record = Mock(wraps=decision.token_tracker.record_response)
    monkeypatch.setattr(decision.token_tracker, "record_response", record)
    with pytest.raises(Exception) as caught:
        decision.submit_noul(
            decision.prepare_noul({}, QUESTION), QUESTION, deadline=None,
            on_response=on_response, **{callback_name: callback},
            **({"on_attempt": None} if callback_name == "validate" else {}),
        )
    assert caught.value is error
    callback.assert_called_once_with()
    send.assert_not_called()
    transport.assert_not_called()
    on_response.assert_not_called()
    record.assert_not_called()
    assert decision.token_tracker.snapshot().llm_calls == 0


@pytest.mark.parametrize("injected", [False, True])
@pytest.mark.parametrize("callback_name", ["on_attempt", "validate"])
@pytest.mark.parametrize("budget", ["explicit", "operation", "configured"])
def test_callback_exhausting_deadline_does_not_start_transport(
    monkeypatch, injected, callback_name, budget,
):
    clock = [100.0]
    monkeypatch.setattr(deadline, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    send = Mock(return_value=io.BytesIO(RESPONSE))
    monkeypatch.setattr(module, "_open_once", send)
    transport = Mock(return_value={"answers": {"q": {"type": "noul", "noul": 0.8}}})
    decision = client(timeout_seconds=2)
    if injected:
        decision._transport = transport

    def exhaust():
        clock[0] = 103.0

    callback = Mock(side_effect=exhaust)
    on_response = Mock()
    record = Mock(wraps=decision.token_tracker.record_response)
    monkeypatch.setattr(decision.token_tracker, "record_response", record)
    expected = OperationDeadlineExceededError if budget == "operation" else DecisionError
    with deadline.operation_deadline(1 if budget == "operation" else None):
        with pytest.raises(expected) as caught:
            decision.submit_noul(
                decision.prepare_noul({}, QUESTION), QUESTION,
                deadline=101.0 if budget == "explicit" else None,
                on_response=on_response, **{callback_name: callback},
                **({"on_attempt": None} if callback_name == "validate" else {}),
            )
    assert type(caught.value) is expected
    if budget != "operation":
        assert_request_timeout(caught.value)
    callback.assert_called_once_with()
    send.assert_not_called()
    transport.assert_not_called()
    on_response.assert_not_called()
    record.assert_not_called()
    assert decision.token_tracker.snapshot().llm_calls == 0


@pytest.mark.parametrize("injected", [False, True])
@pytest.mark.parametrize("failed", [False, True])
def test_sent_request_preserves_callbacks_and_accounting(monkeypatch, injected, failed):
    raw = {"answers": {"q": {"type": "noul", "noul": 0.8}}}
    events = []

    def respond(*args, **kwargs):
        events.append("transport")
        if failed:
            raise OSError("connection failed")
        return raw if injected else io.BytesIO(RESPONSE)

    send = Mock(side_effect=respond)
    monkeypatch.setattr(module, "_open_once", send)
    decision = client()
    if injected:
        decision._transport = send
    on_attempt = Mock(side_effect=lambda: events.append("attempt"))
    on_response = Mock(side_effect=lambda response: events.append("response"))
    record = Mock(wraps=decision.token_tracker.record_response)
    monkeypatch.setattr(decision.token_tracker, "record_response", record)

    def submit():
        return decision.submit_noul(
            decision.prepare_noul({}, QUESTION), QUESTION, deadline=None,
            on_attempt=on_attempt, on_response=on_response,
        )

    if failed:
        with pytest.raises(DecisionError) as caught:
            submit()
        assert caught.value.retryable_transport is True
    else:
        assert submit().answers == {"q": 0.8}
    assert events == ["attempt", "transport", "response"]
    on_attempt.assert_called_once_with()
    send.assert_called_once()
    response = None if failed else raw
    on_response.assert_called_once_with(response)
    record.assert_called_once_with(response, failed=failed)
    assert decision.token_tracker.snapshot().llm_calls == 1
    assert decision.token_tracker.decision_status()["failed_calls"] == int(failed)


def assert_request_timeout(error):
    assert type(error) is DecisionError
    assert error.error_type == "TimeoutError"
    assert error.root_error_type == "TimeoutError"
    assert error.status_code is None
    assert error.retry_after is None
    assert error.retryable_transport is True


def invoke_noul(decision, method, **kwargs):
    if method == "evaluate":
        return decision.evaluate({}, QUESTION, **kwargs)
    return decision.submit_noul(
        decision.prepare_noul({}, QUESTION), QUESTION,
        on_attempt=None, on_response=None, **kwargs,
    )


@pytest.mark.parametrize("method", ["evaluate", "submit_noul"])
@pytest.mark.parametrize("outer", [False, True], ids=["request", "operation"])
@pytest.mark.parametrize(
    "prefix",
    [
        b"HTTP/1.1 200 OK\r\n\r\n",
        b'HTTP/1.1 200 OK\r\n\r\n{"answers":',
        b'HTTP/1.1 200 OK\r\n\r\n{"text":"\xe4\xb8',
        b"HTTP/1.",
        b"HTTP/1.1 200 OK\r\nX-Unfinished: value",
        b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\n{",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n",
    ],
    ids=["empty", "half-json", "half-utf8", "status-line", "headers",
         "content-length", "chunk-data", "chunk-end"],
)
def test_incomplete_http_deadline_classification(serve, method, outer, prefix):
    received = Event()
    release = Event()

    class IncompleteHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.server.received.append(self.path)
            received.set()
            self.connection.sendall(prefix)
            release.wait(2)

        def log_message(self, *args):
            pass

    source = serve(IncompleteHandler)
    decision = pinned_client(source)
    expected = OperationDeadlineExceededError if outer else DecisionError
    started = time.monotonic()
    try:
        with deadline.operation_deadline(0.15 if outer else None):
            with pytest.raises(expected) as caught:
                invoke_noul(decision, method, deadline=started + (1 if outer else 0.15))
        assert type(caught.value) is expected
        if not outer:
            assert caught.value.retryable_transport is True
        assert time.monotonic() - started < 0.9
        # The client deadline can expire before the handler thread runs.
        # Synchronize only after measuring the client timeout.
        assert received.wait(1), "server did not receive the request"
        assert source.received == ["/v1/systemone"]
        assert decision.token_tracker.snapshot().llm_calls == 1
    finally:
        release.set()


@pytest.mark.parametrize(
    "prefix,error_type,retryable",
    [
        (b'HTTP/1.1 200 OK\r\n\r\n{"answers":',
         module.InvalidDecisionResponseError, None),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{", DecisionError, True),
        (b"HTTP/1.1 200 OK\r\n\r\ninvalid JSON", module.InvalidDecisionResponseError, None),
        (b"invalid status\r\n", DecisionError, False),
    ],
    ids=["early-close", "incomplete-length", "invalid-json", "bad-status"],
)
def test_early_http_failure_keeps_original_classification(serve, prefix, error_type, retryable):
    class EarlyCloseHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.server.received.append(self.path)
            self.connection.sendall(prefix)
            self.close_connection = True

        def log_message(self, *args):
            pass

    source = serve(EarlyCloseHandler)
    decision = pinned_client(source, timeout_seconds=2)
    with pytest.raises(error_type) as caught:
        decision.evaluate({}, QUESTION)
    assert type(caught.value) is error_type
    assert getattr(caught.value, "retryable_transport", None) is retryable
    assert source.received == ["/v1/systemone"]


@pytest.fixture
def decision_clock(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(deadline, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    return clock


@pytest.mark.parametrize("method", ["evaluate", "submit_noul"])
@pytest.mark.parametrize("budget", ["configured", "explicit", "operation"])
@pytest.mark.parametrize("raw", [{}, {"usage": {"truncated": True}}], ids=["empty", "truncated"])
def test_late_transport_protocol_error_obeys_effective_deadline(decision_clock, method, budget, raw):
    def respond(payload):
        decision_clock[0] = 102.0
        return raw

    decision = client(timeout_seconds=1 if budget == "configured" else 10)
    decision._transport = respond
    expected = OperationDeadlineExceededError if budget == "operation" else DecisionError
    with deadline.operation_deadline(1 if budget == "operation" else None):
        with pytest.raises(expected) as caught:
            invoke_noul(decision, method, deadline=101.0 if budget == "explicit" else None)
    assert type(caught.value) is expected
    if budget != "operation":
        assert caught.value.retryable_transport is True
        assert caught.value.error_type == "TimeoutError"
    assert decision.token_tracker.snapshot().llm_calls == 1


@pytest.mark.parametrize("method", ["evaluate", "submit_noul"])
@pytest.mark.parametrize("path", ["transport", "post"])
@pytest.mark.parametrize("blocked", ["http", "certificate"])
@pytest.mark.parametrize("budget", ["configured", "explicit", "operation", "unexpired"])
def test_transport_exception_deadline_precedence(
    monkeypatch, decision_clock, method, path, blocked, budget,
):
    error = (
        HTTPError("http://example.invalid", 401, "Unauthorized", None, None)
        if blocked == "http" else ssl.SSLCertVerificationError("certificate rejected")
    )

    def fail(*args, **kwargs):
        if budget != "unexpired":
            decision_clock[0] = 102.0
        raise error

    decision = client(timeout_seconds=1 if budget == "configured" else 10)
    send = Mock(side_effect=fail)
    if path == "transport":
        decision._transport = send
    else:
        monkeypatch.setattr(module, "_open_once", send)
    record = Mock(wraps=decision.token_tracker.record_response)
    monkeypatch.setattr(decision.token_tracker, "record_response", record)
    expected = OperationDeadlineExceededError if budget == "operation" else DecisionError
    with deadline.operation_deadline(1 if budget == "operation" else None):
        with pytest.raises(expected) as caught:
            invoke_noul(decision, method, deadline=101.0 if budget == "explicit" else None)
    assert type(caught.value) is expected
    if budget != "operation":
        expired = budget != "unexpired"
        assert caught.value.error_type == ("TimeoutError" if expired else type(error).__name__)
        assert caught.value.status_code == (401 if not expired and blocked == "http" else None)
        assert caught.value.retryable_transport is expired
    send.assert_called_once()
    record.assert_called_once_with(None, failed=True)
    assert decision.token_tracker.snapshot().llm_calls == 1
    assert decision.token_tracker.decision_status()["failed_calls"] == 1


@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.parametrize("outer", [False, True])
def test_response_parsing_expiry_wins_over_protocol_result(monkeypatch, decision_clock, raises, outer):
    original_parse = module._parse_response

    def parse(raw, questions, kind):
        decision_clock[0] = 102.0
        return original_parse({} if raises else raw, questions, kind)

    monkeypatch.setattr(module, "_parse_response", parse)
    decision = client(timeout_seconds=1)
    decision._transport = lambda payload: {"answers": {"q": {"type": "noul", "noul": 0.8}}}
    expected = OperationDeadlineExceededError if outer else DecisionError
    with deadline.operation_deadline(1 if outer else None):
        with pytest.raises(expected) as caught:
            decision.evaluate({}, QUESTION)
    assert type(caught.value) is expected
    if not outer:
        assert caught.value.retryable_transport is True


@pytest.mark.parametrize("callback_name", ["validate", "on_attempt"])
@pytest.mark.parametrize("error_type", [OSError, RuntimeError, module.UsagePersistenceError])
@pytest.mark.parametrize("expired", [False, True])
def test_pre_callback_exception_checks_operation_exit(
    monkeypatch, decision_clock, callback_name, error_type, expired,
):
    decision = client()
    transport = Mock()
    decision._transport = transport
    send = Mock()
    monkeypatch.setattr(module, "_open_once", send)
    error = error_type("callback failure")

    def callback():
        if expired:
            decision_clock[0] = 102.0
        raise error

    record = Mock(wraps=decision.token_tracker.record_response)
    monkeypatch.setattr(decision.token_tracker, "record_response", record)
    # A usage persistence failure is never re-labelled as an operation timeout.
    masked = expired and error_type is not module.UsagePersistenceError
    with deadline.operation_deadline(1):
        with pytest.raises(OperationDeadlineExceededError if masked else error_type) as caught:
            decision.submit_noul(
                decision.prepare_noul({}, QUESTION), QUESTION, deadline=None,
                on_response=None, **{callback_name: callback},
                **({"on_attempt": None} if callback_name == "validate" else {}),
            )
    if not masked:
        assert caught.value is error
    transport.assert_not_called()
    send.assert_not_called()
    record.assert_not_called()
    assert decision.token_tracker.snapshot().llm_calls == 0


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("callback_action", ["oserror", "runtimeerror", "return", "operation-error"])
@pytest.mark.parametrize("expired", [False, True])
def test_response_callback_operation_exit_preserves_accounting(
    decision_clock, failed, callback_action, expired,
):
    decision = client()
    primary = DecisionError("primary transport failure")
    callback_error = {
        "oserror": OSError("callback failure"),
        "runtimeerror": RuntimeError("callback failure"),
        "operation-error": OperationDeadlineExceededError("callback operation timeout"),
    }.get(callback_action)

    def respond(payload):
        if failed:
            raise primary
        return {"answers": {"q": {"type": "noul", "noul": 0.8}},
                "usage": {"input_tokens": 11, "output_tokens": 3}}

    def callback(raw):
        if expired:
            decision_clock[0] = 102.0
        if callback_error is not None:
            raise callback_error

    decision._transport = respond
    with deadline.operation_deadline(1):
        if expired or callback_action == "operation-error":
            with pytest.raises(OperationDeadlineExceededError) as caught:
                decision.submit_noul(decision.prepare_noul({}, QUESTION), QUESTION,
                                     deadline=None, on_attempt=None, on_response=callback)
            if callback_action == "operation-error":
                assert caught.value is callback_error
        elif failed or callback_error is not None:
            with pytest.raises(Exception) as caught:
                decision.submit_noul(decision.prepare_noul({}, QUESTION), QUESTION,
                                     deadline=None, on_attempt=None, on_response=callback)
            assert caught.value is (primary if failed else callback_error)
        else:
            assert decision.submit_noul(
                decision.prepare_noul({}, QUESTION), QUESTION,
                deadline=None, on_attempt=None, on_response=callback,
            ).answers == {"q": 0.8}
    snapshot = decision.token_tracker.snapshot()
    assert snapshot.llm_calls == 1
    assert (snapshot.input_tokens, snapshot.output_tokens) == ((0, 0) if failed else (11, 3))
    assert decision.token_tracker.decision_status()["failed_calls"] == int(failed)


@pytest.mark.parametrize("source", ["record", "on_response", "transport"])
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("expired", [False, True])
def test_accounting_exception_checks_operation_exit(
    monkeypatch, decision_clock, source, failed, expired,
):
    # Usage persistence failures are not retryable and must propagate unchanged,
    # even when the operation deadline expires on the way out.
    decision = client()
    persistence_error = module.UsagePersistenceError("ledger unavailable")
    records = []

    def fail():
        if expired:
            decision_clock[0] = 102.0
        raise persistence_error

    def respond(payload):
        if source == "transport":
            fail()
        if failed:
            raise OSError("transport failure")
        return {"answers": {"q": {"type": "noul", "noul": 0.8}}}

    def on_response(raw):
        if source == "on_response":
            fail()

    def record(raw, *, failed):
        records.append(failed)
        if source == "record":
            fail()

    decision._transport = respond
    monkeypatch.setattr(decision.token_tracker, "record_response", record)
    with deadline.operation_deadline(1):
        with pytest.raises(module.UsagePersistenceError) as caught:
            decision.submit_noul(decision.prepare_noul({}, QUESTION), QUESTION,
                                 deadline=None, on_attempt=None, on_response=on_response)
    assert caught.value is persistence_error
    assert records == [failed or source == "transport"]


USAGE_RESPONSE = (
    b'{"answers":{"q":{"type":"noul","noul":0.8}},'
    b'"usage":{"input_tokens":11,"output_tokens":3}}'
)


@pytest.mark.parametrize("method", ["evaluate", "submit_noul"])
def test_utf8_bom_response_is_parsed_and_accounted(serve, method):
    source = serve()
    source.responses = [(b"\xef\xbb\xbf" + USAGE_RESPONSE, None)]
    decision = pinned_client(source)
    assert invoke_noul(decision, method, deadline=None).answers == {"q": 0.8}
    snapshot = decision.token_tracker.snapshot()
    assert snapshot.llm_calls == 1
    assert (snapshot.input_tokens, snapshot.output_tokens) == (11, 3)
    assert decision.token_tracker.decision_status()["failed_calls"] == 0


def _expiring_body(decision_clock, stage, parsed):
    class Body(bytes):
        def decode(self, *args, **kwargs):
            if stage == "decode":
                decision_clock[0] = 102.0
            return bytes(self).decode(*args, **kwargs)

    class Response(io.BytesIO):
        def read(self, *args):
            body = super().read(*args)
            if stage == "read":
                decision_clock[0] = 102.0
            return Body(body)

    original_loads = module.json.loads

    def loads(text, *args, **kwargs):
        if text == USAGE_RESPONSE:
            parsed.append(text)
            if stage == "parse":
                decision_clock[0] = 102.0
        return original_loads(text, *args, **kwargs)

    return Response(USAGE_RESPONSE), loads


@pytest.mark.parametrize("method", ["evaluate", "submit_noul"])
@pytest.mark.parametrize("outer", [False, True], ids=["request", "operation"])
@pytest.mark.parametrize("stage", ["read", "decode", "parse"])
def test_response_decoded_after_deadline_keeps_usage(
    monkeypatch, decision_clock, method, outer, stage,
):
    parsed = []
    response, loads = _expiring_body(decision_clock, stage, parsed)
    monkeypatch.setattr(module, "_open_once", Mock(return_value=response))
    monkeypatch.setattr(module.json, "loads", loads)
    decision = client(timeout_seconds=10 if outer else 1)
    record = Mock(wraps=decision.token_tracker.record_response)
    monkeypatch.setattr(decision.token_tracker, "record_response", record)
    on_response = Mock()
    expected = OperationDeadlineExceededError if outer else DecisionError
    with deadline.operation_deadline(1 if outer else None):
        with pytest.raises(expected) as caught:
            if method == "evaluate":
                decision.evaluate({}, QUESTION)
            else:
                decision.submit_noul(
                    decision.prepare_noul({}, QUESTION), QUESTION, deadline=None,
                    on_attempt=None, on_response=on_response,
                )
    assert type(caught.value) is expected
    if not outer:
        assert caught.value.error_type == "TimeoutError"
        assert caught.value.status_code is None
        assert caught.value.retryable_transport is True
    # A body cut off by the read deadline is never parsed; a body read in time
    # keeps the provider-reported usage even when decoding crosses the deadline.
    raw = None if stage == "read" else {
        "answers": {"q": {"type": "noul", "noul": 0.8}},
        "usage": {"input_tokens": 11, "output_tokens": 3},
    }
    assert len(parsed) == (0 if stage == "read" else 1)
    if method == "submit_noul":
        on_response.assert_called_once_with(raw)
    record.assert_called_once_with(raw, failed=True)
    snapshot = decision.token_tracker.snapshot()
    assert snapshot.llm_calls == 1
    assert (snapshot.input_tokens, snapshot.output_tokens) == ((0, 0) if raw is None else (11, 3))
    assert decision.token_tracker.decision_status() == {
        "failed_calls": 1, "missing_usage_calls": int(raw is None),
    }


def _unsent_client(monkeypatch, injected, **kwargs):
    send = Mock(return_value=io.BytesIO(RESPONSE))
    monkeypatch.setattr(module, "_open_once", send)
    transport = Mock(return_value={"answers": {"q": {"type": "noul", "noul": 0.8}}})
    decision = client(**kwargs)
    if injected:
        decision._transport = transport
    record = Mock(wraps=decision.token_tracker.record_response)
    monkeypatch.setattr(decision.token_tracker, "record_response", record)
    return decision, send, transport, record


def _assert_not_sent(decision, send, transport, record):
    send.assert_not_called()
    transport.assert_not_called()
    record.assert_not_called()
    assert decision.token_tracker.snapshot().llm_calls == 0


@pytest.mark.parametrize("injected", [False, True])
@pytest.mark.parametrize("budget", ["timeout", "timeout_seconds", "deadline", "operation"])
def test_encoding_exhausting_budget_is_a_handleable_failure(
    monkeypatch, decision_clock, injected, budget,
):
    decision, send, transport, record = _unsent_client(monkeypatch, injected, timeout_seconds=10)
    encode = module.encode_request

    def slow_encode(payload):
        decision_clock[0] = 102.0
        return encode(payload)

    monkeypatch.setattr(module, "encode_request", slow_encode)
    kwargs = {} if budget == "operation" else {budget: 101.0 if budget == "deadline" else 1}
    expected = OperationDeadlineExceededError if budget == "operation" else DecisionError
    with deadline.operation_deadline(1 if budget == "operation" else None):
        with pytest.raises(expected) as caught:
            decision.evaluate({}, QUESTION, **kwargs)
    assert type(caught.value) is expected
    if budget != "operation":
        assert_request_timeout(caught.value)
    _assert_not_sent(decision, send, transport, record)


@pytest.mark.parametrize("injected", [False, True])
@pytest.mark.parametrize("budget", ["explicit", "operation"])
def test_submit_with_exhausted_budget_is_a_handleable_failure(
    monkeypatch, decision_clock, injected, budget,
):
    decision, send, transport, record = _unsent_client(monkeypatch, injected, timeout_seconds=10)
    data = decision.prepare_noul({}, QUESTION)
    validate, on_attempt, on_response = Mock(), Mock(), Mock()
    expected = OperationDeadlineExceededError if budget == "operation" else DecisionError
    with deadline.operation_deadline(1 if budget == "operation" else None):
        decision_clock[0] = 102.0
        with pytest.raises(expected) as caught:
            decision.submit_noul(
                data, QUESTION, deadline=101.0 if budget == "explicit" else None,
                on_attempt=on_attempt, on_response=on_response, validate=validate,
            )
    assert type(caught.value) is expected
    if budget != "operation":
        assert_request_timeout(caught.value)
    validate.assert_not_called()
    on_attempt.assert_not_called()
    on_response.assert_not_called()
    _assert_not_sent(decision, send, transport, record)


@pytest.mark.parametrize("injected", [False, True])
@pytest.mark.parametrize("callback_name", ["on_attempt", "validate"])
@pytest.mark.parametrize("error_type", [OSError, TimeoutError, RuntimeError])
@pytest.mark.parametrize("outer", [False, True], ids=["request", "operation"])
def test_failing_callback_that_exhausts_budget_keeps_its_own_error(
    monkeypatch, decision_clock, injected, callback_name, error_type, outer,
):
    decision, send, transport, record = _unsent_client(monkeypatch, injected, timeout_seconds=2)
    error = error_type("local callback failed")

    def exhaust_and_fail():
        decision_clock[0] = 103.0
        raise error

    callback = Mock(side_effect=exhaust_and_fail)
    on_response = Mock()
    expected = OperationDeadlineExceededError if outer else error_type
    with deadline.operation_deadline(1 if outer else None):
        with pytest.raises(expected) as caught:
            decision.submit_noul(
                decision.prepare_noul({}, QUESTION), QUESTION, deadline=None,
                on_response=on_response, **{callback_name: callback},
                **({"on_attempt": None} if callback_name == "validate" else {}),
            )
    if outer:
        assert type(caught.value) is OperationDeadlineExceededError
    else:
        assert caught.value is error
    callback.assert_called_once_with()
    on_response.assert_not_called()
    _assert_not_sent(decision, send, transport, record)


def test_tool_selector_falls_back_when_encoding_exhausts_its_budget(monkeypatch, decision_clock):
    transport = Mock(return_value={"answers": {}})
    decision = JevDecisionClient(
        DecisionConfig(base_url="https://decision.example", model="jev"), transport=transport,
    )
    encode = module.encode_request

    def slow_encode(payload):
        decision_clock[0] += 60.0
        return encode(payload)

    monkeypatch.setattr(module, "encode_request", slow_encode)
    registry = Mock()
    registry.list_enabled.return_value = [
        SimpleNamespace(tool_name="extract_event", memory_type="event"),
    ]
    manager = Mock()
    manager.load.return_value = {"selection": {"types": {"event": "Events the user took part in"}}}
    selection = JevToolSelector().select(
        registry, [{"name": "extract_event", "description": "Record an event"}],
        "alice: I met Bob yesterday.", "alice", manager=manager, decision_client=decision,
    )
    assert selection.scope == "full"
    assert selection.reason == "invalid_selection"
    assert selection.categories == frozenset({"event"})
    transport.assert_not_called()
    assert decision.token_tracker.snapshot().llm_calls == 0
