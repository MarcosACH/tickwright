"""The seam Protocols: the swappable boundaries of the engine (ADR-0015).

An adapter satisfies a seam by shape, never by inheritance. So ``domain`` imports
no adapter, and every adapter compiles against it (ADR-0032).
"""

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

from .account import Account, AccountSpec, AccountView
from .enums import OrderState
from .events import Event, MarketTick, MarkTick, OrderEvent, PlaceSignal, Wake
from .instrument import GuardDecision, InstrumentSpec, KillSwitchState, PreTradeReading
from .order import OpenOrderView, Order
from .position import Position, PositionView
from .store_lock import StoreLockHolder
from .venue import (
    AccountModeVerdict,
    ExternalOrderRef,
    OrderRef,
    PlaceOrder,
    VenueAccountState,
    VenueOpenOrder,
    VenueOrderView,
    VenueReadFailure,
)

type Handler[E: Event] = Callable[[E], Awaitable[None]]
"""An async subscriber of a single event family."""


@runtime_checkable
class EventBus(Protocol):
    """Publish/subscribe transport, with no query surface (ADR-0023).

    The runner starts and stops the bus in its ordered sequence (ADR-0024).
    """

    def subscribe[E: Event](self, event_type: type[E], handler: Handler[E]) -> None:
        """Register ``handler`` for every published event that is an ``event_type``."""
        ...

    async def start(self) -> None:
        """Connect the transport (ADR-0024 startup step 3). In-memory: no-op."""
        ...

    async def publish(self, event: Event) -> None:
        """Publish ``event``, draining the whole reentrant cascade to quiescence.

        A publish made from inside a handler is held until that handler returns.
        It is neither delivered nor durable before then. So a handler's own
        durable writes land first, and a handler fault drops what it published
        (ADR-0023, issue #350). ``StrategyHost`` relies on this: the strategy
        snapshot is on disk before the Signal it records exists anywhere, on
        both buses (ADR-0016). A handler exception surfaces in the top-level
        publish that caused it, once, and the bus keeps working (ADR-0024).
        """
        ...

    async def drain(self) -> None:
        """Return once every event published so far has been delivered, including
        events that handlers published while draining (ADR-0024).

        In-memory: no-op, because ``publish`` already drained. Kafka: wait until
        this process's records are dispatched and committed. Safe on a second
        call, because a faulted teardown runs its steps again from the top."""
        ...

    async def close(self) -> None:
        """Stop delivering and flush anything buffered. Safe on a bus that never
        started, and safe on a second call (ADR-0024)."""
        ...


@runtime_checkable
class Clock(Protocol):
    """The injected source of all time (ADR-0005). Canonical unit: UTC epoch ns."""

    def timestamp_ns(self) -> int:
        """The current time as UTC epoch nanoseconds."""
        ...

    def now(self) -> datetime:
        """The current time as a timezone-aware UTC ``datetime`` (human edges only)."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Wait ``seconds``; virtual and immediate under ``ManualClock``."""
        ...

    async def sleep_until(self, ts_ns: int) -> None:
        """Wait until the clock crosses ``ts_ns`` (ADR-0033).

        Never advances time itself. Under ``ManualClock`` it wakes only when a
        producer calls ``advance_to`` past the target.
        """
        ...


@runtime_checkable
class ReplayClock(Clock, Protocol):
    """A ``Clock`` whose virtual time a deterministic producer drives forward.

    ``ReplayFeed`` advances it to each row's ``ts_event`` before publishing
    (ADR-0027). ``LiveClock`` implements only ``Clock``.
    """

    def advance_to(self, ts_ns: int) -> None:
        """Advance virtual time to ``ts_ns`` (never backward)."""
        ...


