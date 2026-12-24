"""Unit tests for the OpenAI embedder providers."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import httpx
import pytest

import providers.embedder as embedder_package
import providers.embedder.openai_embedder as openai_embedder_module
from core.errors import OperationDeadlineExceededError
from providers import embedding_send_guard as guard
from providers import token_tracker as tracker

# Lazy import OpenAIEmbedder
OpenAIEmbedder, CachedOpenAIEmbedder = None, None


def _get_openai_embedder():
    global OpenAIEmbedder, CachedOpenAIEmbedder
    if OpenAIEmbedder is None:
        from providers.embedder import get_openai_embedder
        OpenAIEmbedder, CachedOpenAIEmbedder = get_openai_embedder()
    return OpenAIEmbedder, CachedOpenAIEmbedder


def _embedding_response(vectors: list[list[float]]) -> SimpleNamespace:
    return SimpleNamespace(data=[SimpleNamespace(embedding=v) for v in vectors])


@pytest.fixture
def fake_client() -> Mock:
    return Mock()


@pytest.fixture(autouse=True)
def fake_openai_ctor(monkeypatch: pytest.MonkeyPatch, fake_client: Mock) -> Mock:
    ctor = Mock(return_value=fake_client)
    monkeypatch.setattr(openai_embedder_module, "OpenAI", ctor)
    return ctor


class TestOpenAIEmbedder:
    def test_lazy_loader_returns_classes(self):
        openai_embedder, cached_embedder = embedder_package.get_openai_embedder()
        assert openai_embedder is openai_embedder_module.OpenAIEmbedder
        assert cached_embedder is openai_embedder_module.CachedOpenAIEmbedder

    def test_init_uses_explicit_credentials_and_dimension(self, fake_openai_ctor: Mock):
        embedder = openai_embedder_module.OpenAIEmbedder(
            api_key="test-key",
            base_url="https://example.com/v1",
            model="text-embedding-3-large",
        )

        # Verify http_client is passed to OpenAI constructor
        assert fake_openai_ctor.call_count == 1
        call_kwargs = fake_openai_ctor.call_args.kwargs
        assert "http_client" in call_kwargs
        assert call_kwargs["api_key"] == "test-key"
        assert call_kwargs["base_url"] == "https://example.com/v1"
        assert embedder.dimension == openai_embedder_module.EMBEDDING_3_LARGE_DIM
        assert embedder.model == "text-embedding-3-large"
        assert embedder.max_input_chars == openai_embedder_module.DEFAULT_MAX_INPUT_CHARS

    def test_init_falls_back_to_environment_api_key(
        self,
        monkeypatch: pytest.MonkeyPatch,
        fake_openai_ctor: Mock,
    ):
        # OpenAIEmbedder requires explicit api_key, no env fallback
        monkeypatch.setenv("OPENAI_API_KEY", "env-key")

        with pytest.raises(ValueError, match="API key is required"):
            openai_embedder_module.OpenAIEmbedder()

    def test_init_without_api_key_raises_value_error(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("OGMEM_API_KEY", raising=False)

        with pytest.raises(ValueError, match="API key"):
            openai_embedder_module.OpenAIEmbedder(api_key=None)

    def test_embed_texts_returns_empty_for_empty_input(self, fake_client: Mock):
        embedder = openai_embedder_module.OpenAIEmbedder(api_key="test-key")

        assert embedder.embed_texts([]) == []
        fake_client.embeddings.create.assert_not_called()

    def test_embed_texts_calls_client_and_returns_vectors(self, fake_client: Mock):
        fake_client.embeddings.create.return_value = _embedding_response([[0.1, 0.2], [0.3, 0.4]])
        embedder = openai_embedder_module.OpenAIEmbedder(
            api_key="test-key",
            model="custom-model",
            dimension=2,
        )

        result = embedder.embed_texts(["hello", "world"])

        assert result == [[0.1, 0.2], [0.3, 0.4]]
        fake_client.embeddings.create.assert_called_once_with(
            input=["hello", "world"],
            model="custom-model",
        )

    def test_deadline_aware_embedder_uses_remaining_timeout_and_disables_retries(
        self,
        fake_client: Mock,
    ):
        deadline_client = Mock()
        deadline_client.embeddings.create.return_value = _embedding_response([[0.1, 0.2]])
        fake_client.with_options.return_value = deadline_client
        embedder = openai_embedder_module.OpenAIEmbedder(
            api_key="test-key",
            model="custom-model",
            dimension=2,
        )

        result = embedder.embed_texts_with_timeout(["hello"], timeout_seconds=4.5)

        assert result == [[0.1, 0.2]]
        fake_client.with_options.assert_called_once()
        options = fake_client.with_options.call_args.kwargs
        assert 0 < options['timeout'] <= 4.5
        assert options['max_retries'] == 0
        create_kwargs = deadline_client.embeddings.create.call_args.kwargs
        assert create_kwargs["input"] == ["hello"]
        assert create_kwargs["model"] == "custom-model"
        # Review item 6: the per-request timeout is recomputed per attempt
        # and never exceeds the caller's remaining budget.
        assert 0 < create_kwargs["timeout"] <= 4.5

    def test_deadline_aware_embedder_rejects_expired_budget_before_provider_call(
        self,
        fake_client: Mock,
    ):
        embedder = openai_embedder_module.OpenAIEmbedder(api_key="test-key")

        with pytest.raises(TimeoutError, match="deadline"):
            embedder.embed_texts_with_timeout(["hello"], timeout_seconds=0)

        fake_client.with_options.assert_not_called()

    def test_embed_texts_applies_configured_qwen_input_cap_before_provider_call(
        self,
        fake_client: Mock,
    ):
        fake_client.embeddings.create.return_value = _embedding_response([[0.1], [0.2]])
        # The formal Qwen endpoint is capped at 2,048 tokens. 8,000 chars is a
        # conservative provider-side estimate below 2,048 * 4 chars/token.
        qwen_max_input_chars = 8_000
        long_text = "x" * (qwen_max_input_chars + 500)
        normal_text = "normal input remains unchanged"
        texts = [long_text, normal_text]
        embedder = openai_embedder_module.OpenAIEmbedder(
            api_key="test-key",
            model="Qwen/Qwen3-Embedding-0.6B",
            dimension=1,
            max_input_chars=qwen_max_input_chars,
        )

        result = embedder.embed_texts(texts)

        assert result == [[0.1], [0.2]]
        assert texts == [long_text, normal_text]
        fake_client.embeddings.create.assert_called_once_with(
            input=[long_text[:qwen_max_input_chars], normal_text],
            model="Qwen/Qwen3-Embedding-0.6B",
        )

    def test_embed_texts_rejects_non_positive_input_cap(self):
        with pytest.raises(ValueError, match="max_input_chars must be positive"):
            openai_embedder_module.OpenAIEmbedder(
                api_key="test-key",
                max_input_chars=0,
            )

    @pytest.mark.parametrize("count,batch_size", [(66, 8), (2049, 2048), (16, 8)])
    def test_embed_texts_splits_requests(self, fake_client, count, batch_size):
        fake_client.embeddings.create.side_effect = lambda **kw: _embedding_response(
            [[float(text)] for text in kw["input"]]
        )
        embedder = openai_embedder_module.OpenAIEmbedder(
            api_key="test-key", dimension=1, batch_size=batch_size,
        )
        assert embedder.embed_texts([str(i) for i in range(count)]) == [
            [float(i)] for i in range(count)
        ]
        assert [len(c.kwargs["input"]) for c in fake_client.embeddings.create.call_args_list] == [
            min(batch_size, count - start) for start in range(0, count, batch_size)
        ]

    @pytest.mark.parametrize("batch_size", [0, -1, True, 1.5, "8", 2049])
    def test_invalid_batch_size(self, batch_size):
        with pytest.raises(ValueError, match="batch_size"):
            openai_embedder_module.OpenAIEmbedder(api_key="test", batch_size=batch_size)

    def test_batch_response_count_is_validated(self, fake_client):
        fake_client.embeddings.create.return_value = _embedding_response([[0.1]])
        embedder = openai_embedder_module.OpenAIEmbedder(api_key="test", dimension=1)
        with pytest.raises(ValueError, match="Embedding count mismatch"):
            embedder.embed_texts(["a", "b"])

    def test_failed_batch_stops_without_returning_partial_results(self, fake_client):
        fake_client.embeddings.create.side_effect = [
            _embedding_response([[0.1], [0.2]]),
            RuntimeError("endpoint failed"),
        ]
        embedder = openai_embedder_module.OpenAIEmbedder(
            api_key="test", dimension=1, batch_size=2,
        )
        embedder.token_tracker = Mock()
        with pytest.raises(RuntimeError, match="endpoint failed"):
            embedder.embed_texts(["a", "b", "c", "d", "e"])
        assert fake_client.embeddings.create.call_count == 2
        embedder.token_tracker.record_embed.assert_called_once()
        embedder.token_tracker.record_failure.assert_called_once()

    def test_batches_share_deadline(self, fake_client, monkeypatch):
        clock = SimpleNamespace(now=0.0)
        monkeypatch.setattr(openai_embedder_module.time, "monotonic", lambda: clock.now)
        fake_client.with_options.return_value = fake_client

        def respond(**kwargs):
            clock.now += 3
            return _embedding_response([[0.1]])

        fake_client.embeddings.create.side_effect = respond
        embedder = openai_embedder_module.OpenAIEmbedder(
            api_key="test", dimension=1, batch_size=1,
        )
        with pytest.raises(TimeoutError, match="deadline"):
            embedder.embed_texts(["a", "b", "c"], timeout_seconds=5)
        assert fake_client.embeddings.create.call_count == 2
        assert [c.kwargs["timeout"] for c in fake_client.with_options.call_args_list] == [5, 2]

    def test_batch_usage_scopes_compose_with_cache(self, fake_client):
        from providers.token_tracker import _embedding_inputs, distributed_usage_scope, usage_scope

        fake_client.embeddings.create.side_effect = lambda **kw: _embedding_response(
            [[float(text)] for text in kw["input"]]
        )
        embedder = openai_embedder_module.CachedOpenAIEmbedder(
            api_key="test", dimension=1, batch_size=2,
        )
        with usage_scope("run"):
            embedder.embed_texts(["1"])
        scopes = []
        embedder.token_tracker.record_embed = Mock(
            side_effect=lambda *a, **kw: scopes.append(_embedding_inputs.get())
        )
        inputs = [(("run", str(i)), 1) for i in range(5)]
        with distributed_usage_scope({}, inputs=inputs):
            assert embedder.embed_texts(["0", "1", "2", "3", "4"]) == [
                [float(i)] for i in range(5)
            ]
        assert scopes == [[inputs[0], inputs[2]], [inputs[3], inputs[4]]]

    def test_embed_texts_validates_embedding_dimension(self, fake_client: Mock):
        fake_client.embeddings.create.return_value = _embedding_response([[0.1]])
        embedder = openai_embedder_module.OpenAIEmbedder(api_key="test-key", dimension=2)

        with pytest.raises(ValueError, match="Embedding dimension mismatch"):
            embedder.embed_texts(["hello"])

    def test_embed_failure_log_keeps_raw_provider_message_private(
        self,
        fake_client: Mock,
        caplog: pytest.LogCaptureFixture,
    ):
        secret_message = "upstream failed for /private/workspace with token=secret"
        fake_client.embeddings.create.side_effect = RuntimeError(secret_message)
        embedder = openai_embedder_module.OpenAIEmbedder(api_key="test-key")

        with caplog.at_level(logging.ERROR, logger="providers.embedder.openai_embedder"):
            with pytest.raises(RuntimeError, match="upstream failed"):
                embedder.embed_texts(["hello"])

        assert "RuntimeError" in caplog.text
        assert secret_message not in caplog.text
        assert "/private/workspace" not in caplog.text

    def test_unknown_model_dimension_defaults_to_ada_size(self):
        embedder = object.__new__(openai_embedder_module.OpenAIEmbedder)

        assert embedder._get_model_dimension("unknown") == openai_embedder_module.ADA_002_DIM

    def test_multimodal_deadline_budget_is_shared_across_subrequests(self, monkeypatch):
        class Clock:
            now = 0.0

            def monotonic(self):
                return self.now

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"data": {"embedding": [0.1, 0.2]}}

        class HttpClient:
            request_timeouts = []

            def __init__(self, *, timeout):
                assert timeout == 120.0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, *, json, headers, timeout):
                del url, json, headers
                self.request_timeouts.append(timeout)
                clock.now += 4.0
                return Response()

        import httpx

        clock = Clock()
        embedder = openai_embedder_module.OpenAIEmbedder(
            api_key="test-key",
            multimodal=True,
            dimension=2,
        )
        monkeypatch.setattr(openai_embedder_module.time, "monotonic", clock.monotonic)
        monkeypatch.setattr(httpx, "Client", HttpClient)

        result = embedder.embed_texts_with_timeout(["one", "two"], timeout_seconds=10.0)

        assert result == [[0.1, 0.2], [0.1, 0.2]]
        assert HttpClient.request_timeouts == [10.0, 6.0]


class TestCachedOpenAIEmbedder:
    @pytest.fixture(autouse=True)
    def cache_tenant(self):
        from providers.token_tracker import usage_scope

        with usage_scope("cache-test-tenant"):
            yield

    def test_mixed_batch_reuses_each_tenants_vector(self, fake_client: Mock):
        from providers.token_tracker import distributed_usage_scope, usage_scope

        fake_client.embeddings.create.return_value = _embedding_response([[1.0], [2.0]])
        embedder = openai_embedder_module.CachedOpenAIEmbedder(api_key="test", dimension=1)
        inputs = [(("account-a", "user:alice"), 1), (("account-b", "user:bob"), 1)]
        with distributed_usage_scope({}, inputs=inputs):
            assert embedder.embed_texts(["same text", "same text"]) == [[1.0], [2.0]]
        with usage_scope("account-a"):
            assert embedder.embed_texts(["same text"]) == [[1.0]]
        with usage_scope("account-b"):
            assert embedder.embed_texts(["same text"]) == [[2.0]]
        assert fake_client.embeddings.create.call_count == 1

    def test_inherited_deadline_capability_dispatches_through_cached_override(
        self,
        fake_client: Mock,
    ):
        deadline_client = Mock()
        deadline_client.embeddings.create.return_value = _embedding_response([[1.0]])
        fake_client.with_options.return_value = deadline_client
        embedder = openai_embedder_module.CachedOpenAIEmbedder(
            api_key="test-key",
            dimension=1,
        )

        assert embedder.embed_texts_with_timeout(["value"], timeout_seconds=3.0) == [[1.0]]
        fake_client.with_options.assert_called_once()
        options = fake_client.with_options.call_args.kwargs
        assert 0 < options['timeout'] <= 3.0
        assert options['max_retries'] == 0

    def test_cached_embedder_reuses_cached_vectors_and_preserves_order(self, fake_client: Mock):
        fake_client.embeddings.create.side_effect = [
            _embedding_response([[1.0, 1.1], [2.0, 2.1]]),
            _embedding_response([[3.0, 3.1]]),
        ]
        embedder = openai_embedder_module.CachedOpenAIEmbedder(
            api_key="test-key",
            dimension=2,
            cache_max_size=3,
        )

        first = embedder.embed_texts(["alpha", "beta"])
        second = embedder.embed_texts(["beta", "gamma", "alpha"])

        assert first == [[1.0, 1.1], [2.0, 2.1]]
        assert second == [[2.0, 2.1], [3.0, 3.1], [1.0, 1.1]]
        assert fake_client.embeddings.create.call_count == 2
        assert embedder.cache_size == 3

    def test_cache_eviction_removes_oldest_entry(self, fake_client: Mock):
        fake_client.embeddings.create.side_effect = [
            _embedding_response([[1.0]]),
            _embedding_response([[2.0]]),
            _embedding_response([[3.0]]),
            _embedding_response([[4.0]]),
        ]
        embedder = openai_embedder_module.CachedOpenAIEmbedder(
            api_key="test-key",
            dimension=1,
            cache_max_size=2,
        )

        embedder.embed_texts(["first"])
        embedder.embed_texts(["second"])
        embedder.embed_texts(["third"])
        embedder.embed_texts(["first"])

        assert fake_client.embeddings.create.call_count == 4
        assert embedder.cache_size == 2

    def test_clear_cache_removes_all_entries(self, fake_client: Mock):
        fake_client.embeddings.create.return_value = _embedding_response([[1.0]])
        embedder = openai_embedder_module.CachedOpenAIEmbedder(
            api_key="test-key",
            dimension=1,
        )

        embedder.embed_texts(["value"])
        embedder.clear_cache()

        assert embedder.cache_size == 0


class TestEmbedRetryAndConcurrency:
    """WS 3.3: bounded in-flight requests + jittered transient retry."""

    def test_run_with_retry_retries_transient_then_succeeds(self, monkeypatch):
        import httpx

        monkeypatch.setenv("OGMEM_EMBED_RETRIES", "2")
        monkeypatch.setenv("OGMEM_EMBED_BASE_DELAY", "0")

        calls = []

        def flaky(remaining):
            calls.append(1)
            if len(calls) < 2:
                raise httpx.TimeoutException("transient")
            return "ok"

        assert openai_embedder_module._run_with_retry(flaky, "unit") == "ok"
        assert len(calls) == 2

    def test_run_with_retry_fails_fast_on_non_transient(self, monkeypatch):
        monkeypatch.setenv("OGMEM_EMBED_RETRIES", "3")
        monkeypatch.setenv("OGMEM_EMBED_BASE_DELAY", "0")

        calls = []

        def denied(remaining):
            calls.append(1)
            raise PermissionError("auth")

        with pytest.raises(PermissionError):
            openai_embedder_module._run_with_retry(denied, "unit")
        assert len(calls) == 1

    def test_run_with_retry_gives_up_after_budget(self, monkeypatch):
        import httpx

        monkeypatch.setenv("OGMEM_EMBED_RETRIES", "1")
        monkeypatch.setenv("OGMEM_EMBED_BASE_DELAY", "0")

        calls = []

        def always_transient(remaining):
            calls.append(1)
            raise httpx.TimeoutException("still down")

        with pytest.raises(httpx.TimeoutException):
            openai_embedder_module._run_with_retry(always_transient, "unit")
        assert len(calls) == 2  # 1 + 1 retry

    def test_is_transient_classifies_openai_errors(self):
        import httpx
        from openai import APIConnectionError, APITimeoutError

        req = httpx.Request("POST", "http://x")
        assert openai_embedder_module._is_transient(APITimeoutError(request=req))
        assert openai_embedder_module._is_transient(
            APIConnectionError(message="c", request=req)
        )

        resp_500 = httpx.Response(500, request=httpx.Request("POST", "http://x"))
        resp_401 = httpx.Response(401, request=httpx.Request("POST", "http://x"))
        assert openai_embedder_module._is_transient(
            httpx.HTTPStatusError("5xx", request=resp_500.request, response=resp_500)
        )
        assert not openai_embedder_module._is_transient(
            httpx.HTTPStatusError("401", request=resp_401.request, response=resp_401)
        )
        assert openai_embedder_module._is_transient(httpx.TimeoutException("t"))
        assert openai_embedder_module._is_transient(httpx.TransportError("t"))
        assert not openai_embedder_module._is_transient(ValueError("nope"))

    def test_is_transient_treats_raw_http_429_as_transient(self):
        """The multimodal path uses raw httpx: a 429 surfaces as
        HTTPStatusError, not the SDK's RateLimitError — it must classify
        as transient or parallel-load rate limiting bypasses the retry
        budget entirely."""
        import httpx

        resp_429 = httpx.Response(429, request=httpx.Request("POST", "http://x"))
        assert openai_embedder_module._is_transient(
            httpx.HTTPStatusError("429", request=resp_429.request, response=resp_429)
        )

    def test_embed_texts_semaphore_bounds_in_flight(self, fake_client, monkeypatch):
        import threading

        monkeypatch.setenv("OGMEM_EMBED_MAX_CONCURRENCY", "2")
        # The module-level semaphore was sized at import; replace it for
        # this test with a 2-slot one.
        monkeypatch.setattr(
            openai_embedder_module,
            "_EMBED_SEMAPHORE",
            threading.BoundedSemaphore(2),
        )
        fake_client.embeddings.create.return_value = _embedding_response([[0.1, 0.2]])

        embedder = openai_embedder_module.OpenAIEmbedder(
            api_key="test-key", model="custom-model", dimension=2,
        )

        in_flight = []
        peak = []
        lock = threading.Lock()

        original = fake_client.embeddings.create

        def tracking(*args, **kwargs):
            with lock:
                in_flight.append(1)
                peak.append(len(in_flight))
            import time as _t
            _t.sleep(0.05)
            try:
                return original(*args, **kwargs)
            finally:
                with lock:
                    in_flight.pop()

        fake_client.embeddings.create = tracking

        threads = [
            threading.Thread(target=lambda: embedder.embed_texts(["x"]))
            for _ in range(6)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert max(peak) <= 2


class TestEmbedDeadlineBudget:
    """Review item 6: concurrency waits and retry backoff must respect the
    caller's absolute deadline; no API call may start after expiry."""

    def test_contended_slot_with_tiny_budget_fails_fast_without_api_call(
        self, fake_client, monkeypatch
    ):
        import time as _time
        # Occupy every concurrency slot so the caller must queue.
        slots = openai_embedder_module._embed_max_concurrency()
        held = [openai_embedder_module._EMBED_SEMAPHORE.acquire()
                for _ in range(slots)]
        try:
            embedder = openai_embedder_module.OpenAIEmbedder(api_key="test-key")
            started = _time.monotonic()
            with pytest.raises(TimeoutError, match="concurrency slot"):
                embedder.embed_texts_with_timeout(["hello"], timeout_seconds=0.01)
            # Failed fast instead of queueing unboundedly.
            assert _time.monotonic() - started < 1.0
        finally:
            for ok in held:
                if ok:
                    openai_embedder_module._EMBED_SEMAPHORE.release()
        # The API was never called — the budget died in the queue.
        fake_client.with_options.assert_not_called()

    def test_backoff_never_sleeps_past_the_deadline(
        self, fake_client, monkeypatch
    ):
        import time as _time

        import httpx
        from openai import APITimeoutError
        monkeypatch.setenv("OGMEM_EMBED_RETRIES", "2")
        monkeypatch.setenv("OGMEM_EMBED_BASE_DELAY", "30")  # >> the budget
        deadline_client = Mock()
        request = httpx.Request("POST", "http://embed/embeddings")
        deadline_client.embeddings.create.side_effect = APITimeoutError(request)
        fake_client.with_options.return_value = deadline_client
        embedder = openai_embedder_module.OpenAIEmbedder(api_key="test-key")

        started = _time.monotonic()
        with pytest.raises(TimeoutError, match="deadline"):
            embedder.embed_texts_with_timeout(["hello"], timeout_seconds=0.05)
        # The 30s backoff was truncated to the remaining budget: the call
        # ended within a second, not after a full sleep.
        assert _time.monotonic() - started < 1.0
        # Only the first attempt ran; the retry never started (no budget).
        assert deadline_client.embeddings.create.call_count == 1


