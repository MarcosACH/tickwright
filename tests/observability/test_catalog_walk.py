"""The catalog-walking contract: every named event has a path, every path a test.

"A state-affecting path with no named event is a defect" (ADR-0020) is only
enforceable if the catalog is walkable and each name is proven to be emitted by
a test that drives its real path. This module *is* that walk: one scenario per
``NamedEvent``, each exercising the shipped path end-to-end (no mocks of our own
classes), plus a coverage assertion that the walk names every catalog member —
so a future slice that adds a name without a path-and-test fails here. Each
scenario also checks that the record carries exactly its declared fields, each
holding a scalar value (#338).

The scenarios deliberately re-drive the paths in miniature rather than lean on
the layer suites, so the walk reads as a single, self-contained census of the
engine's observable surface.
"""

import asyncio
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from closed_sets import assert_covers_exactly
from hyperliquid_fakes import (
    ORACLE_REJECT,
    TEST_SIGNING_KEY,
    FakeConnector,
    FakeExchangeApi,
    FakeWsConnection,
    idle_ws,
    order_status_response,
    resting_response,
    trade,
    trades_frame,
)
from hyperliquid_flatten import CLOSE_OID, AnswersFirst, HeldShort, priced_frames, run_flatten
from ledgers import GENESIS, book_fill, checkpointer
from mark_outages import replay_rows, run_replay
from never_wakes import NeverWakes
from pydantic import SecretStr
from venue_doubles import (
    DERIVED_STATE,
    RECORDED_ENTRY_PRICE,
    LiveVenueDouble,
    VenueDouble,
    VenueLink,
    account_state,
)

from tickwright.adapters.bus import InMemoryBus
from tickwright.adapters.clock import ManualClock
from tickwright.adapters.paper import ImmediateFillModel, PaperExchange
from tickwright.adapters.store import SQLiteStore
from tickwright.domain import (
    AccountModeVerdict,
    AggressorSide,
    CancelSignal,
    Exchange,
    ExecutionReport,
    ExternalOrderRef,
    FillReport,
    InstrumentSpec,
    InvariantViolation,
    LeverageBook,
    LeverageSpec,
    LimitOrder,
    MarketTick,
    MarkTick,
    Order,
    OrderEvent,
    OrderFilled,
    OrderRef,
    OrderState,
    OrderStatusReport,
    PlaceOrder,
    PlaceSignal,
    PreTradeGuard,
    Side,
    Signal,
    VenueOpenOrder,
    VenueOrderView,
    VenueReadFailure,
    derive_cloid,
)
from tickwright.domain.enums import OrderType, TimeInForce
from tickwright.engine.cache import Cache
from tickwright.engine.checkpoint import Checkpointer
from tickwright.engine.execution import ExecutionManager
from tickwright.engine.exit_run import Flatten, OperatorCancelAll
from tickwright.engine.guard import RealGuard
from tickwright.engine.ledger_reconcile import LedgerReconciliation
from tickwright.engine.marks import LatestMarks
from tickwright.engine.reconcile import PassResult, ReconcileConfig, Reconciler
from tickwright.engine.runner import Engine
from tickwright.engine.strategy_host import StrategyHost
from tickwright.observability import NamedEvent
from tickwright.observability.catalog import FIELDS
from tickwright.observability.testing import capture_events
from tickwright.venues.hyperliquid import (
    HyperliquidConfig,
    HyperliquidExchange,
    HyperliquidFeed,
    HyperliquidUniverse,
)
from tickwright.venues.hyperliquid.transport import IpRateLimited

# What the processor chain puts on a record beside the event's own fields: the
# name, the level, and the ambient correlation ids (ADR-0020).
_CHAIN_KEYS = frozenset({"event", "log_level", "run_id", "signal_id", "cloid", "cycle"})

# The value types a declared field may carry: what every renderer prints the
# same way. ``bool`` is an ``int`` to ``isinstance``, so it rides along.
_SCALAR = (str, int, type(None))

_SPEC = InstrumentSpec(
    symbol="BTC", sz_decimals=3, max_decimals=6, max_sig_figs=5, min_notional=Decimal("10")
)


# --- Builders ----------------------------------------------------------------


def _tick(price: str = "42000") -> MarketTick:
    return MarketTick(
        ts_event=1_000,
        ts_init=1_000,
        symbol="BTC",
        price=Decimal(price),
        size=Decimal("10"),
        aggressor_side=AggressorSide.BUY,
        trade_id="t1",
        seq=0,
    )


def _market_signal(*, quantity: str = "0.5", seq: int = 1, side: Side = Side.BUY) -> PlaceSignal:
    return PlaceSignal(
        ts_event=1_000,
        ts_init=1_000,
        strategy_id="trivial",
        symbol="BTC",
        seq=seq,
        side=side,
        quantity=Decimal(quantity),
        order_type=OrderType.MARKET,
        time_in_force=TimeInForce.IOC,
    )


def _limit_signal(*, price: str, quantity: str = "0.5") -> PlaceSignal:
    return PlaceSignal(
        ts_event=1_000,
        ts_init=1_000,
        strategy_id="trivial",
        symbol="BTC",
        seq=1,
        side=Side.BUY,
        quantity=Decimal(quantity),
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.GTC,
        price=Decimal(price),
    )


def _saga(state: OrderState, *, cloid: str = "0xabc") -> Order:
    order = Order(
        cloid=cloid,
        strategy_id="trivial",
        signal_id="trivial:BTC:1",
        symbol="BTC",
        side=Side.BUY,
        quantity=Decimal("0.5"),
        order_type=OrderType.LIMIT,
    )
    order.state = state
    return order


def _status(status: OrderState, *, cloid: str = "0xabc") -> OrderStatusReport:
    return OrderStatusReport(
        ts_event=2_000, ts_init=2_000, cloid=cloid, symbol="BTC", status=status
    )


class _SilentExchange(VenueDouble):
    """A venue that accepts a placement and says nothing back — an order rests
    ``SUBMITTED`` so a synthetic status/fill can drive the next transition."""

    async def place(self, order: PlaceOrder) -> None:
        return None

    async def cancel(self, refs: Sequence[OrderRef | ExternalOrderRef]) -> None:
        return None

    async def fetch_order(self, ref: OrderRef) -> VenueOrderView | VenueReadFailure:
        return VenueReadFailure.SEND_FAILED


class _ForgetfulVenue(VenueDouble):
    """A venue that answers positively but has lost this order (``status=None``)."""

    async def place(self, order: PlaceOrder) -> None:
        raise AssertionError("the reconcile walk never places")

    async def cancel(self, refs: Sequence[OrderRef | ExternalOrderRef]) -> None:
        raise AssertionError("the reconcile walk never cancels")

    async def fetch_order(self, ref: OrderRef) -> VenueOrderView | VenueReadFailure:
        return VenueOrderView(status=None)


