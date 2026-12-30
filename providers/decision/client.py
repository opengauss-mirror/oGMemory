# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Jev protocol validation and an injectable, single-request HTTP client."""

import json
import math
import socket
import ssl
import time
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from http.client import (
    HTTPConnection, HTTPResponse, HTTPSConnection, IncompleteRead, parse_headers,
)
from threading import BoundedSemaphore, Lock, Thread, Timer
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from core.errors import OperationDeadlineExceededError
from core.operation_deadline import check_deadline, current_deadline
from providers.token_tracker import UsagePersistenceError

from .config import DecisionConfig
from .usage import DecisionTokenTracker

# Stuck OS resolvers must not accumulate workers or delay interpreter exit.
_DNS_SLOTS = BoundedSemaphore(8)


def _validate_timeout(timeout):
    if timeout is None:
        return None
    try:
        valid = type(timeout) in (float, int) and math.isfinite(timeout) and timeout > 0
    except OverflowError:
        valid = False
    if not valid:
        raise DecisionError("Decision timeout must be positive and finite")
    return float(timeout)


class DecisionError(ValueError):
    """Safe protocol/transport failure, without source text or credentials."""


class ProviderTruncationError(DecisionError):
    """The provider discarded part of the submitted input."""


class InvalidDecisionResponseError(DecisionError):
    """A malformed score response that may succeed if the request is repeated."""


def _request_timeout_error():
    # The request budget ran out before anything was sent: callers handle this
    # like a transport timeout instead of a bare TimeoutError.
    error = DecisionError("Decision request failed")
    error.error_type = error.root_error_type = "TimeoutError"
    error.status_code = error.retry_after = None
    error.retryable_transport = True
    return error


def encode_request(payload):
    return json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()


@dataclass(frozen=True)
class DecisionBatch:
    answers: dict
    choices: dict
    raw: dict
    seconds: float


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _SocketDeadline:
    """One request budget and the socket currently owning its connection."""

    def __init__(self, end):
        self.end = end
        self.lock = Lock()
        self.sock = None
        self.expired = False

    def remaining(self):
        remaining = self.end - time.monotonic()
        if self.expired or remaining <= 0:
            raise TimeoutError("Decision request deadline exceeded")
        return remaining

    @staticmethod
    def stop(sock):
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def expire(self):
        with self.lock:
            self.expired = True
            sock, self.sock = self.sock, None
            self.stop(sock)

    def __call__(self, sock):
        with self.lock:
            try:
                sock.settimeout(self.remaining())
            except BaseException:
                self.stop(sock)
                raise
            self.sock = sock

    def create_connection(self, address, timeout=None, source_address=None):
        addresses = self._resolve(address)
        self.remaining()
        last_error = None
        for family, kind, proto, _, target in addresses:
            self.remaining()
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                self(sock)
                if source_address:
                    sock.bind(source_address)
                sock.connect(target)
                self.remaining()
                return sock
            except OSError as exc:
                last_error = exc
                with self.lock:
                    if self.sock is sock:
                        self.sock = None
                    self.stop(sock)
                self.remaining()
        if last_error is not None:
            raise last_error
        raise OSError("getaddrinfo returns an empty list")

    def _resolve(self, address):
        result = Future()
        slots = _DNS_SLOTS
        if not slots.acquire(timeout=self.remaining()):
            raise TimeoutError("Decision request deadline exceeded")

        def lookup():
            try:
                self.remaining()
                addresses = socket.getaddrinfo(address[0], address[1], 0, socket.SOCK_STREAM)
                result.set_result(addresses)
            except BaseException as exc:
                result.set_exception(exc)
            finally:
                slots.release()

        try:
            self.remaining()
            Thread(target=lookup, daemon=True).start()
        except (TimeoutError, RuntimeError):
            slots.release()
            raise
        return result.result(timeout=self.remaining())

    def wrap_socket(self, context, sock, **kwargs):
        # Deferred handshake makes ownership transfer local and atomic against
        # expiry; the watchdog always sees the socket holding the descriptor.
        with self.lock:
            self.remaining()
            wrapped = context.wrap_socket(sock, do_handshake_on_connect=False, **kwargs)
            self.sock = wrapped
            try:
                wrapped.settimeout(self.remaining())
            except BaseException:
                self.stop(wrapped)
                raise
        wrapped.do_handshake()
        self.remaining()
        return wrapped


