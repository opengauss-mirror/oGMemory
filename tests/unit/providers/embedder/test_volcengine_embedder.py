import importlib.util
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Barrier
from types import SimpleNamespace
from typing import get_origin
from unittest.mock import Mock

import httpx
import pytest

from core import operation_deadline as clock
from core.errors import OperationDeadlineExceededError
from providers import token_tracker as usage
from providers.embedder.volcengine_embedder import VolcengineEmbedder, _load_ark_exceptions
from providers.embedding_send_guard import EmbeddingSendRefusedError, embedding_send_guard

SDK = "volcenginesdkarkruntime"
ERRORS = dict(ArkAPIStatusError=httpx.HTTPStatusError, ArkAPITimeoutError=httpx.ReadTimeout)

@pytest.mark.parametrize("sdk", [
    SimpleNamespace(**ERRORS),
    SimpleNamespace(_exceptions=SimpleNamespace(**ERRORS)),
    SimpleNamespace(**ERRORS, _exceptions=SimpleNamespace(
        ArkAPIStatusError=ValueError, ArkAPITimeoutError=TimeoutError,
    )),
], ids=["public", "fallback", "public-first"])
def test_ark_error_exports(sdk):
    assert _load_ark_exceptions(sdk) == (httpx.HTTPStatusError, httpx.ReadTimeout)

@pytest.mark.parametrize("sdk", [
    None, SimpleNamespace(), SimpleNamespace(ArkAPIStatusError=str, ArkAPITimeoutError=httpx.ReadTimeout),
])
def test_unsupported_sdk(monkeypatch, sdk):
    monkeypatch.setitem(sys.modules, SDK, sdk)
    monkeypatch.setattr(httpx, "Client", Mock(side_effect=AssertionError("premature client")))
    with pytest.raises(ImportError, match=SDK):
        VolcengineEmbedder("test")

@pytest.mark.parametrize("close_error", [None, OSError("close")])
def test_client_lifetime(monkeypatch, close_error, caplog):
    original = ValueError("invalid")
    ark = Mock(side_effect=original)
    monkeypatch.setitem(sys.modules, SDK, SimpleNamespace(Ark=ark, **ERRORS))
    with monkeypatch.context() as patch, pytest.raises(ValueError, match="invalid") as caught:
        if close_error:
            patch.setattr(httpx.HTTPTransport, "close", Mock(side_effect=close_error))
        VolcengineEmbedder("test")
    assert caught.value is original
    if close_error:
        assert any(r.exc_info and r.exc_info[1] is close_error for r in caplog.records)
    assert ark.call_args.kwargs["http_client"].is_closed
    ark.side_effect = None
    model = VolcengineEmbedder("test")
    model.close()
    model.close()
    assert ark.call_args.kwargs["http_client"].is_closed

def stub_ark(*, http_client, base_url, api_key):
    def create(**payload):
        for attempt in range(3):
            request = http_client.build_request("POST", base_url, json=payload, timeout=None)
            try:
                response = http_client.send(request)
            except Exception as exc:
                if attempt == 2:
                    raise RuntimeError("connection") from exc
                continue
            if response.status_code != 429 or attempt == 2:
                response.raise_for_status()
                return response.json(object_hook=lambda obj: SimpleNamespace(**obj))

    return SimpleNamespace(multimodal_embeddings=SimpleNamespace(create=create))

@dataclass(frozen=True)
class EmbedderHarness:
    embedder: VolcengineEmbedder
    transport_send: Mock
    usage_record: Mock

@pytest.fixture
def ark(monkeypatch, request):
    monkeypatch.setitem(sys.modules, SDK, SimpleNamespace(Ark=stub_ark, **ERRORS))
    return make_embedder(monkeypatch, request, {"embedding": [0.5]})

