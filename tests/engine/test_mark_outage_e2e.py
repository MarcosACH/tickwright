"""A mark outage reaches the log, so an alert can see a dead feed (#717).

The engine checks each traded symbol's mark age on a cadence. A mark older than
``mark_stale_after_seconds`` logs ``feed.mark_stale``. The next mark logs
``feed.mark_resumed`` with the length of the gap. Real code everywhere, on the
replay feed and its virtual clock (ADR-0022).
"""

from pathlib import Path

from mark_outages import replay_rows, run_replay
from structlog.typing import EventDict

from tickwright.engine.runner import EngineConfig
from tickwright.observability.testing import capture_events


def _outage_events(
    tmp_path: Path,
    rows: list[tuple[str, int]],
    *,
    traded: set[str],
    config: EngineConfig | None = None,
) -> list[EventDict]:
    path = replay_rows(tmp_path, rows)
    with capture_events() as logs:
        run_replay(path, traded=traded, last_offset=rows[-1][1], config=config)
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


def test_the_first_mark_after_a_gap_logs_how_long_the_gap_was(tmp_path: Path) -> None:
    # The row at 130 moves the clock on, so a check runs after the mark at 120.
    events = _outage_events(tmp_path, [("BTC", 0), ("BTC", 120), ("BTC", 130)], traded={"BTC"})

    assert [event["event"] for event in events] == ["feed.mark_stale", "feed.mark_resumed"]
    resumed = events[1]
    assert resumed["log_level"] == "info"
    assert resumed["symbol"] == "BTC"
    # From the last mark before the gap to the first mark after it.
    assert resumed["gap_seconds"] == 120


def test_one_outage_logs_one_stale_warning_however_many_checks_see_it(tmp_path: Path) -> None:
    # ETH keeps the clock moving, so three checks run while BTC is quiet.
    rows = [("BTC", 0), ("ETH", 70), ("ETH", 80), ("ETH", 90)]
    events = _outage_events(tmp_path, rows, traded={"BTC", "ETH"})

    btc = [event for event in events if event["symbol"] == "BTC"]
    assert [event["event"] for event in btc] == ["feed.mark_stale"]
    # The warning comes from the first check past the threshold.
    assert btc[0]["age_seconds"] == 70


def test_a_gap_of_exactly_the_threshold_logs_nothing(tmp_path: Path) -> None:
    # The check at 60 s sees a mark exactly 60 s old. Only an older one is stale.
    assert _outage_events(tmp_path, [("BTC", 0), ("BTC", 60)], traded={"BTC"}) == []


def test_the_stale_threshold_comes_from_the_engine_config(tmp_path: Path) -> None:
    # 40 s is quiet under the default 60 s, and stale under 30 s.
    events = _outage_events(
        tmp_path,
        [("BTC", 0), ("BTC", 40)],
        traded={"BTC"},
        config=EngineConfig(mark_stale_after_seconds=30.0),
    )

    assert [(event["event"], event["age_seconds"]) for event in events] == [("feed.mark_stale", 40)]


def test_a_traded_symbol_that_never_gets_a_mark_logs_a_stale_warning(tmp_path: Path) -> None:
    # ETH is traded but never ticks. Its wait counts from the first check,
    # which runs when the replay's first row moves the clock to T0.
    rows = [("BTC", 0), ("BTC", 30), ("BTC", 70)]
    events = _outage_events(tmp_path, rows, traded={"BTC", "ETH"})

    assert [(event["event"], event["symbol"]) for event in events] == [("feed.mark_stale", "ETH")]
    assert events[0]["last_mark_at"] is None
    assert events[0]["age_seconds"] == 70


def test_a_replay_that_starts_far_from_clock_zero_logs_nothing(tmp_path: Path) -> None:
    # The clock starts at 0 and the first row is in 2026. ETH's first mark
    # comes 30 s into the file, well inside the threshold.
    events = _outage_events(tmp_path, [("BTC", 0), ("ETH", 30)], traded={"BTC", "ETH"})

    assert events == []


def test_a_first_mark_after_a_no_mark_warning_ends_that_outage(tmp_path: Path) -> None:
    # ETH waits 80 s for its first mark, then goes quiet again after it.
    # BTC rows keep the clock moving and never break the threshold.
    rows = [("BTC", 0), ("BTC", 30), ("BTC", 70), ("ETH", 80), ("BTC", 90), ("BTC", 150)]
    events = _outage_events(tmp_path, rows, traded={"BTC", "ETH"})

    assert [(event["event"], event["symbol"]) for event in events] == [
        ("feed.mark_stale", "ETH"),
        ("feed.mark_resumed", "ETH"),
        ("feed.mark_stale", "ETH"),
    ]
    # From the first check, at T0, to ETH's first mark.
    assert events[1]["gap_seconds"] == 80
    # A closed outage lets the next one warn.
    assert events[2]["last_mark_at"] == "2026-12-03T08:56:45.000000Z"
