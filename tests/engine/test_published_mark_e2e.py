"""The guard reads the newest mark the feed published, not the one the bus delivered (#714).

A slow venue call on one symbol holds the bus. A fresh mark for another symbol then
waits in the queue behind that symbol's next signal. The guard must still see it.
Real code everywhere except the HTTP transport and the clock (ADR-0022).
"""

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pytest
from bus_backends import BUS_BACKENDS, make_bus
from hyperliquid_fakes import TEST_SIGNING_KEY, FakeExchangeApi, resting_response
from ledgers import GENESIS, checkpointer
from pydantic import SecretStr

from tickwright.adapters.clock import ManualClock
from tickwright.adapters.paper import ImmediateFillModel, PaperExchange
from tickwright.adapters.store import SQLiteStore
from tickwright.domain import (
    AggressorSide,
    ExecutionReport,
    InstrumentSpec,
    MarketTick,
    MarkTick,
    OrderState,
    OrderType,
    PlaceSignal,
    Side,
    TimeInForce,
    derive_cloid,
)
from tickwright.domain.events import Wake
from tickwright.engine.execution import ExecutionManager
from tickwright.engine.guard import PreTradeLimits, RealGuard, SymbolLimits
from tickwright.engine.marks import LatestMarks, MarkingBus
from tickwright.engine.runner import Engine
from tickwright.venues.hyperliquid import (
    HyperliquidConfig,
    HyperliquidExchange,
    HyperliquidUniverse,
)

NS = 1_700_000_060_000 * 1_000_000
SEC = 1_000_000_000
SPECS = {
    "BTC": InstrumentSpec(
        symbol="BTC", sz_decimals=5, max_decimals=6, min_notional=Decimal("10"), max_sig_figs=5
    ),
    "ETH": InstrumentSpec(
        symbol="ETH", sz_decimals=4, max_decimals=6, min_notional=Decimal("10"), max_sig_figs=5
    ),
}
ASSET = {"BTC": 3, "ETH": 4}
PRICE = {"BTC": Decimal("104000"), "ETH": Decimal("3000")}
# About 20 USD each, under the value cap of 25 below.
QTY = {"BTC": Decimal("0.00019"), "ETH": Decimal("0.0065")}


def _far_sell(symbol: str, seq: int) -> PlaceSignal:
    # A sell limit needs the mark under a value cap (ADR-0051, #391).
    return PlaceSignal(
        ts_event=NS,
        ts_init=NS,
        strategy_id="soak",
        symbol=symbol,
        seq=seq,
        side=Side.SELL,
        quantity=QTY[symbol],
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.GTC,
        price=PRICE[symbol] * Decimal("1.02"),
        post_only=True,
    )


def _market_sell(symbol: str, seq: int) -> PlaceSignal:
    return PlaceSignal(
        ts_event=NS,
        ts_init=NS,
        strategy_id="soak",
        symbol=symbol,
        seq=seq,
        side=Side.SELL,
        quantity=QTY[symbol],
        order_type=OrderType.MARKET,
        time_in_force=TimeInForce.IOC,
    )


@dataclass(frozen=True)
class _Outcome:
    states: dict[str, OrderState]
    # The price the ETH order went out at, or None if it never reached the venue.
    eth_wire_price: str | None


