"""``StrategyHost`` — the engine-side strategy runtime (issue #17).

Hosts N third-party ``Strategy`` instances behind the engine's safety net:
a unique-id registry (ADR-0018), per-strategy subscription wrappers that
route each strategy only its declared symbols' ticks and its own
``OrderEvent``s, the per-symbol monotonic tick gate plus staleness threshold
(ADR-0025), the origin-based containment net (ADR-0024), and the
snapshot-persist/restore and seq high-water recovery of ADR-0016. Routing,
gating, and containment are wrapper concerns, never bus features — pub/sub
stays type-keyed. The engine runner (issue #19) composes this host into the
full ADR-0024 lifecycle.
"""

from collections.abc import Awaitable, Callable, Iterable
from enum import Enum, auto

from tickwright.domain import (
    Clock,
    Event,
    EventBus,
    InvariantViolation,
    MarketTick,
    OrderEvent,
    Store,
    Strategy,
    SymbolOwnership,
    Wake,
    duration_ns,
    reserved_id_refusal,
    wake_interval_refusal,
)
from tickwright.engine.cache import Cache
from tickwright.observability import NamedEvent, named_event


class _Phase(Enum):
    """Where the host is in its boot. It only moves forward. One value, so the
    open-orders read can never be closed while ``stop()`` thinks it may persist."""

    REGISTERING = auto()
    """Before ``start()``. The ``Cache`` may still hold orders the venue has not
    proven, so a strategy must not rebuild from them (ADR-0041 §3)."""
    RESTORING = auto()
    """Inside ``start()``, which runs after the startup barrier. The open-orders
    read is open, but a strategy may still hold its blank constructor state."""
    RUNNING = auto()
    """Every strategy holds its restored state, so ``stop()`` has something true
    to persist."""


