"""Asynchronous HMAC-signed Webhook dispatcher for billing lifecycle events."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from billing.models import iso_utc, utc_now
from billing.store import sanitize_customer_payload

logger = logging.getLogger("ogmem.billing.webhook")

EVENT_HOURLY_SUMMARY = "billing.usage.hourly_summary"
EVENT_QUOTA_WARNING = "billing.quota.warning"
EVENT_QUOTA_DEGRADED = "billing.quota.degraded"
EVENT_QUOTA_EXCEEDED = "billing.quota.exceeded"


@dataclass(frozen=True)
class WebhookDelivery:
    event_type: str
    url: str
    payload: dict[str, Any]
    idempotency_key: str
    secret: str = ""
    attempts: int = 0


def sign_webhook_payload(body: bytes, secret: str) -> str:
    return f"sha256={hmac.new(secret.encode('utf-8'), body, hashlib.sha256).hexdigest()}"

def _is_valid_webhook_url(url: str) -> bool:
    if not url or any(ord(c) < 32 for c in url):
        return False
    try:
        parsed = urlparse(url)
        _ = parsed.port
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname)
    except ValueError:
        return False

def _validate_destination(event_type: str, url: str, secret: str) -> bool:
    if not _is_valid_webhook_url(url):
        logger.warning("Rejecting invalid billing webhook URL for %s", event_type)
        return False
    if isinstance(secret, str) and secret.strip():
        try:
            secret.encode("utf-8")
        except UnicodeEncodeError:
            pass
        else:
            return True
    logger.warning("Billing webhook requires a valid signing secret for %s", event_type)
    return False

def _default_http_post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
    import httpx
    with httpx.stream("POST", url, content=body, headers=headers, timeout=timeout, follow_redirects=False) as response:
        return response.status_code

class BillingWebhookDispatcher:
    """Non-blocking outbound webhook dispatcher with exponential backoff retries."""

    def __init__(
        self, *, default_url: str = "", default_secret: str = "", max_queue_size: int = 1000,
        max_retries: int = 3, base_backoff_sec: float = 0.5, timeout_sec: float = 5.0,
        http_post: Callable[[str, bytes, dict[str, str], float], int] | None = None, start_worker: bool = True,
    ) -> None:
        self._default_url, self._default_secret = str(default_url or "").strip(), str(default_secret or "")
        self._max_retries, self._base_backoff_sec = max(0, int(max_retries)), max(0.01, float(base_backoff_sec))
        self._timeout_sec, self._http_post = max(0.5, float(timeout_sec)), (http_post or _default_http_post)
        self._queue: queue.Queue[WebhookDelivery | None] = queue.Queue(maxsize=max(1, int(max_queue_size)))
        self._closing = threading.Event()
        self._abort = threading.Event()
        self._sync_idle = threading.Event()
        self._sync_idle.set()
        self._active_sync = 0
        self._thread: threading.Thread | None = None
        self._delivered_count = self._failed_count = 0
        self._lock = threading.Lock()
        if start_worker and (self._default_url or http_post is not None):
            self._ensure_worker()

    def _ensure_worker_locked(self) -> bool:
        if self._closing.is_set():
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="ogmem-billing-webhook")
        self._thread.start()
        return True

    def _ensure_worker(self) -> bool:
        with self._lock:
            return self._ensure_worker_locked()
    @property
    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"delivered": self._delivered_count, "failed": self._failed_count, "queued": self._queue.qsize()}

    def emit(
        self, event_type: str, payload: dict[str, Any], *,
        url: str | None = None, secret: str | None = None, idempotency_key: str | None = None,
    ) -> bool:
        target_url = str(url or self._default_url or "").strip()
        target_secret = self._default_secret if secret is None else secret
        if not target_url or not _validate_destination(event_type, target_url, target_secret):
            return False
        idem_key = idempotency_key or f"wh:{event_type}:{uuid4().hex}"
        envelope = {"event_type": event_type, "idempotency_key": idem_key, "occurred_at": iso_utc(utc_now()), "data": sanitize_customer_payload(payload)}
        delivery = WebhookDelivery(event_type=event_type, url=target_url, payload=envelope, idempotency_key=idem_key, secret=target_secret)
        with self._lock:
            if not self._ensure_worker_locked():
                return False
            try:
                self._queue.put_nowait(delivery)
                return True
            except queue.Full:
                logger.warning("Billing webhook queue full; dropping event %s", event_type)
                self._failed_count += 1
                return False

    def deliver_sync(self, delivery: WebhookDelivery) -> bool:
        with self._lock:
            if self._closing.is_set():
                return False
            self._active_sync += 1
            self._sync_idle.clear()
        try:
            return self._deliver(delivery)
        finally:
            with self._lock:
                self._active_sync -= 1
                if self._active_sync == 0:
                    self._sync_idle.set()

    def _deliver(self, delivery: WebhookDelivery) -> bool:
        if not _validate_destination(delivery.event_type, delivery.url, delivery.secret):
            with self._lock:
                self._failed_count += 1
            return False
        try:
            body = json.dumps(sanitize_customer_payload(delivery.payload), ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            logger.warning("Billing webhook %s payload serialization failed: %s", delivery.event_type, exc)
            with self._lock:
                self._failed_count += 1
            return False
        headers = {"Content-Type": "application/json", "X-OGMem-Event": delivery.event_type, "X-OGMem-Idempotency-Key": delivery.idempotency_key}
        headers["X-OGMem-Signature"] = sign_webhook_payload(body, delivery.secret)

        for attempt in range(self._max_retries + 1):
            if self._abort.is_set():
                break
            retryable = True
            try:
                status = self._http_post(delivery.url, body, headers, self._timeout_sec)
                if 200 <= status < 300:
                    with self._lock:
                        self._delivered_count += 1
                    return True
                retryable = status in {408, 429} or status >= 500
                logger.warning("Billing webhook %s returned HTTP %d (attempt %d/%d)", delivery.event_type, status, attempt + 1, self._max_retries + 1)
            except Exception as exc:
                logger.warning("Billing webhook %s failed (attempt %d/%d): %s", delivery.event_type, attempt + 1, self._max_retries + 1, exc)
            if not retryable or attempt >= self._max_retries or self._abort.wait(timeout=self._base_backoff_sec * (2**attempt)):
                break

        with self._lock:
            self._failed_count += 1
        return False

    def _run_loop(self) -> None:
        while not self._closing.is_set() or not self._queue.empty():
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                self._queue.task_done()
                break
            try:
                self._deliver(item)
            except Exception as exc:
                logger.warning("Unexpected billing webhook error for %s: %s", item.event_type, exc)
                with self._lock:
                    self._failed_count += 1
            finally:
                self._queue.task_done()
    def close(self, timeout: float = 3.0) -> None:
        """Drain accepted deliveries within the given time, including retries."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._lock:
            thread = self._thread
            if not self._closing.is_set():
                if thread is not None and thread.is_alive():
                    try:
                        self._queue.put_nowait(None)
                    except queue.Full:
                        pass
                self._closing.set()
        if thread is threading.current_thread():
            return
        if thread is not None:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if (thread is None or not thread.is_alive()) and self._sync_idle.wait(
            timeout=max(0.0, deadline - time.monotonic())
        ):
            return
        self._abort.set()
        raise TimeoutError("Billing webhook shutdown timed out with unfinished deliveries")
