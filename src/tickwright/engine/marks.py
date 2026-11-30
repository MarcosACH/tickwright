"""The one latest-mark view per process, written when the feed publishes (ADR-0039, #714).

A mark used to reach its readers through the bus. A slow venue call holds the bus, so a
fresh mark waited behind the next signal, and the guard denied that signal for a stale
mark the engine already had. Now the feed's bus writes this view before it forwards the
mark. The guard, the portfolio, and the venue's price cap all read the same view.
"""

import asyncio
from collections.abc import Mapping
from types import MappingProxyType

from tickwright.domain import Event, EventBus, MarkTick
from tickwright.domain.protocols import Handler


class LatestMarks:
    """The newest published mark per symbol. No history and no store write."""

    def __init__(self) -> None:
        self._marks: dict[str, MarkTick] = {}
        # Replaced on every mark, so a waiter wakes once per mark (#682).
        self._arrived = asyncio.Event()

    def observe_mark(self, mark: MarkTick) -> None:
        """Take ``mark`` as its symbol's latest, unless the view holds a newer one.

        Two paths write here. ``MarkingBus`` writes at publish, and the engine's
        bus subscription writes at delivery. A delivery can come after a newer
        publish, so an older mark is dropped (#714).
        """
        held = self._marks.get(mark.symbol)
        if held is not None and mark.ts_event < held.ts_event:
            return
        self._marks[mark.symbol] = mark
        arrived, self._arrived = self._arrived, asyncio.Event()
        arrived.set()

    def latest_mark(self, symbol: str) -> MarkTick | None:
        """The newest mark for ``symbol``, or ``None`` before the first one."""
        return self._marks.get(symbol)

    def by_symbol(self) -> Mapping[str, MarkTick]:
        """Every symbol's newest mark, read-only."""
        return MappingProxyType(self._marks)

    async def marks_after(self, observed: Mapping[str, int]) -> None:
        """Return once every symbol in ``observed`` has a mark newer than its stamp.

        It never times out. The caller bounds the wait (#682).
        """
        while not all(
            (mark := self._marks.get(symbol)) is not None and mark.ts_event > ts_ns
            for symbol, ts_ns in observed.items()
        ):
            await self._arrived.wait()


class MarkingBus:
    """The bus the feed publishes on. It writes each mark to the view, then forwards it.

    Only the feeds get this wrapper. So every feed and both bus backends are covered,
    and a new venue's feed cannot forget the view.
    """

    def __init__(self, bus: EventBus, marks: LatestMarks) -> None:
        self._bus = bus
        self._marks = marks

    def subscribe[E: Event](self, event_type: type[E], handler: Handler[E]) -> None:
        self._bus.subscribe(event_type, handler)

    async def start(self) -> None:
        await self._bus.start()

    async def publish(self, event: Event) -> None:
        # Before the forward, which may wait behind a slow handler. The mark is
        # received now, even if the bus delivers it later.
        if isinstance(event, MarkTick):
            self._marks.observe_mark(event)
        await self._bus.publish(event)

    async def drain(self) -> None:
        await self._bus.drain()

    async def close(self) -> None:
        await self._bus.close()