def _after_one_wake(
    backend: str,
    *,
    btc_place_seconds: float,
    fresh_eth_price: Decimal | None = PRICE["ETH"],
    eth_market: bool = False,
    wall_clock_step_seconds: float = 0.0,
) -> _Outcome:
    """One wake emits a BTC sell, then an ETH sell, as the soak exerciser does.

    The venue holds the BTC place for ``btc_place_seconds``. During that call the
    feed publishes a fresh ETH mark at ``fresh_eth_price`` from its own task, as
    ``ConflatingIngress`` does. ``None`` publishes nothing. The ETH sell is a far
    limit, or a MARKET when ``eth_market`` is set.

    ``wall_clock_step_seconds`` moves the fresh mark's stamp by that much. A live
    feed stamps a mark with wall time, and wall time can step back. ``ManualClock``
    never moves back, so the step is put on the stamp instead."""
    eth_signal = _market_sell("ETH", 2) if eth_market else _far_sell("ETH", 2)

    async def main() -> _Outcome:
        bus = make_bus(backend)
        marks = LatestMarks()
        # The feed's bus. Only the feed publishes marks, and only through this.
        feed_bus = MarkingBus(bus, marks)
        clock = ManualClock(start_ns=NS)
        venue = FakeExchangeApi({"order": resting_response(oid=91)})
        feed_tasks: list[asyncio.Task[None]] = []
        eth_wire_prices: list[str] = []

        async def post(url: str, payload: dict) -> object:
            orders = (payload.get("action") or {}).get("orders") or []
            if orders and orders[0]["a"] == ASSET["ETH"]:
                eth_wire_prices.append(orders[0]["p"])
            if orders and orders[0]["a"] == ASSET["BTC"]:
                clock.advance_to(clock.timestamp_ns() + int(btc_place_seconds * SEC))
            if orders and orders[0]["a"] == ASSET["BTC"] and fresh_eth_price is not None:
                now = clock.timestamp_ns() + int(wall_clock_step_seconds * SEC)
                fresh = MarkTick(symbol="ETH", price=fresh_eth_price, ts_event=now, ts_init=now)
                feed_tasks.append(asyncio.create_task(feed_bus.publish(fresh)))
                # One loop turn, so the feed task starts its publish now.
                await asyncio.sleep(0)
            return await venue(url, payload)

        exchange = HyperliquidExchange(
            config=HyperliquidConfig(
                testnet=True, symbols=list(SPECS), signing_key=SecretStr(TEST_SIGNING_KEY)
            ),
            bus=bus,
            clock=clock,
            marks=marks,
            universe=HyperliquidUniverse(specs=SPECS, asset_indices=ASSET),
            post=post,
            startup_timeout_seconds=60.0,
            cut_part_wait_seconds=5.0,
        )
        store = SQLiteStore(":memory:")
        checks = checkpointer(store, clock=clock, marks=marks)
        limits = PreTradeLimits(
            symbols={symbol: SymbolLimits(max_order_value=Decimal("25")) for symbol in SPECS}
        )
        guard = RealGuard(specs=SPECS, store=store, clock=clock, limits=limits)
        manager = ExecutionManager(bus=bus, exchange=exchange, checkpointer=checks, guard=guard)

        async def on_wake(wake: Wake) -> None:
            await bus.publish(_far_sell("BTC", 1))
            await bus.publish(eth_signal)

        bus.subscribe(PlaceSignal, manager.on_signal)
        bus.subscribe(ExecutionReport, manager.on_execution_report)
        bus.subscribe(Wake, on_wake)
        await bus.start()
        try:
            for symbol in SPECS:
                await feed_bus.publish(
                    MarkTick(symbol=symbol, price=PRICE[symbol], ts_event=NS, ts_init=NS)
                )
                # A MARKET is also bounded by the last trade (ADR-0059).
                await feed_bus.publish(
                    MarketTick(
                        symbol=symbol,
                        price=PRICE[symbol],
                        size=Decimal("1"),
                        aggressor_side=AggressorSide.BUY,
                        trade_id="t",
                        seq=0,
                        ts_event=NS,
                        ts_init=NS,
                    )
                )
            await bus.publish(Wake(strategy_id="soak", ts_event=NS, ts_init=NS))
            await asyncio.gather(*feed_tasks)
            await bus.drain()
            states = {}
            for signal in (_far_sell("BTC", 1), eth_signal):
                order = store.get_order(derive_cloid(signal.signal_id))
                assert order is not None
                states[signal.symbol] = order.state
            return _Outcome(
                states=states, eth_wire_price=eth_wire_prices[0] if eth_wire_prices else None
            )
        finally:
            await bus.close()
            store.close()

    return asyncio.run(main())


@pytest.mark.parametrize("backend", BUS_BACKENDS)
def test_a_slow_place_on_one_symbol_does_not_deny_another_on_a_fresh_mark(backend: str) -> None:
    # 10.1 s is past the default mark max age of 10 s. The ETH mark from before
    # the wake is that old when ETH is checked, but a fresh one was published.
    outcome = _after_one_wake(backend, btc_place_seconds=10.1)

    assert outcome.states == {"BTC": OrderState.LIVE, "ETH": OrderState.LIVE}


@pytest.mark.parametrize("backend", BUS_BACKENDS)
def test_a_mark_older_than_the_max_age_still_denies_after_a_slow_place(backend: str) -> None:
    # The same slow BTC place, but the feed publishes nothing new for ETH. The newest
    # ETH mark is 10.1 s old at check time, past the 10 s max age.
    outcome = _after_one_wake(backend, btc_place_seconds=10.1, fresh_eth_price=None)

    assert outcome.states == {"BTC": OrderState.LIVE, "ETH": OrderState.DENIED}


