"""``WsSession`` — the reconnect contract both live subscriptions stand on.

The loop these cases drive used to be written twice, once in `feed.py` and once
in `funding.py`, and only the feed's copy was ever driven by a test. What is
asserted here is the sequence itself — pace a refused connect, reset after a
good one, resubscribe every connection, tell a stop from a hangup — so that
neither adapter has to restate it and a third subscription inherits it.

The socket is the process boundary and `FakeWsConnection` is the only thing
mocked; time is virtual throughout, so a doubling backoff costs nothing to
assert.
"""

import asyncio
import json
from collections.abc import Callable, Iterable, Mapping

import pytest
import structlog.testing
from hyperliquid_fakes import VENUE_EXPIRED, FakeConnector, FakeWsConnection, RecordingClock

from tickwright.venues.hyperliquid.config import HyperliquidConfig
from tickwright.venues.hyperliquid.session import WsSession
from tickwright.venues.hyperliquid.transport import WsConnection

CONFIG = HyperliquidConfig(symbols=["BTC"])


class _Driver:
    """A session's two callbacks, recording what each connection was told.

    Stands in for an adapter: ``subscribe`` sends this subscription's one
    message, ``consume`` reads the socket to exhaustion. Both record, because
    what the contract is about is *which connection* got which call.
    """

    def __init__(self) -> None:
        self.subscribed: list[FakeWsConnection] = []
        self.consumed: list[str] = []

    async def subscribe(self, connection: WsConnection) -> None:
        assert isinstance(connection, FakeWsConnection)
        self.subscribed.append(connection)
        await connection.send("subscribe")

    async def consume(self, connection: WsConnection) -> None:
        async for frame in connection:
            self.consumed.append(frame)


def _drive(
    outcomes: list[FakeWsConnection | Exception], *, until_frames: int
) -> tuple[_Driver, RecordingClock, FakeConnector]:
    """Boot a session on the first of ``outcomes``, run it until ``until_frames``
    frames are read, then stop it and wait the loop out.

    ``start()`` opens the first socket, as both adapters do at boot, so the
    first outcome has to be a connection. Refusals belong to the reconnects."""
    driver = _Driver()
    clock = RecordingClock()
    connector = FakeConnector(outcomes)

    async def main() -> None:
        session = WsSession(
            config=CONFIG,
            name="test",
            clock=clock,
            connect=connector,
            subscribe=driver.subscribe,
            consume=driver.consume,
        )
        await session.start()
        running = asyncio.create_task(session.run())
        while len(driver.consumed) < until_frames:
            if running.done():
                # Raise the run's fault here, rather than hang for frames.
                running.result()
                raise AssertionError("run() returned before the frames arrived")
            await asyncio.sleep(0)
        await session.stop()
        await asyncio.wait_for(running, timeout=2)

    asyncio.run(main())
    return driver, clock, connector


def test_a_dropped_socket_reconnects_and_resubscribes_the_new_one() -> None:
    """The venue hangs up mid-run; the session opens another and subscribes it.

    Resubscribing is the half a reconnect is worthless without: a recovered
    socket that nobody subscribed delivers nothing, and the loop would sit
    healthy and silent on it forever.
    """
    first = FakeWsConnection(["frame-1"], drop_when_drained=True)
    second = FakeWsConnection(["frame-2"])

    driver, clock, connector = _drive([first, second], until_frames=2)

    assert driver.consumed == ["frame-1", "frame-2"]
    assert driver.subscribed == [first, second]
    assert first.sent == second.sent == ["subscribe"]
    assert connector.asked == [CONFIG.ws_url, CONFIG.ws_url]
    # One hangup, so one backoff sleep before the reconnect — virtual time only.
    assert clock.sleeps == [1.0]


def test_a_refused_reconnect_paces_the_retry_and_doubles_until_one_lands() -> None:
    """A venue that is down must not be hammered: the delay doubles from the
    configured initial toward the cap, slept on the injected clock (ADR-0021).

    The refusals are reconnects, after a socket the boot opened has dropped.
    A refused *first* connect is the boot's to fail, not this loop's to pace.
    """
    first = FakeWsConnection(["frame-1"], drop_when_drained=True)
    landed = FakeWsConnection(["frame-2"])

    driver, clock, connector = _drive(
        [first, ConnectionRefusedError("down"), ConnectionRefusedError("still down"), landed],
        until_frames=2,
    )

    assert driver.consumed == ["frame-1", "frame-2"]
    assert len(connector.asked) == 4
    # One hangup and two refusals, each paced on the same doubling delay.
    assert clock.sleeps == [1.0, 2.0, 4.0]


