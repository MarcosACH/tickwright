"""``Reconciler``: the correctness net against the venue (ADR-0009/0011).

*Startup*: one pass over every non-terminal saga, as a step of the
``StartupBarrier``, **before anything can be placed**. *Continuous*: a fast
in-flight cycle resolves ``SUBMITTED`` orders that never acked. A slower
open-order cycle resolves resting orders the venue no longer has. It then cancels
any stray order, one the venue still works under a terminal saga (ADR-0063).

A read goes by the saga's oid once it holds one, and by cloid before that
(ADR-0011 inv 2).

Each heal is a synthetic report with ``reconciliation`` set. It goes on the bus to
the ``ExecutionManager``, the one saga writer, which dedups it. So a pass can run
again and converge.

The freeze rules:

- **A failed read heals nothing** (ADR-0011 inv 1). An outage must never read as
  "all orders vanished". The pass emits ``reconcile.frozen``.
- **A failed send or a rate limit stops the pass.** Every read behind it would
  fail the same way (ADR-0049, ADR-0056).
- **An unreadable body skips only its own order.** If it stays unreadable for
  the whole time budget, the engine faults. It never invents a terminal state for
  an order it could not read.
- **One absent read never ends a resting order**, at boot no less than in flight.
  Only continuous absence across the grace window does (ADR-0011 inv 3).
"""

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import Enum
from functools import partial

from tickwright.domain import (
    WORKING_STATES,
    AccountAnchor,
    Clock,
    EventBus,
    ExternalOrderRef,
    Order,
    OrderAnchor,
    OrderRef,
    OrderState,
    OrderStatusReport,
    VenueOpenOrder,
    VenueOrderView,
    VenueReadFailure,
    VenueReadUnresolvable,
    duration_ns,
)
from tickwright.observability import NamedEvent, named_event
from tickwright.observability.correlation import operation

from .absence import ConsecutiveMisses, GraceWindow
from .cache import Cache
from .ghost_gate import GhostGate, GhostVerdict

# The sagas the in-flight cycle reads. The open-order cycle reads the domain's
# ``WORKING_STATES``, and startup reads every non-terminal saga.
_INFLIGHT_STATES = frozenset({OrderState.SUBMITTED})

# The one key in the open-order list's unreadable span. The span is keyed
# because it shares its type with the per-cloid one.
_LIST_KEY = "open_orders"


class _FreezeScope(Enum):
    """How much of a pass one failed read froze (ADR-0049). It is the ``scope``
    field on ``reconcile.frozen``.

    ``CYCLE``: nothing after the failed read was read. The send failed, the venue
    refused it for the IP limit, or the open-order list was unreadable.
    ``ORDER``: only this order's body was unreadable. The pass goes on.
    """

    CYCLE = "cycle"
    ORDER = "order"


class PassResult(Enum):
    """How one continuous reconcile pass ended.

    A rate limit is its own result, because a caller that waits it out makes
    progress. Flatten waits it out rather than count it as a failed read (ADR-0060).
    """

    PROVED = "proved"
    """Every order the pass looked at was read and resolved."""
    FAILED = "failed"
    """A venue read failed, so the pass could not prove every order."""
    RATE_LIMITED = "rate_limited"
    """The venue refused a read for the IP limit, so the pass stopped there."""