@runtime_checkable
class MarketFeed(Protocol):
    """Produces ``MarketTick`` **and ``MarkTick``** events for configured symbols
    (ADR-0015/0039).

    Marks are an obligation: a feed must mark every symbol it trades. Without
    marks, every ``unrealized_pnl``, ``notional`` and ``equity`` reads ``None``
    forever, and nothing raises. The type checker cannot see this, so
    ``tests/_support/feed_contract.py`` checks it for each adapter.

    How a mark is made is the adapter's choice. ``ReplayFeed`` uses the last
    trade, and ``HyperliquidFeed`` reads the venue's ``ctx.markPx``.
    """

    def add_symbols(self, symbols: Iterable[str]) -> None:
        """Also produce ticks for ``symbols``. Called before ``start()``.

        Flatten must price every held symbol, including one the operator never
        configured (ADR-0059). A feed whose source decides its own symbols, as a
        replay file does, does nothing here.
        """
        ...

    async def start(self) -> None:
        """Reach the venue and return. Never run the producing loop here.

        The runner starts ``run()`` only once this returns (ADR-0024 step 7).
        This is the one moment when an unreachable feed can fail the boot, so
        raise if the first connect fails. A feed with nothing to reach returns
        at once, as ``ReplayFeed`` does.

        The runner neither retries nor bounds this call. Put a timeout on any
        blocking venue call made here.

        A stop during the connect cancels it (#604). It must let that
        cancellation through. Otherwise the teardown waits on it until
        ``shutdown_timeout`` faults the run.
        """
        ...

    async def run(self) -> None:
        """Produce ticks until stopped.

        The runner supervises this in its ``TaskGroup``, so a failure here faults
        the engine at once. A loop spawned in ``start()`` could die unseen.

        Returning ends the task, not the run. ``ReplayFeed`` returns at end of
        file, and the engine keeps going until told to stop.

        The runner ends it by cancelling the task and waiting for it (#277). Let
        ``CancelledError`` through, and publish nothing after it, because the bus
        drain relies on that. Returning earlier, on ``stop()``, is allowed.
        ``tests/_support/lifecycle_contract.py`` checks this.
        """
        ...

    async def stop(self) -> None:
        """Release the venue. A request to ``run()``, not a proof it has ended.

        The loop may still publish after this returns. The runner cancels
        ``run()`` and waits for it right after, and that wait is the proof (#277).

        Idempotent, and safe on a feed that never started. A faulted teardown
        runs its steps again from the top (ADR-0024)."""
        ...


@runtime_checkable
class Strategy(Protocol):
    """Consumes ticks, reacts to lifecycle, emits ``Signal``s (ADR-0015/0016)."""

    strategy_id: str

    wake_interval_seconds: float | None
    """How often the strategy wakes, in seconds of clock time (ADR-0062).

    ``None`` means it never wakes. Anything under 1 second is refused at boot.
    The engine reads it once, at registration. A later change has no effect."""

    async def on_tick(self, tick: MarketTick) -> None:
        """Handle a market tick; may emit signals."""
        ...

    async def on_wake(self, wake: Wake) -> None:
        """Handle one wake-up; may emit signals.

        Required even for a strategy that never wakes. That one writes an
        empty handler."""
        ...

    async def on_order_event(self, event: OrderEvent) -> None:
        """Handle a canonical saga transition for one of this strategy's orders."""
        ...

    def set_next_seq(self, next_seq: int) -> None:
        """Resume the strategy-owned monotonic ``seq`` at ``next_seq``.

        The engine calls this at startup with the store's high-water mark plus
        one (ADR-0016). It never comes from the snapshot, so a stale snapshot
        cannot reuse a consumed ``signal_id``."""
        ...

    def snapshot(self) -> bytes:
        """This strategy's state as opaque bytes (ADR-0016).

        The engine saves them per ``strategy_id`` and never reads what they mean.
        Keep the state small and possible to rebuild.

        Called once at start and after every ``on_tick``, ``on_wake`` and
        ``on_order_event``. The bytes are compared to the last save, so a
        state that did not move must return the same bytes. A raise here
        faults the engine, since a strategy that cannot be persisted cannot
        recover from a crash."""
        ...

    def restore(self, data: bytes) -> None:
        """Rebuild state content from bytes a prior ``snapshot()`` returned.

        Raising here is *not* fatal. The engine logs
        ``strategy.snapshot_incompatible`` and the strategy starts fresh, because
        its code may have changed between runs (ADR-0016)."""
        ...