@pytest.mark.parametrize(
    "network,ledger,multimodal,limited",
    [
        (False, True, False, False),
        (True, False, False, False),
        (True, True, False, False),
        (False, True, True, False),
        (True, True, True, False),
        (False, True, False, True),
    ],
)
def test_embedding_usage_timeout_contract(
    fake_client, monkeypatch, caplog, network, ledger, multimodal, limited
):
    from providers.token_tracker import UsagePersistenceError, usage_scope

    secret = "SYNTHETIC_PROVIDER_PRIVATE_PAYLOAD"
    provider_error, cause = ValueError(secret), TimeoutError("ledger slot")
    send = fake_client.embeddings.create
    send.side_effect = provider_error if network else None
    send.return_value = _embedding_response([[0.1]])
    if multimodal:
        send = Mock(side_effect=provider_error if network else None)
        send.return_value.json.return_value = {"data": {"embedding": [0.1]}}
        client = Mock(post=send)
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        monkeypatch.setattr(openai_embedder_module.httpx, "Client", Mock(return_value=client))
    fake_client.with_options.return_value = fake_client
    embedder = openai_embedder_module.OpenAIEmbedder(
        api_key="test", dimension=1, multimodal=multimodal, batch_size=1
    )
    store = Mock(record=Mock(side_effect=cause if ledger else None))
    embedder.token_tracker.set_usage_store(store)
    expected = TimeoutError if limited else UsagePersistenceError if ledger else ValueError
    with (
        usage_scope("a", "user:u"),
        caplog.at_level(logging.ERROR),
        pytest.raises(expected) as caught,
    ):
        embedder.embed_texts(["first", "later"], **({"timeout_seconds": 10} if limited else {}))
    if ledger and not limited:
        assert type(caught.value) is UsagePersistenceError and caught.value.__cause__ is cause
    else:
        assert caught.value is (cause if limited else provider_error)
    assert send.call_count == store.record.call_count == 1
    event = store.record.call_args.args[0]
    assert event["allocations"][("a", "user:u")].get("failed_calls", 0) == int(network)
    assert secret not in caplog.text
    if ledger and not limited:
        records = [
            r
            for r in caplog.records
            if r.name == "providers.token_tracker" and r.levelno == logging.ERROR
        ]
        assert records
        assert event["id"] in records[-1].getMessage()
        assert type(cause).__name__ in records[-1].getMessage()
        assert records[-1].exc_info is None
    assert ("deadline" in store.record.call_args.kwargs) == limited


