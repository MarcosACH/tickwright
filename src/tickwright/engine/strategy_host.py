"""``StrategyHost`` runs the user's strategies behind the engine's safety net.

- It refuses strategies that clash on an id or a symbol (ADR-0018, ADR-0034).
- It gives each strategy only its own ticks, order events and wakes.
- It drops duplicate and stale ticks and wakes (ADR-0025, ADR-0062). It does not
  drop a repeated order event.
- It contains a strategy's errors (ADR-0024).
- It saves and restores each strategy's state and seq (ADR-0016).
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
        tick_staleness_ns: int | None = None,
    ) -> None:
        self._bus = bus
        self._clock = clock
        self._store = store
        # A tick older than this is dropped, so a restart cannot trade on prices
        # from before the crash (ADR-0025). ``None`` turns the check off.
        self._tick_staleness_ns = tick_staleness_ns
        self._strategies: dict[str, Strategy] = {}
        self._symbols: dict[str, frozenset[str]] = {}
        # The wake intervals that ``register`` checked. Read this copy, because
        # ``restore()`` runs later and could change the strategy's own attribute.
        self._wake_intervals: dict[str, float | None] = {}
        # The last bytes saved per strategy, so an unchanged state writes nothing.
        self._persisted: dict[str, bytes] = {}
        # Which strategy owns each symbol. ``AppConfig`` checks with the same type.
        self._ownership = SymbolOwnership()
        self._phase = _Phase.REGISTERING

    def open_orders_readable(self) -> bool:
        """Whether a strategy may read its open orders yet.

        A method, so each ``ScopedPortfolio`` can ask at read time."""
        return self._phase is not _Phase.REGISTERING

    def register(self, strategy: Strategy, *, symbols: Iterable[str]) -> None:
        """Add ``strategy`` with its declared symbols, or raise ``InvariantViolation``.

        Refused:

        - The reserved ``__unattributed__`` id. It would mix the strategy's ledger
          with flow the engine never placed (ADR-0043 §2).
        - The reserved ``__operator__`` id. Its reduce-only orders would skip the
          kill switch (ADR-0054).
        - A duplicate id. The two would corrupt each other's state (ADR-0018).
        - A symbol another strategy owns. The venue would net both into one
          position (ADR-0034).
        - A bad ``wake_interval_seconds`` (ADR-0062).

        ``app`` refuses all of these earlier for a strategy from config. A strategy
        registered by hand meets only this check.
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
        """Recover each strategy: snapshot, then seq, then subscriptions.

        The seq comes from the store, never the snapshot. So a stale snapshot can
        never reuse a ``signal_id`` (ADR-0016).
        """
        self._phase = _Phase.RESTORING
        high_water = self._store.seq_high_water()
        for strategy in self._strategies.values():
            self._restore(strategy)
            # Try a snapshot before any tick. A strategy that cannot be saved cannot
            # recover, so it must not place an order.
            self._snapshot(strategy)
            strategy.set_next_seq(high_water.get(strategy.strategy_id, 0) + 1)
            self._subscribe(strategy)
        self._phase = _Phase.RUNNING

    def _restore(self, strategy: Strategy) -> None:
        """Feed the persisted snapshot to ``strategy.restore()``, if one exists.

        A failed restore does not stop the engine. The strategy's code may have
        changed since the last run. It is logged, and the strategy starts fresh
        (ADR-0016).
        """
        data = self._store.load_strategy_snapshot(strategy.strategy_id)
        if data is None:
            return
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
        """Save the final snapshot of every strategy (ADR-0016).

        A no-op until ``start()`` returns. The runner also calls this when the boot
        faults. A strategy that was never restored holds only its blank state, and
        saving that would overwrite the good snapshot of the last run.
        """
        if self._phase is not _Phase.RUNNING:
            return
        for strategy in self._strategies.values():
            self._persist(strategy)

    def _persist(self, strategy: Strategy) -> None:
        """Save ``strategy.snapshot()`` if it changed since the last save.

        Runs after every callback, so a crash cannot make a strategy forget that it
        fired. The bus holds a Signal the callback published until this write is
        done. A crash in between loses the order, but never places it twice
        (ADR-0016).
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
        """``strategy.snapshot()``. If it raises, the engine faults.

        It is strategy code, but it is not contained. The strategy would trade on
        with nothing saved, and could place an order twice after a crash (ADR-0016).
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
        # The last (ts_event, seq) given to this strategy, per symbol. A tick at or
        # below it is a duplicate and is dropped (ADR-0025). ``seq`` orders ticks in
        # the same nanosecond. ``trade_id`` cannot, as its text order may differ.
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
            if event.strategy_id != strategy.strategy_id:
                return
            await self._contained(strategy, strategy.on_order_event, event)
            self._persist(strategy)

        # A slot at or before the last one delivered is a duplicate (ADR-0062).
        last_slot: int | None = None
        # A Wake older than one interval is a backlog, for example from before a
        # restart or behind a slow handler. The next slot is already due, so dropping
        # it loses nothing. A Wake ahead of the clock is from an earlier run, because
        # this run publishes a slot only once the clock reaches it. If the wall clock
        # steps back, a good Wake can be dropped. The strategy then wakes one interval
        # late, but never twice.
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
        """Run a strategy's handler so its bugs cannot stop the engine (ADR-0024).

        An error is logged as ``strategy.error`` and the engine goes on. An
        ``InvariantViolation`` still faults the engine, because it means the engine
        itself is broken. A cancellation also passes through.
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
