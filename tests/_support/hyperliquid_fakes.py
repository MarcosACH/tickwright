"""Fakes for the Hyperliquid process boundaries (the only seams the venue
suite mocks): a recorded-frame WS connection with frame builders shaped like
the venue's ``trades``-channel payloads, and a canned-response HTTP POST for
the exchange/info endpoints.

The body builders below it (``resting_response``, ``filled_response``,
``order_status_response``, ``fill_entry``) are the one place a test describes
what the venue sends back. A suite that needs a venue body builds it here."""

import asyncio
import json
import os
import signal
from collections.abc import Sequence

from tickwright.adapters.clock import ManualClock
from tickwright.venues.hyperliquid.transport import NO_CLOSE_FRAME, WsClose

TEST_SIGNING_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
"""Anvil's account #0 — a publicly-known throwaway key, safe in a test file.

Named once because it is a constant rather than a fixture: no test varies it,
and its address is a fixed function of it, which several tests rely on as an
*independent* expected value — a second literal that drifted would quietly stop
being that. It lives beside the fakes because every caller already reaches here
for the POST seam it is used with, and the test tree is a flat namespace
(``pythonpath = ["tests/_support"]``), so ``from hyperliquid_fakes import
TEST_SIGNING_KEY`` works from any suite that needs a live-adapter double.
"""


class RecordingClock(ManualClock):
    """A ``ManualClock`` that also records what it was asked to sleep.

    Every backoff assertion in this package reads ``sleeps`` rather than a wall
    clock, so a retry-pacing test costs no real time. Shared because the pacing
    it measures is now one loop's (``WsSession``) driven from two suites — the
    session's own and the feed's."""

    def __init__(self, start_ns: int = 0) -> None:
        super().__init__(start_ns=start_ns)
        self.sleeps: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        await super().sleep(seconds)


class FakeExchangeApi:
    """A venue-state ``post`` seam: answers each request by *what it asks*, not
    by call order.

    Shaped like the adapter's transport callable — ``await post(url, payload)``
    — so the whole sign-and-send path runs for real up to the socket. Responses
    are keyed by the venue's own request discriminator: the action ``type`` for
    ``/exchange`` posts (``order``, ``cancelByCloid``) and the query ``type``
    for ``/info`` posts (``meta``, ``orderStatus``, ``userFills``,
    ``userFillsByTime``, ``clearinghouseState``). One response
    serves every request of that type — the venue's state does not change
    between reads — so a test describes venue state, not a call script. An
    exception value is raised instead of returned (the transport-failure case);
    a request of an unrouted type is a loud failure (the adapter asked
    something the test never set up). Every request is recorded in order in
    ``requests`` for wire assertions.

    A routed value may also be a **callable** taking the request payload, for
    the one thing a single response cannot express: an answer that varies by
    *which order* is asked about. The venue's state still does not change
    between reads — ``orderStatus`` is per-oid, so two orders in one reconcile
    pass are two different questions to the same endpoint, not one endpoint
    changing its mind.

    One case does change between reads. The venue can list a fill only after
    the read that follows a placement (#575). ``answers_in_turn`` builds that
    route. Use it only where the test is about a late answer."""

    def __init__(self, responses: dict[str, object]) -> None:
        self.requests: list[tuple[str, dict]] = []
        self._responses = dict(responses)

    async def __call__(self, url: str, payload: dict) -> object:
        self.requests.append((url, payload))
        asked = request_type(url, payload)
        if asked not in self._responses:
            raise AssertionError(
                f"FakeExchangeApi got an unrouted {asked!r} request to {url}; "
                f"routed types: {sorted(self._responses)}"
            )
        response = self._responses[asked]
        if callable(response):
            response = response(payload)
        if isinstance(response, BaseException):
            raise response
        return response


