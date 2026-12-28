"""``ReplayFeed``: a ``MarketFeed`` that replays a recorded file (ADR-0027).

The file has one JSON trade per line. For each row the feed advances the
``ReplayClock`` to ``ts_event``, then publishes a ``MarkTick`` at the trade price
(ADR-0039) and the ``MarketTick``. Every row is delivered, in file order.
"""

import asyncio
import json
from collections.abc import Iterable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import TypedDict

from tickwright.domain import (
    AggressorSide,
    EventBus,
    MarketTick,
    MarkTick,
    ReplayClock,
    exact_figure,
)


class _TickRow(TypedDict):
    """The JSONL row schema a ``ReplayFeed`` reads (one last-trade tick per line)."""

    symbol: str
    price: str
    size: str
    aggressor_side: str
    trade_id: str
    ts_event: int


class ReplayFeed:
    """A file-backed ``MarketFeed`` that replays recorded ticks deterministically."""

    def __init__(self, *, path: Path, bus: EventBus, clock: ReplayClock) -> None:
        self._path = path
        self._bus = bus
        self._clock = clock
        # The next ``seq`` per symbol. It orders ticks that share a nanosecond.
        self._seq_by_symbol: dict[str, int] = {}

    def add_symbols(self, symbols: Iterable[str]) -> None:
        """No-op: the file decides which symbols play (ADR-0059)."""

    async def start(self) -> None:  # noqa: B027 - a file needs no connecting.
        """No-op: replay has nothing to connect. ``run`` reads the file."""

    async def run(self) -> None:
        for row in self._read_rows():
            # ``_to_tick`` advances virtual time, which can release a cadence. Yield
            # once so it runs before this row is published. Nothing else on this
            # path suspends, so it would starve until end of file (ADR-0033).
            tick = self._to_tick(row)
            await asyncio.sleep(0)
            # The mark goes first. A handler of the trade must already hold the mark
            # of that instant. Otherwise a fill on the first row has no mark to be
            # valued at, and it reads ``None`` until the next row.
            await self._bus.publish(self._to_mark(tick))
            await self._bus.publish(tick)

    async def stop(self) -> None:  # noqa: B027 - replay has no live resources to release.
        """No-op: a replay drains at ``run`` and holds nothing open."""

    def _read_rows(self) -> Iterator[_TickRow]:
        with self._path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    yield json.loads(line)

    @staticmethod
    def _to_mark(tick: MarketTick) -> MarkTick:
        """The trade price as the mark, because a trade file has no marks (ADR-0039).

        It keeps the tick's own times and ``seq``, so each replay gives the same ids.
        """
        return MarkTick(
            ts_event=tick.ts_event,
            ts_init=tick.ts_init,
            symbol=tick.symbol,
            price=tick.price,
            seq=tick.seq,
        )

    def _to_tick(self, row: _TickRow) -> MarketTick:
        symbol = row["symbol"]
        ts_event = int(row["ts_event"])
        # Advance the clock first, so ts_init reflects the tick's own instant.
        self._clock.advance_to(ts_event)
        seq = self._seq_by_symbol.get(symbol, 0)
        self._seq_by_symbol[symbol] = seq + 1
        return MarketTick(
            ts_event=ts_event,
            ts_init=self._clock.timestamp_ns(),
            symbol=symbol,
            # ``Decimal("NaN")`` parses. ``exact_figure`` raises on it here, or it
            # would fail later in a layer that read the tick correctly.
            price=exact_figure(Decimal(str(row["price"]))),
            size=exact_figure(Decimal(str(row["size"]))),
            aggressor_side=AggressorSide(row["aggressor_side"]),
            trade_id=str(row["trade_id"]),
            seq=seq,
        )