class _LiveShapedVenue(LiveVenueDouble):
    """A venue whose genesis is *ingested* rather than declared — so the startup
    barrier has an account row to create, and reads this venue to do it."""

    async def place(self, order: PlaceOrder) -> None:
        raise AssertionError("the materialisation walk never places")

    async def cancel(self, refs: Sequence[OrderRef | ExternalOrderRef]) -> None:
        raise AssertionError("the materialisation walk never cancels")

    async def fetch_order(self, ref: OrderRef) -> VenueOrderView | VenueReadFailure:
        return VenueOrderView(status=None)


class _DarkVenue(VenueDouble):
    """A venue whose reads all fail (``SEND_FAILED``) — the connectivity guard trips."""

    async def place(self, order: PlaceOrder) -> None:
        raise AssertionError("the frozen cycle never places")

    async def cancel(self, refs: Sequence[OrderRef | ExternalOrderRef]) -> None:
        raise AssertionError("the frozen cycle never cancels")

    async def fetch_order(self, ref: OrderRef) -> VenueOrderView | VenueReadFailure:
        return VenueReadFailure.SEND_FAILED


class _StrayVenue(VenueDouble):
    """A venue that still works ``0xabc`` with oid 77, whatever the saga says."""

    async def place(self, order: PlaceOrder) -> None:
        raise AssertionError("the stray walk never places")

    async def cancel(self, refs: Sequence[OrderRef | ExternalOrderRef]) -> None:
        return None

    async def fetch_order(self, ref: OrderRef) -> VenueOrderView | VenueReadFailure:
        return VenueOrderView(
            status=replace(_status(OrderState.LIVE, cloid=ref.cloid), venue_oid="77")
        )

    async def fetch_open_orders(self) -> list[VenueOpenOrder | ExternalOrderRef] | VenueReadFailure:
        return [VenueOpenOrder(symbol="BTC", cloid="0xabc", venue_oid="77")]


class _ExternalVenue(_StrayVenue):
    """A venue that lists ``0xabc`` but has no record of it for the saga's ref."""

    async def fetch_order(self, ref: OrderRef) -> VenueOrderView | VenueReadFailure:
        return VenueOrderView(status=None)


class _Strategy(NeverWakes):
    """A minimal strategy whose handlers raise, to exercise containment."""

    def __init__(self, strategy_id: str = "trivial") -> None:
        self.strategy_id = strategy_id

    async def on_tick(self, tick: MarketTick) -> None:
        raise KeyError("third-party bug")

    async def on_order_event(self, event: OrderEvent) -> None:
        return None

    def set_next_seq(self, next_seq: int) -> None:
        return None

    def snapshot(self) -> bytes:
        return b""

    def restore(self, data: bytes) -> None:
        raise ValueError("unknown snapshot version")


# --- Wiring ------------------------------------------------------------------


def _manager(
    bus: InMemoryBus,
    clock: ManualClock,
    exchange: Exchange,
    *,
    guard: PreTradeGuard | None = None,
    checks: Checkpointer | None = None,
) -> None:
    """Wire an ``ExecutionManager`` over ``exchange`` onto ``bus`` — the exchange
    must already share ``bus`` so its fills flow back to the manager."""
    manager = ExecutionManager(
        bus=bus,
        exchange=exchange,
        checkpointer=checks
        if checks is not None
        else checkpointer(SQLiteStore(":memory:"), clock=clock),
        guard=guard,
    )
    bus.subscribe(Signal, manager.on_signal)
    bus.subscribe(ExecutionReport, manager.on_execution_report)


def _reconciler(state: OrderState, venue: Exchange, config: ReconcileConfig) -> Reconciler:
    clock = ManualClock(start_ns=0)
    store = SQLiteStore(":memory:")
    store.checkpoint(_saga(state), ts_ns=500)
    cache = Cache(store=store)
    cache.rebuild()
    return Reconciler(
        bus=InMemoryBus(),
        clock=clock,
        exchange=venue,
        account=venue,
        cache=cache,
        config=config,
    )


# --- Scenarios: each drives one path that must emit its named event ----------


def _drive_market_fill() -> None:
    """MARKET order through the paper exchange: placed → submitted → filled."""
    bus = InMemoryBus()
    clock = ManualClock(start_ns=1_000)
    exchange = PaperExchange(
        bus=bus,
        clock=clock,
        fill_model=ImmediateFillModel(),
        genesis_collateral=GENESIS,
        account_net=dict,
        applied_fills=lambda cloid: (),
        resting_orders=list,
    )
    _manager(bus, clock, exchange)

    async def go() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(_market_signal())

    asyncio.run(go())


def _drive_partial_fill() -> None:
    bus = InMemoryBus()
    _manager(bus, ManualClock(start_ns=1_000), _SilentExchange())
    cloid = derive_cloid("trivial:BTC:1")

    async def go() -> None:
        await bus.publish(_market_signal(quantity="1.0"))  # rests SUBMITTED
        await bus.publish(
            FillReport(
                ts_event=2_000,
                ts_init=2_000,
                cloid=cloid,
                symbol="BTC",
                trade_id="f1",
                quantity=Decimal("0.4"),
                price=Decimal("42000"),
            )
        )

    asyncio.run(go())


def _drive_position_changes(*, closing: bool) -> Callable[[], None]:
    """A MARKET buy through the paper venue moves the ledger on the fill-apply
    path — ``position.opened``. A second, opposite fill on the same partition
    closes it, and the two names are the only place a position change is
    observable at all: it is an output derived from a fill already on the bus,
    never a bus event of its own (ADR-0045 §1)."""

    def scenario() -> None:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=1_000)
        exchange = PaperExchange(
            bus=bus,
            clock=clock,
            fill_model=ImmediateFillModel(),
            genesis_collateral=GENESIS,
            account_net=dict,
            applied_fills=lambda cloid: (),
            resting_orders=list,
        )
        _manager(bus, clock, exchange)

        async def go() -> None:
            await bus.publish(_tick("42000"))
            await bus.publish(_market_signal())
            if closing:
                await bus.publish(_market_signal(seq=2, side=Side.SELL))

        asyncio.run(go())

    return scenario


def _drive_position_changed() -> None:
    """Adding to an open position — the ``changed`` arm, which needs a *second*
    fill on the same side rather than a second order going the other way."""
    bus = InMemoryBus()
    clock = ManualClock(start_ns=1_000)
    exchange = PaperExchange(
        bus=bus,
        clock=clock,
        fill_model=ImmediateFillModel(),
        genesis_collateral=GENESIS,
        account_net=dict,
        applied_fills=lambda cloid: (),
        resting_orders=list,
    )
    _manager(bus, clock, exchange)

    async def go() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(_market_signal())
        await bus.publish(_market_signal(seq=2))

    asyncio.run(go())


