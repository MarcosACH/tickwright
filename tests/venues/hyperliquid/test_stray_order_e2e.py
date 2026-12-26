"""A venue order that rests under a terminal saga, end to end (issue #642).

The real ``Reconciler`` and ``ExecutionManager`` against the real
``HyperliquidExchange``, with only the HTTP transport fake.

A client timeout does not prove the venue never got the place request. So the
venue can accept an order after the in-flight budget resolved its saga
``FAILED``. Before this slice nothing looked at that order again. Now the
open-order cycle finds it and cancels it, and the saga stays terminal
(ADR-0063).
"""

import asyncio
from decimal import Decimal
from typing import Any

import pytest
from hyperliquid_fakes import (
    TEST_SIGNING_KEY,
    FakeExchangeApi,
    answers_in_turn,
    fill_entry,
    order_status_response,
    request_type,
)
from ledgers import checkpointer
from pydantic import SecretStr

from tickwright.adapters.bus import InMemoryBus
from tickwright.adapters.clock import ManualClock
from tickwright.adapters.store import SQLiteStore
from tickwright.domain import (
    ExecutionReport,
    InstrumentSpec,
    Order,
    OrderState,
    OrderStatusReport,
    OrderType,
    PlaceSignal,
    Side,
    TimeInForce,
    VenueReadUnresolvable,
    derive_cloid,
)
from tickwright.engine.execution import ExecutionManager
from tickwright.engine.marks import LatestMarks
from tickwright.engine.reconcile import PassResult, ReconcileConfig, Reconciler
from tickwright.observability.testing import capture_events
from tickwright.venues.hyperliquid import (
    HyperliquidConfig,
    HyperliquidExchange,
    HyperliquidUniverse,
)
from tickwright.venues.hyperliquid.transport import IpRateLimited

BTC_SPEC = InstrumentSpec(
    symbol="BTC",
    sz_decimals=5,
    max_decimals=6,
    min_notional=Decimal("10"),
    max_sig_figs=5,
)

SENT_MS = 1_700_000_060_000
LANDED_MS = SENT_MS + 15_300
"""When the venue accepted the order: after the in-flight budget gave up (#640)."""

STRAY_OID = 77


def _signal() -> PlaceSignal:
    return PlaceSignal(
        ts_event=SENT_MS * 1_000_000,
        ts_init=SENT_MS * 1_000_000,
        strategy_id="live",
        symbol="BTC",
        seq=1,
        side=Side.BUY,
        quantity=Decimal("0.5"),
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.GTC,
        price=Decimal("42000"),
    )


def _make_exchange(
    post: FakeExchangeApi, bus: InMemoryBus, clock: ManualClock
) -> HyperliquidExchange:
    return HyperliquidExchange(
        config=HyperliquidConfig(
            testnet=True, symbols=["BTC"], signing_key=SecretStr(TEST_SIGNING_KEY)
        ),
        bus=bus,
        clock=clock,
        marks=LatestMarks(),
        universe=HyperliquidUniverse(specs={"BTC": BTC_SPEC}, asset_indices={"BTC": 3}),
        post=post,
        startup_timeout_seconds=60.0,
        cut_part_wait_seconds=30.0,
    )


