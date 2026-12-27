"""Paper's funding generator: the loop that settles each funding boundary (ADR-0037).

Only paper runs this. On live the venue pays funding and the adapter ingests it.

It uses ``Clock.sleep_until`` and not ``run_cadence``, which skips missed firings.
Every funding boundary is a separate payment. So a time jump across N boundaries
must settle all N, or paper would undercharge.
"""

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from tickwright.domain import (
    Clock,
    EventBus,
    FundingAccrual,
    InstrumentSpec,
    funding_amount,
    funding_boundaries,
)

HOUR_NS = 3_600_000_000_000
"""One hour in nanoseconds: the default interval, and Hyperliquid's own (ADR-0037).

The interval is a parameter but never an environment variable. A paper run's
economics must not depend on ambient config that a live run could also read.
"""

_ZERO = Decimal("0")


@dataclass(frozen=True, slots=True, kw_only=True)
class FundingBasis:
    """What one symbol's accrual is computed from when a boundary is settled.

    ``signed_size`` is the account net from the ledger. ``price`` is the last
    trade, the only price paper has (ADR-0037).
    """

    symbol: str
    signed_size: Decimal
    price: Decimal
    spec: InstrumentSpec


async def run_funding(
    *,
    bus: EventBus,
    clock: Clock,
    account_id: str,
    basis: Callable[[], tuple[FundingBasis, ...]],
    interval_ns: int = HOUR_NS,
) -> None:
    """Settle every funding boundary crossed, until cancelled.

    - It starts from the current time, never from the stored watermark. Boundaries
      that passed while the process was down are not charged, because no price is
      known for them (ADR-0043 §5.1). Later boundaries are charged in full.
    - It may produce a boundary the ledger already has, when a replay rewinds time.
      The ledger's watermark drops that one.
    - ``basis`` is read once per time jump. No fill and no price change happens
      inside a jump, so every boundary in it shares one basis (ADR-0037).
    - An empty ``basis`` settles nothing. This also keeps the first replay tick
      cheap. That tick jumps from time zero to a real date, and the loop would
      otherwise walk every hour since 1970.
    """
    settled_through_ns = clock.timestamp_ns()
    while True:
        await clock.sleep_until(settled_through_ns // interval_ns * interval_ns + interval_ns)
        now_ns = clock.timestamp_ns()
        exposure = basis()
        if exposure:
            for boundary_ns in funding_boundaries(
                after_ns=settled_through_ns, through_ns=now_ns, interval_ns=interval_ns
            ):
                await _settle(
                    bus=bus,
                    clock=clock,
                    account_id=account_id,
                    boundary_ns=boundary_ns,
                    basis=exposure,
                )
        settled_through_ns = now_ns


async def _settle(
    *,
    bus: EventBus,
    clock: Clock,
    account_id: str,
    boundary_ns: int,
    basis: tuple[FundingBasis, ...],
) -> None:
    """Publish one keyed accrual per symbol with a non-zero amount.

    A flat position and a ``funding_rate`` of ``0`` both give zero, so neither
    publishes anything (ADR-0037).
    """
    for entry in basis:
        amount = funding_amount(signed_size=entry.signed_size, price=entry.price, spec=entry.spec)
        if amount == _ZERO:
            continue
        await bus.publish(
            FundingAccrual(
                # ``ts_event`` is the boundary. ``ts_init`` is when this object was
                # built, which is later on a caught-up boundary (ADR-0005).
                ts_event=boundary_ns,
                ts_init=clock.timestamp_ns(),
                account_id=account_id,
                symbol=entry.symbol,
                boundary_ts_ns=boundary_ns,
                amount=amount,
            )
        )