def _drive_account_materialised() -> None:
    """A live first start: the startup barrier reads the venue account and
    creates the ledger's row from it (ADR-0042 §6, ADR-0043 §6). The venue
    declares no genesis — the live shape — so the row does not exist until the
    barrier makes it."""

    async def go() -> None:
        bus = InMemoryBus()
        clock = ManualClock()
        engine = Engine(
            bus=bus,
            clock=clock,
            store=SQLiteStore(":memory:"),
            exchange=_LiveShapedVenue(),
            feed=_IdleFeed(),
        )
        run = asyncio.create_task(engine.run())
        await engine.stop()
        assert await run == 0

    asyncio.run(go())


def _drive_denied() -> None:
    store = SQLiteStore(":memory:")
    guard = RealGuard(specs={"BTC": _SPEC}, store=store, clock=ManualClock(start_ns=1_000))
    bus = InMemoryBus()
    _manager(bus, ManualClock(start_ns=1_000), _SilentExchange(), guard=guard)

    async def go() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(_limit_signal(price="100", quantity="0.05"))  # below min notional

    asyncio.run(go())


def _drive_status(*statuses: OrderState) -> Callable[[], None]:
    def scenario() -> None:
        bus = InMemoryBus()
        _manager(bus, ManualClock(start_ns=1_000), _SilentExchange())
        cloid = derive_cloid("trivial:BTC:1")

        async def go() -> None:
            await bus.publish(_market_signal())  # rests SUBMITTED
            for status in statuses:
                await bus.publish(_status(status, cloid=cloid))

        asyncio.run(go())

    return scenario


def _drive_kill_switch(*, reset: bool) -> Callable[[], None]:
    def scenario() -> None:
        guard = RealGuard(specs={"BTC": _SPEC}, store=SQLiteStore(":memory:"), clock=ManualClock())
        guard.trip_kill_switch("operator halt")
        if reset:
            guard.reset_kill_switch()

    return scenario


def _drive_kill_switch_restored() -> None:
    # A second guard on the same store is a restart: it loads the halt.
    store = SQLiteStore(":memory:")
    RealGuard(specs={"BTC": _SPEC}, store=store, clock=ManualClock()).trip_kill_switch("halt")
    RealGuard(specs={"BTC": _SPEC}, store=store, clock=ManualClock())


def _drive_strategy_error() -> None:
    bus = InMemoryBus()
    store = SQLiteStore(":memory:")
    host = StrategyHost(bus=bus, clock=ManualClock(), store=store)
    host.register(_Strategy(), symbols={"BTC"})
    host.start()

    async def go() -> None:
        await bus.publish(_tick("42000"))

    asyncio.run(go())


def _drive_snapshot_incompatible() -> None:
    store = SQLiteStore(":memory:")
    store.save_strategy_snapshot("trivial", b"old-shape", ts_ns=1_000)
    host = StrategyHost(bus=InMemoryBus(), clock=ManualClock(), store=store)
    host.register(_Strategy(), symbols={"BTC"})
    host.start()  # restore() raises → strategy.snapshot_incompatible


def _drive_foreign_cancel() -> None:
    bus = InMemoryBus()
    _manager(bus, ManualClock(start_ns=1_000), _SilentExchange())

    async def go() -> None:
        await bus.publish(_market_signal())  # trivial's order rests SUBMITTED
        await bus.publish(
            CancelSignal(
                ts_event=2_000,
                ts_init=2_000,
                strategy_id="other",
                symbol="BTC",
                seq=1,
                target_signal_id="trivial:BTC:1",
            )
        )

    asyncio.run(go())


def _drive_inflight_reconciled() -> None:
    config = ReconcileConfig(inflight_interval_seconds=5.0, inflight_max_attempts=1)
    reconciler = _reconciler(OrderState.SUBMITTED, _ForgetfulVenue(), config)
    assert asyncio.run(reconciler.reconcile_inflight()) is PassResult.PROVED


def _drive_recency_skipped() -> None:
    clock = ManualClock(start_ns=1_000_000_000)
    store = SQLiteStore(":memory:")
    cache = Cache(store=store)
    # An in-session checkpoint makes the saga's recency known and fresh, so an
    # absent venue read is skipped inside the protection window (ADR-0011 inv 3).
    cache.checkpoint(_saga(OrderState.LIVE), ts_ns=clock.timestamp_ns())
    reconciler = Reconciler(
        bus=InMemoryBus(),
        clock=clock,
        exchange=_ForgetfulVenue(),
        account=_ForgetfulVenue(),
        cache=cache,
        config=ReconcileConfig(recent_order_protection_seconds=30.0, ghost_grace_seconds=90.0),
    )
    assert asyncio.run(reconciler.reconcile_open_orders()) is PassResult.PROVED


def _drive_ghost_reconciled() -> None:
    clock = ManualClock(start_ns=0)
    store = SQLiteStore(":memory:")
    store.checkpoint(_saga(OrderState.LIVE), ts_ns=500)
    cache = Cache(store=store)
    cache.rebuild()  # store-recovered: recency unknown, only the grace window guards
    reconciler = Reconciler(
        bus=InMemoryBus(),
        clock=clock,
        exchange=_ForgetfulVenue(),
        account=_ForgetfulVenue(),
        cache=cache,
        config=ReconcileConfig(ghost_grace_seconds=90.0),
    )

    async def go() -> None:
        # The first pass arms the grace clock. The second sees continuous absence → ghost.
        assert await reconciler.reconcile_open_orders() is PassResult.PROVED
        await clock.sleep(91.0)
        assert await reconciler.reconcile_open_orders() is PassResult.PROVED

    asyncio.run(go())


def _drive_frozen() -> None:
    reconciler = _reconciler(OrderState.SUBMITTED, _DarkVenue(), ReconcileConfig())
    assert asyncio.run(reconciler.reconcile_inflight()) is PassResult.FAILED


def _drive_stray_cancelled() -> None:
    reconciler = _reconciler(OrderState.FAILED, _StrayVenue(), ReconcileConfig())
    assert asyncio.run(reconciler.reconcile_open_orders()) is PassResult.PROVED


def _drive_external_order() -> None:
    reconciler = _reconciler(OrderState.FAILED, _ExternalVenue(), ReconcileConfig())
    assert asyncio.run(reconciler.reconcile_open_orders()) is PassResult.PROVED