def test_an_order_the_venue_accepts_after_the_saga_failed_is_cancelled() -> None:
    cloid = derive_cloid(_signal().signal_id)

    async def main() -> tuple[SQLiteStore, FakeExchangeApi, PassResult]:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=SENT_MS * 1_000_000)
        config = ReconcileConfig()
        post = FakeExchangeApi(
            {
                # The place request times out on our side. The venue got it.
                "order": TimeoutError("place request timed out"),
                # No record for the whole in-flight budget, then the late
                # placement lands and the venue reports it open.
                "orderStatus": answers_in_turn(
                    *[{"status": "unknownOid"}] * config.inflight_max_attempts,
                    order_status_response(cloid=cloid, oid=STRAY_OID, placed_ms=LANDED_MS),
                ),
                "userFillsByTime": [],
                "frontendOpenOrders": [{"coin": "BTC", "oid": STRAY_OID, "cloid": cloid}],
                "cancel": {
                    "status": "ok",
                    "response": {"type": "cancel", "data": {"statuses": ["success"]}},
                },
            }
        )
        exchange = _make_exchange(post, bus, clock)
        store = SQLiteStore(":memory:")
        checks = checkpointer(store, clock=clock)
        manager = ExecutionManager(bus=bus, exchange=exchange, checkpointer=checks)
        bus.subscribe(ExecutionReport, manager.on_execution_report)
        reconciler = Reconciler(
            bus=bus,
            clock=clock,
            exchange=exchange,
            account=exchange,
            cache=checks.cache,
            config=config,
        )

        await manager.on_signal(_signal())
        for _ in range(config.inflight_max_attempts):
            await reconciler.reconcile_inflight()
        failed = store.get_order(cloid)
        assert failed is not None and failed.state is OrderState.FAILED

        clock.advance_to((LANDED_MS + 30_000) * 1_000_000)
        return store, post, await reconciler.reconcile_open_orders()

    with capture_events() as events:
        store, post, result = asyncio.run(main())

    assert result is PassResult.PROVED
    cancels = [q for url, q in post.requests if request_type(url, q) == "cancel"]
    assert [c["action"]["cancels"] for c in cancels] == [[{"a": 3, "o": STRAY_OID}]]

    # The saga stays terminal. Nothing reopened it.
    after = store.get_order(cloid)
    assert after is not None and after.state is OrderState.FAILED

    strays = [e for e in events if e["event"] == "reconcile.stray_cancelled"]
    assert len(strays) == 1
    assert strays[0]["saga_state"] == OrderState.FAILED.value
    assert strays[0]["venue_oid"] == str(STRAY_OID)


def _open_order_passes(
    state: OrderState,
    *,
    status: str = "open",
    placed_ms: int = LANDED_MS,
    listed_cloid: str | None = None,
    fills: list[dict] | None = None,
    passes: int = 1,
    open_orders: object = None,
    confirm_answer: object = None,
    interval_seconds: int = 0,
    booked_trade_id: str | None = None,
    saga_oid: int | None = None,
) -> tuple[Order | None, list[PassResult], list[Any]]:
    """Open-order passes over a saga in ``state`` while the venue lists one order.

    ``status`` and ``placed_ms`` shape the record the confirm read by the
    saga's own ref answers with, and ``fills`` its fill history. The listed
    order carries the saga's cloid, unless ``listed_cloid`` names another one.
    An empty string lists it with no cloid at all, as an order placed by hand.
    ``open_orders`` replaces the list answer, such as with a failure, and
    ``confirm_answer`` replaces the confirm read's answer the same way. The clock
    moves ``interval_seconds`` after each pass, as the cadence would.
    ``booked_trade_id`` books a 0.2 fill on the saga before it went terminal.
    ``saga_oid`` gives the saga the oid an ack would have stored.

    Returns the saga as stored after the passes, each pass result, and the
    cancels sent followed by the stray, external and frozen log lines.
    """
    signal = _signal()
    cloid = derive_cloid(signal.signal_id)
    confirm = order_status_response(cloid=cloid, status=status, oid=STRAY_OID, placed_ms=placed_ms)
    listed = cloid if listed_cloid is None else (listed_cloid or None)

    async def main() -> tuple[SQLiteStore, FakeExchangeApi, list[PassResult]]:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=(LANDED_MS + 30_000) * 1_000_000)
        post = FakeExchangeApi(
            {
                "orderStatus": confirm if confirm_answer is None else confirm_answer,
                "userFillsByTime": fills or [],
                "frontendOpenOrders": (
                    [{"coin": "BTC", "oid": STRAY_OID, "cloid": listed}]
                    if open_orders is None
                    else open_orders
                ),
                "cancel": {
                    "status": "ok",
                    "response": {"type": "cancel", "data": {"statuses": ["success"]}},
                },
            }
        )
        exchange = _make_exchange(post, bus, clock)
        store = SQLiteStore(":memory:")
        saga = Order(
            cloid=cloid,
            strategy_id=signal.strategy_id,
            signal_id=signal.signal_id,
            symbol="BTC",
            side=Side.BUY,
            quantity=signal.quantity,
            order_type=OrderType.LIMIT,
            state=OrderState.LIVE if booked_trade_id else state,
            created_ts_ns=SENT_MS * 1_000_000,
            venue_oid=None if saga_oid is None else str(saga_oid),
        )
        if booked_trade_id:
            saga.record_fill(
                trade_id=booked_trade_id,
                quantity=Decimal("0.2"),
                price=Decimal("42000"),
                ts_event=LANDED_MS * 1_000_000,
                ts_init=LANDED_MS * 1_000_000,
            )
            # The saga went terminal after the fill, such as a ghost verdict
            # that kept the fill (ADR-0010).
            saga.state = state
        store.checkpoint(saga, ts_ns=SENT_MS * 1_000_000)
        checks = checkpointer(store, clock=clock)
        checks.cache.rebuild()
        reconciler = Reconciler(
            bus=bus,
            clock=clock,
            exchange=exchange,
            account=exchange,
            cache=checks.cache,
            config=ReconcileConfig(),
        )
        results = []
        for _ in range(passes):
            results.append(await reconciler.reconcile_open_orders())
            clock.advance_to(clock.timestamp_ns() + interval_seconds * 1_000_000_000)
        return store, post, results

    with capture_events() as events:
        store, post, results = asyncio.run(main())
    cancels = [
        q["action"]["cancels"] for url, q in post.requests if request_type(url, q) == "cancel"
    ]
    named = ("reconcile.stray_cancelled", "reconcile.external_order", "reconcile.frozen")
    return store.get_order(cloid), results, [*cancels, *(e for e in events if e["event"] in named)]


