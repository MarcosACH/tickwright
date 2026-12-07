"""``ExecutionManager`` — the single engine-internal saga orchestrator (ADR-0015).

Deliberately *not* a Protocol: there is one of it, and it owns the crash-safe saga
once so Paper and Hyperliquid are served identically. It subscribes to ``Signal``s
and raw ``ExecutionReport``s, assigns the ``cloid`` from the ``signal_id``, drives
``Order.apply``, and publishes the canonical ``OrderEvent``s strategies consume.

Every transition checkpoints durably (ADR-0008): the ``PENDING`` write-ahead
intent is persisted **before** any ``Exchange.place`` call — so a crash mid-send
leaves a durable record recovery can reconcile by cloid — and ``SUBMITTED`` is
checkpointed after the send returns, arming the in-flight grace clock. A timeout
never transitions a saga: nothing here subscribes to time; only venue facts and
reconciliation verdicts move an order — and a status arriving after the saga
already resolved terminally is absorbed as an idempotent no-op (ADR-0026).

A **fill** additionally moves the ledger before it is published: the manager is
the read-models' single writer, so a fill lands exactly once and a strategy
reading its position from the ``OrderFilled`` handler reads the state that fill
produced (ADR-0035). No other transition touches the ledger.

Both writes go through the ``Checkpointer``, which owns the ordering each obeys
and the one ``Store`` both read-models project — the manager decides *which*
write a transition takes and *when*, never how it is sequenced. That is why the
fill path does not route through ``_commit``: the narrow checkpoint would write
the order row a second time, in a transaction of its own (ADR-0043 §4).

A ``CancelSignal`` re-derives the target ``cloid`` from ``target_signal_id``,
durably checkpoints the ``cancel_requested`` marker **before** calling
``Exchange.cancel``, and leaves the saga ``LIVE`` — the marker is metadata, not a
state, so the order can still fill (ADR-0026). A cancel for another strategy's
order changes nothing and logs ``strategy.foreign_cancel`` (#740).

The operator's cancel all sends no signal, so it calls ``cancel_for_operator``.
That path marks each saga durably before the send too (ADR-0052).

The ``PreTradeGuard`` runs **before** the write-ahead (ADR-0017): a ``Denied``
verdict mints the ``DENIED`` terminal and never touches the exchange, while an
``Approved`` verdict carries the quantized ``quantity``/``price`` the order is
actually placed at. It defaults to a passthrough ``NoopGuard`` so the paper/test
path needs no policy wired in.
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

# The saga transition → named event map (ADR-0020): every canonical ``OrderEvent``
# this manager publishes has exactly one cataloged name, so "a state-affecting
# path with no named event is a defect" is enforced by construction — a new
# ``OrderEvent`` family that is not mapped here fails ``_announce`` with a KeyError.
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
    """Every field an ``OrderEvent`` carries that is not its own family's.

    ``Event``'s two stamps plus ``OrderEvent``'s six identity fields — the
    membership is exactly those two declarations, so a field a *family* adds
    (``reason``) belongs to the builder that requires it and never here.

    A ``TypedDict`` rather than a value type, because the thing being named is a
    set of constructor arguments: splatted into ``event_type(**envelope)`` it
    stays checked against the family being built, so a member missing here is
    reported at the construction site as the missing argument it is, and one
    added to ``OrderEvent`` cannot be quietly defaulted past.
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

    The one home for it, which the three builders below used to claim in a
    docstring while spelling the seven fields out apiece. What that cost was not
    the repetition but the **rule** inside it: *a fresher ``venue_oid`` wins,
    otherwise the saga's own is kept* was written twice and stated in prose a
    third time, and it is the clause that decides whether a terminal reaches an
    operator carrying the venue's own id.

    That clause is load-bearing on the reconciler's paths, where it is the only
    thing supplying one: ``Reconciler._verdict`` mints its synthetic
    ``OrderStatusReport`` with no ``venue_oid`` at all, so a ghost-resolved
    ``LIVE`` order keeps the id its ack recorded (``Order.apply``) or loses it
    for good — and losing it is silent, since the event publishes either way.

    ``now_ns`` is handed in rather than read from a clock: both stamps are the
    same instant by ADR-0005 — a saga transition is a fact that occurs here —
    and a function that took a ``Clock`` to read one number twice would be a
    collaborator where an argument was meant. The fill family is assembled by
    ``Order.record_fill`` instead, which is why ``ts_event`` never differs from
    ``ts_init`` on anything built from this.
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
        # The **cloid** anchor and not the whole ``Exchange``: this manager
        # sends and never reads the account, so the seam it declares is the
        # grain it drives (ADR-0034's two anchors, ``domain/protocols.py``).
        self._exchange = exchange
        # Both read-models, the store behind them and the clock that stamps
        # them, as one collaborator rather than four a caller had to keep
        # agreeing: a fill's write spans the order row *and* the ledger rows in
        # one transaction, and that is only one transaction if the store is one
        # (ADR-0043 §4) — while a saga stamped off a second clock would announce
        # events on a timeline its own durable history does not share.
        #
        # The manager stays the read-models' single writer — it is the only
        # caller of the verbs below, so a fill is applied exactly once rather
        # than also heard on the bus (ADR-0035) — but it no longer holds the
        # ordering rules those writes obey, nor a time source of its own.
        # The ledger verbs for funding, heals and flatten leftovers have other
        # callers. Every saga write comes through here, the operator's included.
        self._checkpointer = checkpointer
        self._clock = checkpointer.clock
        # The pre-trade boundary run before any send (ADR-0017). Defaults to the
        # passthrough guard so the paper/test path needs no policy wired in.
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
        # Signal handling binds the ``signal_id`` for the span of the work
        # (ADR-0020): every record emitted while placing or cancelling rides it,
        # with no call site repeating it as a field.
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
        # Venue-fact (and reconciler-synthetic) handling is saga handling: it
        # binds the ``cloid`` so every canonical transition it drives is
        # traceable to the exact order (ADR-0020).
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
            # Re-seen signal_id: the saga already exists — possibly from a life
            # before a crash — never place twice (ADR-0006).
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
            # The pre-trade boundary runs before write-ahead (ADR-0017): a denial is
            # never sent, so there is no in-flight intent to protect. The reading is
            # taken here, after the dedup and with no await before the check, so the
            # guard judges the book as it stands at this call (ADR-0051).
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
            # DENIED (ADR-0010): a durable terminal that was never sent. No
            # OrderPlaced/Submitted — the order goes straight from intent to
            # refused, and a re-emitted signal_id dedups against this record.
            order = self._order_for(signal, quantity=signal.quantity)
            denied = self._denied_event(order, decision.reason)
            order.apply(denied)
            self._checkpointer.checkpoint(order)
            await self._announce(denied)
            return

        # The quantized quantity is what actually gets placed and filled, so the
        # saga records it, not the strategy's raw intent.
        order = self._order_for(signal, quantity=decision.quantity)
        order.split_basis = split_basis
        # The quantized price, for the same reason. Paper rebuilds a resting
        # order from it after a restart (#484).
        order.price = decision.price

        # PENDING is the write-ahead intent: durable before anything else
        # happens (ADR-0008 rule 1), then announced.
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
        # SUBMITTED is checkpointed only after the send returns: until then the
        # durable record stays PENDING, so a crash anywhere in the send window
        # recovers through reconcile-by-cloid (ADR-0008 rule 2). Its timestamp
        # arms the in-flight grace clock.
        self._checkpointer.checkpoint(order)

    def _order_for(self, signal: PlaceSignal, *, quantity: Decimal) -> Order:
        """Build the saga record from a ``PlaceSignal`` at a given ``quantity`` —
        the quantized size for a placed order, the raw intent for a denial."""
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
        # Re-derive the target cloid from the signal_id the strategy emitted, so
        # the cloid derivation never leaks into strategy code (ADR-0006/0026).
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
            # Already terminal, or already requested: an idempotent no-op. A
            # re-emitted CancelSignal must not send a second cancel.
            return

        # The cancel_requested marker is durable *before* the send: a crash in the
        # send window still lets reconciliation resolve an ack-lost cancel. The
        # saga stays in its current state — the marker is metadata, not a state,
        # so the order can still fill (ADR-0026).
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
            return  # A status for an order we do not own — reconciliation's concern.
        if _is_place_answer(report) and (
            order.is_terminal or order.state is OrderState.PARTIALLY_FILLED
        ):
            self._take_late_place_answer(order, report)
            return
        if order.is_terminal:
            # A late or synthetic status after the saga already resolved — e.g.
            # the cancel-ack that lost the race to a fill, or a reconciler
            # verdict crossing a venue push. Terminal is terminal: absorb it
            # as an idempotent no-op, never route it into ``Order.apply`` to
            # raise on an illegal transition (ADR-0026).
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
            return  # A report for an order we do not own — reconciliation's concern.

        now = self._clock.timestamp_ns()
        # Order owns the fill accounting: it accumulates cum_qty, picks
        # OrderFilled vs OrderPartiallyFilled, and dedups the trade_id.
        #
        # A fill is the one saga family whose fact originates at the venue, not
        # here: ts_event carries the report's venue fill instant (when the fill
        # occurred), while ts_init is the engine's construction time (when we
        # minted the canonical event). Contrast the order-event families, which
        # correctly stamp both with `now` because the engine *is* where those
        # facts occur (ADR-0005; Event contract in domain/events.py).
        event = order.record_fill(
            trade_id=report.trade_id,
            quantity=report.quantity,
            price=report.price,
            ts_event=report.ts_event,
            ts_init=now,
            # The fee travels the same way ``ts_event`` above does: the venue is
            # its authority, so this path propagates and never derives it — paper
            # computed it at its fill boundary, live read it off the payload
            # (ADR-0036).
            fee=report.fee,
            reconciliation=report.reconciliation,
        )
        if event is None:
            # Redelivered fill: the saga already reflects it. Suppress the
            # duplicate publish so downstream consumers never double-count.
            return
        # The ledger moves on the fill-apply path, strictly before the fill is
        # published — so a strategy reading its position from the OrderFilled
        # handler reads the state *this* fill produced, never a stale one
        # (ADR-0035, ADR-0045 §1). The side rides the saga because the event
        # carries the trade and the order carries the direction.
        #
        # ``_commit`` is deliberately not reused: its narrow checkpoint would
        # write the order row a second time, in a transaction of its own, which
        # is exactly the split the fill path exists to close (ADR-0043 §4).
        self._checkpointer.checkpoint_fill(order, event, side=order.side)
        await self._announce(event)

    async def _commit(self, order: Order, event: OrderEvent) -> None:
        """Durably record the advanced saga, then announce it — never the reverse.

        The crash-safe tail every venue-fact handler shares: checkpoint strictly
        before publish (ADR-0008), so a crash between the two can never leave an
        announced transition the durable store never recorded. Callers apply and
        dedup first, so a deduped redelivery never reaches here — this only ever
        commits a transition that advanced the saga. ``_place`` is deliberately
        not routed through it: its ``SUBMITTED`` publish precedes the post-send
        checkpoint (ADR-0008 rule 2), the one place that ordering is inverted.
        """
        self._checkpointer.checkpoint(order)
        await self._announce(event)

    async def _announce(self, event: OrderEvent) -> None:
        """Emit the saga transition's named event, then publish it (ADR-0020).

        The single retrofit point for saga observability: every canonical
        ``OrderEvent`` this manager publishes is first announced under its
        cataloged name, so no state-affecting transition is silent. Correlation
        ids ride the ambient context — the ``signal_id`` while a signal is
        handled, the ``cloid`` while a venue fact is — never repeated here; only
        a terminal's ``reason``, which no correlation scope carries, is attached.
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
        """Build a reason-less canonical ``OrderEvent`` on ``_saga_envelope``.

        What this adds to the envelope is the **constraint set**: exactly the
        reason-less families, so mypy rejects routing a terminal-with-reason
        through here without the ``reason`` it requires. That is the whole of
        what distinguishes this builder from ``_reasoned_event`` below — the
        fields the two share are the envelope's, stated once.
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
        """Build the ``DENIED`` terminal from ``order``'s identity (ADR-0010).

        The guard's pre-trade refusal, minted here rather than by a venue fact —
        ``DENIED`` is the one terminal the venue never sees. So it offers the
        envelope neither of the two the other builders vary: there is no fresher
        ``venue_oid`` because nothing was sent, and no ``reconciliation``
        provenance because no reconciler mints this. Both take the envelope's
        defaults, which is the same answer the explicit ``order.venue_oid`` and
        the omitted flag gave before, arrived at by the rule rather than beside
        it.
        """
        return OrderDenied(
            **_saga_envelope(order, now_ns=self._clock.timestamp_ns()), reason=reason
        )

    def _status_event(self, order: Order, report: OrderStatusReport) -> OrderEvent | None:
        """Translate a raw ``OrderStatusReport`` into the canonical transition, or
        ``None`` for a status that maps to no saga move. A fresher ``venue_oid`` on
        the report wins; otherwise the order's own is kept. The report's
        ``reconciliation`` provenance carries through (ADR-0011 inv 6).

        ``SUBMITTED`` and ``FAILED`` are minted only by the ``Reconciler``:
        the bridge for a recovered ``PENDING`` whose send provably landed, and
        the proven-never-landed verdict (ADR-0010) — verdicts, not venue pushes.
        One exception: an adapter reports ``FAILED`` for an order it never sent
        because it had no price (``OrderAnchor.place``, #509).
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
        """Build a terminal-with-reason event on ``_saga_envelope`` — the
        required-``reason`` twin of ``_event``, with the report as the fresher
        side of both fields the envelope varies.

        This is the builder the fallback actually protects: a reconciler verdict
        carries no ``venue_oid`` (``Reconciler._verdict``), so a ghost-resolved
        or proven-never-landed terminal reaches an operator with the venue's own
        id only because the envelope keeps the saga's.
        """
        return event_type(
            **_saga_envelope(
                order,
                now_ns=self._clock.timestamp_ns(),
                venue_oid=report.venue_oid,
                reconciliation=report.reconciliation,
            ),
            reason=report.reason or default_reason,
        )
