"""The real-client shim: ``websockets``' behavior normalized to the seam.

The reconnect loops of the feed and the funding ingest are specified against the
``WsConnection`` contract — iteration *ends* when the connection dies, and a
failed connect raises ``OSError``. The real ``websockets`` client instead raises
``ConnectionClosed`` from ``recv`` and ``WebSocketException`` from ``connect``;
this suite pins the translation.

The peer is a real ``websockets`` server on the loopback, one level below the
seam, so the real client runs for real. A stub of the client would pin what we
believe the library does. The peer pins what it does.
"""

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from http import HTTPStatus

import pytest
from local_peers import silent_peer
from websockets.asyncio.server import Request, Response, ServerConnection, serve

from tickwright.venues.hyperliquid import transport
from tickwright.venues.hyperliquid.transport import WsClose, WsConnection, open_websocket

type _Handler = Callable[[ServerConnection], Awaitable[None]]
type _Gate = Callable[[ServerConnection, Request], Response | None]


@asynccontextmanager
async def _peer(handler: _Handler, *, gate: _Gate | None = None) -> AsyncIterator[str]:
    """A websocket peer running ``handler`` per connection. Yields its URL."""
    async with serve(handler, "127.0.0.1", 0, process_request=gate) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"ws://127.0.0.1:{port}/ws"


async def _drain(connection: WsConnection) -> list[str]:
    return [frame async for frame in connection]


def test_bytes_frames_decode_to_str() -> None:
    async def send_bytes_then_hang_up(peer: ServerConnection) -> None:
        await peer.send(b'{"channel": "pong"}')

    async def scenario() -> list[str]:
        async with _peer(send_bytes_then_hang_up) as url:
            return await _drain(await open_websocket(url))

    # A normal close ends iteration too: the handler returning is the peer
    # closing with 1000, and the frame before it still arrives as ``str``.
    assert asyncio.run(scenario()) == ['{"channel": "pong"}']


def test_a_venue_close_reads_as_the_venue_with_its_code_and_reason() -> None:
    async def expire_the_socket(peer: ServerConnection) -> None:
        # What the testnet sends after about 11 minutes (#686).
        await peer.close(code=1000, reason="Expired")

    async def scenario() -> WsClose | None:
        async with _peer(expire_the_socket) as url:
            connection = await open_websocket(url)
            await _drain(connection)
            return connection.close_info

    assert asyncio.run(scenario()) == WsClose(closed_by="venue", code=1000, reason="Expired")


def test_a_send_on_a_socket_the_venue_closed_records_the_close() -> None:
    """A reconnect's subscribe can be the first to find a socket dead (#674).

    No read has run yet, so only the failed send can record the close. The drop
    log reads it from there (#686).
    """

    async def scenario() -> WsClose | None:
        expired = asyncio.Event()

        async def expire_the_socket(peer: ServerConnection) -> None:
            # This returns once the client has answered the close frame.
            await peer.close(code=1000, reason="Expired")
            expired.set()

        async with _peer(expire_the_socket) as url:
            connection = await open_websocket(url)
            await expired.wait()
            with pytest.raises(ConnectionError):
                await connection.send('{"method": "subscribe"}')
            return connection.close_info

    assert asyncio.run(scenario()) == WsClose(closed_by="venue", code=1000, reason="Expired")


def test_a_socket_cut_with_no_close_frame_reads_as_unknown_with_no_code() -> None:
    async def cut_the_socket(peer: ServerConnection) -> None:
        peer.transport.abort()

    async def scenario() -> WsClose | None:
        async with _peer(cut_the_socket) as url:
            connection = await open_websocket(url)
            await _drain(connection)
            return connection.close_info

    # Neither side sent a close frame, so nothing says who ended it (#686).
    assert asyncio.run(scenario()) == WsClose(closed_by="unknown", code=None, reason=None)