@dataclass(frozen=True, slots=True, kw_only=True)
class ReconcileConfig:
    """Timing knobs for the continuous loops (ADR-0011 defaults).

    Construction enforces two bounds (ADR-0011 inv 7):

    - The in-flight budget, ``inflight_interval_seconds`` ×
      ``inflight_max_attempts``, stays under ``ghost_grace_seconds``. So an order
      still being retried is never ghosted.
    - ``recent_order_protection_seconds`` stays under it too. It only delays the
      start of the grace window, so it must not outlast it.

    ``recent_order_protection_seconds``: the ghost check skips an order whose last
    saga event is newer than this. The venue may not show a just-acked order yet
    (ADR-0011 inv 3).

    ``unreadable_grace_seconds``: how long one order's body may stay unreadable
    before the engine faults. It is a time and not a read count, because its
    callers read at very different rates (ADR-0049 §4.1). It has no bound against
    the grace window, because a skipped order is never counted absent.

    ``account_interval_seconds``: the pace of the live-only account cycle
    (ADR-0034). It sits here because the runner paces every cadence off this one
    config.
    """

    inflight_interval_seconds: float = 5.0
    inflight_max_attempts: int = 3
    open_order_interval_seconds: float = 30.0
    account_interval_seconds: float = 60.0
    ghost_grace_seconds: float = 90.0
    recent_order_protection_seconds: float = 30.0
    unreadable_grace_seconds: float = 90.0

    def __post_init__(self) -> None:
        # A bad value stops the boot, not the reconciler's build or a cadence.
        for name in (
            "inflight_interval_seconds",
            "open_order_interval_seconds",
            "account_interval_seconds",
            "ghost_grace_seconds",
            "recent_order_protection_seconds",
            "unreadable_grace_seconds",
        ):
            duration_ns(getattr(self, name), name=name)
        if self.inflight_max_attempts <= 0:
            raise ValueError("inflight_max_attempts must be positive")
        budget = self.inflight_interval_seconds * self.inflight_max_attempts
        if budget >= self.ghost_grace_seconds:
            raise ValueError(
                f"in-flight retry budget ({budget}s) must stay under the "
                f"ghost grace window ({self.ghost_grace_seconds}s): an order "
                "still being retried must never be ghosted (ADR-0008/0011)"
            )
        if self.recent_order_protection_seconds >= self.ghost_grace_seconds:
            raise ValueError(
                f"the recent-order protection window "
                f"({self.recent_order_protection_seconds}s) must stay under the "
                f"ghost grace window ({self.ghost_grace_seconds}s): the protection "
                "pre-filter must not outlast the grace measurement it precedes "
                "(ADR-0011 inv 3)"
            )

    @property
    def longest_open_window_seconds(self) -> float:
        """The longest a pass that reads every order can still leave a saga open.

        A gone order waits out the protection, then the grace, before the ghost
        verdict. On Hyperliquid, a shrunk order's cut part waits one open-order
        interval (ADR-0057). The in-flight budget stays under the grace, so the
        grace covers it. Flatten waits at least this long for a verdict (#630).
        """
        return max(
            self.recent_order_protection_seconds + self.ghost_grace_seconds,
            self.open_order_interval_seconds,
        )


