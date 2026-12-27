"""How one value this venue reports becomes an engine value, and what
"unreadable" means when it does not (ADR-0011 inv 1, ADR-0048).

It lives in the venue package because the encoding is Hyperliquid's own: every
figure is a decimal string. The universal half, that a figure must be a number,
is ``domain.exact_figure``. A second venue is the signal to promote something
here to a shared home, not before (ADR-0031).
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any, NoReturn

from tickwright.domain import VenueFactUnsupported, VenueReadFailure, exact_figure
from tickwright.observability import NamedEvent, named_event

from .transport import IpRateLimited, UnreadableBody

UNREADABLE = (ArithmeticError, KeyError, TypeError, ValueError)
"""What reading a reported body raises when it cannot be read. Every guard in
this package that answers an unreadable body catches this one tuple.

* ``KeyError``: a field is absent.
* ``TypeError``: a value is the wrong type, such as a re-typed figure or a row
  that is not a mapping.
* ``ValueError``: the type is right and the value is still unreadable, such as a
  non-finite figure or an unknown margin mode.
* ``ArithmeticError``: how ``decimal`` signals. ``Decimal("nope")`` raises
  ``InvalidOperation``, which is **not** a ``ValueError``.

``VenueFactUnsupported`` is left out on purpose (ADR-0048). It means the venue
reported a fact this engine cannot represent, so a retry can never help. It must
escape every guard here and fault the run.
"""


async def read[T](
    *,
    request: str,
    query: dict[str, Any],
    send: Callable[[dict[str, Any]], Awaitable[object]],
    normalize: Callable[[object], T],
    cloids: Sequence[str] = (),
) -> T | VenueReadFailure:
    """One in-flight venue read: send ``query``, and return the answer or how
    the read failed.

    A ``VenueReadFailure`` means the read **failed**, never "the venue said
    nothing" (ADR-0011 inv 1). Each failure is logged before it is returned:

    - ``SEND_FAILED``: an ``OSError``, ``TimeoutError`` included. No body arrived.
      A body that is not ``application/json`` counts here too, because the venue
      did not send it (#720).
    - ``UNREADABLE_BODY``: a body arrived and could not be read. It did not
      decode, or ``normalize`` raised into ``UNREADABLE``.
    - ``RATE_LIMITED_IP``: the venue answered HTTP 429 (ADR-0056).

    All are transient by assumption, so the caller retries at its next deadline.
    They are separate members because a caller with a worklist must know whether
    its next read can still succeed (ADR-0049, ADR-0056).
    ``VenueFactUnsupported`` is not caught here, because no retry can fix it.

    ``normalize`` must be pure. It has its own ``try``, so an ``OSError`` it
    raised is never filed as a dead connection.

    Use this only where something above the caller retries. A failure is a freeze
    signal, and a freeze needs a caller that asks again. ``universe.py`` and the
    boot mode gate have no such caller, so each owns its refusal (ADR-0048 §1).

    The write verbs come here too, with the signed action as ``query``.
    Reconciliation by cloid resolves an order whose send or answer failed
    (ADR-0008 rule 2, ADR-0026, ADR-0048 §4.1).
    """
    try:
        response = await send(query)
    except IpRateLimited as exc:
        _failed_send(request=request, cloids=cloids, error=exc)
        return VenueReadFailure.RATE_LIMITED_IP
    except OSError as exc:
        _failed_send(request=request, cloids=cloids, error=exc)
        return VenueReadFailure.SEND_FAILED
    except UnreadableBody as exc:
        # Caught by its own type, never as a ValueError. The send also signs,
        # and a bug there must still fault the run.
        _unreadable_body(request=request, cloids=cloids, error=exc, response=exc.body)
        return VenueReadFailure.UNREADABLE_BODY
    try:
        return normalize(response)
    except UNREADABLE as exc:
        _unreadable_body(request=request, cloids=cloids, error=exc, response=response)
        return VenueReadFailure.UNREADABLE_BODY


def _failed_send(*, request: str, cloids: Sequence[str], error: OSError) -> None:
    """Name a request whose send died: no body arrived, so nothing was parsed."""
    _failed_read(request, cloids, str(error))


def _unreadable_body(
    *, request: str, cloids: Sequence[str], error: Exception, response: object
) -> None:
    """Name a body that arrived and could not be read, quoting what arrived.

    An unreadable body is usually a venue contract change. An operator who has
    only the exception cannot act on it, so the body goes in the log too.
    """
    _failed_read(request, cloids, f"{error!r} in {request} response {rendered(response)}")


def _failed_read(request: str, cloids: Sequence[str], error: str) -> None:
    """Name a read that yielded no usable answer, however it failed.

    ``error`` says which failure it was. ``cloid`` is ``None`` when the read has
    no order. The key stays, so the record has one shape (#338).

    A cancel batch names one event per order. Each order may still rest, and
    reconciliation never resends a saga's cancel, so the operator needs every
    cloid (ADR-0055). Only a stray's cancel is sent again (ADR-0063).
    """
    named: Sequence[str | None] = cloids or [None]
    for cloid in named:
        named_event(NamedEvent.EXCHANGE_REQUEST_FAILED, request=request, cloid=cloid, error=error)


_RENDER_LIMIT = 300
"""Characters of response body a failed read carries. Enough for the value-shaped
failures; short of a fifty-position body."""


def rendered(response: object) -> str:
    """``response`` bounded for a log line: its key set first, then its body.

    The key set identifies a contract change, so it is never truncated. The body
    is bounded, because the same failure repeats on every cycle.

    Nothing in here may raise. It runs on a path that already decided to fail
    closed, and an escaping exception would turn that into a crash. So the keys
    use ``list``, not ``sorted``: mixed key types have no order.
    """
    shape = f"keys={list(response)} " if isinstance(response, Mapping) else ""
    body = repr(response)
    if len(body) > _RENDER_LIMIT:
        body = f"{body[:_RENDER_LIMIT]}… ({len(body)} chars)"
    return f"{shape}{body}"


def refuse_non_usdc(*, reported: str, row: str) -> NoReturn:
    """Refuse a money figure this venue settled in something other than USDC.

    Money here is a bare ``Decimal`` with USDC implicit (ADR-0029). Accruing the
    figure would add one currency to a line of another, with no record of it.

    Fills and funding detect this in different ways, so each keeps its own check
    and shares only the refusal. A settled venue row never changes, so this is
    ``VenueFactUnsupported`` and not a member of ``UNREADABLE`` (ADR-0048).
    ``reported`` says what the venue actually sent.
    """
    raise VenueFactUnsupported(
        f"{reported}: this engine's money is a bare Decimal with USDC implicit "
        f"(ADR-0029), so it has no home in the ledger. Retrying cannot change a "
        f"settled {row} row."
    )


def figure(reported: object) -> Decimal:
    """One venue figure as an exact number, or a failed read if it is not one.

    Every quantity this venue reports goes through here. It refuses the two
    unreadable values that raise nothing on their own:

    **Not a string.** The venue reports every figure as a decimal string, so a
    JSON number is a contract change. It is not equivalent either.
    ``json.loads`` already made it a ``float``, so digits and scale are lost
    before this runs: ``43250.123456789012345`` arrives as ``43250.12345678901``.
    ``Decimal(str(x))`` cannot bring them back. The parameter is ``object``, not
    ``Any``, so the type checker keeps a caller from skipping the check.

    *(The pinned ``hyperliquid-python-sdk`` 0.24.0 disagrees: its ``Trade``
    declares ``sz: int`` and omits ``tid`` and ``users``. It is stale. The venue's
    ``WsTrade`` docs and our recorded frames both show strings.)*

    **Not finite.** ``Decimal("nan")`` and ``Decimal("Infinity")`` are valid
    constructions, so ``exact_figure`` refuses them.

    Both raise into ``UNREADABLE``, which every caller already catches.
    """
    if not isinstance(reported, str):
        raise TypeError(f"non-string figure {reported!r}")
    return exact_figure(Decimal(reported))
