"""The ``Engine`` host (ADR-0014/0024): ordered startup, supervision, shutdown.

The runner is where the lifecycle knowledge lives that would otherwise smear
across every component: the barrier-gated startup order (recover the ledger →
rebuild the order cache → bus → connect the exchange → subscribe engine
internals raw → reconciliation barrier → strategies pull-then-subscribe → feed
*last*), ``asyncio.TaskGroup``
supervision, and the reverse shutdown that converges with crash recovery —
final strategy snapshots, resting ``LIVE`` orders left alone, store closed last.

The Engine consumes seam Protocols only (ADR-0032): the composition root hands
it already-built concretes and it constructs its own internals (``Checkpointer``,
``ExecutionManager``, ``Reconciler``, ``StrategyHost``) from them — the two
read-models included, arriving as the one ``Checkpointer`` that holds them, so
the order cache and the ledger cannot be pointed at different stores and the
fill's write is one transaction by construction (ADR-0043 §4). Venue-sim
wiring that is not a seam — the paper exchange filling off the tick stream — the
paper adapter owns itself (it self-subscribes at construction, ADR-0012), so
neither the Engine nor the composition root carries a paper-specific tick line;
the Engine never knows a concrete.
"""

import asyncio
import signal
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import dataclass
from functools import partial

from tickwright.domain import (
    EMPTY_LEVERAGE_BOOK,
    OPERATOR,
    BootRefusal,
    Clock,
    ComponentState,
    EventBus,
    Exchange,
    ExecutionReport,
    FundingAccrual,
    InvariantViolation,
    LeverageBook,
    MarketFeed,
    MarkTick,
    Portfolio,
    PreTradeGuard,
    Signal,
    SignalEmitter,
    Store,
    StoreLockHeld,
    Strategy,
    duration_ns,
)
from tickwright.observability import NamedEvent, named_event
from tickwright.observability.correlation import bind_run_id

from .barrier import StartupBarrier
from .cadence import run_aligned, run_cadence
from .checkpoint import Checkpointer
from .execution import ExecutionManager
from .exit_run import ExitContext, ExitJob, ExitOutcome, ExitStatus
from .feed_handle import FeedHandle
from .guard import NoopGuard
from .ledger_reconcile import LedgerReconciliation, ValuationBand
from .mark_watch import CHECK_INTERVAL_SECONDS, MarkWatch
from .marks import LatestMarks
from .portfolio import PortfolioProjection
from .reconcile import ReconcileConfig, Reconciler
from .scoped_portfolio import ScopedPortfolio
from .strategy_host import StrategyHost


@dataclass(frozen=True, slots=True, kw_only=True)
class EngineConfig:
    """Lifecycle timing knobs (ADR-0024 defaults)."""

    startup_reconciliation_timeout_seconds: float = 60.0
    shutdown_timeout_seconds: float = 10.0
    tick_staleness_ns: int | None = None
    reconcile: ReconcileConfig = ReconcileConfig()
    """The reconcile cadences and windows (ADR-0011).

    Whole, not ``| None``. The runner paces its cadences off it, and the
    Hyperliquid adapter waits one open-order interval before it ends a shrunk
    order (ADR-0057). A ``None`` would need each of them to resolve the same
    default, and two copies can drift apart.
    """

    band: ValuationBand = ValuationBand()
    """The Tier-2 alert tolerance (ADR-0040 §6), the one knob its cycle owns.

    Whole, not ``| None``: an unconfigured run and a run configured to the
    defaults are the same run, so there is nothing for the ``None`` to mean.
    """

    run_id: str | None = None
    """The correlation id for this run (ADR-0020); ``None`` generates one."""

    mark_stale_after_seconds: float = 60.0
    """A traded symbol with no new mark for longer than this logs ``feed.mark_stale`` (#717).

    Its own term, not the guard's or the band's ``mark_max_age_seconds``. Those
    decide orders and alerts. This one only tells the operator the feed is quiet.
    """

    def __post_init__(self) -> None:
        # A bad timeout stops the boot, not the startup barrier or the teardown.
        for name in (
            "startup_reconciliation_timeout_seconds",
            "shutdown_timeout_seconds",
            "mark_stale_after_seconds",
        ):
            duration_ns(getattr(self, name), name=name)


def _first_leaf(exc: BaseException) -> BaseException:
    """The fault itself, out of the ``ExceptionGroup`` a ``TaskGroup`` wraps it in.

    A fault from the inline start sequence arrives raw. One from a supervised
    task arrives wrapped. So does one from step 6, which runs inside the group.
    ``engine.faulted`` names the fault the same way in both cases (#338). The
    group keeps only the first leaf: the first raw-handler exception is what
    aborted the group, and its siblings were cancelled.
    """
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return exc


