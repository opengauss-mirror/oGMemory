from __future__ import annotations

import hashlib
import hmac
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest

from billing.webhook import EVENT_QUOTA_WARNING, BillingWebhookDispatcher, WebhookDelivery


def test_webhook_hmac_verification_and_retry():
    attempts, captured = {"n": 0}, []

    def _flaky_post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
        attempts["n"] += 1
        captured.append((body, dict(headers)))
        return 503 if attempts["n"] == 1 else 200

    secret = "test-webhook-secret"
    dispatcher = BillingWebhookDispatcher(default_url="https://hooks.example.com/events", default_secret=secret, max_retries=3, base_backoff_sec=0.01, http_post=_flaky_post, start_worker=False)
    dispatcher.emit(EVENT_QUOTA_WARNING, {"account_id": "acct-1", "usage_pct": 82.0}, idempotency_key="k1")
    dispatcher._queue.join()
    assert dispatcher.stats["delivered"] == 1 and attempts["n"] == 2
    body, headers = captured[-1]
    assert headers["X-OGMem-Signature"] == "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    dispatcher.close()
    assert dispatcher.emit(EVENT_QUOTA_WARNING, {"account_id": "acct-1"}) is False


def test_webhook_url_validation_sanitization_serialization_and_4xx_fail_fast():
    calls: list[tuple[str, bytes]] = []

    def _post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
        calls.append((url, body))
        return 400 if "bad400" in url else 200

    disp = BillingWebhookDispatcher(default_secret="test-signing-key", max_retries=3, base_backoff_sec=0.01, http_post=_post, start_worker=False)
    for bad in ("file:///etc/passwd", "ftp://example.com/hook", "https://[broken", "https://example.com:badport"):
        assert disp.emit(EVENT_QUOTA_WARNING, {"account_id": "a"}, url=bad) is False
    # Non-JSON-serializable datetime payload fails cleanly without killing the worker thread.
    assert disp.emit(EVENT_QUOTA_WARNING, {"account_id": "a", "when": datetime.now(UTC)}, url="https://hooks.example.com/ok") is True
    assert disp.emit(EVENT_QUOTA_WARNING, {"account_id": "a", "model": "gpt-4o", "tokens": 12, "internal_cost_micros": 9}, url="https://hooks.example.com/ok") is True
    assert disp.emit(EVENT_QUOTA_WARNING, {"account_id": "a"}, url="https://hooks.example.com/bad400") is True
    disp._queue.join()
    assert disp.stats["delivered"] == 1 and disp.stats["failed"] == 2 and len(calls) == 2
    parsed = json.loads(calls[0][1].decode("utf-8"))
    assert not (set(parsed["data"]) & {"model", "tokens", "internal_cost_micros"})
    disp.close()


@pytest.mark.parametrize("synchronous", [False, True], ids=["queued", "synchronous"])
def test_webhook_close_drains_retries(synchronous):
    first_post = threading.Event()
    attempts = []
    url = "https://hooks.example.com/events"
    secret = "test-signing-key"
    payload = {"account_id": "acct-1"}

    def post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
        attempts.append(headers["X-OGMem-Signature"])
        if len(attempts) == 1:
            first_post.set()
            if dispatcher._closing.wait(timeout=2):
                return 503
        return 200

    dispatcher = BillingWebhookDispatcher(
        default_url=url, default_secret=secret,
        base_backoff_sec=0.01, http_post=post, start_worker=False,
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        if synchronous:
            delivery = WebhookDelivery(EVENT_QUOTA_WARNING, url, payload, "k1", secret)
            result = executor.submit(dispatcher.deliver_sync, delivery)
        else:
            assert dispatcher.emit(EVENT_QUOTA_WARNING, payload)
        assert first_post.wait(timeout=2)
        dispatcher.close(timeout=2)
        assert len(attempts) == 2 and attempts[0] == attempts[1]
        assert dispatcher.stats == {"delivered": 1, "failed": 0, "queued": 0}
        if synchronous:
            assert result.result()
