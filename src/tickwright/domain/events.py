"""The event schema: frozen dataclasses with provenance-free idempotency keys.

Two properties carry the correctness rules. Both read only the event's own domain
fields (ADR-0025):

* ``partition_key``: the bus's ordering key. It is ``symbol`` on every event except
  ``Wake``, which is ordered per strategy (ADR-0003, ADR-0062).
* ``event_id``: the dedup key, defined per event family in ADR-0025. It never reads
  the ``reconciliation`` flag. So a fill the reconciler built and the venue's own
  copy of the same trade share one id.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import ClassVar

from .enums import AggressorSide, OrderRefusal, OrderState, OrderType, Side, TimeInForce
from .ids import SignalId


@dataclass(frozen=True, slots=True, kw_only=True)
class Event:
    """The base envelope: when the fact occurred and when the object was built.

    Timestamps are UTC epoch nanoseconds (ADR-0005): ``ts_event`` is when the
    fact occurred, ``ts_init`` is ``Clock.timestamp_ns()`` at construction.
    """

    ts_event: int
    ts_init: int

    @property
    def event_id(self) -> str:
        """The dedup key. Implemented per family (ADR-0025)."""
        raise NotImplementedError

    @property
    def partition_key(self) -> str:
        """The bus's ordering key. Implemented per family."""
        raise NotImplementedError


# --- Market data ------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class MarketTick(Event):
    """A last-trade tick from the ``trades`` channel (ADR-0027).

    Single-price (no book side): the paper exchange fills MARKET at ``price`` and
    a LIMIT when a later tick crosses it. ``seq`` is the feed's per-symbol source
    sequence; on the replay path it disambiguates the weak dedup key.
    """

    symbol: str
    price: Decimal
    size: Decimal
    aggressor_side: AggressorSide
    trade_id: str
    seq: int
    venue_trade_id: bool = False
    """Whether ``trade_id`` is a venue-assigned id (the live path, ADR-0027).
    Replay never sets it: a file-sourced trade id is not assumed unique."""

    @property
    def event_id(self) -> str:
        # Weak key (audit/log only, not a correctness key), ADR-0027: the live
        # form leans on the venue's own trade id; the replay form cannot.
        if self.venue_trade_id:
            return f"{self.symbol}:{self.trade_id}"
        return f"{self.symbol}:{self.ts_event}:{self.seq}"

    @property
    def partition_key(self) -> str:
        return self.symbol


@dataclass(frozen=True, slots=True, kw_only=True)
class MarkTick(Event):
    """A symbol's **mark price**, the Tier-2 valuation input (ADR-0039).

    It enters through the ``MarketFeed``, but it is not a trade and never fills an
    order. The ``PortfolioProjection`` values positions at the latest one per
    symbol. No ``Strategy`` receives one.

    Live carries the venue's own mark (``activeAssetCtx.ctx.markPx``). Replay
    carries the last trade price instead.
    """

    symbol: str
    price: Decimal
    seq: int | None = None
    """The feed's per-symbol source sequence. ``ReplayFeed`` sets it, because a
    file may hold several rows at one ``ts_event``. ``None`` on the live channel,
    whose receipt time already tells two marks apart."""

    @property
    def event_id(self) -> str:
        # Weak key (audit/log only, never a correctness key), ADR-0039: only the
        # latest mark matters, so nothing downstream dedups on this.
        if self.seq is None:
            return f"{self.symbol}:{self.ts_event}"
        return f"{self.symbol}:{self.ts_event}:{self.seq}"

    @property
    def partition_key(self) -> str:
        return self.symbol


