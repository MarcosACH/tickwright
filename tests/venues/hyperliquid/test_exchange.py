"""``HyperliquidExchange`` venue translation (issue #23): mocked-HTTP tests.

The POST transport is the only fake; signing is real (SDK utilities over a
throwaway, publicly-known test key), so every asserted wire is one the venue
could verify — the recovery check proves the signature binds the exact action
sent. Venue quirk translation lives in the adapter, never the engine
(ADR-0030): MARKET becomes an aggressive IOC limit at
``latest × (1 ± slippage_bound)``, capped by ``mark × (1 ± slippage_bound)``
(ADR-0059), quantized per the ADR-0017 price rule.
"""

import asyncio
from collections.abc import MutableMapping, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import pytest
from eth_account import Account
from hyperliquid.utils.signing import recover_agent_or_user_from_l1_action
from hyperliquid_fakes import (
    TEST_SIGNING_KEY,
    FakeExchangeApi,
    RecordingClock,
    answers_in_turn,
    error_response,
    fill_entry,
    filled_response,
    idle_ws,
    order_status_response,
    request_type,
    resting_response,
)
from pydantic import SecretStr
from seam_claims import assert_every_member_is_claimed

from tickwright.adapters.bus import InMemoryBus
from tickwright.adapters.clock import ManualClock
from tickwright.domain import (
    AggressorSide,
    Exchange,
    ExecutionReport,
    ExternalOrderRef,
    FillReport,
    InstrumentSpec,
    LimitOrder,
    MarketOrder,
    MarketTick,
    MarkTick,
    OrderRef,
    OrderRefusal,
    OrderRefusedReport,
    OrderState,
    OrderStatusReport,
    PlaceOrder,
    Side,
    TimeInForce,
    VenueFactUnsupported,
    VenueOpenOrder,
    VenueOrderView,
    VenueReadFailure,
)
from tickwright.engine.marks import LatestMarks
from tickwright.observability import NamedEvent
from tickwright.observability.testing import capture_events
from tickwright.venues.hyperliquid import (
    HyperliquidConfig,
    HyperliquidExchange,
    HyperliquidUniverse,
)
from tickwright.venues.hyperliquid.transport import IpRateLimited, UnreadableBody

CLOID = "0x" + "ab" * 16
UNACKED_REF = OrderRef(cloid=CLOID, symbol="BTC")

BTC_SPEC = InstrumentSpec(
    symbol="BTC",
    sz_decimals=5,
    max_decimals=6,
    min_notional=Decimal("10"),
    max_sig_figs=5,
)
UNIVERSE = HyperliquidUniverse(specs={"BTC": BTC_SPEC}, asset_indices={"BTC": 3})

_NS_PER_MS = 1_000_000
# The minute the adapter grants between our clock and the venue's, on the
# fills window and on whether a record predates the saga (ADR-0011 inv 2).
SKEW_ALLOWANCE_MS = 60_000


def make_exchange(
    post: FakeExchangeApi, *, bus: InMemoryBus, clock: ManualClock
) -> HyperliquidExchange:
    config = HyperliquidConfig(
        testnet=True,
        symbols=["BTC"],
        signing_key=SecretStr(TEST_SIGNING_KEY),
        slippage_bound=Decimal("0.05"),
    )
    marks = LatestMarks()

    # Stands in for the feed's ``MarkingBus``: a mark these tests publish
    # reaches the view the adapter prices from (#714).
    async def observe(mark: MarkTick) -> None:
        marks.observe_mark(mark)

    bus.subscribe(MarkTick, observe)
    return HyperliquidExchange(
        config=config,
        bus=bus,
        clock=clock,
        marks=marks,
        universe=UNIVERSE,
        post=post,
        # The funding socket ``start()`` opens (#300). Its frames are
        # ``test_funding.py``'s business, so here it carries none.
        connect=idle_ws,
        # ADR-0024's barrier budget, which the boot guards in ``start()`` are
        # bounded by. Only the mode-gate tests in ``test_preflight.py`` spend it.
        startup_timeout_seconds=60.0,
        # The engine's open-order interval at its default. A shrunk order's
        # fill total must hold this long before its cut part ends (#478).
        cut_part_wait_seconds=30.0,
    )


def tick(symbol: str, price: str) -> MarketTick:
    return MarketTick(
        symbol=symbol,
        price=Decimal(price),
        size=Decimal("1"),
        aggressor_side=AggressorSide.BUY,
        trade_id="1",
        seq=0,
        venue_trade_id=True,
        ts_event=1_700_000_000_000 * _NS_PER_MS,
        ts_init=1_700_000_000_000 * _NS_PER_MS,
    )


def market_order(side: Side, quantity: str) -> MarketOrder:
    return MarketOrder(
        cloid=CLOID,
        symbol="BTC",
        side=side,
        quantity=Decimal(quantity),
        time_in_force=TimeInForce.IOC,
    )


def test_market_buy_places_an_aggressive_ioc_limit_at_the_bounded_price() -> None:
    async def main() -> tuple[FakeExchangeApi, ManualClock]:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=1_700_000_001_000 * _NS_PER_MS)
        post = FakeExchangeApi({"order": resting_response(oid=77)})
        exchange = make_exchange(post, bus=bus, clock=clock)
        await bus.publish(tick("BTC", "43250.5"))
        # 44000 × 1.05 = 46200 is looser than the trade's bound, so the trade binds.
        await bus.publish(mark("BTC", "44000"))
        await exchange.place(market_order(Side.BUY, "0.5"))
        return post, clock

    post, clock = asyncio.run(main())

    url, payload = post.requests[0]
    assert url == "https://api.hyperliquid-testnet.xyz/exchange"
    action = payload["action"]
    # 43250.5 × 1.05 = 45413.025, quantized to the 5-sig-fig ∧ 1-decimal grid
    # (buy rounds down, so the bound is never exceeded) → 45413. IOC, never a
    # native market type; cloid rides along for reconcile-by-cloid.
    assert action == {
        "type": "order",
        "orders": [
            {
                "a": 3,
                "b": True,
                "p": "45413",
                "s": "0.5",
                "r": False,
                "t": {"limit": {"tif": "Ioc"}},
                "c": CLOID,
            }
        ],
        "grouping": "na",
    }
    # The nonce is the injected clock's ms timestamp (ADR-0005), and the
    # signature recovers to the signing key's address over exactly this action
    # on testnet — a venue-verifiable wire, not just a plausible-looking one.
    assert payload["nonce"] == clock.timestamp_ns() // _NS_PER_MS
    recovered = recover_agent_or_user_from_l1_action(
        action, payload["signature"], None, payload["nonce"], None, False
    )
    assert recovered == Account.from_key(TEST_SIGNING_KEY).address


def test_market_sell_places_an_aggressive_ioc_limit_at_the_bounded_price() -> None:
    async def main() -> FakeExchangeApi:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=1_700_000_001_000 * _NS_PER_MS)
        post = FakeExchangeApi({"order": resting_response(oid=78)})
        exchange = make_exchange(post, bus=bus, clock=clock)
        await bus.publish(tick("BTC", "43250.5"))
        # 42500 × 0.95 = 40375 is looser than the trade's bound, so the trade binds.
        await bus.publish(mark("BTC", "42500"))
        await exchange.place(market_order(Side.SELL, "0.25"))
        return post

    post = asyncio.run(main())

    (_, payload) = post.requests[0]
    (wire,) = payload["action"]["orders"]
    # 43250.5 × 0.95 = 41087.975, quantized to the 5-sig-fig grid — a sell
    # rounds up, so the price never falls below the slippage floor → 41088.
    assert wire["b"] is False
    assert wire["p"] == "41088"
    assert wire["s"] == "0.25"
    assert wire["t"] == {"limit": {"tif": "Ioc"}}


def mark(symbol: str, price: str) -> MarkTick:
    return MarkTick(
        symbol=symbol,
        price=Decimal(price),
        ts_event=1_700_000_000_000 * _NS_PER_MS,
        ts_init=1_700_000_000_000 * _NS_PER_MS,
    )


def test_market_buy_is_capped_by_the_mark_when_the_trade_is_far_above_it() -> None:
    async def main() -> FakeExchangeApi:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=1_700_000_001_000 * _NS_PER_MS)
        post = FakeExchangeApi({"order": resting_response(oid=79)})
        exchange = make_exchange(post, bus=bus, clock=clock)
        await bus.publish(tick("BTC", "43250.5"))
        await bus.publish(mark("BTC", "40000"))
        await exchange.place(market_order(Side.BUY, "0.5"))
        return post

    post = asyncio.run(main())

    (_, payload) = post.requests[0]
    (wire,) = payload["action"]["orders"]
    # The trade alone allows 43250.5 × 1.05 = 45413. That is 13.5% above the
    # mark. The mark caps it at 40000 × 1.05 = 42000 (ADR-0059).
    assert wire["b"] is True
    assert wire["p"] == "42000"


def test_market_sell_is_capped_by_the_mark_when_the_trade_is_far_below_it() -> None:
    async def main() -> FakeExchangeApi:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=1_700_000_001_000 * _NS_PER_MS)
        post = FakeExchangeApi({"order": resting_response(oid=80)})
        exchange = make_exchange(post, bus=bus, clock=clock)
        await bus.publish(tick("BTC", "38000"))
        await bus.publish(mark("BTC", "40000"))
        await exchange.place(market_order(Side.SELL, "0.5"))
        return post

    post = asyncio.run(main())

    (_, payload) = post.requests[0]
    (wire,) = payload["action"]["orders"]
    # The trade alone allows 38000 × 0.95 = 36100. That is 9.75% below the
    # mark. The mark caps it at 40000 × 0.95 = 38000 (ADR-0059).
    assert wire["b"] is False
    assert wire["p"] == "38000"


def place_market_after(
    post: FakeExchangeApi, prices: Sequence[MarketTick | MarkTick]
) -> list[ExecutionReport]:
    async def main() -> list[ExecutionReport]:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=1_700_000_001_000 * _NS_PER_MS)
        exchange = make_exchange(post, bus=bus, clock=clock)
        reports: list[ExecutionReport] = []

        async def collect(report: ExecutionReport) -> None:
            reports.append(report)

        bus.subscribe(ExecutionReport, collect)
        for price in prices:
            await bus.publish(price)
        await exchange.place(market_order(Side.BUY, "0.5"))
        return reports

    return asyncio.run(main())


def test_market_order_with_no_mark_fails_without_being_sent() -> None:
    post = FakeExchangeApi({"order": resting_response(oid=81)})

    (report,) = place_market_after(post, [tick("BTC", "43250.5")])

    # A missing mark is a missing price (ADR-0059). The trade alone could be
    # stale, so nothing goes out. The order provably never landed, so it ends
    # FAILED and the engine keeps running (#509).
    assert post.requests == []
    assert isinstance(report, OrderStatusReport)
    assert report.status is OrderState.FAILED
    assert report.cloid == CLOID
    assert report.reason == "no mark cached for 'BTC'"


def test_market_order_with_no_trade_fails_without_being_sent() -> None:
    post = FakeExchangeApi({"order": resting_response(oid=81)})

    (report,) = place_market_after(post, [mark("BTC", "43250.5")])

    assert post.requests == []
    assert isinstance(report, OrderStatusReport)
    assert report.status is OrderState.FAILED
    assert report.cloid == CLOID
    assert report.reason == "no market tick cached for 'BTC'"


def limit_order(
    side: Side,
    quantity: str,
    price: str,
    *,
    tif: TimeInForce = TimeInForce.GTC,
    post_only: bool = False,
    reduce_only: bool = False,
) -> LimitOrder:
    return LimitOrder(
        cloid=CLOID,
        symbol="BTC",
        side=side,
        quantity=Decimal(quantity),
        time_in_force=tif,
        price=Decimal(price),
        post_only=post_only,
        reduce_only=reduce_only,
    )


def placed_wire(post: FakeExchangeApi) -> dict:
    (_, payload) = post.requests[0]
    (wire,) = payload["action"]["orders"]
    return wire


def test_post_only_limit_maps_to_alo() -> None:
    async def main() -> FakeExchangeApi:
        bus = InMemoryBus()
        clock = ManualClock()
        post = FakeExchangeApi({"order": resting_response(oid=79)})
        exchange = make_exchange(post, bus=bus, clock=clock)
        await exchange.place(limit_order(Side.BUY, "0.5", "42000", post_only=True))
        return post

    wire = placed_wire(asyncio.run(main()))
    # post_only means maker-only, and ALO is the venue's spelling of exactly
    # that guarantee (ADR-0030). The guard-quantized price passes through.
    assert wire["t"] == {"limit": {"tif": "Alo"}}
    assert wire["p"] == "42000"


