"""The ``Engine`` host (ADR-0014/0024): ordered startup, supervision, shutdown.

The startup order is a safety rule (ADR-0024):

1. Recover the ledger, then the order cache.
2. Subscribe the engine's own handlers, so no old Kafka record meets no handler.
3. Start the bus, then connect the exchange.
4. Clear the reconciliation barrier. No order places before this.
5. Start the strategies, then the feed **last**.

An ``asyncio.TaskGroup`` supervises the run. Shutdown runs in reverse and ends on
the same recovery path as a crash. Resting ``LIVE`` orders are left alone, and the
store closes last.

The Engine uses seam Protocols only and never knows a concrete (ADR-0032). It
builds its own internals from the seams the composition root hands it. Both
read-models come from one ``Checkpointer`` on one store, so a fill's write is one
transaction (ADR-0043 §4). The paper exchange subscribes itself to ticks
(ADR-0012), so nothing here is specific to paper.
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

    Never ``None``. The Hyperliquid adapter reads the open-order interval too
    (ADR-0057), and two copies of a default can drift apart.
    """

    band: ValuationBand = ValuationBand()
    """The Tier-2 alert tolerance (ADR-0040 §6)."""

    run_id: str | None = None
    """The correlation id for this run (ADR-0020). ``None`` generates one."""

    mark_stale_after_seconds: float = 60.0
    """A traded symbol with no new mark for longer than this logs ``feed.mark_stale`` (#717).

    Not the guard's or the band's ``mark_max_age_seconds``. Those decide orders
    and alerts. This one only tells the operator the feed is quiet.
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

    A fault from ``_start_sequence`` arrives raw. One from ``_finish_boot`` or a
    supervised task arrives wrapped, because both run inside the group
    (ADR-0024). ``engine.faulted`` names them all the same way (#338). The first
    leaf is the exception that aborted the group.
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
        # Resolved here because the operator signals below drive it too.
        self._guard = guard if guard is not None else NoopGuard()
        # The one view per process. The root hands the same one to a venue that
        # prices from the mark, so both read one mark (#714). The mark watch
        # reads it too, so it sees the marks the guard sees.
        self._marks = marks if marks is not None else LatestMarks()
        # The account and the instrument specs come from the exchange the orders
        # go to. A second source could point the ledger at another venue.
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
        self._reconcile_config = self._config.reconcile
        self._reconciler = Reconciler(
            bus=bus,
            clock=clock,
            exchange=exchange,
            account=exchange,
            cache=self._checkpointer.cache,
            config=self._reconcile_config,
        )
        # Built on every path. Only its cadence is live-only, and
        # ``_schedule_cadences`` decides that.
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

        Code cannot act on the exit code or the log, because neither gives it the
        exception. So it is kept here for whoever holds the engine.
        """
        return self._fault

    @property
    def portfolio(self) -> PortfolioProjection:
        """The accounting read-model, for reads by telemetry, the CLI and the
        operator surfaces (ADR-0041 §8).

        Never hand it to a strategy. It exposes the unattributed partition, which
        a strategy must not reach. ``portfolio_for`` is the scoped view.
        """
        return self._checkpointer.portfolio

    def portfolio_for(self, strategy_id: str) -> Portfolio:
        """The scoped read-facade to hand ``strategy_id``'s constructor.

        The composition root injects it (ADR-0041 §7). It is built here so it
        reads the same projection and ``Cache`` the engine writes.
        """
        return ScopedPortfolio(
            projection=self._checkpointer.portfolio,
            cache=self._checkpointer.cache,
            open_orders_readable=self._host.open_orders_readable,
            strategy_id=strategy_id,
        )

    def emitter_for(self, strategy_id: str) -> SignalEmitter:
        """The emitter to hand ``strategy_id``'s constructor.

        Built here so every seq a strategy sends is written to the store
        (ADR-0016). A strategy that built its own could pass a recorder that
        writes nothing, and a restart would reuse the seq (#442).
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

        Returns the process exit code (ADR-0024). 0 is a graceful stop. 1 is
        ``FAULTED``, the external supervisor's restart signal. 2 is a
        ``BootRefusal``, which a restart would repeat.

        An exit run returns the ADR-0060 codes instead. 0 means a final venue
        read confirmed the job done. 1 means it stopped partway. 2 means it
        never booted.
        """
        # Bind the run correlation first, so every record traces to this run.
        # That includes a run that never boots (ADR-0020).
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
            # The first raw-handler exception aborted the TaskGroup (ADR-0024).
            # Log it and release whoever waits before the non-zero exit.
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
        # Live only (ADR-0034). Paper holds no account state and answers this
        # read ``None``, so a cadence there would freeze every cycle and look
        # like an outage. A venue that declares its genesis is paper (ADR-0042 §6).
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
        # The funding loop (ADR-0037). An exception in it aborts this group and
        # faults the run. A task the adapter made for itself would die alone and
        # leave the engine running (#226).
        self._exchange_task = tg.create_task(self._exchange.run())

    @staticmethod
    async def _start_feed(feed: FeedHandle) -> None:
        """Connect the feed and supervise its loop. Always the last start step."""
        # Last, so no tick arrives before the barrier clears (ADR-0024 step 7).
        # The end of a replay file ends the task but not the run. The connect
        # is supervised too, so a refused one faults the boot and a stop can
        # cancel a slow one.
        await feed.start()

    async def _run_exit_job(self, job: ExitJob, feed: FeedHandle) -> None:
        """Run the job, keep its outcome, then ask for the usual stop."""
        # A signal can land after ``run`` made this task and before its first
        # turn. The job then never starts, so nothing reaches the venue (ADR-0060).
        if self._stop_requested.is_set():
            return
        # Seeded as the host does it for a strategy, so a restart cannot reuse
        # the operator's seq (#442). The store holds every seq a crashed life
        # sent, because the emitter records each one before its publish (ADR-0016).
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
        """Close the store's own connection, the one step left. It writes nothing."""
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

    # SIGINT and SIGTERM stop the run gracefully (ADR-0024). SIGUSR1 and SIGUSR2
    # trip and reset the durable kill switch without touching the run (ADR-0026).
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
        """Restore the default signal handling once the engine has stopped."""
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
        # First, so a store that must be refused is refused before any other work.
        self._checkpointer.recover()
        # The saga hears signals before the bus starts. Kafka commits a record
        # that meets no handler, so an old signal polled in the gap before the
        # subscribe would be lost with no trace (issue #563). The saga denies
        # any order it hears before the barrier clears.
        self._bus.subscribe(Signal, self._execution.on_signal)
        # Fills, funding and marks subscribe early for the same reason (#565).
        # A fill or a funding payment writes the account row, so its handler
        # waits until the barrier has that row open. Kafka commits a record only
        # after its handler returns, so a crash while waiting loses nothing.
        #
        # These handlers subscribe raw (ADR-0024). An exception in one reaches
        # the TaskGroup and faults the engine. For funding that holds only
        # because its publisher, ``Exchange.run()``, is a supervised task (#226).
        self._bus.subscribe(ExecutionReport, self._on_execution_report)
        self._bus.subscribe(FundingAccrual, self._on_funding_accrual)
        # The feed's bus already wrote the view at publish. This second write
        # covers a feed on a raw bus and a mark left in the Kafka backlog. It
        # never replaces a mark the feed published, which is newer (#714).
        self._bus.subscribe(MarkTick, self._on_mark_tick)
        await self._bus.start()
        # After the bus, so an adapter that reports on it can publish. Before the
        # barrier, so a refusal precedes any order and the barrier reads a venue
        # that is already aligned (ADR-0024 step 4).
        await self._exchange.start()
        # The hard gate: nothing places until every step has cleared.
        #
        # The account row opens **before** the mass rebuild (ADR-0043 §6). The
        # rebuild emits synthetic fills, and the ledger write refuses a fill
        # while the row is not open (#565). Run first, it would fault the boot.
        #
        # Nothing may publish and drain before the first step. The bus would
        # wait on a handler that waits on the barrier.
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
        # After a stop during boot, orders stay closed and nothing long-lived
        # starts. A Kafka backlog can still bring a signal, and it is denied, so
        # no order follows the stop. The run goes from READY straight to STOPPED.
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
        """Apply one funding payment to the ledger, once the account row is open.

        The one ``await`` comes before the fold. Nothing awaits between the fold
        and the write, so no other handler sees a ledger whose memory and store
        disagree.
        """
        await self._account_open.wait()
        self._checkpointer.checkpoint_funding(accrual)

    async def _on_mark_tick(self, mark: MarkTick) -> None:
        """Hand one mark to the ledger's latest-value cache (ADR-0039).

        It skips the ``Checkpointer``, because a mark is one in-memory write with
        no store behind it and no order to keep.
        """
        self._checkpointer.portfolio.observe_mark(mark)

    def _teardown_steps(self) -> tuple[tuple[str, Callable[[], Awaitable[None] | None]], ...]:
        """The reverse shutdown, in order (ADR-0024). The order is a safety rule:

        - The exit job ends first. A replay flatten waits for the feed to end, so
          a feed stopped first would let it send a close after the stop (#604).
        - The feed stops next, which cuts the source.
        - The cadences stop before the venue is released, because they read it.
        - The venue is released before the drain. Its loop would keep publishing,
          and the drain would never finish.
        - The drain runs before ``host.stop``, so events in flight reach the final
          strategy snapshots (ADR-0016).
        - The store closes last. Resting ``LIVE`` orders stay in it, and the next
          boot adopts them as it does after a crash.

        A late ``Signal`` can still reach the venue during the drain.
        ``Exchange.stop`` answers for that.

        Both teardown paths walk this list. A faulted one starts again from the
        top, so **every step must be safe to call twice**.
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
        """Cancel the reconcile loops and wait them out, so none still publishes a
        heal while the bus drains and the store closes.

        The strategy wake-ups and the mark watch (#717) share the list, so
        this step ends them too."""
        for task in self._cadence_tasks:
            task.cancel()
        await asyncio.gather(*self._cadence_tasks, return_exceptions=True)

    async def _stop_exit_job(self) -> None:
        """End an exit job a signal interrupted. A job that already returned is
        done, so this is a no-op.

        A cancel it was sending may or may not land. Its saga mark is already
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

        ``stop()`` is only a request, and an adapter's loop may not return on it.
        The cancel ends the loop, and the wait proves it ended before the drain
        starts (#277).

        The task's own exception is dropped here. It already reached the
        ``TaskGroup`` and faulted the run. ``stop()`` runs on the fault path too,
        so a live socket cannot leak.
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

        One ``shutdown_timeout`` bounds the whole teardown. Past it the run
        faults instead of hanging. The bound is wall-clock on purpose, because it
        guards against real hangs, not simulated time.
        """
        await self._stop_requested.wait()
        async with asyncio.timeout(self._config.shutdown_timeout_seconds):
            for _name, step in self._teardown_steps():
                await self._run_step(step)

    async def _run_best_effort_stop_hooks(self) -> None:
        """The faulted teardown: the same steps, each with its own time limit.

        A step that fails or hangs is logged and the rest still run. It must not
        hide the fault or block the non-zero exit. The operator has to see a lost
        snapshot or an unclosed store in the log (ADR-0020).
        """
        for name, step in self._teardown_steps():
            try:
                async with asyncio.timeout(self._config.shutdown_timeout_seconds):
                    await self._run_step(step)
            except Exception as exc:
                named_event(NamedEvent.ENGINE_STOP_HOOK_FAILED, hook=name, error=repr(exc))