def _drive_exchange_request_failed() -> None:
    """A live placement whose transport fails: the adapter names the failure
    and emits no report — the send window's truth is unknown, and
    reconcile-by-cloid owns it (``HyperliquidExchange``, ADR-0008 rule 2)."""

    async def go() -> None:
        exchange = HyperliquidExchange(
            config=HyperliquidConfig(
                testnet=True,
                symbols=["BTC"],
                signing_key=SecretStr(TEST_SIGNING_KEY),
            ),
            bus=InMemoryBus(),
            clock=ManualClock(),
            marks=LatestMarks(),
            universe=HyperliquidUniverse(specs={"BTC": _SPEC}, asset_indices={"BTC": 0}),
            startup_timeout_seconds=60.0,
            cut_part_wait_seconds=30.0,
            post=FakeExchangeApi({"order": ConnectionError("connection refused")}),
        )
        await exchange.place(
            LimitOrder(
                cloid=derive_cloid("walk:BTC:1"),
                symbol="BTC",
                side=Side.BUY,
                quantity=Decimal("0.5"),
                time_in_force=TimeInForce.GTC,
                price=Decimal("100"),
            )
        )

    asyncio.run(go())


def _drive_exchange_action_rejected() -> None:
    """A live placement the venue refuses at the action envelope (bad
    nonce/signature/rate-limit): the adapter names the refusal and emits no
    terminal — reconcile-by-cloid owns the in-flight order (``HyperliquidExchange``,
    ADR-0008 rule 2)."""

    async def go() -> None:
        exchange = HyperliquidExchange(
            config=HyperliquidConfig(
                testnet=True,
                symbols=["BTC"],
                signing_key=SecretStr(TEST_SIGNING_KEY),
            ),
            bus=InMemoryBus(),
            clock=ManualClock(),
            marks=LatestMarks(),
            universe=HyperliquidUniverse(specs={"BTC": _SPEC}, asset_indices={"BTC": 0}),
            startup_timeout_seconds=60.0,
            cut_part_wait_seconds=30.0,
            post=FakeExchangeApi({"order": {"status": "err", "response": "Invalid nonce"}}),
        )
        await exchange.place(
            LimitOrder(
                cloid=derive_cloid("walk:BTC:1"),
                symbol="BTC",
                side=Side.BUY,
                quantity=Decimal("0.5"),
                time_in_force=TimeInForce.GTC,
                price=Decimal("100"),
            )
        )

    asyncio.run(go())


def _drive_exchange_order_rejected() -> None:
    """A live placement the venue judges and refuses: the adapter names the
    prices it sent beside the venue's reason (``HyperliquidExchange``, #601)."""
    _place_answered_with_error("Price too far")


def _drive_exchange_order_unmatched() -> None:
    """A live IOC order that matches nothing: the adapter logs the venue's text
    and its prices, though the saga ends CANCELLED (``HyperliquidExchange``, #632)."""
    _place_answered_with_error("Order could not immediately match against any resting orders.")


def _place_answered_with_error(error: str) -> None:
    """Place one live order that the venue answers with a per-order ``error``."""
    refusal = {
        "status": "ok",
        "response": {"type": "order", "data": {"statuses": [{"error": error}]}},
    }

    async def go() -> None:
        exchange = HyperliquidExchange(
            config=HyperliquidConfig(
                testnet=True,
                symbols=["BTC"],
                signing_key=SecretStr(TEST_SIGNING_KEY),
            ),
            bus=InMemoryBus(),
            clock=ManualClock(),
            marks=LatestMarks(),
            universe=HyperliquidUniverse(specs={"BTC": _SPEC}, asset_indices={"BTC": 0}),
            startup_timeout_seconds=60.0,
            cut_part_wait_seconds=30.0,
            post=FakeExchangeApi({"order": refusal}),
        )
        await exchange.place(
            LimitOrder(
                cloid=derive_cloid("walk:BTC:1"),
                symbol="BTC",
                side=Side.BUY,
                quantity=Decimal("0.5"),
                time_in_force=TimeInForce.GTC,
                price=Decimal("100"),
            )
        )

    asyncio.run(go())


def _drive_exchange_spot_order_skipped() -> None:
    """A live open-orders read that lists a spot order: the adapter leaves it
    out of the list and names it, because the engine trades perps only (#470)."""

    async def go() -> None:
        exchange = HyperliquidExchange(
            config=HyperliquidConfig(
                testnet=True,
                symbols=["BTC"],
                signing_key=SecretStr(TEST_SIGNING_KEY),
            ),
            bus=InMemoryBus(),
            clock=ManualClock(),
            marks=LatestMarks(),
            universe=HyperliquidUniverse(specs={"BTC": _SPEC}, asset_indices={"BTC": 0}),
            startup_timeout_seconds=60.0,
            cut_part_wait_seconds=30.0,
            post=FakeExchangeApi(
                {"frontendOpenOrders": [{"coin": "@107", "oid": 903, "cloid": None}]}
            ),
        )
        assert await exchange.fetch_open_orders() == []

    asyncio.run(go())


def _drive_exchange_leverage_unchanged() -> None:
    """A live boot whose venue already agrees: the leverage push declines to
    write and names the symbol it left alone (``preflight``, ADR-0044 §7).

    The skip branch is the only path that emits this — a no-op ``updateLeverage``
    answers with the same ``ok`` envelope a real change does — so the account
    read has to come back holding a position at exactly the configured pair.
    ``1x``/isolated is that pair here because ``_SPEC`` publishes no larger cap,
    and §9's bound runs ahead of the push."""

    async def go() -> None:
        exchange = HyperliquidExchange(
            config=HyperliquidConfig(
                testnet=True,
                symbols=["BTC"],
                signing_key=SecretStr(TEST_SIGNING_KEY),
            ),
            bus=InMemoryBus(),
            clock=ManualClock(),
            marks=LatestMarks(),
            universe=HyperliquidUniverse(specs={"BTC": _SPEC}, asset_indices={"BTC": 0}),
            startup_timeout_seconds=60.0,
            cut_part_wait_seconds=30.0,
            # ``start()`` also opens the funding socket (#300), not this walk's.
            connect=idle_ws,
            post=FakeExchangeApi(
                {
                    "userAbstraction": "disabled",
                    "clearinghouseState": {
                        "assetPositions": [
                            {
                                "position": {
                                    "coin": "BTC",
                                    "leverage": {"type": "isolated", "value": 1},
                                }
                            }
                        ]
                    },
                }
            ),
            leverage=LeverageBook(entries={"BTC": LeverageSpec(mode="isolated", leverage=1)}),
        )
        await exchange.start()

    asyncio.run(go())


class _IdleFeed:
    """A feed with nothing to say — the lifecycle walk needs the ordered
    startup, not ticks. A ``MarketFeed`` double at the venue boundary."""

    def __init__(self) -> None:
        self.running = asyncio.Event()

    def add_symbols(self, symbols: Iterable[str]) -> None:
        return None

    async def start(self) -> None:
        return None

    async def run(self) -> None:
        self.running.set()

    async def stop(self) -> None:
        return None


class _PoisonedFeed:
    """A feed whose read loop breaks an engine assumption — the fail-fast class."""

    def add_symbols(self, symbols: Iterable[str]) -> None:
        return None

    async def start(self) -> None:
        return None

    async def run(self) -> None:
        raise InvariantViolation("the read loop broke an engine assumption")

    async def stop(self) -> None:
        return None


