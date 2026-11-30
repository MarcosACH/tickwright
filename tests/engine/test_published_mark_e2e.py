"""The guard reads the newest mark the feed published, not the one the bus delivered (#714).

A slow venue call on one symbol holds the bus. A fresh mark for another symbol then
waits in the queue behind that symbol's next signal. The guard must still see it.
Real code everywhere except the HTTP transport and the clock (ADR-0022).
"""

import asyncio
from decimal import Decimal

import pytest
from bus_backends import BUS_BACKENDS, make_bus
from hyperliquid_fakes import TEST_SIGNING_KEY, FakeExchangeApi, resting_response
from ledgers import checkpointer
from pydantic import SecretStr

from tickwright.adapters.clock import ManualClock
from tickwright.adapters.store import SQLiteStore
from tickwright.domain import (
    ExecutionReport,
    InstrumentSpec,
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


def _states_after_one_wake(
    backend: str, *, btc_place_seconds: float, fresh_eth_mark: bool = True
) -> dict[str, OrderState]:
    """One wake emits a BTC sell, then an ETH sell, as the soak exerciser does.

    The venue holds the BTC place for ``btc_place_seconds``. During that call the
    feed publishes a fresh ETH mark from its own task, as ``ConflatingIngress``
    does, unless ``fresh_eth_mark`` is false. Returns each order's state."""

    async def main() -> dict[str, OrderState]:
        bus = make_bus(backend)
        marks = LatestMarks()
        # The feed's bus. Only the feed publishes marks, and only through this.
        feed_bus = MarkingBus(bus, marks)
        clock = ManualClock(start_ns=NS)
        venue = FakeExchangeApi({"order": resting_response(oid=91)})
        feed_tasks: list[asyncio.Task[None]] = []

        async def post(url: str, payload: dict) -> object:
            orders = (payload.get("action") or {}).get("orders") or []
            if orders and orders[0]["a"] == ASSET["BTC"]:
                clock.advance_to(clock.timestamp_ns() + int(btc_place_seconds * SEC))
            if orders and orders[0]["a"] == ASSET["BTC"] and fresh_eth_mark:
                now = clock.timestamp_ns()
                fresh = MarkTick(symbol="ETH", price=PRICE["ETH"], ts_event=now, ts_init=now)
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
            await bus.publish(_far_sell("ETH", 2))

        bus.subscribe(PlaceSignal, manager.on_signal)
        bus.subscribe(ExecutionReport, manager.on_execution_report)
        bus.subscribe(Wake, on_wake)
        await bus.start()
        try:
            for symbol in SPECS:
                await feed_bus.publish(
                    MarkTick(symbol=symbol, price=PRICE[symbol], ts_event=NS, ts_init=NS)
                )
            await bus.publish(Wake(strategy_id="soak", ts_event=NS, ts_init=NS))
            await asyncio.gather(*feed_tasks)
            await bus.drain()
            states = {}
            for signal in (_far_sell("BTC", 1), _far_sell("ETH", 2)):
                order = store.get_order(derive_cloid(signal.signal_id))
                assert order is not None
                states[signal.symbol] = order.state
            return states
        finally:
            await bus.close()
            store.close()

    return asyncio.run(main())


@pytest.mark.parametrize("backend", BUS_BACKENDS)
def test_a_slow_place_on_one_symbol_does_not_deny_another_on_a_fresh_mark(backend: str) -> None:
    # 10.1 s is past the default mark max age of 10 s. The ETH mark from before
    # the wake is that old when ETH is checked, but a fresh one was published.
    states = _states_after_one_wake(backend, btc_place_seconds=10.1)

    assert states == {"BTC": OrderState.LIVE, "ETH": OrderState.LIVE}


@pytest.mark.parametrize("backend", BUS_BACKENDS)
def test_a_mark_older_than_the_max_age_still_denies_after_a_slow_place(backend: str) -> None:
    # The same slow BTC place, but the feed publishes nothing new for ETH. The newest
    # ETH mark is 10.1 s old at check time, past the 10 s max age.
    states = _states_after_one_wake(backend, btc_place_seconds=10.1, fresh_eth_mark=False)

    assert states == {"BTC": OrderState.LIVE, "ETH": OrderState.DENIED}
