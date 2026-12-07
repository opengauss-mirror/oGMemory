"""Jev protocol validation and an injectable, single-request HTTP client."""

import json
import math
import socket
import time
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from http.client import HTTPConnection, HTTPSConnection
from threading import BoundedSemaphore, Lock, Thread, Timer
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from core.errors import OperationDeadlineExceededError
from core.operation_deadline import check_deadline, remaining_seconds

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


class _WatchedHTTPConnection(HTTPConnection):
    def __init__(self, *args, watch, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = watch.create_connection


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


def _is_probability(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1


def _validate_questions(state, questions, kind):
    if not isinstance(state, (dict, str)) or not isinstance(questions, dict):
        raise DecisionError("Decision state/questions must be JSON state and a question mapping")
    for name, question in questions.items():
        if not isinstance(name, str) or not name or not isinstance(question, dict):
            raise DecisionError("Decision questions require names and objects")
        if question.get("type") != kind:
            raise DecisionError("Invalid decision question type")
        instructions = question.get("instructions")
        if not isinstance(instructions, str) or not instructions.strip():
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
    if not all(_is_probability(value) for value in probabilities.values()):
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
    if not isinstance(raw, dict) or not isinstance(raw.get("answers"), dict):
        raise DecisionError("Decision response must contain an answer mapping")
    if set(raw["answers"]) != set(questions):
        raise DecisionError("Decision response question identifiers do not match")
    usage = raw.get("usage", {})
    if not isinstance(usage, dict):
        raise DecisionError("Invalid decision usage metadata")
    if (
        usage.get("truncated")
        or usage.get("truncated_questions")
        or usage.get("state_tokens_dropped", 0)
    ):
        raise DecisionError("Decision response reports truncated input")
    answers, choices = {}, {}
    for name, question in questions.items():
        answer = raw["answers"][name]
        if not isinstance(answer, dict) or answer.get("type") != kind:
            raise DecisionError("Decision response answer type does not match")
        if kind == "choice":
            answers[name], choices[name] = _parse_choice(answer, question["criteria"])
        else:
            score = answer.get("noul")
            if not _is_probability(score):
                raise DecisionError("Invalid decision relevance probability")
            answers[name] = float(score)
    return answers, choices


class JevDecisionClient:
    def __init__(self, config: DecisionConfig, *, transport=None):
        self.config = config
        self.token_tracker = DecisionTokenTracker(config.model)
        self._transport = transport
        base = config.base_url.rstrip("/")
        self.endpoint = (
            base
            if base.endswith("/v1/systemone")
            else base + ("/systemone" if base.endswith("/v1") else "/v1/systemone")
        )

    def _post(self, payload, *, end=None):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = "Bearer " + self.config.api_key
        request = Request(
            self.endpoint,
            data=json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(),
            headers=headers,
            method="POST",
        )
        if end is None:
            timeout = self.config.timeout_seconds
            remaining = remaining_seconds()
            if remaining is not None:
                timeout = min(timeout, remaining)
            with _open_once(request, timeout=timeout) as response:
                return json.load(response)
        with _socket_deadline(end) as owner:
            with _open_once(request, timeout=owner.remaining(), watch=owner) as response:
                return json.load(response)

    def _request(self, payload, questions, kind, timeout=None):
        check_deadline()
        started = time.perf_counter()
        raw, failed = None, True
        end = None
        if timeout is not None:
            budget = min(timeout, self.config.timeout_seconds)
            remaining = remaining_seconds()
            if remaining is not None:
                budget = min(budget, remaining)
            end = time.monotonic() + budget
        try:
            raw = (self._transport(payload) if self._transport is not None
                   else self._post(payload, end=end))
            check_deadline()
            answers, choices = _parse_response(raw, questions, kind)
            check_deadline()
            if end is not None and time.monotonic() >= end:
                raise DecisionError("Decision request deadline exceeded")
            failed = False
        except OperationDeadlineExceededError:
            raise
        except DecisionError:
            check_deadline()
            raise
        except Exception as exc:
            check_deadline()
            error = DecisionError("Decision request failed")
            error.error_type = type(exc).__name__
            root = getattr(exc, "reason", None)
            error.root_error_type = (
                type(root).__name__ if isinstance(root, BaseException) else error.error_type
            )
            error.status_code = exc.code if isinstance(exc, HTTPError) else None
            raise error from None
        finally:
            self.token_tracker.record_response(raw, failed=failed)
        check_deadline()
        return raw, time.perf_counter() - started, answers, choices

    def evaluate(self, state, questions, timeout=None):
        return self._evaluate(state, questions, "noul", timeout=timeout)

    def evaluate_choice(self, state, questions):
        return self._evaluate(state, questions, "choice")

    def _evaluate(self, state, questions, kind, timeout=None):
        timeout = _validate_timeout(timeout)
        _validate_questions(state, questions, kind)
        try:
            payload = json.loads(
                json.dumps(
                    {"model": self.config.model, "state": state, "questions": questions},
                    ensure_ascii=False,
                    allow_nan=False,
                )
            )
        except (TypeError, ValueError, OverflowError):
            raise DecisionError("Decision input must be finite JSON") from None
        if not questions:
            return DecisionBatch({}, {}, {}, 0.0)
        raw, seconds, answers, choices = self._request(payload, questions, kind, timeout=timeout)
        return DecisionBatch(answers, choices, raw, seconds)
