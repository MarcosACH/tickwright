"""``MarkWatch``: logs a mark outage, so an alert can see a dead feed (#717).

A socket that cannot reconnect logs nothing, and neither does an open socket
that sends no data. Both stop the marks. So the engine watches the marks
themselves, from the one latest-mark view every feed writes (#714). Any feed
gets this for free, with no venue code.

It only logs. It changes no order decision (ADR-0039).
"""

from collections.abc import Collection

from tickwright.domain import Clock, MarkTick, duration_ns
from tickwright.observability import NamedEvent, named_event, utc_iso

from .marks import LatestMarks

CHECK_INTERVAL_SECONDS = 5.0
"""How often the engine checks the marks' age.

A fixed value, not config. A stale mark is logged at most this long after it
crossed the threshold. A resume is logged at most this long after the feed
came back. Its gap runs to the newest mark the check sees, so it can read up
to this long more than the true gap."""

_NS_PER_SECOND = 1_000_000_000


class MarkWatch:
    """Checks each traded symbol's latest mark against ``stale_after_seconds``."""

    def __init__(
        self,
        *,
        clock: Clock,
        marks: LatestMarks,
        symbols: Collection[str],
        stale_after_seconds: float,
    ) -> None:
        self._clock = clock
        self._marks = marks
        self._symbols = symbols
        self._stale_after_ns = duration_ns(stale_after_seconds, name="mark_stale_after_seconds")
        # The last mark before each open outage, by symbol. ``None`` when the
        # symbol had no mark at all.
        self._stale: dict[str, MarkTick | None] = {}
        self._first_check_ns: int | None = None

    async def check(self) -> None:
        """Log ``feed.mark_stale`` for a mark too old, and ``feed.mark_resumed`` after one."""
        now = self._clock.timestamp_ns()
        if self._first_check_ns is None:
            self._first_check_ns = now
        first_check_ns = self._first_check_ns
        for symbol in sorted(self._symbols):
            mark = self._marks.latest_mark(symbol)
            if mark is not None and symbol in self._stale:
                last = self._stale[symbol]
                if last is None or mark.ts_event != last.ts_event:
                    del self._stale[symbol]
                    # An outage with no mark before it started at the first check.
                    gap_start_ns = first_check_ns if last is None else last.ts_event
                    named_event(
                        NamedEvent.FEED_MARK_RESUMED,
                        symbol=symbol,
                        gap_seconds=(mark.ts_event - gap_start_ns) // _NS_PER_SECOND,
                    )
            # A symbol with no mark yet waits from the first check. Counting from
            # clock 0 would warn on every replay, because a replay starts far from 0.
            age_ns = now - (first_check_ns if mark is None else mark.ts_event)
            # One warning per outage. A warning on every check would bury the
            # rest of the log during a long outage.
            if age_ns > self._stale_after_ns and symbol not in self._stale:
                self._stale[symbol] = mark
                named_event(
                    NamedEvent.FEED_MARK_STALE,
                    symbol=symbol,
                    last_mark_at=None if mark is None else utc_iso(mark.ts_event),
                    # Whole seconds: a log field is a str or an int, so every
                    # renderer prints it the same way (ADR-0020).
                    age_seconds=age_ns // _NS_PER_SECOND,
                )
