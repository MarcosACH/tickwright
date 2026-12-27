"""What crosses the ``Exchange`` seam that is not an event.

What the engine asks a venue, and what the venue's direct reads answer
(ADR-0004). None of these is ever published on the bus (ADR-0045 §1).
"""

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum

from .enums import OrderType, Side, TimeInForce
from .errors import InvariantViolation
from .events import FillReport, OrderStatusReport
from .leverage import LeverageSpec
from .order import Order

# --- Venue truth for one cloid (a query result, not an event) ---------------


class VenueReadFailure(Enum):
    """How an in-flight venue read failed (ADR-0048, ADR-0049, ADR-0056).

    A failed read is never a view and never an empty book (ADR-0011 inv 1). So it
    is its own type, and not a state inside ``VenueOrderView``.

    The members differ on **whether the next read in the pass can still succeed**:

    - ``SEND_FAILED``: no body arrived. The venue may be unreachable, and every
      other read would wait out a full timeout, so the pass stops. A body the
      venue did not send, such as a proxy's HTML page, counts as no body (#720).
    - ``UNREADABLE_BODY``: a body arrived and could not be read. The venue is up,
      so only that order is skipped.
    - ``RATE_LIMITED_IP``: this IP is over the venue's rate limit. Every other
      read would be refused too, so the pass stops.
    """

    SEND_FAILED = "send_failed"
    UNREADABLE_BODY = "unreadable_body"
    RATE_LIMITED_IP = "rate_limited_ip"


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderRef:
    """What a venue read needs to find one order (``Exchange.fetch_order``).

    The cloid is the key the venue's order record answers to. The oid and the
    ack time are for after the venue has dropped that record: it drops order
    records by count but keeps fills for years, so the fill history is read by
    the oid from the ack time (ADR-0011 inv 2). With no oid there is no fill
    history to read. An oid can come without an ack time. The adapter then has no
    start time for that read.

    The creation time is for before the ack. A cloid can name more than one
    venue order once an earlier life placed it too, and a read by cloid may
    answer with either. A record placed before this saga was created is not
    this saga's order (#354).

    The quantity is the size the saga asked for. A venue that shrank a
    reduce-only order, or filled an IOC order only in part, reports it done
    for less. Only the asked size shows the cut part (ADR-0057, #629).

    The listed oid is an oid the open-order list named under this cloid. The
    stray check reads a saga with no oid by it, so the answer by cloid never
    decides which order is the saga's. The saga does not hold this oid, so the
    creation time check still applies (#652). A venue that keeps one order per
    cloid, as paper does, may ignore it. Only ``fetch_order`` reads it. A
    cancel goes by the saga's own oid, or by cloid when it has none.
    """

    cloid: str
    symbol: str
    venue_oid: str | None = None
    acked_ts_ns: int | None = None
    created_ts_ns: int | None = None
    quantity: Decimal | None = None
    listed_oid: str | None = None

    @classmethod
    def of(cls, order: Order) -> "OrderRef":
        """Everything the venue may need to find ``order``, taken from the saga."""
        return cls(
            cloid=order.cloid,
            symbol=order.symbol,
            venue_oid=order.venue_oid,
            acked_ts_ns=order.acked_ts_ns,
            created_ts_ns=order.created_ts_ns,
            quantity=order.quantity,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ExternalOrderRef:
    """An order the engine did not place, such as one placed by hand in the
    venue UI. It has no cloid of ours and no saga, so the oid is the only key.

    Only a cancel takes it (ADR-0052, ADR-0055). Every read stays keyed by
    cloid through ``OrderRef``. ``fetch_open_orders`` returns it, so the order
    it lists is already the ref its cancel needs.
    """

    symbol: str
    venue_oid: str


@dataclass(frozen=True, slots=True, kw_only=True)
class VenueOrderView:
    """One *successful* venue read for a cloid (``Exchange.fetch_order``).

    ``status`` is the venue's order record, or ``None`` when the venue has no
    record. ``fills`` is that order's fill history (ADR-0011). A read that
    *failed* is a ``VenueReadFailure`` and never a view (inv 1).

    Fills with no status mean the venue dropped the record. An empty view alone
    does not prove the order never landed. The place call may still be open
    (#640), or the venue may have dropped an acked order's record. The reconciler
    decides, from the saga's state.
    """

    status: OrderStatusReport | None
    fills: tuple[FillReport, ...] = ()

    @property
    def has_record(self) -> bool:
        """Whether the venue knows this order at all, by its record or its fills
        (ADR-0008)."""
        return self.status is not None or bool(self.fills)


@dataclass(frozen=True, slots=True, kw_only=True)
class VenueOpenOrder:
    """One resting order with a cloid, from ``AccountAnchor.fetch_open_orders``.

    That read lists an order the engine did not place as an
    ``ExternalOrderRef`` instead. So every listed order has a key to cancel it
    by. The oid is ``None`` on paper, which assigns none. A live venue always
    gives one.

    Not an ``OrderRef``, on purpose. The read carries no saga stamps, and a
    ``fetch_order`` without the created stamp keeps an earlier life's record
    under the same cloid (#354). Only the saga builds the ref for a read.
    """

    symbol: str
    cloid: str
    venue_oid: str | None = None


# --- Venue truth for the account (a query result, not an event) --------------


@dataclass(frozen=True, slots=True, kw_only=True)
class VenuePositionState:
    """One position inside a successful venue account read, normalized.

    ``signed_size`` is positive long and negative short.

    ``notional`` is valued at the venue's own mark at the read, and it is never
    negative. So ``notional / |signed_size|`` is that mark. The reconcile needs
    this: it clears a Tier-2 alert only at the venue's mark (#695, ADR-0040 §6).

    ``isolated_collateral`` is the position's own locked bucket. ``None`` means
    the position is **cross**, backed by the account pool. ``margin_used`` moves
    with the mark in both modes (ADR-0040 §3).

    ``liquidation_price`` is the venue's own number. ``None`` is common for a
    long: the venue leaves the field out when the price would be zero or negative
    (ADR-0046 §6). Never put a computed value in its place (ADR-0034).

    ``leverage`` is the venue's **stored setting** for the symbol. The drift check
    compares it to config (ADR-0044 §10). It cannot be worked out from
    ``margin_used``, because changing the setting never re-margins an open
    position. It has **no default**, because the default would match the most
    common config and hide a setting nobody read.
    """

    symbol: str
    signed_size: Decimal
    entry_price: Decimal | None
    notional: Decimal
    unrealized_pnl: Decimal
    margin_used: Decimal
    isolated_collateral: Decimal | None
    liquidation_price: Decimal | None
    leverage: LeverageSpec

    @property
    def cost_basis(self) -> Decimal:
        """Signed size times entry, as the venue holds it (#582).

        Read off the notional and the unrealized PnL rather than off
        ``entry_price``, because a venue may display a rounded entry. These two
        figures are the ones its own cash line is built from.
        """
        return self.notional.copy_sign(self.signed_size) - self.unrealized_pnl


@dataclass(frozen=True, slots=True, kw_only=True)
class VenueAccountState:
    """One *successful* venue account read (``Exchange.fetch_account_state``).

    The adapter alone knows which venue field each figure came from. A read that
    *failed* is ``None`` and never a state, because an outage must never read as
    a flat book (ADR-0011 inv 1).

    ``cross_maintenance_margin`` covers **cross positions only**, because the
    venue publishes nothing for isolated ones (ADR-0046 §2.1). ``free_margin`` is
    *not* the venue's withdrawable figure, which also deducts margin reserved by
    resting orders (ADR-0046 §2).

    ``as_of_ts_ns`` is the venue's own clock when it composed these figures,
    not the local clock when the read returned. ``Account.ingest`` says why that
    matters (#349). It has no default, so nobody can forget to read it.

    ``cash_quantum`` is the smallest cash unit the venue reports, such as
    ``0.000001`` for USDC to 6 decimals. The reconcile rounds both cash lines to
    it before comparing (ADR-0034 Tier 1). The ledger's own sums are exact, so
    without it a 1e-25 remainder from a division reads as a divergence and
    heals (#580). It has no default because only the venue knows its unit.
    It must be written as ``1`` or ``0.0…01``, with no trailing zero.
    """

    equity: Decimal
    free_margin: Decimal
    cross_maintenance_margin: Decimal
    as_of_ts_ns: int
    cash_quantum: Decimal
    positions: tuple[VenuePositionState, ...] = ()

    def __post_init__(self) -> None:
        # Rounding reads only the exponent. So ``0`` rounds to whole units and
        # hides real gaps, and ``0.0000010`` quietly means 7 decimals. Neither
        # raises on its own, so a wrong unit has to fail here.
        unit = self.cash_quantum
        exponent = unit.as_tuple().exponent
        if not (unit.is_finite() and unit <= 1 and unit == Decimal(1).scaleb(int(exponent))):
            raise InvariantViolation(f"cash_quantum {unit} is not 1 or 0.0…01")


class AccountModeVerdict(Enum):
    """Whether the account is still in a mode whose numbers the engine may heal
    toward (``Exchange.verify_account_mode``, ADR-0046 §4).

    - ``VERIFIED``: the venue answered with a mode the adapter accepts.
    - ``CHANGED``: the venue answered with one it does not. Boot refuses such a
      mode, so it changed since.
    - ``UNREADABLE``: the read failed, timed out, or did not hold a mode.

    **A caller must refuse the heal on both of the last two.** An unread mode is
    not proof that nothing changed. They stay apart only so the alert can tell the
    operator which one happened.
    """

    VERIFIED = "verified"
    CHANGED = "changed"
    UNREADABLE = "unreadable"


# --- Venue-neutral order request (not an event) -----------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class _OrderTerms:
    """The terms every ``PlaceOrder`` carries, whatever its type.

    The venue knows the order by the engine's ``cloid``.

    A ``reduce_only`` order may only shrink the account net. The venue shrinks
    it to the net or rejects it (ADR-0057).
    """

    cloid: str
    symbol: str
    side: Side
    quantity: Decimal
    time_in_force: TimeInForce
    post_only: bool = False
    reduce_only: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class LimitOrder(_OrderTerms):
    """A ``PlaceOrder`` at a limit price.

    The price is always set, so no venue has to check for it (#513)."""

    price: Decimal


@dataclass(frozen=True, slots=True, kw_only=True)
class MarketOrder(_OrderTerms):
    """A ``PlaceOrder`` at the market. It has no price, so nothing can value it
    at one (#513). A venue with no market type bounds the price itself
    (ADR-0030)."""


# The venue-neutral order the ``ExecutionManager`` hands to ``Exchange.place``.
# Two types, so the type checker proves a venue reads a price only from a limit.
type PlaceOrder = LimitOrder | MarketOrder


def place_order_of(order: Order) -> PlaceOrder:
    """The order the venue works for ``order``: its terms, at the size still open.

    A new saga has filled nothing, so that is the full size. A restarted
    paper venue rebuilds a partly filled order from this, so it never works
    the filled part again (#484).

    A row written before the store kept order terms has no time in force.
    This raises on it rather than guess terms nobody chose. A LIMIT saga with
    no price raises too. The emitter refuses that order, so the saga is a bug.

    A MARKET saga that holds a price, from before #513, drops it. No venue ever
    filled a market order at that price.
    """
    if order.time_in_force is None:
        raise InvariantViolation(f"order {order.cloid} has no saved time in force")
    if order.order_type is OrderType.MARKET:
        return MarketOrder(
            cloid=order.cloid,
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity - order.cum_qty,
            time_in_force=order.time_in_force,
            post_only=order.post_only,
            reduce_only=order.reduce_only,
        )
    if order.price is None:
        raise InvariantViolation(f"LIMIT order {order.cloid} has no price")
    return LimitOrder(
        cloid=order.cloid,
        symbol=order.symbol,
        side=order.side,
        quantity=order.quantity - order.cum_qty,
        time_in_force=order.time_in_force,
        price=order.price,
        post_only=order.post_only,
        reduce_only=order.reduce_only,
    )
