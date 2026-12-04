"""A mark outage reaches the log, so an alert can see a dead feed (#717).

The engine checks each traded symbol's mark age on a cadence. A mark older than
``mark_stale_after_seconds`` logs ``feed.mark_stale``. The next mark logs
``feed.mark_resumed`` with the length of the gap. Real code everywhere, on the
replay feed and its virtual clock (ADR-0022).
"""

from pathlib import Path

from mark_outages import replay_rows, run_replay
from structlog.typing import EventDict

from tickwright.observability.testing import capture_events


def _outage_events(
    tmp_path: Path, rows: list[tuple[str, int]], *, traded: set[str]
) -> list[EventDict]:
    path = replay_rows(tmp_path, rows)
    with capture_events() as logs:
        run_replay(path, traded=traded, last_offset=rows[-1][1])
    return [log for log in logs if str(log["event"]).startswith("feed.mark_")]


def test_a_mark_gap_over_a_minute_logs_a_stale_warning(tmp_path: Path) -> None:
    # The soak's outage, shortened: a mark, then two minutes of nothing.
    events = _outage_events(tmp_path, [("BTC", 0), ("BTC", 120)], traded={"BTC"})

    stale = [event for event in events if event["event"] == "feed.mark_stale"]
    assert len(stale) == 1
    assert stale[0]["log_level"] == "warning"
    assert stale[0]["symbol"] == "BTC"
    assert stale[0]["last_mark_at"] == "2026-12-03T08:55:25.000000Z"
    # The check that saw the gap ran when the clock reached the next row.
    assert stale[0]["age_seconds"] == 120