def _drive_engine_faulted() -> None:
    """An ``InvariantViolation`` in a supervised task: cancel, fault, exit 1."""

    async def go() -> None:
        bus = InMemoryBus()
        clock = ManualClock()
        engine = Engine(
            bus=bus,
            clock=clock,
            store=SQLiteStore(":memory:"),
            exchange=PaperExchange(
                bus=bus,
                clock=clock,
                fill_model=ImmediateFillModel(),
                genesis_collateral=GENESIS,
                account_net=dict,
                applied_fills=lambda cloid: (),
                resting_orders=list,
            ),
            feed=_PoisonedFeed(),
        )
        assert await engine.run() == 1

    asyncio.run(go())


class _StoreThatBreaksOnClose(SQLiteStore):
    """An in-memory store whose ``close`` fails — the fault-teardown hook that
    breaks. A ``Store`` at the boundary; every other method is the real one."""

    def close(self) -> None:
        raise RuntimeError("store close broke during fault teardown")


def _drive_engine_stop_hook_failed() -> None:
    """A fault whose best-effort teardown hits a hook that raises: the break is
    recorded (never swallowed silently), and the fault still exits non-zero."""

    async def go() -> None:
        bus = InMemoryBus()
        clock = ManualClock()
        engine = Engine(
            bus=bus,
            clock=clock,
            store=_StoreThatBreaksOnClose(":memory:"),
            exchange=PaperExchange(
                bus=bus,
                clock=clock,
                fill_model=ImmediateFillModel(),
                genesis_collateral=GENESIS,
                account_net=dict,
                applied_fills=lambda cloid: (),
                resting_orders=list,
            ),
            feed=_PoisonedFeed(),
        )
        assert await engine.run() == 1

    asyncio.run(go())


def _drive_engine_lifecycle() -> None:
    """One supervised startup-and-stop: barrier cleared, feed started, stopped (ADR-0024)."""

    async def go() -> None:
        bus = InMemoryBus()
        clock = ManualClock()
        feed = _IdleFeed()
        engine = Engine(
            bus=bus,
            clock=clock,
            store=SQLiteStore(":memory:"),
            exchange=PaperExchange(
                bus=bus,
                clock=clock,
                fill_model=ImmediateFillModel(),
                genesis_collateral=GENESIS,
                account_net=dict,
                applied_fills=lambda cloid: (),
                resting_orders=list,
            ),
            feed=feed,
        )
        run = asyncio.create_task(engine.run())
        # A stop during boot starts no feed, so this waits for the feed (#604).
        await asyncio.wait_for(feed.running.wait(), timeout=5)
        await engine.stop()
        assert await run == 0

    asyncio.run(go())


def _used_store(clock: ManualClock) -> SQLiteStore:
    """A store an engine has booted on. An exit run refuses one with no account row (ADR-0052)."""
    store = SQLiteStore(":memory:")
    checkpointer(store, clock=clock).recover()
    return store


def _drive_exit_finished() -> None:
    """One operator cancel all on an empty paper account (ADR-0060)."""
    bus = InMemoryBus()
    clock = ManualClock()
    engine = Engine(
        bus=bus,
        clock=clock,
        store=_used_store(clock),
        exchange=PaperExchange(
            bus=bus,
            clock=clock,
            fill_model=ImmediateFillModel(),
            genesis_collateral=GENESIS,
            account_net=dict,
            applied_fills=lambda cloid: (),
            resting_orders=list,
        ),
        feed=_IdleFeed(),
        exit_job=OperatorCancelAll(),
    )
    assert asyncio.run(engine.run()) == 0


def _drive_exit_unguarded() -> None:
    """One flatten on an empty paper account under the default noop guard (ADR-0053)."""
    bus = InMemoryBus()
    clock = ManualClock()
    engine = Engine(
        bus=bus,
        clock=clock,
        store=_used_store(clock),
        exchange=PaperExchange(
            bus=bus,
            clock=clock,
            fill_model=ImmediateFillModel(),
            genesis_collateral=GENESIS,
            account_net=dict,
            applied_fills=lambda cloid: (),
            resting_orders=list,
        ),
        feed=_IdleFeed(),
        exit_job=Flatten(feed_ends=True),
    )
    assert asyncio.run(engine.run()) == 0


def _drive_flatten_gave_up() -> None:
    """One flatten of a position the idle feed never prices, so every attempt is dry (ADR-0056)."""
    bus = InMemoryBus()
    clock = ManualClock()
    engine = Engine(
        bus=bus,
        clock=clock,
        store=_used_store(clock),
        exchange=PaperExchange(
            bus=bus,
            clock=clock,
            fill_model=ImmediateFillModel(),
            genesis_collateral=GENESIS,
            account_net=lambda: {"BTC": Decimal("0.02")},
            applied_fills=lambda cloid: (),
            resting_orders=list,
        ),
        feed=_IdleFeed(),
        exit_job=Flatten(feed_ends=True),
    )
    assert asyncio.run(engine.run()) == 1


def _drive_flatten_rate_limited() -> None:
    """One Hyperliquid flatten whose first close the venue refuses over the IP limit (ADR-0056)."""
    venue = AnswersFirst(IpRateLimited("429 from the venue"))
    exit_code, _, _ = run_flatten(":memory:", venue, priced_frames())
    assert exit_code == 0


def _drive_flatten_price_refused() -> None:
    """One Hyperliquid flatten whose first close the venue rejects against its oracle (ADR-0056)."""
    exit_code, _, _ = run_flatten(":memory:", AnswersFirst(ORACLE_REJECT), priced_frames())
    assert exit_code == 0


class _RestsAndNeverEnds(HeldShort):
    """The close rests, and every read by cloid says it is still open (#630)."""

    def order(self, payload: dict) -> object:
        return resting_response(oid=CLOSE_OID)

    def order_status(self, payload: dict) -> dict:
        return order_status_response(
            cloid=payload["oid"],
            oid=CLOSE_OID,
            coin="HYPE",
            placed_ms=self.clock.timestamp_ns() // 1_000_000,
            reduce_only=True,
            tif="Ioc",
        )


def _drive_flatten_verdict_wait() -> None:
    """One Hyperliquid flatten whose close no reconcile pass can end (ADR-0060, #630)."""
    exit_code, _, _ = run_flatten(":memory:", _RestsAndNeverEnds(), priced_frames())
    assert exit_code == 1