def test_a_strays_fills_are_logged_with_its_cancel_and_never_booked() -> None:
    # The stray rested long enough to trade 0.2 of its 0.5. Booking that fill
    # would move a terminal saga, an illegal transition that faults the engine.
    # Ledger reconciliation books the position as unattributed instead.
    fills = [
        fill_entry(oid=STRAY_OID, tid=9001, px="42000", sz="0.2", fee="1.68", time=LANDED_MS),
        fill_entry(oid=STRAY_OID, tid=9002, px="42000", sz="0.1", fee="0.84", time=LANDED_MS),
    ]
    saga, [result], seen = _open_order_passes(OrderState.FAILED, fills=fills)

    assert result is PassResult.PROVED
    _, stray = seen
    unbooked = {k: v for k, v in stray.items() if k.startswith("unbooked_")}
    assert unbooked == {
        "unbooked_trade_ids": "9001,9002",
        "unbooked_quantity": "0.3",
        "unbooked_fee": "2.52",
    }
    assert saga is not None
    assert (saga.state, saga.cum_qty) == (OrderState.FAILED, Decimal("0"))


def test_a_fill_the_saga_already_booked_is_not_logged_as_unbooked() -> None:
    # The saga booked 9001, then went terminal while the order kept working.
    # Only 9002 is outside the books, so only 9002 is named as unbooked.
    fills = [
        fill_entry(oid=STRAY_OID, tid=9001, px="42000", sz="0.2", fee="1.68", time=LANDED_MS),
        fill_entry(oid=STRAY_OID, tid=9002, px="42000", sz="0.1", fee="0.84", time=LANDED_MS),
    ]
    saga, [result], seen = _open_order_passes(
        OrderState.CANCELLED, fills=fills, booked_trade_id="9001"
    )

    assert result is PassResult.PROVED
    _, stray = seen
    unbooked = {k: v for k, v in stray.items() if k.startswith("unbooked_")}
    assert unbooked == {
        "unbooked_trade_ids": "9002",
        "unbooked_quantity": "0.1",
        "unbooked_fee": "0.84",
    }
    assert saga is not None
    assert (saga.state, saga.cum_qty) == (OrderState.CANCELLED, Decimal("0.2"))


