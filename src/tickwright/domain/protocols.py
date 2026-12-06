"""The seam Protocols — the swappable boundaries of the engine (ADR-0015).

These are structural contracts: an adapter satisfies a seam by shape, never by
inheritance, so ``domain`` stays a pure leaf that every impl compiles against
without importing anything back. Each Protocol is deliberately minimal for this
tracer slice; later slices widen them (``Exchange.cancel``/``fetch_*``,
``Clock`` timers, strategy snapshots) as their behaviors land.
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
    """Publish/subscribe transport (ADR-0023). Pub/sub only — no query surface.

    Lifecycle rides the seam because the runner starts and stops the bus in
    its ordered sequence (ADR-0024): in-memory both verbs are no-ops; Kafka
    connects on ``start`` and flushes/commits on ``close``.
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
        """Return once every event published so far — including events handlers
        published while draining — has been delivered (ADR-0024's shutdown
        drain). In-memory: no-op, ``publish`` already drained; Kafka: wait for
        this process's produced records to be dispatched and committed.

        Safe on a second call, like the ``close`` below: a teardown step behind
        this one that raises faults the run, and the best-effort pass re-walks
        the whole membership from the top (ADR-0024)."""
        ...

    async def close(self) -> None:
        """Stop delivering and flush anything buffered; safe on a never-started
        bus, and safe on a second call — the faulted teardown re-walks the whole
        membership, this step included (ADR-0024)."""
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
        """Park until the clock crosses ``ts_ns`` — a pure waiter (ADR-0033).

        Never advances time itself: under ``ManualClock`` it wakes only when a
        producer (``advance_to``) drives virtual time across the target, so a
        periodic cadence paces off feed-driven virtual time without racing the
        feed backward or busy-spinning.
        """
        ...


@runtime_checkable
class ReplayClock(Clock, Protocol):
    """A ``Clock`` whose virtual time a deterministic producer drives forward.

    ``ReplayFeed`` advances the clock to each row's ``ts_event`` before publishing
    (ADR-0027). Declaring the capability here — not on the concrete ``ManualClock``
    — lets the feed depend on ``domain`` alone, keeping the no-adapter-imports-an-
    adapter boundary intact (ADR-0032). ``LiveClock`` implements only ``Clock``.
    """

    def advance_to(self, ts_ns: int) -> None:
        """Advance virtual time to ``ts_ns`` (never backward)."""
        ...