# --- Accounting inputs with no carrier ---------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class FundingAccrual(Event):
    """One boundary's periodic cash adjustment on a perp position (ADR-0037).

    It is its own event because no fill carries funding (ADR-0045 §1).
    ``PaperExchange`` generates it, and ``HyperliquidExchange`` ingests the
    venue's reported payment unchanged.

    ``amount`` has the sign of ``userFunding.usdc``: ``< 0`` paid, ``> 0``
    received. The account applies ``cash += amount``.

    ``boundary_ts_ns`` is the settlement instant, and the key is built on it. On
    paper it is the epoch-aligned boundary. On live it is the venue's own ``time``.
    """

    account_id: str
    symbol: str
    boundary_ts_ns: int
    amount: Decimal

    @property
    def event_id(self) -> str:
        """``{account}:{symbol}:funding:{boundary}`` (ADR-0037).

        ``amount`` is left out on purpose. A replay rerun can compute the same
        boundary at another price, and that must not read as a second payment.
        """
        return f"{self.account_id}:{self.symbol}:funding:{self.boundary_ts_ns}"

    @property
    def partition_key(self) -> str:
        """The symbol, not the account. One process trades one account, so an
        account key would put the whole stream on one key (ADR-0003, ADR-0038)."""
        return self.symbol


# --- Strategy wake-ups --------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class Wake(Event):
    """One strategy's slot on its wake interval has come (ADR-0062).

    ``ts_event`` is the scheduled slot, not the time the event was built.
    """

    strategy_id: str

    @property
    def event_id(self) -> str:
        # The slot, not ts_init, so a slot built twice dedups to one id.
        return f"{self.strategy_id}:wake:{self.ts_event}"

    @property
    def partition_key(self) -> str:
        # Per strategy, so one strategy's wake-ups stay in order on Kafka.
        return self.strategy_id


# --- Signals (strategy intent) ----------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class Signal(Event):
    """A strategy-emitted order intent. Its ``signal_id`` is the correctness key."""

    strategy_id: str
    symbol: str
    seq: int

    @property
    def signal_id(self) -> str:
        """``{strategy_id}:{symbol}:{seq}``, the same after a replay (ADR-0006).
        ``SignalId`` owns the format."""
        return SignalId(self.strategy_id, self.symbol, self.seq).render()

    @property
    def event_id(self) -> str:
        return self.signal_id

    @property
    def partition_key(self) -> str:
        return self.symbol


@dataclass(frozen=True, slots=True, kw_only=True)
class PlaceSignal(Signal):
    """Intent to place an order (side, qty, type, TIF; ``price`` for LIMIT).

    ``reduce_only`` asks the venue to only shrink the account net, never grow or
    flip it (ADR-0057)."""

    side: Side
    quantity: Decimal
    order_type: OrderType
    time_in_force: TimeInForce
    price: Decimal | None = None
    post_only: bool = False
    reduce_only: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class CancelSignal(Signal):
    """Intent to cancel the order placed by ``target_signal_id`` (ADR-0026).

    A cancel has its **own** ``signal_id``, so a re-emitted cancel dedups like any
    other signal. The ``ExecutionManager`` derives the ``cloid`` from the target,
    so strategy code never sees one (ADR-0006).
    """

    target_signal_id: str


@dataclass(frozen=True, slots=True, kw_only=True)
class CancelAllSignal(Signal):
    """Intent to cancel every open order the strategy sent earlier on ``symbol`` (ADR-0055).

    It names no target. "Earlier" means a lower seq, so a redelivered cancel all
    can never reach an order sent after it."""


# --- Raw venue facts (ExecutionReport) --------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecutionReport(Event):
    """A raw venue fact emitted by an ``Exchange`` adapter (ADR-0015).

    ``reconciliation`` is audit metadata (ADR-0011 inv 6). It is ``True`` on a
    report the ``Reconciler`` publishes and ``False`` on one from the adapter. No
    ``event_id`` reads it, so both copies of one fact dedup to one. The
    ``ExecutionManager`` copies it onto the ``OrderEvent`` it publishes.
    """

    cloid: str
    symbol: str
    reconciliation: bool = False

    @property
    def partition_key(self) -> str:
        return self.symbol


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderStatusReport(ExecutionReport):
    """A raw status fact: the venue reports the order's state (ADR-0025).

    ``status`` is the venue's answer in the saga's own states. Fills travel apart,
    as ``FillReport`` (ADR-0011 inv 4). ``reason`` is optional venue detail for a
    negative status, such as a ``post_only`` rejection. ``event_id`` leaves it out.
    """

    status: OrderState
    venue_oid: str | None = None
    reason: str | None = None

    @property
    def event_id(self) -> str:
        return f"{self.cloid}:{self.status.value}"


