"""``FeedHandle``: the one way the engine starts the feed, on every run.

A normal run and an exit run both start the feed here, so it starts and stops
in one place (ADR-0024 step 7, ADR-0052).
"""

import asyncio
from collections.abc import Callable, Collection

from tickwright.domain import MarketFeed
from tickwright.observability import NamedEvent, named_event


class FeedHandle:
    """The one way the engine starts the feed.

    A normal run starts it with no symbols to add. An exit job starts it for the
    symbols it needs. The engine builds it over its own task group, so the feed
    loop is supervised the same way on both paths.
    """

    def __init__(
        self,
        feed: MarketFeed,
        tasks: asyncio.TaskGroup,
        *,
        on_started: Callable[[Collection[str]], None],
    ) -> None:
        self._feed = feed
        self._tasks = tasks
        self._on_started = on_started
        self.task: asyncio.Task[None] | None = None
        """The feed loop, for the engine's teardown. ``None`` until started."""

    async def start(self, symbols: Collection[str] = ()) -> None:
        """Add ``symbols`` to the feed, connect it, call ``on_started``, then run its loop."""
        # A third-party feed may not support adding symbols. A normal run adds
        # none, so it must not call at all.
        if symbols:
            self._feed.add_symbols(symbols)
        await self._feed.start()
        named_event(NamedEvent.ENGINE_FEED_STARTED)
        # Only here does the engine know every symbol the feed carries. An exit
        # job learns its own from the venue, just before it starts the feed.
        # It runs before the loop, so a replay cannot move the clock first.
        self._on_started(symbols)
        self.task = self._tasks.create_task(self._feed.run())

    async def ended(self) -> None:
        """Wait for the feed loop to return. A feed that fails faults the run instead."""
        if self.task is not None:
            await asyncio.wait([self.task])
