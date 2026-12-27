"""``WsSession``: one venue subscription held open for the life of a run, across
as many sockets as that takes.

The market-data feed (ADR-0021, ADR-0023) and the funding ingest (ADR-0037) both
run on it. Each passes a ``subscribe``, run on every connection, and a ``consume``
that returns when the connection dies. The session does the rest: connect, pace a
refused connect, resubscribe, and tell a stop from a hangup.

A consumer may also end a socket itself. The feed closes one that has sent no
market data for ``MARKET_DATA_SILENCE_SECONDS`` (#729). The session treats that
close like any other drop. The funding socket has no such limit, because it is
quiet between hourly payments (#672).

An outage logs these events:

- ``venue.socket_dropped`` at the drop.
- ``venue.reconnect_failed`` for each failed try, with how long the socket has
  been down. For the funding socket it is the only sign that it cannot come back
  (#726).
- ``venue.reconnected`` once, if at least one try failed first (#737).

**Only a dead socket is answered here.** That is a failed connect, or a
``ConnectionError`` from a reconnect's ``subscribe`` (#674). Anything else raised
by ``subscribe`` or ``consume`` escapes and faults the run through the runner's
``TaskGroup`` (ADR-0024). Catching it would hide a venue contract change behind
endless reconnects.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable

from tickwright.domain import Backoff, Clock
from tickwright.observability import NamedEvent, named_event

from .config import HyperliquidConfig
from .transport import NO_CLOSE_FRAME, Connect, WsConnection

PING_INTERVAL_SECONDS = 30
"""How often an open socket sends the venue a ping.

