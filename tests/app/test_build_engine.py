"""The composition root (issue #19, ADR-0032): explicit ``match`` selection.

``build_engine(config)`` is the one place that knows every concrete. Each
config discriminant — ``bus``, ``store``, ``exchange``, ``feed``, ``guard`` —
selects its impl through an explicit ``match`` in a public per-seam builder;
an unknown value dies in config validation with a readable error, never deep
in wiring. The built engine is a real, tradable paper stack, proven by
running it end-to-end.
"""

import asyncio
import gc
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from hyperliquid_fakes import (
    TEST_SIGNING_KEY,
    FakeExchangeApi,
    fill_entry,
    order_status_response,
)
from kafka_fakes import FakeConsumer, FakeKafkaBroker
from ledgers import GENESIS
from pydantic import SecretStr, ValidationError

from tickwright.adapters.bus import InMemoryBus
from tickwright.adapters.bus.kafka import KafkaBus
from tickwright.adapters.clock import LiveClock, ManualClock
from tickwright.adapters.feed import ReplayFeed, ReplayFeedConfig
from tickwright.adapters.paper import PaperExchange, PaperExchangeConfig
from tickwright.adapters.store import SQLiteStore, SQLiteStoreConfig
from tickwright.app.build import (
    StrategyLoadRefusal,
    assemble_engine,
    build_bus,
    build_clock,
    build_engine,
    build_exchange,
    build_exit_job,
    build_feed,
    build_guard,
    build_store,
    resolve_leverage,
)
from tickwright.app.config import AppConfig, StrategyConfig
from tickwright.domain import (
    AggressorSide,
    FillReport,
    InstrumentSpec,
    LeverageBook,
    LeverageOutOfBounds,
    LeverageSpec,
    MarketOrder,
    MarketTick,
    MarkTick,
    OrderRef,
    OrderState,
    Side,
    TimeInForce,
    VenueAccountModeUnreadable,
    VenueOrderView,
    derive_cloid,
    wake_interval_refusal,
)
from tickwright.engine.guard import NoopGuard, RealGuard
from tickwright.engine.marks import LatestMarks
from tickwright.engine.runner import Engine
from tickwright.observability.catalog import NamedEvent
from tickwright.observability.testing import capture_events
from tickwright.venues.hyperliquid import (
    HyperliquidConfig,
    HyperliquidExchange,
    HyperliquidFeed,
)

_SPEC = InstrumentSpec(
    symbol="BTC", sz_decimals=3, max_decimals=6, max_sig_figs=5, min_notional=Decimal("10")
)


def _config(tmp_path: Path, **overrides: object) -> AppConfig:
    """A complete valid config over ``tmp_path``; overrides poke one field."""
    (tmp_path / "ticks.jsonl").touch()
    defaults: dict[str, object] = {
        "replay": {"path": tmp_path / "ticks.jsonl"},
        "sqlite": {"path": tmp_path / "saga.db"},
        "paper": {"instrument_specs": {"BTC": _SPEC}, "genesis_collateral": GENESIS},
    }
    return AppConfig(**{**defaults, **overrides})  # type: ignore[arg-type]


def test_bus_discriminant_selects_the_in_memory_bus(tmp_path: Path) -> None:
    assert isinstance(build_bus(_config(tmp_path, bus="in_memory")), InMemoryBus)


def test_bus_discriminant_selects_the_kafka_bus(tmp_path: Path) -> None:
    # Selection only — no cluster is contacted until the runner starts the bus,
    # so building the Kafka backend needs no running Kafka.
    config = _config(tmp_path, bus="kafka", kafka={"bootstrap_servers": "kafka:9092"})
    assert isinstance(build_bus(config), KafkaBus)


def test_the_kafka_consumer_is_not_dropped_while_an_old_record_waits_at_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An old fill waits in the poll loop through the venue's start and the
    # barrier's first step (#565). Each can use a whole startup budget. Kafka
    # drops a consumer it does not hear from within its poll limit, and the
    # commit after that fails. So the limit covers both budgets, with Kafka's
    # own 300s default on top as room for retries that end late.
    broker = FakeKafkaBroker()
    asked: dict[str, object] = {}

    def consumer(*args: object, **kwargs: object) -> FakeConsumer:
        asked.update(kwargs)
        return broker.consumer(*args, **kwargs)

    monkeypatch.setattr("tickwright.adapters.bus.kafka.AIOKafkaProducer", broker.producer)
    monkeypatch.setattr("tickwright.adapters.bus.kafka.AIOKafkaConsumer", consumer)
    config = _config(tmp_path, bus="kafka", engine={"startup_reconciliation_timeout_seconds": 200})
    bus = build_bus(config)

    async def boot() -> None:
        await bus.start()
        await bus.close()

    asyncio.run(boot())

    assert asked["max_poll_interval_ms"] == (300 + 2 * 200) * 1000


def test_store_discriminant_selects_the_sqlite_store(tmp_path: Path) -> None:
    store = build_store(_config(tmp_path, store="sqlite"))
    assert isinstance(store, SQLiteStore)
    store.close()


def test_store_discriminant_selects_the_postgres_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Selection only — the driver is stubbed at its boundary so no server is
    # contacted, exactly as the kafka arm builds without a cluster. That the DDL
    # runs against a real Postgres is the store contract suite's job.
    import psycopg

    from tickwright.adapters.store.postgres import PostgresStore

    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: MagicMock())
    store = build_store(_config(tmp_path, store="postgres"))
    assert isinstance(store, PostgresStore)
    store.close()


def test_exchange_discriminant_selects_the_paper_exchange(tmp_path: Path) -> None:
    config = _config(tmp_path, exchange="paper")
    exchange = build_exchange(
        config,
        bus=InMemoryBus(),
        clock=ManualClock(),
        store=SQLiteStore(":memory:"),
        leverage=resolve_leverage(config),
        marks=LatestMarks(),
    )
    assert isinstance(exchange, PaperExchange)
    # The venue owns the specs (ADR-0031): config flowed through to the seam.
    assert exchange.instrument_specs() == {"BTC": _SPEC}