def test_a_good_connection_resets_the_pacing_so_a_later_outage_starts_over() -> None:
    """The reset is what keeps an hour-long run's third reconnect fast.

    Without it the delay only ever climbs, so a socket that drops once an hour
    would eventually wait the cap out before resubscribing — pacing a healthy
    venue as if it were a dead one.
    """
    first = FakeWsConnection(["frame-1"], drop_when_drained=True)
    second = FakeWsConnection(["frame-2"], drop_when_drained=True)
    third = FakeWsConnection(["frame-3"])

    driver, clock, _ = _drive(
        [first, ConnectionRefusedError("blip"), second, ConnectionRefusedError("blip"), third],
        until_frames=3,
    )

    assert driver.consumed == ["frame-1", "frame-2", "frame-3"]
    # Each connection resets the delay, so the second outage pays 1.0 again
    # rather than continuing to 4.0: hangup, refusal, hangup, refusal.
    assert clock.sleeps == [1.0, 2.0, 1.0, 2.0]


def test_a_stop_ends_the_run_without_reconnecting() -> None:
    """The one way `run()` returns. A stop closing the socket looks exactly like
    the venue hanging up from the consumer's side, so the flag — not the ended
    iteration — is what tells them apart."""
    connection = FakeWsConnection(["frame-1"])
    spare = FakeWsConnection(["frame-2"])

    driver, clock, connector = _drive([connection, spare], until_frames=1)

    assert driver.consumed == ["frame-1"]
    assert len(connector.asked) == 1  # the spare was never opened
    assert clock.sleeps == []  # and nothing was paced on the way out


def test_stopping_a_session_that_never_connected_is_safe() -> None:
    """`Exchange.stop()` and `MarketFeed.stop()` are both documented idempotent
    and safe on something that never started (ADR-0024), and the runner's
    teardown re-walks its steps after a fault — so this is reached for real."""

    async def main() -> None:
        session = WsSession(
            config=CONFIG,
            name="test",
            clock=RecordingClock(),
            connect=FakeConnector([]),
            subscribe=_Driver().subscribe,
            consume=_Driver().consume,
        )
        await session.stop()
        await session.stop()
        # Stopped before it ever ran, the loop must not open a socket at all.
        await asyncio.wait_for(session.run(), timeout=2)

    asyncio.run(main())


def test_a_session_that_started_but_never_ran_still_closes_its_socket() -> None:
    """``start()``'s own promise (#227): the socket it opens is subscribed and
    left idle for ``run()``, and a caller that never runs still gets it released.

    Reached for real on the fault path. ``start()`` is awaited inline at ADR-0024
    step 7, immediately *before* the supervised task is created, so a boot that
    faults in between — another step raising, a signal — walks the teardown with
    a subscribed socket nobody ever consumed. Nothing else in the run would close
    it, and a live deployment leaks a venue connection per faulted boot.

    The complement of ``test_stopping_a_session_that_never_connected_is_safe``
    above: that one asserts there is nothing to close, this one that there is and
    it is closed.
    """
    connection = FakeWsConnection([])
    driver = _Driver()
    connector = FakeConnector([connection])

    async def main() -> None:
        session = WsSession(
            config=CONFIG,
            name="test",
            clock=RecordingClock(),
            connect=connector,
            subscribe=driver.subscribe,
            consume=driver.consume,
        )
        await session.start()
        await session.stop()

    asyncio.run(main())

    assert len(connector.asked) == 1
    assert driver.subscribed == [connection]  # start() subscribes what it opens
    assert connection.sent == ["subscribe"]
    assert driver.consumed == [], "start() must not read the socket — that is run()'s half"
    assert connection.closed, "a socket opened by start() and never run must still be released"


def test_a_subscribe_that_fails_in_start_closes_the_socket_it_opened() -> None:
    """``start()`` is retried at boot on the shared deadline (#300), so a
    connect that landed and a subscribe that then failed is a socket the next
    attempt would otherwise leave open behind it. The failure still propagates,
    because the retry is the caller's to pace.
    """
    connection = FakeWsConnection([])
    connector = FakeConnector([connection])

    async def refuse(connection: WsConnection) -> None:
        raise ConnectionResetError("reset during subscribe")

    async def main() -> None:
        session = WsSession(
            config=CONFIG,
            name="test",
            clock=RecordingClock(),
            connect=connector,
            subscribe=refuse,
            consume=_Driver().consume,
        )
        with pytest.raises(ConnectionResetError):
            await session.start()

    asyncio.run(main())

    assert len(connector.asked) == 1
    assert connection.closed, "a socket whose subscribe failed must not outlive the attempt"