@pytest.mark.parametrize("backend", BUS_BACKENDS)
def test_a_market_order_is_capped_by_the_mark_published_during_a_slow_place(
    backend: str,
) -> None:
    # The ETH mark moves from 3000 to 3100 while the BTC place is slow. A sell
    # takes no less than the mark less the 5% slippage bound: 3100 x 0.95.
    # The old mark would give 2850.
    outcome = _after_one_wake(
        backend, btc_place_seconds=1.0, fresh_eth_price=Decimal("3100"), eth_market=True
    )

    assert outcome.eth_wire_price == "2945"


@pytest.mark.parametrize("backend", BUS_BACKENDS)
def test_a_mark_published_after_the_wall_clock_steps_back_replaces_the_held_one(
    backend: str,
) -> None:
    # The wall clock steps back 5 s, so the fresh ETH mark carries an older stamp
    # than the one held. It is still the newest mark the feed has. Keeping the old
    # one would price the MARKET at 3000 x 0.95 = 2850 for as long as the step.
    outcome = _after_one_wake(
        backend,
        btc_place_seconds=1.0,
        fresh_eth_price=Decimal("3100"),
        eth_market=True,
        wall_clock_step_seconds=-5.0,
    )

    assert outcome.eth_wire_price == "2945"


class _QuietFeed:
    """A live feed that publishes nothing by itself. The test publishes for it."""

    def __init__(self) -> None:
        self.started = asyncio.Event()

    def add_symbols(self, symbols: Iterable[str]) -> None:
        return None

    async def start(self) -> None:
        return None

    async def run(self) -> None:
        self.started.set()
        await asyncio.Event().wait()

    async def stop(self) -> None:
        return None


@pytest.mark.parametrize("backend", BUS_BACKENDS)
def test_a_late_delivered_mark_does_not_replace_a_newer_published_one(
    backend: str, tmp_path: Path
) -> None:
    # A slow handler holds the bus. The feed publishes an old mark, then a new one.
    # The engine also hears marks on the bus (#565), so the old one is delivered
    # after the new one was published. The engine must keep the new one.
    old = MarkTick(symbol="BTC", price=Decimal("40000"), ts_event=1_000, ts_init=1_000)
    new = MarkTick(symbol="BTC", price=Decimal("40100"), ts_event=2_000, ts_init=2_000)
    trade = MarketTick(
        symbol="BTC",
        price=Decimal("40000"),
        size=Decimal("1"),
        aggressor_side=AggressorSide.BUY,
        trade_id="t-1",
        seq=1,
        ts_event=500,
        ts_init=500,
    )

    async def main() -> list[MarkTick | None]:
        bus = make_bus(backend)
        marks = LatestMarks()
        feed_bus = MarkingBus(bus, marks)
        clock = ManualClock()
        feed = _QuietFeed()
        engine = Engine(
            bus=bus,
            clock=clock,
            store=SQLiteStore(tmp_path / "saga.db"),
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
            marks=marks,
        )
        release = asyncio.Event()
        held = asyncio.Event()
        seen: list[MarkTick | None] = []

        async def slow(_: MarketTick) -> None:
            held.set()
            await release.wait()

        async def probe(_: MarkTick) -> None:
            seen.append(engine.portfolio.latest_mark("BTC"))

        bus.subscribe(MarketTick, slow)
        bus.subscribe(MarkTick, probe)
        run = asyncio.create_task(engine.run())
        await asyncio.wait_for(feed.started.wait(), timeout=5)
        publishes = [asyncio.create_task(feed_bus.publish(trade))]
        await asyncio.wait_for(held.wait(), timeout=5)
        # Each from its own task, as a feed does. A Kafka publish returns only
        # once the bus delivered it. One loop turn starts each publish in order.
        for mark in (old, new):
            publishes.append(asyncio.create_task(feed_bus.publish(mark)))
            await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(*publishes), timeout=5)
        await asyncio.wait_for(_until(lambda: len(seen) == 2), timeout=5)
        seen.append(engine.portfolio.latest_mark("BTC"))
        await asyncio.wait_for(engine.stop(), timeout=5)
        await asyncio.wait_for(run, timeout=5)
        return seen

    assert asyncio.run(main()) == [new, new, new]


async def _until(condition: Callable[[], bool]) -> None:
    while not condition():
        await asyncio.sleep(0)
