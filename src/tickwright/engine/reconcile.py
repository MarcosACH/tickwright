"""``Reconciler`` — the correctness net against the venue (ADR-0009/0011).

Two phases, one healing discipline. *Startup* (recovery step 3): after the
``Cache`` is rebuilt from the ``Store``, every non-terminal saga is reconciled
against venue truth by cloid **before anything can be placed** — as one step of
the ``StartupBarrier``, which owns the retry-then-fault policy and the ordering
against the account materialisation that precedes it (``barrier.py``).
*Continuous*: two cycles thereafter — a fast in-flight check resolving
``SUBMITTED`` orders that never acked, and a slower open-order/ghost reconcile
in which only continuous absence across the grace window (with a fill-history
cross-check on every read) resolves a resting order terminally. The open-order
cycle then lists the account's open orders and cancels any the venue still
works under a terminal saga, a stray order (ADR-0063).

**The grace window is not a runtime-only rule** (ADR-0011 inv 3, as amended):
startup puts an absent resting order to the same ``GhostGate``, so boot *arms*
the window rather than concluding on it. Boot has the least standing to call an
order gone — a restart moments after a placement ack reads a venue whose record
has not propagated — and it has the least to work with, since ``Cache.rebuild``
clears event recency and leaves grace as its only guard. The pass still reports
success: the read succeeded, only the verdict is deferred, and freezing instead
would spend the whole window and then fault startup over one absent order. Each
heal is a
``reconciliation``-flagged synthetic replica of a raw venue fact, published on
the bus and routed through the ``ExecutionManager`` — the one saga writer — so
dedup by ``event_id`` and ``trade_id`` makes every pass idempotent: re-running
converges.

A failed venue read (``fetch_order`` → a ``VenueReadFailure``) freezes: it
reports failure, emits ``reconcile.frozen``, and heals nothing it could not
prove — an outage must never read as "all orders vanished" (ADR-0011 inv 1).
**How much freezes turns on which failure it is** (ADR-0049): a failed *send*
stops the whole pass, since the venue may be unreachable and every order behind
this one would pay a request timeout to learn the same; an unreadable *body*
comes from a venue that is up and answering, so it skips only its own order —
against a per-cloid budget that faults the engine once several consecutive
reads prove the condition durable, rather than inventing a terminal state for
an order whose body was never read.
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

# The per-cadence state filters gating which sagas each continuous cycle reads.
# Startup filters nothing — it reconciles every non-terminal saga. The open-order
# cycle reads the domain's ``WORKING_STATES``.
_INFLIGHT_STATES = frozenset({OrderState.SUBMITTED})

# The one key in the open-order list's unreadable span. The span is keyed
# because it shares its type with the per-cloid one.
_LIST_KEY = "open_orders"


class _FreezeScope(Enum):
    """How much of a pass one failed read froze (ADR-0049) — the ``scope`` field
    on ``reconcile.frozen``.

    ``CYCLE`` is the whole remaining worklist: the venue did not answer, so
    nothing behind this order was read. ``ORDER`` is this order alone: the venue
    answered, unreadably, and every order behind it reconciled normally.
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

    Construction enforces the timing invariant (ADR-0008/0011 rule 7): the
    in-flight retry budget — ``inflight_interval_seconds`` ×
    ``inflight_max_attempts`` — stays strictly under ``ghost_grace_seconds``,
    so no runtime path ever holds a config under which an order still being
    retried could be ghosted as missing.

    ``unreadable_grace_seconds`` is the per-cloid budget of ADR-0049: how long
    one order's body may be *continuously* unreadable before the condition is
    taken as durable and escalated. It is a **span and not a read count**
    because the question it answers — has waiting been tried? — is answered in
    time, while the number of reads inside any given wait is set by whoever is
    driving. The three drivers disagree wildly: the in-flight cadence polls
    every 5s, the open-order cadence every 30s, and the ``StartupBarrier``
    re-drives on capped exponential backoff. Counted in reads, the same three
    answers bought 10 seconds of waiting on the in-flight cadence, 60 on the
    open-order one, and about 3 at boot — where they quietly overruled the
    operator's configured startup window (ADR-0049 §4.1 tabulates it).

    It is deliberately outside the timing invariant below — a skipped order is
    never counted absent, so this span cannot race the ghost grace window the
    way the in-flight retry budget could.

    ``recent_order_protection_seconds`` is the second clause of ADR-0011 inv 3:
    the ghost cycle skips a resting order whose last saga event is fresher than
    this, so a just-acked order the venue's open-orders snapshot has not yet
    propagated is never raced onto the ghost path. Construction also holds it
    strictly under ``ghost_grace_seconds`` — the protection pre-filter is a brief
    shield that defers the *start* of the grace measurement, so it must not
    outlast the measurement it precedes.

    ``account_interval_seconds`` paces the **account** grain's live-only cycle
    (ADR-0034). It is here rather than on that cycle's own config because it is
    a *pacing* knob and pacing is the runner's: the runner resolves one config
    and drives every continuous cadence off it, so a second home for one
    interval would leave two of the three somewhere the third is not. What
    belongs to ``LedgerReconciliation`` is the band it judges with, not the
    deadline something else wakes it on. Slower than either order cadence by
    design — the anchor is one account snapshot carrying every symbol, so the
    cycle's venue cost does not scale with the book — and outside the timing
    invariant below for the plainer reason that it shares no term with it:
    nothing at this grain is ever ghosted.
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
        # The **cloid** anchor and not the whole ``Exchange``: this cycle reads
        # back what the manager sent, on the same grain and the same key
        # (ADR-0034). It also cancels a stray order on it (ADR-0063).
        self._exchange = exchange
        # Read for one thing only: the list of every order resting in the
        # account. A terminal saga has no per-cloid read left, so the list is
        # the only way to see an order the venue still works for it (ADR-0063).
        self._account = account
        self._cache = cache
        # Required, not defaulted: the Engine resolves the one ReconcileConfig
        # and paces the cadence loops off the same intervals — a second default
        # here could drift the pacing apart from the judging.
        self._config = config
        # Continuous-cycle absence bookkeeping (ADR-0011 inv 3/7), both deliberately
        # in-memory — a restart resets them, and the startup pass re-proves
        # everything against venue truth anyway (ADR-0009). The in-flight retry
        # budget counts consecutive missed reads; the ghost gate owns inv 3 in full
        # — the recent-order protection pre-filter in front of the grace window —
        # so the "is it a ghost yet?" timing rule lives in one place.
        self._inflight_run = ConsecutiveMisses(limit=self._config.inflight_max_attempts)
        # The third run of the same shape, and the one that judges the *read*
        # rather than what it found (ADR-0049): how long one cloid's body has
        # been continuously unreadable, restarted by any read that came back
        # readable. A failed send neither arms nor restarts it — an outage is no
        # evidence either way about a body nobody received. Measured in time and
        # not in reads because its three drivers poll six times apart and the
        # barrier not on a cadence at all, so a read count would mean a
        # different amount of waiting under each of them (ADR-0049 §4).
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
        """One mass-rebuild pass over every non-terminal saga; ``True`` on success.

        ``False`` means a venue read failed and the pass froze — the caller
        (the ``StartupBarrier``, which holds the retry-then-fault policy this
        step shares with the account materialisation ordered ahead of it)
        retries; nothing was guessed in the meantime.
        """
        return await self._drive("startup", None, self._adopt) is PassResult.PROVED

    async def reconcile_inflight(self) -> PassResult:
        """The fast continuous cycle: resolve ``SUBMITTED`` orders that never
        acked — the riskiest "did it land?" path (ADR-0011). Anything but
        ``PROVED`` means a venue read failed and the cycle froze.
        """
        return await self._drive("inflight", _INFLIGHT_STATES, self._resolve_inflight)

    async def reconcile_open_orders(self) -> PassResult:
        """The slow continuous cycle: resting orders and ghosts (ADR-0011).

        An order whose venue record is gone becomes a ghost candidate; only
        **continuous** absence across the grace window resolves it terminally,
        and every read doubles as the fill-history cross-check — a vanished
        order may have filled. Anything but ``PROVED`` means a venue read
        failed and the cycle froze.

        The handler is ``_adopt`` itself: the cadence and the startup pass read
        the same answer shapes and must resolve them the same way (inv 3), so
        there is one resolver and not a per-phase copy of it.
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
        """The one skeleton every cadence shares: over each non-terminal saga in
        ``states`` (all of them when ``None``), read venue truth by cloid and let
        ``handle`` resolve the gap. ``_read_each`` does the reading.
        """
        # The cycle id scopes the whole pass; the per-order cloid nests inside it
        # (ADR-0020), so every reconcile record — a verdict or a freeze — is
        # traceable to its cycle and its order without either being repeated as a
        # field. Correlation binding lives here, at the one cadence chokepoint.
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
        answer. Every per-order read in a pass goes through here, the
        per-saga cadences and the stray check alike. So a failed read trips the
        connectivity guard here and nowhere else (ADR-0011 inv 1). ``PROVED``
        only on a pass that proved **every** order it looked at.
        ``RATE_LIMITED`` when a read was refused for the IP limit, and
        ``FAILED`` when any other read failed. An unreadable body is charged
        to ``unreadable``, keyed by the listed oid the ref reads by, else by
        cloid.

        **How much a failed read costs turns on whether the next read can still
        succeed** (ADR-0049, ADR-0056). A dead send says nothing about this order
        in particular — the venue is unreachable, and every order behind it would
        pay a full request timeout to learn the same thing — so the pass stops at
        it. A rate limit stops the pass too, because the venue would refuse every
        other read. An unreadable body is the opposite: the venue is up and
        answering at full speed, so it says nothing about the orders behind it,
        and stopping on it lets one durably unreadable body stall every other
        order forever. That one order is skipped, its own budget is charged, and
        the pass carries on.

        The verdict is not ``PROVED`` either way, and that is what keeps the startup
        phase's contract intact (inv 5): a pass that could not prove one order
        never clears the ``StartupBarrier``, whichever way the read failed.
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
        """Resolve one ``SUBMITTED`` order against its venue reading. A record
        proves the send landed → adopt it. No record is not yet proof — the send
        may still be on the wire in this very life — so only the budget-exhausting
        consecutive miss resolves ``FAILED``, never a blind resend. A miss counts
        only once the place call has returned (#640). That budget
        stays under the ghost grace window, so a retried order can never be
        ghosted (ADR-0008/0011).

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
        """Put one absent, non-terminal reading of ``order`` to the gate, and act
        on its verdict — ADR-0011 inv 3, from **every** phase that reads an
        absence.

        This is the one place a "gone" conclusion may be drawn, which is the
        point: the startup pass and the open-order cadence ask the same question
        of the same per-cloid gate, so boot cannot answer it more aggressively
        than the running engine does. Boot instead *arms* the grace clock — the
        window is then measured from the boot instant rather than from the first
        cadence tick, and a boot that re-drives long enough for it to elapse
        ghosts on the startup pass itself.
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
        """Terminal resolution for an order continuously absent past the grace
        window (ADR-0010/0011/0026): our own durable ``cancel_requested`` marker
        reads the vanish as the cancel landing ack-lost → ``CANCELLED``;
        otherwise truly gone → ``REJECTED`` from ``LIVE``."""
        if order.cancel_requested:
            status, reason = OrderState.CANCELLED, "ghost: vanished after a requested cancel"
        elif order.state is OrderState.PARTIALLY_FILLED:
            # A rejection would deny fills that provably happened: CANCELLED
            # terminates the remainder while the executed quantity stands.
            status, reason = OrderState.CANCELLED, "ghost: vanished with fills preserved"
        else:
            status, reason = OrderState.REJECTED, "ghost: vanished from the venue"
        await self._bus.publish(self._verdict(order, status, reason))
        named_event(NamedEvent.GHOST_RECONCILED, resolution=status.value)

    def _charge_unreadable(self, ref: OrderRef, unreadable: GraceWindow) -> None:
        """Hold one unreadable read against ``ref``'s span in ``unreadable``
        and freeze it — or escalate, once the span says the condition is
        durable (ADR-0049). A read by a listed oid has a span of its own.

        A single unreadable body is transient by assumption and stays one: the
        order is skipped, the pass carries on, and the next cycle re-reads it.
        What no single sample can show is whether waiting will ever help
        (ADR-0048 §1) — a truncated response resolves itself, a venue contract
        change never does — and the span is that waiting, made explicit. More
        than one sample is structural rather than configured: the first
        unreadable read only starts the clock, so no setting of
        ``unreadable_grace_seconds`` can fault on a single body.

        Past the span the answer is in, and the verdict is a fault rather than a
        resolution: nothing here read the order's state, so there is no terminal
        to resolve it to that would not be invented. ``read`` has already named
        each of these reads against this cloid with the body it could not read,
        so the refusal names the order and leaves the evidence where it is.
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
        """Freeze the rest of the pass on a read the venue never answered
        (ADR-0049). After a failed send, every other read would fail the same
        way. After a rate limit, every other read would be refused too and
        spend more of the limit (ADR-0056). So no read behind this one runs.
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
        """The connectivity guard tripping (ADR-0011 inv 1): a failed venue read
        heals nothing — nothing is ghosted, removed, or counted, since an outage
        must never read as "all orders vanished". The frozen cycle and the order
        whose read failed ride the ambient context (ADR-0020).

        ``scope`` is what says **how much** froze, and it is a field rather than
        a second event name because the catalog is closed (ADR-0045) and nothing
        routes on the difference — but plenty reads it. Both scopes name the
        cloid whose read failed, so without this an operator watching
        ``reconcile.frozen`` cannot tell a pass that stopped dead from a pass
        that reconciled everything except one order (ADR-0049)."""
        named_event(NamedEvent.RECONCILE_FROZEN, scope=scope.value)

    async def _adopt(self, order: Order, view: VenueOrderView) -> None:
        """Align one saga with the venue's view of its cloid.

        Every phase that reads a venue answer resolves it here: the startup
        pass, the in-flight budget once it has a record, and the open-order
        cadence directly. One resolver is what keeps boot from answering an
        absence faster than the running engine does (ADR-0011 inv 3).

        A record resets the grace clock and is replayed as synthetic facts. No
        record and no fills is positive proof the order never landed, and only
        an order the venue never acked as working takes that verdict. One it
        did ack is *gone*, not un-sent, and the ghost taxonomy applies instead
        (REJECTED from LIVE, CANCELLED with fills preserved or after a requested
        cancel, ADR-0010). Fills with no record are the cross-check paying out
        (inv 2/4): they heal first, and the absence left over goes to the gate.
        """
        if view.status is not None:
            # Presence, and every phase reads it here — so the grace clock is
            # reset here rather than in each caller. The startup pass arms the
            # window from the absence branch below; without this it could never
            # *dis*arm it, since the barrier re-drives the whole rebuild on any
            # freeze and a record that came back in the meantime would be read
            # and thrown away. The window would then measure from the first
            # attempt across an intervening presence, which is not continuous
            # absence at all.
            #
            # Keyed on the status and not on ``has_record``: a view carrying
            # fills alone is what the venue answers *after* the record is gone,
            # and the absence branch arms on it. Resetting on it would be the
            # one reading that makes boot more willing to forget an absence
            # than the running engine is.
            self._ghost_gate.record_present(order.cloid)
        elif not view.fills and order.state not in WORKING_STATES:
            # A successful read with no status and no fills is positive proof
            # the order never landed: resolve FAILED (ADR-0010/0011) — never a
            # blind resend (ADR-0008 rule 2). Recreating is the strategy's call.
            # An order the venue acked as working is excluded on purpose: its
            # absence is a ghost question, and the branch below asks the gate.
            await self._bus.publish(self._failed_verdict(order))
            return

        if order.state is OrderState.PENDING:
            # The venue has a record, so the send provably left the box: walk
            # the write-ahead intent through SUBMITTED first — the venue's
            # facts (LIVE, fills, ...) are only legal transitions from there.
            await self._bus.publish(self._submitted_bridge(order))

        # Replay the venue's facts as synthetic, provenance-flagged replicas;
        # the ExecutionManager turns them into canonical transitions, deduping
        # by trade_id/event_id anything the saga already reflects. Fills go
        # first: a terminal status (CANCELLED after a partial fill) is only
        # legal once the fills it followed are applied.
        await self._heal_fills(view)
        if view.status is None:
            # The order is absent, with or without fills healed above. What is
            # left is either a saga those fills finished, which is terminal and
            # has nothing to ghost, or an order the venue once acked and no
            # longer has: the shape a partially-filled order cancelled while we
            # were dead reads as, and since #242 the shape of a record the
            # venue dropped by count. Whether it is gone is the gate's call, on
            # one absent read no differently at boot than in flight. A saga the
            # fills finished releases the clock, so a run armed by an earlier
            # look this boot — the barrier re-drives, so there can be one — is
            # never left behind a cloid nothing will evaluate again.
            if order.state in WORKING_STATES:
                await self._judge_ghost(order)
            else:
                self._ghost_gate.record_present(order.cloid)
            return
        if not (view.status.status is OrderState.LIVE and view.fills):
            # A LIVE record alongside fills is stale by definition — the venue
            # reported it working before it executed; the fills are the truth.
            await self._bus.publish(replace(view.status, reconciliation=True))

    async def _heal_fills(self, view: VenueOrderView) -> None:
        """Replay the view's fill history as reconciliation-flagged replicas —
        the venue-pushed twin of each carries the same ``event_id``, so a late
        duplicate collapses under the ``ExecutionManager``'s dedup."""
        for fill in view.fills:
            await self._bus.publish(replace(fill, reconciliation=True))

    def _failed_verdict(self, order: Order) -> OrderStatusReport:
        return self._verdict(order, OrderState.FAILED, "venue has no record of this cloid")

    def _submitted_bridge(self, order: Order) -> OrderStatusReport:
        return self._verdict(order, OrderState.SUBMITTED, "venue record proves the send landed")

    def _verdict(self, order: Order, status: OrderState, reason: str) -> OrderStatusReport:
        """A reconciler verdict dressed as the synthetic status report that
        carries it through the ``ExecutionManager`` — always provenance-flagged."""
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
    The venue keeps one order per cloid for each life of the account, and
    which one a read by cloid answers with is not documented (#652). The read
    by a listed oid still refuses an order placed before the saga. Paper lists
    no oid, so it keeps the one read by the saga's own ref.
    """
    own = OrderRef.of(order)
    if order.venue_oid is not None or any(entry.venue_oid is None for entry in listed):
        return [(own, listed)]
    return [(replace(own, listed_oid=entry.venue_oid), [entry]) for entry in listed]


def _span_key(ref: OrderRef) -> str:
    """The unreadable span a read is charged to. A read by a listed oid gets
    its own, so a good read of one order never restarts another's (#652)."""
    return ref.listed_oid or ref.cloid