def test_a_run_without_a_start_refuses_rather_than_opening_its_own_socket() -> None:
    """The first socket is ``start()``'s, and ``run()`` does not open one for it.

    #300 was a caller that skipped ``start()``. Its first connect then happened
    inside ``run()``, where a refusal is paced and retried, so a venue that
    refused the socket left the engine ``RUNNING`` and ingesting nothing. A
    docstring said which caller may skip the boot. Now the session says it: a
    ``run()`` with no socket handed over refuses before it connects, so a third
    subscription cannot opt out by not writing the line.

    The reconnect path is untouched. Every turn after the first opens its own
    socket, which ``test_a_reconnect_never_reuses_the_socket_the_boot_handed_over``
    pins. And a session stopped before it ever started still returns at once,
    which the teardown after a faulted boot relies on.
    """
    connector = FakeConnector([FakeWsConnection([])])
    clock = RecordingClock()

    async def main() -> None:
        session = WsSession(
            config=CONFIG,
            name="test",
            clock=clock,
            connect=connector,
            subscribe=_Driver().subscribe,
            consume=_Driver().consume,
        )
        await asyncio.wait_for(session.run(), timeout=2)

    with pytest.raises(RuntimeError, match="before start"):
        asyncio.run(main())
    assert connector.asked == [], "run() must not open the boot socket itself"
    assert clock.sleeps == [], "and must not pace a retry either"


def test_a_reconnect_never_reuses_the_socket_the_boot_handed_over() -> None:
    """The handoff slot is *taken*, not read (#227).

    ``run()`` consumes the connection ``start()`` opened rather than opening a
    second — that much the feed's suite pins one level up. What only this seam
    can show is the clearing behind it: if the slot were merely read, the first
    hangup would hand the loop back the socket that had just died, and the
    session would re-consume a dead connection forever while looking healthy.

    Both halves are visible in one run because ``subscribe`` is what a reconnect
    is worthless without: the boot socket is subscribed by ``start()`` and never
    again, and the replacement is subscribed by ``run()``. A slot that was not
    cleared would show one connect, one subscribe, and the same connection
    consumed twice.

    ``consume`` returning is how this driver spells a hangup, so no frame needs
    to be recorded to reach the reconnect; stopping from inside the second one
    ends the loop at a known point rather than on a timeout.
    """
    first = FakeWsConnection([])
    second = FakeWsConnection([])
    clock = RecordingClock()
    connector = FakeConnector([first, second])
    subscribed: list[FakeWsConnection] = []
    consumed: list[FakeWsConnection] = []

    async def subscribe(connection: WsConnection) -> None:
        assert isinstance(connection, FakeWsConnection)
        subscribed.append(connection)

    async def consume(connection: WsConnection) -> None:
        assert isinstance(connection, FakeWsConnection)
        consumed.append(connection)
        if len(consumed) == 2:
            await session.stop()

    session = WsSession(
        config=CONFIG,
        name="test",
        clock=clock,
        connect=connector,
        subscribe=subscribe,
        consume=consume,
    )

    async def main() -> None:
        await session.start()
        await asyncio.wait_for(session.run(), timeout=2)

    asyncio.run(main())

    assert consumed == [first, second], "the dead boot socket must not be consumed twice"
    assert subscribed == [first, second], "start() subscribed the first, run() the replacement"
    assert len(connector.asked) == 2, "the reconnect must open its own socket"
    assert clock.sleeps == [1.0]  # one hangup, paced once — virtual time only


def test_a_consumer_that_raises_faults_the_run_rather_than_reconnecting() -> None:
    """The fault channel both adapters are supervised for (ADR-0024/0037).

    The funding ingest refuses a payment it cannot represent by raising, and
    that refusal has to reach the runner. A session that answered it with a
    reconnect would re-read the same contract change forever, on a venue that
    can only ever send it again.
    """
    connection = FakeWsConnection(["frame-1"])
    connector = FakeConnector([connection, FakeWsConnection(["frame-2"])])

    async def consume(connection: WsConnection) -> None:
        async for _ in connection:
            raise RuntimeError("a payment this engine cannot represent")

    async def subscribe(connection: WsConnection) -> None:
        return None

    async def main() -> None:
        session = WsSession(
            config=CONFIG,
            name="test",
            clock=RecordingClock(),
            connect=connector,
            subscribe=subscribe,
            consume=consume,
        )
        await session.start()
        await asyncio.wait_for(session.run(), timeout=2)

    # Wrapped, because the consumer shares a TaskGroup with the ping. The
    # runner unwraps it (#338). Only the consumer's error, not the ping's cancel.
    with pytest.RaisesGroup(pytest.RaisesExc(RuntimeError, match="cannot represent")):
        asyncio.run(main())
    assert len(connector.asked) == 1