class StrategyHost:
    """Registers strategies and wires their wrapped bus subscriptions."""

    def __init__(
        self,
        *,
        bus: EventBus,
        clock: Clock,
        store: Store,
        cache: Cache,
        tick_staleness_ns: int | None = None,
    ) -> None:
        self._bus = bus
        self._clock = clock
        # The store is for the two snapshot verbs only. The saga history the
        # seq high-water folds over comes from the cache, which the runner has
        # already rebuilt from that same store (issue #233). Required rather
        # than built here, so the host reads the one projection the startup
        # reconciliation drove and never a private second copy.
        self._store = store
        self._cache = cache
        # The staleness gate (ADR-0025): a tick older than this against the
        # clock is a redelivered backlog — dropped, so a restart cannot trade
        # on pre-crash prices. ``None`` disables it; the live composition root
        # picks the policy, the paper/replay path needs none (the ReplayFeed
        # advances the clock to each tick, so replay ticks are never stale).
        self._tick_staleness_ns = tick_staleness_ns
        self._strategies: dict[str, Strategy] = {}
        self._symbols: dict[str, frozenset[str]] = {}
        # The wake interval that register checked (ADR-0062). The loop and the
        # gate read this copy, because restore() runs after register and could
        # change the strategy's own attribute past the check.
        self._wake_intervals: dict[str, float | None] = {}
        # The last bytes persisted per strategy. A callback that left the
        # state where it was costs a ``snapshot()`` call and no store write.
        self._persisted: dict[str, bytes] = {}
        # The inverse of ``_symbols``, which is what the disjointness gate
        # actually asks: not "what does this strategy trade" but "who already
        # owns this symbol". A ``domain`` value rather than a dict here because
        # ``AppConfig`` refuses the same overlap at load and must refuse it in
        # the same words (ADR-0034; see ``domain/ownership.py``).
        self._ownership = SymbolOwnership()
        self._phase = _Phase.REGISTERING

    def open_orders_readable(self) -> bool:
        """Whether a strategy may read its open orders yet.

        A method, so the engine can hand it to each ``ScopedPortfolio`` and the
        facade asks at read time, not at build time."""
        return self._phase is not _Phase.REGISTERING

    def register(self, strategy: Strategy, *, symbols: Iterable[str]) -> None:
        """Add ``strategy`` to the registry with its declared symbol set.

        A duplicate ``strategy_id`` is a composition-root wiring bug: ids key
        seqs, snapshots, and ``OrderEvent`` routing, so two strategies sharing
        one would silently corrupt each other's state (ADR-0018 — fail fast).

        The reserved ``UNATTRIBUTED`` id is refused for the same reason one step
        further down: it keys the ledger partition holding flow the engine never
        placed, so a strategy taking that name would have its book folded into
        foreign flow rather than into another strategy's (ADR-0043 §2).
        ``StrategyConfig`` refuses it earlier; a strategy registered without a
        config only ever meets this one. ``OPERATOR`` is refused the same way
        (ADR-0054). Both gates read ``reserved_id_refusal``, so they cannot
        disagree about which ids are reserved.

        A symbol another registered strategy already owns is refused for a
        reason that is not about ids at all: on a ``NET`` venue two strategies
        over one symbol are netted into one real position, so isolating them
        needs a separate account (ADR-0034). Both the rule and the sentence it
        refuses with belong to ``SymbolOwnership``, because ``AppConfig``
        refuses a *configured* overlap at load and the two gates must not come
        to disagree about what an overlap is.

        A bad ``wake_interval_seconds`` is refused in the loader's own words. The
        loader only checks strategies built from config, and both read
        ``wake_interval_refusal`` (ADR-0062).
        """
        reserved = reserved_id_refusal(strategy.strategy_id)
        if reserved is not None:
            raise InvariantViolation(reserved)
        if strategy.strategy_id in self._strategies:
            raise InvariantViolation(f"duplicate strategy_id registered: {strategy.strategy_id}")
        declared = frozenset(symbols)
        refusal = self._ownership.refusal(strategy.strategy_id, symbols=declared)
        if refusal is not None:
            raise InvariantViolation(refusal)
        interval = strategy.wake_interval_seconds
        wake = wake_interval_refusal(interval)
        if wake is not None:
            raise InvariantViolation(wake)
        self._strategies[strategy.strategy_id] = strategy
        self._symbols[strategy.strategy_id] = declared
        self._wake_intervals[strategy.strategy_id] = interval
        self._ownership = self._ownership.claim(strategy.strategy_id, symbols=declared)

    def symbols(self) -> frozenset[str]:
        """Every symbol a registered strategy trades."""
        return frozenset().union(*self._symbols.values())

    def wake_schedules(self) -> list[tuple[float, Callable[[int], Awaitable[None]]]]:
        """One pair per waking strategy: its interval, and a function that
        publishes its ``Wake`` for a slot (ADR-0062).

        The runner paces the pairs and knows nothing about ``Wake``. A strategy
        with no interval is left out, so it gets no loop.
        """
        return [
            (interval, self._wake_publisher(strategy_id))
            for strategy_id, interval in self._wake_intervals.items()
            if interval is not None
        ]

    def _wake_publisher(self, strategy_id: str) -> Callable[[int], Awaitable[None]]:
        """A function that publishes one strategy's ``Wake`` for a slot."""

        async def publish(slot: int) -> None:
            await self._bus.publish(
                Wake(strategy_id=strategy_id, ts_event=slot, ts_init=self._clock.timestamp_ns())
            )

        return publish

    def start(self) -> None:
        """Recover each strategy — snapshot, then seq, then subscriptions.

        The seq high-water mark comes from the saga store, never the snapshot
        (ADR-0016): a stale snapshot restored a moment earlier can therefore
        never re-emit a consumed ``signal_id``. It is read through the
        ``Cache`` the runner rebuilt from that store, so the boot deserializes
        the history once (issue #233).
        """
        self._phase = _Phase.RESTORING
        high_water = self._cache.seq_high_water()
        for strategy in self._strategies.values():
            self._restore(strategy)
            # Probe once before any tick: a strategy the host cannot persist
            # cannot recover, so it must not get to place an order first.
            self._snapshot(strategy)
            strategy.set_next_seq(high_water.get(strategy.strategy_id, 0) + 1)
            self._subscribe(strategy)
        self._phase = _Phase.RUNNING

    def _restore(self, strategy: Strategy) -> None:
        """Feed the persisted snapshot to ``strategy.restore()``, if one exists.

        A restore failure is *not* an invariant violation (ADR-0016): the
        strategy's code changed shape between runs — log
        ``strategy.snapshot_incompatible`` and start fresh. Seq-safety is
        unaffected; it comes from the saga store, never the snapshot.
        """
        data = self._store.load_strategy_snapshot(strategy.strategy_id)
        if data is None:
            return
        # What the store holds is what ``_persist`` compares against, so a
        # restart whose first tick changes nothing writes nothing.
        self._persisted[strategy.strategy_id] = data
        try:
            strategy.restore(data)
        except InvariantViolation:
            raise
        except Exception as exc:
            named_event(
                NamedEvent.STRATEGY_SNAPSHOT_INCOMPATIBLE,
                strategy_id=strategy.strategy_id,
                error=repr(exc),
            )

    def stop(self) -> None:
        """Take the final ``snapshot()`` of every strategy and persist it.

        The graceful-stop half of ADR-0016's cadence: the engine owns
        durability, so the strategy's last state content outlives the process.

        A no-op until ``start()`` returns. The runner walks the same teardown when
        the boot faults before or inside ``start()``, and a strategy that was never restored
        holds only its blank state. Persisting that would overwrite the previous
        life's snapshot, so the refusal's own remedy ("restore the declared
        values to resume") would resume a strategy that forgot what it did.
        """
        if self._phase is not _Phase.RUNNING:
            return
        for strategy in self._strategies.values():
            self._persist(strategy)

    def _persist(self, strategy: Strategy) -> None:
        """Save ``strategy.snapshot()`` if it moved since the last save.

        The crash half of ADR-0016's cadence (issue #348): a callback that
        changed the state is followed by a write, so a ``KILL`` a moment later
        cannot lose it. A strategy that fired once is still fired on restart.

        The write and the saga checkpoint are two writes, so one callback is
        still a crash window. On both buses the Signal the callback published
        waits until the callback returns, so this write lands first. A crash
        in between loses the order, not the memory of it. Never a double.
        ADR-0016 names the window; the Kafka half is issue #350.
        """
        data = self._snapshot(strategy)
        if self._persisted.get(strategy.strategy_id) == data:
            return
        self._store.save_strategy_snapshot(
            strategy.strategy_id, data, ts_ns=self._clock.timestamp_ns()
        )
        self._persisted[strategy.strategy_id] = data

    @staticmethod
    def _snapshot(strategy: Strategy) -> bytes:
        """``strategy.snapshot()``, with a raise turned into a fault.

        Third-party code, but not a contained handler (ADR-0024): a snapshot
        the host cannot take is a failed checkpoint. Containing it would let
        the strategy trade on with nothing durable, which is the #348 double
        waiting for the next crash. So it pierces, named after the strategy.
        """
        try:
            return strategy.snapshot()
        except InvariantViolation:
            raise
        except Exception as exc:
            raise InvariantViolation(
                f"strategy {strategy.strategy_id} snapshot() failed: {exc!r}"
            ) from exc

    def _subscribe(self, strategy: Strategy) -> None:
        symbols = self._symbols[strategy.strategy_id]
        # The per-symbol monotonic gate (ADR-0025): the last (ts_event, seq)
        # dispatched to this strategy, per symbol. A tick at or below it is a
        # redelivery or a reorder — dropped, so on_tick is structurally
        # idempotent with no strategy-author effort. Sound because per-symbol
        # ordering (ADR-0003) means a duplicate can only arrive in order, and
        # ``seq`` (the feed's per-symbol source sequence, ADR-0027) breaks a
        # same-nanosecond tie monotonically — unlike ``trade_id``, whose string
        # order need not follow source order across distinct same-ns trades.
        high_water: dict[str, tuple[int, int]] = {}

        async def on_tick(tick: MarketTick) -> None:
            if tick.symbol not in symbols:
                return
            mark = (tick.ts_event, tick.seq)
            last = high_water.get(tick.symbol)
            if last is not None and mark <= last:
                return
            if (
                self._tick_staleness_ns is not None
                and self._clock.timestamp_ns() - tick.ts_event > self._tick_staleness_ns
            ):
                return
            high_water[tick.symbol] = mark
            await self._contained(strategy, strategy.on_tick, tick)
            self._persist(strategy)

        async def on_order_event(event: OrderEvent) -> None:
            # Events return only to the owning strategy (ADR-0018): another
            # strategy's saga transitions are never its business.
            if event.strategy_id != strategy.strategy_id:
                return
            await self._contained(strategy, strategy.on_order_event, event)
            self._persist(strategy)

        # The wake gate, the tick gate's twin (ADR-0062). A slot at or before the
        # last one delivered is a redelivery or a reorder, so on_wake is
        # idempotent with no effort from the strategy author.
        last_slot: int | None = None
        # A Wake older than one interval is a backlog, for example one redelivered
        # after a restart. The next slot is due by then, so dropping it loses
        # nothing. A strategy with no interval never wakes, so it drops them all.
        # A Wake ahead of the clock is also from an earlier life. This life only
        # publishes a slot once the clock has reached it. A replay clock reads 0
        # until the first tick, so without this check an old Wake has a negative
        # age and passes (#561). This assumes the clock never steps back. If the
        # wall clock does, this life's own Wake can be dropped, and the strategy
        # wakes one interval late. Nothing runs twice, so that trade is accepted.
        interval = self._wake_intervals[strategy.strategy_id]
        max_age_ns = None if interval is None else duration_ns(interval, name="wake_interval")

        async def on_wake(wake: Wake) -> None:
            nonlocal last_slot
            if wake.strategy_id != strategy.strategy_id or max_age_ns is None:
                return
            if last_slot is not None and wake.ts_event <= last_slot:
                return
            age_ns = self._clock.timestamp_ns() - wake.ts_event
            if age_ns < 0 or age_ns > max_age_ns:
                return
            last_slot = wake.ts_event
            await self._contained(strategy, strategy.on_wake, wake)
            self._persist(strategy)

        self._bus.subscribe(MarketTick, on_tick)
        self._bus.subscribe(OrderEvent, on_order_event)
        self._bus.subscribe(Wake, on_wake)

    @staticmethod
    async def _contained[E: Event](
        strategy: Strategy, handler: Callable[[E], Awaitable[None]], event: E
    ) -> None:
        """Run a third-party handler inside the containment net (ADR-0024).

        A strategy bug is logged as ``strategy.error`` — correlated by the
        triggering event's identity — and the engine continues; one bad handler
        must never fault the engine or starve its sibling strategies. Only an
        ``InvariantViolation`` (a broken *engine* assumption) pierces and
        faults, and ``BaseException`` (cancellation, exit) is never swallowed.
        """
        try:
            await handler(event)
        except InvariantViolation:
            raise
        except Exception as exc:
            named_event(
                NamedEvent.STRATEGY_ERROR,
                strategy_id=strategy.strategy_id,
                event_id=event.event_id,
                error=repr(exc),
            )
