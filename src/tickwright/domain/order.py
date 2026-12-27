"""The order-lifecycle saga record (ADR-0007 / ADR-0008).

``Order.apply`` is the only place that decides whether a transition is legal and
whether an event is a duplicate. An event already applied is a no-op, so
redelivery is safe. An illegal transition raises ``InvariantViolation`` rather
than corrupt the state (ADR-0014).
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal

from .enums import OrderState, OrderType, Side, TimeInForce
from .errors import InvariantViolation
from .events import (
    OrderDenied,
    OrderEvent,
    OrderFailed,
    OrderFilled,
    OrderFillEvent,
    OrderPartiallyFilled,
    OrderRejected,
)
from .ids import SignalId

# Legal saga transitions as (from_state, to_state) pairs (ADR-0007).
_LEGAL_TRANSITIONS: frozenset[tuple[OrderState, OrderState]] = frozenset(
    {
        (OrderState.PENDING, OrderState.SUBMITTED),
        (OrderState.PENDING, OrderState.DENIED),
        # Recovery-only: a durable write-ahead intent the venue positively has
        # no record of — attempted, proven never landed (ADR-0010, ADR-0008).
        (OrderState.PENDING, OrderState.FAILED),
        (OrderState.SUBMITTED, OrderState.LIVE),
        (OrderState.SUBMITTED, OrderState.PARTIALLY_FILLED),
        (OrderState.SUBMITTED, OrderState.FILLED),
        (OrderState.SUBMITTED, OrderState.CANCELLED),
        (OrderState.SUBMITTED, OrderState.REJECTED),
        (OrderState.SUBMITTED, OrderState.FAILED),
        (OrderState.LIVE, OrderState.PARTIALLY_FILLED),
        (OrderState.LIVE, OrderState.FILLED),
        (OrderState.LIVE, OrderState.CANCELLED),
        (OrderState.LIVE, OrderState.REJECTED),
        (OrderState.PARTIALLY_FILLED, OrderState.PARTIALLY_FILLED),
        (OrderState.PARTIALLY_FILLED, OrderState.FILLED),
        (OrderState.PARTIALLY_FILLED, OrderState.CANCELLED),
    }
)

# The terminal states: no transition leaves them, so a cancel request against
# one is a no-op (ADR-0010 taxonomy, ADR-0026). The store reads it too, so a
# boot loads only the orders not in it (issue #728).
TERMINAL_STATES: frozenset[OrderState] = frozenset(
    {
        OrderState.FILLED,
        OrderState.CANCELLED,
        OrderState.DENIED,
        OrderState.REJECTED,
        OrderState.FAILED,
    }
)

# The states of an order the venue acked and still works. Reconcile asks the
# ghost gate about one it cannot find. A restarted paper venue rebuilds only
# these, because a PENDING or SUBMITTED one may never have reached it (#484).
WORKING_STATES: frozenset[OrderState] = frozenset({OrderState.LIVE, OrderState.PARTIALLY_FILLED})


def consumed_seq(signal_id: str, cancel_signal_id: str | None) -> int:
    """The highest seq one order consumed: its place seq, or its cancel's if higher.

    A cancel consumes a seq too, so a restart must not reuse it (ADR-0026). It
    takes the two ids, not an ``Order``, so a store can read them from a row
    without building the saga (#734)."""
    seq = _seq_of(signal_id)
    if cancel_signal_id is not None:
        seq = max(seq, _seq_of(cancel_signal_id))
    return seq


def _seq_of(signal_id: str) -> int:
    """The seq in an order's ``signal_id``.

    Only ``SignalId.render`` makes these ids, so a malformed one is an engine
    bug. It must fault the engine (ADR-0014). A bare ``ValueError`` inside a
    strategy's cascade would be logged as a strategy bug (ADR-0024)."""
    try:
        return SignalId.parse(signal_id).seq
    except ValueError as exc:
        raise InvariantViolation(f"malformed signal_id {signal_id!r}") from exc


@dataclass(frozen=True, slots=True, kw_only=True)
class OpenOrderView:
    """A frozen copy of one open order, as ``Portfolio.open_orders()`` returns it (ADR-0041 §3).

    The strategy knows the order by its ``signal_id``. There is no ``cloid`` and no
    venue order id, so the ``cloid`` stays out of strategy code (ADR-0006). It is
    not the ``Order`` itself, because that one carries ``apply()``.
    """

    signal_id: str
    symbol: str
    side: Side
    order_type: OrderType
    time_in_force: TimeInForce | None
    quantity: Decimal
    filled_quantity: Decimal
    price: Decimal | None
    post_only: bool
    reduce_only: bool
    state: OrderState
    cancel_requested: bool


@dataclass(slots=True)
class Order:
    """One order's saga state, keyed by ``cloid`` and advanced by ``apply``."""

    cloid: str
    strategy_id: str
    signal_id: str
    symbol: str
    side: Side
    quantity: Decimal
    order_type: OrderType
    state: OrderState = OrderState.PENDING
    cum_qty: Decimal = Decimal("0")
    venue_oid: str | None = None
    # When the venue first acked the order as resting. It bounds the fill-history
    # read once the venue has dropped the record itself (ADR-0011 inv 2).
    acked_ts_ns: int | None = None
    # When the engine created the saga. A venue read by cloid can answer with an
    # order from an earlier life under the same cloid. This stamp is how the
    # read tells that record from ours before an oid exists (#354).
    created_ts_ns: int | None = None
    reason: str | None = None
    cancel_requested: bool = False
    cancel_requested_ts: int | None = None
    cancel_signal_id: str | None = None
    # A flatten order's partition sizes, read once at place (ADR-0054). Each fill splits against
    # them, so a fill booked after a restart gives the same moves. ``None`` for any other order.
    split_basis: tuple[tuple[str, Decimal], ...] | None = None
    # The terms the venue got at place. Paper keeps its book in memory only, so a
    # restarted paper venue rebuilds its resting orders from these (#484). A row
    # written before they existed has no price, and paper leaves it out.
    price: Decimal | None = None
    time_in_force: TimeInForce | None = None
    post_only: bool = False
    reduce_only: bool = False
    _applied_event_ids: set[str] = field(default_factory=set, init=False, repr=False)

    def __post_init__(self) -> None:
        # Every order write reads the seq from these ids (#734). So a malformed
        # one fails here, where the saga is built or restored, and never
        # halfway through a store write.
        consumed_seq(self.signal_id, self.cancel_signal_id)

    @property
    def applied_event_ids(self) -> frozenset[str]:
        """The ``event_id``s already applied. A ``Store`` must save and restore them.

        Durable, unlike ``Position``'s set. One order's fills bound its size
        (ADR-0043 §4).
        """
        return frozenset(self._applied_event_ids)

    @property
    def fill_count(self) -> int:
        """How many fills the saga has booked.

        A restarted paper venue numbers the next fill after these, so it never
        reuses a booked trade id (#484). The prefix is ``OrderFillEvent.event_id``.
        """
        prefix = f"{self.cloid}:fill:"
        return sum(1 for event_id in self._applied_event_ids if event_id.startswith(prefix))

    def has_booked(self, trade_id: str) -> bool:
        """Whether the saga booked the fill with this venue ``trade_id``.

        The key is ``OrderFillEvent.event_id``, the one the dedup uses.
        """
        return f"{self.cloid}:fill:{trade_id}" in self._applied_event_ids

    @property
    def is_terminal(self) -> bool:
        """Whether the saga has reached a terminal state (no transition leaves it)."""
        return self.state in TERMINAL_STATES

    @property
    def consumed_seq(self) -> int:
        """The highest seq this order consumed, place or cancel (ADR-0026).

        The store raises the seq record to it on every write (#734), and a
        cancel all reaches only an order below it (ADR-0055)."""
        return consumed_seq(self.signal_id, self.cancel_signal_id)

    def request_cancel(self, *, signal_id: str, ts_ns: int) -> bool:
        """Record cancel intent as a durable marker, **not** an FSM state (ADR-0026).

        The order keeps its state and can still fill, and a fill wins the race.
        Returns ``True`` if this call set the marker. Returns ``False`` if the
        order is terminal or already marked, so the caller sends no second cancel.
        A repeated ``CancelSignal`` keeps the first ``signal_id`` and timestamp.

        The cancel's own ``signal_id`` is kept so a restart never reuses its seq
        (ADR-0026, ADR-0016).
        """
        # Checked before any skip. It may become ``cancel_signal_id`` (#734).
        _seq_of(signal_id)
        if self.is_terminal or self.cancel_requested:
            return False
        self.cancel_requested = True
        self.cancel_requested_ts = ts_ns
        self.cancel_signal_id = signal_id
        return True

    def request_cancel_all(self, *, signal_id: str, ts_ns: int) -> bool:
        """Record a strategy's cancel all on this saga (ADR-0055).

        It reaches only an order sent before it, which means a lower seq. So a
        redelivered cancel all never cancels an order sent after it. The caller
        passes only the strategy's own orders, because seqs from two strategies
        do not compare.

        Unlike ``request_cancel``, it does not skip every order already marked.
        An earlier cancel may never have reached the venue, so a newer cancel all
        takes the marker and the caller sends again. A marker with this seq or a
        higher one is skipped, so a redelivered cancel all sends nothing twice.
        Returns ``True`` if the caller should send the cancel.
        """
        seq = _seq_of(signal_id)
        if self.is_terminal or seq <= self.consumed_seq:
            return False
        self.cancel_requested = True
        if self.cancel_requested_ts is None:
            self.cancel_requested_ts = ts_ns
        self.cancel_signal_id = signal_id
        return True

    def mark_operator_cancel(self, *, ts_ns: int) -> None:
        """Record the operator's cancel all on this saga (ADR-0052).

        Unlike ``request_cancel``, it does not skip an order already marked. An
        earlier cancel may never have reached the venue, so the operator sends
        again. It never sets ``cancel_signal_id``, because the operator consumes
        no strategy seq. So the seq a restart recovers stays the same.
        """
        if self.is_terminal:
            return
        self.cancel_requested = True
        if self.cancel_requested_ts is None:
            self.cancel_requested_ts = ts_ns

    @classmethod
    def restore(
        cls,
        *,
        cloid: str,
        strategy_id: str,
        signal_id: str,
        symbol: str,
        side: Side,
        quantity: Decimal,
        order_type: OrderType,
        state: OrderState,
        cum_qty: Decimal,
        venue_oid: str | None,
        acked_ts_ns: int | None = None,
        created_ts_ns: int | None = None,
        reason: str | None,
        cancel_requested: bool,
        cancel_requested_ts: int | None,
        cancel_signal_id: str | None,
        applied_event_ids: Iterable[str],
        split_basis: tuple[tuple[str, Decimal], ...] | None = None,
        price: Decimal | None = None,
        time_in_force: TimeInForce | None = None,
        post_only: bool = False,
        reduce_only: bool = False,
    ) -> "Order":
        """Rebuild a checkpointed saga exactly as persisted (ADR-0008 recovery).

        The dedup set comes back too, so an event from before the crash is still a
        no-op. The cancel marker and the cancel's ``signal_id`` come back so
        reconciliation can resolve a cancel whose ack was lost, and no seq is
        reused (ADR-0026).
        """
        order = cls(
            cloid=cloid,
            strategy_id=strategy_id,
            signal_id=signal_id,
            symbol=symbol,
            side=side,
            quantity=quantity,
            order_type=order_type,
            state=state,
            cum_qty=cum_qty,
            venue_oid=venue_oid,
            acked_ts_ns=acked_ts_ns,
            created_ts_ns=created_ts_ns,
            reason=reason,
            cancel_requested=cancel_requested,
            cancel_requested_ts=cancel_requested_ts,
            cancel_signal_id=cancel_signal_id,
            split_basis=split_basis,
            price=price,
            time_in_force=time_in_force,
            post_only=post_only,
            reduce_only=reduce_only,
        )
        order._applied_event_ids.update(applied_event_ids)
        return order

    def apply(self, event: OrderEvent) -> bool:
        """Advance the saga by ``event``; idempotent and transition-checked.

        Returns ``True`` if the event advanced the saga and ``False`` if it was a
        duplicate, so the caller does not publish it again (ADR-0002).
        """
        if event.event_id in self._applied_event_ids:
            return False  # Already reflected — duplicate delivery is a no-op.

        target = event.state
        if (self.state, target) not in _LEGAL_TRANSITIONS:
            raise InvariantViolation(
                f"illegal saga transition {self.state.value} -> {target.value} "
                f"for cloid {self.cloid}"
            )

        self.state = target
        if event.venue_oid is not None:
            self.venue_oid = event.venue_oid
        if target is OrderState.LIVE:
            self.acked_ts_ns = event.ts_event
        if isinstance(event, OrderFillEvent):
            self.cum_qty = event.cum_qty
        if isinstance(event, OrderDenied | OrderRejected | OrderFailed):
            self.reason = event.reason

        self._applied_event_ids.add(event.event_id)
        return True

    def record_ack(self, *, venue_oid: str | None, ts_ns: int) -> bool:
        """Keep what a place answer says about the order, without moving the saga.

        A fill can reach the saga before the place answer does. A reconcile
        pass can deliver it, and so can a venue that pushes fills (#666). The
        answer then finds the saga past ``LIVE``, so it is not a transition. It
        still carries the oid, which the saga reads fills by once the venue
        drops the record (ADR-0011 inv 2). The oid on the answer wins, as it
        does in ``apply``. A time already held is the real ack, so it is kept.

        Returns ``True`` if the saga changed, so the caller checkpoints it.
        """
        if self.state in (OrderState.PENDING, OrderState.SUBMITTED):
            # Here LIVE is a legal move, and only ``apply`` makes it.
            raise InvariantViolation(
                f"place answer for cloid {self.cloid} in state {self.state.value} "
                "is a transition, not a late answer"
            )
        changed = False
        if venue_oid is not None and venue_oid != self.venue_oid:
            self.venue_oid = venue_oid
            changed = True
        if self.acked_ts_ns is None:
            self.acked_ts_ns = ts_ns
            changed = True
        return changed

    def record_fill(
        self,
        *,
        trade_id: str,
        quantity: Decimal,
        price: Decimal,
        ts_event: int,
        ts_init: int,
        fee: Decimal = Decimal("0"),
        reconciliation: bool = False,
    ) -> OrderFillEvent | None:
        """Account a raw fill and return the canonical event to publish, or ``None``.

        It adds to ``cum_qty`` and picks ``OrderFilled`` or
        ``OrderPartiallyFilled``. ``apply`` then does the dedup. Returns ``None``
        for a ``trade_id`` already booked, so the caller publishes nothing.

        ``fee`` goes onto the event unchanged (ADR-0036).

        **A quantity of zero or less raises, before anything changes.**
        ``Position.apply`` checks this too, but that is too late for the saga. The
        ``trade_id`` would already be used up here, and the corrected fill would be
        dropped as a duplicate (ADR-0047).
        """
        if quantity <= Decimal("0"):
            raise InvariantViolation(
                f"fill {trade_id} for order {self.cloid} has non-positive quantity {quantity}"
            )
        cum_qty = self.cum_qty + quantity
        event_type = OrderFilled if cum_qty >= self.quantity else OrderPartiallyFilled
        event = event_type(
            ts_event=ts_event,
            ts_init=ts_init,
            cloid=self.cloid,
            strategy_id=self.strategy_id,
            signal_id=self.signal_id,
            symbol=self.symbol,
            venue_oid=self.venue_oid,
            trade_id=trade_id,
            quantity=quantity,
            price=price,
            cum_qty=cum_qty,
            fee=fee,
            reconciliation=reconciliation,
        )
        return event if self.apply(event) else None