@runtime_checkable
class Portfolio(Protocol):
    """How a ``Strategy`` reads its own economics (ADR-0041). Reads are **method
    calls, never a PnL subscription** (ADR-0004).

    Every method is synchronous and returns frozen snapshots. All fields of one
    view come from a single read. With no ``await`` point, a fill cannot land
    between two reads in one handler.

    The object a strategy holds is **already scoped to its ``strategy_id``**. So
    no method takes a strategy or account argument, and a strategy cannot reach
    the unattributed partition (ADR-0041 §5).

    This Protocol exists so a strategy need not import ``engine``. It has one
    implementation on purpose (ADR-0041 §8).
    """

    def position(self, symbol: str) -> PositionView | None:
        """This strategy's position in ``symbol``, or ``None`` if it never
        traded it. A position closed to flat is not ``None``: it reads
        ``size = 0`` and keeps its realized PnL (ADR-0041 §3)."""
        ...

    def open_positions(self) -> tuple[PositionView, ...]:
        """Every position of this strategy that still holds exposure. Flat
        records are left out."""
        ...

    def account(self) -> AccountView:
        """The account-wide shared pool, **not** filtered to this strategy,
        because collateral is one pool (ADR-0041 §2)."""
        ...

    def open_orders(self, symbol: str | None = None) -> tuple[OpenOrderView, ...]:
        """This strategy's orders that are not yet terminal, ``PENDING`` included.

        A strategy reads this after a restart. The startup barrier can settle
        an order before the strategy subscribes, so its own snapshot can be
        stale (ADR-0041 §3).

        Raises ``OpenOrdersReadBeforeStart`` until the strategies start.
        ``restore()`` is the first place the read works."""
        ...


class LatestMarkReader(Protocol):
    """Reads the newest mark the feed published, before the bus delivers it (#714).

    A venue adapter prices from it, so it lives in ``domain``. The engine's
    ``LatestMarks`` is the one implementation (ADR-0032).
    """

    def latest_mark(self, symbol: str) -> MarkTick | None:
        """The newest mark for ``symbol``, or ``None`` before the first one."""
        ...