def request_type(url: str, payload: dict) -> str:
    """The venue's discriminator for a request: the action ``type`` for an
    ``/exchange`` post, the query ``type`` for an ``/info`` post.

    Public because routing a request and *asserting* on a recorded one are the
    same question, and one adapter's traffic now carries both kinds — the boot
    gate's ``/info`` read beside the order verbs' signed actions. A caller that
    re-derived the rule from the payload shape would be a second encoding of a
    venue fact, free to drift from the one the fake routes on."""
    if url.endswith("/exchange"):
        return str(payload["action"]["type"])
    return str(payload["type"])


def answers_in_turn(*answers: object) -> object:
    """A route that gives each answer once, in order, then repeats the last.

    The one ``FakeExchangeApi`` route whose answer changes between reads. The
    venue can list a fill only after the read that follows a placement (#575)."""
    remaining = list(answers)

    def answer(_payload: dict) -> object:
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    return answer


class VenueDarkOn:
    """A venue that answers everything but ``dark``, which it never answers.

    The first ``dark`` request sends this process SIGTERM, then waits forever.
    That is an operator stopping the engine during an outage (#614). Every
    other request goes to ``api``. ``after_stop`` keeps every request the
    engine sent after the signal.
    """

    def __init__(self, dark: str, api: FakeExchangeApi) -> None:
        self._dark = dark
        self._api = api
        self.stopped = False
        self.after_stop: list[str] = []

    async def __call__(self, url: str, payload: dict) -> object:
        asked = request_type(url, payload)
        if self.stopped:
            self.after_stop.append(asked)
        if asked == self._dark:
            if not self.stopped:
                self.stopped = True
                os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.Event().wait()
        # A real request leaves the event loop. This one-turn yield is that.
        await asyncio.sleep(0)
        return await self._api(url, payload)


def resting_response(oid: int) -> dict:
    """The venue's successful placement response for an order that rests."""
    return {
        "status": "ok",
        "response": {"type": "order", "data": {"statuses": [{"resting": {"oid": oid}}]}},
    }


def error_response(message: str) -> dict:
    """The venue's per-order placement refusal (still HTTP 200 / status ok)."""
    return {
        "status": "ok",
        "response": {"type": "order", "data": {"statuses": [{"error": message}]}},
    }


ORACLE_REJECT = error_response("Order price too far from oracle")
"""A per-order reject against the venue's oracle, in the wording of its docs."""


def filled_response(*, oid: int, total_sz: str, avg_px: str) -> dict:
    """The venue's placement response for an order that filled on arrival."""
    return {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {"statuses": [{"filled": {"totalSz": total_sz, "avgPx": avg_px, "oid": oid}}]},
        },
    }


def order_status_response(
    *,
    cloid: str,
    status: str = "open",
    oid: int = 77,
    coin: str = "BTC",
    placed_ms: int = 1_700_000_000_000,
    reduce_only: bool = False,
    tif: str | None = "Gtc",
) -> dict:
    """The venue's ``orderStatus`` answer for a known order.

    ``placed_ms`` is the venue's placement time. A test that asserts on the
    fills window, or on whether the record predates the saga, passes it so
    the assertion reads against the value it depends on.

    ``tif`` is ``Gtc``, ``Ioc`` or ``Alo``. The venue sends null for a trigger
    order.
    """
    return {
        "status": "order",
        "order": {
            "order": {
                "coin": coin,
                "side": "B",
                "limitPx": "42000.0",
                "sz": "0.5",
                "oid": oid,
                "timestamp": placed_ms,
                "origSz": "0.5",
                "cloid": cloid,
                "reduceOnly": reduce_only,
                "tif": tif,
            },
            "status": status,
            "statusTimestamp": placed_ms + 100,
        },
    }


def fill_entry(
    *,
    oid: int,
    tid: int,
    px: object,
    sz: object,
    time: int = 1_700_000_000_500,
    fee: object = "0.0",
    fee_token: str = "USDC",
    crossed: bool = True,
) -> dict:
    """One venue ``userFills`` entry (the fields the docs pin, ADR-0011).

    ``px``/``sz`` are ``object``: the venue reports both as decimal strings, so
    building a re-typed one is how a contract change gets tested.
    """
    return {
        "coin": "BTC",
        "px": px,
        "sz": sz,
        "side": "B",
        "time": time,
        "startPosition": "0.0",
        "dir": "Open Long",
        "closedPnl": "0.0",
        "hash": "0x" + "00" * 32,
        "oid": oid,
        "crossed": crossed,
        "fee": fee,
        "feeToken": fee_token,
        "tid": tid,
    }