def _drive_exit_refused() -> None:
    """One operator cancel all on a store another engine holds (ADR-0060)."""
    with tempfile.TemporaryDirectory() as tmp, SQLiteStore(Path(tmp) / "saga.db") as holder:
        assert holder.lock() is None
        bus = InMemoryBus()
        clock = ManualClock()
        engine = Engine(
            bus=bus,
            clock=clock,
            store=SQLiteStore(Path(tmp) / "saga.db"),
            exchange=PaperExchange(
                bus=bus,
                clock=clock,
                fill_model=ImmediateFillModel(),
                genesis_collateral=GENESIS,
                account_net=dict,
                applied_fills=lambda cloid: (),
                resting_orders=list,
            ),
            feed=_IdleFeed(),
            exit_job=OperatorCancelAll(),
        )
        assert asyncio.run(engine.run()) == 2


def _drive_exit_new_store() -> None:
    """One operator cancel all on a fresh store, with --new-store (ADR-0052)."""
    bus = InMemoryBus()
    clock = ManualClock()
    engine = Engine(
        bus=bus,
        clock=clock,
        store=SQLiteStore(":memory:"),
        exchange=PaperExchange(
            bus=bus,
            clock=clock,
            fill_model=ImmediateFillModel(),
            genesis_collateral=GENESIS,
            account_net=dict,
            applied_fills=lambda cloid: (),
            resting_orders=list,
        ),
        feed=_IdleFeed(),
        exit_job=OperatorCancelAll(new_store=True),
    )
    assert asyncio.run(engine.run()) == 0


class _DeafToCancels(VenueLink):
    """A venue that never receives a cancel, so its orders stay resting."""

    async def cancel(self, refs: Sequence[OrderRef | ExternalOrderRef]) -> None:
        return None


def _drive_cancel_all_orders_remain() -> None:
    """One resting order survives both cancels of an operator cancel all (ADR-0060)."""
    bus = InMemoryBus()
    clock = ManualClock()
    paper = PaperExchange(
        bus=bus,
        clock=clock,
        fill_model=ImmediateFillModel(),
        genesis_collateral=GENESIS,
        account_net=dict,
        applied_fills=lambda cloid: (),
        resting_orders=list,
    )
    engine = Engine(
        bus=bus,
        clock=clock,
        store=_used_store(clock),
        exchange=_DeafToCancels(paper),
        feed=_IdleFeed(),
        exit_job=OperatorCancelAll(),
    )

    async def go() -> int:
        await bus.publish(_tick())
        await paper.place(
            LimitOrder(
                cloid="0xabc",
                symbol="BTC",
                side=Side.BUY,
                quantity=Decimal("0.1"),
                time_in_force=TimeInForce.GTC,
                price=Decimal("30000"),
            )
        )
        return await engine.run()

    assert asyncio.run(go()) == 1


def _drive_feed_lagged() -> None:
    """A stalled consumer while more BTC trades arrive: the live feed conflates
    at ingress — keep-latest-per-symbol — and names the drop (ADR-0023)."""

    async def go() -> None:
        bus = InMemoryBus()
        clock = ManualClock()
        release = asyncio.Event()
        stalled = asyncio.Event()

        async def slow_consumer(tick: MarketTick) -> None:
            stalled.set()
            await release.wait()

        bus.subscribe(MarketTick, slow_consumer)
        connection = FakeWsConnection(
            [
                trades_frame(trade("BTC", "42000", 1)),
                trades_frame(trade("BTC", "42001", 2)),
                trades_frame(trade("BTC", "42002", 3)),
            ]
        )

        feed = HyperliquidFeed(
            config=HyperliquidConfig(symbols=["BTC"]),
            bus=bus,
            clock=clock,
            connect=connection.connect,
        )
        await feed.start()
        run = asyncio.create_task(feed.run())
        await stalled.wait()
        # While the first publish is stuck, 42001 lands unpublished and 42002
        # supersedes it — the drop that emits feed.lagged.
        await connection.drained.wait()
        release.set()
        await feed.stop()
        await run

    asyncio.run(go())


def _drive_feed_frame_dropped() -> None:
    """A malformed trades frame reaches the live feed: it is skipped and named
    (``feed.frame_dropped``, ADR-0023), and the good frame after it still ticks
    through — the engine is never faulted by one bad row."""

    async def go() -> None:
        bus = InMemoryBus()
        clock = ManualClock()
        ticked = asyncio.Event()

        async def record(tick: MarketTick) -> None:
            ticked.set()

        bus.subscribe(MarketTick, record)
        connection = FakeWsConnection(
            [
                trades_frame({"coin": "BTC", "side": "B", "px": "not-a-number"}),
                trades_frame(trade("BTC", "100", 1)),
            ]
        )

        feed = HyperliquidFeed(
            config=HyperliquidConfig(symbols=["BTC"]),
            bus=bus,
            clock=clock,
            connect=connection.connect,
        )
        await feed.start()
        run = asyncio.create_task(feed.run())
        await ticked.wait()  # the good frame landed → the feed survived the bad one
        await feed.stop()
        await run

    asyncio.run(go())


def _drive_venue_socket_dropped() -> None:
    """The venue hangs up the feed's socket. The drop is named
    (``venue.socket_dropped``, #672) and the feed reconnects on a fresh one."""

    async def go() -> None:
        dropped = FakeWsConnection([], drop_when_drained=True)
        spare = FakeWsConnection([])
        feed = HyperliquidFeed(
            config=HyperliquidConfig(symbols=["BTC"]),
            bus=InMemoryBus(),
            clock=ManualClock(),
            connect=FakeConnector([dropped, spare]),
        )
        await feed.start()
        run = asyncio.create_task(feed.run())
        await spare.drained.wait()  # the reconnect landed
        await feed.stop()
        await run

    asyncio.run(go())


def _drive_venue_outage() -> None:
    """The venue hangs up the feed's socket and refuses the first reconnect.
    The refusal is named (``venue.reconnect_failed``, #726). The next try
    lands, and that is named too (``venue.reconnected``, #737)."""

    async def go() -> None:
        dropped = FakeWsConnection([], drop_when_drained=True)
        spare = FakeWsConnection([])
        feed = HyperliquidFeed(
            config=HyperliquidConfig(symbols=["BTC"]),
            bus=InMemoryBus(),
            clock=ManualClock(),
            connect=FakeConnector([dropped, ConnectionRefusedError("down"), spare]),
        )
        await feed.start()
        run = asyncio.create_task(feed.run())
        await spare.drained.wait()  # the second reconnect landed
        await feed.stop()
        await run

    asyncio.run(go())


