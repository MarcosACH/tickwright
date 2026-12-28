"""The composition root: builds every part and wires the ``Engine`` (ADR-0032).

Each seam has a builder that matches on its config field. To add an
implementation, add a ``Literal`` value in ``config.py`` and a ``match`` arm here.
A strategy is the user's own code, so config names it by import path (ADR-0061).
"""

import asyncio
import importlib
import inspect
import random
from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Literal, NamedTuple, assert_never, get_protocol_members

from pydantic import BaseModel, ValidationError

from tickwright.adapters.bus import InMemoryBus
from tickwright.adapters.clock import LiveClock, ManualClock
from tickwright.adapters.feed import ReplayFeed
from tickwright.adapters.paper import (
    FillModel,
    ImmediateFillModel,
    PaperExchange,
    PaperExchangeConfig,
    StochasticFillModel,
)
from tickwright.adapters.store import SQLiteStore
from tickwright.domain import (
    WORKING_STATES,
    Clock,
    EventBus,
    Exchange,
    InstrumentSpec,
    LatestMarkReader,
    LeverageBook,
    MarketFeed,
    Order,
    OrderType,
    Portfolio,
    PreTradeGuard,
    ReplayClock,
    SignalEmitter,
    Store,
    Strategy,
    TimeInForce,
    account_net_size,
    wake_interval_refusal,
)
from tickwright.engine.exit_run import ExitJob, Flatten, OperatorCancelAll
from tickwright.engine.guard import NoopGuard, RealGuard
from tickwright.engine.marks import LatestMarks, MarkingBus
from tickwright.engine.runner import Engine

# Safe at module top, unlike Kafka and Postgres. The venue package loads its
# network and signing libraries only when a live exchange is built or a
# connection opens.
from tickwright.venues.hyperliquid import (
    HyperliquidExchange,
    HyperliquidFeed,
    fetch_instrument_specs,
)

from .config import AppConfig, StrategyConfig


def build_bus(config: AppConfig) -> EventBus:
    match config.bus:
        case "in_memory":
            return InMemoryBus()
        case "kafka":
            # Imported here, so the default path never loads aiokafka.
            from tickwright.adapters.bus.kafka import KafkaBus

            return KafkaBus(
                bootstrap_servers=config.kafka.bootstrap_servers,
                topic=config.kafka.events_topic,
                group_id=config.kafka.group_id,
                # An old fill can hold the poll loop through the venue's start and
                # the barrier's first step, one startup timeout each (ADR-0024).
                # Past this limit Kafka drops the consumer and the commit fails.
                # Kafka's 300s default is added as room for a late retry.
                max_poll_interval_seconds=300.0
                + 2 * config.engine.startup_reconciliation_timeout_seconds,
            )
        case unreachable:
            assert_never(unreachable)


def build_store(config: AppConfig) -> Store:
    match config.store:
        case "sqlite":
            return SQLiteStore(config.sqlite.path)
        case "postgres":
            # Imported here, so the default path never loads psycopg.
            from tickwright.adapters.store.postgres import PostgresStore

            return PostgresStore(config.postgres.dsn)
        case unreachable:
            assert_never(unreachable)


def build_exchange(
    config: AppConfig,
    *,
    bus: EventBus,
    clock: Clock,
    store: Store,
    leverage: LeverageBook,
    marks: LatestMarkReader,
) -> Exchange:
    """Select the venue.

    - ``marks`` must be the view the engine holds. The live venue caps a MARKET
      order by it (ADR-0039).
    - ``leverage`` must be the book from ``resolve_leverage``. It has no default, so
      no caller can skip that step.
    - ``store`` is only read, and only by paper. Paper keeps no positions of its
      own, so it asks the ledger (ADR-0043 §4).
    """
    match config.exchange:
        case "paper":
            # ``AppConfig`` already refused a paper run without one (ADR-0042 §1).
            assert config.paper.genesis_collateral is not None
            reads = paper_store_reads(store)
            return PaperExchange(
                bus=bus,
                clock=clock,
                fill_model=build_fill_model(config.paper, clock=clock),
                genesis_collateral=config.paper.genesis_collateral,
                account_label=config.paper.account_label,
                instrument_specs=config.paper.instrument_specs,
                account_net=reads.account_net,
                applied_fills=reads.applied_fills,
                resting_orders=reads.resting_orders,
                leverage=leverage,
            )
        case "hyperliquid":
            # The venue gives its own instrument specs (ADR-0031). No event loop is
            # running yet, so ``asyncio.run`` is safe here.
            universe = asyncio.run(fetch_instrument_specs(config.hyperliquid))
            return HyperliquidExchange(
                config=config.hyperliquid,
                bus=bus,
                clock=clock,
                marks=marks,
                universe=universe,
                # The boot guards run before the barrier, with the same timeout as
                # the barrier (ADR-0044 §6, ADR-0046 §3).
                startup_timeout_seconds=config.engine.startup_reconciliation_timeout_seconds,
                # An order's cut part ends only once its fill total holds for one
                # open-order pass (ADR-0057).
                cut_part_wait_seconds=config.engine.reconcile.open_order_interval_seconds,
                leverage=leverage,
            )
        case unreachable:
            assert_never(unreachable)