def test_exchange_discriminant_selects_hyperliquid_with_meta_sourced_specs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The one live read composition makes: the meta endpoint. Faked at the
    # HTTP boundary so the arm is proven with zero network.
    async def fake_post(url: str, payload: dict) -> object:
        assert url == "https://api.hyperliquid-testnet.xyz/info"
        assert payload == {"type": "meta"}
        return {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]}

    monkeypatch.setattr("tickwright.venues.hyperliquid.transport.post_json", fake_post)
    config = _config(
        tmp_path,
        exchange="hyperliquid",
        hyperliquid={"signing_key": TEST_SIGNING_KEY, "symbols": ["BTC"], "testnet": True},
    )
    exchange = build_exchange(
        config,
        bus=InMemoryBus(),
        clock=LiveClock(),
        store=SQLiteStore(":memory:"),
        leverage=resolve_leverage(config),
        marks=LatestMarks(),
    )

    assert isinstance(exchange, HyperliquidExchange)
    # The venue authored its specs from meta (ADR-0031), ready for the guard.
    spec = exchange.instrument_specs()["BTC"]
    assert (spec.sz_decimals, spec.max_decimals, spec.max_sig_figs) == (5, 6, 5)


def test_the_hyperliquid_arm_hands_the_adapter_the_engine_s_startup_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one obligation ``Exchange.start()`` puts on *this* function.

    The protocol states it outright: an adapter that makes a blocking venue
    call in ``start()`` owns a timeout on it, and "the composition root must
    hand it the budget to size that timeout with, since ``EngineConfig`` does
    not reach the adapter." ADR-0044 §6 is why it must be *that* budget and not
    one of its own — a boot-time venue read bounded separately would be a second
    timeout free to disagree with the first.

    Asserted end-to-end through the built adapter rather than on the keyword,
    because the budget is only observably wired when it is *spent*: a dark venue
    holds ADR-0046 §3's mode gate in its bounded retry until the window is gone.

    The window is deliberately **not** ``EngineConfig``'s 60 s default. Every
    other construction site in the suite passes 60.0 literally, so at the
    default a hard-coded budget here would be indistinguishable from a wired
    one — the regression this test exists to catch would pass it.
    """
    post = FakeExchangeApi(
        {
            "meta": {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]},
            "userAbstraction": ConnectionError("venue dark"),
        }
    )
    monkeypatch.setattr("tickwright.venues.hyperliquid.transport.post_json", post)
    clock = ManualClock(start_ns=0)
    config = _config(
        tmp_path,
        exchange="hyperliquid",
        hyperliquid={"signing_key": TEST_SIGNING_KEY, "symbols": ["BTC"], "testnet": True},
        engine={"startup_reconciliation_timeout_seconds": 300.0},
    )
    exchange = build_exchange(
        config,
        bus=InMemoryBus(),
        clock=clock,
        store=SQLiteStore(":memory:"),
        leverage=resolve_leverage(config),
        marks=LatestMarks(),
    )

    with pytest.raises(VenueAccountModeUnreadable):
        asyncio.run(exchange.start())

    asked = [query["type"] for (_url, query) in post.requests]
    assert asked[0] == "meta", "the universe read composition makes before building the adapter"
    assert set(asked[1:]) == {"userAbstraction"}, "then the boot gate, through the built adapter"
    # Spent the configured window, not the 60 s default — within one capped
    # backoff interval of it, which is the overshoot the cap bounds.
    elapsed_seconds = clock.timestamp_ns() / 1_000_000_000
    assert 300.0 <= elapsed_seconds < 330.0


def _hyperliquid_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, mode: object) -> Engine:
    """A Hyperliquid engine whose venue answers the mode read with ``mode``."""
    post = FakeExchangeApi(
        {
            "meta": {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]},
            "userAbstraction": mode,
        }
    )
    monkeypatch.setattr("tickwright.venues.hyperliquid.transport.post_json", post)
    return build_engine(
        _config(
            tmp_path,
            exchange="hyperliquid",
            hyperliquid={"signing_key": TEST_SIGNING_KEY, "symbols": ["BTC"], "testnet": True},
        )
    )


def test_an_account_mode_the_venue_reports_and_the_engine_refuses_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The venue answered, so a restart gets the same answer. Exit 2 tells a
    supervisor to stop retrying (ADR-0024)."""
    engine = _hyperliquid_engine(tmp_path, monkeypatch, mode="unifiedAccount")

    with capture_events() as events:
        exit_code = asyncio.run(engine.run())

    assert exit_code == 2
    faults = [event for event in events if event["event"] == NamedEvent.ENGINE_FAULTED]
    assert "unifiedAccount" in faults[0]["error"]