@pytest.mark.parametrize("texts", [["a"], ["a", "b"], ["a", "b", "new"]])
def test_cached_embedding_usage_timeout_stops_misses(fake_client, texts):
    from providers.token_tracker import UsagePersistenceError, usage_scope

    fake_client.embeddings.create.side_effect = lambda **kw: _embedding_response(
        [[0.1] for _ in kw["input"]]
    )
    embedder = openai_embedder_module.CachedOpenAIEmbedder(api_key="test", dimension=1)
    with usage_scope("a", "user:u"):
        assert embedder.embed_texts(["a", "b"]) == [[0.1], [0.1]]
        fake_client.embeddings.create.reset_mock()
        cause = TimeoutError("ledger slot")
        store = Mock(record=Mock(side_effect=cause), record_many=Mock(side_effect=cause))
        embedder.token_tracker.set_usage_store(store)
        with pytest.raises(UsagePersistenceError) as caught:
            embedder.embed_texts(texts)
    assert caught.value.__cause__ is cause
    assert store.record.call_count == int(len(texts) == 1)
    assert store.record_many.call_count == int(len(texts) > 1)
    if len(texts) > 1:
        assert len(store.record_many.call_args.args[0]) == 2
    fake_client.embeddings.create.assert_not_called()


def test_send_guard_nested_mapping_and_reset():
    seen = []
    with _source_guard(seen, set()):
        with guard.remap_embedding_send_indices([4, 7]):
            with guard.remap_embedding_send_indices([1, 0]):
                guard.check_embedding_send([0, 1])
                for invalid in (-1, 2):
                    with pytest.raises(guard.EmbeddingSendRefusedError):
                        guard.check_embedding_send([invalid])
            guard.check_embedding_send([0])
        guard.check_embedding_send([1])
    guard.check_embedding_send([2])
    assert seen == [[7, 4], [4], [1]]
    mapping = guard.remap_embedding_send_indices([3])
    with guard.embedding_send_guard(seen.append), mapping:
        guard.check_embedding_send([0])
    assert seen[-1] == [3]