def test_limit_passes_through_with_its_own_time_in_force() -> None:
    async def main() -> tuple[FakeExchangeApi, FakeExchangeApi]:
        bus = InMemoryBus()
        clock = ManualClock()
        gtc_post = FakeExchangeApi({"order": resting_response(oid=80)})
        ioc_post = FakeExchangeApi({"order": resting_response(oid=81)})
        await make_exchange(gtc_post, bus=bus, clock=clock).place(
            limit_order(Side.BUY, "0.5", "42000")
        )
        await make_exchange(ioc_post, bus=InMemoryBus(), clock=clock).place(
            limit_order(Side.SELL, "0.5", "42000.5", tif=TimeInForce.IOC)
        )
        return gtc_post, ioc_post

    gtc_post, ioc_post = asyncio.run(main())
    # A LIMIT has no venue quirk: price and TIF pass through untranslated.
    gtc = placed_wire(gtc_post)
    assert gtc["t"] == {"limit": {"tif": "Gtc"}}
    assert gtc["p"] == "42000"
    ioc = placed_wire(ioc_post)
    assert ioc["t"] == {"limit": {"tif": "Ioc"}}
    assert ioc["p"] == "42000.5"
    assert ioc["b"] is False


@pytest.mark.parametrize("reduce_only", [True, False])
def test_the_order_action_carries_the_reduce_only_flag(reduce_only: bool) -> None:
    async def main() -> FakeExchangeApi:
        post = FakeExchangeApi({"order": resting_response(oid=82)})
        exchange = make_exchange(post, bus=InMemoryBus(), clock=ManualClock())
        await exchange.place(limit_order(Side.SELL, "0.5", "42000", reduce_only=reduce_only))
        return post

    # The venue enforces reduce-only itself, so the flag must reach the wire.
    assert placed_wire(asyncio.run(main()))["r"] is reduce_only


async def place_and_collect_reports(
    post: FakeExchangeApi,
    order: PlaceOrder,
    *,
    prime_tick: bool = True,
    clock: ManualClock | None = None,
) -> list[ExecutionReport]:
    """Drive one placement against canned responses; return the raw venue
    facts the adapter emitted on the bus (its ``Exchange`` contract)."""
    bus = InMemoryBus()
    if clock is None:
        clock = ManualClock(start_ns=1_700_000_001_000 * _NS_PER_MS)
    exchange = make_exchange(post, bus=bus, clock=clock)
    reports: list[ExecutionReport] = []

    async def collect(report: ExecutionReport) -> None:
        reports.append(report)

    bus.subscribe(ExecutionReport, collect)
    if prime_tick:
        await bus.publish(tick("BTC", "43250.5"))
        await bus.publish(mark("BTC", "43250.5"))
    await exchange.place(order)
    return reports


def test_a_resting_placement_reports_the_order_live() -> None:
    post = FakeExchangeApi({"order": resting_response(oid=77)})
    reports = asyncio.run(place_and_collect_reports(post, limit_order(Side.BUY, "0.5", "42000")))

    (report,) = reports
    assert isinstance(report, OrderStatusReport)
    assert report.status is OrderState.LIVE
    assert report.cloid == CLOID
    assert report.symbol == "BTC"
    assert report.venue_oid == "77"


def test_a_placement_error_reports_the_order_rejected_with_the_venue_reason() -> None:
    post = FakeExchangeApi({"order": error_response("Order must have minimum value of $10")})
    reports = asyncio.run(place_and_collect_reports(post, limit_order(Side.BUY, "0.0001", "42000")))

    (report,) = reports
    assert isinstance(report, OrderStatusReport)
    # Venue-adjudicated refusal: REJECTED (sent, judged), never DENIED
    # (ADR-0010) — the reason rides along for the OrderRejected.
    assert report.status is OrderState.REJECTED
    assert report.reason == "Order must have minimum value of $10"
    assert report.cloid == CLOID


@pytest.mark.parametrize(
    "message",
    ["Order price too far from oracle", "Price too far from oracle"],
    ids=["docs_wording", "testnet_wording"],
)
def test_an_oracle_reject_reports_a_price_band_refusal_and_the_order_rejected(
    message: str,
) -> None:
    # Flatten waits out an oracle reject instead of counting it (ADR-0056). The
    # engine never reads venue text, so the kind comes in a refusal. The venue
    # judged the order, so the saga still ends REJECTED. The docs and testnet
    # (#600) word the error differently.
    post = FakeExchangeApi({"order": error_response(message)})
    reports = asyncio.run(place_and_collect_reports(post, limit_order(Side.BUY, "0.5", "42000")))

    refused, rejected = reports
    assert isinstance(refused, OrderRefusedReport)
    assert (refused.cloid, refused.symbol, refused.refusal) == (
        CLOID,
        "BTC",
        OrderRefusal.PRICE_BAND,
    )
    assert isinstance(rejected, OrderStatusReport)
    assert (rejected.cloid, rejected.status, rejected.reason) == (
        CLOID,
        OrderState.REJECTED,
        message,
    )


def rejections(events: list[MutableMapping[str, Any]]) -> list[MutableMapping[str, Any]]:
    return [e for e in events if e["event"] == NamedEvent.EXCHANGE_ORDER_REJECTED]


def test_a_rejected_market_order_logs_the_price_sent_and_the_prices_behind_it() -> None:
    # In #600 the log showed only the venue's reason. It could not say why the
    # venue judged the price too far away, because the price was not there.
    post = FakeExchangeApi({"order": error_response("Price too far from oracle")})

    async def main() -> None:
        bus = InMemoryBus()
        exchange = make_exchange(post, bus=bus, clock=ManualClock())
        await bus.publish(tick("BTC", "43250.5"))
        await bus.publish(mark("BTC", "44000"))
        await exchange.place(market_order(Side.BUY, "0.5"))

    with capture_events() as events:
        asyncio.run(main())

    (rejection,) = rejections(events)
    # 43250.5 × 1.05 = 45413.025, and the mark's 46200 is looser, so the trade
    # binds. A buy rounds down to five significant figures.
    assert rejection["cloid"] == CLOID
    assert rejection["reason"] == "Price too far from oracle"
    assert rejection["price"] == "45413"
    assert rejection["last_trade"] == "43250.5"
    assert rejection["mark"] == "44000"


def test_a_rejected_limit_order_logs_its_own_price_and_no_bound_inputs() -> None:
    # A LIMIT goes out at the strategy's price, so no trade or mark shaped it.
    # A trade and a mark are cached here, and still neither is logged.
    post = FakeExchangeApi({"order": error_response("Price too far from oracle")})
    with capture_events() as events:
        asyncio.run(place_and_collect_reports(post, limit_order(Side.BUY, "0.5", "42000")))

    (rejection,) = rejections(events)
    assert rejection["price"] == "42000"
    assert rejection["last_trade"] is None
    assert rejection["mark"] is None


class PricesMoveWhileSending(FakeExchangeApi):
    """A venue that answers only after newer prices have reached the bus. The
    send is a real await, so a tick can land while the order is in flight."""

    def __init__(
        self, responses: dict[str, object], *, bus: InMemoryBus, later: list[MarketTick | MarkTick]
    ) -> None:
        super().__init__(responses)
        self._bus = bus
        self._later = later

    async def __call__(self, url: str, payload: dict) -> object:
        for later in self._later:
            await self._bus.publish(later)
        return await super().__call__(url, payload)


def test_a_rejection_logs_the_prices_the_order_was_sent_with_not_newer_ones() -> None:
    # The log must explain the price the venue judged. Prices that arrived
    # after the send did not shape it, so logging them would mislead.
    bus = InMemoryBus()
    post = PricesMoveWhileSending(
        {"order": error_response("Price too far from oracle")},
        bus=bus,
        later=[tick("BTC", "50000"), mark("BTC", "50000")],
    )

    async def main() -> None:
        exchange = make_exchange(post, bus=bus, clock=ManualClock())
        await bus.publish(tick("BTC", "43250.5"))
        await bus.publish(mark("BTC", "44000"))
        await exchange.place(market_order(Side.BUY, "0.5"))

    with capture_events() as events:
        asyncio.run(main())

    (rejection,) = rejections(events)
    assert rejection["price"] == "45413"
    assert rejection["last_trade"] == "43250.5"
    assert rejection["mark"] == "44000"


def test_an_unmatched_market_order_logs_the_venue_text_and_the_prices_behind_it() -> None:
    # The saga only says CANCELLED. A market order matches nothing mostly when
    # its bound was off, so the log keeps the prices that set the bound (#632).
    no_match = "Order could not immediately match against any resting orders. asset=3"
    post = FakeExchangeApi({"order": error_response(no_match)})

    async def main() -> None:
        bus = InMemoryBus()
        exchange = make_exchange(post, bus=bus, clock=ManualClock())
        await bus.publish(tick("BTC", "43250.5"))
        await bus.publish(mark("BTC", "44000"))
        await exchange.place(market_order(Side.BUY, "0.5"))

    with capture_events() as events:
        asyncio.run(main())

    (unmatched,) = [e for e in events if e["event"] == NamedEvent.EXCHANGE_ORDER_UNMATCHED]
    assert unmatched["cloid"] == CLOID
    assert unmatched["reason"] == no_match
    assert unmatched["price"] == "45413"
    assert unmatched["last_trade"] == "43250.5"
    assert unmatched["mark"] == "44000"
    # Nothing was refused, so the log must not call it a reject.
    assert rejections(events) == []


def test_a_filled_placement_fetches_and_emits_the_real_venue_fills() -> None:
    # The placement response carries no trade ids, and inventing one would
    # double-count against reconciliation's {cloid}:fill:{tid} dedup — so the
    # adapter follows up with a fills read and emits the venue's own records,
    # filtered to this order's oid.
    post = FakeExchangeApi(
        {
            "order": filled_response(oid=91, total_sz="0.5", avg_px="43250.0"),
            "userFills": [
                fill_entry(oid=90, tid=555, px="43249.0", sz="1.0"),
                fill_entry(oid=91, tid=556, px="43250.0", sz="0.3"),
                fill_entry(oid=91, tid=557, px="43250.5", sz="0.2"),
            ],
        }
    )
    reports = asyncio.run(place_and_collect_reports(post, market_order(Side.BUY, "0.5")))

    (fills_url, fills_query) = post.requests[1]
    assert fills_url == "https://api.hyperliquid-testnet.xyz/info"
    assert fills_query == {
        "type": "userFills",
        "user": Account.from_key(TEST_SIGNING_KEY).address,
    }
    _ack, first, second = reports
    assert isinstance(first, FillReport) and isinstance(second, FillReport)
    assert (first.trade_id, first.price, first.quantity) == (
        "556",
        Decimal("43250.0"),
        Decimal("0.3"),
    )
    assert (second.trade_id, second.price, second.quantity) == (
        "557",
        Decimal("43250.5"),
        Decimal("0.2"),
    )
    assert first.cloid == CLOID
    assert first.ts_event == 1_700_000_000_500 * _NS_PER_MS  # the venue's fill time


def test_a_filled_placement_acks_the_order_live_with_its_oid_before_the_fills() -> None:
    # A `filled` answer is an ack like `resting` is: it carries the venue's oid.
    # The saga must keep that oid, or a dropped record later leaves the fill
    # history with no key to read by (#328). It goes out before the fills read,
    # so a failed read still leaves the oid on the saga.
    post = FakeExchangeApi(
        {
            "order": filled_response(oid=91, total_sz="0.5", avg_px="43250.0"),
            "userFills": [fill_entry(oid=91, tid=556, px="43250.0", sz="0.5")],
        }
    )
    reports = asyncio.run(place_and_collect_reports(post, market_order(Side.BUY, "0.5")))

    ack, fill = reports
    assert isinstance(ack, OrderStatusReport)
    assert ack.status is OrderState.LIVE
    assert ack.cloid == CLOID
    assert ack.venue_oid == "91"
    assert isinstance(fill, FillReport)


@pytest.mark.parametrize(
    ("reduce_only", "reason"), [(True, "reduce-only shrink"), (False, "ioc remainder")]
)
def test_an_ioc_order_filled_for_less_than_asked_ends_cancelled(
    reduce_only: bool, reason: str
) -> None:
    # Against a short 0.3, the venue shrinks a reduce-only buy of 0.5 to 0.3
    # and answers `filled` (probe P1). A plain IOC buy that finds only 0.3 on
    # the book gets the same answer (#629). The saga keeps the 0.5 it asked
    # for, so without a CANCELLED for the cut part it stays open forever.
    post = FakeExchangeApi(
        {
            "order": filled_response(oid=91, total_sz="0.3", avg_px="43250.0"),
            "userFills": [fill_entry(oid=91, tid=556, px="43250.0", sz="0.3")],
        }
    )
    order = limit_order(Side.BUY, "0.5", "43300", tif=TimeInForce.IOC, reduce_only=reduce_only)
    reports = asyncio.run(place_and_collect_reports(post, order))

    _ack, fill, cancelled = reports
    assert isinstance(fill, FillReport)
    assert isinstance(cancelled, OrderStatusReport)
    assert cancelled.status is OrderState.CANCELLED
    assert cancelled.reason == reason
    assert cancelled.cloid == CLOID


