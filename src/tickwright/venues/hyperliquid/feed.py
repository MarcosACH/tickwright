"""``HyperliquidFeed``: the live ``MarketFeed``, an async WS market-data client.

It connects to the venue directly, with no SDK (ADR-0021), and subscribes two
public channels per coin:

* ``trades`` → one ``MarketTick`` per venue trade (ADR-0027 field mapping:
  ``px``/``sz`` → ``Decimal``, ``time`` ms → engine ns, ``tid`` → the live dedup
  key's trade id);
* ``activeAssetCtx`` → one ``MarkTick`` per update, from ``ctx.markPx``
  (ADR-0039). That is the price the venue margins and liquidates against.

Both are unauthenticated, so the feed holds no key material at all.
"""

import asyncio
import json
from collections.abc import Iterable
from typing import Any

from tickwright.domain import AggressorSide, Clock, EventBus, MarketTick, MarkTick
from tickwright.observability import NamedEvent, named_event

from .config import HyperliquidConfig
from .ingress import ConflatingIngress, MarketData
from .reading import UNREADABLE, figure
from .session import WsSession
from .transport import Connect, WsConnection, open_websocket

_NS_PER_MS = 1_000_000
_NS_PER_SECOND = 1_000_000_000

MARKET_DATA_SILENCE_SECONDS = 10
"""How long the market-data socket may send no market data before the feed
closes it and reconnects (#729).

A socket can stay open and send nothing. Without this limit only the websocket
keepalive ends it, after up to 42 s, and all that time positions are valued at
an old mark. With it, the worst case is this limit, plus the close wait
(``WS_CLOSE_TIMEOUT_SECONDS``), plus the first reconnect backoff.

Healthy market data is never quiet this long. The venue sends ``activeAssetCtx``
about once a second per coin, even when nothing trades. On testnet, 2026-12-04
to 2026-12-05, the longest healthy silence was 6.7 s, and every silence over
20 s was a failure. On mainnet a 3-minute probe saw a 1.46 s maximum, even on
the lowest-volume coin. A module constant, not config, for the reason
``PING_INTERVAL_SECONDS`` gives: the cadence is the venue's.
"""
# A dropped frame/row is echoed into its named event for triage; truncated so a
# pathological payload can never bloat the logs.
_MAX_LOGGED_FRAME = 200