def _drive_mark_outage() -> None:
    """A replay with two minutes between two marks, then one more row. The
    engine names the outage (``feed.mark_stale``) and its end
    (``feed.mark_resumed``, #717)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = replay_rows(Path(tmp), [("BTC", 0), ("BTC", 120), ("BTC", 130)])
        run_replay(path, traded={"BTC"}, last_offset=130)


def _drive_account_reconciled() -> None:
    """One account-grain cycle against a venue snapshot: the ledger is
    cross-checked, the pass is named (``account.reconciled``, ADR-0034), and the
    Tier-1 gap it finds is healed and named too (``account.healed``).

    Both names fall out of the one cycle because the snapshot carries a position
    the ledger has never seen — materialisation opens a cash line and no book —
    so this pass is a real divergence rather than a staged one, and the heal it
    books is the record's own path.

    Live-shaped by construction — a ledger whose genesis was ingested from the
    venue — because paper has no second account for a cycle to compare against
    and so never schedules one."""

    async def go() -> None:
        venue = _LiveShapedVenue()
        keeper = Checkpointer(
            spec=venue.account_spec(), store=SQLiteStore(":memory:"), clock=ManualClock()
        )
        keeper.recover()
        keeper.portfolio.materialise(DERIVED_STATE)
        cycle = LedgerReconciliation(exchange=venue, checkpointer=keeper)
        # A gap heals on the second pass that finds it (#574).
        await cycle.reconcile_account()
        await cycle.reconcile_account()

    asyncio.run(go())


def _drive_account_mode_unverified() -> None:
    """The same cycle, against a venue whose account abstraction mode no longer
    verifies: the Tier-1 cash heal is refused and the refusal is named
    (``account.mode_unverified``, ADR-0046 §4).

    The pass still finds its divergence and still records itself — this is a
    freeze of the account-grain cross-check, not a fault — so the name arrives
    off the same healthy cycle rather than a broken one.

    The venue's equity is moved off the one the ledger was materialised from,
    because the guard runs *only* where there is a cash heal to make: a snapshot
    agreeing on cash reaches no mode read at all, which is the affordability
    ADR-0046 §4 is built on and would leave this scenario silently driving
    nothing."""

    class _SwitchedVenue(_LiveShapedVenue):
        async def verify_account_mode(self) -> AccountModeVerdict:
            return AccountModeVerdict.CHANGED

    async def go() -> None:
        venue = _SwitchedVenue(state=account_state("30.0", "-0.034"))
        keeper = Checkpointer(
            spec=venue.account_spec(), store=SQLiteStore(":memory:"), clock=ManualClock()
        )
        keeper.recover()
        keeper.portfolio.materialise(DERIVED_STATE)
        cycle = LedgerReconciliation(exchange=venue, checkpointer=keeper)
        # The mode is read only before a heal, so on the second pass (#574).
        await cycle.reconcile_account()
        await cycle.reconcile_account()

    asyncio.run(go())


def _drive_account_reconcile_frozen() -> None:
    """The account cycle's anchor read fails: the cycle freezes, heals nothing
    and says so (``account.reconcile_frozen``, ADR-0011 inv 1) — the record an
    operator needs to tell a cross-check that stopped from a book that agreed."""

    async def go() -> None:
        venue = _LiveShapedVenue(state=None)
        keeper = Checkpointer(
            spec=venue.account_spec(), store=SQLiteStore(":memory:"), clock=ManualClock()
        )
        keeper.recover()
        await LedgerReconciliation(exchange=venue, checkpointer=keeper).reconcile_account()

    asyncio.run(go())


def _drive_valuation_divergence() -> None:
    """The same account cycle, against a snapshot whose *valuation* disagrees:
    the recomputed equity is outside the band and the gap is alerted rather than
    healed (``valuation.divergence``, ADR-0040 §6).

    The venue's equity and its unrealized leg are moved **together**, so that
    ``venue_cash`` lands back on the line the ledger was materialised at. That
    is what keeps the scenario driving the path it names: a cash gap is Tier-1,
    and a Tier-1 finding at the account grain suppresses exactly this alert.

    The ledger holds the venue's 0.002 BTC too, booked at the recorded entry
    and marked so its uPnL is the healthy snapshot's. Flat, the size gap would
    be Tier-1 and would explain the equity gap as the same missed fill in
    dollars (ADR-0040 §6 rule (1), #322). The mark is stamped at the clock's
    own instant, so the figure is not stale either."""

    async def go() -> None:
        venue = _LiveShapedVenue(state=account_state("26.9264", "0.966"))
        keeper = Checkpointer(
            spec=venue.account_spec(), store=SQLiteStore(":memory:"), clock=ManualClock()
        )
        keeper.recover()
        keeper.portfolio.materialise(DERIVED_STATE)
        book_fill(
            keeper.portfolio,
            OrderFilled(
                ts_event=0,
                ts_init=0,
                cloid="0xalpha-BTC-1",
                strategy_id="alpha",
                signal_id="alpha:BTC:1",
                symbol="BTC",
                trade_id="BTC-1",
                quantity=Decimal("0.002"),
                price=RECORDED_ENTRY_PRICE,
                cum_qty=Decimal("0.002"),
                fee=Decimal("0"),
            ),
            side=Side.BUY,
        )
        # 64,792 puts 0.002 BTC entered at 64,809 at the snapshot's own −0.034.
        keeper.portfolio.observe_mark(
            MarkTick(ts_event=0, ts_init=0, symbol="BTC", price=Decimal("64792"))
        )
        await LedgerReconciliation(exchange=venue, checkpointer=keeper).reconcile_account()

    asyncio.run(go())


def _drive_leverage_divergence() -> None:
    """The same account cycle, against a venue holding the position at a pair
    config never asked for: the drift is alerted and nothing is written back
    (``leverage.divergence``, ADR-0044 §10).

    The snapshot is the healthy one with its **setting** moved and every figure
    left alone, which is the whole point of the check — a leverage change never
    re-margins an open position, so a body that also moved ``marginUsed`` would
    be driving this name off a divergence some other tier would have caught."""

    async def go() -> None:
        drifted = replace(
            DERIVED_STATE,
            positions=tuple(
                replace(position, leverage=LeverageSpec(mode="cross", leverage=5))
                for position in DERIVED_STATE.positions
            ),
        )
        venue = _LiveShapedVenue(state=drifted)
        keeper = Checkpointer(
            spec=venue.account_spec(), store=SQLiteStore(":memory:"), clock=ManualClock()
        )
        keeper.recover()
        keeper.portfolio.materialise(DERIVED_STATE)
        await LedgerReconciliation(exchange=venue, checkpointer=keeper).reconcile_account()

    asyncio.run(go())


# --- The catalog walk --------------------------------------------------------

# Every NamedEvent → a scenario that drives its real path. Several of the saga
# events fall out of one lifecycle scenario; a status scenario is parametrized by
# the transition it feeds. A name missing from this map fails the coverage test.
SCENARIOS: dict[NamedEvent, Callable[[], None]] = {
    NamedEvent.ORDER_PLACED: _drive_market_fill,
    NamedEvent.ORDER_SUBMITTED: _drive_market_fill,
    NamedEvent.ORDER_FILLED: _drive_market_fill,
    NamedEvent.ORDER_PARTIALLY_FILLED: _drive_partial_fill,
    NamedEvent.ORDER_DENIED: _drive_denied,
    NamedEvent.ORDER_LIVE: _drive_status(OrderState.LIVE),
    NamedEvent.ORDER_REJECTED: _drive_status(OrderState.REJECTED),
    NamedEvent.ORDER_FAILED: _drive_status(OrderState.FAILED),
    NamedEvent.ORDER_CANCELLED: _drive_status(OrderState.LIVE, OrderState.CANCELLED),
    # A FILLED or CANCELLED saga keeps the answer's oid and logs nothing (#666).
    NamedEvent.ORDER_PLACE_ANSWER_AFTER_TERMINAL: _drive_status(OrderState.FAILED, OrderState.LIVE),
    NamedEvent.POSITION_OPENED: _drive_position_changes(closing=False),
    NamedEvent.POSITION_CHANGED: _drive_position_changed,
    NamedEvent.POSITION_CLOSED: _drive_position_changes(closing=True),
    NamedEvent.ACCOUNT_MATERIALISED: _drive_account_materialised,
    NamedEvent.FEED_LAGGED: _drive_feed_lagged,
    NamedEvent.FEED_FRAME_DROPPED: _drive_feed_frame_dropped,
    NamedEvent.FEED_MARK_STALE: _drive_mark_outage,
    NamedEvent.FEED_MARK_RESUMED: _drive_mark_outage,
    NamedEvent.VENUE_SOCKET_DROPPED: _drive_venue_socket_dropped,
    NamedEvent.VENUE_RECONNECT_FAILED: _drive_venue_outage,
    NamedEvent.VENUE_RECONNECTED: _drive_venue_outage,
    NamedEvent.ENGINE_BARRIER_CLEARED: _drive_engine_lifecycle,
    NamedEvent.ENGINE_FEED_STARTED: _drive_engine_lifecycle,
    NamedEvent.ENGINE_FAULTED: _drive_engine_faulted,
    NamedEvent.ENGINE_STOP_HOOK_FAILED: _drive_engine_stop_hook_failed,
    NamedEvent.ENGINE_STOPPED: _drive_engine_lifecycle,
    NamedEvent.EXIT_REFUSED: _drive_exit_refused,
    NamedEvent.EXIT_NEW_STORE: _drive_exit_new_store,
    NamedEvent.EXIT_FINISHED: _drive_exit_finished,
    NamedEvent.EXIT_UNGUARDED: _drive_exit_unguarded,
    NamedEvent.CANCEL_ALL_ORDERS_REMAIN: _drive_cancel_all_orders_remain,
    NamedEvent.FLATTEN_DRY_ATTEMPT: _drive_flatten_gave_up,
    NamedEvent.FLATTEN_GAVE_UP: _drive_flatten_gave_up,
    NamedEvent.FLATTEN_RATE_LIMITED: _drive_flatten_rate_limited,
    NamedEvent.FLATTEN_PRICE_REFUSED: _drive_flatten_price_refused,
    NamedEvent.FLATTEN_VERDICT_WAIT: _drive_flatten_verdict_wait,
    NamedEvent.GUARD_KILL_SWITCH_TRIPPED: _drive_kill_switch(reset=False),
    NamedEvent.GUARD_KILL_SWITCH_RESET: _drive_kill_switch(reset=True),
    NamedEvent.GUARD_KILL_SWITCH_RESTORED: _drive_kill_switch_restored,
    NamedEvent.STRATEGY_ERROR: _drive_strategy_error,
    NamedEvent.STRATEGY_SNAPSHOT_INCOMPATIBLE: _drive_snapshot_incompatible,
    NamedEvent.STRATEGY_FOREIGN_CANCEL: _drive_foreign_cancel,
    NamedEvent.INFLIGHT_RECONCILED: _drive_inflight_reconciled,
    NamedEvent.RECONCILE_RECENCY_SKIPPED: _drive_recency_skipped,
    NamedEvent.GHOST_RECONCILED: _drive_ghost_reconciled,
    NamedEvent.RECONCILE_FROZEN: _drive_frozen,
    NamedEvent.RECONCILE_STRAY_CANCELLED: _drive_stray_cancelled,
    NamedEvent.RECONCILE_EXTERNAL_ORDER: _drive_external_order,
    NamedEvent.ACCOUNT_RECONCILED: _drive_account_reconciled,
    NamedEvent.ACCOUNT_HEALED: _drive_account_reconciled,
    NamedEvent.ACCOUNT_MODE_UNVERIFIED: _drive_account_mode_unverified,
    NamedEvent.VALUATION_DIVERGENCE: _drive_valuation_divergence,
    NamedEvent.LEVERAGE_DIVERGENCE: _drive_leverage_divergence,
    NamedEvent.ACCOUNT_RECONCILE_FROZEN: _drive_account_reconcile_frozen,
    NamedEvent.EXCHANGE_REQUEST_FAILED: _drive_exchange_request_failed,
    NamedEvent.EXCHANGE_ACTION_REJECTED: _drive_exchange_action_rejected,
    NamedEvent.EXCHANGE_ORDER_REJECTED: _drive_exchange_order_rejected,
    NamedEvent.EXCHANGE_ORDER_UNMATCHED: _drive_exchange_order_unmatched,
    NamedEvent.EXCHANGE_SPOT_ORDER_SKIPPED: _drive_exchange_spot_order_skipped,
    NamedEvent.EXCHANGE_LEVERAGE_UNCHANGED: _drive_exchange_leverage_unchanged,
}


@pytest.mark.parametrize("event", list(NamedEvent), ids=lambda e: e.value)
def test_every_cataloged_event_is_emitted_by_its_path(event: NamedEvent) -> None:
    with capture_events() as logs:
        SCENARIOS[event]()

    emitted = {log["event"] for log in logs}
    assert event.value in emitted, f"{event.value} was not emitted by its scenario"

    # The record's own keys are exactly the declared field set (#338). What the
    # chain adds beside them is the name, the level and the ambient
    # correlation ids. A declared ``cloid`` is the event's own, so it stays.
    added = _CHAIN_KEYS - FIELDS[event]
    for log in logs:
        if log["event"] == event.value:
            assert set(log) - added == FIELDS[event], f"{event.value} drifted: {sorted(log)}"
            # A value's type is part of its shape. A Decimal or an enum member
            # here renders however the renderer decides, so a figure an operator
            # greps for would read differently per output. Emitters convert
            # before they call, and this is where that stays true.
            for field in FIELDS[event]:
                assert isinstance(log[field], _SCALAR), (
                    f"{event.value}.{field} is a {type(log[field]).__name__}, not a scalar"
                )


def test_the_walk_names_every_catalog_member() -> None:
    # The contract's teeth: a new NamedEvent with no scenario (hence no path and
    # no test) fails here — "a state-affecting path with no named event is a
    # defect", made executable (ADR-0020).
    assert_covers_exactly(NamedEvent, SCENARIOS, what="SCENARIOS")