def test_a_keepalive_timeout_reads_as_the_client_closing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A peer that stops answering pings is closed by our client, not the venue.

    The constants are patched down so the timeout fires in well under a second.
    With the real values, this would wait 42 s. The close wait is
    patched too, because a peer that reads nothing never answers our close.
    """
    monkeypatch.setattr(transport, "WS_PING_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(transport, "WS_PING_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(transport, "WS_CLOSE_TIMEOUT_SECONDS", 0.1)

    async def scenario() -> WsClose | None:
        client_done = asyncio.Event()

        async def stop_answering(peer: ServerConnection) -> None:
            # A peer that reads nothing never sends a pong. It also never sees
            # the client leave, so it is cut once the client is done.
            peer.transport.pause_reading()
            await client_done.wait()
            peer.transport.abort()

        async with _peer(stop_answering) as url:
            connection = await open_websocket(url)
            await asyncio.wait_for(_drain(connection), timeout=5)
            client_done.set()
            return connection.close_info

    assert asyncio.run(scenario()) == WsClose(
        closed_by="client", code=1011, reason="keepalive ping timeout"
    )


def test_an_abnormal_close_ends_iteration_instead_of_raising() -> None:
    async def send_then_drop_the_socket(peer: ServerConnection) -> None:
        await peer.send("frame-1")
        # Wait for the client's ack so the frame is known delivered before the
        # transport is torn down under it with no close frame (1006).
        await peer.recv()
        peer.transport.abort()

    async def scenario() -> list[str]:
        async with _peer(send_then_drop_the_socket) as url:
            connection = await open_websocket(url)
            frames = []
            async for frame in connection:
                frames.append(frame)
                await connection.send("ack")
            return frames

    # The venue hung up mid-stream: the reconnect loop needs the iterator to
    # end, not a ConnectionClosedError tearing the engine down.
    assert asyncio.run(scenario()) == ["frame-1"]


def test_close_ends_a_reader_parked_on_the_socket() -> None:
    async def hold_open(peer: ServerConnection) -> None:
        await peer.wait_closed()

    async def scenario() -> list[str]:
        async with _peer(hold_open) as url:
            connection = await open_websocket(url)
            reader = asyncio.create_task(_drain(connection))
            await asyncio.sleep(0)  # let the reader park on recv()
            await connection.close()
            return await reader

    # How ``stop()`` unblocks a consumer: closing the socket the reader is
    # blocked on ends its iteration, which is the contract ``WsConnection``
    # states and both reconnect loops stand on.
    assert asyncio.run(scenario()) == []


def test_our_close_reads_as_the_client_with_its_code_and_reason() -> None:
    """The feed closes a silent socket with a reason, so the drop log can say why (#729)."""

    async def hold_open(peer: ServerConnection) -> None:
        await peer.wait_closed()

    async def scenario() -> WsClose | None:
        async with _peer(hold_open) as url:
            connection = await open_websocket(url)
            reader = asyncio.create_task(_drain(connection))
            await asyncio.sleep(0)  # let the reader park on recv()
            await connection.close(code=1000, reason="no market data for 10 s")
            await reader
            return connection.close_info

    assert asyncio.run(scenario()) == WsClose(
        closed_by="client", code=1000, reason="no market data for 10 s"
    )


def test_our_close_on_a_dead_peer_ends_the_reader_within_three_seconds() -> None:
    """A dead peer never answers our close, so the client waits out its close wait.

    The reader ends only after that wait, and the feed reconnects only after
    the reader ends. So the wait adds to every silence close (#729). The real
    constant runs here, unpatched, because its size is what this test pins.
    """

    async def scenario() -> WsClose | None:
        client_done = asyncio.Event()

        async def dead(peer: ServerConnection) -> None:
            # A peer that reads nothing never answers our close frame.
            peer.transport.pause_reading()
            await client_done.wait()
            peer.transport.abort()

        async with _peer(dead) as url:
            connection = await open_websocket(url)
            reader = asyncio.create_task(_drain(connection))
            await asyncio.sleep(0)  # let the reader park on recv()
            await connection.close(code=1000, reason="no market data for 10 s")
            await asyncio.wait_for(reader, timeout=3)
            client_done.set()
            return connection.close_info

    started = time.monotonic()
    close = asyncio.run(scenario())

    assert time.monotonic() - started < 3
    assert close == WsClose(closed_by="client", code=1000, reason="no market data for 10 s")


def test_a_send_on_a_socket_the_peer_dropped_is_a_connection_error() -> None:
    async def drop_the_socket(peer: ServerConnection) -> None:
        peer.transport.abort()

    async def scenario() -> None:
        async with _peer(drop_the_socket) as url:
            connection = await open_websocket(url)
            await _drain(connection)  # iteration ends once the drop is seen
            await connection.send('{"method": "ping"}')

    # The session's ping stops on a ConnectionError and leaves the reconnect to
    # the reader (#672). Any other error from a send faults the run, so a dead
    # socket has to surface as this one type.
    with pytest.raises(ConnectionError):
        asyncio.run(scenario())


def test_a_denied_handshake_is_an_os_error_for_the_backoff_loop() -> None:
    def deny(peer: ServerConnection, request: Request) -> Response:
        return peer.respond(HTTPStatus.FORBIDDEN, "denied")

    async def never_reached(peer: ServerConnection) -> None:
        raise AssertionError("a denied handshake must not reach the handler")

    async def scenario() -> None:
        async with _peer(never_reached, gate=deny) as url:
            await open_websocket(url)

    # ``websockets`` raises its own ``InvalidStatus`` here, which is not an
    # ``OSError``. The backoff loop only knows ``OSError``.
    with pytest.raises(OSError):
        asyncio.run(scenario())


def test_a_handshake_that_never_completes_is_an_os_error_within_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bound on the one call the engine cannot bound for itself.

    ``MarketFeed.start()`` is awaited inline at ADR-0024 step 7 and the runner
    neither retries nor bounds it. The Protocol tells a venue author to put a
    timeout on any blocking call made there; this is the shipped adapter
    obeying its own instruction.

    The real client runs against a real socket that never answers, so the
    ``TimeoutError`` is ``websockets``' own. It reaches the backoff loop only
    because Python 3.11 made ``TimeoutError`` an ``OSError``. That is the fact
    the reconnect loops stand on, pinned here instead of stated in a comment.

    Patching the constant down is also what proves the number is ours: with
    ``open_timeout=`` deleted, ``websockets`` falls back to its own 10s default,
    and this test runs past the wall-clock bound and fails.
    """
    monkeypatch.setattr(transport, "WS_OPEN_TIMEOUT_SECONDS", 0.1)

    async def scenario() -> None:
        async with silent_peer() as port:
            await open_websocket(f"ws://127.0.0.1:{port}/ws")

    started = time.monotonic()
    with pytest.raises(OSError):
        asyncio.run(scenario())
    assert time.monotonic() - started < 5