def test_a_reduce_only_order_filled_in_full_sends_no_cancel() -> None:
    # Against a short 0.5 or more, a reduce-only buy of 0.5 is not shrunk. Its
    # fills reach the asked size, so the saga ends FILLED with no cut part.
    post = FakeExchangeApi(
        {
            "order": filled_response(oid=92, total_sz="0.5", avg_px="43250.0"),
            "userFills": [fill_entry(oid=92, tid=557, px="43250.0", sz="0.5")],
        }
    )
    order = limit_order(Side.BUY, "0.5", "43300", tif=TimeInForce.IOC, reduce_only=True)
    reports = asyncio.run(place_and_collect_reports(post, order))

    _ack, fill = reports
    assert isinstance(fill, FillReport)


def test_a_shrunk_reduce_only_order_stays_open_when_the_fills_read_comes_back_short() -> None:
    # The venue filled 0.3 of a reduce-only 0.5, but the fills read holds only
    # 0.1 of it. A CANCELLED now would end the saga, and reconcile would never
    # heal the missing 0.2 onto this order. So the saga stays open for it.
    post = FakeExchangeApi(
        {
            "order": filled_response(oid=93, total_sz="0.3", avg_px="43250.0"),
            "userFills": [fill_entry(oid=93, tid=558, px="43250.0", sz="0.1")],
        }
    )
    order = limit_order(Side.BUY, "0.5", "43300", tif=TimeInForce.IOC, reduce_only=True)
    reports = asyncio.run(place_and_collect_reports(post, order))

    _ack, fill = reports
    assert isinstance(fill, FillReport)


def test_a_short_fills_read_is_read_again_and_the_missing_fill_goes_out_once() -> None:
    # The venue filled 0.5, but the first read lists only 0.3 of it. Without a
    # second read the 0.2 waits for the 30 s open-order cycle (#575).
    post = FakeExchangeApi(
        {
            "order": filled_response(oid=91, total_sz="0.5", avg_px="43250.0"),
            "userFills": answers_in_turn(
                [fill_entry(oid=91, tid=556, px="43250.0", sz="0.3")],
                [
                    fill_entry(oid=91, tid=556, px="43250.0", sz="0.3"),
                    fill_entry(oid=91, tid=557, px="43250.5", sz="0.2"),
                ],
            ),
        }
    )
    clock = RecordingClock(start_ns=1_700_000_001_000 * _NS_PER_MS)
    reports = asyncio.run(
        place_and_collect_reports(post, market_order(Side.BUY, "0.5"), clock=clock)
    )

    _ack, first, second = reports
    assert isinstance(first, FillReport) and isinstance(second, FillReport)
    assert (first.trade_id, second.trade_id) == ("556", "557")
    assert clock.sleeps == [0.5]


def test_a_fills_read_that_stays_short_stops_after_three_retries() -> None:
    # The whole bus waits while it reads again, so the wait is bounded.
    # After three retries the missing fill is left to reconcile, as before #575.
    post = FakeExchangeApi(
        {
            "order": filled_response(oid=91, total_sz="0.5", avg_px="43250.0"),
            "userFills": [fill_entry(oid=91, tid=556, px="43250.0", sz="0.3")],
        }
    )
    clock = RecordingClock(start_ns=1_700_000_001_000 * _NS_PER_MS)
    reports = asyncio.run(
        place_and_collect_reports(post, market_order(Side.BUY, "0.5"), clock=clock)
    )

    _ack, fill = reports
    assert isinstance(fill, FillReport)
    assert clock.sleeps == [0.5, 1.0, 2.0]
    fills_reads = [p for url, p in post.requests if request_type(url, p) == "userFills"]
    assert len(fills_reads) == 4


def test_a_fills_read_that_holds_every_fill_is_not_read_again() -> None:
    # Most reads after placement already hold every fill. Those must not make
    # the bus wait.
    post = FakeExchangeApi(
        {
            "order": filled_response(oid=91, total_sz="0.5", avg_px="43250.0"),
            "userFills": [fill_entry(oid=91, tid=556, px="43250.0", sz="0.5")],
        }
    )
    clock = RecordingClock(start_ns=1_700_000_001_000 * _NS_PER_MS)
    asyncio.run(place_and_collect_reports(post, market_order(Side.BUY, "0.5"), clock=clock))

    assert clock.sleeps == []
    fills_reads = [p for url, p in post.requests if request_type(url, p) == "userFills"]
    assert len(fills_reads) == 1


def test_a_shrunk_reduce_only_order_ends_cancelled_once_a_retry_holds_every_fill() -> None:
    # The venue filled 0.3 of a reduce-only 0.5, and the first read holds only
    # 0.1. The cut part must wait for every fill (ADR-0057). Once the retry
    # holds them all, it ends CANCELLED right away rather than at reconcile.
    post = FakeExchangeApi(
        {
            "order": filled_response(oid=93, total_sz="0.3", avg_px="43250.0"),
            "userFills": answers_in_turn(
                [fill_entry(oid=93, tid=558, px="43250.0", sz="0.1")],
                [
                    fill_entry(oid=93, tid=558, px="43250.0", sz="0.1"),
                    fill_entry(oid=93, tid=559, px="43250.0", sz="0.2"),
                ],
            ),
        }
    )
    order = limit_order(Side.BUY, "0.5", "43300", tif=TimeInForce.IOC, reduce_only=True)
    reports = asyncio.run(place_and_collect_reports(post, order))

    _ack, first, second, cancelled = reports
    assert isinstance(first, FillReport) and isinstance(second, FillReport)
    assert isinstance(cancelled, OrderStatusReport)
    assert cancelled.status is OrderState.CANCELLED
    assert cancelled.reason == "reduce-only shrink"


def test_a_fills_retry_that_fails_stops_and_leaves_the_order_to_reconcile() -> None:
    # The first read holds 0.1 of a shrunk 0.3, and the retry dies in
    # transport. The venue is not answering, so reading again only adds load.
    # The saga stays open, with no CANCELLED, for reconcile to heal (ADR-0011).
    post = FakeExchangeApi(
        {
            "order": filled_response(oid=93, total_sz="0.3", avg_px="43250.0"),
            "userFills": answers_in_turn(
                [fill_entry(oid=93, tid=558, px="43250.0", sz="0.1")],
                ConnectionError("connection refused"),
            ),
        }
    )
    clock = RecordingClock(start_ns=1_700_000_001_000 * _NS_PER_MS)
    order = limit_order(Side.BUY, "0.5", "43300", tif=TimeInForce.IOC, reduce_only=True)
    reports = asyncio.run(place_and_collect_reports(post, order, clock=clock))

    _ack, fill = reports
    assert isinstance(fill, FillReport)
    assert clock.sleeps == [0.5]
    fills_reads = [p for url, p in post.requests if request_type(url, p) == "userFills"]
    assert len(fills_reads) == 2


def test_a_live_fill_reports_the_fee_the_venue_charged_verbatim() -> None:
    # The venue is the fee's authority on this path, so the adapter reads its
    # number rather than reconstructing one from a tier schedule (ADR-0036): the
    # account's own volume tier, any referral discount and the venue's 6-dp
    # truncation are all already in it, and none of them is knowable from here.
    # The maker/taker flag is baked in for the same reason — the reported figure
    # for a `crossed: false` fill already reflects the maker rate, so nothing
    # downstream needs the bit and it is not carried (ADR-0036).
    post = FakeExchangeApi(
        {
            "order": filled_response(oid=91, total_sz="0.002", avg_px="65239.0"),
            "userFills": [
                fill_entry(oid=91, tid=556, px="65239.0", sz="0.002", fee="0.019571", crossed=False)
            ],
        }
    )

    reports = asyncio.run(place_and_collect_reports(post, market_order(Side.BUY, "0.002")))

    (_ack, report) = reports
    assert isinstance(report, FillReport)
    assert report.fee == Decimal("0.019571")


def test_a_live_fill_settled_in_another_token_escalates_instead_of_freezing() -> None:
    # Money is a bare `Decimal` with USDC left implicit (ADR-0029), so a fee
    # denominated in anything else has no home in the ledger — accruing it would
    # add a number of one currency to a line of another and silently misstate
    # cash. It is refused, but deliberately *not* as the transient failed read
    # every other unreadable body gets: the venue's stored fill row is immutable,
    # so the read fails identically on every later pass, and a `VenueReadFailure`
    # here would buy nothing but delay — the order skipped and re-read for the
    # whole unreadable span, then a fault naming the cloid where this refusal can
    # name the token. A condition no retry can resolve leaves the seam instead
    # (ADR-0036 §4).
    post = FakeExchangeApi(
        {
            "orderStatus": order_status_response(cloid=CLOID, status="filled", oid=91),
            "userFillsByTime": [
                fill_entry(oid=91, tid=556, px="43250.0", sz="0.5", fee="0.02", fee_token="HYPE")
            ],
        }
    )

    with pytest.raises(VenueFactUnsupported, match="HYPE"):
        asyncio.run(fetch_view(post))


def test_a_permanent_refusal_escapes_the_write_guard_that_catches_everything_else() -> None:
    # The write path now answers an unreadable body with a named no-report, and
    # this is the one body it must not answer that way. A fee in a token the
    # ledger cannot hold is permanent, so filing it as retryable would bury it:
    # the placement returns quietly, and every later reconcile pass re-reads the
    # same settled row to the same refusal and freezes on it. The guard catches
    # `UNREADABLE`, and this deliberately is not in it (ADR-0048) — nothing here
    # has to remember the distinction for it to hold.
    post = FakeExchangeApi(
        {
            "order": filled_response(oid=91, total_sz="0.5", avg_px="43250.0"),
            "userFills": [
                fill_entry(oid=91, tid=556, px="43250.0", sz="0.5", fee="0.02", fee_token="HYPE")
            ],
        }
    )

    with pytest.raises(VenueFactUnsupported, match="HYPE"):
        asyncio.run(place_and_collect_reports(post, market_order(Side.BUY, "0.5")))


def test_a_filled_placement_whose_fills_read_fails_names_a_fills_failure_not_a_place() -> None:
    # The order filled, but the follow-up fills read dies in transport. The
    # placement itself succeeded, so naming it a *place* failure would mislead
    # triage — name it a fills-read failure, emit no fill, and let
    # reconciliation's fetch_order re-read the fills and heal them (R004). The
    # LIVE ack with the oid still goes out: it is what reconcile reads the fill
    # history by once the venue drops the order record (#328).
    #
    # The label is the venue query, `userFills`, which is what the event catalog
    # documents and what the *unreadable* half of this same read always emitted.
    # It used to be `fills` on this half alone: one read naming itself two ways
    # depending on which way it failed, which is the disagreement the shared read
    # exists to end. The R004 distinction is untouched — it is about not saying
    # `place`.
    post = FakeExchangeApi(
        {
            "order": filled_response(oid=91, total_sz="0.5", avg_px="43250.0"),
            "userFills": ConnectionError("connection refused"),
        }
    )

    with capture_events() as events:
        reports = asyncio.run(place_and_collect_reports(post, market_order(Side.BUY, "0.5")))

    (ack,) = reports
    assert isinstance(ack, OrderStatusReport)
    assert (ack.status, ack.venue_oid) == (OrderState.LIVE, "91")
    failed = [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]
    assert failed and failed[0]["request"] == "userFills"


def cancel_success_response() -> dict:
    return {
        "status": "ok",
        "response": {"type": "cancel", "data": {"statuses": ["success"]}},
    }


def test_cancel_sends_a_signed_cancel_by_cloid_and_reports_cancelled() -> None:
    async def main() -> tuple[FakeExchangeApi, list[ExecutionReport]]:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=1_700_000_001_000 * _NS_PER_MS)
        post = FakeExchangeApi(
            {"order": resting_response(oid=77), "cancelByCloid": cancel_success_response()}
        )
        exchange = make_exchange(post, bus=bus, clock=clock)
        reports: list[ExecutionReport] = []

        async def collect(report: ExecutionReport) -> None:
            reports.append(report)

        bus.subscribe(ExecutionReport, collect)
        await exchange.place(limit_order(Side.BUY, "0.5", "42000"))
        await exchange.cancel([UNACKED_REF])
        return post, reports

    post, reports = asyncio.run(main())

    (url, payload) = post.requests[1]
    assert url == "https://api.hyperliquid-testnet.xyz/exchange"
    action = payload["action"]
    assert action == {"type": "cancelByCloid", "cancels": [{"asset": 3, "cloid": CLOID}]}
    recovered = recover_agent_or_user_from_l1_action(
        action, payload["signature"], None, payload["nonce"], None, False
    )
    assert recovered == Account.from_key(TEST_SIGNING_KEY).address
    # The venue accepted the cancel: the raw CANCELLED fact goes on the bus.
    live, cancelled = reports
    assert isinstance(cancelled, OrderStatusReport)
    assert cancelled.status is OrderState.CANCELLED
    assert cancelled.cloid == CLOID


