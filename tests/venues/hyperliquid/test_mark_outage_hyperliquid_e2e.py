"""The soak's feed outage, replayed on the Hyperliquid feed, now reaches the log (#717).

The issue's repro: the socket sends one frame and hangs up. The next 40 connects
fail. The 42nd connect returns a socket that sends one frame. Before #717 the log
held one ``venue.socket_dropped`` for all of it.

The real ``Engine`` and ``HyperliquidFeed``. Only the WebSocket is a fake.
"""

import asyncio

from hyperliquid_fakes import FakeConnector, FakeWsConnection, asset_ctx_frame
from ledgers import GENESIS
from mark_outages import T0, S
from never_wakes import NeverWakes
from structlog.typing import EventDict

from tickwright.adapters.bus import InMemoryBus
from tickwright.adapters.clock import ManualClock
from tickwright.adapters.paper import ImmediateFillModel, PaperExchange
from tickwright.adapters.store import SQLiteStore
from tickwright.domain import MarketTick, OrderEvent
from tickwright.engine.mark_watch import CHECK_INTERVAL_SECONDS
from tickwright.engine.runner import Engine
from tickwright.observability.testing import capture_events
from tickwright.venues.hyperliquid import HyperliquidConfig, HyperliquidFeed


class _WallClock(ManualClock):
    """A virtual clock where a sleep moves time for every waiter, as a wall clock does.

    ``ManualClock.sleep`` moves time but wakes no one parked in ``sleep_until``.
    The mark check parks there. Under it, no check would run during the backoff.
    The live feed runs on ``LiveClock`` (``build_clock``), where both kinds of
    wait see the same time. This clock gives the test that, with no real wait.
    """

    async def sleep(self, seconds: float) -> None:
        self.advance_to(self.timestamp_ns() + int(seconds * S))
        # Let the woken checks run before the sleeper goes on.
        await asyncio.sleep(0)


class _Quiet(NeverWakes):
    """A strategy that trades BTC and never sends a signal."""

    strategy_id = "quiet"

    async def on_tick(self, tick: MarketTick) -> None:
        return None

    async def on_order_event(self, event: OrderEvent) -> None:
        return None

    def set_next_seq(self, next_seq: int) -> None:
        return None

    def snapshot(self) -> bytes:
        return b""

    def restore(self, data: bytes) -> None:
        return None


async def _until_logged(logs: list[EventDict], event: str) -> None:
    while not any(log["event"] == event for log in logs):
        await asyncio.sleep(0)


def test_a_feed_that_cannot_reconnect_logs_a_stale_mark_then_its_resume() -> None:
    before = FakeWsConnection([asset_ctx_frame("BTC", "56512")], drop_when_drained=True)
    after = FakeWsConnection([asset_ctx_frame("BTC", "56512")])
    connector = FakeConnector([before, *[OSError("venue unreachable")] * 40, after])

    async def outage(logs: list[EventDict]) -> None:
        bus = InMemoryBus()
        clock = _WallClock(start_ns=T0 * S)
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
        engine.register(_Quiet(), symbols={"BTC"})
        run = asyncio.create_task(engine.run())
        await asyncio.wait_for(after.drained.wait(), timeout=2)
        # The feed is back. The next check sees the new mark.
        clock.advance_to(clock.timestamp_ns() + int(CHECK_INTERVAL_SECONDS * S))
        await asyncio.wait_for(_until_logged(logs, "feed.mark_resumed"), timeout=2)
        await engine.stop()
        assert await run == 0

    with capture_events() as logs:
        asyncio.run(outage(logs))

    assert len(connector.asked) == 42
    events = [log for log in logs if str(log["event"]).startswith("feed.mark_")]
    assert [event["event"] for event in events] == ["feed.mark_stale", "feed.mark_resumed"]
    stale, resumed = events
    assert stale["symbol"] == "BTC"
    assert stale["last_mark_at"] == "2026-12-03T08:55:25.000000Z"
    # Logged while the connects still failed, not when the feed came back.
    assert 60 < stale["age_seconds"] < 2163
    # The issue measured 2,163 virtual seconds from the hangup to the next frame.
    assert resumed["symbol"] == "BTC"
    assert resumed["gap_seconds"] == 2163