@dataclass(frozen=True, slots=True, kw_only=True)
class FillReport(ExecutionReport):
    """A raw fill fact: the venue reports ``trade_id`` filled ``quantity`` @ ``price``.

    ``fee`` is what that trade cost, in USDC (ADR-0029). ``> 0`` is a cost and
    ``< 0`` is a maker rebate. Paper computes it from the spec's rates. Live reads
    the venue's own figure and refuses a fill settled in another token (ADR-0036).
    """

    trade_id: str
    quantity: Decimal
    price: Decimal
    fee: Decimal = Decimal("0")

    @property
    def event_id(self) -> str:
        return f"{self.cloid}:fill:{self.trade_id}"


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderRefusedReport(ExecutionReport):
    """A raw fact: the venue did not take the order, or never answered (ADR-0056).

    It moves no saga. The order's truth is still unknown, so reconcile resolves
    it by cloid. Flatten reads ``refusal`` to choose how long to wait before
    its next attempt. Paper never emits it.

    ``PRICE_BAND`` is the one kind where the outcome is known. The venue judged
    the order and rejected its price against its oracle. A ``REJECTED`` status
    report follows and ends the saga. This report only tells flatten the kind.
    """

    refusal: OrderRefusal

    @property
    def event_id(self) -> str:
        return f"{self.cloid}:refused"


# --- Canonical saga transitions (OrderEvent) --------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderEvent(Event):
    """A canonical saga transition published by the ``ExecutionManager``.

    ``reconciliation`` is audit metadata, as on ``ExecutionReport``.
    """

    cloid: str
    strategy_id: str
    signal_id: str
    symbol: str
    venue_oid: str | None = None
    reconciliation: bool = False

    @property
    def state(self) -> OrderState:
        """The saga state this event records entry into. Set per subclass."""
        raise NotImplementedError

    @property
    def event_id(self) -> str:
        return f"{self.cloid}:{self.state.value}"

    @property
    def partition_key(self) -> str:
        return self.symbol


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderPlaced(OrderEvent):
    """Intent recorded, cloid assigned, not yet sent (``PENDING``)."""

    @property
    def state(self) -> OrderState:
        return OrderState.PENDING


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderSubmitted(OrderEvent):
    """Sent to the venue, awaiting resolution (``SUBMITTED``)."""

    @property
    def state(self) -> OrderState:
        return OrderState.SUBMITTED


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderLive(OrderEvent):
    """Accepted by the venue and working (``LIVE``)."""

    @property
    def state(self) -> OrderState:
        return OrderState.LIVE


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderFillEvent(OrderEvent):
    """The fill-family shape: a fill keyed on ``trade_id`` (ADR-0025).

    ``event_id`` is a correctness key. Every copy of one trade has the same id, so
    ``cum_qty`` and ``fee`` can never count twice.

    ``fee`` comes unchanged from the ``FillReport``. It is **per trade, never
    cumulative**, unlike ``cum_qty``, because the ledger does the summing
    (ADR-0036).
    """

    trade_id: str
    quantity: Decimal
    price: Decimal
    cum_qty: Decimal
    fee: Decimal = Decimal("0")

    @property
    def event_id(self) -> str:
        return f"{self.cloid}:fill:{self.trade_id}"


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderPartiallyFilled(OrderFillEvent):
    """Partly filled, remainder working (``PARTIALLY_FILLED``)."""

    @property
    def state(self) -> OrderState:
        return OrderState.PARTIALLY_FILLED


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderFilled(OrderFillEvent):
    """Fully filled (``FILLED``)."""

    @property
    def state(self) -> OrderState:
        return OrderState.FILLED


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderCancelled(OrderEvent):
    """Cancelled with any recorded fills preserved (``CANCELLED``).

    Also the resolution of a ghost-reconciled ``PARTIALLY_FILLED`` order —
    "the venue refused it" is false for an order it partially executed
    (ADR-0010).
    """

    @property
    def state(self) -> OrderState:
        return OrderState.CANCELLED


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderDenied(OrderEvent):
    """Refused by the pre-trade guard, never sent (``DENIED``, ADR-0010)."""

    reason: str

    @property
    def state(self) -> OrderState:
        return OrderState.DENIED


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderRejected(OrderEvent):
    """Sent, and the venue adjudicated and refused it (``REJECTED``, ADR-0010).

    Includes the ghost-reconciled case: a ``LIVE`` order that vanished with no
    fills recorded.
    """

    reason: str

    @property
    def state(self) -> OrderState:
        return OrderState.REJECTED


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderFailed(OrderEvent):
    """Sent (or attempted) with positive proof it never landed (``FAILED``,
    ADR-0010). Never minted on a timeout — only on a proven hard failure."""

    reason: str

    @property
    def state(self) -> OrderState:
        return OrderState.FAILED