class _SubscribeFails(FakeWsConnection):
    """A socket whose subscribe send raises ``error``: a bug, not a dead socket."""

    def __init__(self, error: Exception) -> None:
        super().__init__([])
        self._error = error

    async def send(self, message: str) -> None:
        raise self._error


def _hung_up_before_subscribe() -> FakeWsConnection:
    """A socket the venue closes before the subscribe goes out (#674)."""
    dead = FakeWsConnection([])
    dead.hang_up(VENUE_EXPIRED)
    return dead


def test_a_drop_during_the_reconnect_subscribe_logs_who_closed_the_socket() -> None:
    """The subscribe-time drop (#674) is a venue hangup too. Its log needs the
    same close details as any other drop (#686)."""
    first = FakeWsConnection(["frame-1"], drop_when_drained=True)
    dead = _hung_up_before_subscribe()
    third = FakeWsConnection(["frame-2"])

    with structlog.testing.capture_logs() as logs:
        _drive([first, dead, third], until_frames=2)

    drops = [log for log in logs if log["event"] == "venue.socket_dropped"]
    assert drops[1] == {
        "event": "venue.socket_dropped",
        "subscription": "test",
        "closed_by": "venue",
        "close_code": 1000,
        "close_reason": "Expired",
        "log_level": "warning",
    }


def test_a_socket_dropped_during_a_reconnect_subscribe_reconnects_rather_than_faulting() -> None:
    """The venue can close a socket before the reconnect subscribe is sent (#674).

    That is a venue hangup like any other. Faulting on it stopped the engine.
    """
    first = FakeWsConnection(["frame-1"], drop_when_drained=True)
    dead = _hung_up_before_subscribe()
    third = FakeWsConnection(["frame-2"])

    with structlog.testing.capture_logs() as logs:
        driver, clock, _ = _drive([first, dead, third], until_frames=2)

    assert driver.consumed == ["frame-1", "frame-2"]
    assert driver.subscribed == [first, dead, third]
    assert dead.closed, "the dead socket is released, not left open"
    # The hangup, then the failed subscribe. No reset between them, because no
    # socket was subscribed, so a venue that keeps doing this is paced.
    assert clock.sleeps == [1.0, 2.0]
    assert [log["event"] for log in logs].count("venue.socket_dropped") == 2


def test_a_reconnect_subscribe_that_fails_for_an_unexpected_reason_faults_the_run() -> None:
    """Only a dead socket is a hangup. Any other subscribe failure is a bug, and
    it must reach the runner (ADR-0024). Answered with a reconnect, it would
    fail the same way on every new socket, with the engine still RUNNING."""
    first = FakeWsConnection(["frame-1"], drop_when_drained=True)
    broken = _SubscribeFails(RuntimeError("a bug in the subscribe"))

    with pytest.raises(RuntimeError, match="a bug in the subscribe"):
        _drive([first, broken], until_frames=2)


def test_a_reconnect_subscribe_that_faults_closes_its_socket_first() -> None:
    """A socket that never subscribed is closed by the session, at boot and on a
    reconnect alike. The fault does not leave it for the teardown to find."""
    first = FakeWsConnection(["frame-1"], drop_when_drained=True)
    broken = _SubscribeFails(RuntimeError("a bug in the subscribe"))

    with pytest.raises(RuntimeError):
        _drive([first, broken], until_frames=2)

    assert broken.closed