class PaperStoreReads(NamedTuple):
    """The store reads the paper venue needs, in its own parameter names."""

    account_net: Callable[[], Mapping[str, Decimal]]
    applied_fills: Callable[[str], frozenset[str]]
    resting_orders: Callable[[], list[Order]]


def paper_store_reads(store: Store) -> PaperStoreReads:
    """Wire paper to the ledger.

    Tests that build ``PaperExchange`` by hand must call this too. A copy would keep
    testing the old wiring after this one changes.
    """
    return PaperStoreReads(
        # Read from the store each time. A cached copy could drift from the ledger.
        account_net=lambda: account_net_size(store.all_positions()),
        # Paper adds its own fills to the net until they show up here (ADR-0057).
        applied_fills=lambda cloid: _applied_fills(store, cloid),
        # Paper's book is in memory only, so a restart rebuilds it (ADR-0012).
        resting_orders=lambda: _resting_orders(store),
    )


def _resting_orders(store: Store) -> list[Order]:
    """The orders an earlier run left on paper's book.

    - Only LIVE and PARTIALLY_FILLED count, because the venue confirmed those. A
      PENDING or SUBMITTED order may never have reached paper. Reconcile resolves
      it FAILED.
    - Only a GTC LIMIT rests. An old MARKET row can hold a price, so the price
      alone does not decide.
    - A row with no price is from before the store kept order terms. Reconcile
      ghosts it (ADR-0012).
    """
    return [
        order
        for order in store.open_orders()
        if order.state in WORKING_STATES
        and order.order_type is OrderType.LIMIT
        and order.price is not None
        and order.time_in_force is TimeInForce.GTC
    ]


def _applied_fills(store: Store, cloid: str) -> frozenset[str]:
    """The fill ids the store has applied to the order ``cloid``.

    No row means no fill applied yet.
    """
    order = store.get_order(cloid)
    return order.applied_event_ids if order is not None else frozenset()


def resolve_leverage(config: AppConfig) -> LeverageBook:
    """The leverage of every traded symbol, with defaults filled in (ADR-0044 §2).

    The venue and the margin model must both get this book. Then they cannot
    disagree about a symbol the operator did not configure.
    """
    return LeverageBook.resolve(config.leverage, traded=config.traded_symbols)


def build_fill_model(config: PaperExchangeConfig, *, clock: Clock) -> FillModel:
    """Select the paper venue's fill behavior (ADR-0012).

    ``stochastic`` must get the venue's own ``Clock``, so its latency follows
    virtual time under replay."""
    match config.fill_model:
        case "immediate":
            return ImmediateFillModel()
        case "stochastic":
            return StochasticFillModel(
                rng=random.Random(config.seed), clock=clock, params=config.stochastic
            )
        case unreachable:
            assert_never(unreachable)


def build_clock(config: AppConfig) -> Clock:
    """The feed decides the clock. Replay drives virtual time (ADR-0027), and a live
    feed runs on the wall clock (ADR-0005)."""
    match config.feed:
        case "replay":
            return ManualClock()
        case "hyperliquid":
            return LiveClock()
        case unreachable:
            assert_never(unreachable)


def build_feed(config: AppConfig, *, bus: EventBus, clock: Clock, marks: LatestMarks) -> MarketFeed:
    # A mark reaches ``marks`` as soon as the feed publishes it, even while a slow
    # venue call holds the bus (ADR-0039).
    bus = MarkingBus(bus, marks)
    match config.feed:
        case "replay":
            # ``AppConfig`` requires the section, and ``build_clock`` pairs the clock.
            assert config.replay is not None
            assert isinstance(clock, ReplayClock)
            return ReplayFeed(path=config.replay.path, bus=bus, clock=clock)
        case "hyperliquid":
            return HyperliquidFeed(config=config.hyperliquid, bus=bus, clock=clock)
        case unreachable:
            assert_never(unreachable)


