"""``ExecutionManager``: the one engine-internal owner of the order saga (ADR-0015).

Not a Protocol. There is one of it, so every venue gets the same crash-safe saga.
It takes ``Signal``s and raw ``ExecutionReport``s, assigns the ``cloid``, drives
``Order.apply``, and publishes the ``OrderEvent``s strategies consume.

The write order is the safety rule:

- **``PENDING`` is durable before ``Exchange.place``** (ADR-0008). A crash
  mid-send leaves a record that recovery can check against the venue.
- **``SUBMITTED`` is durable only after the send returns.** Until then the record
  stays ``PENDING``.
- **A cancel mark is durable before ``Exchange.cancel``** (ADR-0026). It is
  metadata, not a state, so the order can still fill. The operator's cancel all
  marks each saga the same way (ADR-0052).
- **Every other transition is durable before it is published.** A fill moves the
  ledger in that same write. So a strategy that reads its position in the fill's
  handler sees that fill (ADR-0035).

No timeout ever moves a saga. Only venue facts and reconciliation verdicts do. A
status that arrives after a terminal moves nothing (ADR-0026).

The ``PreTradeGuard`` runs **before** the ``PENDING`` write (ADR-0017). A
``Denied`` order never reaches the exchange. An approved one is placed at the
guard's quantized ``quantity`` and ``price``.
"""

from collections.abc import Sequence
from decimal import Decimal
from typing import TypedDict

from tickwright.domain import (
    OPERATOR,
    CancelAllSignal,
    CancelSignal,
    Denied,
    EventBus,
    ExecutionReport,
    ExternalOrderRef,
    FillReport,
    GuardDecision,
    InvariantViolation,
    Order,
    OrderAnchor,
    OrderCancelled,
    OrderDenied,
    OrderEvent,
    OrderFailed,
    OrderFilled,
    OrderLive,
    OrderPartiallyFilled,
    OrderPlaced,
    OrderRef,
    OrderRejected,
    OrderState,
    OrderStatusReport,
    OrderSubmitted,
    PlaceSignal,
    PreTradeGuard,
    Signal,
    VenueOpenOrder,
    derive_cloid,
    is_flatten,
    place_order_of,
)
from tickwright.observability import NamedEvent, named_event
from tickwright.observability.correlation import operation

from .checkpoint import Checkpointer
from .flatten_split import split_refusal
from .guard import NoopGuard

# The named event for each ``OrderEvent`` this manager publishes (ADR-0020). A new
# family that is missing here fails ``_announce`` with a KeyError.
_SAGA_EVENTS: dict[type[OrderEvent], NamedEvent] = {
    OrderPlaced: NamedEvent.ORDER_PLACED,
    OrderSubmitted: NamedEvent.ORDER_SUBMITTED,
    OrderLive: NamedEvent.ORDER_LIVE,
    OrderPartiallyFilled: NamedEvent.ORDER_PARTIALLY_FILLED,
    OrderFilled: NamedEvent.ORDER_FILLED,
    OrderDenied: NamedEvent.ORDER_DENIED,
    OrderRejected: NamedEvent.ORDER_REJECTED,
    OrderFailed: NamedEvent.ORDER_FAILED,
    OrderCancelled: NamedEvent.ORDER_CANCELLED,
}
# The terminals whose named event carries a ``reason`` (``FIELDS``, ADR-0020).
_TERMINAL_WITH_REASON = (OrderDenied, OrderRejected, OrderFailed)


class _SagaEnvelope(TypedDict):
    """The fields every ``OrderEvent`` carries. A field that only one family has,
    such as ``reason``, belongs to its builder.

    A ``TypedDict``, so mypy checks ``event_type(**envelope)`` against the family
    being built and reports a missing field there.
    """

    ts_event: int
    ts_init: int
    cloid: str
    strategy_id: str
    signal_id: str
    symbol: str
    venue_oid: str | None
    reconciliation: bool


def _saga_envelope(
    order: Order,
    *,
    now_ns: int,
    venue_oid: str | None = None,
    reconciliation: bool = False,
) -> _SagaEnvelope:
    """One saga transition's envelope, taken off ``order``'s identity.

    **A given ``venue_oid`` wins, otherwise the saga's own is kept.** A reconciler
    verdict carries no oid (``Reconciler._verdict``). Without the fallback, a
    ghosted order's terminal would silently lose the venue's id.

    Both stamps are ``now_ns``, because the transition happens here (ADR-0005).
    ``Order.record_fill`` builds the fill events, whose ``ts_event`` is the
    venue's.
    """
    return _SagaEnvelope(
        ts_event=now_ns,
        ts_init=now_ns,
        cloid=order.cloid,
        strategy_id=order.strategy_id,
        signal_id=order.signal_id,
        symbol=order.symbol,
        venue_oid=venue_oid if venue_oid is not None else order.venue_oid,
        reconciliation=reconciliation,
    )