def _guarded_client(fake_client, monkeypatch, multimodal=False, batch_size=1, *, cached=False):
    cls = openai_embedder_module.CachedOpenAIEmbedder if cached else openai_embedder_module.OpenAIEmbedder
    embedder = cls(api_key="test", dimension=1, batch_size=batch_size, multimodal=multimodal)
    embedder.token_tracker = Mock(wraps=embedder.token_tracker)
    fake_client.with_options.return_value = fake_client
    send = fake_client.embeddings.create
    send.return_value = _embedding_response([[0.1]])
    if multimodal:
        client = MagicMock()
        monkeypatch.setattr(httpx, "Client", client)
        send = client.return_value.__enter__.return_value.post
        send.return_value.json.return_value = {"data": {"embedding": [0.1]}}
    return embedder, send


@pytest.mark.parametrize("multimodal", [False, True])
@pytest.mark.parametrize("error,prior", [
    (guard.EmbeddingSendRefusedError, None),
    (OperationDeadlineExceededError, "success"),
    (tracker.UsagePersistenceError, None),
    (httpx.ConnectError, "429"),
])
def test_send_guard_before_each_attempt(fake_client, monkeypatch, multimodal, error, prior):
    embedder, send = _guarded_client(fake_client, monkeypatch, multimodal, 1)
    monkeypatch.setenv("OGMEM_EMBED_BASE_DELAY", "0")
    monkeypatch.setenv("OGMEM_EMBED_RETRIES", "2")
    if prior == "429":
        response = httpx.Response(429, request=httpx.Request("POST", "https://example.test"))
        send.side_effect = httpx.HTTPStatusError("busy", request=response.request, response=response)
    failure = error("revoked")
    validate = Mock(side_effect=failure if prior is None else [None, failure])
    with guard.embedding_send_guard(validate), pytest.raises(error) as caught:
        embedder.embed_texts(["first", "later"])
    assert caught.value is failure
    checks = [list(call.args[0]) for call in validate.call_args_list]
    assert checks == {None: [[0]], "success": [[0], [1]], "429": [[0], [0]]}[prior]
    assert send.call_count == int(prior is not None)
    assert embedder.token_tracker.record_embed.call_count == int(prior == "success")
    embedder.token_tracker.record_failure.assert_not_called()