class Engine:
    """The supervised host: ``run()`` drives the whole ADR-0024 lifecycle."""

    def __init__(
        self,
        *,
        bus: EventBus,
        clock: Clock,
        store: Store,
        exchange: Exchange,
        feed: MarketFeed,
        guard: PreTradeGuard | None = None,
        config: EngineConfig | None = None,
        leverage: LeverageBook = EMPTY_LEVERAGE_BOOK,
        exit_job: ExitJob | None = None,
        marks: LatestMarks | None = None,
    ) -> None:
        self._bus = bus
        # With a job this is a one-shot exit run (ADR-0052). It boots the same
        # way and runs the job in place of the strategies.
        self._exit_job = exit_job
        self._exit_outcome: ExitOutcome | None = None
        self._clock = clock
        self._store = store
        self._exchange = exchange
        self._feed = feed
        self._config = config if config is not None else EngineConfig()
        # Resolved here (not left to the ExecutionManager default) because the
        # runner also drives it from the operator signals below.
        self._guard = guard if guard is not None else NoopGuard()
        # The engine-internal components, built here from the injected seams —
        # the composition root knows the concretes, the Engine knows the wiring.
        # Both read-models come from one object built on the one ``store`` above,
        # so an Engine whose order cache and ledger write different stores is not
        # constructible and the fill's write is one transaction by construction
        # (ADR-0043 §4). Which account the ledger opens against is the venue's
        # own declaration, taken off the ``Exchange`` seam — and so is the
        # instrument universe the margin model values against, the exact peer
        # accessor beside it (ADR-0040 §4). Both are read here rather than
        # injected by the composition root, because the runner already holds the
        # ``Exchange`` and a second path for either would be a second thing that
        # could point the ledger at a venue the orders do not go to. The guard
        # takes its copy of the same universe from the root (ADR-0031), which is
        # the one placement where both sides are concrete.
        # The one view per process. The root hands the same one to a venue that
        # prices from the mark, so both read one mark (#714). The mark watch
        # reads it too, so it sees the marks the guard sees.
        self._marks = marks if marks is not None else LatestMarks()
        self._checkpointer = Checkpointer(
            spec=exchange.account_spec(),
            store=store,
            clock=clock,
            leverage=leverage,
            specs=exchange.instrument_specs(),
            marks=self._marks,
        )
        self._execution = ExecutionManager(
            bus=bus,
            exchange=exchange,
            checkpointer=self._checkpointer,
            guard=self._guard,
            exit_run=exit_job is not None,
            # Closed until the barrier clears. A Kafka backlog reaches the saga
            # during the barrier, and an order placed then would skip startup
            # reconciliation (issue #563).
            barrier_cleared=False,
        )
        # One config for both: the runner also paces the continuous cadences
        # off the same intervals below.
        self._reconcile_config = self._config.reconcile
        self._reconciler = Reconciler(
            bus=bus,
            clock=clock,
            exchange=exchange,
            account=exchange,
            cache=self._checkpointer.cache,
            config=self._reconcile_config,
        )
        # The account grain's own cycle (ADR-0034), constructed on every path
        # and *scheduled* on one: it is the live/paper split that is conditional,
        # not the object, so the predicate lives at the single place the split
        # is real — the cadence below — rather than turning this attribute
        # ``None`` and handing every later reader a second thing to unwrap.
        self._ledger_reconciler = LedgerReconciliation(
            exchange=exchange, checkpointer=self._checkpointer, band=self._config.band
        )
        self._host = StrategyHost(
            bus=bus,
            clock=clock,
            store=store,
            tick_staleness_ns=self._config.tick_staleness_ns,
        )
        self._state = ComponentState.READY
        self._fault: Exception | None = None
        self._stop_requested = asyncio.Event()
        self._stopped = asyncio.Event()
        # Set once the barrier has the account row open. Fill and funding
        # handlers wait on it. Before then the ledger write would refuse an
        # old record and fault the boot.
        self._account_open = asyncio.Event()
        self._feed_handle: FeedHandle | None = None
        self._feed_start_task: asyncio.Task[None] | None = None
        self._exchange_task: asyncio.Task[None] | None = None
        self._exit_task: asyncio.Task[None] | None = None
        self._cadence_tasks: list[asyncio.Task[None]] = []

    @property
    def state(self) -> ComponentState:
        return self._state

    @property
    def fault(self) -> Exception | None:
        """The exception that faulted the run, or ``None`` while it has not.

        ``run()`` returns the exit code (ADR-0024) and names the cause on the
        trail. Neither says *which* refusal a boot hit in a form code can act
        on, so the exception itself is kept here for whoever holds the engine.
        """
        return self._fault

    @property
    def portfolio(self) -> PortfolioProjection:
        """The accounting read-model, lent for reads by everything that is not a
        strategy — telemetry, the CLI, and the operator surfaces ADR-0041 §8
        points at the ``engine`` concrete rather than at the scoped seam.

        A strategy gets ``portfolio_for`` below instead: the ``Portfolio``
        Protocol takes no scope argument precisely because the facade is already
        bound to one, and handing a strategy this would hand it the reserved
        unattributed partition the facade exists to keep unreachable.
        """
        return self._checkpointer.portfolio

    def portfolio_for(self, strategy_id: str) -> Portfolio:
        """The scoped read-facade to hand ``strategy_id``'s constructor.

        The composition root still does the injecting (ADR-0041 §7) — a strategy
        receives its facade as an ``__init__`` argument, not from the engine and
        not through the ``Strategy`` Protocol — but it resolves the facade here,
        off the projection and the ``Cache`` the engine writes, rather than off
        copies of its own. Only the facade leaves: both concretes stay
        engine-internal.
        """
        return ScopedPortfolio(
            projection=self._checkpointer.portfolio,
            cache=self._checkpointer.cache,
            open_orders_readable=self._host.open_orders_readable,
            strategy_id=strategy_id,
        )

    def emitter_for(self, strategy_id: str) -> SignalEmitter:
        """The emitter to hand ``strategy_id``'s constructor.

        Built here so every strategy gets the same seq write path as the
        manager: the ``Checkpointer``, which writes the store (ADR-0016). A strategy that built
        its own could pass a recorder that writes nothing, and #442 would come
        back without a type error. The composition root still does the
        injecting, as with ``portfolio_for``.
        """
        return SignalEmitter(
            strategy_id=strategy_id,
            bus=self._bus,
            clock=self._clock,
            record_seq=self._checkpointer.raise_seq,
        )

    def register(self, strategy: Strategy, *, symbols: Iterable[str]) -> None:
        """Add ``strategy`` to the hosted set before ``run()`` (ADR-0018)."""
        self._host.register(strategy, symbols=symbols)

    async def run(self) -> int:
        """The supervised lifecycle: ordered startup, operation, graceful stop.

        Returns the process exit-code contract (ADR-0024). 0 is a graceful stop.
        1 is ``FAULTED``, the external supervisor's restart signal. 2 is a
        ``BootRefusal``, which a restart would repeat.

        An exit run returns the ADR-0060 codes instead. 0 means a final venue
        read confirmed the job done. 1 means it stopped partway. 2 means it
        never booted.
        """
        # Bind the run correlation first. Every record from here on, the engine's
        # and every component's, traces to this run. That includes a run that
        # never boots, whose only line may be the refusal below (ADR-0020).
        bind_run_id(self._config.run_id or f"run-{uuid.uuid4().hex[:12]}")
        # The store lock comes before anything that writes, ``recover()`` first
        # among them (ADR-0052). A refusal also skips the teardown, because its
        # ``host.stop`` snapshots strategies and this store is another engine's.
        try:
            holder = self._store.lock()
        except Exception as exc:
            return self._fault_before_boot(exc)
        if holder is not None:
            if self._exit_job is not None:
                return self._refuse_exit_run(
                    StoreLockHeld(holder.detail),
                    reason="lock_held",
                    store=holder.store,
                    holder=holder.detail,
                )
            return self._fault_before_boot(StoreLockHeld(holder.detail))
        # Before ``recover()``, because boot writes the account row the job checks.
        try:
            refusal = None if self._exit_job is None else self._exit_job.admit(self._store)
        except Exception as exc:
            return self._fault_before_boot(exc)
        if refusal is not None:
            return self._refuse_exit_run(
                refusal, reason="new_store", store=self._store.name, holder="none"
            )
        try:
            # Inside the ``try``, because a boot signal's trip is a store write
            # and a failed one must fault like any other (ADR-0024).
            self._install_signal_handlers()
            await self._boot_unless_stopped()
            async with asyncio.TaskGroup() as tg:
                # Built on both paths, because the teardown reads it.
                self._feed_handle = FeedHandle(
                    self._feed, tg, on_started=partial(self._watch_marks, tg)
                )
                self._finish_boot(tg, self._feed_handle)
                tg.create_task(self._stop_when_requested())
        except Exception as exc:
            # The first raw-handler exception aborted the TaskGroup and
            # cancelled its siblings (ADR-0024): fail fast, but leave a
            # readable trail and let waiters through before exiting non-zero.
            self._state = ComponentState.FAULTED
            self._fault = exc
            fault = _first_leaf(exc)
            named_event(NamedEvent.ENGINE_FAULTED, error=repr(fault))
            await self._run_best_effort_stop_hooks()
            self._stopped.set()
            # A boot refusal repeats on every restart, so 2 stops the supervisor
            # retrying it. Every other fault is 1, which a restart may fix.
            return self._finish_exit_run(2 if isinstance(fault, BootRefusal) else 1)
        finally:
            self._remove_signal_handlers()
        self._state = ComponentState.STOPPED
        self._stopped.set()
        if self._exit_job is None:
            named_event(NamedEvent.ENGINE_STOPPED)
            return 0
        # Only a final venue read that found nothing left makes it done. A signal
        # stops the job before it reports, so there is no outcome (ADR-0060).
        done = self._exit_outcome is not None and self._exit_outcome.status is ExitStatus.DONE
        return self._finish_exit_run(0 if done else 1)

    def _schedule_cadences(self, tg: asyncio.TaskGroup) -> None:
        """Start the reconcile cadences of a normal run."""
        # The continuous reconciliation cadences (ADR-0011/0024), paced
        # by virtual time (ADR-0033): they run for the life of the
        # TaskGroup and stop with the reverse shutdown below.
        # Add to the list, never replace it. The mark watch joins it when the
        # feed starts (#717). A replace that ran after that would drop the
        # watch, and the teardown would wait on it forever.
        self._cadence_tasks.extend(
            [
                tg.create_task(
                    run_cadence(
                        clock=self._clock,
                        interval_seconds=self._reconcile_config.inflight_interval_seconds,
                        cycle=self._reconciler.reconcile_inflight,
                    )
                ),
                tg.create_task(
                    run_cadence(
                        clock=self._clock,
                        interval_seconds=self._reconcile_config.open_order_interval_seconds,
                        cycle=self._reconciler.reconcile_open_orders,
                    )
                ),
            ]
        )
        # The account grain joins them on the **live path alone**
        # (ADR-0034): paper has no second account to compare the ledger
        # against, and `PaperExchange` answers this read `None` by
        # construction — the fail-closed value — so a cadence scheduled
        # there would freeze every cycle and report the default path as
        # an outage. The predicate is the venue's own declaration, the
        # same `declares_genesis` the startup checks read (ADR-0042 §6):
        # declared on paper, ingested on live. It is the
        # venue kind and not the row, which is what separates it from
        # the barrier's step one grain up — that one asks whether a
        # *read is owed* and a live restart answers no, while this asks
        # whether there is anything to reconcile against at all, and the
        # answer holds for every cycle of the run.
        if not self._exchange.account_spec().declares_genesis:
            self._cadence_tasks.append(
                tg.create_task(
                    run_cadence(
                        clock=self._clock,
                        interval_seconds=self._reconcile_config.account_interval_seconds,
                        cycle=self._ledger_reconciler.reconcile_account,
                    )
                )
            )
        # Strategy wake-ups pace on the same clock and stop with the same
        # cancel (ADR-0062). The host builds the Wake, so the runner only paces.
        self._cadence_tasks.extend(
            tg.create_task(run_aligned(clock=self._clock, interval_seconds=interval, cycle=wake))
            for interval, wake in self._host.wake_schedules()
        )

    def _watch_marks(self, tg: asyncio.TaskGroup, added: Collection[str]) -> None:
        """Watch the marks of every symbol the feed carries, once it has started."""
        # A quiet feed logs nothing of its own, so the engine watches the
        # marks (#717). It starts with the feed on both paths, because an exit
        # job only learns its symbols then. It joins the cadences, so the same
        # teardown cancels it.
        watch = MarkWatch(
            clock=self._clock,
            marks=self._marks,
            symbols={*self._host.symbols(), *added},
            stale_after_seconds=self._config.mark_stale_after_seconds,
        )
        self._cadence_tasks.append(
            tg.create_task(
                run_cadence(
                    clock=self._clock,
                    interval_seconds=CHECK_INTERVAL_SECONDS,
                    cycle=watch.check,
                )
            )
        )

    def _start_exchange_loop(self, tg: asyncio.TaskGroup) -> None:
        """Supervise the venue's own long-lived half in the run's task group."""
        # The venue's own long-lived half (ADR-0037's funding loop: paper
        # generates the payments and Hyperliquid ingests them),
        # supervised beside the cadences rather than
        # spawned by the adapter: an exception raised in it aborts this
        # group and faults the run at the refusal, which is the whole
        # of why the seam declares ``run`` separately from ``start``.
        # Awaiting it at step 4 instead is not available — that step
        # must return so the barrier can run — and a task the adapter
        # created for itself would have no fault channel at all.
        # An adapter with no loop returns here immediately and its task
        # simply completes; nothing downstream distinguishes the two.
        self._exchange_task = tg.create_task(self._exchange.run())

    @staticmethod
    async def _start_feed(feed: FeedHandle) -> None:
        """Connect the feed and supervise its loop. Always the last start step."""
        # The feed starts last (ADR-0024 step 7): the first tick is only
        # possible after the barrier cleared, so nothing places before
        # reconciliation completes. Replay end-of-file ends the task but
        # not the run — like the CLI, the engine stops only when told to.
        # The connect and the loop are both supervised, so a refused connect
        # faults the boot and a stop can cancel a slow one. ADR-0024 step 7's
        # amendments state why.
        await feed.start()

    async def _run_exit_job(self, job: ExitJob, feed: FeedHandle) -> None:
        """Run the job, keep its outcome, then ask for the usual stop."""
        # A signal can land after ``run`` made this task and before its first
        # turn. The job then never starts, so nothing reaches the venue (ADR-0060).
        if self._stop_requested.is_set():
            return
        # Built and seeded as the host does it for a strategy, so the operator's
        # seq cannot be reused after a restart (#442). The fold already holds
        # every seq a crashed life sent, because the emitter records each one
        # before its publish (ADR-0016).
        emitter = self.emitter_for(OPERATOR)
        emitter.set_next_seq(self._store.seq_high_water().get(OPERATOR, 0) + 1)
        context = ExitContext(
            account=self._exchange,
            cancel=self._execution.cancel_for_operator,
            emitter=emitter,
            checkpointer=self._checkpointer,
            guard=self._guard,
            bus=self._bus,
            clock=self._clock,
            feed=feed,
            reconciler=self._reconciler,
            pass_interval_seconds=self._reconcile_config.inflight_interval_seconds,
            open_window_seconds=self._reconcile_config.longest_open_window_seconds,
            # The same test as the account cadence: a venue that declares
            # genesis has no account truth to reconcile against. A pass here
            # holds back every close, so it never waits for a mark (#694).
            reconcile_account=(
                None
                if self._exchange.account_spec().declares_genesis
                else partial(self._ledger_reconciler.reconcile_account, wait_for_marks=False)
            ),
        )
        self._exit_outcome = await job.run(context)
        self._stop_requested.set()

    def _finish_exit_run(self, exit_code: int) -> int:
        """Emit the exit run's last event and return its code (ADR-0060).

        A normal run returns ``exit_code`` unchanged and emits nothing here.
        """
        if self._exit_job is None:
            return exit_code
        outcome = self._exit_outcome
        named_event(
            NamedEvent.EXIT_FINISHED,
            job=self._exit_job.name,
            # The code decides the word. A teardown can break after the job said
            # done, and this line must not then say done beside a code of 1.
            outcome=(ExitStatus.DONE if exit_code == 0 else ExitStatus.STOPPED).value,
            exit_code=exit_code,
            # Only the engine knows the job never returned (ADR-0060).
            left=outcome.left if outcome is not None else "unread",
        )
        return exit_code

    def _refuse_exit_run(
        self, refusal: InvariantViolation, *, reason: str, store: str, holder: str
    ) -> int:
        """Turn an exit run away from a store it must not touch (ADR-0060).

        Code 2 tells the operator nothing moved, so they can fix the cause and
        run the job again. A normal run faults on a held lock instead, so its
        supervisor retries.
        """
        self._state = ComponentState.FAULTED
        self._fault = refusal
        named_event(NamedEvent.EXIT_REFUSED, reason=reason, store=store, holder=holder)
        self._close_before_boot()
        return 2

    def _fault_before_boot(self, exc: Exception) -> int:
        """Fault with nothing started, so there is nothing to tear down."""
        self._state = ComponentState.FAULTED
        self._fault = exc
        named_event(NamedEvent.ENGINE_FAULTED, error=repr(exc))
        self._close_before_boot()
        # An exit run that never booted moved nothing at the venue (ADR-0060).
        return 1 if self._exit_job is None else 2

    def _close_before_boot(self) -> None:
        """Closing the store's own connection is the one step left, and it
        writes nothing."""
        try:
            self._store.close()
        except Exception as close_exc:
            named_event(
                NamedEvent.ENGINE_STOP_HOOK_FAILED, hook="store.close", error=repr(close_exc)
            )
        self._stopped.set()

    async def stop(self) -> None:
        """Request the graceful stop and wait for the reverse shutdown to finish."""
        self._stop_requested.set()
        await self._stopped.wait()

    # One handler per operator verb (ADR-0024): SIGINT/SIGTERM stop the run
    # gracefully; SIGUSR1/SIGUSR2 trip and reset the durable kill switch
    # (ADR-0026) without touching the run. SIGKILL is uncatchable by design —
    # crash-only recovery on the next boot.
    _SIGNAL_VERBS = (signal.SIGINT, signal.SIGTERM, signal.SIGUSR1, signal.SIGUSR2)

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        # The ``tickwright`` entry point blocks the kill switch signals until
        # here, so one sent during boot is still waiting (issue #615). The store
        # lock is held by now, so the trip is durable before boot goes on.
        early = signal.sigpending() & {signal.SIGUSR1, signal.SIGUSR2}
        # Written while the signal still waits. A failed write leaves it waiting,
        # so the entry point can still say the kill switch did not trip.
        if signal.SIGUSR1 in early:
            self._trip_kill_switch()
        elif signal.SIGUSR2 in early:
            self._guard.reset_kill_switch()
        # SIG_IGN discards a waiting signal, so the handlers below do not act on
        # it a second time.
        for sig in early:
            signal.signal(sig, signal.SIG_IGN)
        loop.add_signal_handler(signal.SIGINT, self._stop_requested.set)
        loop.add_signal_handler(signal.SIGTERM, self._stop_requested.set)
        loop.add_signal_handler(signal.SIGUSR1, self._trip_kill_switch)
        loop.add_signal_handler(signal.SIGUSR2, self._guard.reset_kill_switch)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGUSR1, signal.SIGUSR2})

    def _remove_signal_handlers(self) -> None:
        """Restore default dispositions so a stopped engine never holds the
        process's signal surface (and a test process gets its own back)."""
        loop = asyncio.get_running_loop()
        for sig in self._SIGNAL_VERBS:
            loop.remove_signal_handler(sig)

    def _trip_kill_switch(self) -> None:
        self._guard.trip_kill_switch("SIGUSR1: operator kill switch")

    async def _boot_unless_stopped(self) -> None:
        """Run the boot, but end it when a stop arrives first (#614).

        A boot can wait on a dark venue for a whole startup budget per step.
        Docker kills the engine 30 s after SIGTERM, so the stop cannot wait for
        that. A boot that ends early is like a crash at that point, which every
        boot step already survives. The next boot recovers from it.
        """
        boot = asyncio.create_task(self._start_sequence())
        stop = asyncio.create_task(self._stop_requested.wait())
        try:
            await asyncio.wait((boot, stop), return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
            boot.cancel()
            await asyncio.wait((boot,))
        # A fault in the boot still faults the run, even beside a stop.
        if not boot.cancelled():
            boot.result()

    async def _start_sequence(self) -> None:
        """ADR-0024 steps 2–5: everything before the feed that waits, in order."""
        # Restore both read-models from the durable record, ledger first — the
        # ordering is ADR-0043 §6/§10's and belongs to the ``Checkpointer``,
        # which is why the rule is stated there rather than reproduced here.
        # What this step still owns is *when* it runs: ahead of everything else,
        # so paper's genesis row is written long before ``host.start()`` lets a
        # strategy read a cash line.
        self._checkpointer.recover()
        # The saga hears signals before the bus starts. Kafka commits a record
        # that meets no handler, so an old signal polled in the gap before the
        # subscribe would be lost with no trace (issue #563). The saga denies
        # any order it hears before the barrier clears.
        self._bus.subscribe(Signal, self._execution.on_signal)
        # Fills subscribe early for the same reason. An old fill polled before
        # its handler is committed, and only reconcile could find it again
        # (issue #565). A fill writes the account row, so its handler waits
        # until the barrier has that row open. Kafka commits a record only
        # after its handler returns, so a crash while waiting loses nothing.
        # Engine-internal handlers subscribe raw (ADR-0024): any exception in
        # the saga path propagates to the TaskGroup and faults the engine.
        self._bus.subscribe(ExecutionReport, self._on_execution_report)
        # Funding is the one accounting input that arrives on the bus rather
        # than on the fill-apply path, because it has no carrier fill (ADR-0037).
        # It subscribes early and waits for the account row, as fills do. It
        # subscribes raw, and that containment holds only
        # because its live publisher is a supervised task: ``Exchange.run()``,
        # created in the TaskGroup below. A refused ledger write therefore
        # faults the engine and exits non-zero, rather than killing a generator
        # the adapter spawned for itself and leaving the run accruing nothing
        # behind a still-``RUNNING`` state (#226).
        self._bus.subscribe(FundingAccrual, self._on_funding_accrual)
        # The mark is the other input the ledger subscribes to. It moves no
        # money and reaches no store, so a refusal has nothing to leave half
        # done. It subscribes early too, so an old mark is not lost (issue #565).
        # The feed's bus already wrote the view at publish. This second write
        # covers a feed on a raw bus and a mark left in the Kafka backlog. It
        # never replaces a mark the feed published, which is newer (#714).
        self._bus.subscribe(MarkTick, self._on_mark_tick)
        # Start the bus (ADR-0024 step 3): in-memory a no-op; Kafka connects
        # the producer/consumer — before anything can publish. The handlers
        # above are the ones a Kafka backlog can reach, so they come first.
        await self._bus.start()
        # Connect the exchange (ADR-0024 step 4), after the bus so an adapter
        # that reports on it has somewhere to publish, and before the barrier
        # below so a refusal precedes any order and the barrier's own venue
        # reads observe an already-aligned venue.
        await self._exchange.start()
        # The hard gate: nothing places until every proof it holds has cleared.
        # The sequence is the ordering rule, and it lives here rather than inside
        # any step — lifecycle ordering is the runner's, and the barrier owns
        # only the retry-then-fault policy the steps share. Both steps are owned
        # by the component whose grain each one proves. The runner wraps the
        # first only to open the account gate below.
        #
        # The account row is materialised **before** the mass-rebuild (ADR-0043
        # §6). The rebuild emits synthetic fills, and every fill's write carries
        # the account row (§9). The ledger write refuses a row that is not open
        # (#565), so a rebuild that ran first would fault the boot.
        #
        # An old Kafka record would meet the same refusal, so fill and funding
        # handlers wait until the first step has the row open. Nothing may
        # publish and drain before that step, or the bus would wait on a
        # handler that waits on the barrier.
        await StartupBarrier(
            clock=self._clock,
            steps=(
                self._materialise_account,
                self._reconciler.reconcile_startup,
            ),
        ).run(timeout_seconds=self._config.startup_reconciliation_timeout_seconds)
        named_event(NamedEvent.ENGINE_BARRIER_CLEARED)

    def _finish_boot(self, tg: asyncio.TaskGroup, feed: FeedHandle) -> None:
        """ADR-0024 steps 6 and 7, and the one place boot decides on a stop.

        A stop that ended the boot early lands here too, with the barrier never
        cleared. Nothing here awaits, so no stop can land halfway through.
        """
        # A signal during boot means the operator changed their mind. Orders
        # stay closed, and nothing long-lived starts. Its strategies never
        # start, so only a Kafka backlog can still bring it a signal. That
        # signal is denied, and no order follows the stop. A run told to stop
        # never ran, so it goes from READY straight to STOPPED.
        if self._stop_requested.is_set():
            self._execution.stopped_during_boot()
            return
        self._execution.barrier_has_cleared()
        # An exit run starts no strategy, schedules no reconcile cadence and
        # starts no feed. So nothing but its job can place or cancel. The job
        # runs every reconcile pass itself, so two never overlap (ADR-0052).
        # The venue's own long-lived half runs either way. The mark watch
        # starts when the job starts the feed, and it only logs (#717).
        if self._exit_job is None:
            # Strategies after the barrier: restore snapshot, resume seq, subscribe.
            self._host.start()
        self._state = ComponentState.RUNNING
        if self._exit_job is None:
            self._schedule_cadences(tg)
        self._start_exchange_loop(tg)
        if self._exit_job is None:
            self._feed_start_task = tg.create_task(self._start_feed(feed))
        else:
            self._exit_task = tg.create_task(self._run_exit_job(self._exit_job, feed))

    async def _materialise_account(self) -> bool:
        """The barrier's first step, which also opens the account-row gate."""
        opened = await self._ledger_reconciler.materialise_account()
        if opened:
            self._account_open.set()
        return opened

    async def _on_execution_report(self, report: ExecutionReport) -> None:
        """Hand one report to the saga once the account row is open."""
        await self._account_open.wait()
        await self._execution.on_execution_report(report)

    async def _on_funding_accrual(self, accrual: FundingAccrual) -> None:
        """Apply one settled boundary to the ledger — the bus's only ledger entry.

        The adapting layer between an ``async`` subscriber and a synchronous
        write verb, and it is deliberately nothing more. The gate, the split and
        the single transaction all belong to the ``Checkpointer``, which owns
        every ordering a caller could invert; what this owns is the *wiring* —
        which event reaches which verb — which is the runner's, exactly as the
        two saga subscriptions above are.

        Synchronous inside, with no ``await`` between the fold and the write, so
        no other handler can observe a ledger whose memory and durable states
        disagree — the same no-yield discipline the fill path keeps. The one
        ``await`` is the wait for the account row, and it comes before the fold.
        """
        await self._account_open.wait()
        self._checkpointer.checkpoint_funding(accrual)

    async def _on_mark_tick(self, mark: MarkTick) -> None:
        """Hand one mark to the ledger's latest-value cache (ADR-0039).

        The adapting layer between an ``async`` subscriber and a synchronous
        verb, as ``_on_funding_accrual`` is — and nothing more. It goes to the
        projection directly rather than through the ``Checkpointer``, and the
        line is the same one that type draws for itself: what it owns is an
        ordering a caller could invert, and taking a mark is one in-memory
        write with no store behind it and no ordering inside it.

        The provenance-agnosticism is the feed's doing, not this method's: paper
        and live both publish a ``MarkTick``, so there is no branch here and
        nothing to tell the two deployments apart.
        """
        self._checkpointer.portfolio.observe_mark(mark)

    def _teardown_steps(self) -> tuple[tuple[str, Callable[[], Awaitable[None] | None]], ...]:
        """The reverse shutdown, described once (ADR-0024).

        Both teardown paths walk this same ordered membership and differ only
        in failure *policy* (graceful: bounded as a whole, propagate; faulted:
        bounded per step, record, keep going) — so a new teardown seam adds
        one entry here, never a second copy that the fault path silently
        misses. Order: cut the source, silence the cycles that read the venue,
        release the venue, let in-flight events land in the final snapshots
        (ADR-0016), then flush the bus and close the store last — resting LIVE
        orders stay in it for restart reconciliation to re-adopt (crash and
        graceful stop converge on one recovery path).

        The venue is released *behind* the cadences deliberately: they read it
        (``fetch_order``), so releasing it first would leave a live cycle
        querying an adapter this very sequence had just torn down. It stays
        ahead of the drain, because the venue's supervised long-lived half would
        otherwise publish into that drain and keep raising its high-water mark,
        so the cascade never quiesces — both ends of the slot are load-bearing.
        That half is the runner's to end rather than the adapter's, so the entry
        is ``_stop_exchange``: the seam's ``stop`` plus the cancellation, exactly
        as ``feed.stop`` is one entry over two things. The
        drain still dispatches behind the release, and ``host.stop`` only
        snapshots, so a late ``Signal`` can still reach the venue: the seam
        answers for that (``Exchange.stop``), not the order.

        An exit job ends first, ahead of the feed (#604). A replay flatten waits
        for the feed to end before it closes, so a feed stopped first would let
        the job send a close after the stop. A job still inside the feed connect
        would also start a loop that no step cancels.

        One membership walked twice is the cost of one membership: the faulted
        pass restarts at the top, so a graceful step that raises drives every
        step *ahead* of the break a second time. No entry here may treat a
        second call as an error, in the one window where nothing can act on it.
        The five that cross a seam say so at that seam — ``MarketFeed.stop``,
        ``Exchange.stop``, ``EventBus.drain``, ``EventBus.close``,
        ``Store.close``; the other three are the engine's own and answer for it
        here (``_stop_cadences`` and ``_stop_exit_job`` re-cancel tasks already
        done, a no-op, and ``StrategyHost.stop`` retakes the final snapshots into the same
        latest-wins row per strategy — a rewrite, not a second effect). The two
        entries that are both — ``feed.stop`` and ``exchange.stop`` wrap a seam
        call *and* a task cancellation — inherit the property from each half.
        """
        # An exit run never starts its strategies, so ``host.stop`` takes no
        # snapshot there. That rule is the host's, not this list's.
        return (
            ("exit_job.stop", self._stop_exit_job),
            ("feed.stop", self._stop_feed),
            ("reconcile.stop", self._stop_cadences),
            ("exchange.stop", self._stop_exchange),
            ("bus.drain", self._drain_bus),
            ("host.stop", self._host.stop),
            ("bus.close", self._bus.close),
            ("store.close", self._store.close),
        )

    async def _drain_bus(self) -> None:
        """Drain the bus, unless boot ended before the account row opened (#614).

        Fill and funding handlers wait for that row. With it never open, they
        never return, and the drain would wait out the whole shutdown timeout.
        Skipping it loses nothing. Kafka commits a record only after its handler
        returns, so the next boot handles every record this one left.
        """
        if self._account_open.is_set():
            await self._bus.drain()

    async def _stop_cadences(self) -> None:
        """Cancel the continuous reconciliation loops and wait them out, so no
        cycle is still publishing heals while the bus drains and the store
        closes behind it. On the fault path the TaskGroup already cancelled
        them; cancelling a done task is a no-op.

        The strategy wake-ups and the mark watch (#717) share the list, so
        this step ends them too."""
        for task in self._cadence_tasks:
            task.cancel()
        await asyncio.gather(*self._cadence_tasks, return_exceptions=True)

    async def _stop_exit_job(self) -> None:
        """End an exit job a signal interrupted, before the feed it waits on
        and the venue it reads are released. A job that already returned is
        done, so this is a no-op. A
        cancel it was sending may or may not land. Its saga mark is already
        durable, so restart reconciliation reads the truth either way."""
        if self._exit_task is None:
            return
        self._exit_task.cancel()
        await asyncio.gather(self._exit_task, return_exceptions=True)

    async def _stop_exchange(self) -> None:
        """Release the venue, then end the long-lived half this runner supervises."""
        await self._stop_supervised(self._exchange.stop, self._exchange_task)

    async def _stop_feed(self) -> None:
        """Release the feed, then end the long-lived half this runner supervises."""
        # A connect still in flight ends first, or its loop could start behind
        # this step. A connect that already finished makes this a no-op.
        if self._feed_start_task is not None:
            self._feed_start_task.cancel()
            await asyncio.gather(self._feed_start_task, return_exceptions=True)
        # No handle means the run faulted before its task group opened.
        task = None if self._feed_handle is None else self._feed_handle.task
        await self._stop_supervised(self._feed.stop, task)

    @staticmethod
    async def _stop_supervised(
        stop: Callable[[], Awaitable[None]], task: asyncio.Task[None] | None
    ) -> None:
        """Release one seam, then cancel its supervised ``run()`` and wait it out.

        One shape for both seams (#277). The seam's ``stop()`` is a request.
        Whether the loop returns on it is the adapter's own: a live ``WsSession``
        does, a ``ReplayFeed`` never does, and a third adapter may do either. The
        cancel is what ends the loop and the wait is what proves it ended. That
        proof is what this slot owes the ``bus.drain`` below it. Anything still
        publishing keeps raising the drain's high-water mark, so cancelling
        without waiting would leave the guarantee to whichever turn the loop
        happened to be on.

        Exceptions are absorbed here rather than raised. A task that died of its
        own accord already reached the ``TaskGroup``, which is what faulted the
        run and is where that failure belongs. Reporting it a second time out of
        the teardown would name a hook for a refusal that happened long before
        it. On the fault path the group already cancelled the task, and
        cancelling a done task is a no-op. ``stop()`` still runs there so a live
        socket cannot leak.
        """
        await stop()
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @staticmethod
    async def _run_step(step: Callable[[], Awaitable[None] | None]) -> None:
        result = step()
        if result is not None:
            await result

    async def _stop_when_requested(self) -> None:
        """Wait for the stop request, then reverse the startup (ADR-0024).

        Bounded by ``shutdown_timeout``: a teardown that cannot finish (a
        wedged venue connection, say) raises out to the TaskGroup and faults
        non-zero rather than wedging the process. The bound is wall-clock
        deliberately — it guards against real hangs, not simulated time.
        """
        await self._stop_requested.wait()
        async with asyncio.timeout(self._config.shutdown_timeout_seconds):
            for _name, step in self._teardown_steps():
                await self._run_step(step)

    async def _run_best_effort_stop_hooks(self) -> None:
        """The faulted teardown: the same steps, best-effort per step.

        A fault must still stop the feed, take the last strategy snapshots,
        flush the bus, and close the store where it can — but a failing or
        hanging step cannot be allowed to mask the fault or block the non-zero
        exit, so each step is bounded on its own and a break is *recorded*
        (never swallowed silently): a lost snapshot or an unclosed store on
        the fault path is exactly the kind of thing an operator must be able
        to see in the trail (ADR-0020), riding the same run correlation.
        """
        for name, step in self._teardown_steps():
            try:
                async with asyncio.timeout(self._config.shutdown_timeout_seconds):
                    await self._run_step(step)
            except Exception as exc:
                named_event(NamedEvent.ENGINE_STOP_HOOK_FAILED, hook=name, error=repr(exc))