@runtime_checkable
class Store(Protocol):
    """Durable saga checkpoints and the accounting ledger (ADR-0019, ADR-0043).
    Crash safety rests on these writes (ADR-0008).

    Synchronous on purpose. A handler applies an event and then persists it with
    no yield point in between. So no other handler can see a saga whose memory
    and durable states disagree.

    **Every member either reaches durable storage or raises
    ``InvariantViolation``**, reads included (ADR-0019). Never let a backend's
    own exception type out. The engine would log it as a strategy bug and run
    on, with state it can no longer save (ADR-0024). ``close()`` is the
    exception, because a failed close loses no durable state.

    There is no ``transaction()`` scope on this seam. ``checkpoint_ledger`` is the
    one write that spans several aggregates (ADR-0043 §4).
    """

    def checkpoint(self, order: Order, *, ts_ns: int) -> None:
        """Durably record ``order``'s full saga state as of ``ts_ns``."""
        ...

    def get_order(self, cloid: str) -> Order | None:
        """Rebuild the checkpointed saga for ``cloid``, or ``None`` if unknown."""
        ...

    def open_orders(self) -> list[Order]:
        """Rebuild every saga not yet in a terminal state. The ``Cache`` loads
        these at boot and leaves the finished history here (issue #728)."""
        ...

    def save_strategy_snapshot(self, strategy_id: str, data: bytes, *, ts_ns: int) -> None:
        """Durably record the bytes ``Strategy.snapshot()`` returned (ADR-0016).

        The latest snapshot wins."""
        ...

    def load_strategy_snapshot(self, strategy_id: str) -> bytes | None:
        """The last persisted snapshot for ``strategy_id``, or ``None`` if never
        saved. The engine restores from it at startup (ADR-0016)."""
        ...

    def save_kill_switch(self, *, tripped: bool, reason: str | None, ts_ns: int) -> None:
        """Durably record the global kill-switch state (ADR-0026).

        A tripped halt must outlive the process that set it."""
        ...

    def load_kill_switch(self) -> "KillSwitchState | None":
        """The persisted kill-switch state (ADR-0026). ``None`` means it was never
        written, so never tripped. Only an explicit reset clears a restored
        ``tripped`` halt."""
        ...

    def raise_seq(self, strategy_id: str, seq: int) -> None:
        """Durably raise ``strategy_id``'s seq record to ``seq`` (ADR-0055).

        It keeps the higher of the stored seq and ``seq``, so it never goes
        down. ``SignalEmitter`` writes every seq here before it publishes, so a
        restart never reuses one, even for a signal the crash left unhandled."""
        ...

    def seq_high_water(self) -> dict[str, int]:
        """The highest seq each strategy consumed, so a restart reuses none
        (ADR-0016).

        It is the higher of the strategy's seq record and the seqs its orders
        consumed, place or cancel, finished orders included. A cancel counts,
        or a restart could reuse its id (ADR-0026). The record counts, for a
        seq that left no order: a signal the crash left unhandled, or a cancel
        all that marked nothing (ADR-0055). One counter covers all of a
        strategy's symbols. A strategy with neither has no entry.

        Its cost must not grow with the order history, which can be large (#728).
        The SQL stores meet that by raising the record on every order write, so
        the read is one row per strategy (#734)."""
        ...

    def checkpoint_ledger(
        self,
        *,
        account: Account,
        positions: Sequence[Position] = (),
        order: Order | None = None,
        funding_mark: tuple[str, int] | None = None,
        ts_ns: int,
    ) -> None:
        """Durably record the accounting ledger as of ``ts_ns`` (ADR-0043 §9).

        **One transaction across every aggregate handed to it.** A fill changes
        the order row and the ledger together. In two transactions, a crash
        between them would lose the fill from the ledger or count it twice
        (ADR-0043 §4). On paper that never heals, because the store is the only
        record of the position."""
        ...

    def all_positions(self) -> list[Position]:
        """Every persisted partition, for the ledger's recovery.

        Never filter out the unattributed partition (ADR-0043 §9). The
        partitions must sum to the size the venue holds (ADR-0034). Hiding it
        from strategies is the ``Portfolio`` seam's job."""
        ...

    def has_orders(self) -> bool:
        """Whether any saga history exists at all, finished orders included
        (ADR-0043 §9).

        ``open_orders()`` cannot answer this, because a store whose orders have
        all finished still has a history (issue #728)."""
        ...

    def funding_mark(self, symbol: str) -> int | None:
        """The last funding boundary applied to ``symbol``, or ``None`` if none
        ever was (ADR-0043 §5.2).

        This is how a restart knows a payment is already counted. With ``None`` the
        mark blocks nothing, but the genesis time still can. **Only the write that
        applies an accrual may advance the mark**, so it goes through
        ``checkpoint_ledger``, in one transaction with the funding line."""
        ...

    def load_account(self) -> Account | None:
        """The persisted account, or ``None`` if the ledger was never opened.

        ``None`` means a first run. On paper, ``None`` with order history behind
        it refuses the boot (ADR-0043 §8, §9)."""
        ...

    def history(self, cloid: str) -> list[tuple[OrderState, int]]:
        """``cloid``'s durable transition trail: one ``(state, ts_ns)`` per
        checkpoint (ADR-0008).

        For audit and tests. Recovery never reads it. The engine's tests use it
        to assert what a saga did, so every store must implement it."""
        ...

    @property
    def name(self) -> str:
        """Where this store lives, for the operator's logs (ADR-0060).

        An exit run in the wrong directory opens a new store there, and this
        name is how the operator spots it. So it is a full path or a host and
        database, and it never carries credentials.
        """
        ...

    def lock(self) -> StoreLockHolder | None:
        """Take this store's exclusive lock, or say who holds it (ADR-0052).

        Returns ``None`` when the lock is now held by this store, and the holder
        when another process has it. A store that already holds it gets ``None``
        again. It never waits. The lock ends at ``close()``
        or when the holding process dies, so a crash never leaves it stuck.
        """
        ...

    def close(self) -> None:
        """Release the store's resources, the last step of shutdown (ADR-0024).
        Idempotent. Every checkpoint is already durable, so closing loses
        nothing."""
        ...


