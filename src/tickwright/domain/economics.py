"""The arithmetic for a fill's fee (ADR-0036) and a boundary's funding (ADR-0037).

Plain functions in ``domain``, because the paper adapter and the engine's tests
both use them (ADR-0032). There is no ``FeeModel`` or ``FundingModel`` seam on
purpose. ADR-0036 and ADR-0037 say why.
"""

from decimal import Decimal

from .instrument import InstrumentSpec


def fill_fee(*, price: Decimal, quantity: Decimal, maker: bool, spec: InstrumentSpec) -> Decimal:
    """The signed fee a fill of ``quantity`` @ ``price`` incurs: ``notional × rate``.

    ``> 0`` is a cost and ``< 0`` is a rebate. ``maker`` only selects the rate. A
    maker fill is **not** a rebate by itself, because the sign comes from the
    configured rate (ADR-0036).

    Not rounded. The venue cuts its own fee to 6 decimals, but live reads that
    number and never calls this.

    ``quantity`` is never negative. A fee does not depend on direction.
    """
    return price * quantity * (spec.maker_fee if maker else spec.taker_fee)


def funding_amount(*, signed_size: Decimal, price: Decimal, spec: InstrumentSpec) -> Decimal:
    """The signed funding a position of ``signed_size`` accrues at one boundary:
    ``− signed_size × price × funding_rate`` (ADR-0037).

    ``< 0`` is paid and ``> 0`` is received, the sign of the venue's
    ``userFunding.usdc``. A long pays at a positive rate and a short receives. The
    account applies ``cash += amount``.

    ``price`` is the caller's choice. Paper passes the last trade, because it has
    no oracle price. Not rounded.
    """
    return -signed_size * price * spec.funding_rate


def funding_boundaries(*, after_ns: int, through_ns: int, interval_ns: int) -> tuple[int, ...]:
    """The funding boundaries crossed in ``(after, through]``, in ascending order.

    A boundary is a multiple of ``interval_ns`` **measured from the Unix epoch**
    (ADR-0037). So a replay crosses the same boundaries a live run would.

    **Every** boundary is returned, because each one is a separate payment. A
    clock that jumps across N boundaries owes N payments.

    ``after`` is excluded and ``through`` is included. So a caller that settled
    ``t`` passes it as the next ``after_ns`` and never gets it again.
    """
    first = after_ns // interval_ns + 1
    last = through_ns // interval_ns
    return tuple(index * interval_ns for index in range(first, last + 1))