def test_a_stop_during_a_reconnect_subscribe_ends_the_run_without_a_drop() -> None:
    """A stop closes the socket a reconnect subscribe is sending on (#674).

    The send then raises ``ConnectionError``, the same error as a venue hangup.
    It is a stop, so the run returns. It must not log a drop or wait a backoff.
    """
    first = FakeWsConnection(["frame-1"], drop_when_drained=True)
    second = FakeWsConnection([])
    clock = RecordingClock()
    connector = FakeConnector([first, second])

    async def subscribe(connection: WsConnection) -> None:
        if connection is second:
            await session.stop()
            # What the transport raises for a send on a socket stop() closed.
            raise ConnectionError("socket closed")

    async def consume(connection: WsConnection) -> None:
        async for _ in connection:
            pass

    session = WsSession(
        config=CONFIG,
        name="test",
        clock=clock,
        connect=connector,
        subscribe=subscribe,
        consume=consume,
    )

    async def main() -> None:
        await session.start()
        await asyncio.wait_for(session.run(), timeout=2)

    with structlog.testing.capture_logs() as logs:
        asyncio.run(main())

    assert second.closed
    # Only the first socket's hangup. The stop adds no drop, no failed
    # reconnect and no backoff.
    assert [log["event"] for log in logs].count("venue.socket_dropped") == 1
    assert _reconnect_failures(logs) == []
    assert clock.sleeps == [1.0]


_NS = 1_000_000_000


async def _until(condition: Callable[[], bool]) -> None:
    """Yield to the loop until ``condition`` holds, failing rather than hanging."""
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never held")


async def _let_the_loop_run() -> None:
    """Give every ready task a chance to act, for asserting that one did not."""
    for _ in range(50):
        await asyncio.sleep(0)


def _pings(connection: FakeWsConnection) -> list[object]:
    return [json.loads(sent) for sent in connection.sent if sent != "subscribe"]


def test_a_quiet_socket_is_pinged_every_30_seconds_so_the_venue_keeps_it_open() -> None:
    """Hyperliquid closes a socket it has had nothing to send on for 60 s (#672).

    The funding socket hears from the venue only on the hour. Without a ping it
    was dropped and resubscribed about once a minute. Every resubscribe replayed
    the whole payment history onto the bus.
    """
    connection = FakeWsConnection([])
    clock = RecordingClock()

    async def main() -> None:
        driver = _Driver()
        session = WsSession(
            config=CONFIG,
            name="test",
            clock=clock,
            connect=FakeConnector([connection]),
            subscribe=driver.subscribe,
            consume=driver.consume,
        )
        await session.start()
        running = asyncio.create_task(session.run())
        await connection.drained.wait()

        clock.advance_to(29 * _NS)
        await _let_the_loop_run()
        assert _pings(connection) == []

        clock.advance_to(30 * _NS)
        await _until(lambda: len(_pings(connection)) == 1)
        clock.advance_to(60 * _NS)
        await _until(lambda: len(_pings(connection)) == 2)

        await session.stop()
        await asyncio.wait_for(running, timeout=2)

    asyncio.run(main())
    assert _pings(connection) == [{"method": "ping"}, {"method": "ping"}]


class _PingFails(FakeWsConnection):
    """An idle socket that takes the subscribe and then refuses every ping with
    ``error``: a bug, not a dead socket."""

    def __init__(self, error: Exception) -> None:
        super().__init__([])
        self._error = error

    async def send(self, message: str) -> None:
        if message == "subscribe":
            await super().send(message)
            return
        raise self._error


class _DiesAtFirstPing(FakeWsConnection):
    """An idle socket the venue closes just before the first ping.

    The ping is the first to find the socket dead. The read finds out after it.
    """

    async def send(self, message: str) -> None:
        if message != "subscribe":
            self.hang_up(VENUE_EXPIRED)
        await super().send(message)


def _run_until_the_ping_fails(connection: _DiesAtFirstPing, spare: FakeWsConnection) -> None:
    """Send the first ping into a dead socket, then wait for the reconnect."""
    clock = RecordingClock()

    async def main() -> None:
        driver = _Driver()
        session = WsSession(
            config=CONFIG,
            name="test",
            clock=clock,
            connect=FakeConnector([connection, spare]),
            subscribe=driver.subscribe,
            consume=driver.consume,
        )
        await session.start()
        running = asyncio.create_task(session.run())
        await connection.drained.wait()
        clock.advance_to(30 * _NS)
        try:
            await spare.drained.wait()
        finally:
            await session.stop()
            await asyncio.wait_for(running, timeout=2)

    asyncio.run(asyncio.wait_for(main(), timeout=2))


