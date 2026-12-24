from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar


class EmbeddingSendRefusedError(RuntimeError):
    """The pending embedding inputs are no longer authorized for sending."""


_SendValidator = Callable[[Sequence[int]], None]
_send_validator = ContextVar[_SendValidator | None]("embedding_send_validator", default=None)


@contextmanager
def embedding_send_guard(validator: _SendValidator) -> Iterator[None]:
    """Validate original input positions immediately before each external send."""
    token = _send_validator.set(validator)
    try:
        yield
    finally:
        _send_validator.reset(token)


def check_embedding_send(indices: Sequence[int]) -> bool:
    """Return whether a validator ran, so callers can refresh their timeout."""
    validator = _send_validator.get()
    if validator is None:
        return False
    validator(indices)
    return True


@contextmanager
def remap_embedding_send_indices(index_map: Sequence[int]) -> Iterator[None]:
    """Map a subset to the parent guard active on entry, independently of billing."""
    parent = _send_validator.get()
    if parent is None:
        yield
        return

    def validate(indices: Sequence[int]) -> None:
        if any(i < 0 or i >= len(index_map) or index_map[i] < 0 for i in indices):
            raise EmbeddingSendRefusedError("Invalid embedding input position")
        parent([index_map[i] for i in indices])

    with embedding_send_guard(validate):
        yield
