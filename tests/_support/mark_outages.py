"""A whole engine on a replay with gaps in it, for the mark-outage tests (#717).

The engine test and the catalog walk both drive a mark outage this way, so the
scenario lives once. Real code everywhere: the replay feed, its virtual clock,
the in-memory bus, the paper venue and an in-memory store (ADR-0022).
"""

import asyncio
import json
from pathlib import Path

from ledgers import GENESIS
from never_wakes import NeverWakes

from tickwright.adapters.bus import InMemoryBus
from tickwright.adapters.clock import ManualClock
from tickwright.adapters.feed import ReplayFeed
from tickwright.adapters.paper import ImmediateFillModel, PaperExchange
from tickwright.adapters.store import SQLiteStore
from tickwright.domain import MarketTick, OrderEvent
from tickwright.engine.runner import Engine, EngineConfig

S = 1_000_000_000
T0 = 1_796_288_125
"""2026-12-03 08:55:25 UTC, when the soak's feed went quiet."""


class _LastRow(NeverWakes):
    """A strategy that only says when the replay reached its last row."""

    strategy_id = "watcher"

    def __init__(self, last_tick_ns: int) -> None:
        self._last_tick_ns = last_tick_ns
        self.done = asyncio.Event()

    async def on_tick(self, tick: MarketTick) -> None:
        if tick.ts_event == self._last_tick_ns:
            self.done.set()

    async def on_order_event(self, event: OrderEvent) -> None:
        return None

    def set_next_seq(self, next_seq: int) -> None:
        return None

    def snapshot(self) -> bytes:
        return b""

    def restore(self, data: bytes) -> None:
        return None


def replay_rows(directory: Path, rows: list[tuple[str, int]]) -> Path:
    """A recording with one trade per ``(symbol, seconds after T0)`` row.

    The replay feed derives one mark from each trade (ADR-0039), so each row
    is also a mark."""
    path = directory / "ticks.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(
                {
                    "symbol": symbol,
                    "price": "56512",
                    "size": "1",
                    "aggressor_side": "buy",
                    "trade_id": f"{symbol}-{offset}",
                    "ts_event": (T0 + offset) * S,
                }
            )
            for symbol, offset in rows
        )
        + "\n"
    )
    return path


def run_replay(
    path: Path, *, traded: set[str], last_offset: int, config: EngineConfig | None = None
) -> None:
    """Replay ``path`` through a whole engine that trades ``traded``, then stop it.

    ``last_offset`` is the last row's offset. The run stops once a strategy has
    seen it, so every check the file's clock reaches has run."""

    async def main() -> None:
        clock = ManualClock()
        bus = InMemoryBus()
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
            feed=ReplayFeed(path=path, bus=bus, clock=clock),
            config=config,
        )
        watcher = _LastRow(last_tick_ns=(T0 + last_offset) * S)
        engine.register(watcher, symbols=traded)
        run = asyncio.create_task(engine.run())
        await asyncio.wait_for(watcher.done.wait(), timeout=5)
        await engine.stop()
        assert await run == 0

    asyncio.run(main())