def test_a_ping_that_fails_for_an_unexpected_reason_faults_the_run_at_once() -> None:
    """A ping failure that is not a dead socket is a bug, and it must reach the
    runner the way a consumer's error does (ADR-0024). Swallowed, it would
    leave the socket unpinged with nothing in the log to say why.

    Nobody closes the socket here. The fault must not wait for the venue to
    drop the socket the failed ping left unpinged."""
    connection = _PingFails(RuntimeError("a bug in the ping"))
    connector = FakeConnector([connection])
    clock = RecordingClock()

    async def main() -> None:
        driver = _Driver()
        session = WsSession(
            config=CONFIG,
            name="test",
            clock=clock,
            connect=connector,
            subscribe=driver.subscribe,
            consume=driver.consume,
        )
        await session.start()
        running = asyncio.create_task(session.run())
        await connection.drained.wait()
        clock.advance_to(30 * _NS)
        await asyncio.wait_for(running, timeout=2)

    with pytest.RaisesGroup(pytest.RaisesExc(RuntimeError, match="a bug in the ping")):
        asyncio.run(main())
    assert len(connector.asked) == 1, "a fault, not a reconnect"


def test_a_ping_into_a_dead_socket_reconnects_rather_than_faulting() -> None:
    """A socket can die between two reads, so a ping can be the first thing to
    find out. That is the venue hanging up, which the session already answers
    with a reconnect. Faulting the engine for it would turn every dropped socket
    into a stopped engine."""
    connection = _DiesAtFirstPing([])
    spare = FakeWsConnection(["frame-after-reconnect"])

    _run_until_the_ping_fails(connection, spare)

    assert spare.sent == ["subscribe"]


def test_a_ping_into_a_dead_socket_logs_the_venue_close() -> None:
    """The ping can be the first to find the socket dead. The drop log still
    says who closed it and why, the same as for a drop the read finds (#686)."""
    connection = _DiesAtFirstPing([])
    spare = FakeWsConnection(["frame-after-reconnect"])

    with structlog.testing.capture_logs() as logs:
        _run_until_the_ping_fails(connection, spare)

    drops = [log for log in logs if log["event"] == "venue.socket_dropped"]
    assert [(d["closed_by"], d["close_code"], d["close_reason"]) for d in drops] == [
        ("venue", 1000, "Expired")
    ]


def test_a_venue_hangup_logs_a_warning_that_names_the_subscription() -> None:
    """An operator has to be able to see a socket dropping (#672). The funding
    socket was dropped about once a minute and the log said nothing.

    A stop ends the last connection too, and logs nothing: only one record.

    The record also says who closed the socket and why (#686). Testnet expires
    a socket after about 11 minutes, and only the close reason can prove it."""
    dropped = FakeWsConnection(
        ["frame-1"],
        drop_when_drained=True,
        close_info=VENUE_EXPIRED,
    )

    with structlog.testing.capture_logs() as logs:
        _drive([dropped, FakeWsConnection(["frame-2"])], until_frames=2)

    assert [log for log in logs if log["event"] == "venue.socket_dropped"] == [
        {
            "event": "venue.socket_dropped",
            "subscription": "test",
            "closed_by": "venue",
            "close_code": 1000,
            "close_reason": "Expired",
            "log_level": "warning",
        }
    ]


def _reconnect_failures(logs: Iterable[Mapping[str, object]]) -> list[Mapping[str, object]]:
    return [log for log in logs if log["event"] == "venue.reconnect_failed"]


def test_a_refused_reconnect_logs_a_warning_that_names_the_subscription_and_error() -> None:
    """The funding socket hears from the venue only on the hour. So a quiet
    socket is normal, and only the log can show that it cannot come back (#726)."""
    first = FakeWsConnection(["frame-1"], drop_when_drained=True)

    with structlog.testing.capture_logs() as logs:
        _drive(
            [first, ConnectionRefusedError("down"), FakeWsConnection(["frame-2"])],
            until_frames=2,
        )

    [failure] = _reconnect_failures(logs)
    assert failure["subscription"] == "test"
    assert failure["error"] == "ConnectionRefusedError('down')"
    assert failure["log_level"] == "warning"


def test_each_refused_reconnect_says_how_long_the_socket_has_been_down() -> None:
    """An operator has to see how long an outage has lasted, not only that it
    is happening (#726).

    The socket drops at 0 s. The backoff then sleeps 1 s, 2 s and 4 s. So the
    two refusals land at 1 s and 3 s after the drop, and the third try lands."""
    first = FakeWsConnection(["frame-1"], drop_when_drained=True)

    with structlog.testing.capture_logs() as logs:
        _drive(
            [
                first,
                ConnectionRefusedError("down"),
                ConnectionRefusedError("still down"),
                FakeWsConnection(["frame-2"]),
            ],
            until_frames=2,
        )

    assert [f["down_seconds"] for f in _reconnect_failures(logs)] == [1, 3]