class Reconciler:
    """Compares local non-terminal sagas against venue truth and heals the gap.

    The open-order pass also cancels a stray order, one the venue still works
    under a terminal saga (ADR-0063)."""

    def __init__(
        self,
        *,
        bus: EventBus,
        clock: Clock,
        exchange: OrderAnchor,
        account: AccountAnchor,
        cache: Cache,
        config: ReconcileConfig,
    ) -> None:
        self._bus = bus
        self._clock = clock
        # The order anchor and not the whole ``Exchange`` (ADR-0034). It reads
        # orders back and cancels a stray one (ADR-0063).
        self._exchange = exchange
        # Read for one thing only: the list of every order resting in the
        # account. A terminal saga has no per-order read left, so the list is
        # the only way to see an order the venue still works for it (ADR-0063).
        self._account = account
        self._cache = cache
        # Required, not defaulted. The runner paces the cadences off the same
        # config, and a second default here could drift from it.
        self._config = config
        # All in memory. A restart resets them, and the startup pass checks every
        # saga against the venue again (ADR-0009). The first counts missed
        # in-flight reads (ADR-0011 inv 7).
        self._inflight_run = ConsecutiveMisses(limit=self._config.inflight_max_attempts)
        # How long one order's body has been unreadable (ADR-0049). Any readable
        # read restarts it. A failed send does neither, because it says nothing
        # about a body nobody received.
        config = self._config
        unreadable_span_ns = duration_ns(
            config.unreadable_grace_seconds, name="unreadable_grace_seconds"
        )
        self._unreadable_run = GraceWindow(span_ns=unreadable_span_ns)
        # The same span for the account's open-order list (ADR-0063). Its own
        # window, since the list is not an order.
        self._unreadable_list_run = GraceWindow(span_ns=unreadable_span_ns)
        # The same span for the stray check's confirm reads (ADR-0063). Its own
        # window, since a saga ends without a read. A run left open from the
        # saga's working life would fault its first unreadable confirm read.
        self._unreadable_stray_run = GraceWindow(span_ns=unreadable_span_ns)
        self._ghost_gate = GhostGate(
            grace_span_ns=duration_ns(config.ghost_grace_seconds, name="ghost_grace_seconds"),
            protection_span_ns=duration_ns(
                config.recent_order_protection_seconds, name="recent_order_protection_seconds"
            ),
        )
        # Every external order already logged in this process life. The
        # open-order pass sees the same one each cycle for as long as it rests,
        # and the operator needs to hear of it once (ADR-0063).
        self._externals_logged: set[str] = set()

    async def reconcile_startup(self) -> bool:
        """One pass over every non-terminal saga. ``True`` once all were read.

        ``False`` means a venue read failed, and nothing was guessed. The
        ``StartupBarrier`` retries it, then faults.
        """
        return await self._drive("startup", None, self._adopt) is PassResult.PROVED

    async def reconcile_inflight(self) -> PassResult:
        """The fast continuous cycle: resolve ``SUBMITTED`` orders that never
        acked (ADR-0011). Anything but ``PROVED`` means a venue read failed.
        """
        return await self._drive("inflight", _INFLIGHT_STATES, self._resolve_inflight)

    async def reconcile_open_orders(self) -> PassResult:
        """The slow continuous cycle: resting orders, ghosts and strays (ADR-0011).

        It resolves an answer with ``_adopt``, as the startup pass does, so both
        judge an absent order the same way (inv 3). The stray check runs only
        after a pass that read every order. Anything but ``PROVED`` means a venue
        read failed.
        """
        result = await self._drive("open_order", WORKING_STATES, self._adopt)
        if result is not PassResult.PROVED:
            return result
        with operation(cycle="open_order"):
            return await self._cancel_strays()

    async def _cancel_strays(self) -> PassResult:
        """Cancel every order the venue still works under a terminal saga
        (ADR-0063).

        The saga is never reopened. The strategy already got its terminal and
        may have replaced the order, so adopting it could double the exposure.
        The list alone is not proof, so each candidate is read again. A saga
        with no oid is read once per oid listed under its cloid (#652), any
        other saga by its own ref. The cancel goes by the oid that read returns.
        """
        listed = await self._account.fetch_open_orders()
        match listed:
            case VenueReadFailure.SEND_FAILED | VenueReadFailure.RATE_LIMITED_IP:
                # Without the list a stray and an empty account look the same.
                return self._stop_pass(listed)
            case VenueReadFailure.UNREADABLE_BODY:
                self._charge_unreadable_list()
                return PassResult.FAILED
        self._unreadable_list_run.record_present(_LIST_KEY)
        # Every listed order under each terminal saga's cloid. A cloid can name
        # more than one venue order (#354). ``_stray_reads`` picks the reads.
        sagas: dict[str, Order] = {}
        listed_under: dict[str, list[VenueOpenOrder]] = {}
        for entry in listed:
            if isinstance(entry, ExternalOrderRef):
                # No cloid at all, so placed by hand or by another client.
                self._log_external(entry)
                continue
            order = self._cache.get_order(entry.cloid)
            # A DENIED saga never sent its place, so a venue order under that
            # cloid did not come from us, just as one under an unknown cloid.
            if order is None or order.state is OrderState.DENIED:
                self._log_external(entry)
                continue
            if order.is_terminal:
                sagas[order.cloid] = order
                listed_under.setdefault(order.cloid, []).append(entry)
        reads = [
            (ref, partial(self._cancel_stray, order, judged))
            for order in sagas.values()
            for ref, judged in _stray_reads(order, listed_under[order.cloid])
        ]
        # A stray the list no longer names is over, and so is its unreadable
        # run. If it is listed again, its next unreadable read starts a new one.
        self._unreadable_stray_run.retain({_span_key(ref) for ref, _ in reads})
        return await self._read_each(reads, self._unreadable_stray_run)

    async def _cancel_stray(
        self, order: Order, listed: list[VenueOpenOrder], view: VenueOrderView
    ) -> None:
        """Cancel the saga's order if the confirm read says it still works.
        Every other order in ``listed`` is external."""
        if view.status is None:
            # The venue lists this cloid, yet the confirm read finds no record
            # the saga could own. An order we cancelled or filled would still
            # answer with its record. So none of these is the saga's, most often
            # an earlier life's (#354). A read by a listed oid that the age
            # check refused lands here too, and judges only its own entry (#652).
            for entry in listed:
                self._log_external(entry)
            return
        venue_oid = view.status.venue_oid
        for entry in listed:
            # A read by the saga's own oid names its order. Another oid under
            # the same cloid is an earlier life's order. A read by a listed oid
            # judges only that entry, so nothing is logged here. Paper gives no
            # oid to compare.
            if None not in (entry.venue_oid, venue_oid) and entry.venue_oid != venue_oid:
                self._log_external(entry)
        if view.status.status not in WORKING_STATES:
            return
        await self._exchange.cancel([replace(OrderRef.of(order), venue_oid=venue_oid)])
        # Its fills after the saga went terminal are never booked. Booking one
        # would move a terminal saga, which faults the engine. Ledger
        # reconciliation books the position as unattributed, and this line
        # names the fills behind it. A fill booked before the terminal is in
        # the books already, so it is left out. Totals and ids, not a list: a
        # log field stays a scalar so it greps the same in every output.
        unbooked = [fill for fill in view.fills if not order.has_booked(fill.trade_id)]
        named_event(
            NamedEvent.RECONCILE_STRAY_CANCELLED,
            saga_state=order.state.value,
            venue_oid=venue_oid,
            unbooked_trade_ids=",".join(fill.trade_id for fill in unbooked),
            unbooked_quantity=str(sum((f.quantity for f in unbooked), Decimal(0))),
            unbooked_fee=str(sum((f.fee for f in unbooked), Decimal(0))),
        )

    def _log_external(self, entry: VenueOpenOrder | ExternalOrderRef) -> None:
        """Log an order no saga of ours sent, once per process life. The engine
        never acts on it. Only an operator ``cancel-all`` or ``flatten`` may
        (ADR-0052)."""
        ids = {"cloid": entry.cloid} if isinstance(entry, VenueOpenOrder) else {}
        # Paper assigns no oid, so the cloid stands in for it there.
        key = entry.venue_oid or ids["cloid"]
        if key in self._externals_logged:
            return
        self._externals_logged.add(key)
        with operation(**ids):
            named_event(NamedEvent.RECONCILE_EXTERNAL_ORDER, venue_oid=entry.venue_oid)

    async def _drive(
        self,
        cycle: str,
        states: frozenset[OrderState] | None,
        handle: Callable[[Order, VenueOrderView], Awaitable[None]],
    ) -> PassResult:
        """Read each non-terminal saga in ``states`` from the venue, and let
        ``handle`` resolve the gap. ``None`` means every state.
        """
        # Every record of the pass carries its cycle, and the cloid nests inside
        # it (ADR-0020).
        with operation(cycle=cycle):
            # A generator, so each saga's state is checked when its turn comes.
            reads = (
                (OrderRef.of(order), partial(handle, order))
                for order in self._cache.open_orders()
                if states is None or order.state in states
            )
            return await self._read_each(reads, self._unreadable_run)

    async def _read_each(
        self,
        reads: Iterable[tuple[OrderRef, Callable[[VenueOrderView], Awaitable[None]]]],
        unreadable: GraceWindow,
    ) -> PassResult:
        """Read each ref in ``reads`` and let the resolver beside it act on the
        answer. Every per-order read of a pass goes through here, so a failed one
        is handled in one place (ADR-0011 inv 1).

        A failed send or a rate limit stops the pass, because every read behind it
        would fail too (ADR-0049, ADR-0056). An unreadable body skips only its own
        order and is charged to ``unreadable``. Stopping there would let one bad
        body block every other order forever.

        ``PROVED`` only when **every** order was read. ``RATE_LIMITED`` when the
        venue refused a read for the IP limit, ``FAILED`` for any other failure.
        So a pass that missed one order never clears the ``StartupBarrier``
        (inv 5).
        """
        proved_all = True
        for ref, resolve in reads:
            with operation(cloid=ref.cloid):
                view = await self._exchange.fetch_order(ref)
                match view:
                    case VenueReadFailure.SEND_FAILED | VenueReadFailure.RATE_LIMITED_IP:
                        return self._stop_pass(view)
                    case VenueReadFailure.UNREADABLE_BODY:
                        self._charge_unreadable(ref, unreadable)
                        proved_all = False
                    case _:
                        unreadable.record_present(_span_key(ref))
                        await resolve(view)
        return PassResult.PROVED if proved_all else PassResult.FAILED

    async def _resolve_inflight(self, order: Order, view: VenueOrderView) -> None:
        """Resolve one ``SUBMITTED`` order against its venue reading.

        No record is not proof yet, because the send may still be on the wire.
        Only the miss that spends the budget resolves ``FAILED``, and the engine
        never sends again on its own. A miss counts only once the place call has
        returned (#640).

        A record is adopted even while the place call is open. Its fills can
        then reach the saga before the call's own answer. That answer moves no
        state and only adds its oid (``Order.record_ack``, #666)."""
        if view.has_record:
            self._inflight_run.record_present(order.cloid)
            await self._adopt(order, view)
            return
        if self._cache.is_sending(order.cloid):
            # The venue can still accept a send that has not returned, so this
            # miss does not count. The budget starts when the send ends (#640).
            return
        if self._inflight_run.record_absent(order.cloid):
            await self._bus.publish(self._failed_verdict(order))
            named_event(NamedEvent.INFLIGHT_RECONCILED, resolution=OrderState.FAILED.value)

    async def _judge_ghost(self, order: Order) -> None:
        """Put one absent reading of ``order`` to the gate, and act on its verdict
        (ADR-0011 inv 3).

        This is the only place that may conclude an order is gone. Startup asks it
        too, so boot starts the grace clock and never concludes faster than the
        running engine.
        """
        verdict = self._ghost_gate.evaluate(
            order.cloid,
            now_ns=self._clock.timestamp_ns(),
            last_event_ns=self._cache.last_event_ts(order.cloid),
        )
        if verdict is GhostVerdict.PROTECTED:
            named_event(NamedEvent.RECONCILE_RECENCY_SKIPPED)
        elif verdict is GhostVerdict.GHOST:
            await self._resolve_ghost(order)

    async def _resolve_ghost(self, order: Order) -> None:
        """End an order that stayed absent past the grace window (ADR-0010/0026).

        With our durable cancel mark, the cancel landed and its ack was lost, so
        ``CANCELLED``. Otherwise the order is gone, so ``REJECTED`` from ``LIVE``.
        """
        if order.cancel_requested:
            status, reason = OrderState.CANCELLED, "ghost: vanished after a requested cancel"
        elif order.state is OrderState.PARTIALLY_FILLED:
            # A rejection would deny fills that happened. CANCELLED ends the
            # rest and keeps the filled quantity.
            status, reason = OrderState.CANCELLED, "ghost: vanished with fills preserved"
        else:
            status, reason = OrderState.REJECTED, "ghost: vanished from the venue"
        await self._bus.publish(self._verdict(order, status, reason))
        named_event(NamedEvent.GHOST_RECONCILED, resolution=status.value)

    def _charge_unreadable(self, ref: OrderRef, unreadable: GraceWindow) -> None:
        """Charge one unreadable read to ``ref``'s span in ``unreadable``, and
        skip the order. Past the span, fault (ADR-0049).

        The first unreadable read only starts the clock, so one bad body can never
        fault. Past the span, waiting has not helped. Nothing here read the
        order's state, so any terminal would be invented.
        """
        if not unreadable.record_absent(_span_key(ref), now_ns=self._clock.timestamp_ns()):
            self._freeze(_FreezeScope.ORDER)
            return
        oid = "" if ref.listed_oid is None else f" oid {ref.listed_oid}"
        raise VenueReadUnresolvable(
            f"venue body for cloid {ref.cloid}{oid} continuously unreadable across "
            f"{self._config.unreadable_grace_seconds}s: the condition is durable "
            "and no later pass can resolve it — see the exchange.request_failed "
            "reads for this cloid, each quoting the body"
        )

    def _stop_pass(self, failure: VenueReadFailure) -> PassResult:
        """Freeze the rest of the pass after a failed send or a rate limit
        (ADR-0049). Every other read would fail the same way. After a rate limit
        it would also spend more of the limit (ADR-0056).
        """
        self._freeze(_FreezeScope.CYCLE)
        if failure is VenueReadFailure.RATE_LIMITED_IP:
            return PassResult.RATE_LIMITED
        return PassResult.FAILED

    def _charge_unreadable_list(self) -> None:
        """Hold one unreadable open-order list against the account's span, as
        ``_charge_unreadable`` does for one order (ADR-0049).

        It freezes the whole cycle, since no entry in the list was read. Past
        the span it faults. A pass that never reads the list never sees a
        stray order again, and only an operator can fix a durable condition.
        """
        if not self._unreadable_list_run.record_absent(
            _LIST_KEY, now_ns=self._clock.timestamp_ns()
        ):
            self._freeze(_FreezeScope.CYCLE)
            return
        raise VenueReadUnresolvable(
            f"venue open order list continuously unreadable across "
            f"{self._config.unreadable_grace_seconds}s: the condition is durable "
            "and no later pass can resolve it. See the exchange.request_failed "
            "reads for frontendOpenOrders, each quoting the body"
        )

    def _freeze(self, scope: "_FreezeScope") -> None:
        """Log that a failed venue read healed nothing (ADR-0011 inv 1).

        The cycle comes from the ambient context, and so does the cloid when the
        read was for one order (ADR-0020). ``scope`` tells an operator whether the
        pass stopped or only skipped one order (ADR-0049)."""
        named_event(NamedEvent.RECONCILE_FROZEN, scope=scope.value)

    async def _adopt(self, order: Order, view: VenueOrderView) -> None:
        """Align one saga with the venue's view of its order.

        Every phase resolves a venue answer here, so boot and the running engine
        judge an absent order the same way (ADR-0011 inv 3).

        - **A record** resets the grace clock and is replayed as synthetic facts.
        - **No record and no fills**: an order the venue never acked as working
          never landed, so it is ``FAILED``. One it did ack may be gone, and the
          ghost gate decides.
        - **Fills with no record**: they heal first. An order still working after
          them goes to the gate.
        """
        if view.status is not None:
            # Reset here, because the startup pass can arm the clock too. The
            # barrier re-drives that pass, and an order that came back in between
            # was not continuously absent.
            #
            # Keyed on the status, not on ``has_record``. A view with only fills
            # is what the venue answers once the record is gone, so it is an
            # absence.
            self._ghost_gate.record_present(order.cloid)
        elif not view.fills and order.state not in WORKING_STATES:
            # Proof the order never landed: FAILED, never a blind resend
            # (ADR-0008 rule 2, ADR-0010). Placing again is the strategy's call.
            await self._bus.publish(self._failed_verdict(order))
            return

        if order.state is OrderState.PENDING:
            # The venue knows the order, so the send left. Its facts are only
            # legal transitions from SUBMITTED, so go there first.
            await self._bus.publish(self._submitted_bridge(order))

        # Fills go first. A terminal status, such as CANCELLED after a partial
        # fill, is only legal once the fills before it are applied.
        await self._heal_fills(view)
        if view.status is None:
            # The order is absent. A saga still working goes to the gate, which
            # may not conclude on one read. A saga the fills finished releases
            # the clock, so no armed run is left behind for it.
            if order.state in WORKING_STATES:
                await self._judge_ghost(order)
            else:
                self._ghost_gate.record_present(order.cloid)
            return
        if not (view.status.status is OrderState.LIVE and view.fills):
            # A LIVE record beside fills is stale. The venue reported it working
            # before it executed, and the fills are the truth.
            await self._bus.publish(replace(view.status, reconciliation=True))

    async def _heal_fills(self, view: VenueOrderView) -> None:
        """Replay the view's fills with ``reconciliation`` set. The venue's own
        push of the same fill has the same ``event_id``, so the
        ``ExecutionManager`` drops the later one."""
        for fill in view.fills:
            await self._bus.publish(replace(fill, reconciliation=True))

    def _failed_verdict(self, order: Order) -> OrderStatusReport:
        return self._verdict(order, OrderState.FAILED, "venue has no record of this cloid")

    def _submitted_bridge(self, order: Order) -> OrderStatusReport:
        return self._verdict(order, OrderState.SUBMITTED, "venue record proves the send landed")

    def _verdict(self, order: Order, status: OrderState, reason: str) -> OrderStatusReport:
        """A reconciler verdict as the synthetic status report the
        ``ExecutionManager`` applies. It always has ``reconciliation`` set."""
        now = self._clock.timestamp_ns()
        return OrderStatusReport(
            ts_event=now,
            ts_init=now,
            cloid=order.cloid,
            symbol=order.symbol,
            status=status,
            reason=f"reconciliation: {reason}",
            reconciliation=True,
        )


def _stray_reads(
    order: Order, listed: list[VenueOpenOrder]
) -> list[tuple[OrderRef, list[VenueOpenOrder]]]:
    """The confirm reads for a terminal saga the open-order list names, each
    with the listed orders its answer judges (ADR-0063).

    A saga with an oid is read by it, since the oid names exactly one order.
    That one read judges every order listed under the cloid. A saga with no
    oid is read once per listed oid, and each read judges only its own order.
    The venue does not document which order a read by cloid answers with (#652).
    The read by a listed oid still refuses an order placed before the saga.
    Paper lists no oid, so it keeps the one read by the saga's own ref.
    """
    own = OrderRef.of(order)
    if order.venue_oid is not None or any(entry.venue_oid is None for entry in listed):
        return [(own, listed)]
    return [(replace(own, listed_oid=entry.venue_oid), [entry]) for entry in listed]


def _span_key(ref: OrderRef) -> str:
    """The unreadable span a read is charged to. A read by a listed oid gets
    its own, so a good read of one order never restarts another's (#652)."""
    return ref.listed_oid or ref.cloid