VENUE_EXPIRED = WsClose(closed_by="venue", code=1000, reason="Expired")
"""What the testnet sends when it expires a socket after about 11 minutes (#686)."""


class FakeWsConnection:
    """A recorded-frame WS connection: replays frames, records sends, then idles
    (a live socket delivers nothing between trades) until closed. ``drained``
    fires once every frame has been read *and processed* — it is set when the
    reader comes back for the frame after the last one.

    ``hang_up()`` is the venue closing the socket. ``drop_when_drained`` hangs
    up with ``close_info`` once the frames run out. A hung-up socket follows the
    real one's rules: a send raises ``ConnectionError``, and ``close_info``
    reads ``None`` until a send or a read finds the socket dead (#686)."""

    def __init__(
        self,
        frames: list[str],
        *,
        drop_when_drained: bool = False,
        close_info: WsClose = NO_CLOSE_FRAME,
    ) -> None:
        self.sent: list[str] = []
        self.drained = asyncio.Event()
        self._frames = list(frames)
        self._closed = asyncio.Event()
        # Set by a close() or a hang_up(). Either one ends the reader's idle wait.
        self._ended = asyncio.Event()
        self._drop_when_drained = drop_when_drained
        self._drop_close_info = close_info
        self._hung_up: WsClose | None = None
        self._close_info: WsClose | None = None
        self._closed_as: WsClose | None = None
        # Set by deliver(), close() or hang_up(): the idle reader has news.
        self._wake = asyncio.Event()

    @property
    def close_info(self) -> WsClose | None:
        return self._close_info

    @property
    def closed(self) -> bool:
        """Whether ``close()`` was reached — a release is only observable here.

        To a *reader*, a closed socket and a hung-up one both just end. A caller
        asserting that something was released has no reader to ask, so it reads
        this instead.
        """
        return self._closed.is_set()

    async def connect(self, url: str) -> "FakeWsConnection":
        """This socket as the ``connect`` an adapter takes: the venue answers
        every open with it. For a test about the frames, not the connects.
        A test counting or refusing connects uses ``FakeConnector``."""
        return self

    def hang_up(self, close: WsClose) -> None:
        """The venue closes the socket, as ``close`` says.

        Frames already sent can still be read. After them, iteration ends
        without a stop() being asked.
        """
        self._hung_up = close
        self._ended.set()
        self._wake.set()

    def deliver(self, frame: str) -> None:
        """The venue sends ``frame`` now, on a socket already open.

        For a test about *when* a frame arrives. ``drained`` clears, and fires
        again once this frame has been processed.
        """
        self._frames.append(frame)
        self.drained.clear()
        self._wake.set()

    async def send(self, message: str) -> None:
        if self._hung_up is not None:
            self._close_info = self._hung_up
            raise ConnectionError("hyperliquid websocket closed")
        self.sent.append(message)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Our own close. The reader then sees ``closed_by="client"`` with
        ``code`` and ``reason``, as the real client reports it. A venue that hung
        up first keeps its own close, as on the real socket."""
        if self._hung_up is None and not self._closed.is_set():
            self._closed_as = WsClose(closed_by="client", code=code, reason=reason)
        self._closed.set()
        self._ended.set()
        self._wake.set()

    def __aiter__(self) -> "FakeWsConnection":
        return self

    async def __anext__(self) -> str:
        while not self._frames:
            self.drained.set()
            if self._drop_when_drained:
                self.hang_up(self._drop_close_info)
            if self._ended.is_set():
                self._close_info = self._hung_up or self._closed_as
                raise StopAsyncIteration
            self._wake.clear()
            await self._wake.wait()
        # A real socket read yields to the event loop at least once per
        # frame; without this the reader would starve the publisher.
        await asyncio.sleep(0)
        return self._frames.pop(0)


class FakeConnector:
    """A ``Connect`` that answers each open from ``outcomes`` in order: a socket
    to hand back, or an exception to raise. ``asked`` records the URL of every
    open, so ``len(asked)`` is the connect count.

    ``repeat_last`` makes the final outcome answer every open after it, for a
    venue that refuses for as long as a budget lasts. Without it a queue that
    runs dry fails the test with a sentence: the reconnect loops catch
    ``OSError`` only, so an ``AssertionError`` is the one thing they cannot
    mistake for the venue.
    """

    def __init__(
        self, outcomes: Sequence[FakeWsConnection | Exception], *, repeat_last: bool = False
    ) -> None:
        self.asked: list[str] = []
        self._outcomes = list(outcomes)
        self._repeat_last = repeat_last

    async def __call__(self, url: str) -> FakeWsConnection:
        self.asked.append(url)
        if not self._outcomes:
            raise AssertionError(f"connect #{len(self.asked)} asked with no outcome queued")
        if self._repeat_last and len(self._outcomes) == 1:
            outcome = self._outcomes[0]
        else:
            outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def idle_ws(url: str) -> FakeWsConnection:
    """A ``connect`` that answers with a socket carrying no frames.

    For a test that boots the live exchange but is not about its funding
    socket: ``start()`` opens ``userFundings`` (#300), so without this the
    default ``connect`` would reach the real venue from inside the suite.
    """
    return FakeWsConnection([])


def trades_frame(*trades: dict) -> str:
    """One ``trades``-channel frame carrying ``trades`` (the venue batches)."""
    return json.dumps({"channel": "trades", "data": list(trades)})


def asset_ctx_frame(coin: str, mark: object, **ctx: object) -> str:
    """One ``activeAssetCtx`` frame, the venue's per-coin context channel.

    ``data`` is a **single object** here, not a list: the venue batches trades
    and does not batch contexts. The extra ``ctx`` members the venue sends
    beside ``markPx`` — ``oraclePx``, ``midPx``, ``funding`` — are carried by
    default and overridable, because the mark being read out of a *populated*
    context is part of what these frames test: ``oraclePx`` is funding's price
    and ``midPx`` is the book's, and neither is the mark.
    """
    return json.dumps(
        {
            "channel": "activeAssetCtx",
            "data": {
                "coin": coin,
                "ctx": {
                    "markPx": mark,
                    "oraclePx": "1",
                    "midPx": "2",
                    "funding": "0.0000125",
                    "openInterest": "1234.5",
                    "prevDayPx": "3",
                    **ctx,
                },
            },
        }
    )


def trade(
    coin: str,
    px: object,
    tid: int,
    *,
    side: str = "B",
    sz: object = "1",
    time: int = 1_700_000_000_000,
) -> dict:
    """One venue ``WsTrade`` payload row.

    ``px``/``sz`` are ``object`` rather than ``str`` deliberately: the venue
    reports both as decimal strings, and a test that a *re-typed* figure freezes
    the read has to be able to build the payload the venue would send if that
    contract changed.
    """
    return {"coin": coin, "side": side, "px": px, "sz": sz, "time": time, "tid": tid}


def user_fundings_frame(*fundings: dict, snapshot: bool = False) -> str:
    """One ``userFundings`` frame, the venue's per-account payment channel.

    ``data`` wraps a **list**: the first message is the historical snapshot
    (``isSnapshot: true``) and later ones carry the payments on the hour, both
    under the same ``fundings`` key. The engine reads them identically — a
    payment is a payment however it was delivered — so the flag is here only
    because the venue sends it.
    """
    return json.dumps(
        {
            "channel": "userFundings",
            "data": {"isSnapshot": snapshot, "user": "0xuser", "fundings": list(fundings)},
        }
    )