def test_a_later_outage_counts_its_down_time_from_its_own_drop() -> None:
    """Counting from an older drop would make a fresh outage look long, and
    an operator would chase the wrong one (#726).

    The first socket drops at 0 s. A refusal comes at 1 s, and the second
    socket lands at 3 s and drops at once. The next refusal comes 1 s after
    that second drop, so it says 1 s, not 4 s."""
    with structlog.testing.capture_logs() as logs:
        _drive(
            [
                FakeWsConnection(["frame-1"], drop_when_drained=True),
                ConnectionRefusedError("down"),
                FakeWsConnection(["frame-2"], drop_when_drained=True),
                ConnectionRefusedError("down again"),
                FakeWsConnection(["frame-3"]),
            ],
            until_frames=3,
        )

    assert [f["down_seconds"] for f in _reconnect_failures(logs)] == [1, 1]


def test_a_drop_during_the_reconnect_subscribe_says_how_long_the_socket_has_been_down() -> None:
    """The venue can accept each new socket and close it before the subscribe
    goes out (#674). That reconnect failed too, so the operator needs the same
    down time as for a refused connect (#726).

    The socket drops at 0 s. The backoff then sleeps 1 s, 2 s and 4 s. So the
    two closed sockets land at 1 s and 3 s after the drop, and the third lands.
    The count does not restart at a closed socket, because none was subscribed."""
    with structlog.testing.capture_logs() as logs:
        _drive(
            [
                FakeWsConnection(["frame-1"], drop_when_drained=True),
                _hung_up_before_subscribe(),
                _hung_up_before_subscribe(),
                FakeWsConnection(["frame-2"]),
            ],
            until_frames=2,
        )

    failures = _reconnect_failures(logs)
    assert [f["down_seconds"] for f in failures] == [1, 3]
    assert failures[0]["error"] == "ConnectionError('hyperliquid websocket closed')"
    assert failures[0]["log_level"] == "warning"


def _reconnects(logs: Iterable[Mapping[str, object]]) -> list[Mapping[str, object]]:
    return [log for log in logs if log["event"] == "venue.reconnected"]


def test_a_good_reconnect_after_a_refusal_says_how_long_the_socket_was_down() -> None:
    """The last ``venue.reconnect_failed`` gives only a lower bound on an
    outage. The operator needs the end too, to know how long it lasted (#737).

    The socket drops at 0 s. A refusal comes at 1 s. The backoff sleeps 2 s,
    so the new socket is subscribed at 3 s."""
    with structlog.testing.capture_logs() as logs:
        _drive(
            [
                FakeWsConnection(["frame-1"], drop_when_drained=True),
                ConnectionRefusedError("down"),
                FakeWsConnection(["frame-2"]),
            ],
            until_frames=2,
        )

    assert _reconnects(logs) == [
        {
            "event": "venue.reconnected",
            "subscription": "test",
            "down_seconds": 3,
            "log_level": "info",
        }
    ]


def test_a_reconnect_that_lands_on_its_first_try_logs_no_reconnected() -> None:
    """Testnet expires every socket after about 11 minutes (#686). That drop
    already logs ``venue.socket_dropped``, so a second record for it is noise
    (#737)."""
    with structlog.testing.capture_logs() as logs:
        _drive(
            [
                FakeWsConnection(["frame-1"], drop_when_drained=True),
                FakeWsConnection(["frame-2"]),
            ],
            until_frames=2,
        )

    assert _reconnects(logs) == []


def test_a_socket_closed_before_the_subscribe_counts_as_a_failed_try() -> None:
    """The venue can accept a new socket and close it before the subscribe
    goes out (#674). Nothing was subscribed, so the outage went on. The next
    good reconnect has to say how long it lasted (#737).

    The socket drops at 0 s. The closed socket lands at 1 s. The backoff
    sleeps 2 s, so the new socket is subscribed at 3 s."""
    with structlog.testing.capture_logs() as logs:
        _drive(
            [
                FakeWsConnection(["frame-1"], drop_when_drained=True),
                _hung_up_before_subscribe(),
                FakeWsConnection(["frame-2"]),
            ],
            until_frames=2,
        )

    assert [r["down_seconds"] for r in _reconnects(logs)] == [3]