def build_guard(
    config: AppConfig,
    *,
    specs: Mapping[str, InstrumentSpec],
    store: Store,
    clock: Clock,
) -> PreTradeGuard:
    match config.guard:
        case "real":
            return RealGuard(specs=specs, store=store, clock=clock, limits=config.limits)
        case "noop":
            return NoopGuard()
        case unreachable:
            assert_never(unreachable)


def build_engine(config: AppConfig) -> Engine:
    """Build the engine for ``config``, with its strategies registered."""
    return _build_engine(config, exit_job=None)


class UnsupportedExitRun(ValueError):
    """The config names a venue this exit run cannot work on yet.

    Raised before anything is built, so nothing at the venue moved (ADR-0060).
    """


class StrategyLoadRefusal(ValueError):
    """A strategy entry names a class the engine cannot load.

    Most checks run before the store or the venue exists, in ``_load_strategy``.
    The rest run in ``_build_strategy`` once the class is built, but still
    before the engine runs (ADR-0061, ADR-0062).
    """


def build_exit_job(
    config: AppConfig, command: Literal["cancel-all", "flatten"], *, new_store: bool = False
) -> Engine:
    """The engine for ``tickwright cancel-all`` or ``tickwright flatten``: the same
    stack as ``build_engine``, with the job in place of the strategies (ADR-0052).

    ``new_store`` is the operator's ``--new-store``. It lets the run boot on a
    store no engine has used."""
    if command == "flatten":
        # A replay row is not the market. A real close priced from one could
        # fill far from where the venue trades now.
        if config.exchange != "paper" and config.feed == "replay":
            raise UnsupportedExitRun(
                f"flatten on exchange={config.exchange} needs feed=hyperliquid, not feed=replay. "
                "A real close must be priced from the live market."
            )
        # Only a replay ends. A live flatten waits for each symbol's first price instead.
        return _build_engine(
            config, exit_job=Flatten(feed_ends=config.feed == "replay", new_store=new_store)
        )
    return _build_engine(config, exit_job=OperatorCancelAll(new_store=new_store))


def assemble_engine(
    config: AppConfig,
    *,
    bus: EventBus,
    leverage: LeverageBook,
    exit_job: ExitJob | None = None,
) -> Engine:
    """Wire the engine on the caller's bus and leverage book, with no strategy registered.

    Call this instead of copying it. Some parts must reach more than one reader,
    and a copy could miss one without any test failing.
    """
    clock = build_clock(config)
    store = build_store(config)
    # The engine and the venue must share one ``marks`` (ADR-0039) and one
    # ``leverage`` (ADR-0044 §2).
    marks = LatestMarks()
    exchange = build_exchange(
        config, bus=bus, clock=clock, store=store, leverage=leverage, marks=marks
    )
    feed = build_feed(config, bus=bus, clock=clock, marks=marks)
    guard = build_guard(config, specs=exchange.instrument_specs(), store=store, clock=clock)
    return Engine(
        bus=bus,
        clock=clock,
        store=store,
        exchange=exchange,
        feed=feed,
        guard=guard,
        config=config.engine,
        leverage=leverage,
        exit_job=exit_job,
        marks=marks,
    )


def _build_engine(config: AppConfig, *, exit_job: ExitJob | None) -> Engine:
    # Load first, so a bad entry refuses before the store or the venue exists.
    # An exit run trades nothing, so it loads no strategy.
    loaded = [] if exit_job is not None else [_load_strategy(c) for c in config.strategies]
    engine = assemble_engine(
        config, bus=build_bus(config), leverage=resolve_leverage(config), exit_job=exit_job
    )
    if exit_job is not None:
        return engine
    for strategy_config, (cls, settings) in zip(config.strategies, loaded, strict=True):
        strategy_id = strategy_config.strategy_id
        strategy = _build_strategy(
            strategy_config,
            cls,
            settings,
            emitter=engine.emitter_for(strategy_id),
            portfolio=engine.portfolio_for(strategy_id),
        )
        engine.register(strategy, symbols=set(strategy_config.symbols))
    return engine


