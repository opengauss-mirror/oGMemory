# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Volcengine Ark Embedder.

Uses ``volcenginesdkarkruntime`` to call doubao-embedding-vision-250615
via the multimodal embeddings endpoint.
"""

import logging
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Final

import httpx

from core.errors import OperationDeadlineExceededError
from core.interfaces import Embedder
from core.operation_deadline import check_deadline, operation_deadline, remaining_seconds
from providers import token_tracker
from providers.embedding_send_guard import EmbeddingSendRefusedError, check_embedding_send
from providers.token_tracker import TokenTracker, embedding_input_scope, embedding_usage_tokens

_ABORTS = (EmbeddingSendRefusedError, OperationDeadlineExceededError, token_tracker.UsagePersistenceError)


def _load_ark_exceptions(sdk):
    def resolve(name):
        cls = getattr(sdk, name, None)
        if cls is None:
            cls = getattr(getattr(sdk, "_exceptions", None), name, None)
        if not isinstance(cls, type) or not issubclass(cls, BaseException):
            raise ImportError(f"Unsupported volcenginesdkarkruntime exception layout: {name}")
        return cls

    return resolve("ArkAPIStatusError"), resolve("ArkAPITimeoutError")


def _is_timeout_error(error: BaseException, *, status_errors, timeout_errors) -> bool:
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, status_errors):
            return False
        if isinstance(error, timeout_errors):
            return True
        error = error.__cause__
    return False

@dataclass
class _Send:
    index: int
    abort: Exception | None = None


_send: ContextVar[_Send] = ContextVar("ark_embedding_send")

logger = logging.getLogger(__name__)

DEFAULT_MODEL: Final[str] = "doubao-embedding-vision-250615"
DEFAULT_DIMENSION: Final[int] = 1024
DEFAULT_BASE_URL: Final[str] = "https://ark.cn-beijing.volces.com/api/coding/v3"


class VolcengineEmbedder(Embedder):
    """Dense embedder backed by Volcengine Ark API.

    Uses the multimodal embeddings endpoint with text input, which is
    using text input via the multimodal embeddings endpoint.
    """

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        base_url: str = DEFAULT_BASE_URL,
        dimension: int = DEFAULT_DIMENSION,
    ):
        try:
            import volcenginesdkarkruntime  # noqa: F401
        except ImportError:
            raise ImportError(
                "volcenginesdkarkruntime is required for VolcengineEmbedder. "
                "Install with: pip install volcenginesdkarkruntime"
            )

        self._model_name = model
        self._dimension = dimension
        status, timeout = _load_ark_exceptions(volcenginesdkarkruntime)
        self._status_errors = (httpx.HTTPStatusError, status)
        self._timeout_errors = (TimeoutError, httpx.TimeoutException, timeout)
        self._http_client = httpx.Client(
            follow_redirects=False, event_hooks={"request": [self._before_request]},
        )
        try:
            self._client = volcenginesdkarkruntime.Ark(
                api_key=api_key, base_url=base_url, http_client=self._http_client,
            )
        except Exception:
            try:
                self.close()
            except Exception:
                logger.warning("HTTP client cleanup failed after Ark init error", exc_info=True)
            raise
        self.token_tracker = TokenTracker(model=self._model_name, provider="volcengine")
        logger.info(
            "VolcengineEmbedder loaded: model=%s, dim=%d", model, dimension,
        )

    @staticmethod
    def _before_request(request: httpx.Request) -> None:
        state = _send.get()
        if state.abort is not None:
            raise state.abort
        try:
            check_deadline()
            check_embedding_send([state.index])
            rem = remaining_seconds()
            if rem is not None:
                timeout = dict(request.extensions.get("timeout") or {})
                for phase in ("connect", "read", "write", "pool"):
                    orig = timeout.get(phase)
                    timeout[phase] = rem if orig is None else min(orig, rem)
                request.extensions["timeout"] = timeout
        except _ABORTS as exc:
            state.abort = exc
            raise

    def close(self) -> None:
        self._http_client.close()

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of texts via Ark multimodal embeddings API.

        The multimodal endpoint treats the input list as parts of ONE document,
        so each text must be embedded in a separate API call.
        """
        if not texts:
            return []

        results: list[list[float]] = []
        for index, text in enumerate(texts):
            timeout = remaining_seconds()
            state = _Send(index)
            token = _send.set(state)
            try:
                response = self._client.multimodal_embeddings.create(
                    input=[{"type": "text", "text": text}],
                    model=self._model_name,
                    dimensions=self._dimension,
                    **({"timeout": timeout} if timeout is not None else {}),
                )
            except _ABORTS:
                raise
            except Exception as exc:
                if state.abort is not None:
                    raise state.abort
                if isinstance(exc.__cause__, _ABORTS):
                    raise exc.__cause__
                if _is_timeout_error(
                    exc, status_errors=self._status_errors, timeout_errors=self._timeout_errors
                ):
                    check_deadline()
                with embedding_input_scope([index]):
                    self.token_tracker.record_failure('embedding')
                raise
            finally:
                _send.reset(token)
            usage = getattr(response, 'usage', None)
            total = embedding_usage_tokens(usage)
            estimated_tokens = max(1, len(text) // 4) if total is None else None
            with embedding_input_scope([index]):
                self.token_tracker.record_embed(
                    total or 0,
                    usage_known=total is not None,
                    estimated_tokens=estimated_tokens,
                )
            data = response.data
            if hasattr(data, "embedding"):
                results.append(data.embedding)
            elif isinstance(data, list) and len(data) > 0:
                results.append(data[0].embedding)
            else:
                raise ValueError(f"Unexpected embedding response for text: {text[:50]}")
            check_deadline()
        return results

    def embed_texts_with_timeout(self, texts: list[str], *, timeout_seconds: float) -> list[list[float]]:
        with operation_deadline(timeout_seconds):
            return self.embed_texts(texts)

    @property
    def dimension(self) -> int:
        return self._dimension

    @property
    def model(self) -> str:
        return self._model_name