class ProxyTunnelError(OSError):
    """An HTTPS proxy answered CONNECT with an HTTP refusal."""

    def __init__(self, code, headers):
        super().__init__(f"Tunnel connection failed: {code}")
        self.code = code
        self.headers = headers


class _TunnelResponse(HTTPResponse):
    # http.client reports a refused CONNECT as a bare OSError; keep the status
    # and headers so it is classified like any other HTTP error response.
    def _read_status(self):
        version, status, reason = super()._read_status()
        if status != HTTPStatus.OK:
            raise ProxyTunnelError(status, parse_headers(self.fp))
        return version, status, reason


class _WatchedHTTPConnection(HTTPConnection):
    def __init__(self, *args, watch, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = watch.create_connection

    def _tunnel(self):
        self.response_class = _TunnelResponse
        try:
            super()._tunnel()
        finally:
            del self.response_class


class _WatchedHTTPSConnection(_WatchedHTTPConnection, HTTPSConnection):
    def __init__(self, *args, watch, **kwargs):
        super().__init__(*args, watch=watch, **kwargs)
        self._context = SimpleNamespace(wrap_socket=partial(watch.wrap_socket, self._context))


@contextmanager
def _socket_deadline(end):
    owner = _SocketDeadline(end)
    timer = Timer(max(0, end - time.monotonic()), owner.expire)
    timer.daemon = True
    timer.start()
    try:
        yield owner
    finally:
        timer.cancel()
        with owner.lock:
            owner.stop(owner.sock)
            owner.sock = None


def _open_once(request, timeout, *, watch=None):
    handlers = [_NoRedirectHandler()]
    if watch is not None:
        class DeadlineHTTPHandler(HTTPHandler):
            def http_open(self, req):
                return self.do_open(partial(_WatchedHTTPConnection, watch=watch), req)

        class DeadlineHTTPSHandler(HTTPSHandler):
            def https_open(self, req):
                return self.do_open(
                    partial(_WatchedHTTPSConnection, watch=watch), req,
                    context=self._context,
                )

        handlers.extend([DeadlineHTTPHandler(), DeadlineHTTPSHandler()])
    return build_opener(*handlers).open(request, timeout=timeout)


def is_probability(value):
    return type(value) in (int, float) and 0 <= value <= 1 and math.isfinite(value)


def _retryable_transport(error):
    cause = error
    seen = set()
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, (HTTPError, ProxyTunnelError, ssl.SSLCertVerificationError)):
            return False
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__
    return isinstance(error, (
        TimeoutError,
        ConnectionError,
        IncompleteRead,
        OSError,
    ))


def _json_entry(value):
    if isinstance(value, dict):
        return all(isinstance(k, str) and _json_entry(v) for k, v in value.items())
    if isinstance(value, list):
        return all(_json_entry(v) for v in value)
    if isinstance(value, float):
        return math.isfinite(value)
    return value is None or isinstance(value, (str, int))


def _validate_questions(state, questions, kind):
    if not isinstance(state, (dict, str)) or not isinstance(questions, dict):
        raise DecisionError("Decision state/questions must be JSON state and a question mapping")
    for name, question in questions.items():
        if not isinstance(name, str) or not name or not isinstance(question, dict):
            raise DecisionError("Decision questions require names and objects")
        if question.get("type") != kind:
            raise DecisionError("Invalid decision question type")
        instructions = question.get("instructions")
        try:
            # The protocol takes text or a JSON object/array, not a bare scalar.
            valid = isinstance(instructions, (str, dict, list)) and _json_entry(instructions)
        except RecursionError:
            valid = False
        if not valid or (
            isinstance(instructions, str) and not instructions.strip()
        ):
            raise DecisionError("Decision instructions are required")
        criteria = question.get("criteria")
        if kind == "choice" and (
            not isinstance(criteria, dict)
            or not criteria
            or any(not isinstance(key, str) or not key for key in criteria)
        ):
            raise DecisionError("Choice requires named criteria")


