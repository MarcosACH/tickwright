"""One error contract for the whole ``Store`` seam (ADR-0019).

A store member, read or write, either reaches durable storage or raises
``InvariantViolation``. Only that type gets through the containment net around
strategy code (ADR-0024). A raw driver exception there would be logged as a
strategy bug. The engine would go on, although it can no longer save its state.

``close()`` is not covered. A failed close leaks a resource, but it loses no write.
"""

from collections.abc import Callable
from functools import wraps
from typing import Concatenate, Protocol

from tickwright.domain import InvariantViolation


class _Adapter(Protocol):
    """A store adapter, which knows the exception base its driver raises from.

    A property keeps the type covariant, so ``type[sqlite3.Error]`` is accepted. A
    plain class attribute satisfies it.
    """

    @property
    def _driver_error(self) -> type[Exception]: ...


def durable[S: _Adapter, **P, R](
    method: Callable[Concatenate[S, P], R],
) -> Callable[Concatenate[S, P], R]:
    """Translate this member's driver failures into ``InvariantViolation``.

    Wraps the whole body, so a failed commit is caught like a failed write. The
    caller must not go on as if the write landed. If the connection dropped during
    the commit, the result is unknown, the same as after a crash (ADR-0052).
    """

    @wraps(method)
    def guarded(adapter: S, /, *args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return method(adapter, *args, **kwargs)
        except adapter._driver_error as exc:
            raise InvariantViolation(f"store {method.__name__} refused: {exc}") from exc

    return guarded