def _source_guard(checks, revoked):
    def validate(indices):
        checks.append(list(indices))
        if revoked.intersection(indices):
            raise guard.EmbeddingSendRefusedError()

    return guard.embedding_send_guard(validate)


@pytest.mark.parametrize("multimodal", [False, True])
def test_send_guard_queued_revocation(fake_client, monkeypatch, multimodal):
    embedder, send = _guarded_client(fake_client, monkeypatch, multimodal, 2)
    capacity = 2
    monkeypatch.setattr(openai_embedder_module, "_EMBED_SEMAPHORE", threading.BoundedSemaphore(capacity))
    full, release = threading.Barrier(capacity + 1, timeout=5), threading.Semaphore(0)
    started, revoked = threading.Event(), set()
    checks = []

    def hold(*args, **kwargs):
        full.wait()
        assert release.acquire(timeout=10)
        return send.return_value

    def queued():
        with _source_guard(checks, revoked):
            started.set()
            embedder.embed_texts(["first", "second"], timeout_seconds=5)

    send.side_effect = hold
    with ThreadPoolExecutor(capacity + 1) as pool:
        holders = pool.map(lambda _: embedder.embed_texts(["hold"], timeout_seconds=5), range(capacity))
        try:
            full.wait()
            send.side_effect = None
            pending = pool.submit(queued)
            assert started.wait(5)
            assert not wait([pending], timeout=0.1).done and not checks
            revoked.add(0 if multimodal else 1)
            release.release()
            with pytest.raises(guard.EmbeddingSendRefusedError):
                pending.result(timeout=5)
            assert checks == ([[0]] if multimodal else [[0, 1]])
            assert send.call_count == capacity
            embedder.token_tracker.record_failure.assert_not_called()
            assert embedder.embed_texts(["next"], timeout_seconds=5) == [[0.1]]
        finally:
            release.release(capacity)
        assert list(holders) == [[[0.1]]] * capacity