def test_cancel_of_an_unacked_order_after_a_restart_goes_by_cloid_with_no_venue_read() -> None:
    # A restart empties whatever the adapter remembered, and the engine still
    # has everything a cancel needs: the ref carries the symbol, so the asset
    # index resolves locally and no orderStatus read goes out (ADR-0026).
    async def main() -> FakeExchangeApi:
        post = FakeExchangeApi({"cancelByCloid": cancel_success_response()})
        exchange = make_exchange(post, bus=InMemoryBus(), clock=ManualClock())
        await exchange.cancel([UNACKED_REF])
        return post

    post = asyncio.run(main())

    ((_, payload),) = post.requests
    assert payload["action"] == {
        "type": "cancelByCloid",
        "cancels": [{"asset": 3, "cloid": CLOID}],
    }


def test_cancel_of_an_acked_order_goes_by_its_oid_after_a_restart() -> None:
    # The venue keeps every order ever placed under a cloid, one per life of
    # the account, so a cancel by cloid may land on an earlier life's order.
    # The saga holds the oid the venue acked, and that names exactly one
    # order, so the cancel goes by it and no venue read is needed to find
    # the coin: the ref carries the symbol (#354).
    async def main() -> FakeExchangeApi:
        post = FakeExchangeApi({"cancel": cancel_success_response()})
        exchange = make_exchange(post, bus=InMemoryBus(), clock=ManualClock())
        await exchange.cancel([OrderRef(cloid=CLOID, symbol="BTC", venue_oid="77")])
        return post

    post = asyncio.run(main())

    ((url, payload),) = post.requests
    assert url == "https://api.hyperliquid-testnet.xyz/exchange"
    assert payload["action"] == {"type": "cancel", "cancels": [{"a": 3, "o": 77}]}


def every_cancel_succeeds(payload: dict) -> dict:
    # The venue answers one status per cancel in the action, in order.
    statuses = ["success"] * len(payload["action"]["cancels"])
    return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": statuses}}}


def test_a_cancel_of_201_orders_goes_as_two_requests_of_200_and_1() -> None:
    # A cancel all is one request where it fits. The venue takes at most 200
    # cancels per action, so a longer list is split (ADR-0055).
    refs = [
        OrderRef(cloid=f"0x{i:032x}", symbol="BTC", venue_oid=str(1000 + i)) for i in range(201)
    ]

    async def main() -> tuple[FakeExchangeApi, list[ExecutionReport]]:
        bus = InMemoryBus()
        post = FakeExchangeApi({"cancel": every_cancel_succeeds})
        exchange = make_exchange(post, bus=bus, clock=ManualClock())
        reports: list[ExecutionReport] = []

        async def collect(report: ExecutionReport) -> None:
            reports.append(report)

        bus.subscribe(ExecutionReport, collect)
        await exchange.cancel(refs)
        return post, reports

    post, reports = asyncio.run(main())

    first, second = (payload["action"]["cancels"] for _, payload in post.requests)
    assert (len(first), len(second)) == (200, 1)
    assert second == [{"a": 3, "o": 1200}]
    assert [r.cloid for r in reports] == [ref.cloid for ref in refs]


def test_a_mixed_cancel_of_250_orders_sends_no_request_with_more_than_200() -> None:
    # An operator cancel all mixes hand-placed orders with engine ones. The
    # hand-placed and the acked ones share one key, 225 orders by oid. That
    # group alone is over the venue limit, so it must split too (ADR-0055).
    hand_placed = [ExternalOrderRef(symbol="BTC", venue_oid=str(2000 + i)) for i in range(125)]
    acked = [
        OrderRef(cloid=f"0x{i:032x}", symbol="BTC", venue_oid=str(1000 + i)) for i in range(100)
    ]
    unacked = [OrderRef(cloid=f"0x{500 + i:032x}", symbol="BTC") for i in range(25)]
    refs: list[OrderRef | ExternalOrderRef] = [
        *(ref for pair in zip(hand_placed, acked, strict=False) for ref in pair),
        *hand_placed[100:],
        *unacked,
    ]
    post = FakeExchangeApi(
        {"cancel": every_cancel_succeeds, "cancelByCloid": every_cancel_succeeds}
    )

    cancel_and_collect(post, refs)

    sent = [entry for _, payload in post.requests for entry in payload["action"]["cancels"]]
    assert max(len(payload["action"]["cancels"]) for _, payload in post.requests) <= 200
    # Every order is still sent exactly once.
    assert sorted(entry["o"] for entry in sent if "o" in entry) == [
        *range(1000, 1100),
        *range(2000, 2125),
    ]
    assert sorted(entry["cloid"] for entry in sent if "cloid" in entry) == [
        ref.cloid for ref in unacked
    ]


CLOID_2 = "0x" + "cd" * 16


def cancel_statuses_response(*statuses: object) -> dict:
    return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": list(statuses)}}}


def cancel_and_collect(
    post: FakeExchangeApi, refs: Sequence[OrderRef | ExternalOrderRef]
) -> tuple[list[ExecutionReport], list[tuple[str, object]]]:
    """Cancel ``refs`` and return the reports emitted and each event named, with its cloid."""

    async def main() -> tuple[list[ExecutionReport], list[tuple[str, object]]]:
        bus = InMemoryBus()
        exchange = make_exchange(post, bus=bus, clock=ManualClock())
        reports: list[ExecutionReport] = []

        async def collect(report: ExecutionReport) -> None:
            reports.append(report)

        bus.subscribe(ExecutionReport, collect)
        with capture_events() as events:
            await exchange.cancel(refs)
        return reports, [(str(e["event"]), e["cloid"]) for e in events]

    return asyncio.run(main())


def test_each_order_in_a_cancel_batch_gets_the_status_at_its_own_position() -> None:
    # The venue answers one status per cancel, in the order sent. The first
    # order was cancelled. The second was already gone, which emits nothing.
    post = FakeExchangeApi(
        {"cancel": cancel_statuses_response("success", {"error": "Order was never placed"})}
    )
    refs = [
        OrderRef(cloid=CLOID, symbol="BTC", venue_oid="77"),
        OrderRef(cloid=CLOID_2, symbol="BTC", venue_oid="78"),
    ]

    reports, named = cancel_and_collect(post, refs)

    ((_, payload),) = post.requests
    assert payload["action"]["cancels"] == [{"a": 3, "o": 77}, {"a": 3, "o": 78}]
    (cancelled,) = reports
    assert isinstance(cancelled, OrderStatusReport)
    assert (cancelled.cloid, cancelled.status) == (CLOID, OrderState.CANCELLED)
    assert named == []


def test_a_cancel_answer_with_the_wrong_status_count_reports_no_order() -> None:
    # One status for two cancels cannot be paired by position. Guessing could
    # report one order's outcome under another's cloid. It is an unreadable
    # answer, and reconciliation resolves both orders (ADR-0026).
    post = FakeExchangeApi({"cancel": cancel_statuses_response("success")})
    refs = [
        OrderRef(cloid=CLOID, symbol="BTC", venue_oid="77"),
        OrderRef(cloid=CLOID_2, symbol="BTC", venue_oid="78"),
    ]

    reports, named = cancel_and_collect(post, refs)

    assert reports == []
    # Each order may still rest, and reconciliation never resends a cancel.
    # So the failure names every order in the batch (ADR-0055).
    assert named == [
        (NamedEvent.EXCHANGE_REQUEST_FAILED, CLOID),
        (NamedEvent.EXCHANGE_REQUEST_FAILED, CLOID_2),
    ]


def test_a_cancel_batch_whose_send_fails_names_each_order() -> None:
    post = FakeExchangeApi({"cancel": TimeoutError("venue timed out")})
    refs = [
        OrderRef(cloid=CLOID, symbol="BTC", venue_oid="77"),
        OrderRef(cloid=CLOID_2, symbol="BTC", venue_oid="78"),
    ]

    reports, named = cancel_and_collect(post, refs)

    assert reports == []
    assert named == [
        (NamedEvent.EXCHANGE_REQUEST_FAILED, CLOID),
        (NamedEvent.EXCHANGE_REQUEST_FAILED, CLOID_2),
    ]


def test_each_ref_in_a_mixed_cancel_list_goes_by_its_own_key() -> None:
    # One venue action takes one kind of key. An acked order goes by its oid,
    # and an unacked one by its cloid (ADR-0055, #354). A hand-placed order has
    # only an oid. It comes first here, because the key used to be read off the
    # first ref of a batch.
    post = FakeExchangeApi(
        {"cancel": every_cancel_succeeds, "cancelByCloid": every_cancel_succeeds}
    )
    refs: list[OrderRef | ExternalOrderRef] = [
        ExternalOrderRef(symbol="BTC", venue_oid="902"),
        UNACKED_REF,
        OrderRef(cloid=CLOID_2, symbol="BTC", venue_oid="78"),
    ]

    reports, _ = cancel_and_collect(post, refs)

    assert sorted(payload["action"]["type"] for _, payload in post.requests) == [
        "cancel",
        "cancelByCloid",
    ]
    actions = {payload["action"]["type"]: payload["action"] for _, payload in post.requests}
    assert actions["cancel"]["cancels"] == [{"a": 3, "o": 902}, {"a": 3, "o": 78}]
    assert actions["cancelByCloid"]["cancels"] == [{"asset": 3, "cloid": CLOID}]
    # The hand-placed order has no saga to report to, so only ours are reported.
    assert sorted(r.cloid for r in reports) == sorted([CLOID, CLOID_2])


def test_a_refused_cancel_batch_names_each_order_and_reports_none() -> None:
    # One action error refuses every order in the batch. Each order stays
    # marked and resting, so each one is named for the operator (ADR-0055).
    post = FakeExchangeApi({"cancel": action_error_response("Invalid nonce")})
    refs = [
        OrderRef(cloid=CLOID, symbol="BTC", venue_oid="77"),
        OrderRef(cloid=CLOID_2, symbol="BTC", venue_oid="78"),
    ]

    reports, named = cancel_and_collect(post, refs)

    assert reports == []
    assert named == [
        (NamedEvent.EXCHANGE_ACTION_REJECTED, CLOID),
        (NamedEvent.EXCHANGE_ACTION_REJECTED, CLOID_2),
    ]


def test_a_refused_cancel_names_a_hand_placed_order_by_its_oid() -> None:
    # A hand-placed order has no cloid. Its oid is what the operator can find
    # in the venue UI, so a refusal names it by that.
    post = FakeExchangeApi({"cancel": action_error_response("Invalid nonce")})
    refs: list[OrderRef | ExternalOrderRef] = [
        ExternalOrderRef(symbol="BTC", venue_oid="902"),
        OrderRef(cloid=CLOID, symbol="BTC", venue_oid="77"),
    ]

    async def main() -> None:
        exchange = make_exchange(post, bus=InMemoryBus(), clock=ManualClock())
        await exchange.cancel(refs)

    with capture_events() as events:
        asyncio.run(main())

    assert [
        (e["cloid"], e["oid"]) for e in events if e["event"] == NamedEvent.EXCHANGE_ACTION_REJECTED
    ] == [(None, "902"), (CLOID, "77")]


def test_a_hand_placed_order_already_gone_is_as_silent_as_one_of_ours() -> None:
    # A hand-placed order filled or pulled before our cancel landed is the same
    # ordinary race as for one of ours. Nothing is reported and nothing is named.
    post = FakeExchangeApi(
        {"cancel": cancel_statuses_response("success", {"error": "Order was never placed"})}
    )
    refs: list[OrderRef | ExternalOrderRef] = [
        OrderRef(cloid=CLOID, symbol="BTC", venue_oid="77"),
        ExternalOrderRef(symbol="BTC", venue_oid="902"),
    ]

    reports, named = cancel_and_collect(post, refs)

    assert [(r.cloid, r.status) for r in reports if isinstance(r, OrderStatusReport)] == [
        (CLOID, OrderState.CANCELLED)
    ]
    assert named == []


async def fetch_view(
    post: FakeExchangeApi, ref: OrderRef = UNACKED_REF
) -> VenueOrderView | VenueReadFailure:
    exchange = make_exchange(post, bus=InMemoryBus(), clock=ManualClock())
    return await exchange.fetch_order(ref)


def test_fetch_order_bundles_the_venue_status_and_fills_into_one_view() -> None:
    placed_ms = 1_700_000_000_000
    post = FakeExchangeApi(
        {
            "orderStatus": order_status_response(
                cloid=CLOID, status="filled", oid=91, placed_ms=placed_ms
            ),
            "userFillsByTime": [
                fill_entry(oid=90, tid=555, px="43249.0", sz="1.0"),
                fill_entry(oid=91, tid=556, px="43250.0", sz="0.5"),
            ],
        }
    )
    view = asyncio.run(fetch_view(post))

    assert isinstance(view, VenueOrderView)
    assert view.has_record
    assert view.status is not None
    assert view.status.status is OrderState.FILLED
    assert view.status.cloid == CLOID
    assert view.status.symbol == "BTC"
    assert view.status.venue_oid == "91"
    # The ADR-0011 cross-check in one read: this order's fills, by its oid.
    (fill,) = view.fills
    assert (fill.trade_id, fill.price, fill.quantity) == ("556", Decimal("43250.0"), Decimal("0.5"))
    # The fills read is bounded at the order's own venue placement time, so its
    # fills sit at the front of the window and the venue's page cap can never
    # push them out (the whole-history read this replaces could — R001).
    (_, fills_query) = post.requests[1]
    assert fills_query == {
        "type": "userFillsByTime",
        "user": Account.from_key(TEST_SIGNING_KEY).address,
        "startTime": placed_ms,
    }


