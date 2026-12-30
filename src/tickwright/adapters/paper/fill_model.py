"""The ``FillModel`` seam — a paper-internal boundary (ADR-0012).

Only ``PaperExchange`` calls it, so it lives here and not in ``domain``.
``ImmediateFillModel`` uses no RNG. ``StochasticFillModel`` adds slippage, queue
position, partial fills and latency, and is deterministic per seed.
"""

import random
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol, runtime_checkable

from tickwright.domain import Clock, InvariantViolation, LimitOrder, MarketOrder, MarketTick, Side


@dataclass(frozen=True, slots=True)
class Fill:
    """How much filled and at what price. The exchange assigns the trade id."""

    quantity: Decimal
    price: Decimal


@dataclass(frozen=True, slots=True)
class StochasticParams:
    """The knobs of ``StochasticFillModel`` (ADR-0012).

    At the defaults it fills like ``ImmediateFillModel``.

    - ``prob_slippage``: the chance that a MARKET price slips.
    - ``max_slippage``: the largest slip, as a fraction of the price.
    - ``prob_fill_on_limit``: the chance that a crossing LIMIT fills on this tick.
    - ``partial_fill_fraction``: the share of the order's size each LIMIT fill offers.
    - ``latency_seconds``: the wait before a fill, on the injected ``Clock``.
    """

    prob_slippage: float = 0.0
    max_slippage: Decimal = Decimal("0")
    prob_fill_on_limit: float = 1.0
    partial_fill_fraction: Decimal = Decimal("1")
    latency_seconds: float = 0.0

    def __post_init__(self) -> None:
        # A ``partial_fill_fraction`` of zero or less is the worst case. The order
        # would never complete, and every crossing tick would publish an empty fill.
        if not 0.0 <= self.prob_slippage <= 1.0:
            raise InvariantViolation(f"prob_slippage must be in [0, 1], got {self.prob_slippage}")
        if not 0.0 <= self.prob_fill_on_limit <= 1.0:
            raise InvariantViolation(
                f"prob_fill_on_limit must be in [0, 1], got {self.prob_fill_on_limit}"
            )
        if not Decimal(0) < self.partial_fill_fraction <= Decimal(1):
            raise InvariantViolation(
                f"partial_fill_fraction must be in (0, 1], got {self.partial_fill_fraction}"
            )
        if self.max_slippage < 0:
            raise InvariantViolation(f"max_slippage must be non-negative, got {self.max_slippage}")
        if self.latency_seconds < 0.0:
            raise InvariantViolation(
                f"latency_seconds must be non-negative, got {self.latency_seconds}"
            )


@runtime_checkable
class FillModel(Protocol):
    """Decides whether an order fills, at what price and for how much.

    The methods are ``async`` so a model can add latency on the injected
    ``Clock`` (ADR-0005).
    """

    async def market_fill(self, order: MarketOrder, tick: MarketTick) -> Fill:
        """Return the fill for a MARKET ``order`` against the latest ``tick``."""
        ...

    async def limit_fill(self, order: LimitOrder, tick: MarketTick) -> Fill | None:
        """Return the fill for a LIMIT ``order`` the exchange found to cross.

        ``None`` means a queue miss: the order does not fill on this tick.
        """
        ...


class ImmediateFillModel:
    """Deterministic, optimistic, zero-slippage, full-fill (ADR-0012 default)."""

    async def market_fill(self, order: MarketOrder, tick: MarketTick) -> Fill:
        return Fill(quantity=order.quantity, price=tick.price)

    async def limit_fill(self, order: LimitOrder, tick: MarketTick) -> Fill:
        # At the limit price even when the tick is better: no price improvement.
        return Fill(quantity=order.quantity, price=order.price)


class StochasticFillModel:
    """Seeded slippage, queue position, partial fills and latency (ADR-0012).

    Every draw must come from ``rng``. Then one seed over the same ticks always
    replays the same fills.
    """

    def __init__(self, *, rng: random.Random, clock: Clock, params: StochasticParams) -> None:
        self._rng = rng
        self._clock = clock
        self._params = params

    async def market_fill(self, order: MarketOrder, tick: MarketTick) -> Fill:
        # Always the full quantity: ``PaperExchange`` relies on it, because the
        # book never holds a MARKET remainder.
        await self._clock.sleep(self._params.latency_seconds)
        return Fill(quantity=order.quantity, price=self._slipped(order.side, tick.price))

    async def limit_fill(self, order: LimitOrder, tick: MarketTick) -> Fill | None:
        # A LIMIT fills at its own price and never slips, as maker or as taker.
        # The fraction is of the working size, not of what is left. The book caps
        # the last fill to the remainder, so partials end in a full fill.
        if self._rng.random() >= self._params.prob_fill_on_limit:
            return None  # A queue miss.
        await self._clock.sleep(self._params.latency_seconds)
        return Fill(quantity=order.quantity * self._params.partial_fill_fraction, price=order.price)

    def _slipped(self, side: Side, price: Decimal) -> Decimal:
        """``price`` moved against ``side`` with probability ``prob_slippage``.

        A BUY pays more and a SELL receives less. The move is a random fraction
        of the price, between 0 and ``max_slippage``.
        """
        if self._rng.random() >= self._params.prob_slippage:
            return price
        magnitude = Decimal(str(self._rng.random())) * self._params.max_slippage
        adverse = Decimal(1) + magnitude if side is Side.BUY else Decimal(1) - magnitude
        return price * adverse
