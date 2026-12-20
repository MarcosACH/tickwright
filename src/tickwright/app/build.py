"""The composition root (ADR-0032): one explicit builder, ``match`` selection.

The one module at the top of the graph that knows every concrete. Each seam
has a public per-seam builder with an explicit ``match`` over its config
discriminant; ``build_engine`` composes them and hands the ``Engine``
already-built dependencies. Adding an impl is one ``Literal`` value in
``config.py`` and one ``match`` arm here — no registry, no discovery.

Strategies are the one exception. A user's strategy lives in the user's own
code, which no arm here can name, so config names each one by import path and
this module imports that one class (ADR-0061).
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

# Imported at module top, unlike the kafka/psycopg arms: the venue package is
# light — the websockets/aiohttp/signing stacks load only when a live
# connection or exchange is actually opened.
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
            # Imported here, not at module top: selecting the hermetic default
            # must not load the wire stack (serde/aiokafka) at all.
            from tickwright.adapters.bus.kafka import KafkaBus

            return KafkaBus(
                bootstrap_servers=config.kafka.bootstrap_servers,
                topic=config.kafka.events_topic,
                group_id=config.kafka.group_id,
                # An old fill waits in the poll loop through the venue's start
                # and the barrier's first step (#565). Each can use a whole
                # startup budget. Kafka's own 300s default stays on top, as
                # room for retries that end late.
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
            # Imported here, not at module top: selecting the hermetic default
            # must not load the psycopg driver at all.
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

    ``marks`` is the process's one latest-mark view. The live venue caps a
    MARKET by it, so it must be the view the engine holds (#714).

    ``leverage`` is **required**, unlike the adapters' own defaulted parameter:
    this is the root's builder, and the one thing it can do that a direct
    construction cannot is hand the venue the *resolved* book
    (``resolve_leverage`` below). A default here would let its own public builder skip the resolution
    and produce a venue configured differently from ``build_engine``'s.

    ``store`` is the paper arm's alone, and it is a **read**: the paper venue is
    in-process, so the only durable answer to "how much of this symbol is held"
    is the ledger's, and its funding generator needs one (ADR-0034's
    Σ-invariant). Wiring it here rather than handing the venue a ledger of its
    own is what keeps that answer single — the live venue is asked nothing,
    because a real one knows.
    """
    match config.exchange:
        case "paper":
            # The paper venue subscribes itself to the tick stream (it fills off
            # ticks, a real venue would not) — no tick-wiring line to keep here.
            # The one place the paper genesis narrows from ``Decimal | None``
            # to ``Decimal``: ``AppConfig``'s validator has already refused a
            # paper run without one, and this arm is the single reader of
            # ``config.paper`` (ADR-0042 §1).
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
                # The resolved book, the same object the margin model receives
                # below — paper validates its bounds in ``start()`` and writes
                # nothing (ADR-0044 §9).
                leverage=leverage,
            )
        case "hyperliquid":
            # The venue authors its own specs from the meta endpoint
            # (ADR-0031). Composition is the one read-once moment (no event
            # loop is running yet), so the fetch runs to completion here and
            # the guard gets the specs through exchange.instrument_specs().
            universe = asyncio.run(fetch_instrument_specs(config.hyperliquid))
            return HyperliquidExchange(
                config=config.hyperliquid,
                bus=bus,
                clock=clock,
                marks=marks,
                universe=universe,
                # The boot guards run before the barrier and so cannot be
                # barrier steps, but they face the same boot-time venue and
                # must not mint a budget of their own to disagree with it
                # (ADR-0044 §6, ADR-0046 §3) — handed the engine's, from the
                # one place that holds both configs.
                startup_timeout_seconds=config.engine.startup_reconciliation_timeout_seconds,
                # An order's cut part ends only once its fill total holds for one
                # open-order pass (ADR-0057, #629). The adapter cannot read the
                # engine's config, so the interval is handed over here.
                cut_part_wait_seconds=config.engine.reconcile.open_order_interval_seconds,
                # The same resolved book the paper arm and the margin model get:
                # live validates the identical bound before pushing anything, so
                # the two paths cannot disagree about a leverage (ADR-0044 §9).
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

    Tests that build ``PaperExchange`` by hand call this too. A hand copy would
    keep testing the old wiring after this one changes (issue #468).
    """
    return PaperStoreReads(
        # Read per funding span, never cached: the mass-read is the ledger's own
        # recovery read (ADR-0043 §9) and this asks it once an hour, so there is
        # nothing to buy by holding a copy and a drift to own if we did.
        account_net=lambda: account_net_size(store.all_positions()),
        # The fill ids the store has applied to one order. Paper counts its own
        # fills on top of the net until they show up here (ADR-0057).
        applied_fills=lambda cloid: _applied_fills(store, cloid),
        # Paper keeps its book in memory only, so a restart rebuilds it from the
        # order rows an earlier run left resting (#484).
        resting_orders=lambda: _resting_orders(store),
    )


def _resting_orders(store: Store) -> list[Order]:
    """The sagas of the orders an earlier run left on paper's book.

    Only LIVE and PARTIALLY_FILLED rows count. The venue confirmed it holds
    those. A PENDING or SUBMITTED row may never have reached paper, so
    rebuilding it would invent an order nobody placed. Reconcile resolves it
    FAILED instead. An IOC order never rests.

    A row with no price is from before the store kept order terms. Paper cannot
    rest it, so reconcile ghosts it, as before #484. Only a LIMIT rests, so a
    MARKET row is never rebuilt, even one that holds a price from before #513.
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
    """Resolve the sparse ``AppConfig.leverage`` into the **complete** book both
    consumers receive (ADR-0044 §2/§3).

    Resolving *here* is load-bearing twice over. It keeps the margin model and
    the venue reading the same numbers by construction: they cannot disagree
    about what an unconfigured symbol means, because neither one decides. And
    this is the only place both inputs are in scope — ``strategies`` and
    ``leverage`` are peer ``AppConfig`` fields, while an ``Exchange`` knows
    nothing of strategies, and the two symbol sets an adapter *does* hold are
    both the wrong ones (``HyperliquidConfig.symbols`` is the feed subscription
    list, which may carry context symbols nothing trades;
    ``PaperExchangeConfig.instrument_specs`` is paper's instrument universe,
    which says nothing about what is traded).

    What the *completion* means — the default an unnamed symbol takes — belongs
    to ``LeverageBook`` rather than here, so it cannot drift from the fallback
    the margin model's own read applies. This function is the composition step
    ADR-0044 §2 names and nothing more: it holds the one input a ``domain`` type
    may not see, and hands it over.
    """
    return LeverageBook.resolve(config.leverage, traded=config.traded_symbols)


def build_fill_model(config: PaperExchangeConfig, *, clock: Clock) -> FillModel:
    """Select the paper venue's fill behavior (ADR-0012). Determinism is a
    wiring choice: ``immediate`` uses no RNG; ``stochastic`` gets a seeded one
    plus the same ``Clock`` the venue runs on, so its latency shares virtual
    time under replay."""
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
    """The clock is the feed's consequence, not a free choice: replay drives
    virtual time (ADR-0027), a live feed runs on the wall clock (ADR-0005)."""
    match config.feed:
        case "replay":
            return ManualClock()
        case "hyperliquid":
            return LiveClock()
        case unreachable:
            assert_never(unreachable)


def build_feed(config: AppConfig, *, bus: EventBus, clock: Clock, marks: LatestMarks) -> MarketFeed:
    # The feed publishes through the view. So a mark is in the view when the
    # feed publishes it, even while a slow venue call holds the bus (#714).
    # ``marks`` is required, so no caller can build a feed that skips the view.
    bus = MarkingBus(bus, marks)
    match config.feed:
        case "replay":
            # Both narrowings hold by construction: config validation requires
            # the replay section, and build_clock pairs replay with ManualClock.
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
    """Construct every concrete and hand the ``Engine`` a wired, tradable stack.

    The venue's ``InstrumentSpec``s flow into the venue-agnostic guard here
    (ADR-0031) — the one placement where both sides are concrete. The portfolio
    is the other half of that story and no longer built here: the ledger and the
    order ``Cache`` must write one store for the fill's single transaction to be
    single (ADR-0043 §4), so the ``Engine`` opens it beside the ``Cache`` from
    the ``store`` and ``Exchange`` it already holds. This root keeps the job
    ADR-0041 §7 gives it — a strategy receives its facade as an ``__init__``
    argument, exactly as it receives its ``Clock`` — and now *resolves* that
    facade off the engine rather than off a projection of its own.
    """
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

    This is the one place the parts are put together. ``build_engine`` calls it.
    So do the tests and the verify runner that register their own strategies.
    Some parts must reach more than one reader, and a copy of this wiring could
    miss one without any test failing.
    """
    clock = build_clock(config)
    store = build_store(config)
    # One view, handed to the engine and the venue, so the guard, the
    # portfolio, and the MARKET cap read the same mark (#714).
    marks = LatestMarks()
    # One book, handed to the venue and the engine, so the model and the venue
    # compute off the same input (ADR-0044 §2).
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
    # Any error counts. A user module that fails while it imports is as unusable
    # as one that is not there.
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
    # Always all three, even to a strategy that reads no portfolio. A fixed
    # signature is easier to document than a rule about who gets what
    # (ADR-0041 §7 as amended by ADR-0061).
    # Any error counts, as with the import. A constructor that raises fails
    # the same way on every restart, so it must exit 2, not 1.
    try:
        strategy = cls(emitter=emitter, portfolio=portfolio, settings=settings)
    except Exception as exc:
        raise StrategyLoadRefusal(
            f"strategy {strategy_id!r}: {config.strategy} raised while it was built: {exc!r}"
        ) from exc
    # The emitter and portfolio carry the entry's id, but the host keys on
    # the strategy's. A mismatch hides its fills from it and resumes its seq
    # from the wrong high-water after a restart (#442). A missing id refuses
    # too: as an AttributeError it would exit 1.
    own_id = getattr(strategy, "strategy_id", None)
    if own_id != strategy_id:
        raise StrategyLoadRefusal(
            f"strategy {strategy_id!r}: {config.strategy} calls itself "
            f"{own_id!r}. Set strategy_id from emitter.strategy_id."
        )
    # Read after construction, since it may come from the settings. The
    # method check cannot see it, and as an AttributeError it would exit 1.
    if not hasattr(strategy, "wake_interval_seconds"):
        raise StrategyLoadRefusal(
            f"strategy {strategy_id!r}: {config.strategy} has no "
            "wake_interval_seconds. Set it to None if the strategy never wakes."
        )
    refusal = wake_interval_refusal(strategy.wake_interval_seconds)
    if refusal is not None:
        raise StrategyLoadRefusal(f"strategy {strategy_id!r}: {refusal}")
    return strategy