@pytest.mark.parametrize(
    ("filled", "second_read"),
    [("0.3", OrderState.CANCELLED), ("0.5", OrderState.FILLED)],
)
def test_fetch_order_ends_a_reduce_only_order_only_when_filled_for_less_than_asked(
    filled: str, second_read: OrderState
) -> None:
    # A reduce-only buy of 0.5. The venue says `filled` either way. Fills of
    # 0.3 mean it shrank the order, so the cut part ends CANCELLED once two
    # reads one open-order interval apart agree (ADR-0057, #478). Fills of 0.5
    # mean it did not, and the record stays FILLED on every read.
    post = FakeExchangeApi(
        {
            "orderStatus": order_status_response(
                cloid=CLOID, status="filled", oid=91, reduce_only=True
            ),
            "userFillsByTime": [fill_entry(oid=91, tid=556, px="43250.0", sz=filled)],
        }
    )
    ref = OrderRef(cloid=CLOID, symbol="BTC", quantity=Decimal("0.5"))

    async def read_twice() -> list[VenueOrderView | VenueReadFailure]:
        clock = ManualClock()
        exchange = make_exchange(post, bus=InMemoryBus(), clock=clock)
        first = await exchange.fetch_order(ref)
        clock.advance_to(30 * 1_000_000_000)
        return [first, await exchange.fetch_order(ref)]

    first, second = asyncio.run(read_twice())

    assert isinstance(first, VenueOrderView) and isinstance(second, VenueOrderView)
    assert first.status is not None and second.status is not None
    assert first.status.status is OrderState.FILLED
    assert second.status.status is second_read


@pytest.mark.parametrize(
    ("reduce_only", "tif", "reason"),
    [
        (True, "Gtc", "reduce-only shrink"),
        (False, "Ioc", "ioc remainder"),
        (True, "Ioc", "reduce-only shrink"),
    ],
)
def test_reconcile_names_why_the_venue_ended_the_order_short(
    reduce_only: bool, tif: str, reason: str
) -> None:
    # Reconcile ends the cut part with the same reason placement gives. A
    # reduce-only IOC order keeps the reason it had before #629 (ADR-0057).
    post = FakeExchangeApi(
        {
            "orderStatus": order_status_response(
                cloid=CLOID, status="filled", oid=91, reduce_only=reduce_only, tif=tif
            ),
            "userFillsByTime": [fill_entry(oid=91, tid=556, px="43250.0", sz="0.3")],
        }
    )
    ref = OrderRef(cloid=CLOID, symbol="BTC", quantity=Decimal("0.5"))

    async def read_twice() -> VenueOrderView | VenueReadFailure:
        clock = ManualClock()
        exchange = make_exchange(post, bus=InMemoryBus(), clock=clock)
        await exchange.fetch_order(ref)
        clock.advance_to(30 * 1_000_000_000)
        return await exchange.fetch_order(ref)

    view = asyncio.run(read_twice())

    assert isinstance(view, VenueOrderView) and view.status is not None
    assert view.status.status is OrderState.CANCELLED
    assert view.status.reason == reason


def test_a_shrunk_order_ends_only_once_its_fills_have_held_for_one_open_order_interval() -> None:
    # Two reads that agree are not proof the venue has listed every fill. A
    # boot retry can read the order again one second later. So the same total
    # must hold for one open-order interval, the gap between two reconcile
    # passes in a normal run (#478).
    post = FakeExchangeApi(
        {
            "orderStatus": order_status_response(
                cloid=CLOID, status="filled", oid=91, reduce_only=True
            ),
            "userFillsByTime": [fill_entry(oid=91, tid=556, px="43250.0", sz="0.3")],
        }
    )
    ref = OrderRef(cloid=CLOID, symbol="BTC", quantity=Decimal("0.5"))
    clock = ManualClock()

    async def read_three_times() -> list[OrderState]:
        exchange = make_exchange(post, bus=InMemoryBus(), clock=clock)
        states = []
        for seconds in (0, 1, 30):
            clock.advance_to(seconds * 1_000_000_000)
            view = await exchange.fetch_order(ref)
            assert isinstance(view, VenueOrderView) and view.status is not None
            states.append(view.status.status)
        return states

    states = asyncio.run(read_three_times())

    assert states == [OrderState.FILLED, OrderState.FILLED, OrderState.CANCELLED]


def test_fetch_order_asks_for_the_record_by_the_acked_oid_not_the_cloid() -> None:
    # A cloid is derived from the signal id, and the venue keeps every order
    # ever placed under it, one per life of the account. A read by cloid can
    # answer with an earlier life's order and its fills. Once this saga holds
    # an oid there is exactly one order it can mean, so the read goes by that
    # oid and the cloid never enters the query (#354).
    post = FakeExchangeApi(
        {
            "orderStatus": order_status_response(cloid=CLOID, status="filled", oid=91),
            "userFillsByTime": [fill_entry(oid=91, tid=556, px="43250.0", sz="0.5")],
        }
    )
    acked = OrderRef(cloid=CLOID, symbol="BTC", venue_oid="91")
    view = asyncio.run(fetch_view(post, acked))

    assert isinstance(view, VenueOrderView)
    assert view.status is not None
    assert view.status.venue_oid == "91"
    (_, status_query) = post.requests[0]
    assert status_query == {
        "type": "orderStatus",
        "user": Account.from_key(TEST_SIGNING_KEY).address,
        "oid": 91,
    }


def test_fetch_order_refuses_a_record_placed_before_this_saga_existed() -> None:
    # Before the ack there is no oid, so the read goes by cloid, and the venue
    # may answer with an earlier life's order under it. That order was placed
    # before this saga was created, so its record is not ours and its fills
    # are never read. To the reconciler it is a miss, not a landing (#354).
    placed_ms = 1_700_000_000_000
    post = FakeExchangeApi(
        {
            "orderStatus": order_status_response(
                cloid=CLOID, status="filled", oid=90, placed_ms=placed_ms
            ),
            "userFillsByTime": [fill_entry(oid=90, tid=555, px="43249.0", sz="1.0")],
        }
    )
    # Created two minutes after the venue's placement time, past the minute of
    # skew the read grants our clock.
    created_ms = placed_ms + 2 * SKEW_ALLOWANCE_MS
    unacked = OrderRef(cloid=CLOID, symbol="BTC", created_ts_ns=created_ms * _NS_PER_MS)
    view = asyncio.run(fetch_view(post, unacked))

    assert isinstance(view, VenueOrderView)
    assert not view.has_record
    assert view.fills == ()
    assert [query["type"] for _, query in post.requests] == ["orderStatus"]


def test_fetch_order_keeps_a_record_placed_within_the_skew_allowance() -> None:
    # Our clock and the venue's are not the same clock. A record placed up to
    # a minute before our own creation stamp is still this saga's order.
    placed_ms = 1_700_000_000_000
    post = FakeExchangeApi(
        {
            "orderStatus": order_status_response(
                cloid=CLOID, status="filled", oid=91, placed_ms=placed_ms
            ),
            "userFillsByTime": [fill_entry(oid=91, tid=556, px="43250.0", sz="0.5")],
        }
    )
    created_ms = placed_ms + SKEW_ALLOWANCE_MS // 2
    unacked = OrderRef(cloid=CLOID, symbol="BTC", created_ts_ns=created_ms * _NS_PER_MS)
    view = asyncio.run(fetch_view(post, unacked))

    assert isinstance(view, VenueOrderView)
    assert view.has_record
    (fill,) = view.fills
    assert fill.trade_id == "556"


def test_fetch_order_returns_an_empty_view_when_the_venue_has_no_record() -> None:
    # unknownOid is a *successful* read: positive proof the order never landed
    # (the ADR-0008 resend gate), categorically different from a failed read.
    # With no oid on the ref the ack never arrived, so there is no fill
    # history to consult and no second request goes out (ADR-0011 inv 4).
    post = FakeExchangeApi({"orderStatus": {"status": "unknownOid"}})
    view = asyncio.run(fetch_view(post, UNACKED_REF))

    assert isinstance(view, VenueOrderView)
    assert not view.has_record
    assert view.status is None
    assert view.fills == ()
    assert [query["type"] for _, query in post.requests] == ["orderStatus"]


def test_fetch_order_reads_the_fill_history_by_the_acked_oid_once_the_record_is_gone() -> None:
    # The venue drops order records by count and keeps fills for years, so an
    # acked order can answer unknownOid while its fill is still on the books
    # (ADR-0011 inv 2). The ack's oid keys the fills, and the ack time bounds
    # the read, less a minute for clock skew between us and the venue.
    post = FakeExchangeApi(
        {
            "orderStatus": {"status": "unknownOid"},
            "userFillsByTime": [
                fill_entry(oid=90, tid=555, px="43249.0", sz="1.0"),
                fill_entry(oid=91, tid=556, px="43250.0", sz="0.5"),
            ],
        }
    )
    acked_ms = 1_700_000_060_000
    acked = OrderRef(cloid=CLOID, symbol="BTC", venue_oid="91", acked_ts_ns=acked_ms * _NS_PER_MS)
    view = asyncio.run(fetch_view(post, acked))

    assert isinstance(view, VenueOrderView)
    assert view.status is None
    (fill,) = view.fills
    assert (fill.cloid, fill.trade_id, fill.quantity) == (CLOID, "556", Decimal("0.5"))
    (_, fills_query) = post.requests[1]
    assert fills_query == {
        "type": "userFillsByTime",
        "user": Account.from_key(TEST_SIGNING_KEY).address,
        "startTime": acked_ms - SKEW_ALLOWANCE_MS,
    }


def test_fetch_order_reads_the_whole_fill_history_when_the_ack_time_is_unknown() -> None:
    # A saga that never checkpointed as LIVE has an oid but no time to bound
    # the read with. The store backfills the time for any row that did, so
    # this is the one case left. The whole recent history is the only honest
    # window, so the read falls back to userFills (ADR-0011 inv 2).
    post = FakeExchangeApi(
        {
            "orderStatus": {"status": "unknownOid"},
            "userFills": [fill_entry(oid=91, tid=556, px="43250.0", sz="0.5")],
        }
    )
    acked = OrderRef(cloid=CLOID, symbol="BTC", venue_oid="91")
    view = asyncio.run(fetch_view(post, acked))

    assert isinstance(view, VenueOrderView)
    assert view.status is None
    (fill,) = view.fills
    assert fill.trade_id == "556"
    (_, fills_query) = post.requests[1]
    assert fills_query == {
        "type": "userFills",
        "user": Account.from_key(TEST_SIGNING_KEY).address,
    }


def test_fetch_order_reports_a_failed_send_when_the_read_itself_fails() -> None:
    # The connectivity guard (ADR-0011 inv 1): a timeout or transport error is
    # a failure — never an empty view, which would read as "no record" and let
    # recovery resend into an outage.
    #
    # `SEND_FAILED` specifically, and that is not decoration: no body arrived,
    # so the venue may be unreachable, and it is the one failure on which the
    # reconciler is entitled to stop reading the rest of its worklist rather
    # than pay a request timeout per order to learn the same thing (ADR-0049).
    #
    # And *named*, on the half where the read died. This freeze used to go out
    # silently — `fetch_order` swallowed the OSError with a bare `return None` —
    # which is the same quiet outage the unreadable-body branches beside it were
    # fixed for: an operator holding a frozen cycle and no event cannot tell a
    # dead venue from a healthy quiet one. The `request` label is what says which
    # half of the two-part read (ADR-0011's cross-check) failed, so it is pinned
    # per case rather than asserted as "something was named".
    for failure in (TimeoutError("venue timed out"), ConnectionError("connection refused")):
        with capture_events() as events:
            view = asyncio.run(fetch_view(FakeExchangeApi({"orderStatus": failure})))
        assert view is VenueReadFailure.SEND_FAILED
        failures = [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]
        assert failures and failures[0]["request"] == "orderStatus", failure

    # A failure on the *fills* half of the read poisons the whole view too.
    with capture_events() as events:
        view = asyncio.run(
            fetch_view(
                FakeExchangeApi(
                    {
                        "orderStatus": order_status_response(cloid=CLOID),
                        "userFillsByTime": ConnectionError("reset"),
                    }
                )
            )
        )
    assert view is VenueReadFailure.SEND_FAILED
    failures = [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]
    assert failures and failures[0]["request"] == "userFills"


