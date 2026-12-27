"""``ConflatingIngress``: the buffer between a live WS reader and the ``EventBus``
(ADR-0023). It keeps the latest value per stream per symbol.

A live feed must keep draining its socket while a slow subscriber is
mid-``publish``. So the reader ``offer``s into this buffer, and a separate
``drain`` coroutine publishes from it. Under backpressure the buffer
**conflates**: the newest value wins, and each superseded one emits one
``feed.lagged``. That is sound because both events are last-value-wins (GLOSSARY.md
**Conflation**).

The key is ``(stream, symbol)``, not the symbol alone. A mark is not a later
version of a trade, so a BTC mark must never replace the BTC trade queued beside
it.

A second venue is the signal to promote this to a shared home, not before
(ADR-0031).
"""

import asyncio

from tickwright.domain import EventBus, MarketTick, MarkTick
from tickwright.observability import NamedEvent, named_event

type MarketData = MarketTick | MarkTick
"""What the live feed sources: the two last-value-wins market-data events.

The one spelling of that set, so a third stream widens this line and the type
checker finds both sides. It is here and not in ``feed.py``, because ``feed.py``
imports this module and the reverse would be a cycle."""


class ConflatingIngress:
    """A latest-value buffer draining market data to the bus under backpressure."""

    def __init__(self, *, bus: EventBus) -> None:
        self._bus = bus
        self._pending: dict[tuple[type[MarketData], str], MarketData] = {}
        self._wake = asyncio.Event()
        self._closed = False

    def offer(self, event: MarketData) -> None:
        """Fold one event in. Keep-latest per stream per symbol: superseding an
        unpublished one emits one ``feed.lagged`` per drop, never silently
        (ADR-0023)."""
        key = (type(event), event.symbol)
        dropped = self._pending.pop(key, None)
        if dropped is not None:
            named_event(
                NamedEvent.FEED_LAGGED,
                symbol=dropped.symbol,
                # Both streams define ``event_id``, but the type checker does not
                # make a third one do so. The base ``Event`` property raises, which
                # would fault the feed on its first drop. The domain's key gate over
                # ``publishable_event_types`` catches that.
                event_id=dropped.event_id,
                # Needed beside the key. A live trade's key is ``symbol:tid`` and a
                # mark's is ``symbol:ts_event``, so both read as ``symbol:digits``.
                stream=type(dropped).__name__,
            )
        self._pending[key] = event
        self._wake.set()

    def close(self) -> None:
        """Signal no more events; ``drain`` finishes the buffer and returns."""
        self._closed = True
        self._wake.set()

    async def drain(self) -> None:
        """Publish buffered events to the bus until closed and empty."""
        while True:
            while self._pending:
                key = next(iter(self._pending))
                await self._bus.publish(self._pending.pop(key))
            if self._closed:
                return
            # No yield between the emptiness check and clear/wait, so an event
            # offered in during the last publish cannot slip past unseen.
            self._wake.clear()
            await self._wake.wait()