def test_an_account_mode_the_engine_could_not_read_in_time_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dark venue is a network problem, and a retry can fix it. So it stays a
    fault, and the supervisor restarts the engine (ADR-0024)."""
    engine = _hyperliquid_engine(tmp_path, monkeypatch, mode=ConnectionError("venue dark"))

    with capture_events() as events:
        exit_code = asyncio.run(engine.run())

    assert exit_code == 1
    faults = [event for event in events if event["event"] == NamedEvent.ENGINE_FAULTED]
    assert "VenueAccountModeUnreadable" in faults[0]["error"]


def test_the_hyperliquid_arm_hands_the_adapter_the_engine_s_open_order_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A shrunk reduce-only order ends CANCELLED only once its fill total has
    # held for one open-order interval (#478). The adapter cannot read the
    # engine's config, so this function hands the interval over. The test uses
    # 45 s, not the 30 s default, so a hard-coded default cannot pass it.
    cloid = "0x" + "ab" * 16
    post = FakeExchangeApi(
        {
            "meta": {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]},
            "orderStatus": order_status_response(
                cloid=cloid, status="filled", oid=91, reduce_only=True
            ),
            "userFillsByTime": [fill_entry(oid=91, tid=556, px="43250.0", sz="0.3")],
        }
    )
    monkeypatch.setattr("tickwright.venues.hyperliquid.transport.post_json", post)
    clock = ManualClock(start_ns=0)
    config = _config(
        tmp_path,
        exchange="hyperliquid",
        hyperliquid={"signing_key": TEST_SIGNING_KEY, "symbols": ["BTC"], "testnet": True},
        engine={"reconcile": {"open_order_interval_seconds": 45.0}},
    )
    exchange = build_exchange(
        config,
        bus=InMemoryBus(),
        clock=clock,
        store=SQLiteStore(":memory:"),
        leverage=resolve_leverage(config),
        marks=LatestMarks(),
    )
    ref = OrderRef(cloid=cloid, symbol="BTC", quantity=Decimal("0.5"))

    async def read_at(*seconds: int) -> list[OrderState]:
        states = []
        for second in seconds:
            clock.advance_to(second * 1_000_000_000)
            view = await exchange.fetch_order(ref)
            assert isinstance(view, VenueOrderView) and view.status is not None
            states.append(view.status.status)
        return states

    states = asyncio.run(read_at(0, 30, 45))

    assert states == [OrderState.FILLED, OrderState.FILLED, OrderState.CANCELLED]


def test_the_hyperliquid_exchange_requires_a_signing_key(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="TICKWRIGHT_HYPERLIQUID__SIGNING_KEY"):
        _config(tmp_path, exchange="hyperliquid", hyperliquid={"symbols": ["BTC"]})


def test_feed_discriminant_selects_the_replay_feed(tmp_path: Path) -> None:
    feed = build_feed(
        _config(tmp_path, feed="replay"),
        bus=InMemoryBus(),
        clock=ManualClock(),
        marks=LatestMarks(),
    )
    assert isinstance(feed, ReplayFeed)


def test_the_built_feed_puts_a_mark_in_the_view_before_the_bus_delivers_it(
    tmp_path: Path,
) -> None:
    # A slow handler holds the bus, as a slow venue call does (#714). The feed's
    # mark must reach the view anyway, so the guard can judge against it.
    ticks = tmp_path / "ticks.jsonl"
    ticks.write_text(
        '{"symbol": "BTC", "price": "42000", "size": "1", "aggressor_side": "buy",'
        ' "trade_id": "t1", "ts_event": 1000}\n'
    )
    config = _config(tmp_path, replay={"path": ticks})

    async def main() -> tuple[MarkTick | None, list[MarkTick]]:
        bus = InMemoryBus()
        marks = LatestMarks()
        feed = build_feed(config, bus=bus, clock=ManualClock(), marks=marks)
        release = asyncio.Event()
        held = asyncio.Event()
        delivered: list[MarkTick] = []

        async def slow(_: MarketTick) -> None:
            held.set()
            await release.wait()

        async def deliver(mark: MarkTick) -> None:
            delivered.append(mark)

        bus.subscribe(MarketTick, slow)
        bus.subscribe(MarkTick, deliver)
        holder = asyncio.create_task(bus.publish(_market_tick("41000")))
        await asyncio.wait_for(held.wait(), timeout=5)
        await feed.start()
        await asyncio.wait_for(feed.run(), timeout=5)
        seen = (marks.latest_mark("BTC"), list(delivered))
        release.set()
        await asyncio.wait_for(holder, timeout=5)
        await feed.stop()
        return seen

    in_view, delivered = asyncio.run(main())

    assert in_view is not None and in_view.price == Decimal("42000")
    assert delivered == []


def test_feed_discriminant_selects_the_hyperliquid_feed(tmp_path: Path) -> None:
    config = _config(tmp_path, feed="hyperliquid", hyperliquid={"symbols": ["BTC"]})
    feed = build_feed(config, bus=InMemoryBus(), clock=LiveClock(), marks=LatestMarks())
    assert isinstance(feed, HyperliquidFeed)


def test_the_clock_follows_the_feed_discriminant(tmp_path: Path) -> None:
    # Replay drives virtual time (ADR-0027); the live feed runs on the wall
    # clock — the pairing is the root's job, not the operator's.
    assert isinstance(build_clock(_config(tmp_path)), ManualClock)
    live = _config(tmp_path, feed="hyperliquid", hyperliquid={"symbols": ["BTC"]})
    assert isinstance(build_clock(live), LiveClock)


def test_a_hyperliquid_feed_with_no_symbols_is_a_readable_config_error(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="symbol"):
        _config(tmp_path, feed="hyperliquid")


@pytest.mark.parametrize(("kind", "expected"), [("real", RealGuard), ("noop", NoopGuard)])
def test_guard_discriminant_selects_its_impl(tmp_path: Path, kind: str, expected: type) -> None:
    config = _config(tmp_path, guard=kind)
    store = SQLiteStore(":memory:")
    try:
        guard = build_guard(config, specs={"BTC": _SPEC}, store=store, clock=ManualClock())
        assert isinstance(guard, expected)
    finally:
        store.close()


def test_the_ledger_opens_against_the_account_the_built_exchange_declares(
    tmp_path: Path,
) -> None:
    """The run's one ledger is seeded from the venue's own ``AccountSpec``, so
    the configured genesis reaches the cash line a strategy reads (ADR-0042 §6).

    The assertion is on the *configured* number rather than a literal: this is
    what catches a root that wires a ledger against some other account's
    declaration, which no other test here would notice. Reached through the
    engine because the root no longer builds the projection (#213) — the engine
    opens it beside its ``Cache``, and the root only asks for the facade.
    """
    engine = build_engine(_config(tmp_path))

    assert engine.portfolio_for("demo").account().cash == GENESIS


@pytest.mark.parametrize("field", ["bus", "store", "exchange", "feed", "guard"])
def test_an_unknown_discriminant_value_is_a_readable_config_error(
    tmp_path: Path, field: str
) -> None:
    with pytest.raises(ValidationError, match=field):
        _config(tmp_path, **{field: "not_a_thing"})


def test_build_engine_wires_a_tradable_paper_engine(tmp_path: Path) -> None:
    """The whole point of the root: the built engine trades on replayed ticks.

    Wired entirely from config — real guard included — it runs both configured
    strategy kinds (the market shot fills, the low limit rests LIVE) and stops
    gracefully; the durable trail is in the configured sqlite file.
    """
    ticks = tmp_path / "ticks.jsonl"
    # One symbol each: ADR-0034's disjointness rule forbids two strategies over
    # one symbol on a NET venue, so the two kinds are exercised side by side
    # rather than stacked.
    ticks.write_text(
        '{"symbol": "BTC", "price": "42000", "size": "3", '
        '"aggressor_side": "buy", "trade_id": "a", "ts_event": 1000}\n'
        '{"symbol": "ETH", "price": "42000", "size": "3", '
        '"aggressor_side": "buy", "trade_id": "b", "ts_event": 1001}\n'
    )
    db = tmp_path / "saga.db"
    config = AppConfig(
        replay=ReplayFeedConfig(path=ticks),
        sqlite=SQLiteStoreConfig(path=db),
        paper=PaperExchangeConfig(
            instrument_specs={"BTC": _SPEC, "ETH": _SPEC}, genesis_collateral=GENESIS
        ),
        strategies=[
            StrategyConfig(
                strategy="tickwright.strategies.single_shot:SingleShotMarketStrategy",
                strategy_id="demo",
                symbols=["BTC"],
                settings={
                    "side": Side.BUY,
                    "quantity": Decimal("0.5"),
                },
            ),
            StrategyConfig(
                strategy="tickwright.strategies.single_shot_limit:SingleShotLimitStrategy",
                strategy_id="rester",
                symbols=["ETH"],
                settings={
                    "side": Side.BUY,
                    "quantity": Decimal("0.5"),
                    "price": Decimal("41000"),
                },
            ),
        ],
    )
    engine = build_engine(config)
    assert isinstance(engine, Engine)

    wanted = {
        derive_cloid("demo:BTC:1"): OrderState.FILLED,
        derive_cloid("rester:ETH:1"): OrderState.LIVE,
    }
    assert _run_until_states(engine, db, wanted) == 0


_S = 1_000_000_000


def _resting_limit_config(
    tmp_path: Path,
    *,
    cancel_after_seconds: int,
    ticks: tuple[tuple[str, int], ...] = (("ETH", 1), ("BTC", 100)),
    life: str = "first",
) -> AppConfig:
    """By default one ETH tick at 1 s rests a low BUY limit, and the only later
    tick is BTC at 100 s. The limit strategy trades ETH alone, so a BTC tick
    only moves the replay clock. ``ticks`` holds (symbol, seconds) pairs."""
    path = tmp_path / f"{life}.jsonl"
    path.write_text(
        "".join(
            f'{{"symbol": "{symbol}", "price": "42000", "size": "3", '
            f'"aggressor_side": "buy", "trade_id": "{life}{i}", "ts_event": {seconds * _S}}}\n'
            for i, (symbol, seconds) in enumerate(ticks)
        )
    )
    return AppConfig(
        replay=ReplayFeedConfig(path=path),
        sqlite=SQLiteStoreConfig(path=tmp_path / "saga.db"),
        paper=PaperExchangeConfig(
            instrument_specs={"BTC": _SPEC, "ETH": _SPEC}, genesis_collateral=GENESIS
        ),
        strategies=[
            StrategyConfig(
                strategy="tickwright.strategies.single_shot_limit:SingleShotLimitStrategy",
                strategy_id="rester",
                symbols=["ETH"],
                settings={
                    "side": Side.BUY,
                    "quantity": Decimal("0.5"),
                    "price": Decimal("41000"),
                    "cancel_after_seconds": cancel_after_seconds,
                },
            ),
        ],
    )


def test_a_resting_limit_is_cancelled_by_the_clock_after_its_ticks_stop(tmp_path: Path) -> None:
    config = _resting_limit_config(tmp_path, cancel_after_seconds=10)

    wanted = {derive_cloid("rester:ETH:1"): OrderState.CANCELLED}
    assert _run_until_states(build_engine(config), tmp_path / "saga.db", wanted) == 0


def test_a_limit_killed_while_resting_is_cancelled_at_its_original_deadline(
    tmp_path: Path,
) -> None:
    # Placed at 1 s, so the deadline is 11 s. The first life is killed at 5 s.
    first = _resting_limit_config(tmp_path, cancel_after_seconds=10, ticks=(("ETH", 1), ("BTC", 5)))
    _crash_once(build_engine(first), tmp_path / "saga.db", derive_cloid("rester:ETH:1"))
    # A killed process frees the store lock (ADR-0052). Collecting the first
    # life's store does the same here, through its finalizer.
    gc.collect()

    # The second replay ends at 13 s. Only the saved 11 s deadline falls inside
    # it. A deadline counted from this life would come at 18 s or later. The
    # ETH tick at 8 s would place a second order if the snapshot were lost.
    second = _resting_limit_config(
        tmp_path, cancel_after_seconds=10, ticks=(("ETH", 8), ("BTC", 13)), life="second"
    )
    wanted = {derive_cloid("rester:ETH:1"): OrderState.CANCELLED}
    assert _run_until_states(build_engine(second), tmp_path / "saga.db", wanted) == 0

    store = SQLiteStore(tmp_path / "saga.db")
    try:
        assert [order.cloid for order in store.all_orders()] == [derive_cloid("rester:ETH:1")]
    finally:
        store.close()


def _crash_once(engine: Engine, db: Path, cloid: str) -> None:
    """Run ``engine`` until ``cloid`` is LIVE, then kill it.

    Cancelling the run task tears nothing down, like a killed process.
    """

    async def life() -> None:
        run = asyncio.create_task(engine.run())
        reader = SQLiteStore(db)
        try:

            async def until_live() -> None:
                while (order := reader.get_order(cloid)) is None or order.state is not (
                    OrderState.LIVE
                ):
                    await asyncio.sleep(0)

            await asyncio.wait_for(until_live(), timeout=5)
        finally:
            reader.close()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)

    asyncio.run(life())


def test_a_strategy_named_by_import_path_trades_each_of_its_symbols(tmp_path: Path) -> None:
    # The strategy lives in the test tree, as a user's lives in their own repo
    # (ADR-0061). Its settings arrive as config text, so a 0.5 order at the
    # venue proves the engine validated them against the class's own model.
    ticks = tmp_path / "ticks.jsonl"
    ticks.write_text(
        '{"symbol": "BTC", "price": "42000", "size": "3", '
        '"aggressor_side": "buy", "trade_id": "a", "ts_event": 1000}\n'
        '{"symbol": "ETH", "price": "42000", "size": "3", '
        '"aggressor_side": "buy", "trade_id": "b", "ts_event": 1001}\n'
    )
    db = tmp_path / "saga.db"
    config = AppConfig.model_validate(
        {
            "replay": ReplayFeedConfig(path=ticks),
            "sqlite": SQLiteStoreConfig(path=db),
            "paper": PaperExchangeConfig(
                instrument_specs={"BTC": _SPEC, "ETH": _SPEC}, genesis_collateral=GENESIS
            ),
            "strategies": [
                {
                    "strategy": "user_strategies:BuysEachSymbolOnce",
                    "strategy_id": "user",
                    "symbols": ["BTC", "ETH"],
                    "settings": {"quantity": "0.5"},
                }
            ],
        }
    )
    wanted = {
        derive_cloid("user:BTC:1"): OrderState.FILLED,
        derive_cloid("user:ETH:2"): OrderState.FILLED,
    }
    assert _run_until_states(build_engine(config), db, wanted) == 0
    reader = SQLiteStore(db)
    try:
        quantities = {reader.get_order(cloid).quantity for cloid in wanted}  # type: ignore[union-attr]
    finally:
        reader.close()
    assert quantities == {Decimal("0.5")}


def test_an_unknown_settings_field_is_refused_even_when_the_model_allows_extra(
    tmp_path: Path,
) -> None:
    # A typo like "quantiy" must stop the boot. If the user's model allows extra
    # fields, plain validation would keep it and drop the intent (ADR-0061).
    config = _config(
        tmp_path,
        strategies=[
            {
                "strategy": "user_strategies:AllowsExtraSettings",
                "strategy_id": "user",
                "symbols": ["BTC"],
                "settings": {"quantity": "0.5", "quantiy": "5"},
            }
        ],
    )
    with pytest.raises(StrategyLoadRefusal, match="quantiy"):
        build_engine(config)


@pytest.mark.parametrize(
    "path", ["no_such_module:Strategy", "user_strategies:NoSuchClass"], ids=["module", "class"]
)
def test_a_strategy_path_that_does_not_import_is_refused_before_the_store_exists(
    tmp_path: Path, path: str
) -> None:
    # A store file left behind by a boot that never ran would make the next
    # boot look like a restart of that run.
    config = _config(
        tmp_path,
        strategies=[{"strategy": path, "strategy_id": "user", "symbols": ["BTC"]}],
    )
    with pytest.raises(StrategyLoadRefusal, match=path):
        build_engine(config)
    assert not (tmp_path / "saga.db").exists()


@pytest.mark.parametrize("name", ["HasNoSettings", "SettingsIsNotAModel"])
def test_a_strategy_class_with_no_settings_model_is_refused_before_the_store_exists(
    tmp_path: Path, name: str
) -> None:
    config = _config(
        tmp_path,
        strategies=[
            {"strategy": f"user_strategies:{name}", "strategy_id": "user", "symbols": ["BTC"]}
        ],
    )
    with pytest.raises(StrategyLoadRefusal, match="Settings"):
        build_engine(config)
    assert not (tmp_path / "saga.db").exists()


@pytest.mark.parametrize("name", ["TakesNoPortfolio", "NeedsAnExtraArgument"])
def test_a_constructor_that_cannot_take_the_three_arguments_is_refused_before_the_store_exists(
    tmp_path: Path, name: str
) -> None:
    # Found only at construction, it would exit 1 with the store already
    # made, and a supervisor would restart it forever.
    config = _config(
        tmp_path,
        strategies=[
            {"strategy": f"user_strategies:{name}", "strategy_id": "user", "symbols": ["BTC"]}
        ],
    )
    with pytest.raises(StrategyLoadRefusal, match="emitter, portfolio and settings"):
        build_engine(config)
    assert not (tmp_path / "saga.db").exists()


def test_a_class_missing_a_strategy_method_is_refused_before_the_store_exists(
    tmp_path: Path,
) -> None:
    # Without this check it boots, takes the store lock, and faults on the
    # first tick with exit 1.
    config = _config(
        tmp_path,
        strategies=[
            {
                "strategy": "user_strategies:LacksTwoMethods",
                "strategy_id": "user",
                "symbols": ["BTC"],
            }
        ],
    )
    with pytest.raises(StrategyLoadRefusal, match="on_tick, restore"):
        build_engine(config)
    assert not (tmp_path / "saga.db").exists()


def test_a_class_with_no_on_wake_is_refused_before_the_store_exists(tmp_path: Path) -> None:
    # A strategy that never wakes still writes an empty on_wake (ADR-0062).
    config = _config(
        tmp_path,
        strategies=[
            {"strategy": "user_strategies:LacksOnWake", "strategy_id": "user", "symbols": ["BTC"]}
        ],
    )
    with pytest.raises(StrategyLoadRefusal, match="has no on_wake"):
        build_engine(config)
    assert not (tmp_path / "saga.db").exists()


def test_a_strategy_that_never_declares_a_wake_interval_is_refused(tmp_path: Path) -> None:
    # The method check cannot see an attribute. As a bare AttributeError it
    # would exit 1, and a supervisor would restart it forever.
    config = _config(
        tmp_path,
        strategies=[
            {
                "strategy": "user_strategies:LacksWakeInterval",
                "strategy_id": "user",
                "symbols": ["BTC"],
            }
        ],
    )
    with pytest.raises(StrategyLoadRefusal, match="has no wake_interval_seconds"):
        build_engine(config)


@pytest.mark.parametrize("interval", [0.5, 0, -1, "60"])
def test_a_bad_wake_interval_is_refused_with_the_rule_s_own_sentence(
    tmp_path: Path, interval: object
) -> None:
    # The operator reads the same sentence StrategyHost would raise (ADR-0062).
    config = _config(
        tmp_path,
        strategies=[
            {
                "strategy": "user_strategies:WakesOnItsSettings",
                "strategy_id": "user",
                "symbols": ["BTC"],
                "settings": {"quantity": "0.5", "wake_interval_seconds": interval},
            }
        ],
    )
    refusal = wake_interval_refusal(interval)
    assert refusal is not None
    with pytest.raises(StrategyLoadRefusal) as refused:
        build_engine(config)
    assert str(refused.value) == f"strategy 'user': {refusal}"


@pytest.mark.parametrize("interval", [None, 1, 60])
def test_a_good_wake_interval_from_the_settings_loads_and_trades(
    tmp_path: Path, interval: object
) -> None:
    # 1 is the floor itself, so an off-by-one in the rule turns this red.
    ticks = tmp_path / "ticks.jsonl"
    ticks.write_text(
        '{"symbol": "BTC", "price": "42000", "size": "3", '
        '"aggressor_side": "buy", "trade_id": "a", "ts_event": 1000}\n'
    )
    db = tmp_path / "saga.db"
    config = AppConfig.model_validate(
        {
            "replay": ReplayFeedConfig(path=ticks),
            "sqlite": SQLiteStoreConfig(path=db),
            "paper": PaperExchangeConfig(
                instrument_specs={"BTC": _SPEC}, genesis_collateral=GENESIS
            ),
            "strategies": [
                {
                    "strategy": "user_strategies:WakesOnItsSettings",
                    "strategy_id": "user",
                    "symbols": ["BTC"],
                    "settings": {"quantity": "0.5", "wake_interval_seconds": interval},
                }
            ],
        }
    )
    wanted = {derive_cloid("user:BTC:1"): OrderState.FILLED}
    assert _run_until_states(build_engine(config), db, wanted) == 0


def test_a_strategy_whose_id_differs_from_its_entry_is_refused(tmp_path: Path) -> None:
    # The emitter and portfolio carry the entry's id, but the host keys on the
    # strategy's. A mismatch would hide its fills from it and resume its seq
    # from the wrong high-water after a restart (#442).
    config = _config(
        tmp_path,
        strategies=[
            {
                "strategy": "user_strategies:NamesItself",
                "strategy_id": "user",
                "symbols": ["BTC"],
                "settings": {"quantity": "0.5"},
            }
        ],
    )
    with pytest.raises(StrategyLoadRefusal, match="'momentum'"):
        build_engine(config)


def test_a_strategy_that_never_sets_its_id_is_refused(tmp_path: Path) -> None:
    # The method check cannot see strategy_id, so this is its only check. As a
    # bare AttributeError it would exit 1, and a supervisor would restart it forever.
    config = _config(
        tmp_path,
        strategies=[
            {
                "strategy": "user_strategies:NeverNamesItself",
                "strategy_id": "user",
                "symbols": ["BTC"],
                "settings": {"quantity": "0.5"},
            }
        ],
    )
    with pytest.raises(StrategyLoadRefusal, match="Set strategy_id from emitter.strategy_id"):
        build_engine(config)


def test_a_constructor_that_raises_is_refused(tmp_path: Path) -> None:
    # A raising constructor fails the same way on every restart. As a bare
    # exception it would exit 1, and a supervisor would restart it forever.
    config = _config(
        tmp_path,
        strategies=[
            {
                "strategy": "user_strategies:RaisesWhileBuilding",
                "strategy_id": "user",
                "symbols": ["BTC"],
                "settings": {"quantity": "0.5"},
            }
        ],
    )
    with pytest.raises(StrategyLoadRefusal, match="quantity is too small") as refused:
        build_engine(config)
    assert isinstance(refused.value.__cause__, ValueError)


def test_settings_that_do_not_validate_are_refused_before_the_store_exists(
    tmp_path: Path,
) -> None:
    config = _config(
        tmp_path,
        strategies=[
            {
                "strategy": "user_strategies:BuysEachSymbolOnce",
                "strategy_id": "user",
                "symbols": ["BTC"],
                "settings": {"quantity": "lots"},
            }
        ],
    )
    # The refusal names the entry. Two entries can share one class, so the
    # field name alone would not say which one is wrong.
    with pytest.raises(StrategyLoadRefusal, match="strategy 'user'") as refused:
        build_engine(config)
    assert "quantity" in str(refused.value)
    assert not (tmp_path / "saga.db").exists()


@pytest.mark.parametrize(
    "settings",
    [{"quantity": "hunter2-secret"}, {"quantity": "0.5", "api_key": "hunter2-secret"}],
    ids=["bad-value", "unknown-field"],
)
def test_a_settings_refusal_names_the_field_but_never_quotes_its_input(
    tmp_path: Path, settings: dict[str, str]
) -> None:
    # Settings can hold a secret, and the CLI prints the refusal before log
    # redaction exists. So the refusal must not repeat what it was given.
    config = _config(
        tmp_path,
        strategies=[
            {
                "strategy": "user_strategies:BuysEachSymbolOnce",
                "strategy_id": "user",
                "symbols": ["BTC"],
                "settings": settings,
            }
        ],
    )
    with pytest.raises(StrategyLoadRefusal) as refused:
        build_engine(config)
    assert "hunter2-secret" not in str(refused.value)
    assert list(settings)[-1] in str(refused.value)


def _run_until_states(engine: Engine, db: Path, wanted: dict[str, OrderState]) -> int:
    """Run ``engine`` until every order in ``wanted`` reaches its state, then stop it."""

    async def run_until_settled() -> int:
        run = asyncio.create_task(engine.run())
        reader = SQLiteStore(db)
        try:

            def settled() -> bool:
                orders = {c: reader.get_order(c) for c in wanted}
                return all(o is not None and o.state is wanted[c] for c, o in orders.items())

            async def until_settled() -> None:
                while not settled():
                    await asyncio.sleep(0)

            await asyncio.wait_for(until_settled(), timeout=5)
        finally:
            reader.close()
        await engine.stop()
        return await run

    return asyncio.run(run_until_settled())


def test_build_engine_hands_the_limits_to_the_guard(tmp_path: Path) -> None:
    # Both orders are 0.5 coins against a 0.4 cap, one market and one limit.
    # DENIED is only reachable before the send (ADR-0017), so neither order
    # ever reached the paper exchange.
    ticks = tmp_path / "ticks.jsonl"
    ticks.write_text(
        '{"symbol": "BTC", "price": "42000", "size": "3", '
        '"aggressor_side": "buy", "trade_id": "a", "ts_event": 1000}\n'
        '{"symbol": "ETH", "price": "42000", "size": "3", '
        '"aggressor_side": "buy", "trade_id": "b", "ts_event": 1001}\n'
    )
    db = tmp_path / "saga.db"
    config = AppConfig.model_validate(
        {
            "replay": ReplayFeedConfig(path=ticks),
            "sqlite": SQLiteStoreConfig(path=db),
            "paper": PaperExchangeConfig(
                instrument_specs={"BTC": _SPEC, "ETH": _SPEC}, genesis_collateral=GENESIS
            ),
            "strategies": [
                _strategy("BTC", "demo"),
                StrategyConfig(
                    strategy="tickwright.strategies.single_shot_limit:SingleShotLimitStrategy",
                    strategy_id="rester",
                    symbols=["ETH"],
                    settings={
                        "side": Side.BUY,
                        "quantity": Decimal("0.5"),
                        "price": Decimal("41000"),
                    },
                ),
            ],
            "limits": {
                "symbols": {"BTC": {"max_order_size": "0.4"}, "ETH": {"max_order_size": "0.4"}}
            },
        }
    )
    wanted = {
        derive_cloid("demo:BTC:1"): OrderState.DENIED,
        derive_cloid("rester:ETH:1"): OrderState.DENIED,
    }
    assert _run_until_states(build_engine(config), db, wanted) == 0


def test_on_replay_a_recorded_mark_is_judged_by_the_replay_clock(tmp_path: Path) -> None:
    # The row is from November 2023. On the wall clock its mark would be years
    # past the 10 second max age, and the market order would be denied. The
    # replay clock stands at the row's own time, so the mark is fresh. The
    # order is worth 0.5 x 42000 = 21000, under the 50000 cap.
    ticks = tmp_path / "ticks.jsonl"
    ticks.write_text(
        '{"symbol": "BTC", "price": "42000", "size": "3", '
        '"aggressor_side": "buy", "trade_id": "a", "ts_event": 1700000000000000000}\n'
    )
    db = tmp_path / "saga.db"
    config = AppConfig.model_validate(
        {
            "replay": ReplayFeedConfig(path=ticks),
            "sqlite": SQLiteStoreConfig(path=db),
            "paper": PaperExchangeConfig(
                instrument_specs={"BTC": _SPEC}, genesis_collateral=GENESIS
            ),
            "strategies": [_strategy("BTC")],
            "limits": {"symbols": {"BTC": {"max_order_value": "50000"}}},
        }
    )
    wanted = {derive_cloid("demo:BTC:1"): OrderState.FILLED}
    assert _run_until_states(build_engine(config), db, wanted) == 0


async def _record_fill(sink: list, report: object) -> None:
    sink.append(report)


def _market_tick(price: str) -> MarketTick:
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


def _btc_market_order() -> MarketOrder:
    return MarketOrder(
        cloid="0xabc",
        symbol="BTC",
        side=Side.BUY,
        quantity=Decimal("0.5"),
        time_in_force=TimeInForce.IOC,
    )


def _fill_price_from_built_paper(config: AppConfig) -> Decimal:
    bus = InMemoryBus()
    exchange = build_exchange(
        config,
        bus=bus,
        clock=ManualClock(start_ns=1_000),
        store=SQLiteStore(":memory:"),
        leverage=resolve_leverage(config),
        marks=LatestMarks(),
    )
    fills: list[FillReport] = []
    bus.subscribe(FillReport, lambda r: _record_fill(fills, r))

    async def scenario() -> None:
        await bus.publish(_market_tick("42000"))
        await exchange.place(_btc_market_order())

    asyncio.run(scenario())
    return fills[0].price


def test_paper_fill_model_defaults_to_immediate_full_fill_zero_slippage(tmp_path: Path) -> None:
    # Default unchanged (ADR-0012): the reproducible ImmediateFillModel fills at
    # the exact tick price, so the built paper stack needs no seed or knobs.
    assert _fill_price_from_built_paper(_config(tmp_path)) == Decimal("42000")


def test_paper_fill_model_selects_the_seeded_stochastic_model_from_config(tmp_path: Path) -> None:
    # The second impl is a wiring choice: config selects it and the seed + knobs
    # flow to the seam, observable as an adverse slip off the tick price.
    config = _config(
        tmp_path,
        paper={
            "instrument_specs": {"BTC": _SPEC},
            "genesis_collateral": GENESIS,
            "fill_model": "stochastic",
            "seed": 7,
            "stochastic": {"prob_slippage": 1.0, "max_slippage": "0.001"},
        },
    )
    price = _fill_price_from_built_paper(config)
    assert Decimal("42000") < price <= Decimal("42000") * (Decimal(1) + Decimal("0.001"))


def _strategy(symbol: str, strategy_id: str = "demo") -> StrategyConfig:
    return StrategyConfig(
        strategy="tickwright.strategies.single_shot:SingleShotMarketStrategy",
        strategy_id=strategy_id,
        symbols=[symbol],
        settings={
            "side": Side.BUY,
            "quantity": Decimal("0.5"),
        },
    )


def test_a_traded_symbol_absent_from_config_resolves_to_the_safe_default(
    tmp_path: Path,
) -> None:
    """``AppConfig.leverage`` is sparse; what the consumers receive is complete.

    The scope is every symbol the configured strategies declare (ADR-0044 §3),
    and the strategy-traded symbol nobody configured is settled by which way the
    two failures point: *not* covering it leaves the model computing at ``1x``
    while the venue may sit at 20x cross, which understates real risk — the
    dangerous direction. Covering it with the safest pair makes any post-boot
    disagreement real drift rather than a config gap.

    ETH is configured and BTC is not, so this fails if the resolution either
    drops the unconfigured symbol or overwrites the configured one. What the
    completion *means* is ``LeverageBook``'s and pinned there; what this pins is
    the input only the composition root holds — that the set completed over is
    the **strategy-declared** one, not the feed's subscription list and not the
    venue's instrument universe.
    """
    config = _config(
        tmp_path,
        strategies=[_strategy("BTC", "btc"), _strategy("ETH", "eth")],
        leverage={"ETH": LeverageSpec(mode="cross", leverage=10)},
    )

    resolved = resolve_leverage(config)

    assert resolved.entries == {
        "BTC": LeverageSpec(mode="isolated", leverage=1),
        "ETH": LeverageSpec(mode="cross", leverage=10),
    }


def test_the_model_and_the_venue_receive_the_identical_resolved_map(tmp_path: Path) -> None:
    """One resolution, injected twice — the whole point of resolving at the root.

    Asserted from a **single** ``build_engine``, because the claim is about one
    map reaching two consumers rather than about two consumers each computing
    something defensible. The model consumer is read directly; the venue
    consumer is read through the only thing it does with the value in this
    slice — refusing a boot the ``40x`` cap cannot carry (ADR-0044 §9) — which
    is what proves the venue got the same ``50x`` the model holds rather than a
    default it filled in for itself.
    """
    config = _config(
        tmp_path,
        strategies=[_strategy("BTC")],
        leverage={"BTC": LeverageSpec(mode="cross", leverage=50)},
        paper={
            "instrument_specs": {"BTC": replace(_SPEC, max_leverage=40)},
            "genesis_collateral": GENESIS,
        },
    )
    engine = build_engine(config)

    assert engine.portfolio.leverage_for("BTC") == LeverageSpec(mode="cross", leverage=50)

    with capture_events() as events:
        exit_code = asyncio.run(engine.run())

    assert exit_code != 0
    faults = [event for event in events if event["event"] == NamedEvent.ENGINE_FAULTED]
    assert len(faults) == 1
    assert "LeverageOutOfBounds" in faults[0]["error"]
    assert "BTC" in faults[0]["error"]


def test_an_assembled_engine_hands_the_caller_s_leverage_book_to_the_ledger_and_the_venue(
    tmp_path: Path,
) -> None:
    # The verify runner registers its own strategies, so config cannot name
    # their leverage. It hands the book in instead. Both consumers must get it.
    config = _config(
        tmp_path,
        paper={
            "instrument_specs": {"BTC": replace(_SPEC, max_leverage=40)},
            "genesis_collateral": GENESIS,
        },
    )
    book = LeverageBook.resolve({"BTC": LeverageSpec(mode="cross", leverage=50)}, traded=["BTC"])
    engine = assemble_engine(config, bus=InMemoryBus(), leverage=book)

    assert engine.portfolio.leverage_for("BTC") == LeverageSpec(mode="cross", leverage=50)

    with capture_events() as events:
        exit_code = asyncio.run(engine.run())

    # The venue refuses the 50x its 40x cap cannot carry. So it got the same book.
    assert exit_code != 0
    faults = [event for event in events if event["event"] == NamedEvent.ENGINE_FAULTED]
    assert len(faults) == 1
    assert "LeverageOutOfBounds" in faults[0]["error"]


def test_an_assembled_engine_reads_the_mark_its_feed_published_before_the_bus_delivers_it(
    tmp_path: Path,
) -> None:
    # A handler ahead of the engine's holds the mark's delivery, as a slow venue
    # call holds the bus (#714). The engine must read the mark anyway. That only
    # holds when the feed and the engine share one view.
    ticks = tmp_path / "ticks.jsonl"
    ticks.write_text(
        '{"symbol": "BTC", "price": "42000", "size": "1", "aggressor_side": "buy",'
        ' "trade_id": "t1", "ts_event": 1000}\n'
    )
    config = _config(tmp_path, replay={"path": ticks})

    async def main() -> MarkTick | None:
        bus = InMemoryBus()
        engine = assemble_engine(config, bus=bus, leverage=resolve_leverage(config))
        held = asyncio.Event()
        release = asyncio.Event()

        async def slow(_: MarkTick) -> None:
            held.set()
            await release.wait()

        # Subscribed before the run, so it is ahead of the engine's own handler.
        bus.subscribe(MarkTick, slow)
        run = asyncio.create_task(engine.run())
        await asyncio.wait_for(held.wait(), timeout=5)
        seen = engine.portfolio.latest_mark("BTC")
        release.set()
        await engine.stop()
        await run
        return seen

    seen = asyncio.run(main())

    assert seen is not None and seen.price == Decimal("42000")


def test_a_live_run_reads_the_leverage_without_touching_a_paper_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole reason ``leverage`` is a top-level field (ADR-0044 §2).

    ADR-0040 §5 originally put the block in ``PaperExchangeConfig``, which
    cannot stand for a reason independent of any venue write: the consumer is
    the venue-agnostic margin model, needed on both paths, and no live run may
    read ``config.paper`` — the hazard ADR-0042 §1 already litigated for genesis
    collateral, where a ``TICKWRIGHT_PAPER__*`` variable governing a live run is
    the failure.

    This config authors no paper block at all, and the live adapter still
    refuses on the configured ``50x`` against the venue's published ``40x``
    cap — which it could only have read from the venue-agnostic field.
    """
    post = FakeExchangeApi(
        {
            "meta": {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]},
            "userAbstraction": "disabled",
        }
    )
    monkeypatch.setattr("tickwright.venues.hyperliquid.transport.post_json", post)
    config = AppConfig(
        exchange="hyperliquid",
        feed="hyperliquid",
        hyperliquid=HyperliquidConfig(
            signing_key=SecretStr(TEST_SIGNING_KEY), symbols=["BTC"], testnet=True
        ),
        strategies=[_strategy("BTC")],
        leverage={"BTC": LeverageSpec(mode="cross", leverage=50)},
    )

    assert config.paper.genesis_collateral is None  # nothing paper was authored

    exchange = build_exchange(
        config,
        bus=InMemoryBus(),
        clock=LiveClock(),
        store=SQLiteStore(":memory:"),
        leverage=resolve_leverage(config),
        marks=LatestMarks(),
    )

    with pytest.raises(LeverageOutOfBounds) as refusal:
        asyncio.run(exchange.start())

    assert "BTC" in str(refusal.value)


def test_cancel_all_builds_on_hyperliquid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Hyperliquid lists every resting order now, hand-placed ones too (#470).
    # So the operator can run cancel-all on real money.
    post = FakeExchangeApi(
        {"meta": {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]}}
    )
    monkeypatch.setattr("tickwright.venues.hyperliquid.transport.post_json", post)
    config = _config(
        tmp_path,
        exchange="hyperliquid",
        hyperliquid={"signing_key": TEST_SIGNING_KEY, "symbols": ["BTC"], "testnet": True},
    )

    assert isinstance(build_exit_job(config, "cancel-all"), Engine)