def test_fetch_order_fails_when_the_fills_read_behind_a_dropped_record_fails() -> None:
    # The record is gone and the fill history is the only cross-check left.
    # If that read dies, the answer is the failure. An empty view here would
    # read as "never landed" and let the ghost gate reject a filled order
    # (ADR-0011 inv 1).
    acked = OrderRef(
        cloid=CLOID, symbol="BTC", venue_oid="91", acked_ts_ns=1_700_000_060_000 * 1_000_000
    )
    for failure, verdict in (
        (ConnectionError("reset"), VenueReadFailure.SEND_FAILED),
        ({"unexpected": 1}, VenueReadFailure.UNREADABLE_BODY),
        (UnreadableBody("https://venue/info", "{not json"), VenueReadFailure.UNREADABLE_BODY),
    ):
        post = FakeExchangeApi(
            {"orderStatus": {"status": "unknownOid"}, "userFillsByTime": failure}
        )
        with capture_events() as events:
            view = asyncio.run(fetch_view(post, acked))
        assert view is verdict, failure
        failures = [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]
        assert failures and failures[0]["request"] == "userFills"


def test_fetch_order_names_an_order_status_body_it_cannot_parse() -> None:
    # An orderStatus body outside the venue's two documented shapes — an order
    # record, or the positive `unknownOid` — is a failed read, and the adapter
    # already froze the reconciler on it. What it did not do is *say so*: the
    # freeze went out with no named event behind it, which is the quiet outage
    # inv 1 exists to prevent, and left a venue contract change looking exactly
    # like an ordinary quiet cycle.
    post = FakeExchangeApi({"orderStatus": {"status": "someNewEnvelope"}})

    with capture_events() as events:
        view = asyncio.run(fetch_view(post))

    # `UNREADABLE_BODY`, not the failed send beside it: the venue answered, and
    # answered promptly. Nothing about this body says anything about the next
    # order's, so the reconciler may skip this one and keep reading (ADR-0049).
    assert view is VenueReadFailure.UNREADABLE_BODY
    failures = [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]
    assert failures and failures[0]["request"] == "orderStatus"


def test_fetch_order_freezes_on_a_fills_body_it_cannot_parse() -> None:
    # A 200-OK fills body of the wrong shape is a failed read, not "no fills":
    # it must freeze the reconciler (None), the same as an unparseable
    # orderStatus — never a partial view that reads as an empty book (ADR-0011
    # inv 1) — and name the shape change for triage.
    post = FakeExchangeApi(
        {
            "orderStatus": order_status_response(cloid=CLOID, status="open"),
            "userFillsByTime": {"unexpected": 1},
        }
    )

    with capture_events() as events:
        view = asyncio.run(fetch_view(post))

    assert view is VenueReadFailure.UNREADABLE_BODY
    assert any(e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED for e in events)


@pytest.mark.parametrize("figure", ["NaN", "Infinity", "-Infinity"])
def test_fetch_order_freezes_on_a_non_finite_fill_figure(figure: str) -> None:
    # `Decimal("NaN")`/`Decimal("Infinity")` construct cleanly, so a non-finite
    # `sz`/`px` is the one unreadable fill figure that raises nothing on the way
    # in. It must freeze like any other unparseable body (ADR-0011 inv 1): a NaN
    # quantity poisons cum_qty by arithmetic and leaves its equality cross-check
    # permanently disagreeing, and it is durable once written — the store
    # round-trips "NaN" back into a Decimal("NaN") on recovery.
    for entry in (
        fill_entry(oid=91, tid=556, px=figure, sz="0.5"),
        fill_entry(oid=91, tid=556, px="43250.0", sz=figure),
    ):
        post = FakeExchangeApi(
            {
                "orderStatus": order_status_response(cloid=CLOID, status="filled", oid=91),
                "userFillsByTime": [entry],
            }
        )

        with capture_events() as events:
            view = asyncio.run(fetch_view(post))

        assert view is VenueReadFailure.UNREADABLE_BODY
        assert any(e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED for e in events)


@pytest.mark.parametrize("figure", [18.435, 93, 1e30, 43250.123456789012345])
def test_fetch_order_freezes_on_a_re_typed_fill_figure(figure: object) -> None:
    # The venue reports `px`/`sz` as decimal strings — first-party `userFills`
    # and the pinned SDK `Fill` TypedDict agree — so a JSON *number* is the venue
    # changing its contract, and inv 1 says a body we cannot read is a failed
    # read, never a partial truth. It cannot be coerced through either, and the
    # loss is not in our parse — `Decimal(str(x))` round-trips `0.002` exactly.
    # It is in `json.loads`: a JSON number is a `float` before this reader sees
    # it, so a reported `43250.123456789012345` arrives as `43250.12345678901`
    # and the reported scale is gone too. No longer exact (ADR-0029), and durable
    # the moment `_records.py` round-trips the fill it computed.
    for entry in (
        fill_entry(oid=91, tid=556, px=figure, sz="0.5"),
        fill_entry(oid=91, tid=556, px="43250.0", sz=figure),
    ):
        post = FakeExchangeApi(
            {
                "orderStatus": order_status_response(cloid=CLOID, status="filled", oid=91),
                "userFillsByTime": [entry],
            }
        )

        with capture_events() as events:
            view = asyncio.run(fetch_view(post))

        assert view is VenueReadFailure.UNREADABLE_BODY
        assert any(e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED for e in events)


@pytest.mark.parametrize(
    ("venue_status", "state"),
    [
        ("open", OrderState.LIVE),
        ("canceled", OrderState.CANCELLED),
        ("marginCanceled", OrderState.CANCELLED),
        ("scheduledCancel", OrderState.CANCELLED),
        ("minTradeNtlRejected", OrderState.REJECTED),
        ("badAloPxRejected", OrderState.REJECTED),
    ],
)
def test_fetch_order_maps_the_venue_status_taxonomy_by_suffix(
    venue_status: str, state: OrderState
) -> None:
    post = FakeExchangeApi(
        {
            "orderStatus": order_status_response(cloid=CLOID, status=venue_status),
            "userFillsByTime": [],
        }
    )
    view = asyncio.run(fetch_view(post))

    assert isinstance(view, VenueOrderView) and view.status is not None
    assert view.status.status is state


def test_fetch_order_treats_a_status_it_cannot_map_as_a_named_failed_read() -> None:
    # A venue status outside the known taxonomy (say, a trigger state v1 never
    # places) must freeze the reconciler, not get misclassified as venue truth —
    # and must name which status did it. This body parses perfectly; the freeze
    # comes from a *value* the saga vocabulary has no term for, so the venue
    # string is the whole of the triage, and an unnamed freeze leaves an operator
    # with a stalled cycle and nowhere to look.
    with capture_events() as events:
        view = asyncio.run(
            fetch_view(
                FakeExchangeApi(
                    {"orderStatus": order_status_response(cloid=CLOID, status="triggered")}
                )
            )
        )

    # The unreadable body, not the failed send: this is issue #236's own case at
    # the venue grain, and the venue's stored status string does not change, so
    # every later pass reads it identically. Answering it as an outage is what
    # let one order freeze every order behind it, forever.
    assert view is VenueReadFailure.UNREADABLE_BODY
    failures = [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]
    assert failures and failures[0]["request"] == "orderStatus"
    assert "triggered" in str(failures[0]["error"])


@pytest.mark.parametrize(
    ("failure", "refusal"),
    [
        (ConnectionError("connection refused"), OrderRefusal.SEND_FAILED),
        (IpRateLimited("429 from the venue"), OrderRefusal.RATE_LIMITED_IP),
    ],
)
def test_a_send_failure_on_place_reports_only_its_kind_and_does_not_raise(
    failure: Exception, refusal: OrderRefusal
) -> None:
    # The send window's truth is unknown, since the order may have landed. So
    # the only report is a refusal, which moves no saga. Reconcile-by-cloid
    # resolves the order (ADR-0008 rule 2). Flatten reads the kind to pick
    # its wait (ADR-0056). The failure is named for triage, never a fault.
    post = FakeExchangeApi({"order": failure})

    with capture_events() as events:
        reports = asyncio.run(
            place_and_collect_reports(post, limit_order(Side.BUY, "0.5", "42000"))
        )

    (report,) = reports
    assert isinstance(report, OrderRefusedReport)
    assert (report.cloid, report.symbol, report.refusal) == (CLOID, "BTC", refusal)
    assert any(e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED for e in events)


def test_a_resting_status_the_adapter_cannot_read_names_it_instead_of_faulting() -> None:
    # The write path carried the read path's hole. `status["resting"]["oid"]`
    # sat inside a `try` catching only `OSError`, so a 200-OK body of the wrong
    # shape raised a `KeyError` straight out of `place` — and nothing downstream
    # catches it: `execution.py` awaits the send unguarded, so it reaches the
    # runner's TaskGroup and takes the whole engine to FAULTED and exit 1 over
    # one unreadable field. An unreadable body is a failed read wherever it is
    # read (inv 1); on the write path that verdict is no report and
    # reconcile-by-cloid as the backstop, exactly as a dead transport gets.
    post = FakeExchangeApi(
        {
            "order": {
                "status": "ok",
                "response": {"type": "order", "data": {"statuses": [{"resting": {}}]}},
            }
        }
    )

    with capture_events() as events:
        reports = asyncio.run(
            place_and_collect_reports(post, limit_order(Side.BUY, "0.5", "42000"))
        )

    assert reports == []
    failures = [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]
    assert failures and failures[0]["request"] == "place"


@pytest.mark.parametrize(
    "filled",
    [
        {"totalSz": "0.5", "avgPx": "43250.0"},  # no oid to fetch the fills by
        {"totalSz": "0.5", "avgPx": "43250.0", "oid": "n/a"},  # an oid that is not one
    ],
)
def test_a_filled_status_whose_oid_is_unreadable_names_it_instead_of_faulting(
    filled: dict,
) -> None:
    # The `filled` branch's `int(status["filled"]["oid"])` is the second
    # dereference the OSError-only guard left exposed, and it is the worse of
    # the two: this order *executed*, so faulting here kills the engine holding
    # a position it has not recorded. No report is still the right answer — the
    # placement response carries no trade ids, so there is nothing to emit
    # without the fills read this oid is the key to — but the engine has to
    # survive to let reconciliation heal the fills (ADR-0011).
    post = FakeExchangeApi(
        {
            "order": {
                "status": "ok",
                "response": {"type": "order", "data": {"statuses": [{"filled": filled}]}},
            }
        }
    )

    with capture_events() as events:
        reports = asyncio.run(place_and_collect_reports(post, market_order(Side.BUY, "0.5")))

    assert reports == []
    failures = [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]
    assert failures and failures[0]["request"] == "place"


@pytest.mark.parametrize(
    "body",
    [
        # An envelope that is neither the documented `ok` nor the documented
        # `err`: `_action_outcome` used to fail fast on this by raising.
        {"status": "ok", "response": {"type": "order", "data": {}}},
        # The envelope parses, but the adjudication inside it is not one of the
        # three the adapter knows (`resting`, `error`, `filled`).
        {"status": "ok", "response": {"type": "order", "data": {"statuses": [{"queued": {}}]}}},
        # A `resting` answer whose oid is not a number. The saga would keep it
        # as its venue oid, and reconcile reads the fill history by `int()` of
        # it once the record is gone. Refused at the read, like `filled` is.
        {
            "status": "ok",
            "response": {
                "type": "order",
                "data": {"statuses": [{"resting": {"oid": "not-a-number"}}]},
            },
        },
    ],
)
def test_a_placement_adjudication_the_adapter_cannot_read_is_named_not_silent(body: dict) -> None:
    # Two failure modes that were opposites and are now one answer. The
    # unrecognized *envelope* raised a ValueError out of `place` and faulted the
    # engine — deliberately, per `_action_outcome`, but an unreadable body is a
    # failed read wherever it is read (inv 1), and the write path has the same
    # backstop the read path does. The unrecognized *status entry* did the
    # reverse and was worse: it fell through every branch and returned, emitting
    # nothing at all, so a venue that started adjudicating a fourth way would
    # leave orders silently unreported with no trace anywhere.
    post = FakeExchangeApi({"order": body})

    with capture_events() as events:
        reports = asyncio.run(
            place_and_collect_reports(post, limit_order(Side.BUY, "0.5", "42000"))
        )

    assert reports == []
    failures = [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]
    assert failures and failures[0]["request"] == "place"


def test_an_unreadable_placement_body_is_named_with_the_body_it_could_not_read() -> None:
    # The read path quotes what it choked on — key set first, since that is what
    # identifies a venue contract change — and the write path must not be the
    # one place that names a failed read without saying what failed. An
    # unreadable adjudication repeats on every placement for as long as the
    # contract stays broken, so an operator holding only `ValueError()` has
    # nothing to act on.
    post = FakeExchangeApi(
        {"order": {"status": "ok", "response": {"type": "order", "data": {"statuses": [{}]}}}}
    )

    with capture_events() as events:
        asyncio.run(place_and_collect_reports(post, limit_order(Side.BUY, "0.5", "42000")))

    (failed,) = [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]
    assert "keys=['status', 'response']" in str(failed["error"])