@runtime_checkable
class OrderAnchor(Protocol):
    """The venue seen **by cloid**: place, cancel and read one order (ADR-0011,
    ADR-0015).

    The engine makes the ``cloid`` (ADR-0006). One exception: a cancel also takes
    an ``ExternalOrderRef``, an order the engine did not place. It has no cloid,
    so it goes by its oid (ADR-0052, ADR-0055).

    The ``ExecutionManager`` places and cancels. The ``Reconciler`` reads back
    and cancels a stray order (ADR-0063). Commands and the read share one seam,
    because the read is how the engine learns what a placement did.
    """

    async def place(self, order: PlaceOrder) -> None:
        """Place ``order`` at the venue; emit the resulting raw ``ExecutionReport``(s).

        Every outcome of one order is a report on the bus, never a raise. The
        ``ExecutionManager`` calls this from a raw handler, so a raise faults
        the whole engine (ADR-0024). One order that cannot go out must not stop
        every other order (#509). Each outcome has its own report:

        - The venue took the order: its ack, its fills, and its end.
        - The venue judged the order and refused it: ``REJECTED``, with the
          venue's reason. If the venue rejected the price as too far from its
          oracle, an ``OrderRefusedReport`` with ``PRICE_BAND`` comes first.
          Flatten waits that reject out instead of counting it (ADR-0056).
        - The adapter has no price to send the order with, so it sends
          nothing: ``FAILED``, with the reason. Not sending is the proof that
          the order never landed (ADR-0010).
        - The venue or the link did not take the order and did not judge it:
          an ``OrderRefusedReport``. No saga moves (ADR-0056).
        - No answer could be read: no report. Reconcile resolves the order by
          cloid (ADR-0008 rule 2).

        Raise only for a bug in this process. The engine must not trade on a
        broken assumption, so that fault is wanted.
        """
        ...

    async def cancel(self, refs: Sequence[OrderRef | ExternalOrderRef]) -> None:
        """Cancel every order ``refs`` names; emit the resulting raw
        ``ExecutionReport`` for each. A list, so a cancel all is one venue
        request where the venue can batch. A single cancel sends a list of one
        (ADR-0055). A cancel of an unknown/already-gone order is a
        benign no-op (ADR-0026). The ref carries the saga's oid once the venue
        has assigned one, and a venue that keeps more than one order under a
        cloid cancels by that oid (#354).

        An ``ExternalOrderRef`` has no saga, so its cancel emits no report.
        Its caller learns the outcome from its next ``fetch_open_orders``."""
        ...

    async def fetch_order(self, ref: OrderRef) -> VenueOrderView | VenueReadFailure:
        """Venue truth for the order ``ref`` names. A direct read, never a bus
        message (ADR-0004).

        A successful read always returns a view, even an empty one. A read that
        *failed* returns a ``VenueReadFailure`` and never a view (ADR-0011 inv 1).

        The ref carries more than the cloid because the venue can drop the order
        record while it still holds the fills. The oid and ack time on the ref
        are what a venue reads its fill history by then (ADR-0011 inv 2).

        The stray check may set ``listed_oid`` on the ref, for a saga with no
        oid. The ``OrderRef`` docstring says how to read it (ADR-0063, #652).

        The failure says **which way** the read failed. The reconciler has a list
        of orders to read, so it must know whether its next read can still
        succeed. If not, one order's failure stops the pass (ADR-0049,
        ADR-0056)."""
        ...