Hyperliquid closes a socket it has had nothing to send on for 60 s. Each ping
makes it answer with a ``pong``, so the socket never goes quiet. The funding
socket hears from the venue only on the hour, so it needs this (#672). Source:
https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/timeouts-and-heartbeats

Half the venue's limit leaves room for a late wake-up. A fixed value, not
config: the limit is the venue's, so no operator has a reason to move it.
"""

_PING = json.dumps({"method": "ping"})
_NS_PER_SECOND = 1_000_000_000

type Subscribe = Callable[[WsConnection], Awaitable[None]]
"""Sends this subscription's ``subscribe`` messages on a freshly-opened socket.
Run again on every reconnect."""

type Consume = Callable[[WsConnection], Awaitable[None]]
"""Reads the socket until it ends, and owns everything the frames mean.

Returning says the connection is over, however it ended. The session decides
whether a ``stop()`` was behind it."""


class WsSession:
    """A subscription that survives its sockets: connect, subscribe, consume,
    reconnect, until stopped.

    ``name`` says which subscription this is in the log, so an operator can
    tell which socket dropped."""

    def __init__(
        self,
        *,
        name: str,
        config: HyperliquidConfig,
        clock: Clock,
        connect: Connect,
        subscribe: Subscribe,
        consume: Consume,
    ) -> None:
        self._name = name
        self._config = config
        self._clock = clock
        self._connect = connect
        self._subscribe = subscribe
        self._consume = consume
        self._connection: WsConnection | None = None
        self._opened: WsConnection | None = None
        self._stopping = False

    async def start(self) -> None:
        """Open and subscribe the first socket now, and return.

        A *refused* first connect is an error, so its ``OSError`` propagates to the
        boot (#226, #300). A socket whose subscribe failed is closed before the
        raise, so a retry never leaves one open behind it.

        The socket is handed to ``run()``. If ``run()`` is never called, ``stop()``
        still closes it.
        """
        connection = await self._connect(self._config.ws_url)
        await self._subscribe_or_close(connection)
        self._opened = connection

    async def run(self) -> None:
        """Hold the subscription open until ``stop()``, reconnecting as needed.

        Returns only on a stop, never because the venue hung up (ADR-0024). If it
        did, the engine would stay ``RUNNING`` with nothing arriving.

        Raises ``RuntimeError`` if ``start()`` never handed a socket over, so no
        caller can skip the boot's connect check (#300). A session stopped before
        it started returns at once. The teardown after a faulted boot needs that.
        """
        if self._stopping:
            return
        if self._opened is None:
            raise RuntimeError("WsSession.run() before start(): the first socket is the boot's")
        backoff = Backoff(
            initial=self._config.reconnect_initial_backoff_seconds,
            maximum=self._config.reconnect_max_backoff_seconds,
        )
        # The socket ``start()`` opened is consumed as it stands. Taken rather
        # than read, so a later reconnect cannot pick up the dead boot socket.
        connection: WsConnection | None = self._opened
        self._opened = None
        while connection is not None:
            backoff.reset()
            await self._hold(connection)
            # The consumer is done. A stop() is final. Anything else was the
            # venue hanging up, so go get a new socket.
            if self._stopping:
                return
            self._log_drop(connection)
            connection = await self._reconnect(backoff)

    async def _reconnect(self, backoff: Backoff) -> WsConnection | None:
        """Get a new subscribed socket after a drop, however many tries it takes.

        Returns ``None`` only on a stop. One call is one outage. So the drop
        time and whether a try failed start fresh at every drop, with nothing
        to reset by hand (#726, #737).
        """
        dropped_ns = self._clock.timestamp_ns()
        had_a_failed_try = False
        while True:
            # Pace each try on the injected clock, doubling up to the cap
            # (virtual under ManualClock), so an outage can never turn into a
            # reconnect storm.
            await backoff.sleep_on(self._clock)
            if self._stopping:
                return None
            connection = await self._try_reconnect(dropped_ns)
            if connection is not None:
                if self._stopping:
                    # A stop during the connect closed only the dead socket it
                    # knew. Nothing else would close this one, and a shutdown
                    # is not the end of an outage, so it logs nothing.
                    await connection.close()
                    return None
                # A drop that heals on its first try already logged
                # ``venue.socket_dropped``, so only a longer outage logs its end.
                if had_a_failed_try:
                    self._log_reconnected(dropped_ns)
                return connection
            if self._stopping:
                return None
            had_a_failed_try = True

    async def _try_reconnect(self, dropped_ns: int) -> WsConnection | None:
        """Open and subscribe one new socket, or log why not.

        Returns ``None`` when the try failed. A try fails in two ways: the
        connect is refused, or the venue closes the new socket before the
        subscribe goes out (#674). Both log ``venue.reconnect_failed`` with the
        time since ``dropped_ns`` (#726). A try that fails after a stop is a
        shutdown, not an outage, so it logs nothing.
        """
        try:
            connection = await self._connect(self._config.ws_url)
        except OSError as exc:
            if self._stopping:
                return None
            self._log_reconnect_failed(exc, dropped_ns)
            return None
        try:
            await self._subscribe_or_close(connection)
        except ConnectionError as exc:
            if self._stopping:
                return None
            # A socket the venue closed is a drop too, so it keeps its own
            # record of who closed it and why (#686).
            self._log_drop(connection)
            self._log_reconnect_failed(exc, dropped_ns)
            return None
        return connection

    def _log_reconnect_failed(self, error: OSError, dropped_ns: int) -> None:
        named_event(
            NamedEvent.VENUE_RECONNECT_FAILED,
            subscription=self._name,
            error=repr(error),
            down_seconds=self._down_seconds(dropped_ns),
        )

    def _log_reconnected(self, dropped_ns: int) -> None:
        named_event(
            NamedEvent.VENUE_RECONNECTED,
            subscription=self._name,
            down_seconds=self._down_seconds(dropped_ns),
        )

    def _down_seconds(self, dropped_ns: int) -> int:
        # One measure for both events, so a failure and the recovery after
        # it always agree on how long the outage was.
        return (self._clock.timestamp_ns() - dropped_ns) // _NS_PER_SECOND

    def _log_drop(self, connection: WsConnection) -> None:
        """Name the drop, with who closed the socket and why (#686).

        A socket that cannot say how it ended logs as ``unknown``.
        """
        close = connection.close_info or NO_CLOSE_FRAME
        named_event(
            NamedEvent.VENUE_SOCKET_DROPPED,
            subscription=self._name,
            closed_by=close.closed_by,
            close_code=close.code,
            close_reason=close.reason,
        )

    async def _subscribe_or_close(self, connection: WsConnection) -> None:
        """Subscribe a socket that was just opened, or close it and raise.

        The socket is held for ``stop()`` before the subscribe is sent. A stop
        ends ``run()`` by closing the socket, and that is the one thing that
        unblocks a send or a read.

        A socket that never subscribed is closed here, whatever the error. At
        boot the retry would otherwise leave it open behind it (#300). On a
        reconnect a fault would otherwise leave it for the teardown.
        """
        self._connection = connection
        try:
            await self._subscribe(connection)
        except BaseException:
            self._connection = None
            await connection.close()
            raise

    async def _hold(self, connection: WsConnection) -> None:
        """Consume one connection and ping it, until the consumer is done.

        Whichever of the two fails first ends both, and the error leaves wrapped in
        an ``ExceptionGroup``. The runner unwraps it (#338). So a ping bug faults
        the run at once, instead of waiting for the venue to drop the socket.
        """
        async with asyncio.TaskGroup() as group:
            heartbeat = group.create_task(self._ping_until_cancelled(connection))
            try:
                await self._consume(connection)
            finally:
                heartbeat.cancel()

    async def _ping_until_cancelled(self, connection: WsConnection) -> None:
        """Ping the socket every ``PING_INTERVAL_SECONDS`` while it is consumed.

        Waits with ``sleep_until`` rather than ``sleep``. Under ``ManualClock``
        a ``sleep`` advances time itself, so this loop would spin and drag
        virtual time forward on its own.

        A ``ConnectionError`` means the socket died between two reads. The
        consumer's ended iteration answers that with a reconnect, so pinging just
        stops.
        """
        while True:
            wake_ns = self._clock.timestamp_ns() + PING_INTERVAL_SECONDS * _NS_PER_SECOND
            await self._clock.sleep_until(wake_ns)
            try:
                await connection.send(_PING)
            except ConnectionError:
                return

    async def stop(self) -> None:
        """End the run: refuse further reconnects and close the live socket.

        Safe on a session that never started and on one already stopped.

        This is a request. Returning does **not** mean ``run()`` has ended. The
        runner's cancel and wait behind it do that (#277).
        """
        self._stopping = True
        if self._connection is not None:
            await self._connection.close()