@pytest.mark.parametrize("state", [OrderState.FILLED, OrderState.CANCELLED, OrderState.REJECTED])
def test_an_order_resting_under_any_sent_terminal_saga_is_cancelled(state: OrderState) -> None:
    # The saga reached the venue, so a resting order under its cloid is ours.
    _, [result], seen = _open_order_passes(state)

    assert result is PassResult.PROVED
    cancel, stray = seen
    assert cancel == [{"a": 3, "o": STRAY_OID}]
    assert stray["saga_state"] == state.value


def test_an_order_under_a_denied_cloid_is_external_and_not_cancelled() -> None:
    # A DENIED saga never left the engine, so the venue order is not ours to cancel.
    _, [result], seen = _open_order_passes(OrderState.DENIED)

    assert result is PassResult.PROVED
    [external] = seen
    assert external["event"] == "reconcile.external_order"
    assert external["venue_oid"] == str(STRAY_OID)


@pytest.mark.parametrize("status", ["filled", "canceled"])
def test_no_cancel_when_the_confirm_read_says_the_order_no_longer_rests(status: str) -> None:
    # The list is a snapshot and can be stale by the time we act on it. The
    # confirm read is the proof, so an order it says is gone gets no cancel.
    _, [result], seen = _open_order_passes(OrderState.FAILED, status=status)

    assert result is PassResult.PROVED
    assert seen == []


def test_a_listed_order_placed_before_the_saga_is_external_and_not_cancelled() -> None:
    # The cloid matches, but the venue placed this order 5 minutes before the
    # saga existed. It belongs to an earlier life, not to this saga (#354).
    before_saga_ms = SENT_MS - 300_000
    _, [result], seen = _open_order_passes(OrderState.FAILED, placed_ms=before_saga_ms)

    assert result is PassResult.PROVED
    [external] = seen
    assert external["event"] == "reconcile.external_order"
    assert external["venue_oid"] == str(STRAY_OID)


@pytest.mark.parametrize(
    "listed_cloid",
    ["0x00000000000000000000000000000abc", ""],
    ids=["unknown-cloid", "no-cloid"],
)
def test_an_order_we_never_placed_is_logged_once_and_never_cancelled(listed_cloid: str) -> None:
    # Three passes see the same order. The operator needs to hear of it once,
    # not on every pass for as long as it rests.
    _, results, seen = _open_order_passes(OrderState.FAILED, listed_cloid=listed_cloid, passes=3)

    assert results == [PassResult.PROVED] * 3
    [external] = seen
    assert external["event"] == "reconcile.external_order"
    assert external["venue_oid"] == str(STRAY_OID)


def test_an_order_we_never_placed_logs_at_warning() -> None:
    # Issue #656: the engine never cancels this order, so only an operator can.
    # An operator who filters the log on warning must still see it (ADR-0020).
    _, _, seen = _open_order_passes(
        OrderState.FAILED, listed_cloid="0x00000000000000000000000000000abc"
    )

    [external] = seen
    assert external["event"] == "reconcile.external_order"
    assert external["log_level"] == "warning"


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (TimeoutError("list read timed out"), PassResult.FAILED),
        (IpRateLimited("429 from the venue"), PassResult.RATE_LIMITED),
    ],
    ids=["send-failed", "rate-limited"],
)
def test_a_failed_list_read_freezes_the_pass(failure: Exception, expected: PassResult) -> None:
    # Without the list the pass cannot tell a stray from nothing at all. An
    # outage must never read as "no order rests" (ADR-0011 inv 1).
    saga, [result], seen = _open_order_passes(OrderState.FAILED, open_orders=failure)

    assert result is expected
    [frozen] = seen
    assert (frozen["event"], frozen["scope"]) == ("reconcile.frozen", "cycle")
    assert saga is not None and saga.state is OrderState.FAILED