def publishable_event_types() -> tuple[type[Event], ...]:
    """The leaves of the ``Event`` tree, sorted by name.

    Only the leaves are built and published. Anything that must hold for every
    event on the wire, such as a codec, walks this list. So it covers a new family
    at once.

    Read from the module namespace, not ``__subclasses__()``. ``slots=True``
    recreates each class, and the old originals stay in ``__subclasses__()`` until
    garbage collection.
    """
    classes = [
        obj
        for obj in globals().values()
        if isinstance(obj, type) and issubclass(obj, Event) and obj is not Event
    ]
    bases = {base for cls in classes for base in cls.__bases__}
    return tuple(sorted((cls for cls in classes if cls not in bases), key=lambda c: c.__name__))


# --- The account grain's synthetic heal (not an event) ----------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class ReconciliationFill:
    """One Tier-1 size heal: the fill the account cycle books to close a gap
    between the ledger's net and the venue's (ADR-0034).

    **Not a bus event** (ADR-0045 §1). The cycle applies it straight to the ledger
    and checkpoints it. It is **not an order** either. The venue reports positions
    and never which order made them, so there is no cloid, signal or saga.

    * ``strategy_id`` is fixed at ``None``, the unattributed partition (ADR-0038).
      It is a ``ClassVar``, so no caller can set it. Giving this flow to a strategy
      would corrupt its PnL. The strategy could also close exposure it never opened.
    * ``side`` is a field, because no saga holds the direction. ``quantity`` is
      never negative.
    * ``fee`` is fixed at zero. The venue's fees are already in the cash line the
      heal corrects toward, so a fee here would count twice.
    * ``event_id`` uses the cycle's ``ts_ns``, never the figures. A retried cycle
      dedups. The same drift a month later is a new heal and must be booked.
    """

    symbol: str
    side: Side
    quantity: Decimal
    price: Decimal
    ts_ns: int

    strategy_id: ClassVar[None] = None
    fee: ClassVar[Decimal] = Decimal("0")

    @property
    def event_id(self) -> str:
        return f"reconcile:{self.symbol}:{self.ts_ns}"


@dataclass(frozen=True, slots=True, kw_only=True)
class CashCorrection:
    """One Tier-1 cash heal: the figure the account cycle corrects the collateral
    line **to** (ADR-0034, ADR-0042 §4).

    It carries a **target**, not a signed adjustment. Applying it again sets the
    same figure, so it needs no dedup. ``event_id`` only says which cycle made it.
    ``Account.correct_cash`` says why a delta would be wrong.

    The target is the venue's **net cash**, not its cash line (#582). A venue
    may round its cost basis, and its cash line carries that rounding. The heal
    adds the ledger's own cost basis back, so the rounding never enters.
    """

    net_cash: Decimal
    ts_ns: int

    @property
    def event_id(self) -> str:
        return f"reconcile:cash:{self.ts_ns}"