@runtime_checkable
class MarketFeed(Protocol):
    """Produces ``MarketTick`` **and ``MarkTick``** events for configured symbols
    (ADR-0015/0039).

    Two streams, and the second is an obligation rather than an option: a symbol
    this feed trades is a symbol it must also mark. The mark is market data and
    enters here — never off a reconcile pull — so a feed publishing trades alone
    leaves ``PortfolioProjection`` with no valuation input at all, and every
    ``unrealized_pnl``, ``notional`` and ``equity`` for those symbols reads
    ``None`` forever with nothing raised anywhere to say so.

    *How* a mark is arrived at is the adapter's own and differs per deployment by
    design (ADR-0039): ``ReplayFeed`` derives the last-trade proxy, and
    ``HyperliquidFeed`` reads the venue's ``ctx.markPx``. Only the obligation is
    shared — and it is executable rather than prose, stated once in
    ``tests/_support/feed_contract.py`` and answered by both adapter suites,
    because a feed that omitted the mark would otherwise satisfy this Protocol,
    type-check, run, and pass a suite of its own.
    """

    def add_symbols(self, symbols: Iterable[str]) -> None:
        """Also produce ticks for ``symbols``. Called before ``start()``.

        Flatten must price every held symbol, including one the operator never
        configured (ADR-0059). A feed whose source decides its own symbols, as a
        replay file does, does nothing here.
        """
        ...

    async def start(self) -> None:
        """Reach the venue and return — never the producing loop itself.

        The runner runs this as a task at ADR-0024 step 7 and creates ``run()``'s
        task only once it returns, so it **must return**: it is the one instant
        at which an unreachable feed can fail the boot. A ``start()`` that was
        the loop folded a refused first connect into an infinite backoff inside
        the supervised task, and the engine reached ``RUNNING`` with a feed that
        had never connected and nothing anywhere saying so.

        Returning at once is a legitimate implementation rather than an
        omission, and ``ReplayFeed`` is it: a file has nothing to reach. Put a
        timeout on any blocking venue call made here — the runner neither
        retries nor bounds this call.

        A stop during the connect cancels it (#604). It must let that
        cancellation through. Otherwise the teardown waits on it until
        ``shutdown_timeout`` faults the run.
        """
        ...

    async def run(self) -> None:
        """Produce ticks until stopped: the supervised long-lived half.

        The peer of ``Exchange.run()``, one seam over, and supervised the same
        way — the runner task-creates it in its ``TaskGroup``, so a failure here
        aborts the group and faults the engine at the moment it happens. A loop
        spawned for yourself in ``start()`` would have no fault channel at all.

        Ending on its own ends the task, not the run: ``ReplayFeed`` returns at
        end-of-file and the engine keeps going until told to stop.

        The runner ends it by cancelling the task and waiting it out (#277).
        Let the cancel through: ``CancelledError`` is the ordinary end of this
        loop, and nothing of yours may publish once it has passed. That is what
        the ``bus.drain`` behind the wait relies on. Returning earlier, on the
        ``stop()`` alone, is welcome and not required. The clause is executable
        in ``tests/_support/lifecycle_contract.py``, and ``Exchange.run()``
        owes the same one.
        """
        ...

    async def stop(self) -> None:
        """Release the venue. A request to ``run()``, not a proof it has ended.

        Returning here does not have to mean the loop has stopped publishing.
        The runner does not read it that way: it cancels ``run()``'s task and
        waits for it right after, and that wait is the proof (#277). A live
        feed closes its socket here, which its loop returns on. A replay holds
        nothing and does nothing.

        The first step of the runner's one teardown membership, so it inherits
        that membership's property (ADR-0024, and ``Engine._teardown_steps``):
        the faulted pass re-walks from the top, so a graceful step that raises
        behind this one drives it a second time. Idempotent; safe on a feed
        that never started."""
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

        Called by the engine at startup with the saga store's high-water mark
        plus one (ADR-0016) — never derived from the snapshot, so a stale
        snapshot can never reuse a consumed ``signal_id``."""
        ...

    def snapshot(self) -> bytes:
        """This strategy's state *content* as opaque bytes (ADR-0016).

        The engine persists them per ``strategy_id`` — the strategy owns what
        they mean, never where they live. Keep state minimal and
        reconstructible; seq-safety never depends on it.

        Called once at start and after every ``on_tick``, ``on_wake`` and
        ``on_order_event``. The bytes are compared to the last save, so a
        state that did not move must return the same bytes. A raise here
        faults the engine, since a strategy that cannot be persisted cannot
        recover from a crash."""
        ...

    def restore(self, data: bytes) -> None:
        """Rebuild state content from bytes a prior ``snapshot()`` returned.

        Raising here is *not* fatal: the engine logs
        ``strategy.snapshot_incompatible`` and the strategy starts fresh
        (ADR-0016 — a strategy whose code changed shape between runs must not
        fault the engine)."""
        ...


@runtime_checkable
class Portfolio(Protocol):
    """The pull-state read seam a ``Strategy`` queries for its own economics
    (ADR-0041). Reads are **method calls, never a PnL subscription** (ADR-0004).

    Deliberately four synchronous methods returning frozen ``domain`` value
    snapshots: every field of one view comes from a single read of the
    projection or the order ``Cache``, so two quantities in one view can never straddle a fill, and a
    synchronous read has no ``await`` point, so two reads inside one handler
    cannot either.

    The facade a strategy holds is **already scoped to its ``strategy_id``** by
    the composition root, which is why no method takes a strategy, venue,
    account or currency argument — the account is ambient (one per process,
    ADR-0038) and the reserved unattributed partition is structurally
    unreachable through it (ADR-0041 §5).

    This Protocol exists for **dependency direction**, not swappability: a
    ``domain`` strategy must compile against a ``domain`` seam rather than
    import ``engine``. There is one implementation by decision, and telemetry,
    the CLI and reconciliation read the ``engine`` concrete instead (ADR-0041 §8).
    """

    def position(self, symbol: str) -> PositionView | None:
        """This strategy's position in ``symbol``, or ``None`` if it never
        traded it. A **flat-with-history** record is not ``None``: it reads
        ``size = 0`` with its realized PnL retained (ADR-0041 §3)."""
        ...

    def open_positions(self) -> tuple[PositionView, ...]:
        """Every partition of this strategy still holding exposure — flat
        records are excluded, which is the whole distinction from
        ``position()`` returning one."""
        ...

    def account(self) -> AccountView:
        """The account-wide shared pool, **not** filtered to this strategy:
        collateral is one pool, and reporting a scoped slice of it would be a
        fiction (ADR-0041 §2)."""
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
    The write the crash-safety argument rests on (ADR-0008).

    Deliberately synchronous: a checkpoint is one atomic step of a handler —
    ``apply`` then persist with no yield point in between — so no other
    handler can ever observe a saga whose memory and durable states disagree.
    Throughput is explicitly not a goal; readable recovery is.

    **Every member either reaches durable storage or raises
    ``InvariantViolation``** (ADR-0019) — one contract for the seam rather than
    one per method, and a backend's own exception type is never part of it. That
    widens ADR-0014, which names a failed checkpoint *write*; reads are covered
    too, so a store call can move under the containment net later without its
    failure mode changing shape. The
    type is load-bearing, not decorative: ``InvariantViolation`` is what pierces
    the engine's strategy-containment net and faults the run (ADR-0024), so a
    driver exception crossing here would be filed as a caller's bug and survived,
    while the process silently loses the ability to make its state durable.
    ``close()`` is the deliberate exception: teardown that fails is a leaked
    resource the runner already records, not a durability claim that proved false.

    ``checkpoint_ledger`` is the one method that knows about three aggregates at
    once, which the rest of this Protocol's one-method-per-aggregate shape does
    not. That coupling is the price of the atomicity guarantee (ADR-0043 §4),
    paid deliberately: an explicit ``transaction()`` scope on this seam was
    rejected because it cannot be built by wrapping the narrow methods, and
    ``sqlite3``'s connection context manager does not nest — an inner ``with``
    commits, so an outer failure would leave the inner writes durable on the
    default backend.
    """

    def checkpoint(self, order: Order, *, ts_ns: int) -> None:
        """Durably record ``order``'s full saga state as of ``ts_ns``."""
        ...

    def get_order(self, cloid: str) -> Order | None:
        """Rebuild the checkpointed saga for ``cloid``, or ``None`` if unknown."""
        ...

    def all_orders(self) -> list[Order]:
        """Rebuild every checkpointed saga, finished ones included. The boot no
        longer reads this, because it grows with history (issue #728)."""
        ...

    def open_orders(self) -> list[Order]:
        """Rebuild every saga not yet in a terminal state. The ``Cache`` loads
        these at boot and leaves the finished history here (issue #728)."""
        ...

    def save_strategy_snapshot(self, strategy_id: str, data: bytes, *, ts_ns: int) -> None:
        """Durably record ``strategy_id``'s opaque state bytes (ADR-0016).

        The engine persists what ``Strategy.snapshot()`` returned — content is
        the strategy's business, durability is ours. Latest snapshot wins; the
        same synchronous, no-yield discipline as ``checkpoint``."""
        ...

    def load_strategy_snapshot(self, strategy_id: str) -> bytes | None:
        """The last persisted snapshot for ``strategy_id``, or ``None`` if never
        saved — the read the engine restores from at startup (ADR-0016)."""
        ...

    def save_kill_switch(self, *, tripped: bool, reason: str | None, ts_ns: int) -> None:
        """Durably record the global kill-switch state (ADR-0026).

        Sticky by design: a tripped halt must outlive the process that set it,
        so the flag is persisted here and restored before the feed starts. The
        same synchronous, no-yield discipline as ``checkpoint``."""
        ...

    def load_kill_switch(self) -> "KillSwitchState | None":
        """The persisted kill-switch state, or ``None`` if never written — the
        read the guard restores from on startup (ADR-0026). ``None`` means never
        tripped; a restored ``tripped`` halt is cleared only by an explicit
        reset."""
        ...

    def raise_seq(self, strategy_id: str, seq: int) -> None:
        """Durably raise ``strategy_id``'s seq record to ``seq`` (ADR-0055).

        It keeps the higher of the stored seq and ``seq``, so it never goes
        down. ``SignalEmitter`` writes every seq here before it publishes, so a
        restart never reuses one, even for a signal the crash left unhandled."""
        ...

    def seq_records(self) -> dict[str, int]:
        """Every strategy's seq record, as ``raise_seq`` left it (ADR-0055).
        ``seq_high_water`` already counts it."""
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

        The strategies and the operator's emitter start their counters here. It
        builds no ``Order``, because the history can be large (issue #728)."""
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

        **One transaction across every aggregate handed to it.** A fill mutates
        the order row and the ledger together, and either ordering as two
        transactions is unsound — checkpoint-first loses the fill from the
        ledger on a crash, ledger-first double-counts it (ADR-0043 §4). On paper
        that never heals: the in-process venue holds no position state, so the
        store is the sole authority. A write the backend cannot make durable
        raises ``InvariantViolation`` rather than running on."""
        ...

    def all_positions(self) -> list[Position]:
        """Every persisted partition — the ledger's recovery mass-read.

        The reserved unattributed partition comes back **unfiltered**
        (ADR-0043 §9): ADR-0034's Σ-invariant — Σ per-strategy signed size =
        account net = venue size — holds by construction only if the partition
        is restored with everything else, so filtering belongs at the
        ``Portfolio`` seam and never in the store."""
        ...

    def has_orders(self) -> bool:
        """Whether any saga history exists at all (ADR-0043 §9).

        A member of its own rather than a reuse of ``all_orders()``: the startup
        refusal asks this **before** ``cache.rebuild()``, and answering an
        existence question with the mass-read would deserialize every saga in
        the store twice on every start, on the recovery path. The ``bool`` also
        keeps the check honest about what it is entitled to know — nothing about
        the orders themselves, which belong to the ``Cache``'s recovery."""
        ...

    def funding_mark(self, symbol: str) -> int | None:
        """The last funding boundary applied to ``symbol``, or ``None`` if none
        ever was (ADR-0043 §5.2).

        The ledger's one durable idempotency record, keyed by ``symbol``
        because that is the grain of the key it is half of: ADR-0037 dedupes on
        ``(account, symbol, boundary_ts)`` with the account ambient. ``None`` is
        row absence, and it admits any boundary — nothing has been applied to
        contradict it. The advance rides ``checkpoint_ledger`` rather than a
        write of its own, so it lands in the same transaction as the funding
        line it guards: **the only write that may advance the mark is the one
        that applies the accrual.**"""
        ...

    def load_account(self) -> Account | None:
        """The persisted account, or ``None`` if the ledger was never opened.

        ``None`` is load-bearing rather than defensive (ADR-0043 §9): it is a
        live first run, it is the paper seed-genesis case, and combined with a
        non-empty ``orders`` table it is the paper-path startup refusal."""
        ...

    def history(self, cloid: str) -> list[tuple[OrderState, int]]:
        """``cloid``'s durable transition trail: one ``(state, ts_ns)`` per
        checkpoint (ADR-0008's checkpoint points).

        Declared here despite no production caller, because the trail is what the
        engine's own tests assert a saga *did* — the observation port for
        "checkpointed once, at this state" — and a seam that disclaims its test
        surface is a seam a conforming implementation cannot actually be swapped
        into. Recovery still rebuilds from the current record alone; this is the
        audit half, and audit is a real audience, not an accident."""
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
        """Release the store's underlying resources — the final step of the
        engine's reverse shutdown (ADR-0024). Idempotent; every checkpoint
        already committed durably, so closing loses nothing."""
        ...


@runtime_checkable
class OrderAnchor(Protocol):
    """The venue seen **by cloid** — the seam the order grain reads (ADR-0011).

    One of the two halves ``Exchange`` composes, and the split is by *anchor*
    rather than by shape: ADR-0034 runs two reconciliation cycles on two
    anchors, and each one's collaborators differ. Everything here is keyed by
    the ``cloid`` the engine minted (ADR-0006) — a placement carries it, a
    cancel and a read take it — so a caller of this seam needs to know what a
    ``cloid`` is and needs to know nothing about an account. One exception: a
    cancel also takes an ``ExternalOrderRef``, an order the engine did not
    place. It has no cloid, so it goes by its oid (ADR-0052, ADR-0055).

    Declared separately because two engine components use it: the
    ``ExecutionManager`` places and cancels, and the ``Reconciler`` reads back
    and cancels a stray order (ADR-0063). Both are constructed against this
    rather than the composite, so what each must know is what it uses, and a
    double standing in for the venue in their suites implements three members
    rather than ten. The ``Reconciler`` also takes the ``AccountAnchor``, for
    one read only: the open-order list.

    Commands and a query together, against the instinct to split them: the
    reconciler exists precisely because a placement's outcome is learned by
    reading it back, so the send and the read-back are one anchor's two halves
    and a caller holding one without the other could not close the loop.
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
        """Venue truth for the order ``ref`` names — the reconciler's query-shaped
        direct read (ADR-0004), never a bus message. A successful read always
        returns a view, even an empty one; a read that *failed* returns a
        ``VenueReadFailure`` and never a view, which is ADR-0011 inv 1 in the
        return type.

        The ref carries more than the cloid because the venue can drop the order
        record while it still holds the fills. The oid and ack time on the ref
        are what a venue reads its fill history by then (ADR-0011 inv 2).

        The stray check may set ``listed_oid`` on the ref, for a saga with no
        oid. The ``OrderRef`` docstring says how to read it (ADR-0063, #652).

        The failure carries **which way** it failed, and the caller acts on the
        difference: the reconciler drives a worklist, so it must know whether
        the venue answered at all before deciding whether one order's failure
        should cost the orders behind it (ADR-0049). The reconciler reads
        ``AccountAnchor.fetch_open_orders`` the same way (ADR-0063).
        ``AccountAnchor.fetch_account_state`` reads a single grain and collapses
        the two."""
        ...


@runtime_checkable
class AccountAnchor(Protocol):
    """The venue seen **by account** — the seam the account grain reads
    (ADR-0034), and the peer of ``OrderAnchor`` one grain up.

    The name is the cycle's own: ``LedgerReconciliation`` calls
    ``fetch_account_state`` *the anchor*, because one snapshot carries every
    symbol and is the whole of a cycle's venue cost. ``verify_account_mode`` is
    on it rather than beside it for the same reason it exists — it says whether
    that snapshot's account-grain figures still mean what they meant at boot
    (ADR-0046 §4), so it is a property of this anchor and of nothing else.

    **One live-only caller for the account cycle**, and that is the point: the cycle is
    live-only (paper has no second account to compare against), and this is the
    only seam it holds. Separating it is what lets that be visible — the class
    that writes a venue number to disk declares the two members it reads and no
    ability to place an order, which is a claim its constructor now makes and
    its docstring used to have to.

    Operator cancel all and flatten are two more callers, on both paths. They read
    ``fetch_open_orders`` and ``fetch_positions``, which answer for the whole
    account (ADR-0052, ADR-0054). The ``Reconciler`` is a fourth, on both paths.
    It reads ``fetch_open_orders`` on each open-order pass to find a stray order
    (ADR-0063).

    The two account-cycle members are answered by **both** adapters even so. The account cycle is
    constructed on every path and scheduled on one (``engine/runner.py``), so
    paper implements this seam and answers it permanently — ``None`` and
    ``VERIFIED`` — rather than being withheld from it. A seam an adapter may
    fail to satisfy would push the live/paper split into the runner as an
    unwrappable ``None``, which is the shape that decision already rejected.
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
        """Venue truth for the account — the reconcile's account-grain pull, the
        exact peer of ``OrderAnchor.fetch_order`` one grain down (ADR-0004): a
        query-shaped direct read, never a bus message.

        ``None`` means **no venue truth to compare against**, never "flat"
        (ADR-0011 inv 1 in the return type). The reconcile freezes on it and
        heals nothing — anything else would let an unanswered read pass for an
        empty book and correct a restored ledger down to it, which is the
        fabricated flat ADR-0034 forbids.

        The two paths reach that ``None`` differently and the contract is the
        same either way. On live it is a **failed read** — an outage, a timeout,
        or a response the adapter cannot parse. On paper it is the **permanent
        answer**: that venue holds resting orders, fill reports and the latest
        tick, and no position, cash or equity state at all, so it has no account
        truth to report rather than none to report *yet*.
        """
        ...

    async def verify_account_mode(self) -> AccountModeVerdict:
        """Whether the account is still in a mode whose ``fetch_account_state``
        numbers may be healed toward (ADR-0046 §4).

        The **second** query-shaped read on this anchor, and the account cycle's
        guard on the one path that writes a venue number to disk: ADR-0034 heals
        Tier-1 *toward* the venue, so a mode switched since boot would write the
        perps sub-ledger's smaller ``accountValue`` into ``cash`` and ADR-0043
        would persist it.

        A member rather than the engine reading the venue's gate directly, and
        that is a layering fact rather than a preference: the caller is
        engine-internal and ``engine`` may not import ``venues`` (ADR-0032),
        while the accepted literals are venue knowledge that may not move to
        ``domain`` (ADR-0031). So the venue answers the **verdict** and keeps
        the vocabulary — one module owning the mode on both the boot path and
        this one.

        Called **only when there is a cash heal to make** (ADR-0046 §4 rejects a
        per-cycle read on request weight: ``userAbstraction`` is weight 20
        against ``clearinghouseState``'s 2), so an implementation may treat this
        as rare rather than a hot path. That rule is the one clause of this
        seam the type cannot carry, which is why it is stated at the caller too.

        The two paths differ in whether there is anything to verify. On live it
        is one unsigned read against the allowlist the boot gate refuses on, and
        it never retries: there is no boot budget in flight, and the next
        cadence deadline asks again. On paper it is a **permanent**
        ``VERIFIED`` — that venue has no account abstraction to be in the wrong
        mode, and no venue number for a heal to move toward, so there is nothing
        to check rather than nothing to check *yet*.
        """
        ...


@runtime_checkable
class Exchange(OrderAnchor, AccountAnchor, Protocol):
    """A thin venue boundary adapter (ADR-0015): translate and emit raw facts.

    Owns no saga. ``place`` emits ``ExecutionReport``s on the bus rather than
    returning them, so the ``ExecutionManager`` drives the FSM off venue facts.

    **Composed of its two anchors**, and what it adds is the venue's own: the
    lifecycle and the two static declarations. An adapter satisfies this whole
    seam — there are two of them and each is a whole venue — but the engine
    components below the runner are constructed against the anchor each reads,
    so no component is obliged to know a grain it never touches. The runner
    holds the composite because it is the one thing that hands the anchors out.

    Nothing here is a third anchor: a member that answers *by cloid* belongs on
    ``OrderAnchor`` and one that answers *for the account* on ``AccountAnchor``,
    and only what answers for the **venue** — its life, its identity, its
    instruments — is declared here. That is the rule a member added later has to
    be placed against, and ``tests/domain/test_protocols.py`` is where it holds.

    Lifecycle rides the seam because the runner drives it in its ordered
    sequence (ADR-0024): ``start`` at step 4, ``run`` supervised for the life of
    the ``TaskGroup``, ``stop`` behind the feed and the reconcile cadences. The
    three are declared together and read as one.
    """

    async def start(self) -> None:
        """Connect the adapter to its venue (ADR-0024 step 4).

        The *connect* half the runner's step 4 has always named, run after the
        bus is up and **before** the startup barrier — so any refusal raised
        here precedes every order, and the barrier observes an already-aligned
        venue. A refusal is an ``InvariantViolation``: the engine faults and
        exits non-zero rather than trading against a venue it could not align.

        Refusal and failure are not the same answer, and the split is the
        adapter's to make (ADR-0024 barrier-failure policy, extended by
        ADR-0044 §6 / ADR-0046 §3): a venue that *disagrees* with this config
        refuses immediately and is never retried, while transient boot-window
        venue I/O — a blip, a rate-limit — is retried with backoff inside the
        ``startup_reconciliation_timeout`` budget before it becomes a refusal.
        The runner does not retry this call; raising is how you spend the last
        of that budget.

        That budget is **the adapter's to enforce, and only the adapter's**.
        The runner neither retries this call nor bounds it — the timeout it
        holds is applied to the barrier one step later, and nothing wraps this
        one — so **``start()`` must not hang**, the peer of the "never hanging"
        clause on ``stop()`` below. The asymmetry is deliberate but sharp: a
        teardown that cannot finish is bounded and faults non-zero
        (``shutdown_timeout``), whereas a *boot* wedged here has no bound.
        Since #614 a stop cancels the boot, so SIGINT or SIGTERM ends it.
        Without a stop, the engine waits forever and never faults. An adapter
        that makes a blocking venue call here owns a timeout on it; the
        composition root must hand it the budget to size that timeout with,
        since ``EngineConfig`` does not reach the adapter.

        What is handed down is that **value**, not one wall-clock window: this
        call is bounded by the budget and the barrier one step later opens a
        fresh one off its own ``timestamp_ns``. A venue that clears here late
        and then goes dark therefore reaches ``FAULTED`` after up to two of
        them, plus each loop's capped overshoot. So "one boot-time budget,
        never a second timeout" — how the adapters below word it — is a claim
        about the configured number, not about how long a boot may take. One
        shared deadline would have to be passed *into* this call, which is a
        change to this signature and nothing an adapter can arrange for itself.
        """
        ...

    async def run(self) -> None:
        """The adapter's supervised long-lived half — the peer of
        ``MarketFeed.run()``, one seam over (ADR-0024).

        It named ``MarketFeed.start()`` until #227, which was right while the
        feed's ``start()`` *was* its loop: the two seams now take the same three
        members meaning the same three things, so each member's peer is the one
        that shares its name.

        ``start()`` cannot be this. The runner awaits it inline at step 4 and it
        must **return** so the barrier can run at step 5, so a loop that lived
        there would either block the boot or be spawned into a task the runner
        does not supervise. This is that task, created inside the runner's
        ``TaskGroup`` beside the feed: an exception raised here cancels the
        group's siblings and faults the engine non-zero, exactly as one raised
        in a raw saga handler does. An adapter whose loop is spawned any other
        way has **no fault channel at all** — it dies alone while the engine runs
        on, which is the containment hole this member closes ([#226]).

        **Returning immediately is a legitimate implementation**, and the common
        one: an adapter that runs no loop of its own has nothing to supervise,
        and its task simply completes. ``HyperliquidExchange`` is that case —
        every request it makes is scoped to the call that made it — while
        ``PaperExchange`` runs ADR-0037's funding boundary generator here,
        because a venue that has nobody to ask for funding must settle it itself.

        **Started behind the barrier, not at step 4.** The ``TaskGroup`` opens
        once the start sequence has returned, so anything this produces is
        produced after reconciliation cleared — which is the same guarantee the
        feed has, and for the same reason: nothing this engine does may act on a
        venue it has not finished aligning. Under a virtual clock the instant is
        unobservable; under a live one, boundaries that elapse *during* the
        barrier are skipped rather than settled on a book still being proved.

        Cancelled by the runner as part of ``stop``'s slot in the reverse
        shutdown, ahead of the bus drain — so nothing this publishes can keep
        raising the drain's high-water mark. Cancellation is the ordinary end of
        this call and must not be caught. The runner waits the task out, and
        nothing of yours may publish once it has ended (#277). The clause is
        executable in ``tests/_support/lifecycle_contract.py``, the same one
        ``MarketFeed.run()`` answers.
        """
        ...

    async def stop(self) -> None:
        """Release whatever ``start()`` connected (ADR-0024 reverse shutdown).

        Driven once the feed is cut and the reconcile cadences are cancelled —
        so nothing is left to call ``fetch_order`` on a released adapter — and
        still ahead of the bus *drain*, because a loop of the adapter's own that
        outlived this call would keep publishing into that drain and keep
        raising its high-water mark, so the cascade never reaches quiescence.

        Ahead of the drain, though, is not ahead of the last caller: the drain
        dispatches the cascade it is waiting on, and the strategies are still
        subscribed behind it (they stop one step later, and stopping them only
        snapshots). So an in-flight tick can still reach a strategy, and its
        ``Signal`` still reaches the ``ExecutionManager``. **Leave ``place``
        and ``cancel`` answerable** — refusing cleanly on a released link, never
        hanging and never wedging the drain — until this call has returned *and*
        the drain behind it is done. Reachable on the Kafka bus, where dispatch
        runs in the poll loop; not on the in-memory bus, whose ``publish``
        already drained the cascade before the feed was cut.

        **Safe on an adapter that never started**, the peer of ``EventBus.close``
        above: the faulted teardown walks the same ordered membership as the
        graceful one, so a ``start()`` that *refused* — or that never ran at all,
        because an earlier step faulted first — is still followed by this call.
        Release what exists; never assume a successful ``start()`` preceded you.

        **Idempotent**, for the same reason read the other way: a graceful step
        that raises *behind* this one faults the run, and the best-effort pass
        re-walks the membership from the top — so the runner may drive this
        twice in one shutdown. The second call must be a no-op, not a failure.
        """
        ...

    def account_spec(self) -> AccountSpec:
        """The venue's static declarations about the account this process trades
        (ADR-0038): its qualified identity, its netting semantics, and — on
        paper — the operator's declared genesis collateral.

        A synchronous accessor and the exact peer of ``instrument_specs()``: the
        adapter is the one component that knows the venue, and this is read once
        during composition, never on a hot path."""
        ...

    def instrument_specs(self) -> Mapping[str, InstrumentSpec]:
        """The per-symbol ``InstrumentSpec``s this venue owns (ADR-0031).

        The adapter is the one component that knows the venue (config on paper,
        the meta endpoint on Hyperliquid); it authors the specs and exposes them
        here so the ``Engine`` can wire them into the venue-agnostic guard at
        startup. A synchronous accessor, not a bus message — it is read once
        during composition, not a per-order hot path.

        **Complete over the traded set**, not best-effort: ``start()`` refuses a
        boot in which any strategy-traded symbol is missing from this map
        (ADR-0044 §9 — its leverage would have no ``max_leverage`` to be bounded
        by). A venue may publish more than is traded, never less."""
        ...


@runtime_checkable
class PreTradeGuard(Protocol):
    """The thin pre-trade boundary the ``ExecutionManager`` runs before any send
    (ADR-0017): check → quantize → verdict. Not a RiskEngine — no portfolio
    risk.

    Two impls satisfy it: a ``RealGuard`` (min-notional, quantization, kill
    switch) and a ``NoopGuard`` passthrough. Users may plug their own — the
    Protocol-extensibility story.
    """

    def check(self, signal: PlaceSignal, reading: PreTradeReading) -> GuardDecision:
        """Verdict on ``signal``: approve with quantized values, or ``DENIED``.

        ``reading`` is the account state for the signal's symbol and side, taken
        just before this call. The guard holds no read-model of its own, so this
        is the only account state it sees (ADR-0051).

        Failure — a size that rounds to zero, a below-min-notional order, or a
        tripped kill switch — is ``DENIED`` (ADR-0010): never sent, safe to
        recreate. Approval carries the quantized ``quantity``/``price`` the order
        is actually placed at.

        The guard's specs are **mandatory**: a ``PlaceSignal`` for a symbol it has
        no ``InstrumentSpec`` for is a composition-root wiring bug (ADR-0031) and
        raises ``InvariantViolation`` (fail-fast, ADR-0014) — it cannot quantize
        without a spec, and must not send an unquantized order.

        That refusal is now a **backstop rather than the first line**: ADR-0044
        §9's leverage bound refuses ``Exchange.start()`` for any *traded* symbol
        the venue publishes no spec for, which is boot, ahead of the barrier and
        so ahead of any ``PlaceSignal``. What reaches here is therefore the
        narrower case the bound cannot see — a signal for a symbol outside the
        strategy-declared set the book was resolved over."""
        ...

    def trip_kill_switch(self, reason: str) -> None:
        """Halt new placements globally and durably (ADR-0026). Every subsequent
        ``check`` returns ``DENIED``; resting ``LIVE`` orders are untouched. The
        halt is persisted, so it outlives a crash."""
        ...

    def reset_kill_switch(self) -> None:
        """Clear the halt and re-enable placement (ADR-0026). The only way a
        tripped kill switch is lifted — a crash never un-halts it."""
        ...

    @property
    def kill_switch_tripped(self) -> bool:
        """Whether the kill switch is currently tripped."""
        ...