@pytest.mark.parametrize(
    ("failure", "expected", "scope"),
    [
        (TimeoutError("confirm read timed out"), PassResult.FAILED, "cycle"),
        (IpRateLimited("429 from the venue"), PassResult.RATE_LIMITED, "cycle"),
        ({"error": "not an order status"}, PassResult.FAILED, "order"),
    ],
    ids=["send-failed", "rate-limited", "unreadable"],
)
def test_a_failed_confirm_read_freezes_and_sends_no_cancel(
    failure: object, expected: PassResult, scope: str
) -> None:
    # The list alone is not proof the order still rests. Without the confirm
    # read there is nothing to cancel on, so the pass freezes the same way the
    # per-order passes do (ADR-0049). The next pass reads it again.
    saga, [result], seen = _open_order_passes(OrderState.FAILED, confirm_answer=failure)

    assert result is expected
    [frozen] = seen
    assert (frozen["event"], frozen["scope"]) == ("reconcile.frozen", scope)
    assert saga is not None and saga.state is OrderState.FAILED


UNREADABLE_LIST = {"error": "not a list"}
"""A list answer the adapter cannot read, as a truncated or changed response."""

UNREADABLE_STATUS = {"error": "not an order status"}
"""An order status answer the adapter cannot read."""


def test_a_list_unreadable_across_the_span_faults_the_engine() -> None:
    # One unreadable list may be a truncated response. A list unreadable for
    # the whole 90s span is durable, and only an operator can resolve it. Left
    # alone, the engine would never see a stray order again (ADR-0049).
    saga, results, seen = _open_order_passes(
        OrderState.FAILED, open_orders=UNREADABLE_LIST, passes=3, interval_seconds=30
    )

    # Passes at 0s, 30s and 60s: frozen, not yet faulted.
    assert results == [PassResult.FAILED] * 3
    assert [(e["event"], e["scope"]) for e in seen] == [("reconcile.frozen", "cycle")] * 3
    assert saga is not None and saga.state is OrderState.FAILED

    # The pass at 90s spends the span.
    with pytest.raises(VenueReadUnresolvable, match="open order list"):
        _open_order_passes(
            OrderState.FAILED, open_orders=UNREADABLE_LIST, passes=4, interval_seconds=30
        )


def test_a_readable_list_restarts_the_unreadable_span() -> None:
    # The span counts continuous unreadable time. A list read in between
    # proves the condition passed, so the clock starts again from the next one.
    listed = [{"coin": "BTC", "oid": STRAY_OID, "cloid": None}]
    answers = answers_in_turn(UNREADABLE_LIST, UNREADABLE_LIST, listed, UNREADABLE_LIST)

    _, results, _ = _open_order_passes(
        OrderState.FAILED, open_orders=answers, passes=5, interval_seconds=30
    )

    # Unreadable at 0s and 30s, read at 60s, unreadable again from 90s.
    assert results == [
        PassResult.FAILED,
        PassResult.FAILED,
        PassResult.PROVED,
        PassResult.FAILED,
        PassResult.FAILED,
    ]


def test_two_listed_orders_under_one_cloid_get_one_cancel_and_one_external_line() -> None:
    # A cloid can name more than one venue order, one per life of the account
    # (#354). Here the read by cloid answers with the earlier life's order. The
    # probe saw the newer one win, but no venue doc says so. A saga with no oid
    # reads each listed oid instead, so the answer by cloid never decides.
    cloid = derive_cloid(_signal().signal_id)
    earlier_oid = 88
    listed = [
        {"coin": "BTC", "oid": STRAY_OID, "cloid": cloid},
        {"coin": "BTC", "oid": earlier_oid, "cloid": cloid},
    ]
    ours = order_status_response(cloid=cloid, oid=STRAY_OID, placed_ms=LANDED_MS)
    earlier = order_status_response(cloid=cloid, oid=earlier_oid, placed_ms=SENT_MS - 300_000)

    def by_oid_or_cloid(payload: dict) -> dict:
        return ours if payload["oid"] == STRAY_OID else earlier

    _, [result], seen = _open_order_passes(
        OrderState.FAILED, open_orders=listed, confirm_answer=by_oid_or_cloid
    )

    assert result is PassResult.PROVED
    cancels = [s for s in seen if isinstance(s, list)]
    assert cancels == [[{"a": 3, "o": STRAY_OID}]]
    lines = [(e["event"], e["venue_oid"]) for e in seen if isinstance(e, dict)]
    assert sorted(lines) == [
        ("reconcile.external_order", str(earlier_oid)),
        ("reconcile.stray_cancelled", str(STRAY_OID)),
    ]


