"""The opt-in live testnet suite (issue #23, ADR-0022): real venue, real key.

Runs only when opted in with ``TICKWRIGHT_LIVE_TESTNET`` (issue #73) and given
``TICKWRIGHT_HYPERLIQUID__SIGNING_KEY`` (a funded testnet API wallet), never in
the CI gate — ``uv run pytest -m live`` is the manual/nightly invocation. The
opt-in flag is a dedicated run-gate that maps onto no config field, so CI can
run the whole suite under a hostile config without enrolling this one. One
round trip proves the whole
write path against the real venue: place a deep out-of-the-money resting
LIMIT → reconcile-visible via ``fetch_order`` → cancel by cloid →
``CANCELLED``, both as a pushed report and as venue truth.
"""

import asyncio
import os
import time
from decimal import Decimal

import pytest
from live_gate import LIVE_TESTNET_ENV, live_testnet_enabled
from pydantic import SecretStr

from tickwright.adapters.bus import InMemoryBus
from tickwright.adapters.clock import LiveClock
from tickwright.domain import (
    ExecutionReport,
    LeverageBook,
    LeverageSpec,
    LimitOrder,
    OrderRef,
    OrderState,
    OrderStatusReport,
    Side,
    TimeInForce,
    VenueOrderView,
    VenueReadFailure,
    derive_cloid,
    quantize_price,
    quantize_size,
    venue_cash,
)
from tickwright.engine.marks import LatestMarks
from tickwright.venues.hyperliquid import (
    HyperliquidConfig,
    HyperliquidExchange,
    fetch_instrument_specs,
)
from tickwright.venues.hyperliquid.account import held_leverage
from tickwright.venues.hyperliquid.transport import post_json

SIGNING_KEY_ENV = "TICKWRIGHT_HYPERLIQUID__SIGNING_KEY"
ACCOUNT_ADDRESS_ENV = "TICKWRIGHT_HYPERLIQUID__ACCOUNT_ADDRESS"
SYMBOL = "BTC"

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not live_testnet_enabled(),
        reason=f"no {LIVE_TESTNET_ENV}: live testnet suite not opted in (ADR-0022)",
    ),
    # A boot alone may wait 60 seconds on the real testnet, past the suite default.
    pytest.mark.timeout(300),
]


def test_place_reconcile_cancel_round_trip_on_testnet() -> None:
    async def main() -> None:
        config = HyperliquidConfig(
            testnet=True,
            symbols=[SYMBOL],
            signing_key=SecretStr(os.environ[SIGNING_KEY_ENV]),
            account_address=os.environ.get(ACCOUNT_ADDRESS_ENV),
        )
        universe = await fetch_instrument_specs(config)
        spec = universe.specs[SYMBOL]

        bus = InMemoryBus()
        clock = LiveClock()
        exchange = HyperliquidExchange(
            config=config,
            bus=bus,
            clock=clock,
            marks=LatestMarks(),
            universe=universe,
            startup_timeout_seconds=60.0,
            cut_part_wait_seconds=30.0,
        )
        reports: list[ExecutionReport] = []

        async def collect(report: ExecutionReport) -> None:
            reports.append(report)

        bus.subscribe(ExecutionReport, collect)

        # A deep out-of-the-money buy — half the mid — rests and cannot fill;
        # the size clears the venue's $10 minimum with margin at that price.
        mids = await post_json(f"{config.api_url}/info", {"type": "allMids"})
        assert isinstance(mids, dict)
        mid = Decimal(str(mids[SYMBOL]))
        price = quantize_price(mid / 2, Side.BUY, spec)
        quantity = quantize_size(Decimal("12") / price, spec)

        # A fresh cloid per run: the venue remembers old ones, and this saga
        # identity is exactly what reconcile-by-cloid keys on (ADR-0006).
        cloid = derive_cloid(f"live-test:{SYMBOL}:{clock.timestamp_ns()}")

        await exchange.place(
            LimitOrder(
                cloid=cloid,
                symbol=SYMBOL,
                side=Side.BUY,
                quantity=quantity,
                time_in_force=TimeInForce.GTC,
                price=price,
            )
        )
        (live,) = [r for r in reports if isinstance(r, OrderStatusReport)]
        assert live.status is OrderState.LIVE, f"expected a resting order, got {live!r}"
        assert live.cloid == cloid
        assert live.venue_oid is not None, "a resting ack must carry the venue oid"

        # Reconcile-visible: the fetch path sees the resting order as venue truth.
        # Read by the acked oid, as the engine's reconcile does once a saga holds
        # one. Testnet can still answer "no record" for up to about 2 s after the
        # ack, by cloid or by oid. The engine's reconcile windows absorb that lag,
        # so the test waits it out too (#660).
        ref = OrderRef(cloid=cloid, symbol=SYMBOL, venue_oid=live.venue_oid)
        view = await _read_once_recorded(exchange, ref)
        assert isinstance(view, VenueOrderView), f"the read failed: {view!r}"
        # By oid, the adapter reads "no record" only from the venue's unknownOid.
        # The earlier-life age check runs only on a read by cloid (#660).
        assert view.status is not None, (
            f"the venue still answered unknownOid {_READ_LAG_WINDOW_SECONDS}s after a LIVE ack"
        )
        assert view.status.status is OrderState.LIVE
        assert view.fills == ()

        # A saga that crashed before the ack holds no oid, so recovery reads by
        # cloid. Only a live read proves the venue takes a cloid as the key.
        # This read passes no created_ts_ns, so the age check keeps the record.
        by_cloid = await _read_once_recorded(exchange, OrderRef(cloid=cloid, symbol=SYMBOL))
        assert isinstance(by_cloid, VenueOrderView), f"the read by cloid failed: {by_cloid!r}"
        assert by_cloid.status is not None, (
            f"the venue still had no record by cloid {_READ_LAG_WINDOW_SECONDS}s after a LIVE ack"
        )
        assert by_cloid.status.status is OrderState.LIVE
        assert by_cloid.status.venue_oid == live.venue_oid

        await exchange.cancel([OrderRef(cloid=cloid, symbol=SYMBOL)])
        cancelled = [
            r
            for r in reports
            if isinstance(r, OrderStatusReport) and r.status is OrderState.CANCELLED
        ]
        assert cancelled, "the venue-accepted cancel must report CANCELLED"

        # And the venue agrees: the order record itself reads canceled.
        after = await exchange.fetch_order(ref)
        assert isinstance(after, VenueOrderView) and after.status is not None
        assert after.status.status is OrderState.CANCELLED

    asyncio.run(main())