def _parse_choice(answer, criteria):
    probabilities = answer.get("probabilities")
    if not isinstance(probabilities, dict) or set(probabilities) != set(criteria):
        raise DecisionError("Decision response choice criteria do not match")
    if not all(is_probability(value) for value in probabilities.values()):
        raise DecisionError("Invalid decision choice probability")
    total = math.fsum(probabilities.values())
    if not math.isclose(total, 1, abs_tol=0.02):
        raise DecisionError("Decision choice probabilities do not sum to one")
    choice = answer.get("choice")
    if not isinstance(choice, str) or choice not in probabilities:
        raise DecisionError("Invalid decision choice")
    if not math.isclose(probabilities[choice], max(probabilities.values()), abs_tol=1e-12):
        raise DecisionError("Decision choice is not a maximum probability")
    return {key: value / total for key, value in probabilities.items()}, choice


def _parse_response(raw, questions, kind):
    if not isinstance(raw, dict):
        raise InvalidDecisionResponseError("Decision response must contain an answer mapping")
    usage = raw.get("usage", {})
    if not isinstance(usage, dict):
        raise InvalidDecisionResponseError("Invalid decision usage metadata")
    if (
        usage.get("truncated")
        or usage.get("truncated_questions")
        or usage.get("state_tokens_dropped", 0)
    ):
        raise ProviderTruncationError("Decision response reports truncated input")
    if not isinstance(raw.get("answers"), dict):
        raise InvalidDecisionResponseError("Decision response must contain an answer mapping")
    if set(raw["answers"]) != set(questions):
        raise InvalidDecisionResponseError("Decision response question identifiers do not match")
    answers, choices = {}, {}
    for name, question in questions.items():
        answer = raw["answers"][name]
        if not isinstance(answer, dict) or answer.get("type") != kind:
            raise InvalidDecisionResponseError("Decision response answer type does not match")
        if kind == "choice":
            answers[name], choices[name] = _parse_choice(answer, question["criteria"])
        else:
            score = answer.get("noul")
            if not is_probability(score):
                raise InvalidDecisionResponseError("Invalid decision relevance probability")
            answers[name] = float(score)
    return answers, choices