def test_two_listed_orders_that_both_pass_the_age_check_are_both_cancelled() -> None:
    # An earlier life placed the same cloid 30s before this saga existed. The
    # age check allows 60s of clock skew, so that order passes it too, and the
    # reads cannot tell which order is ours. A cancel never adds exposure, so
    # both are cancelled rather than leaving our own stray to fill.
    cloid = derive_cloid(_signal().signal_id)
    earlier_oid = 88
    listed = [
        {"coin": "BTC", "oid": STRAY_OID, "cloid": cloid},
        {"coin": "BTC", "oid": earlier_oid, "cloid": cloid},
    ]
    ours = order_status_response(cloid=cloid, oid=STRAY_OID, placed_ms=LANDED_MS)
    earlier = order_status_response(cloid=cloid, oid=earlier_oid, placed_ms=SENT_MS - 30_000)

    def by_oid(payload: dict) -> dict:
        return ours if payload["oid"] == STRAY_OID else earlier

    _, [result], seen = _open_order_passes(
        OrderState.FAILED, open_orders=listed, confirm_answer=by_oid
    )

    assert result is PassResult.PROVED
    cancels = [s for s in seen if isinstance(s, list)]
    assert cancels == [[{"a": 3, "o": STRAY_OID}], [{"a": 3, "o": earlier_oid}]]
    lines = [(e["event"], e["venue_oid"]) for e in seen if isinstance(e, dict)]
    assert lines == [
        ("reconcile.stray_cancelled", str(STRAY_OID)),
        ("reconcile.stray_cancelled", str(earlier_oid)),
    ]


def test_a_saga_with_an_oid_cancels_only_its_own_and_logs_the_other_listed_order() -> None:
    # The saga holds an oid, so one read by it names its order. The other oid
    # under its cloid is external, even though it would pass the age check.
    # Were each listed oid read instead, both orders would be cancelled.
    cloid = derive_cloid(_signal().signal_id)
    earlier_oid = 88
    listed = [
        {"coin": "BTC", "oid": STRAY_OID, "cloid": cloid},
        {"coin": "BTC", "oid": earlier_oid, "cloid": cloid},
    ]
    ours = order_status_response(cloid=cloid, oid=STRAY_OID, placed_ms=LANDED_MS)
    earlier = order_status_response(cloid=cloid, oid=earlier_oid, placed_ms=SENT_MS - 30_000)

    def by_oid(payload: dict) -> dict:
        return ours if payload["oid"] == STRAY_OID else earlier

    _, [result], seen = _open_order_passes(
        OrderState.CANCELLED, open_orders=listed, confirm_answer=by_oid, saga_oid=STRAY_OID
    )

    assert result is PassResult.PROVED
    cancels = [s for s in seen if isinstance(s, list)]
    assert cancels == [[{"a": 3, "o": STRAY_OID}]]
    lines = [(e["event"], e["venue_oid"]) for e in seen if isinstance(e, dict)]
    assert lines == [
        ("reconcile.external_order", str(earlier_oid)),
        ("reconcile.stray_cancelled", str(STRAY_OID)),
    ]


def test_an_earlier_lifes_order_is_logged_once_across_passes() -> None:
    before_saga_ms = SENT_MS - 300_000
    _, _, seen = _open_order_passes(OrderState.FAILED, placed_ms=before_saga_ms, passes=3)

    assert [e["event"] for e in seen] == ["reconcile.external_order"]


def test_a_list_without_the_stray_restarts_its_unreadable_span() -> None:
    # The confirm read is unreadable at 0s. At 60s the list no longer names
    # the order, so that run is over. At 120s the order is listed again, and
    # its unreadable confirm read is the first of a new run (ADR-0049).
    listed = [{"coin": "BTC", "oid": STRAY_OID, "cloid": derive_cloid(_signal().signal_id)}]
    answers = answers_in_turn(listed, [], listed)

    _, results, _ = _open_order_passes(
        OrderState.FAILED,
        open_orders=answers,
        confirm_answer=UNREADABLE_STATUS,
        passes=3,
        interval_seconds=60,
    )

    assert results == [PassResult.FAILED, PassResult.PROVED, PassResult.FAILED]