# About 5 times the longest lag a 100-round probe saw (1.76 s, #660).
_READ_LAG_WINDOW_SECONDS = 10.0
_READ_LAG_POLL_SECONDS = 0.5


async def _read_once_recorded(
    exchange: HyperliquidExchange, ref: OrderRef
) -> VenueOrderView | VenueReadFailure:
    """Read ``ref`` until the venue has a record of it, or the window ends.

    Only "no record" is retried. A failed read returns at once, so an outage
    still fails the test rather than hiding behind the wait.
    """
    deadline = time.monotonic() + _READ_LAG_WINDOW_SECONDS
    while True:
        view = await exchange.fetch_order(ref)
        if not isinstance(view, VenueOrderView) or view.status is not None:
            return view
        if time.monotonic() >= deadline:
            return view
        await asyncio.sleep(_READ_LAG_POLL_SECONDS)


async def _venue_leverage(config: HyperliquidConfig, *, address: str) -> LeverageSpec:
    """The account's stored setting for ``SYMBOL``, read through ``activeAssetData``.

    Deliberately **not** the endpoint the push itself reads. ADR-0044 §4 declined
    ``activeAssetData`` for the boot because it is one request *per symbol* where
    ``clearinghouseState`` answers a whole boot in one; that cost is irrelevant to
    a single-symbol assertion, and paying it buys the two things an oracle needs.
    It is a different code path from the one under test, so it cannot agree with
    the push by construction — and it reports the setting for a **flat** symbol,
    which ``clearinghouseState`` does not (it carries leverage only on positions
    the account holds). Reading the push's own source would therefore have left
    the only branch this arm can safely exercise unobservable.
    """
    body = await post_json(
        f"{config.api_url}/info",
        {"type": "activeAssetData", "user": address, "coin": SYMBOL},
    )
    assert isinstance(body, dict), f"unreadable activeAssetData: {body!r}"
    leverage = body["leverage"]
    return LeverageSpec(mode=leverage["type"], leverage=int(leverage["value"]))