def test_a_placement_answer_that_is_not_json_is_an_unreadable_body_quoting_the_text() -> None:
    # The venue answered, so the order may have landed and no refusal goes out.
    # Reconcile-by-cloid resolves it, as for any unreadable placement body.
    # Before, the decode error escaped the read and faulted the run.
    post = FakeExchangeApi({"order": UnreadableBody("https://venue/exchange", "{not json")})

    with capture_events() as events:
        reports = asyncio.run(
            place_and_collect_reports(post, limit_order(Side.BUY, "0.5", "42000"))
        )

    assert reports == []
    (failed,) = [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]
    assert failed["request"] == "place"
    assert "{not json" in str(failed["error"])


def test_a_plain_value_error_from_the_placement_send_faults_the_run() -> None:
    # The read catches UnreadableBody by name, not ValueError. The send also
    # signs, so a ValueError there is a bug in this process. Read as a venue
    # failure, it would leave the order to reconcile and the run would go on.
    post = FakeExchangeApi({"order": ValueError("a signing bug")})

    with capture_events() as events:
        with pytest.raises(ValueError, match="a signing bug"):
            asyncio.run(place_and_collect_reports(post, limit_order(Side.BUY, "0.5", "42000")))

    assert not [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]


class _HandlerFailure(ValueError):
    """A bug anywhere downstream of a published venue fact.

    Deliberately a ``ValueError``: an engine bug does not get to pick an
    exception type outside the venue's ``UNREADABLE`` vocabulary, and one that
    lands inside it is the whole point — a stand-in that raised something else
    would pass against a guard that swallows the real thing.
    """


@pytest.mark.parametrize(
    "raised",
    [
        ValueError("a saga bug"),
        KeyError("a missing key"),
        TypeError("a bad type"),
        InvalidOperation("a decimal that blew up"),
    ],
    ids=["ValueError", "KeyError", "TypeError", "InvalidOperation"],
)
def test_a_handler_failure_on_the_placement_publish_is_not_an_unreadable_body(
    raised: Exception,
) -> None:
    """A subscriber's exception is an engine fault, never a venue read failure.

    The write guard catches ``UNREADABLE`` around a coroutine that both *reads*
    the venue's adjudication and *publishes* it — and ``InMemoryBus.publish``
    dispatches subscribers inline and re-raises, so the guard spans the whole
    cascade the report sets off: the saga, the checkpoint, the portfolio fold.
    Every member of ``UNREADABLE`` is a shape an engine bug takes too
    (``InvalidOperation`` out of a ``Decimal`` comparison being the likeliest),
    so each was caught by the *venue adapter*, named against a response that had
    parsed cleanly, and survived — flatly against ``runner.py``'s guarantee that
    a raw handler's exception reaches the ``TaskGroup`` and faults the engine
    (ADR-0024).

    ``read`` splits its send from a **pure** ``normalize`` for exactly this
    reason (ADR-0048 §4). The write path took the vocabulary without the split.
    """

    async def main() -> None:
        bus = InMemoryBus()

        async def blows_up(report: ExecutionReport) -> None:
            raise raised

        bus.subscribe(ExecutionReport, blows_up)
        exchange = make_exchange(
            FakeExchangeApi({"order": resting_response(oid=77)}), bus=bus, clock=ManualClock()
        )
        await exchange.place(limit_order(Side.BUY, "0.5", "42000"))

    with capture_events() as events:
        with pytest.raises(type(raised)):
            asyncio.run(main())

    # And it is not *also* mislabelled on the way out: naming a clean body as
    # unreadable would point triage at the venue for a bug in this process.
    assert not [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]


def test_a_handler_failure_on_the_cancel_publish_is_not_an_unreadable_body() -> None:
    # The same hole on the other write verb, guarded by the same tuple.
    async def main() -> None:
        bus = InMemoryBus()

        async def blows_up(report: OrderStatusReport) -> None:
            if report.status is OrderState.CANCELLED:
                raise _HandlerFailure("downstream of the cancel report")

        bus.subscribe(OrderStatusReport, blows_up)
        exchange = make_exchange(
            FakeExchangeApi(
                {"order": resting_response(oid=77), "cancelByCloid": cancel_success_response()}
            ),
            bus=bus,
            clock=ManualClock(),
        )
        await exchange.place(limit_order(Side.BUY, "0.5", "42000"))
        await exchange.cancel([UNACKED_REF])

    with capture_events() as events:
        with pytest.raises(_HandlerFailure):
            asyncio.run(main())

    assert not [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]


def test_a_transport_failure_on_cancel_emits_no_report_and_does_not_raise() -> None:
    async def main() -> None:
        post = FakeExchangeApi(
            {"order": resting_response(oid=77), "cancelByCloid": TimeoutError("venue timed out")}
        )
        exchange = make_exchange(post, bus=InMemoryBus(), clock=ManualClock())
        await exchange.place(limit_order(Side.BUY, "0.5", "42000"))
        await exchange.cancel([UNACKED_REF])

    with capture_events() as events:
        asyncio.run(main())

    # The cancel_requested marker is already durable (ADR-0026); reconciliation
    # resolves an ack-lost cancel, so the adapter only names the failure.
    assert any(e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED for e in events)


def action_error_response(message: str) -> dict:
    """The venue's action-level refusal envelope: the whole order/cancel action
    was rejected before adjudication (bad nonce/signature, an action rate-limit),
    at HTTP 200 — distinct from a per-order ``error`` status inside ``statuses``."""
    return {"status": "err", "response": message}


def test_a_top_level_action_error_on_place_reports_only_a_refusal_and_names_it() -> None:
    # A top-level `err` envelope means the order never entered the book (the send
    # was refused, not adjudicated) — so the adapter emits no terminal REJECTED
    # (which would wrongly kill a resendable order on a transient nonce/rate
    # error), names the refusal, and lets reconcile-by-cloid resolve. It must not
    # fault the engine by raising an "unrecognized response" ValueError (R001).
    post = FakeExchangeApi({"order": action_error_response("Invalid nonce")})

    with capture_events() as events:
        reports = asyncio.run(
            place_and_collect_reports(post, limit_order(Side.BUY, "0.5", "42000"))
        )

    (report,) = reports
    assert isinstance(report, OrderRefusedReport)
    assert (report.cloid, report.symbol, report.refusal) == (CLOID, "BTC", OrderRefusal.REFUSED)
    rejected = [e for e in events if e["event"] == NamedEvent.EXCHANGE_ACTION_REJECTED]
    assert rejected and rejected[0]["reason"] == "Invalid nonce"


# The venue's own words, from a testnet probe
# (docs/research/hyperliquid-rate-limit-window-probe.md).
ADDRESS_LIMIT = (
    "Too many cumulative requests sent (97460 > 97456) for cumulative volume traded"
    " $87457.46. Place taker orders to free up 1 request per USDC traded."
)


def test_a_place_over_the_address_limit_reports_the_refusal_kind() -> None:
    # Flatten waits out a rate limit and counts it as no dry attempt (ADR-0056).
    # So the engine must learn the kind from the adapter, never from venue text.
    post = FakeExchangeApi({"order": action_error_response(ADDRESS_LIMIT)})

    reports = asyncio.run(place_and_collect_reports(post, limit_order(Side.BUY, "0.5", "42000")))

    (report,) = reports
    assert isinstance(report, OrderRefusedReport)
    assert (report.cloid, report.symbol) == (CLOID, "BTC")
    assert report.refusal is OrderRefusal.RATE_LIMITED_ADDRESS


def test_a_top_level_action_error_on_cancel_emits_no_report_and_names_it() -> None:
    # A refused cancel action (bad nonce/signature/rate-limit) is a benign named
    # no-op: the cancel_requested marker is already durable (ADR-0026), so
    # reconciliation resolves it. It must not raise — no engine fault (R001).
    async def main() -> tuple[list[ExecutionReport], list[str]]:
        bus = InMemoryBus()
        post = FakeExchangeApi(
            {
                "order": resting_response(oid=77),
                "cancelByCloid": action_error_response("Invalid nonce"),
            }
        )
        exchange = make_exchange(post, bus=bus, clock=ManualClock())
        reports: list[ExecutionReport] = []

        async def collect(report: ExecutionReport) -> None:
            reports.append(report)

        bus.subscribe(ExecutionReport, collect)
        await exchange.place(limit_order(Side.BUY, "0.5", "42000"))
        with capture_events() as events:
            await exchange.cancel([UNACKED_REF])
        reasons = [
            str(e["reason"]) for e in events if e["event"] == NamedEvent.EXCHANGE_ACTION_REJECTED
        ]
        return reports, reasons

    reports, reasons = asyncio.run(main())
    # Only the LIVE from placement — the refused cancel adds no CANCELLED.
    (live,) = reports
    assert isinstance(live, OrderStatusReport) and live.status is OrderState.LIVE
    assert reasons == ["Invalid nonce"]


def test_a_cancel_adjudication_the_adapter_cannot_read_is_a_named_no_op() -> None:
    # The same hole on the cancel verb, where faulting costs the most for the
    # least: the durable `cancel_requested` marker is written before the send
    # (ADR-0026), so an unanswered cancel is already reconciliation's to resolve.
    # Killing the engine over the *shape* of the answer discards a run that was
    # covered either way.
    async def main() -> tuple[list[ExecutionReport], list[str]]:
        bus = InMemoryBus()
        post = FakeExchangeApi(
            {
                "order": resting_response(oid=77),
                "cancelByCloid": {"status": "ok", "response": {"type": "cancel", "data": {}}},
            }
        )
        exchange = make_exchange(post, bus=bus, clock=ManualClock())
        reports: list[ExecutionReport] = []

        async def collect(report: ExecutionReport) -> None:
            reports.append(report)

        bus.subscribe(ExecutionReport, collect)
        await exchange.place(limit_order(Side.BUY, "0.5", "42000"))
        with capture_events() as events:
            await exchange.cancel([UNACKED_REF])
        failed = [
            str(e["request"]) for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED
        ]
        return reports, failed

    reports, failed = asyncio.run(main())

    # Only the LIVE from placement: an unreadable adjudication proves nothing
    # about the cancel, so it must not manufacture a CANCELLED either.
    (live,) = reports
    assert isinstance(live, OrderStatusReport) and live.status is OrderState.LIVE
    assert failed == ["cancel"]


def test_a_per_cancel_error_status_is_a_silent_benign_no_op() -> None:
    # The one adjudication branch on either write verb that is *correctly*
    # silent, pinned so it stays distinguishable from the one that was silent by
    # accident. A per-cancel error means the order is already gone — filled,
    # cancelled, or never landed — which is positive venue truth, not an
    # unreadable body: nothing to name, and nothing to emit, since the venue's
    # real state arrives as its own report or through reconciliation (ADR-0026).
    #
    # Its twin on `place` fell through every branch and reported nothing at all,
    # which read identically from the outside and was a defect (ADR-0048 §4).
    # Only a test that fixes which of the two this is keeps them apart.
    async def main() -> tuple[list[ExecutionReport], list[str]]:
        bus = InMemoryBus()
        post = FakeExchangeApi(
            {
                "order": resting_response(oid=77),
                "cancelByCloid": {
                    "status": "ok",
                    "response": {
                        "type": "cancel",
                        "data": {"statuses": [{"error": "Order was never placed"}]},
                    },
                },
            }
        )
        exchange = make_exchange(post, bus=bus, clock=ManualClock())
        reports: list[ExecutionReport] = []

        async def collect(report: ExecutionReport) -> None:
            reports.append(report)

        bus.subscribe(ExecutionReport, collect)
        await exchange.place(limit_order(Side.BUY, "0.5", "42000"))
        with capture_events() as events:
            await exchange.cancel([UNACKED_REF])
        return reports, [str(e["event"]) for e in events]

    reports, named = asyncio.run(main())

    # No CANCELLED — the adapter never adjudicates a cancel the venue refused.
    (live,) = reports
    assert isinstance(live, OrderStatusReport) and live.status is OrderState.LIVE
    # And silent: neither a failed read nor a rejected action, because it is
    # neither. A name here would page an operator for the ordinary race between
    # a cancel and a fill.
    assert named == []