def make_embedder(monkeypatch, request, data) -> EmbedderHarness:
    init = httpx.Client.__init__
    send = Mock(return_value=httpx.Response(200, json={"data": data, "usage": {"total_tokens": 7}}))

    def offline(client, **kwargs):
        init(client, transport=httpx.MockTransport(send), **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", offline)
    model = VolcengineEmbedder("test", base_url="https://ark.invalid", dimension=1)
    store = Mock()
    model.token_tracker.set_usage_store(store)
    request.addfinalizer(model.close)
    return EmbedderHarness(embedder=model, transport_send=send, usage_record=store.record)

@pytest.fixture
def real_sdk_client(monkeypatch, request) -> EmbedderHarness:
    if importlib.util.find_spec(SDK) is None:
        pytest.skip(f"{SDK} not installed")
    from volcenginesdkarkruntime.types.multimodal_embedding import MultimodalEmbeddingResponse

    data = {"embedding": [0.5]}
    if get_origin(MultimodalEmbeddingResponse.model_fields["data"].annotation) is list:
        data = [data]
    return make_embedder(monkeypatch, request, data)

@pytest.mark.parametrize("scenario", ["abort", 307, 400, "timeout"])
def test_real_sdk_offline(real_sdk_client, monkeypatch, scenario):
    import volcenginesdkarkruntime

    ark_status_error, ark_timeout_error = _load_ark_exceptions(volcenginesdkarkruntime)
    assert not issubclass(ark_timeout_error, ark_status_error)
    if scenario == "abort":
        check_abort(real_sdk_client, EmbeddingSendRefusedError)
    elif scenario == "timeout":
        check_timeout(real_sdk_client, monkeypatch, True)
    else:
        check_http_error(real_sdk_client, monkeypatch, scenario, "/other", ark_status_error)

def assert_failed_embedding_usage(usage_record: Mock) -> None:
    usage_record.assert_called_once()
    payload = usage_record.call_args.args[0]
    assert payload["kind"] == "embedding"
    assert next(iter(payload["allocations"].values()))["failed_calls"] == 1

@pytest.mark.parametrize("error", [
    EmbeddingSendRefusedError, usage.UsagePersistenceError, OperationDeadlineExceededError,
])
def test_first_abort_survives_retries(ark, error):
    check_abort(ark, error)

def check_abort(ark, error):
    original = error("stop")
    validate = Mock(side_effect=[original, None, None])
    with embedding_send_guard(validate), pytest.raises(error) as caught:
        ark.embedder.embed_texts(["blocked"])
    assert caught.value is original
    validate.assert_called_once_with([0])
    ark.transport_send.assert_not_called()
    ark.usage_record.assert_not_called()
    assert ark.embedder.embed_texts(["next"]) == [[0.5]]

def test_budget_after_validation(ark, monkeypatch):
    now = Mock(return_value=0)
    monkeypatch.setattr(clock, "monotonic", now)
    with clock.operation_deadline_at(4), embedding_send_guard(lambda _: setattr(now, "return_value", 3)):
        ark.embedder.embed_texts(["ok"])
    assert ark.transport_send.call_args.args[0].extensions["timeout"] == httpx.Timeout(1).as_dict()
    with clock.operation_deadline_at(3), pytest.raises(OperationDeadlineExceededError):
        ark.embedder.embed_texts(["expired"])
    assert ark.transport_send.call_count == ark.usage_record.call_count == 1

@pytest.mark.parametrize("cause", [httpx.ConnectError("last"), None, "implicit"])
def test_suppressed_timeout(ark, monkeypatch, cause):
    final = httpx.ConnectError("offline")

    def fail():
        try:
            raise httpx.ReadTimeout("earlier")
        except httpx.ReadTimeout:
            if cause == "implicit":
                raise final
            raise final from cause

    monkeypatch.setattr(ark.transport_send.return_value, "raise_for_status", fail)
    monkeypatch.setattr(clock, "monotonic", lambda: ark.transport_send.call_count)
    with clock.operation_deadline_at(1), pytest.raises(httpx.ConnectError) as caught:
        ark.embedder.embed_texts(["offline"])
    assert caught.value is final
    assert_failed_embedding_usage(ark.usage_record)

@pytest.mark.parametrize("expired", [False, True])
def test_last_timeout(ark, monkeypatch, expired):
    check_timeout(ark, monkeypatch, expired)

def check_timeout(ark, monkeypatch, expired):
    monkeypatch.setattr(clock, "monotonic", lambda: ark.transport_send.call_count)
    ark.transport_send.side_effect = httpx.ReadTimeout("offline")
    with clock.operation_deadline_at(3 if expired else 4), pytest.raises(Exception) as caught:
        ark.embedder.embed_texts(["timeout"])
    assert ark.transport_send.call_count == 3
    assert isinstance(caught.value, OperationDeadlineExceededError) is expired
    if expired:
        ark.usage_record.assert_not_called()
    else:
        assert isinstance(caught.value.__cause__, httpx.ReadTimeout)
        assert_failed_embedding_usage(ark.usage_record)

@pytest.mark.parametrize("status,target", [
    (400, ""), (307, "/other"), (307, "https://other.invalid"),
    (308, "/other"), (308, "https://other.invalid"),
])
def test_http_error_after_deadline(ark, monkeypatch, status, target):
    check_http_error(ark, monkeypatch, status, target, httpx.HTTPStatusError)

@pytest.mark.parametrize("status", [400, 307])
def test_http_error_during_outer_timeout(ark, monkeypatch, status):
    try:
        raise TimeoutError("previous operation")
    except TimeoutError:
        check_http_error(ark, monkeypatch, status, "/other", httpx.HTTPStatusError)

def check_http_error(ark, monkeypatch, status, target, error):
    ark.transport_send.return_value = httpx.Response(status, headers={"Location": target}, json={})
    monkeypatch.setattr(clock, "monotonic", lambda: ark.transport_send.call_count)
    with clock.operation_deadline_at(1), pytest.raises(error) as caught:
        ark.embedder.embed_texts(["private"])
    assert caught.value.response is ark.transport_send.return_value
    assert caught.value.response.status_code == status
    assert ark.transport_send.call_count == 1
    assert_failed_embedding_usage(ark.usage_record)

@pytest.mark.parametrize("revoke", [True, False])
def test_retry_after_throttling(ark, revoke):
    ark.transport_send.side_effect = [
        ark.transport_send.return_value,
        httpx.Response(429, json={"error": {"message": "busy"}}),
        ark.transport_send.return_value,
    ]

    def validate(indices):
        if revoke and indices == [1] and ark.transport_send.call_count == 2:
            raise EmbeddingSendRefusedError("revoked")

    with embedding_send_guard(validate):
        if revoke:
            with pytest.raises(EmbeddingSendRefusedError):
                ark.embedder.embed_texts(["one", "two"])
        else:
            assert ark.embedder.embed_texts(["one", "two"]) == [[0.5], [0.5]]
    assert ark.transport_send.call_count == (2 if revoke else 3)
    assert ark.usage_record.call_count == (1 if revoke else 2)
    assert ark.embedder.token_tracker.snapshot().embed_tokens == 7 * ark.usage_record.call_count

def test_usage_failure(ark):
    ark.usage_record.side_effect = usage.UsagePersistenceError("store")
    with pytest.raises(usage.UsagePersistenceError, match="store"):
        ark.embedder.embed_texts(["ok"])
    assert ark.transport_send.call_count == ark.usage_record.call_count == 1

def test_shared_client(ark):
    barrier = Barrier(2, timeout=10)

    def validate(indices):
        if indices == [1]:
            barrier.wait()
            raise EmbeddingSendRefusedError("stop")

    with ThreadPoolExecutor() as pool, embedding_send_guard(validate):
        def concurrent():
            with embedding_send_guard(lambda _: barrier.wait()):
                return ark.embedder.embed_texts(["allowed"])

        other = pool.submit(concurrent)
        with pytest.raises(EmbeddingSendRefusedError):
            ark.embedder.embed_texts(["first", "blocked"])
        assert other.result() == [[0.5]]
    assert ark.transport_send.call_count == ark.usage_record.call_count == 2

def test_retry_respects_explicit_batch_deadline(ark, monkeypatch):
    monkeypatch.setattr(clock, "monotonic", lambda: ark.transport_send.call_count)
    ark.transport_send.side_effect = [
        httpx.Response(429, json={"error": {"message": "busy"}}),
        ark.transport_send.return_value,
    ]
    validate = Mock()
    with embedding_send_guard(validate), pytest.raises(OperationDeadlineExceededError):
        ark.embedder.embed_texts_with_timeout(["first", "second"], timeout_seconds=1.0)
    assert ark.transport_send.call_count == 1
    validate.assert_called_once_with([0])
    ark.usage_record.assert_not_called()