def test_the_boot_pushes_configured_leverage_to_testnet() -> None:
    """ADR-0044 §7's ``updateLeverage`` push against the real venue (#180).

    The one signed write the boot makes, and the half of it no recorded response
    can prove: that the action we sign is the action Hyperliquid accepts, and
    that accepting it actually moves the account. The unit arm drives a fake
    transport, so an asset index off by one, a misnamed field or a rejected
    signature would all pass it.

    Scoped to the branch that is safe to run for real: ``SYMBOL`` **flat**, so
    the push writes blind. The other two branches are deliberately not here —
    ``aligned`` is unobservable (the venue returns the identical envelope either
    way, which is why §6 makes it a success rather than a detection), and the
    held disagreement would need an open position to refuse against, i.e. this
    suite opening a real one and leaving it if the refusal it is testing fires.
    A held symbol is skipped rather than flattened: liquidating whatever an
    operator's testnet account is carrying is not a test's business.

    Both halves of the single action are moved, and moved *away* from where the
    account already was, so a push that silently no-ops cannot pass: the mode is
    flipped and the value changed. The setting is restored on the way out
    through a second boot, which keeps the arm re-runnable and leaves the
    account as the suite found it.

    Calling ``start()`` also puts ADR-0046's account-mode gate on a real venue
    for the first time — the push runs behind it, so a testnet account in a
    pooled mode fails here with ``VenueAccountModeUnsupported`` rather than
    reaching the write at all.
    """

    async def main() -> None:
        config = HyperliquidConfig(
            testnet=True,
            symbols=[SYMBOL],
            signing_key=SecretStr(os.environ[SIGNING_KEY_ENV]),
            account_address=os.environ.get(ACCOUNT_ADDRESS_ENV),
        )
        from eth_account import Account

        address = config.account_address or str(
            Account.from_key(os.environ[SIGNING_KEY_ENV]).address
        )
        universe = await fetch_instrument_specs(config)

        state = await post_json(
            f"{config.api_url}/info", {"type": "clearinghouseState", "user": address}
        )
        if SYMBOL in held_leverage(state):
            pytest.skip(
                f"the testnet account holds a {SYMBOL} position; flatten it to run this arm"
            )

        before = await _venue_leverage(config, address=address)
        cap = universe.specs[SYMBOL].max_leverage
        assert cap >= 3, f"{SYMBOL} caps at {cap}x, too low to move the setting twice"
        target = LeverageSpec(
            mode="cross" if before.mode == "isolated" else "isolated",
            leverage=3 if before.leverage != 3 else 2,
        )

        async def _boot(book: LeverageSpec) -> None:
            exchange = HyperliquidExchange(
                config=config,
                bus=InMemoryBus(),
                clock=LiveClock(),
                marks=LatestMarks(),
                universe=universe,
                startup_timeout_seconds=60.0,
                cut_part_wait_seconds=30.0,
                leverage=LeverageBook(entries={SYMBOL: book}),
            )
            try:
                await exchange.start()
            finally:
                # start() opens the userFundings socket. Left open, it is only
                # freed after the last test, where no test fails on it (#572).
                await exchange.stop()

        try:
            await _boot(target)
            assert await _venue_leverage(config, address=address) == target
        finally:
            await _boot(before)

        assert await _venue_leverage(config, address=address) == before

    asyncio.run(main())


def test_the_cash_line_the_venue_implies_is_invariant_under_a_moving_mark() -> None:
    """ADR-0034's Tier-1 cash comparison, measured against the real venue.

    The heal compares an accumulated ``cash`` line against ``venue_cash`` —
    ``accountValue − Σ unrealizedPnl`` (``domain/account.py``) — on **exact**
    equality, and corrects the line to the venue's figure whenever they differ.
    The mark term is supposed to cancel in that subtraction: a mark tick moves
    ``accountValue`` and ``unrealizedPnl`` by the same amount, so the collateral
    it implies should not move at all.

    That cancellation is an arithmetic claim about two independently rounded
    decimal strings, and no recorded body can settle it — a fixture answers
    whatever precision it was written with. Two real reads over one unchanged
    position can: if ``venue_cash`` drifts between them, the cycle finds a
    Tier-1 cash divergence with no cash movement behind it, and ADR-0034 says
    heal, so the run books a durable correction on every cadence deadline and
    the ``account.healed`` audit trail fills with the venue's rounding.

    Needs a held position, since a flat account has no unrealized leg to cancel
    and the identity is trivially true. Skipped rather than opened: taking a real
    testnet position to run an assertion is not this suite's business, the same
    line ``test_the_boot_pushes_configured_leverage_to_testnet`` draws.

    Skipped too when the mark did not move between the reads — the two figures
    then agree for the uninteresting reason, and reporting that as a pass would
    claim evidence the run does not have.
    """

    async def main() -> None:
        config = HyperliquidConfig(
            testnet=True,
            symbols=[SYMBOL],
            signing_key=SecretStr(os.environ[SIGNING_KEY_ENV]),
            account_address=os.environ.get(ACCOUNT_ADDRESS_ENV),
        )
        universe = await fetch_instrument_specs(config)
        exchange = HyperliquidExchange(
            config=config,
            bus=InMemoryBus(),
            clock=LiveClock(),
            marks=LatestMarks(),
            universe=universe,
            startup_timeout_seconds=60.0,
            cut_part_wait_seconds=30.0,
        )

        first = await exchange.fetch_account_state()
        assert first is not None, "the account read failed; nothing to measure"
        if not first.positions:
            pytest.skip("the testnet account holds no position; the cash identity is trivial")

        # Long enough for the mark to move on a real venue, short enough to stay
        # a test. The position is the account's own and this suite trades none.
        await asyncio.sleep(15)

        second = await exchange.fetch_account_state()
        assert second is not None, "the second account read failed; nothing to measure"
        assert {p.symbol: p.signed_size for p in first.positions} == {
            p.symbol: p.signed_size for p in second.positions
        }, "the account traded between the reads; the identity is not what moved"
        if first.equity == second.equity:
            pytest.skip("the mark did not move between the reads; nothing was cancelled")

        assert venue_cash(first) == venue_cash(second), (
            f"venue_cash drifted by {venue_cash(second) - venue_cash(first)} on a mark tick "
            f"alone: every reconcile cycle will book a Tier-1 cash heal (ADR-0034)"
        )

    asyncio.run(main())