class JevDecisionClient:
    def __init__(self, config: DecisionConfig, *, transport=None):
        self.config = config
        self.token_tracker = DecisionTokenTracker(config.model)
        self._transport = transport
        self.endpoint = config.endpoint

    def _post(self, data, attempt_deadline, start_attempt):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = "Bearer " + self.config.api_key
        request = Request(self.endpoint, data=data, headers=headers, method="POST")
        with _socket_deadline(attempt_deadline) as owner:
            try:
                start_attempt()
                with _open_once(request, timeout=owner.remaining(), watch=owner) as response:
                    body = response.read()
                    check_deadline()
                    owner.remaining()
                    # Expiry after a complete read is checked by the caller once the
                    # parsed response is kept for its callback and usage accounting.
                    # Bytes keep json's encoding detection, including a UTF-8 BOM.
                    return json.loads(body)
            except UsagePersistenceError:
                raise
            except Exception:
                check_deadline()
                owner.remaining()
                raise

    def _request(
        self, data, questions, kind, attempt_deadline, on_attempt,
        on_response=None, validate=None,
    ):
        check_deadline()
        configured_end = time.monotonic() + self.config.timeout_seconds
        attempt_deadline = min(
            end for end in (configured_end, attempt_deadline, current_deadline())
            if end is not None
        )
        started = time.perf_counter()
        raw, failed = None, True
        attempted = persistence_failed = False

        def check_attempt_deadline():
            check_deadline()
            if attempt_deadline is not None and time.monotonic() >= attempt_deadline:
                raise TimeoutError("Decision request timed out")

        def check_unsent_deadline():
            check_deadline()
            if attempt_deadline is not None and time.monotonic() >= attempt_deadline:
                raise _request_timeout_error()

        def run_pre_callback(callback):
            try:
                callback()
            except UsagePersistenceError:
                raise
            except BaseException:
                check_deadline()
                raise
            check_deadline()
            check_unsent_deadline()

        check_unsent_deadline()
        if validate is not None:
            run_pre_callback(validate)
        if on_attempt is not None:
            run_pre_callback(on_attempt)

        def start_attempt():
            nonlocal attempted
            check_attempt_deadline()
            attempted = True

        try:
            check_attempt_deadline()
            if self._transport is None:
                raw = self._post(data, attempt_deadline, start_attempt)
            else:
                payload = json.loads(data)
                start_attempt()
                raw = self._transport(payload)
            check_attempt_deadline()
            answers, choices = _parse_response(raw, questions, kind)
            check_attempt_deadline()
            failed = False
        except UsagePersistenceError:
            # Not retryable: an expired operation must not re-label it as a timeout.
            persistence_failed = True
            raise
        except OperationDeadlineExceededError:
            check_deadline()
            raise
        except Exception as exc:
            timed_out = False
            try:
                check_attempt_deadline()
            except TimeoutError as timeout:
                timed_out = True
                exc = timeout
            if isinstance(exc, DecisionError):
                raise
            if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError, RecursionError)):
                raise InvalidDecisionResponseError("Invalid decision response JSON") from None
            error = DecisionError("Decision request failed")
            error.error_type = type(exc).__name__
            root = getattr(exc, "reason", None)
            error.root_error_type = (
                type(root).__name__ if isinstance(root, BaseException) else error.error_type
            )
            refusal = exc if isinstance(exc, HTTPError) else (
                root if isinstance(root, ProxyTunnelError) else None
            )
            if refusal is not None:
                error.status_code = refusal.code
                error.retry_after = (
                    refusal.headers.get("Retry-After") if refusal.headers else None
                )
                error.retryable_transport = False
            else:
                error.status_code = None
                error.retry_after = None
                error.retryable_transport = timed_out or _retryable_transport(
                    root if isinstance(root, BaseException) else exc
                )
            raise error from None
        finally:
            try:
                if attempted:
                    try:
                        if on_response is not None:
                            on_response(raw)
                    except (OperationDeadlineExceededError, UsagePersistenceError):
                        raise
                    except Exception:
                        if not failed:
                            raise
                    finally:
                        self.token_tracker.record_response(raw, failed=failed)
            except (OperationDeadlineExceededError, UsagePersistenceError):
                raise
            except BaseException:
                check_deadline()
                raise
            else:
                if not persistence_failed:
                    check_deadline()
        return raw, time.perf_counter() - started, answers, choices

    def evaluate(
        self, state, questions, timeout=None, *, timeout_seconds=None,
        deadline=None, on_attempt=None,
    ):
        timeout = _validate_timeout(timeout)
        timeout_seconds = _validate_timeout(timeout_seconds)
        for budget in (timeout, timeout_seconds):
            if budget is not None:
                end = time.monotonic() + budget
                deadline = end if deadline is None else min(deadline, end)
        return self._evaluate(state, questions, "noul", deadline, on_attempt)

    def prepare_noul(self, state, questions):
        _validate_questions(state, questions, "noul")
        return encode_request({"model": self.config.model, "state": state, "questions": questions})

    def submit_noul(self, data, questions, *, deadline, on_attempt, on_response, validate=None):
        raw, seconds, answers, choices = self._request(
            data, questions, "noul", deadline, on_attempt, on_response, validate)
        return DecisionBatch(answers, choices, raw, seconds)

    def evaluate_choice(self, state, questions):
        return self._evaluate(state, questions, "choice")

    def _evaluate(self, state, questions, kind, attempt_deadline=None, on_attempt=None):
        check_deadline()
        _validate_questions(state, questions, kind)
        try:
            data = encode_request(
                {"model": self.config.model, "state": state, "questions": questions}
            )
        except (TypeError, ValueError, OverflowError):
            raise DecisionError("Decision input must be finite JSON") from None
        if not questions:
            return DecisionBatch({}, {}, {}, 0.0)
        raw, seconds, answers, choices = self._request(
            data, questions, kind, attempt_deadline, on_attempt,
        )
        return DecisionBatch(answers, choices, raw, seconds)