def test_a_cancel_status_outside_the_venue_vocabulary_is_a_failed_read_not_already_gone() -> None:
    # The boundary of the silence above. `ALREADY_GONE` is a claim — the venue
    # says this order is filled, cancelled, or never landed — and the venue makes
    # it one way: a per-cancel `{"error": ...}`. Reading it as "anything that is
    # not the string `success`" would fold a status the venue has never sent into
    # a positive verdict, so a cancel-side contract change would land as the
    # ordinary cancel/fill race and go out silent (ADR-0048 §4).
    #
    # That is the exact defect the place verb was fixed for, and the argument in
    # `_placement_adjudication` is the same one here: a venue that started
    # adjudicating a fourth way would leave orders unreported with nothing
    # recording that it had. An unreadable body is the honest verdict, and the
    # backstop is unchanged — the durable `cancel_requested` marker (ADR-0026)
    # leaves the order to reconciliation either way.
    async def main() -> tuple[list[ExecutionReport], list[str]]:
        bus = InMemoryBus()
        post = FakeExchangeApi(
            {
                "order": resting_response(oid=77),
                "cancelByCloid": {
                    "status": "ok",
                    "response": {"type": "cancel", "data": {"statuses": ["queued"]}},
                },
            }
        )
        exchange = make_exchange(post, bus=bus, clock=ManualClock())
        reports: list[ExecutionReport] = []

        async def collect(report: ExecutionReport) -> None:
            reports.append(report)

        bus.subscribe(ExecutionReport, collect)
        await exchange.place(limit_order(Side.BUY, "0.5", "42000"))
        with capture_events() as events:
            await exchange.cancel([UNACKED_REF])
        failed = [
            str(e["request"]) for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED
        ]
        return reports, failed

    reports, failed = asyncio.run(main())

    # Only the LIVE from placement: a status we cannot read proves nothing about
    # the cancel, so it manufactures no CANCELLED — the same verdict as a body
    # the adapter cannot parse at all, because that is what this is.
    (live,) = reports
    assert isinstance(live, OrderStatusReport) and live.status is OrderState.LIVE
    # Named, unlike its already-gone neighbour: the operator's only signal that
    # the venue's cancel vocabulary moved. The status itself rides along, since
    # on a body that parsed cleanly the unrecognized value is the whole triage.
    assert failed == ["cancel"]


def test_placements_within_one_millisecond_get_strictly_increasing_nonces() -> None:
    # Hyperliquid requires per-address nonces to be strictly increasing; the ms
    # truncation of the wall clock would collide on two sends inside one
    # millisecond, so the adapter advances a monotonic floor (R002). ManualClock
    # never ticks, so both sends read the same ms — the second must still exceed
    # the first.
    async def main() -> FakeExchangeApi:
        post = FakeExchangeApi({"order": resting_response(oid=77)})
        exchange = make_exchange(
            post, bus=InMemoryBus(), clock=ManualClock(start_ns=42 * _NS_PER_MS)
        )
        await exchange.place(limit_order(Side.BUY, "0.5", "42000"))
        await exchange.place(limit_order(Side.SELL, "0.5", "42000"))
        return post

    post = asyncio.run(main())
    first_nonce = post.requests[0][1]["nonce"]
    second_nonce = post.requests[1][1]["nonce"]
    assert first_nonce == 42  # the clock's ms, unchanged
    assert second_nonce > first_nonce


def test_the_venue_link_is_released_without_a_start_having_run() -> None:
    """The faulted teardown walks the same ordered membership as the graceful
    one, so ``stop()`` is reached after a ``start()`` that refused — and after
    one that never ran, an earlier step having faulted first. Releasing an
    adapter that never connected must not reach the venue, and must not raise:
    a break here would be recorded as a stop-hook failure and would cost the
    steps behind it (ADR-0020/0024).

    Driven **twice in the one shutdown**, which is the other way to read the
    same membership: a graceful step that raises *behind* the venue release
    faults the run and the best-effort pass re-walks it from the top, so the
    second call must be a no-op rather than a failure (the runner's half is
    ``test_a_graceful_teardown_that_breaks_releases_the_venue_a_second_time``,
    asserted there on a double and here on the adapter). The fake still routes
    nothing, so neither release may reach the venue."""
    post = FakeExchangeApi({})
    exchange = make_exchange(post, bus=InMemoryBus(), clock=ManualClock())

    async def scenario() -> None:
        await exchange.stop()  # no start() ever ran
        await exchange.stop()  # and again: the faulted pass re-walks the membership

    asyncio.run(scenario())

    assert post.requests == []


def test_the_released_venue_link_still_answers_a_place_and_a_cancel() -> None:
    """Ahead of the bus drain is not ahead of the last caller. ``stop()`` runs
    before the drain, but the drain dispatches the cascade it is waiting on and
    the strategies are still subscribed behind it, so a ``Signal`` can still
    reach the ``ExecutionManager`` and land here as a ``place`` on a released
    adapter. Both order verbs must stay **answerable** across the release —
    never hanging, because the drain is blocked on the cascade they are in.

    ``asyncio.wait_for`` is the "never hanging" half stated as an assertion: an
    unbounded call would hang the suite rather than fail it.

    This adapter holds no connection of its own — every request is scoped to the
    call that makes it — so the release takes nothing away and both verbs reach
    the venue exactly as before. The fake routes only what these two ask for, so
    a released adapter that started sending something *else* fails loudly."""

    async def main() -> tuple[FakeExchangeApi, list[ExecutionReport]]:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=1_700_000_001_000 * _NS_PER_MS)
        post = FakeExchangeApi(
            {
                # The boot gate ``start()`` runs first (ADR-0046 §3), answered
                # with a supported mode so this test reaches the release it is
                # actually about.
                "userAbstraction": "disabled",
                "order": resting_response(oid=77),
                "cancelByCloid": cancel_success_response(),
            }
        )
        exchange = make_exchange(post, bus=bus, clock=clock)
        reports: list[ExecutionReport] = []

        async def collect(report: ExecutionReport) -> None:
            reports.append(report)

        bus.subscribe(ExecutionReport, collect)
        await exchange.start()
        await exchange.stop()
        # Behind the release, inside the drain the runner has not reached yet.
        await asyncio.wait_for(exchange.place(limit_order(Side.BUY, "0.5", "42000")), timeout=5)
        await asyncio.wait_for(exchange.cancel([UNACKED_REF]), timeout=5)
        return post, reports

    post, reports = asyncio.run(main())

    # The boot read, then both order verbs *behind* the release: what the
    # release took away is nothing, which is the claim.
    assert [request_type(url, payload) for (url, payload) in post.requests] == [
        "userAbstraction",
        "order",
        "cancelByCloid",
    ]
    _live, cancelled = reports
    assert isinstance(cancelled, OrderStatusReport)
    assert cancelled.status is OrderState.CANCELLED
    assert cancelled.cloid == CLOID


def test_the_hyperliquid_venue_satisfies_the_exchange_seam() -> None:
    """Conformance asserted at the adapter, as both bus adapters assert theirs
    (``tests/adapters/bus/``). ``Exchange`` is ``runtime_checkable``, so this is
    a member-presence check: the seam cannot grow a member that leaves this
    adapter behind without failing here. What it cannot see — a member this
    adapter implements but no test asserts — is ``_SEAM_CLAIMS`` below."""
    exchange = make_exchange(FakeExchangeApi({}), bus=InMemoryBus(), clock=ManualClock())

    assert isinstance(exchange, Exchange)


def test_open_orders_lists_engine_and_hand_placed_orders_with_their_oids() -> None:
    # Shaped like the testnet capture in
    # docs/research/hyperliquid-reduce-only-cancel-market-probes.md, P1 and P5.
    post = FakeExchangeApi(
        {
            "frontendOpenOrders": [
                {
                    "coin": "BTC",
                    "side": "B",
                    "limitPx": "40000.0",
                    "sz": "0.01",
                    "oid": 901,
                    "reduceOnly": False,
                    "orderType": "Limit",
                    "origSz": "0.01",
                    "tif": "Gtc",
                    "cloid": CLOID,
                },
                {
                    "coin": "BTC",
                    "side": "A",
                    "limitPx": "50000.0",
                    "sz": "0.02",
                    "oid": 902,
                    "reduceOnly": False,
                    "orderType": "Limit",
                    "origSz": "0.02",
                    "tif": "Gtc",
                    "cloid": None,
                },
            ]
        }
    )
    exchange = make_exchange(post, bus=InMemoryBus(), clock=ManualClock())

    orders = asyncio.run(exchange.fetch_open_orders())

    # The hand-placed order comes back as the ref its cancel needs. So no
    # listed order can lack both keys.
    assert orders == [
        VenueOpenOrder(symbol="BTC", cloid=CLOID, venue_oid="901"),
        ExternalOrderRef(symbol="BTC", venue_oid="902"),
    ]
    [(_, query)] = post.requests
    assert query["user"] == Account.from_key(TEST_SIGNING_KEY).address


def test_open_orders_leaves_out_spot_orders_and_names_each_one() -> None:
    # The read on the first perp dex also lists spot orders (info endpoint,
    # the ``dex`` parameter). A spot order is outside a perp engine's scope, and
    # its coin has no perp asset index for the cancel to address.
    post = FakeExchangeApi(
        {
            "frontendOpenOrders": [
                {"coin": "BTC", "oid": 902, "cloid": None},
                {"coin": "@107", "oid": 903, "cloid": None},
                {"coin": "PURR/USDC", "oid": 904, "cloid": None},
            ]
        }
    )
    exchange = make_exchange(post, bus=InMemoryBus(), clock=ManualClock())

    with capture_events() as logs:
        orders = asyncio.run(exchange.fetch_open_orders())

    assert orders == [ExternalOrderRef(symbol="BTC", venue_oid="902")]
    skipped = [
        (log["coin"], log["oid"])
        for log in logs
        if log["event"] == NamedEvent.EXCHANGE_SPOT_ORDER_SKIPPED.value
    ]
    assert skipped == [("@107", "903"), ("PURR/USDC", "904")]


def test_open_orders_with_a_perp_coin_the_universe_lacks_is_an_unreadable_body() -> None:
    # Not spot, and not a perp the cancel can address. Failing the read stops
    # the exit run cleanly. A guess here could leave a real order resting.
    post = FakeExchangeApi(
        {
            "frontendOpenOrders": [
                {"coin": "BTC", "oid": 902, "cloid": None},
                {"coin": "ETH", "oid": 905, "cloid": None},
            ]
        }
    )
    exchange = make_exchange(post, bus=InMemoryBus(), clock=ManualClock())

    assert asyncio.run(exchange.fetch_open_orders()) is VenueReadFailure.UNREADABLE_BODY


def test_an_open_orders_read_that_hits_the_ip_rate_limit_says_so_and_nothing_more() -> None:
    post = FakeExchangeApi({"frontendOpenOrders": IpRateLimited("429 from the venue")})
    exchange = make_exchange(post, bus=InMemoryBus(), clock=ManualClock())

    # The engine gets the kind of failure. The venue text stays in the adapter.
    assert asyncio.run(exchange.fetch_open_orders()) is VenueReadFailure.RATE_LIMITED_IP


def test_the_venue_hands_out_the_meta_sourced_specs_by_copy() -> None:
    """The specs the composition root wires into the venue-agnostic guard come
    from the venue itself (ADR-0031): the adapter is the one component that
    knows what the meta endpoint said. Handed out as a copy — the universe is
    read once at startup and must not be mutable through a caller that only
    asked to read it, which is what would let a guard and an adapter disagree
    about the same symbol's tick grid."""
    exchange = make_exchange(FakeExchangeApi({}), bus=InMemoryBus(), clock=ManualClock())

    specs = exchange.instrument_specs()

    assert specs == {"BTC": BTC_SPEC}
    assert specs is not UNIVERSE.specs


# Which test claims each ``Exchange`` member for *this* adapter. The gate below
# asserts it against the Protocol itself, so it cannot quietly fall behind. Two
# claims live in the sibling module that owns their subject rather than here —
# the gate reads the whole suite directory, not this file.
_SEAM_CLAIMS = {
    # test_preflight.py — the module that owns what start() now proves.
    "start": "test_a_pooled_account_mode_refuses_to_start_with_the_operator_s_remediation",
    # test_funding.py — the module that owns what the supervised half now runs.
    "run": "test_the_live_adapter_publishes_the_venue_s_payments_on_the_bus",
    "stop": "test_the_venue_link_is_released_without_a_start_having_run",
    "place": "test_market_buy_places_an_aggressive_ioc_limit_at_the_bounded_price",
    "cancel": "test_cancel_sends_a_signed_cancel_by_cloid_and_reports_cancelled",
    "fetch_order": "test_fetch_order_bundles_the_venue_status_and_fills_into_one_view",
    "fetch_open_orders": "test_open_orders_lists_engine_and_hand_placed_orders_with_their_oids",
    "fetch_positions": "test_positions_read_the_signed_size_of_every_coin_the_account_holds",
    # test_account.py — the module that owns what clearinghouseState means.
    "fetch_account_state": "test_a_recorded_cross_snapshot_normalizes_to_the_measured_account_figures",
    # test_preflight.py — the module that owns the mode allowlist on both paths.
    "verify_account_mode": (
        "test_an_in_flight_mode_the_gate_would_have_refused_is_a_verdict_not_a_refusal"
    ),
    # test_account.py — the module that owns what qualifies an account id.
    "account_spec": "test_the_account_id_is_qualified_by_venue_network_and_address",
    "instrument_specs": "test_the_venue_hands_out_the_meta_sourced_specs_by_copy",
}


def test_every_exchange_member_carries_a_claim_in_the_hyperliquid_suite() -> None:
    """The completeness gate the ``isinstance`` check above cannot be — the live
    arm of the same gate the paper suite runs.

    It earned its place immediately: ``instrument_specs()`` was on this adapter
    with no test of its own, reached only sideways through ``build_engine``'s
    wiring, and the gate is what named the omission."""
    assert_every_member_is_claimed(Exchange, _SEAM_CLAIMS, suite=Path(__file__).parent)
