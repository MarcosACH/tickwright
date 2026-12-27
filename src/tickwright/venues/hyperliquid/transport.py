"""The venue transport seam: how bytes reach Hyperliquid.

It has two parts: JSON over HTTP POST, and a websocket held open. A failure
surfaces as ``OSError`` (``TimeoutError`` included), which every caller keys on.
The one exception is a JSON body that does not decode. A body arrived, so it is
``UnreadableBody``, a ``ValueError`` (ADR-0048 §1).
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from websockets.asyncio.client import ClientConnection
    from websockets.exceptions import ConnectionClosed

type PostJson = Callable[[str, dict[str, Any]], Awaitable[object]]
"""POSTs ``payload`` as JSON to ``url`` and returns the decoded response,
raising ``OSError`` (``TimeoutError`` included) on transport failure,
``IpRateLimited`` on an HTTP 429, and ``UnreadableBody`` on a JSON body that
does not decode. A body that is not ``application/json`` is a transport
failure, because the venue did not send it (#720).
Defaults to the real client; tests inject fakes."""


HTTP_TIMEOUT_SECONDS = 30.0
"""A bounded total per request, so a hung venue read becomes an ``OSError``
instead of stalling its caller.

A module constant for the reasons ``WS_OPEN_TIMEOUT_SECONDS`` gives below. Named
so a test can patch it down."""


class IpRateLimited(ConnectionError):
    """The venue answered HTTP 429: this IP is over its rate limit (ADR-0056).

    A ``ConnectionError``, so a caller that only keys on ``OSError`` still
    treats it as a failed send. A caller that cares can tell it apart.
    """


class UnreadableBody(ValueError):
    """The venue answered with a JSON body that does not decode.

    A body arrived, so this is not a failed send and never an ``OSError``
    (ADR-0048 §1). ``body`` is the text that arrived, so the read can quote it.
    """

    def __init__(self, url: str, body: str) -> None:
        super().__init__(f"hyperliquid response from {url} is not JSON")
        self.body = body


async def post_json(url: str, payload: dict[str, Any]) -> object:
    """The real transport. Imported lazily so the package stays light until a
    live component is actually built."""
    import aiohttp

    try:
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload) as response:
                if response.status == 429:
                    raise IpRateLimited(f"hyperliquid request to {url} hit the IP rate limit")
                response.raise_for_status()
                if response.content_type != "application/json":
                    # The venue sends no other type, so this body is not its answer.
                    # A proxy page is the usual case. The venue was not reached, so
                    # this is a failed send, not an unreadable body (ADR-0048 §1).
                    raise ConnectionError(
                        f"hyperliquid request to {url} failed: the answer is "
                        f"{response.content_type}, not application/json"
                    )
                try:
                    # The type is checked above, so aiohttp's own check is off.
                    return await response.json(content_type=None)
                except ValueError as exc:
                    # Only the decode is guarded. The body is already read, so
                    # text() sends nothing, and "replace" means it cannot raise.
                    raise UnreadableBody(url, await response.text(errors="replace")) from exc
    except aiohttp.ClientError as exc:
        # Client failures that are not an OSError, such as an HTTP error status or
        # a body cut short, become one here.
        raise ConnectionError(f"hyperliquid request to {url} failed: {exc}") from exc
    except TimeoutError as exc:
        # aiohttp raises a bare TimeoutError, and str() of it is "". The read logs
        # str(exc), so without a message the log cannot say it timed out (#715).
        # It stays a TimeoutError, so it is still the OSError the guards key on.
        raise TimeoutError(
            f"hyperliquid request to {url} timed out after {HTTP_TIMEOUT_SECONDS:g} s"
        ) from exc


@dataclass(frozen=True)
class WsClose:
    """How a websocket ended, so a drop log can say who closed it and why (#686).

    ``closed_by`` is the side that sent the first close frame. ``code`` and
    ``reason`` come from that frame. A socket cut with no close frame at all
    is ``"unknown"``, with no code and no reason.
    """

    closed_by: Literal["venue", "client", "unknown"]
    code: int | None
    reason: str | None


NO_CLOSE_FRAME = WsClose(closed_by="unknown", code=None, reason=None)
"""How a socket reads after a cut with no close frame from either side."""


class WsConnection(Protocol):
    """The slice of a websocket connection its callers use (the mockable boundary).

    The contract the reconnect loops stand on: iteration **ends** when the
    connection dies — however it dies — and never raises for it; ``close()``
    also ends iteration (that is how ``stop`` unblocks the reader).
    ``send()`` on a dead connection raises ``ConnectionError``.

    ``close_info`` says how the socket ended. It is ``None`` while the socket
    is open, and set once iteration has ended or a send has failed.

    ``close()`` sends ``code`` and ``reason`` in its close frame. After it,
    ``close_info`` reads them as ``closed_by="client"``, so the drop log can say
    why we closed (#729).
    """

    @property
    def close_info(self) -> WsClose | None: ...

    async def send(self, message: str) -> None: ...

    async def close(self, code: int = 1000, reason: str = "") -> None: ...

    def __aiter__(self) -> AsyncIterator[str]: ...


type Connect = Callable[[str], Awaitable[WsConnection]]
"""Opens a websocket to a URL, raising ``OSError`` on failure. Defaults to the
real client; tests inject fakes."""


WS_OPEN_TIMEOUT_SECONDS = 10.0
"""How long a handshake may take before it becomes an ``OSError``.

Pinned here so a dependency bump cannot move it. It matches the client's default.
It is a module constant, not config, because it bounds one call. The exchange's
``startup_timeout_seconds`` is a different thing: a *retry budget* spent across
the boot guards (ADR-0044 §6).

It matters most at boot, where the runner puts no bound on ``Exchange.start()`` or
``MarketFeed.start()``. Without it, a handshake that never completes in
``Exchange.start()`` would hold the boot until someone stops the engine. In the
feed, the engine would run with no data (#604).

The error is ``asyncio``'s ``TimeoutError``. It is an ``OSError`` only since Python
3.11 made it an alias of the builtin one. ``test_http_shim.py`` and
``test_ws_shim.py`` pin that against a real socket that never answers.
"""


WS_PING_INTERVAL_SECONDS = 20.0
"""How often the client sends a websocket-level ping frame.

This is the client's keepalive, not the session's JSON ping that keeps the venue
from closing an idle socket. Pinned for the reason ``WS_OPEN_TIMEOUT_SECONDS``
gives. It matches the client's default. A test patches it down to make a keepalive
timeout fire fast (#686)."""

WS_PING_TIMEOUT_SECONDS = 20.0
"""How long the client waits for a pong before it closes the socket itself.

Such a close is the client's, with code 1011. The drop log says so (#686).
It matches the client's default."""

WS_CLOSE_TIMEOUT_SECONDS = 2.0
"""How long the client waits for the peer to answer its close frame.

After a keepalive timeout the peer is usually gone, so the socket ends only
when this wait runs out. Pinned so a test can shorten it.

Lower than the client's 10 s default (#729). The feed closes a socket that has
sent no market data, and that peer is often dead too. The reader ends only
after this wait, so every second here delays the reconnect. A healthy venue
answers a close in one round trip, well under 1 s."""


async def open_websocket(url: str) -> WsConnection:
    """The real client, adapted to the seam: a failed connect is an ``OSError``
    (handshake refusals included), so the backoff loop owns every failure."""
    import websockets

    try:
        connection = await websockets.connect(
            url,
            open_timeout=WS_OPEN_TIMEOUT_SECONDS,
            ping_interval=WS_PING_INTERVAL_SECONDS,
            ping_timeout=WS_PING_TIMEOUT_SECONDS,
            close_timeout=WS_CLOSE_TIMEOUT_SECONDS,
        )
        return _RealWsConnection(connection)
    except websockets.exceptions.WebSocketException as exc:
        raise ConnectionError(f"hyperliquid websocket connect failed: {exc}") from exc


class _RealWsConnection:
    """Adapts ``websockets``' connection to the ``WsConnection`` contract:
    ``ConnectionClosed`` becomes the end of iteration, frames are always
    ``str``. Constructed only after ``websockets`` is imported."""

    def __init__(self, connection: "ClientConnection") -> None:
        from websockets.exceptions import ConnectionClosed

        self._connection = connection
        self._closed_exc = ConnectionClosed
        self._close_info: WsClose | None = None

    @property
    def close_info(self) -> WsClose | None:
        return self._close_info

    def _record_close(self, exc: "ConnectionClosed") -> None:
        # The side whose close frame came first closed the socket. The other
        # frame, if any, is only the echo of it.
        if exc.rcvd is not None and (exc.sent is None or exc.rcvd_then_sent):
            self._close_info = WsClose(
                closed_by="venue", code=exc.rcvd.code, reason=exc.rcvd.reason
            )
        elif exc.sent is not None:
            # Our own close, such as a keepalive timeout (1011).
            self._close_info = WsClose(
                closed_by="client", code=exc.sent.code, reason=exc.sent.reason
            )
        else:
            self._close_info = NO_CLOSE_FRAME

    async def send(self, message: str) -> None:
        try:
            await self._connection.send(message)
        except self._closed_exc as exc:
            self._record_close(exc)
            # One type for a dead socket, so the session's ping can tell it
            # apart from a bug (#672).
            raise ConnectionError(f"hyperliquid websocket closed: {exc}") from exc

    async def close(self, code: int = 1000, reason: str = "") -> None:
        await self._connection.close(code=code, reason=reason)

    def __aiter__(self) -> "_RealWsConnection":
        return self

    async def __anext__(self) -> str:
        try:
            message = await self._connection.recv()
        except self._closed_exc as exc:
            self._record_close(exc)
            raise StopAsyncIteration from None
        return message if isinstance(message, str) else message.decode()