@runtime_checkable
class AccountAnchor(Protocol):
    """The venue seen **by account** (ADR-0034, ADR-0015).

    ``LedgerReconciliation`` holds only this seam. It writes venue numbers to
    disk, and it has no way to place an order. Its cycle runs on live only, but
    paper still implements ``fetch_account_state`` and ``verify_account_mode``,
    with the permanent answers ``None`` and ``VERIFIED``.

    ``fetch_open_orders`` and ``fetch_positions`` are read on both paths.
    Operator cancel all and flatten use them (ADR-0052, ADR-0054). The
    ``Reconciler`` reads ``fetch_open_orders`` to find a stray order (ADR-0063).
    """

    async def fetch_open_orders(
        self,
    ) -> list[VenueOpenOrder | ExternalOrderRef] | VenueReadFailure:
        """Every order resting in the account, ours or not (ADR-0052). An order
        the engine did not place has no cloid, so it is an ``ExternalOrderRef``.
        A venue may narrow the account to the markets the engine trades. It
        names each order it leaves out. Hyperliquid lists only perp orders on
        its first perp dex.

        Operator cancel all reads it for its list and again for its final check.
        The reconciler reads it on each open-order pass (ADR-0063). A failed
        read returns a ``VenueReadFailure`` and never an empty list, because an
        empty list says the account holds no order (ADR-0011 inv 1).
        """
        ...

    async def fetch_positions(self) -> dict[str, Decimal] | VenueReadFailure:
        """The signed size of every symbol the account holds (ADR-0054).

        A flat symbol is left out. Flatten sizes each close from this read and
        reads it again to prove it is done. A failed read returns a
        ``VenueReadFailure`` and never an empty dict, because an empty dict says
        the account is flat (ADR-0011 inv 1).
        """
        ...

    async def fetch_account_state(self) -> VenueAccountState | None:
        """Venue truth for the account. A direct read, never a bus message
        (ADR-0004).

        ``None`` means **no venue truth to compare against**, never "flat"
        (ADR-0011 inv 1). The reconcile freezes on it and heals nothing.
        Otherwise an outage would correct a good ledger down to an empty book
        (ADR-0034).

        On live, ``None`` is a **failed read**: an outage, a timeout, or a
        response the adapter cannot parse. On paper it is the **permanent
        answer**, because that venue holds no position, cash or equity.
        """
        ...

    async def verify_account_mode(self) -> AccountModeVerdict:
        """Whether the account is still in a mode whose ``fetch_account_state``
        numbers may be healed toward (ADR-0046 §4).

        This guards the cash heal. If the mode changed since boot, the venue's
        equity covers only part of the account, and the heal would save that
        smaller number as ``cash``.

        The venue returns a verdict and keeps the list of accepted modes to
        itself (ADR-0031).

        Called **only when there is a cash heal to make**, because the read is
        expensive on the venue's rate limit (ADR-0046 §4). The type cannot say
        this, so the caller must keep it true.

        On live it is one read and it never retries, because the next cycle asks
        again. On paper it is a **permanent** ``VERIFIED``: that venue has no
        account mode.
        """
        ...