def test_a_listed_oid_unreadable_across_the_span_faults_while_its_sibling_reads_fine() -> None:
    # A saga with no oid gets one read per listed oid. Each oid has its own
    # span. Were they one span per cloid, every good read of oid 77 would
    # restart it, and oid 88 could stay unreadable forever (ADR-0049).
    cloid = derive_cloid(_signal().signal_id)
    earlier_oid = 88
    listed = [
        {"coin": "BTC", "oid": STRAY_OID, "cloid": cloid},
        {"coin": "BTC", "oid": earlier_oid, "cloid": cloid},
    ]
    ours = order_status_response(cloid=cloid, oid=STRAY_OID, placed_ms=LANDED_MS)

    def by_oid(payload: dict) -> dict:
        return ours if payload["oid"] == STRAY_OID else UNREADABLE_STATUS

    def passes(count: int) -> list[PassResult]:
        _, results, _ = _open_order_passes(
            OrderState.FAILED,
            open_orders=listed,
            confirm_answer=by_oid,
            passes=count,
            interval_seconds=30,
        )
        return results

    # Passes at 0s, 30s and 60s: frozen, not yet faulted.
    assert passes(3) == [PassResult.FAILED] * 3
    # The pass at 90s spends oid 88's span.
    with pytest.raises(VenueReadUnresolvable, match=f"oid {earlier_oid}"):
        passes(4)


def test_an_unreadable_read_from_the_sagas_working_life_never_faults_its_stray_check() -> None:
    # One unreadable read while the saga was LIVE starts its span. Then a push
    # ends the saga, with no read in between. Long after, the venue lists an
    # order under its cloid. One unreadable confirm read is still only one
    # sample, so it freezes and never faults (ADR-0049).
    signal = _signal()
    cloid = derive_cloid(signal.signal_id)
    config = ReconcileConfig()

    async def main() -> list[PassResult]:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=(LANDED_MS + 30_000) * 1_000_000)
        post = FakeExchangeApi(
            {
                "orderStatus": UNREADABLE_STATUS,
                "userFillsByTime": [],
                "frontendOpenOrders": [{"coin": "BTC", "oid": STRAY_OID, "cloid": cloid}],
            }
        )
        exchange = _make_exchange(post, bus, clock)
        store = SQLiteStore(":memory:")
        store.checkpoint(
            Order(
                cloid=cloid,
                strategy_id=signal.strategy_id,
                signal_id=signal.signal_id,
                symbol="BTC",
                side=Side.BUY,
                quantity=signal.quantity,
                order_type=OrderType.LIMIT,
                state=OrderState.LIVE,
                created_ts_ns=SENT_MS * 1_000_000,
            ),
            ts_ns=SENT_MS * 1_000_000,
        )
        checks = checkpointer(store, clock=clock)
        checks.cache.rebuild()
        manager = ExecutionManager(bus=bus, exchange=exchange, checkpointer=checks)
        bus.subscribe(ExecutionReport, manager.on_execution_report)
        reconciler = Reconciler(
            bus=bus,
            clock=clock,
            exchange=exchange,
            account=exchange,
            cache=checks.cache,
            config=config,
        )

        working = await reconciler.reconcile_open_orders()
        now = clock.timestamp_ns()
        await bus.publish(
            OrderStatusReport(
                ts_event=now,
                ts_init=now,
                cloid=cloid,
                symbol="BTC",
                status=OrderState.CANCELLED,
                venue_oid=str(STRAY_OID),
            )
        )
        cancelled = store.get_order(cloid)
        assert cancelled is not None and cancelled.state is OrderState.CANCELLED

        clock.advance_to(now + (int(config.unreadable_grace_seconds) + 30) * 1_000_000_000)
        return [working, await reconciler.reconcile_open_orders()]

    with capture_events() as events:
        results = asyncio.run(main())

    assert results == [PassResult.FAILED, PassResult.FAILED]
    frozen = [e["scope"] for e in events if e["event"] == "reconcile.frozen"]
    assert frozen == ["order", "order"]
