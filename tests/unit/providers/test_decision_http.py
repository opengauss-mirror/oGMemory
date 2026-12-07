import io
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore, Event, Thread
from unittest.mock import Mock
from urllib.request import ProxyHandler

import pytest

import core.operation_deadline as deadline
import providers.decision.client as module
from core.errors import OperationDeadlineExceededError
from providers.decision import DecisionConfig, DecisionError, JevDecisionClient

QUESTION = {"q": {"type": "noul", "instructions": "Relevant?"}}
RESPONSE = b'{"answers":{"q":{"type":"noul","noul":0.8}}}'


def client(url="http://example.invalid", **kwargs):
    return JevDecisionClient(DecisionConfig(base_url=url, model="test", **kwargs))


@pytest.mark.parametrize("remaining,configured,expected", [(1, 30, 1), (10, 2, 2), (None, 7, 7)])
def test_timeout_is_bounded(monkeypatch, remaining, configured, expected):
    monkeypatch.setattr(deadline, "monotonic", lambda: 100.0)
    send = Mock(return_value=io.BytesIO(RESPONSE))
    monkeypatch.setattr("providers.decision.client._open_once", send)
    with deadline.operation_deadline(remaining):
        client(timeout_seconds=configured).evaluate({}, QUESTION)
    assert send.call_args.kwargs["timeout"] == expected


@pytest.mark.parametrize("expired_before_request", [False, True])
def test_deadline_prevents_or_classifies_network_failure(monkeypatch, expired_before_request):
    clock = [100.0]
    monkeypatch.setattr(deadline, "monotonic", lambda: clock[0])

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
            self.send_response(self.server.redirect_status if location else 200)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", str(0 if location else len(RESPONSE)))
            self.end_headers()
            if not location:
                self.wfile.write(RESPONSE)

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.do_GET()

        def log_message(self, *args):
            pass

    def start(handler=Handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.received, server.location = [], None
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
                    prefix = b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(RESPONSE)).encode() + b"\r\n\r\n"
                    slow = RESPONSE
                else:
                    prefix = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                    if phase == "trailers":
                        prefix += hex(len(RESPONSE))[2:].encode() + b"\r\n" + RESPONSE + b"\r\n0\r\nX-Slow: "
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
            with pytest.raises(expected):
                obj.evaluate({}, QUESTION, timeout=2 if outer_deadline else 0.5)
        assert time.monotonic() - started < 0.7
        assert obj.token_tracker.snapshot().llm_calls == 1
        if phase == "tls":
            assert handshake_seen.is_set()
    finally:
        stopped.set()
        listener.close()
        thread.join(timeout=3)
    assert not thread.is_alive()
    assert not errors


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