def test_each_outage_logs_its_own_reconnected_from_its_own_drop() -> None:
    """A failed try belongs to one outage. If it carried over, a later drop
    that heals at once would log as an outage, and down times would mix
    (#737).

    Outage 1: drop at 0 s, refusal at 1 s, subscribed at 3 s. Then a drop at
    3 s that heals on its first try at 4 s, so no record. Outage 3: drop at
    4 s, refusal at 5 s, subscribed at 7 s. Each logged outage lasted 3 s."""
    with structlog.testing.capture_logs() as logs:
        _drive(
            [
                FakeWsConnection(["frame-1"], drop_when_drained=True),
                ConnectionRefusedError("down"),
                FakeWsConnection(["frame-2"], drop_when_drained=True),
                FakeWsConnection(["frame-3"], drop_when_drained=True),
                ConnectionRefusedError("down again"),
                FakeWsConnection(["frame-4"]),
            ],
            until_frames=4,
        )

    assert [r["down_seconds"] for r in _reconnects(logs)] == [3, 3]


def test_a_stop_during_a_refused_reconnect_ends_the_run_without_a_backoff_or_warning() -> None:
    """A stop is final, so the run returns at once. It does not wait a backoff
    first, as it does not after a stop during the subscribe (#674).

    A shutdown is not an outage. A warning here would send an operator after a
    socket that was meant to close (#726)."""
    first = FakeWsConnection(["frame-1"], drop_when_drained=True)
    clock = RecordingClock()
    boot_done = False

    async def connect(url: str) -> WsConnection:
        nonlocal boot_done
        if not boot_done:
            boot_done = True
            return first
        await session.stop()
        raise ConnectionRefusedError("down")

    async def subscribe(connection: WsConnection) -> None:
        pass

    async def consume(connection: WsConnection) -> None:
        async for _ in connection:
            pass

    session = WsSession(
        config=CONFIG,
        name="test",
        clock=clock,
        connect=connect,
        subscribe=subscribe,
        consume=consume,
    )

    async def main() -> None:
        await session.start()
        await asyncio.wait_for(session.run(), timeout=2)

    with structlog.testing.capture_logs() as logs:
        asyncio.run(main())

    # Only the backoff after the first socket's hangup.
    assert clock.sleeps == [1.0]
    assert _reconnect_failures(logs) == []


def test_a_stop_during_the_backoff_after_a_drop_opens_no_new_socket() -> None:
    """A stop can land while the session waits to reconnect. ``stop()`` closes
    only the socket it knows, which is the dead one. A socket opened after the
    stop would have no one to close it, and the run would never return."""
    first = FakeWsConnection(["frame-1"], drop_when_drained=True)
    connector = FakeConnector([first])

    class StopOnSleep(RecordingClock):
        async def sleep(self, seconds: float) -> None:
            await session.stop()
            await super().sleep(seconds)

    async def subscribe(connection: WsConnection) -> None:
        pass

    async def consume(connection: WsConnection) -> None:
        async for _ in connection:
            pass

    session = WsSession(
        config=CONFIG,
        name="test",
        clock=StopOnSleep(),
        connect=connector,
        subscribe=subscribe,
        consume=consume,
    )

    async def main() -> None:
        await session.start()
        await asyncio.wait_for(session.run(), timeout=2)

    asyncio.run(main())

    assert len(connector.asked) == 1  # only the boot's socket


def test_a_reconnect_that_lands_after_a_stop_is_closed_and_logs_no_reconnected() -> None:
    """A stop can land while a connect is still open. ``stop()`` closes only
    the dead socket it knows. The new socket must be closed here, or nothing
    closes it. A shutdown is not the end of an outage, so it logs nothing
    (#737)."""
    first = FakeWsConnection(["frame-1"], drop_when_drained=True)
    late = FakeWsConnection([])
    outcomes: list[FakeWsConnection | Exception] = [first, ConnectionRefusedError("down")]

    async def connect(url: str) -> WsConnection:
        if outcomes:
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        await session.stop()
        return late

    async def subscribe(connection: WsConnection) -> None:
        pass

    async def consume(connection: WsConnection) -> None:
        async for _ in connection:
            pass

    session = WsSession(
        config=CONFIG,
        name="test",
        clock=RecordingClock(),
        connect=connect,
        subscribe=subscribe,
        consume=consume,
    )

    async def main() -> None:
        await session.start()
        await asyncio.wait_for(session.run(), timeout=2)

    with structlog.testing.capture_logs() as logs:
        asyncio.run(main())

    assert late.closed
    assert _reconnects(logs) == []
