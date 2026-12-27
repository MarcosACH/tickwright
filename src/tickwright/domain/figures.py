"""The one guard against a figure that is not a number (ADR-0011 inv 1).

It lives in ``domain`` because ``venues`` and ``adapters`` both parse reported
figures, and neither may import the other (ADR-0032).

It checks only that a figure is a number. How a figure may be *encoded* is the
source's own rule. Hyperliquid must send decimal strings, and
``venues/hyperliquid/reading.py`` checks that. A replay file may hold plain
numbers, because the operator writes it.
"""

from decimal import Decimal


def exact_figure(reported: Decimal) -> Decimal:
    """``reported`` back if it is an exact number; ``ValueError`` if it is not.

    ``Decimal("nan")`` and ``Decimal("Infinity")`` parse without raising, so only
    this check stops them. Each does its damage later, far from the bad read:

    - **Ordering a NaN raises.** ``<``, ``>``, ``min`` and ``sorted`` signal
      ``InvalidOperation``, unlike a ``float``. The fault then points at the
      wrong layer.
    - **Equality and arithmetic on a NaN are silent.** ``nan == nan`` is false, so
      an order never reaches ``FILLED`` and a reconcile always sees a gap. One
      ``NaN`` fill also spoils every total built on it.
    - **It is durable.** The store saves ``"NaN"`` and reads it back after a
      restart.
    - **Infinity passes every minimum**, because it is greater than anything.

    It raises ``ValueError`` because every caller already treats that as an
    unreadable figure.
    """
    if not reported.is_finite():
        raise ValueError(f"non-finite figure {reported!r}")
    return reported
