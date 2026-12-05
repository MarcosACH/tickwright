"""The soak's silent socket, replayed on the Hyperliquid feed (#729).

On the soak, a market-data socket stayed open and sent nothing for up to 52 s.
Only the websocket keepalive ended it. Meanwhile the account check valued BTC at
a 22 to 26 s old mark, and logged a ``valuation.divergence``.

The issue's repro: the socket sends one mark, then stays open and sends
nothing. The feed must close it at 10 s and reconnect, so marks resume.

The real ``Engine`` and ``HyperliquidFeed``. Only the WebSocket is a fake.
"""

import asyncio

from hyperliquid_fakes import FakeConnector, FakeWsConnection, asset_ctx_frame
from ledgers import GENESIS
from mark_outages import T0, S

from tickwright.adapters.bus import InMemoryBus
from tickwright.adapters.clock import ManualClock
from tickwright.adapters.paper import ImmediateFillModel, PaperExchange
from tickwright.adapters.store import SQLiteStore
from tickwright.domain import MarkTick
from tickwright.engine.runner import Engine
from tickwright.observability.testing import capture_events
from tickwright.venues.hyperliquid import HyperliquidConfig, HyperliquidFeed


def test_marks_resume_eleven_seconds_after_the_market_data_socket_goes_silent() -> None:
    silent = FakeWsConnection([asset_ctx_frame("BTC", "53351")])
    after = FakeWsConnection([asset_ctx_frame("BTC", "53409")])
    connector = FakeConnector([silent, after])

    async def silence() -> list[MarkTick]:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=T0 * S)
        marks: list[MarkTick] = []

        async def record(mark: MarkTick) -> None:
            marks.append(mark)

        bus.subscribe(MarkTick, record)
        engine = Engine(
            bus=bus,
            clock=clock,
            store=SQLiteStore(":memory:"),
            exchange=PaperExchange(
                bus=bus,
                clock=clock,
                fill_model=ImmediateFillModel(),
                genesis_collateral=GENESIS,
                instrument_specs={},
                account_net=dict,
                applied_fills=lambda cloid: (),
                resting_orders=list,
            ),
            feed=HyperliquidFeed(
                config=HyperliquidConfig(symbols=["BTC"]),
                bus=bus,
                clock=clock,
                connect=connector,
            ),
        )
        run = asyncio.create_task(engine.run())
        await asyncio.wait_for(silent.drained.wait(), timeout=2)
        # The socket is open and sends nothing. Time passes one second at a time.
        for second in range(1, 61):
            if after.drained.is_set():
                break
            clock.advance_to((T0 + second) * S)
            for _ in range(20):
                await asyncio.sleep(0)
        await asyncio.wait_for(after.drained.wait(), timeout=2)
        await engine.stop()
        assert await run == 0
        return marks

    with capture_events() as logs:
        marks = asyncio.run(silence())

    assert [m.price for m in marks] == [53351, 53409]
    # 10 s of silence, then the 1 s first backoff. Before #729 it was up to 50 s.
    assert (marks[1].ts_event - marks[0].ts_event) / S == 11
    assert len(connector.asked) == 2
    drops = [log for log in logs if log["event"] == "venue.socket_dropped"]
    assert [d["close_reason"] for d in drops] == ["no market data for 10 s"]