@runtime_checkable
class Exchange(OrderAnchor, AccountAnchor, Protocol):
    """A thin venue adapter: translate, and emit raw facts (ADR-0015).

    Owns no saga. ``place`` emits ``ExecutionReport``s on the bus rather than
    returning them, so the ``ExecutionManager`` drives the FSM off venue facts.

    An adapter implements the whole seam. A component below the runner takes only
    the anchor it reads. A new member that answers by cloid goes on
    ``OrderAnchor``, and one that answers for the account goes on
    ``AccountAnchor``. Only what answers for the venue itself goes here.
    ``tests/domain/test_protocols.py`` checks this.

    The runner drives the lifecycle in order (ADR-0024): ``start`` at step 4,
    ``run`` in the ``TaskGroup``, and ``stop`` behind the feed and the reconcile
    cadences.
    """

    async def start(self) -> None:
        """Connect the adapter to its venue (ADR-0024 step 4).

        It runs after the bus is up and **before** the startup barrier, so a
        refusal here comes before every order. A refusal is an
        ``InvariantViolation``: the engine faults and exits non-zero.

        The adapter tells refusal from failure (ADR-0044 §6, ADR-0046 §3). A
        venue that *disagrees* with the config refuses at once and is never
        retried. A transient fault, such as a rate limit, is retried with backoff
        inside ``startup_reconciliation_timeout``, and then refuses.

        **This call must not hang.** The runner neither retries nor bounds it.
        If it hangs, the engine waits forever and never faults, and only a stop
        ends it (#614). So the adapter owns a timeout on every blocking venue
        call, and the composition root must hand it the budget.

        That budget is a value, not one shared window. The barrier opens a fresh
        one after this returns. So a boot can spend up to two of them before it
        reaches ``FAULTED``, plus each loop's last backoff.
        """
        ...

    async def run(self) -> None:
        """The adapter's supervised long-lived half, the peer of
        ``MarketFeed.run()`` (ADR-0024).

        Put every long-lived loop here. The runner supervises this in its
        ``TaskGroup``, so an exception faults the engine. A loop spawned any
        other way **dies alone while the engine runs on** (#226). ``start()``
        cannot hold the loop, because it must return before the barrier runs.

        **Returning immediately is fine** for an adapter that runs no loop. Both
        venues run funding here (ADR-0037). ``HyperliquidExchange`` ingests the
        payments the venue reports, and ``PaperExchange`` generates them.

        **It starts after the barrier clears**, so nothing it does acts on a book
        still being proved. On a live clock, paper funding boundaries that pass
        during the barrier are skipped, not settled.

        The runner cancels it as part of the ``stop`` step, ahead of the bus
        drain, and waits for it. Let ``CancelledError`` through, and publish
        nothing after it, or the drain may never finish (#277).
        ``tests/_support/lifecycle_contract.py`` checks this.
        """
        ...

    async def stop(self) -> None:
        """Release whatever ``start()`` connected (ADR-0024 reverse shutdown).

        It runs after the feed and the reconcile cadences end, so nothing still
        reads through the adapter. It runs before the bus drain, because a loop
        that outlived this call could keep the drain from finishing.

        **Leave ``place`` and ``cancel`` answerable** until the drain behind this
        call is done. On Kafka, the drain can still deliver a tick to a strategy,
        and its ``Signal`` still reaches the ``ExecutionManager``. Refuse cleanly
        on a released link, and never hang.

        **Safe on an adapter that never started.** A faulted teardown calls this
        even when ``start()`` refused or never ran. Release only what exists.

        **Idempotent.** A faulted teardown runs its steps again from the top, so
        the second call must be a no-op, not a failure.
        """
        ...

    def account_spec(self) -> AccountSpec:
        """The venue's static declarations about the account this process trades
        (ADR-0038): its qualified identity, its netting, and on paper the
        operator's opening cash. Read during composition, never on a hot path."""
        ...

    def instrument_specs(self) -> Mapping[str, InstrumentSpec]:
        """The per-symbol ``InstrumentSpec``s this venue owns (ADR-0031). They come
        from config on paper and from the meta endpoint on Hyperliquid. Read
        during composition, never per order.

        **Every traded symbol must be here.** ``start()`` refuses a boot where one
        is missing, because nothing would bound its leverage (ADR-0044 §9). A
        venue may publish more than is traded, never less."""
        ...


@runtime_checkable
class PreTradeGuard(Protocol):
    """The pre-trade check the ``ExecutionManager`` runs before any send
    (ADR-0017): check, quantize, verdict. It holds no portfolio risk.

    ``RealGuard`` enforces the rules and ``NoopGuard`` lets everything through.
    Users may plug in their own.
    """

    def check(self, signal: PlaceSignal, reading: PreTradeReading) -> GuardDecision:
        """Verdict on ``signal``: approve with quantized values, or ``DENIED``.

        ``reading`` is the account state for the signal's symbol and side, taken
        just before this call. The guard holds no read-model of its own, so this
        is the only account state it sees (ADR-0051).

        ``DENIED`` means never sent and safe to recreate (ADR-0010). Examples are
        a size that rounds to zero, an order below the min notional, and a
        tripped kill switch. Approval carries the quantized ``quantity`` and
        ``price`` the order is placed at.

        A symbol with no ``InstrumentSpec`` raises ``InvariantViolation``
        (ADR-0031, ADR-0014). The guard cannot quantize it and must not send it
        unquantized. ``Exchange.start()`` already refuses a traded symbol with no
        spec, so this catches a signal for a symbol no strategy declared."""
        ...

    def trip_kill_switch(self, reason: str) -> None:
        """Halt new strategy orders globally and durably (ADR-0026).

        While tripped, ``check`` returns ``DENIED`` for every strategy order,
        reduce-only included. The halt must not deny a flatten order, because
        flatten is the operator's exit (ADR-0053, ADR-0054). Resting ``LIVE``
        orders are untouched. The halt is persisted, so it outlives a crash."""
        ...

    def reset_kill_switch(self) -> None:
        """Clear the halt and re-enable placement (ADR-0026). Nothing else lifts a
        tripped kill switch, and a crash never does."""
        ...

    @property
    def kill_switch_tripped(self) -> bool:
        """Whether the kill switch is currently tripped."""
        ...