@pytest.mark.parametrize("refuse", [False, True])
@tracker.usage_scope("a", "user:u")
def test_cached_send_guard_restores_original_positions(fake_client, monkeypatch, refuse):
    embedder, send = _guarded_client(fake_client, monkeypatch, cached=True)
    embedder.embed_texts(["query", "hit"])
    send.reset_mock()
    seen = []
    texts = ["query", "same", "hit", "same"]
    with _source_guard(seen, {3} if refuse else set()):
        if refuse:
            with pytest.raises(guard.EmbeddingSendRefusedError):
                embedder.embed_texts(texts)
        else:
            assert embedder.embed_texts(texts) == [[0.1]] * 4
        guard.check_embedding_send([0])
    assert seen == [[1], [3], [0]]
    assert [call.kwargs["input"] for call in send.call_args_list] == [["same"]] * (2 - refuse)
    assert embedder.embed_texts(["other"]) == [[0.1]]
    assert seen == [[1], [3], [0]]


def test_send_guard_consumes_remaining_budget(fake_client, monkeypatch):
    embedder, send = _guarded_client(fake_client, monkeypatch)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(openai_embedder_module.time, "monotonic", lambda: clock.now)
    budget_guard = guard.embedding_send_guard(lambda _: setattr(clock, "now", 2.0))
    with budget_guard, pytest.raises(TimeoutError):
        embedder.embed_texts(["first"], timeout_seconds=1.0)
    send.assert_not_called()
    embedder.token_tracker.record_failure.assert_not_called()