class HyperliquidFeed:
    """The live ``MarketFeed`` adapter for Hyperliquid's two market-data channels."""

    def __init__(
        self,
        *,
        config: HyperliquidConfig,
        bus: EventBus,
        clock: Clock,
        connect: Connect = open_websocket,
    ) -> None:
        self._config = config
        self._bus = bus
        self._clock = clock
        self._seq_by_symbol: dict[str, int] = {}
        # A list, not a set, so the subscribe order is the order given.
        self._symbols = list(config.symbols)
        # When the current socket last sent market data. Reset per connection.
        self._heard_ns = 0
        self._session = WsSession(
            name="market data",
            config=config,
            clock=clock,
            connect=connect,
            subscribe=self._subscribe,
            consume=self._consume,
        )

    def add_symbols(self, symbols: Iterable[str]) -> None:
        # A reconnect subscribes the same list again, so an added coin keeps
        # its prices after a drop.
        for symbol in symbols:
            if symbol not in self._symbols:
                self._symbols.append(symbol)

    async def start(self) -> None:
        await self._session.start()

    async def run(self) -> None:
        await self._session.run()

    async def stop(self) -> None:
        await self._session.stop()

    async def _consume(self, connection: WsConnection) -> None:
        """Read one connection's frames to the bus, for as long as it lives.

        The reader and the drain are separate coroutines, so a slow subscriber
        never stalls the socket (ADR-0023). Either one failing cancels both. The
        buffer is new per connection, so no stale tick survives a reconnect.
        """
        ingress = ConflatingIngress(bus=self._bus)
        self._heard_ns = self._clock.timestamp_ns()
        async with asyncio.TaskGroup() as tg:
            watch = tg.create_task(self._close_when_silent(connection))
            tg.create_task(self._read_frames(connection, ingress, watch))
            tg.create_task(ingress.drain())

    async def _close_when_silent(self, connection: WsConnection) -> None:
        """Close the socket once it has sent no market data for
        ``MARKET_DATA_SILENCE_SECONDS``.

        Closing ends the reader's iteration, so the session sees a drop and
        reconnects. Waits with ``sleep_until`` for the reason the session's ping
        does: a ``ManualClock`` ``sleep`` would move time on its own.
        """
        silence_ns = MARKET_DATA_SILENCE_SECONDS * _NS_PER_SECOND
        while True:
            await self._clock.sleep_until(self._heard_ns + silence_ns)
            if self._clock.timestamp_ns() >= self._heard_ns + silence_ns:
                # The reason reaches the drop log, so an operator can tell this
                # close from a keepalive timeout.
                reason = f"no market data for {MARKET_DATA_SILENCE_SECONDS} s"
                await connection.close(code=1000, reason=reason)
                return

    async def _read_frames(
        self, connection: WsConnection, ingress: ConflatingIngress, watch: asyncio.Task[None]
    ) -> None:
        try:
            async for frame in connection:
                ticks = self._parse(frame)
                if ticks:
                    # Only prices count. A socket that only answers our pings
                    # is alive but useless, so a pong must not reset the timer.
                    self._heard_ns = self._clock.timestamp_ns()
                for tick in ticks:
                    ingress.offer(tick)
                    # One turn of the loop per tick, so a drain that keeps up
                    # publishes each one. Conflation then happens only under real
                    # backpressure (ADR-0023).
                    await asyncio.sleep(0)
        finally:
            ingress.close()
            # The socket is over, so there is nothing left to watch.
            watch.cancel()

    async def _subscribe(self, connection: WsConnection) -> None:
        """Both public channels, per coin: the trades that make ticks and the
        per-coin context that carries the mark (ADR-0027, ADR-0039)."""
        for symbol in self._symbols:
            for channel in ("trades", "activeAssetCtx"):
                message = {"method": "subscribe", "subscription": {"type": channel, "coin": symbol}}
                await connection.send(json.dumps(message))

    def _parse(self, frame: str) -> list[MarketData]:
        """Parse a WS frame into market data, skipping (and naming) the malformed.

        A corrupt frame or row must never fault the feed, because the live stream
        is lossy by contract (ADR-0023). It emits one ``feed.frame_dropped`` and is
        skipped. Good rows in the same batch still flow.

        A frame from another channel is *ignored*, not dropped. The venue's
        ``subscriptionResponse`` and ``pong`` are such frames.
        """
        try:
            message = json.loads(frame)
        except json.JSONDecodeError:
            self._drop_frame(frame)
            return []
        if not isinstance(message, dict):
            # Valid JSON that is not an object breaks the venue's contract. So it
            # is dropped by name, not ignored like the other channels below.
            self._drop_frame(frame)
            return []
        if message.get("channel") == "activeAssetCtx":
            return self._parse_mark(frame, message.get("data"))
        if message.get("channel") != "trades":
            return []
        rows = message.get("data")
        if not isinstance(rows, list):
            self._drop_frame(frame)
            return []
        ticks: list[MarketData] = []
        for row in rows:
            try:
                ticks.append(self._to_tick(row))
            except UNREADABLE:
                self._drop_frame(frame, row)
        return ticks

    def _parse_mark(self, frame: str, data: Any) -> list[MarketData]:
        """One ``activeAssetCtx`` update → one ``MarkTick`` (ADR-0039).

        Only ``ctx.markPx`` is read. ``oraclePx`` is funding's price and ``midPx``
        is the book's. The venue margins a position with neither.

        The channel carries no timestamp, so ``ts_event`` is receipt time. That is
        the freshness a strategy judges against its own clock (ADR-0005).

        There is no shape check first. Every malformed ``data`` or ``ctx`` already
        raises into ``UNREADABLE``.
        """
        try:
            symbol = str(data["coin"])
            price = figure(data["ctx"]["markPx"])
        except UNREADABLE:
            # A bad mark would spread into every Tier-2 number computed from it.
            self._drop_frame(frame, data)
            return []
        now = self._clock.timestamp_ns()
        return [MarkTick(symbol=symbol, price=price, ts_event=now, ts_init=now)]

    def _drop_frame(self, frame: str, row: object = None) -> None:
        """Name one unparseable market-data frame or row and skip it (ADR-0020/0023).

        The offending body is logged, truncated. That is safe only because both
        channels are public and carry no key material. Check that again before a
        new channel uses this."""
        named_event(
            NamedEvent.FEED_FRAME_DROPPED,
            frame=frame[:_MAX_LOGGED_FRAME],
            row=None if row is None else repr(row)[:_MAX_LOGGED_FRAME],
        )

    def _to_tick(self, trade: dict[str, object]) -> MarketTick:
        symbol = str(trade["coin"])
        seq = self._seq_by_symbol.get(symbol, 0)
        self._seq_by_symbol[symbol] = seq + 1
        return MarketTick(
            symbol=symbol,
            # ``figure`` raises into ``UNREADABLE``, so a ``px`` or ``sz`` we cannot
            # trust drops the row instead of making a tick.
            price=figure(trade["px"]),
            size=figure(trade["sz"]),
            aggressor_side=AggressorSide.BUY if trade["side"] == "B" else AggressorSide.SELL,
            trade_id=str(trade["tid"]),
            seq=seq,
            venue_trade_id=True,  # tid is venue-assigned: dedup on {symbol}:{tid} (ADR-0027)
            ts_event=int(str(trade["time"])) * _NS_PER_MS,
            ts_init=self._clock.timestamp_ns(),
        )
