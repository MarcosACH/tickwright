"""Instrument specs and the shared, pure quantizer (ADR-0017).

A spec comes from config on paper and from the venue's meta endpoint on
Hyperliquid (ADR-0031). The quantizer lives in ``domain`` because the ``engine``
guard and the ``venues`` adapters both use it, and neither may import the other
(ADR-0032).
"""

from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_UP, Decimal

from .enums import Side
from .events import MarkTick


@dataclass(frozen=True, slots=True, kw_only=True)
class InstrumentSpec:
    """Per-symbol venue metadata (ADR-0017/0030).

    - ``max_sig_figs``: the significant-figures cap on a price. ``None`` leaves
      only the decimal-places rule. See ``quantize_price``.
    - ``maker_fee``/``taker_fee``: signed rates on notional, **paper only**. Live
      books the fee the venue reports (ADR-0036). The ``0`` default means no fees.
      To model Hyperliquid, configure its positive base rates.
    - ``funding_rate``: the signed rate **per boundary**, **paper only**
      (ADR-0037). Positive means longs pay. It is not the venue's 8-hour headline
      rate.
    - ``max_leverage``: the venue's leverage cap. It bounds the configured
      ``LeverageSpec`` (ADR-0044 §9). The default is ``1``, because ``0`` would
      refuse every start.
    - ``margin_maint``: the flat first-tier maintenance **fraction** of notional
      (ADR-0040 §4).
    """

    symbol: str
    sz_decimals: int
    max_decimals: int
    min_notional: Decimal
    max_sig_figs: int | None = None
    maker_fee: Decimal = Decimal("0")
    taker_fee: Decimal = Decimal("0")
    funding_rate: Decimal = Decimal("0")
    max_leverage: int = 1
    margin_maint: Decimal = Decimal("0")


@dataclass(frozen=True, slots=True, kw_only=True)
class Approved:
    """The guard approved a ``PlaceSignal``, quantized to venue-valid values.

    ``quantity``/``price`` are what the order is actually placed at (``price`` is
    ``None`` for a MARKET).
    """

    quantity: Decimal
    price: Decimal | None


@dataclass(frozen=True, slots=True, kw_only=True)
class Denied:
    """The guard refused a ``PlaceSignal`` (``DENIED``, ADR-0010): never sent,
    safe to recreate. ``reason`` is the refusal cause for the ``OrderDenied``."""

    reason: str


type GuardDecision = Approved | Denied
"""A ``PreTradeGuard`` verdict (ADR-0017): quantized ``Approved`` or ``Denied``."""


@dataclass(frozen=True, slots=True, kw_only=True)
class PreTradeReading:
    """The account state a ``PreTradeGuard`` judges one placement against.

    The guard is built before the read-models exist, so it cannot hold them.
    The ``Checkpointer`` builds this snapshot in the same synchronous call as
    the check, so its parts cannot disagree. It holds no clock and no verdict.
    """

    symbol: str
    side: Side
    account_net_size: Decimal
    """Signed, over every partition of ``symbol``, the unattributed one included.
    The venue holds one position per symbol, so this is the size it sees."""
    strategy_net_size: Decimal
    """Signed, the placing strategy's own partition of ``symbol`` only. A
    reduce-only order must shrink this, not just the account net (ADR-0058)."""
    open_remainder: Decimal
    """The unfilled part of every open order on ``side``, summed. A ``PENDING``
    order counts: it may already be at the venue (ADR-0008)."""
    mark: MarkTick | None
    """The latest mark for ``symbol``, or ``None`` when none was ever seen. One
    field, so the price and its time are always present or absent together."""


@dataclass(frozen=True, slots=True, kw_only=True)
class KillSwitchState:
    """The persisted global kill-switch state (ADR-0026).

    Durable and sticky: ``tripped`` outlives a crash and is cleared only by an
    explicit reset. ``reason`` is the operator's note from the trip; ``ts_ns`` is
    when the state was last written (UTC epoch ns).
    """

    tripped: bool
    reason: str | None
    ts_ns: int


def quantize_size(size: Decimal, spec: InstrumentSpec) -> Decimal:
    """Round ``size`` **down** to ``spec.sz_decimals`` decimal places (ADR-0017).

    Down, never nearest: quantization must never place more than the strategy
    intended. A size that rounds to zero is the guard's ``DENIED`` signal.
    """
    quantum = Decimal(1).scaleb(-spec.sz_decimals)
    return size.quantize(quantum, rounding=ROUND_DOWN)


def quantize_price(price: Decimal, side: Side, spec: InstrumentSpec) -> Decimal:
    """Round ``price`` to a venue-valid grid, toward the **passive side** (ADR-0017).

    A BUY rounds **down** and a SELL rounds **up**, so rounding never makes an
    order more aggressive than intended. A valid price has at most
    ``max_sig_figs`` significant figures *and* at most ``max_decimals −
    sz_decimals`` decimal places. An integer price is always valid.
    """
    decimals = _allowed_decimals(price, spec)
    quantum = Decimal(1).scaleb(-decimals)
    rounding = ROUND_DOWN if side is Side.BUY else ROUND_UP
    return price.quantize(quantum, rounding=rounding)


def below_min_notional(price: Decimal, quantity: Decimal, spec: InstrumentSpec) -> bool:
    """True if ``price × quantity`` falls **below** ``spec.min_notional`` (ADR-0017).

    The one home for the min-notional boundary rule — a peer of the quantizers.
    Strictly below: a notional exactly equal to ``min_notional`` clears. To judge
    an order, use ``min_notional_refuses``, which adds the whole-close exception.
    """
    return price * quantity < spec.min_notional


def min_notional_refuses(
    price: Decimal,
    quantity: Decimal,
    spec: InstrumentSpec,
    *,
    side: Side,
    reduce_only: bool,
    account_net: Decimal,
) -> bool:
    """Whether the min notional refuses this order (ADR-0017, ADR-0058).

    The guard asks it for a LIMIT before send (``DENIED``). An ``Exchange``
    adapter asks it for a MARKET at the fill price (``REJECTED``). One rule, so
    the two halves can never disagree.

    The venue takes an order under the minimum when it covers the whole
    position. Only a reduce-only order gets that exception. A plain order keeps
    the minimum even for a whole close, which is stricter than the venue.
    ``account_net`` is signed, and only an order against it can cover it.
    """
    if not below_min_notional(price, quantity, spec):
        return False
    direction = 1 if side is Side.BUY else -1
    closes_net = reduce_only and direction * account_net < 0 and quantity >= abs(account_net)
    return not closes_net


def _allowed_decimals(price: Decimal, spec: InstrumentSpec) -> int:
    """The maximum decimal places a valid price of ``price``'s magnitude may keep.

    The decimals cap is fixed (``max_decimals − sz_decimals``). The sig-figs cap
    depends on magnitude: keeping ≤ ``max_sig_figs`` significant figures allows
    ``(max_sig_figs − 1) − adjusted`` decimal places, where ``adjusted`` is the
    exponent of the most significant digit. Clamped at 0 — never negative — so an
    integer price is always valid regardless of its significant-figure count.
    """
    decimals = spec.max_decimals - spec.sz_decimals
    if spec.max_sig_figs is not None and price != 0:
        by_sig_figs = (spec.max_sig_figs - 1) - price.adjusted()
        decimals = min(decimals, by_sig_figs)
    return max(0, decimals)
