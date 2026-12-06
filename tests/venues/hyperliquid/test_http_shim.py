"""The real HTTP client shim: ``aiohttp``'s failures normalized to the seam.

Every ``except OSError`` in the venue package keys on ``post_json`` turning a
client failure into the one vocabulary the connectivity guard understands
(ADR-0048). Every other test injects a fake through the ``post`` seam above it,
so this suite is the only place the translation itself runs. The venue is a
real local socket, one level below the seam, so ``aiohttp`` runs for real.
"""

import asyncio
import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from aiohttp.typedefs import Handler
from local_peers import silent_peer

from tickwright.venues.hyperliquid import transport
from tickwright.venues.hyperliquid.transport import post_json


async def _post_to(handler: Handler, payload: dict[str, object]) -> object:
    app = web.Application()
    app.router.add_post("/info", handler)
    async with TestServer(app) as server:
        return await post_json(str(server.make_url("/info")), payload)


def test_a_json_answer_is_posted_as_json_and_comes_back_decoded() -> None:
    async def echo_the_query(request: web.Request) -> web.Response:
        # The venue reads the body as JSON, so the shim has to send it that way.
        return web.json_response({"answered": await request.json()})

    assert asyncio.run(_post_to(echo_the_query, {"type": "meta"})) == {"answered": {"type": "meta"}}


def test_an_html_page_is_a_failed_send_carrying_the_url() -> None:
    async def html_error_page(request: web.Request) -> web.Response:
        return web.Response(
            status=200, text="<html>upstream proxy</html>", content_type="text/html"
        )

    # A page that is not application/json is not the venue's answer. Something in between,
    # such as a proxy, sent it, so the venue was not reached. That is a failed send,
    # not an unreadable body (#720). An unreadable body would arm the grace span and
    # could fault the engine during a proxy outage (ADR-0049 §4).
    with pytest.raises(ConnectionError, match="/info") as raised:
        asyncio.run(_post_to(html_error_page, {"type": "meta"}))
    assert not isinstance(raised.value, transport.UnreadableBody)


def test_a_body_under_any_type_but_application_json_is_a_failed_send_naming_the_type() -> None:
    async def problem_json(request: web.Request) -> web.Response:
        return web.Response(
            status=200, text='{"answered": true}', content_type="application/problem+json"
        )

    # The venue sends application/json and nothing else (checked live on mainnet and
    # testnet). So the type decides whose body it is, even when the body would decode.
    # The message names the type, so the log says what arrived instead.
    with pytest.raises(ConnectionError, match="application/problem\\+json") as raised:
        asyncio.run(_post_to(problem_json, {"type": "meta"}))
    assert not isinstance(raised.value, transport.UnreadableBody)


def test_a_json_body_that_does_not_decode_is_an_unreadable_body_carrying_the_text() -> None:
    async def broken_json(request: web.Request) -> web.Response:
        return web.Response(status=200, text="{not json", content_type="application/json")

    # A body arrived, so this is not a dead send (ADR-0048 §1). It must still be
    # a type the read catches. A bare JSONDecodeError escaped it and faulted the run.
    with pytest.raises(transport.UnreadableBody, match="/info") as raised:
        asyncio.run(_post_to(broken_json, {"type": "meta"}))
    assert raised.value.body == "{not json"
    assert isinstance(raised.value, ValueError)
    assert not isinstance(raised.value, OSError)


def test_an_http_error_status_is_a_connection_error_carrying_the_url() -> None:
    async def internal_error(request: web.Request) -> web.Response:
        return web.Response(status=500, text="venue down")

    # An HTTP 500 is a failed read, not an engine fault: it has to arrive as the
    # OSError the guards freeze on, not as aiohttp's own ClientResponseError.
    with pytest.raises(ConnectionError, match="/info"):
        asyncio.run(_post_to(internal_error, {"type": "meta"}))


def test_a_429_is_the_ip_rate_limit_and_still_a_connection_error() -> None:
    async def too_many_requests(request: web.Request) -> web.Response:
        return web.Response(status=429, text="rate limited")

    # A 429 is the venue's IP limit (ADR-0056). It stays a ConnectionError, so
    # every guard that keys on OSError still catches it.
    with pytest.raises(transport.IpRateLimited, match="/info") as raised:
        asyncio.run(_post_to(too_many_requests, {"type": "meta"}))
    assert isinstance(raised.value, ConnectionError)


def test_an_http_error_status_other_than_429_is_not_the_ip_rate_limit() -> None:
    async def internal_error(request: web.Request) -> web.Response:
        return web.Response(status=500, text="venue down")

    with pytest.raises(ConnectionError) as raised:
        asyncio.run(_post_to(internal_error, {"type": "meta"}))
    assert not isinstance(raised.value, transport.IpRateLimited)


async def _post_to_a_silent_peer(payload: dict[str, object]) -> object:
    async with silent_peer() as port:
        return await post_json(f"http://127.0.0.1:{port}/info", payload)


def test_a_venue_that_never_answers_is_an_os_error_within_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung venue read must reach the connectivity guard, not stall its caller.

    The bound is patched down so the test runs in milliseconds. The wall-clock
    check is what makes the constant load-bearing: with the number hardcoded
    elsewhere, the patch would do nothing and this would sit for the full 30s.
    """
    monkeypatch.setattr(transport, "HTTP_TIMEOUT_SECONDS", 0.1)

    started = time.monotonic()
    with pytest.raises(OSError):
        asyncio.run(_post_to_a_silent_peer({"type": "meta"}))
    assert time.monotonic() - started < 5


def test_a_venue_that_never_answers_says_it_timed_out_and_after_how_long(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The read logs str(exc). A bare TimeoutError prints as "", so the operator
    # could not tell a timeout from any other failure (#715).
    monkeypatch.setattr(transport, "HTTP_TIMEOUT_SECONDS", 0.1)

    with pytest.raises(TimeoutError) as raised:
        asyncio.run(_post_to_a_silent_peer({"type": "meta"}))
    assert "/info" in str(raised.value)
    assert "timed out after 0.1 s" in str(raised.value)