def _load_strategy(config: StrategyConfig) -> tuple[Callable[..., Strategy], BaseModel]:
    """Import the class a strategy entry names and check its settings, or refuse the entry."""
    module_name, _, class_name = config.strategy.partition(":")
    where = f"strategy {config.strategy_id!r} names {config.strategy!r}, which does not import"
    # Any error counts, because the user's module can raise anything on import.
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise StrategyLoadRefusal(f"{where}: {exc}") from exc
    try:
        cls = getattr(module, class_name)
    except AttributeError as exc:
        raise StrategyLoadRefusal(f"{where}: {module_name} has no {class_name!r}") from exc
    settings_model = getattr(cls, "Settings", None)
    if not (isinstance(settings_model, type) and issubclass(settings_model, BaseModel)):
        raise StrategyLoadRefusal(
            f"strategy {config.strategy_id!r}: {config.strategy} has no Settings Pydantic model. "
            "A strategy with no settings declares an empty one."
        )
    # Check the call now, with the same rules Python uses for the real call,
    # so a bad signature refuses before the store exists.
    try:
        inspect.signature(cls).bind(emitter=None, portfolio=None, settings=None)
    except TypeError as exc:
        raise StrategyLoadRefusal(
            f"strategy {config.strategy_id!r}: {config.strategy} must take exactly "
            f"emitter, portfolio and settings as keyword arguments: {exc}"
        ) from exc
    # The list comes from the Protocol, so a new method there is checked here
    # too. strategy_id is left out: it only exists once __init__ has run.
    missing = sorted(
        name
        for name in get_protocol_members(Strategy)
        if callable(getattr(Strategy, name, None)) and not callable(getattr(cls, name, None))
    )
    if missing:
        raise StrategyLoadRefusal(
            f"strategy {config.strategy_id!r}: {config.strategy} has no {', '.join(missing)}. "
            "Every strategy needs the methods of the Strategy Protocol."
        )
    # Forbid extra fields even if the user's model allows them. Otherwise a typo
    # in a settings key boots a strategy that silently ignores it (ADR-0061).
    try:
        settings = settings_model.model_validate(config.settings, extra="forbid")
    except ValidationError as exc:
        # Settings can hold a secret, and the CLI prints this before log
        # redaction exists. So name each field and the problem, never the input.
        # The chain is cut too, because a traceback would print the input.
        problems = "".join(
            f"\n  {'.'.join(map(str, error['loc']))}: {error['msg']}"
            for error in exc.errors(include_input=False)
        )
        raise StrategyLoadRefusal(
            f"strategy {config.strategy_id!r}: its settings do not fit {config.strategy}:{problems}"
        ) from None
    return cls, settings


def _build_strategy(
    config: StrategyConfig,
    cls: Callable[..., Strategy],
    settings: BaseModel,
    *,
    emitter: SignalEmitter,
    portfolio: Portfolio,
) -> Strategy:
    """Build the class ``_load_strategy`` returned, and check what only exists once it is
    built, or refuse the entry."""
    strategy_id = config.strategy_id
    # Any error counts. A constructor that raises fails the same way on every
    # restart, so it must exit 2, not 1 (ADR-0061).
    try:
        strategy = cls(emitter=emitter, portfolio=portfolio, settings=settings)
    except Exception as exc:
        raise StrategyLoadRefusal(
            f"strategy {strategy_id!r}: {config.strategy} raised while it was built: {exc!r}"
        ) from exc
    # The emitter uses the entry's id, but the host uses the strategy's own. A
    # mismatch would hide its fills from it and restart its seq from the wrong
    # place (ADR-0061). A missing id refuses too, or it would exit 1.
    own_id = getattr(strategy, "strategy_id", None)
    if own_id != strategy_id:
        raise StrategyLoadRefusal(
            f"strategy {strategy_id!r}: {config.strategy} calls itself "
            f"{own_id!r}. Set strategy_id from emitter.strategy_id."
        )
    # Checked after construction, because it may come from the settings.
    if not hasattr(strategy, "wake_interval_seconds"):
        raise StrategyLoadRefusal(
            f"strategy {strategy_id!r}: {config.strategy} has no "
            "wake_interval_seconds. Set it to None if the strategy never wakes."
        )
    refusal = wake_interval_refusal(strategy.wake_interval_seconds)
    if refusal is not None:
        raise StrategyLoadRefusal(f"strategy {strategy_id!r}: {refusal}")
    return strategy