def _is_place_answer(report: OrderStatusReport) -> bool:
    """Whether ``report`` is the venue's answer to our place request.

    Only a place answer says ``LIVE`` outside reconciliation. Every adapter
    keeps to that (``docs/extending.md``, ADR-0063).
    """
    return report.status is OrderState.LIVE and not report.reconciliation


# The states a fill or a venue cancel can reach before the place answer. In
# each, the venue took the order, so a late answer only adds its oid (#666).
# In FAILED, REJECTED and DENIED the engine holds that it never did.
_WORKED_AT_THE_VENUE: frozenset[OrderState] = frozenset(
    {OrderState.PARTIALLY_FILLED, OrderState.FILLED, OrderState.CANCELLED}
)


class ExecutionManager:
    """Owns cloid assignment, the saga FSM, and canonical ``OrderEvent`` publishing."""

    def __init__(
        self,
        *,
        bus: EventBus,
        exchange: OrderAnchor,
        checkpointer: Checkpointer,
        guard: PreTradeGuard | None = None,
        exit_run: bool = False,
        barrier_cleared: bool = True,
    ) -> None:
        self._bus = bus
        # Why orders are closed, or None when they are open. Open by default
        # because the runner is the one builder that runs a barrier.
        self._closed_reason: str | None = (
            None if barrier_cleared else "the startup barrier has not cleared"
        )
        # An exit run hosts no strategy, but a Kafka bus can still replay a
        # strategy signal a crashed life never handled. Placed, it could open
        # new exposure while the operator is getting out (issue #476).
        self._exit_run = exit_run
        # The order anchor and not the whole ``Exchange``, because this manager
        # never reads the account (ADR-0034).
        self._exchange = exchange
        # Every saga write goes through here, the operator's included. The
        # checkpointer owns the order inside each write, and its clock stamps
        # the events too, so both share one timeline (ADR-0043 §4).
        self._checkpointer = checkpointer
        self._clock = checkpointer.clock
        # A passthrough by default, so paper and tests need no policy (ADR-0017).
        self._guard = guard if guard is not None else NoopGuard()

    def barrier_has_cleared(self) -> None:
        """Let orders place. Before this, every order is denied (ADR-0024 step 5)."""
        self._closed_reason = None

    def stopped_during_boot(self) -> None:
        """Keep orders closed for good, because the run was told to stop (#604).

        The runner calls this instead of ``barrier_has_cleared``. A denied row
        then names the stop, so an operator can tell it from a boot backlog.
        """
        self._closed_reason = "the engine was told to stop during boot"

    async def on_signal(self, signal: Signal) -> None:
        # Every record logged while handling the signal carries its id (ADR-0020).
        with operation(signal_id=signal.signal_id):
            if isinstance(signal, PlaceSignal):
                await self._place(signal)
            elif isinstance(signal, CancelSignal):
                await self._cancel(signal)
            elif isinstance(signal, CancelAllSignal):
                await self._cancel_all(signal)
            else:
                # A signal type with no branch here would drop the strategy's
                # intent with no trace, so it faults instead (invariant 13).
                raise InvariantViolation(f"no handler for signal type {type(signal).__name__}")

    async def on_execution_report(self, report: ExecutionReport) -> None:
        # Every record logged while handling the report carries its cloid (ADR-0020).
        with operation(cloid=report.cloid):
            if isinstance(report, FillReport):
                await self._apply_fill(report)
            elif isinstance(report, OrderStatusReport):
                await self._apply_status(report)

    async def cancel_for_operator(
        self, resting: Sequence[VenueOpenOrder | ExternalOrderRef]
    ) -> None:
        """Cancel every order in ``resting`` in one call, for the operator's cancel all.

        The operator sends no signal, so this is a call and not a handler. Each
        order with a saga gets the operator mark first, durable before the send
        as on the strategy paths (ADR-0026). The mark consumes no seq (ADR-0052).
        """
        await self._exchange.cancel([self._operator_ref(order) for order in resting])

    def _operator_ref(
        self, order: VenueOpenOrder | ExternalOrderRef
    ) -> OrderRef | ExternalOrderRef:
        if isinstance(order, ExternalOrderRef):
            # The engine did not place it, so there is no saga to mark (ADR-0052).
            return order
        saga = self._checkpointer.cache.get_order(order.cloid)
        if saga is None:
            return OrderRef(cloid=order.cloid, symbol=order.symbol, venue_oid=order.venue_oid)
        # Without the mark, a crash after the send leaves reconcile to judge the
        # order a ghost and mark it REJECTED.
        saga.mark_operator_cancel(ts_ns=self._clock.timestamp_ns())
        self._checkpointer.checkpoint(saga)
        return OrderRef.of(saga)

    async def _place(self, signal: PlaceSignal) -> None:
        cloid = derive_cloid(signal.signal_id)
        if self._checkpointer.cache.get_order(cloid) is not None:
            # The saga already exists, possibly from before a crash. Never place
            # twice (ADR-0006).
            return

        decision: GuardDecision
        if self._closed_reason is not None:
            # Only a Kafka backlog from an earlier life can arrive this early.
            # Denied rather than held: a held signal is lost if the process
            # crashes after its offset commits (issue #563). A run told to stop
            # during boot never opens orders, so its backlog lands here too.
            decision = Denied(reason=self._closed_reason)
        elif signal.strategy_id == OPERATOR and not is_flatten(signal):
            # Every operator fill splits over the partitions, and the split is
            # right only for an order that closes the net. So an operator order
            # that is not reduce-only is denied here, whatever guard is wired
            # (ADR-0054).
            decision = Denied(reason="an operator order must be reduce-only")
        elif self._exit_run and signal.strategy_id != OPERATOR:
            # Denied rather than dropped, so the saga is terminal and a later
            # strategy run never replays it either.
            decision = Denied(reason="an exit run places no strategy order")
        else:
            # The reading is taken after the dedup, with no await before the
            # check, so the guard judges the book as it stands now (ADR-0051).
            reading = self._checkpointer.pre_trade_reading(
                signal.symbol, signal.side, strategy_id=signal.strategy_id
            )
            decision = self._guard.check(signal, reading)

        split_basis = None
        if is_flatten(signal) and not isinstance(decision, Denied):
            # The operator owns no partition, so its fills split over all of
            # them. The sizes ride the PENDING write below, so a fill booked
            # after a crash splits against the same basis (ADR-0054). An order
            # the split cannot book is denied now, while no saga exists that a
            # restart would have to book.
            split_basis = self._checkpointer.split_basis(signal.symbol)
            refusal = split_refusal(split_basis, signal.side, decision.quantity)
            if refusal is not None:
                decision = Denied(reason=refusal)

        if isinstance(decision, Denied):
            # A durable terminal that was never sent, so no OrderPlaced or
            # OrderSubmitted (ADR-0010). The same signal_id dedups against it.
            order = self._order_for(signal, quantity=signal.quantity)
            denied = self._denied_event(order, decision.reason)
            order.apply(denied)
            self._checkpointer.checkpoint(order)
            await self._announce(denied)
            return

        # The saga records the quantized quantity, which is what gets placed.
        order = self._order_for(signal, quantity=decision.quantity)
        order.split_basis = split_basis
        # The quantized price, for the same reason. Paper rebuilds a resting
        # order from it after a restart (#484).
        order.price = decision.price

        # The write-ahead: PENDING is durable before anything else happens
        # (ADR-0008 rule 1).
        self._checkpointer.checkpoint(order)
        await self._announce(self._event(OrderPlaced, order))

        # Marked before SUBMITTED is announced. The announce yields, and an
        # in-flight pass that runs then must already see the send as open.
        cache = self._checkpointer.cache
        cache.mark_sending(order.cloid)
        try:
            submitted = self._event(OrderSubmitted, order)
            order.apply(submitted)
            await self._announce(submitted)

            # Built from the saga, so the row holds exactly the terms the venue got.
            await self._exchange.place(place_order_of(order))
        finally:
            cache.mark_sent(order.cloid)
        # SUBMITTED is checkpointed only after the send returns. Until then the
        # durable record stays PENDING, so a crash in the send window recovers by
        # asking the venue (ADR-0008 rule 2).
        self._checkpointer.checkpoint(order)

    def _order_for(self, signal: PlaceSignal, *, quantity: Decimal) -> Order:
        """Build the saga record from a ``PlaceSignal`` at ``quantity``: the
        quantized size for a placed order, the raw one for a denial."""
        return Order(
            cloid=derive_cloid(signal.signal_id),
            strategy_id=signal.strategy_id,
            signal_id=signal.signal_id,
            symbol=signal.symbol,
            side=signal.side,
            quantity=quantity,
            order_type=signal.order_type,
            created_ts_ns=self._clock.timestamp_ns(),
            time_in_force=signal.time_in_force,
            post_only=signal.post_only,
            reduce_only=signal.reduce_only,
        )

    async def _cancel(self, signal: CancelSignal) -> None:
        # Derived here, so strategy code never handles a cloid (ADR-0006/0026).
        cloid = derive_cloid(signal.target_signal_id)
        order = self._checkpointer.cache.get_order(cloid)
        if order is None:
            return  # A cancel for an order the engine does not know: benign no-op (ADR-0026).
        if order.strategy_id != signal.strategy_id:
            # A signal_id is deterministic, so a strategy can build another
            # strategy's id by hand. One strategy must not touch another's
            # orders. The check runs before request_cancel, so a finished
            # order is reported too (#740).
            named_event(
                NamedEvent.STRATEGY_FOREIGN_CANCEL,
                strategy_id=signal.strategy_id,
                target_signal_id=signal.target_signal_id,
                owner_strategy_id=order.strategy_id,
                cloid=cloid,
            )
            return

        if not order.request_cancel(signal_id=signal.signal_id, ts_ns=self._clock.timestamp_ns()):
            # Already terminal, or already requested. Never send a second cancel.
            return

        # The mark is durable *before* the send, so reconcile can still settle a
        # cancel whose ack is lost in a crash (ADR-0026).
        self._checkpointer.checkpoint(order)
        await self._exchange.cancel([OrderRef.of(order)])

    async def _cancel_all(self, signal: CancelAllSignal) -> None:
        # The seq is durable before anything is marked. A cancel all may mark no
        # order, and a restart must still never hand its seq to a new order
        # (ADR-0055).
        self._checkpointer.raise_seq(signal.strategy_id, signal.seq)
        now = self._clock.timestamp_ns()
        # Each order decides by seq whether this cancel all reaches it (ADR-0055).
        marked = [
            order
            for order in self._checkpointer.cache.open_orders(
                strategy_id=signal.strategy_id, symbol=signal.symbol
            )
            if order.request_cancel_all(signal_id=signal.signal_id, ts_ns=now)
        ]
        # Every marker is durable before the one send, as on the single-cancel
        # path (ADR-0026), so reconcile can settle any cancel the send loses.
        for order in marked:
            self._checkpointer.checkpoint(order)
        if marked:
            await self._exchange.cancel([OrderRef.of(order) for order in marked])

    async def _apply_status(self, report: OrderStatusReport) -> None:
        order = self._checkpointer.cache.get_order(report.cloid)
        if order is None:
            return  # A status for an order we do not own. Reconciliation handles those.
        if _is_place_answer(report) and (
            order.is_terminal or order.state is OrderState.PARTIALLY_FILLED
        ):
            self._take_late_place_answer(order, report)
            return
        if order.is_terminal:
            # Such as a cancel ack that lost the race to a fill. ``Order.apply``
            # would raise on it, so it is dropped here (ADR-0026).
            return

        event = self._status_event(order, report)
        if event is None:
            return  # A status that maps to no saga transition: nothing to do.
        if not order.apply(event):
            return  # Redelivered status the saga already reflects: suppress republish.
        await self._commit(order, event)

    def _take_late_place_answer(self, order: Order, report: OrderStatusReport) -> None:
        """Take a place answer that found the saga already past ``LIVE``.

        A fill got there first, from reconcile or from a venue push (#666). The
        answer moves no state (ADR-0007). It only adds its oid, on a
        ``FILLED`` or ``CANCELLED`` saga too (ADR-0026). ``FAILED``,
        ``REJECTED`` and ``DENIED`` are the exception. There the engine holds
        that the venue never took the order, yet the venue did. So
        an order may rest that nothing tracks. That is logged, and the stray
        pass cancels the order (ADR-0063).
        """
        if order.state not in _WORKED_AT_THE_VENUE:
            named_event(
                NamedEvent.ORDER_PLACE_ANSWER_AFTER_TERMINAL,
                saga_state=order.state.value,
                venue_oid=report.venue_oid,
            )
            return
        if order.record_ack(venue_oid=report.venue_oid, ts_ns=self._clock.timestamp_ns()):
            self._checkpointer.checkpoint(order)

    async def _apply_fill(self, report: FillReport) -> None:
        order = self._checkpointer.cache.get_order(report.cloid)
        if order is None:
            return  # A report for an order we do not own. Reconciliation handles those.

        now = self._clock.timestamp_ns()
        # A fill happens at the venue, so ``ts_event`` and the fee are the venue's
        # and are never derived here (ADR-0005, ADR-0036).
        event = order.record_fill(
            trade_id=report.trade_id,
            quantity=report.quantity,
            price=report.price,
            ts_event=report.ts_event,
            ts_init=now,
            fee=report.fee,
            reconciliation=report.reconciliation,
        )
        if event is None:
            # Redelivered fill. Publishing it again would count it twice downstream.
            return
        # The ledger moves before the fill is published, so a strategy's handler
        # reads the position this fill produced (ADR-0035, ADR-0045 §1).
        #
        # Not ``_commit``: it would write the order row a second time, in a
        # transaction of its own (ADR-0043 §4).
        self._checkpointer.checkpoint_fill(order, event, side=order.side)
        await self._announce(event)

    async def _commit(self, order: Order, event: OrderEvent) -> None:
        """Durably record the advanced saga, then announce it. Never the reverse.

        A crash between the two must not leave an announced transition the store
        never recorded (ADR-0008). ``_place`` does not use this. Its ``SUBMITTED``
        is announced before the checkpoint that follows the send, the one place
        that order is inverted.
        """
        self._checkpointer.checkpoint(order)
        await self._announce(event)

    async def _announce(self, event: OrderEvent) -> None:
        """Log the transition's named event, then publish it (ADR-0020).

        Every ``OrderEvent`` this manager publishes goes through here, so none is
        silent. The ids come from the ambient context. Only a terminal's
        ``reason`` is added.
        """
        # Keyed on the attribute and not its truth: an empty reason is still a
        # reason, and dropping the key would change the record's shape (#338).
        fields = {"reason": event.reason} if isinstance(event, _TERMINAL_WITH_REASON) else {}
        named_event(_SAGA_EVENTS[type(event)], **fields)
        await self._bus.publish(event)

    def _event[E: (OrderPlaced, OrderSubmitted, OrderLive, OrderCancelled)](
        self,
        event_type: type[E],
        order: Order,
        *,
        venue_oid: str | None = None,
        reconciliation: bool = False,
    ) -> E:
        """Build an ``OrderEvent`` that carries no ``reason``.

        The type parameter lists only those families, so mypy rejects a terminal
        that needs a ``reason``.
        """
        return event_type(
            **_saga_envelope(
                order,
                now_ns=self._clock.timestamp_ns(),
                venue_oid=venue_oid,
                reconciliation=reconciliation,
            )
        )

    def _denied_event(self, order: Order, reason: str) -> OrderDenied:
        """Build the ``DENIED`` terminal (ADR-0010). The venue never sees it, so
        there is no oid and no ``reconciliation`` flag to pass.
        """
        return OrderDenied(
            **_saga_envelope(order, now_ns=self._clock.timestamp_ns()), reason=reason
        )

    def _status_event(self, order: Order, report: OrderStatusReport) -> OrderEvent | None:
        """Translate a raw ``OrderStatusReport`` into the canonical transition, or
        ``None`` for a status that maps to no saga move.

        ``SUBMITTED`` and ``FAILED`` come from the ``Reconciler``, not from a venue
        push. ``SUBMITTED`` moves a recovered ``PENDING`` whose send landed.
        ``FAILED`` means the order never landed (ADR-0010). One exception: an
        adapter reports ``FAILED`` for an order it never sent because it had no
        price (``OrderAnchor.place``, #509).
        """
        oid, flag = report.venue_oid, report.reconciliation
        match report.status:
            case OrderState.SUBMITTED:
                return self._event(OrderSubmitted, order, venue_oid=oid, reconciliation=flag)
            case OrderState.LIVE:
                return self._event(OrderLive, order, venue_oid=oid, reconciliation=flag)
            case OrderState.CANCELLED:
                return self._event(OrderCancelled, order, venue_oid=oid, reconciliation=flag)
            case OrderState.REJECTED:
                return self._reasoned_event(OrderRejected, order, report, "venue rejected")
            case OrderState.FAILED:
                return self._reasoned_event(OrderFailed, order, report, "proven never landed")
            case _:
                return None

    def _reasoned_event[E: (OrderRejected, OrderFailed)](
        self,
        event_type: type[E],
        order: Order,
        report: OrderStatusReport,
        default_reason: str,
    ) -> E:
        """Build a terminal that needs a ``reason``, from ``report``. With no
        reason on the report, ``default_reason`` stands in."""
        return event_type(
            **_saga_envelope(
                order,
                now_ns=self._clock.timestamp_ns(),
                venue_oid=report.venue_oid,
                reconciliation=report.reconciliation,
            ),
            reason=report.reason or default_reason,
        )
