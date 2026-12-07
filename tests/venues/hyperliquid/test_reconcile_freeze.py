"""The connectivity guard, end to end (issues #23, #216, #236): the real
``Reconciler`` against the real ``HyperliquidExchange``, and how far each way a
venue read can fail reaches.

Only the HTTP transport is fake (and, where the case calls for it, dark). The
adapter answers a failed read with a ``VenueReadFailure`` and never a view
(ADR-0011 inv 1) — no synthetic events, no resend, never mistaken for "no
record". What the reconciler then does with it is the rest of this file: a
dead send stops the pass, an unreadable body stops only its own order, and a
body that stays unreadable across its budget stops the engine (ADR-0048/0049).
"""

import asyncio
from decimal import Decimal

import pytest
from hyperliquid_fakes import (
    TEST_SIGNING_KEY,
    FakeExchangeApi,
    fill_entry,
    order_status_response,
)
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
    Side,
    VenueFactUnsupported,
    VenueReadUnresolvable,
)
from tickwright.engine.cache import Cache
from tickwright.engine.marks import LatestMarks
from tickwright.engine.reconcile import PassResult, ReconcileConfig, Reconciler
from tickwright.observability import NamedEvent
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


POISON = "0x" + "aa" * 16
HEALTHY = "0x" + "bb" * 16


def _saga(cloid: str, state: OrderState) -> Order:
    order = Order(
        cloid=cloid,
        strategy_id="live",
        signal_id=f"live:BTC:{int(cloid[-2:], 16)}",
        symbol="BTC",
        side=Side.BUY,
        quantity=Decimal("0.5"),
        order_type=OrderType.LIMIT,
    )
    order.state = state
    return order


def _submitted_saga() -> Order:
    return _saga("0x" + "ab" * 16, OrderState.SUBMITTED)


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


def _poisoned_book() -> FakeExchangeApi:
    """Two resting orders, the first answering a status the saga cannot map.

    A valid envelope carrying a status string outside the taxonomy: the body
    parsed, so this is not an outage — the venue is up and answering, and the
    second order's read is one ordinary round-trip away.
    """
    statuses = {
        POISON: order_status_response(oid=91, status="liquidatedByTheVenue", cloid=POISON),
        HEALTHY: order_status_response(oid=92, status="canceled", cloid=HEALTHY),
    }
    return FakeExchangeApi(
        {
            "orderStatus": lambda payload: statuses[payload["oid"]],
            "userFillsByTime": [],
        }
    )


def test_an_unreadable_body_stops_its_own_order_and_not_the_ones_behind_it() -> None:
    # Issue #236. One order's body is unreadable; the order checkpointed behind
    # it is perfectly readable. The venue answered both — a dead transport is
    # the *other* failure — so stopping the pass at the first one buys nothing
    # and costs everything behind it, on every cycle, for as long as the venue
    # keeps returning the same stored string.
    async def main() -> tuple[PassResult, list[ExecutionReport], FakeExchangeApi]:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=0)
        post = _poisoned_book()
        exchange = _make_exchange(post, bus, clock)
        store = SQLiteStore(":memory:")
        store.checkpoint(_saga(POISON, OrderState.LIVE), ts_ns=500)
        store.checkpoint(_saga(HEALTHY, OrderState.LIVE), ts_ns=500)
        cache = Cache(store=store)
        cache.rebuild()
        reconciler = Reconciler(
            bus=bus,
            clock=clock,
            exchange=exchange,
            account=exchange,
            cache=cache,
            config=ReconcileConfig(),
        )

        reports: list[ExecutionReport] = []

        async def collect(report: ExecutionReport) -> None:
            reports.append(report)

        bus.subscribe(ExecutionReport, collect)
        cleared = await reconciler.reconcile_open_orders()
        return cleared, reports, post

    with capture_events() as events:
        cleared, reports, post = asyncio.run(main())

    # The healthy order was read at all — the poisoned one no longer answers
    # for it — and reconciled to the venue's own truth.
    read_oids = [
        payload["oid"] for (_, payload) in post.requests if payload["type"] == "orderStatus"
    ]
    assert read_oids == [POISON, HEALTHY]
    (healed,) = reports
    assert isinstance(healed, OrderStatusReport)
    assert (healed.cloid, healed.status) == (HEALTHY, OrderState.CANCELLED)

    # The pass is still not a clean one: one order could not be proven, so the
    # verdict stays FAILED and the freeze is named against that order.
    assert cleared is PassResult.FAILED
    failed = [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]
    assert [e["cloid"] for e in failed] == [POISON]


def test_a_durably_unreadable_body_escalates_once_its_span_is_spent() -> None:
    # The other half of #236, and the reason skipping the order is not the whole
    # fix: skipped forever, that order is never reconciled again and the stall is
    # merely quieter. ADR-0048 §1 concedes that one sample cannot tell a venue
    # contract change from a truncated response — so this takes waiting. Once the
    # span is spent the condition is proven durable, and a durable one is an
    # operator's to resolve, never a retry's (ADR-0048 §3): it faults the engine
    # rather than inventing a terminal state for an order whose body was never
    # read.
    grace_seconds = 60.0
    interval_seconds = 30.0

    async def main(cycles: int) -> None:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=0)
        exchange = _make_exchange(_poisoned_book(), bus, clock)
        store = SQLiteStore(":memory:")
        store.checkpoint(_saga(POISON, OrderState.LIVE), ts_ns=500)
        store.checkpoint(_saga(HEALTHY, OrderState.LIVE), ts_ns=500)
        cache = Cache(store=store)
        cache.rebuild()
        reconciler = Reconciler(
            bus=bus,
            clock=clock,
            exchange=exchange,
            account=exchange,
            cache=cache,
            config=ReconcileConfig(
                open_order_interval_seconds=interval_seconds,
                unreadable_grace_seconds=grace_seconds,
            ),
        )
        for _ in range(cycles):
            await reconciler.reconcile_open_orders()
            clock.advance_to(clock.timestamp_ns() + int(interval_seconds * 1_000_000_000))

    # Two passes span 30s of a 60s window: still skipped, still running, nothing
    # raised. The order is unreadable, but waiting has not been tried yet.
    asyncio.run(main(cycles=2))

    # The third pass lands on the far edge of the span, and the refusal names the
    # order it is about. The venue's own string is not repeated here: `read`
    # already named it against this cloid on each of the three reads, quoting the
    # body it could not read — the fault points at those rather than re-deriving
    # one of them.
    with capture_events() as events:
        with pytest.raises(VenueReadUnresolvable, match=POISON):
            asyncio.run(main(cycles=3))

    named = [e for e in events if e["event"] == NamedEvent.EXCHANGE_REQUEST_FAILED]
    assert [e["cloid"] for e in named] == [POISON] * 3
    assert all("liquidatedByTheVenue" in str(e["error"]) for e in named)


def test_a_venue_outage_freezes_reconciliation_instead_of_resolving_inflight() -> None:
    async def main() -> tuple[PassResult, list[ExecutionReport]]:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=0)
        # Every orderStatus read the reconciler makes dies in transport: the
        # outage case (one route answers them all — the venue's state holds).
        post = FakeExchangeApi({"orderStatus": ConnectionError("venue unreachable")})
        exchange = _make_exchange(post, bus, clock)
        store = SQLiteStore(":memory:")
        store.checkpoint(_submitted_saga(), ts_ns=500)
        cache = Cache(store=store)
        cache.rebuild()
        reconciler = Reconciler(
            bus=bus,
            clock=clock,
            exchange=exchange,
            account=exchange,
            cache=cache,
            config=ReconcileConfig(),
        )

        reports: list[ExecutionReport] = []

        async def collect(report: ExecutionReport) -> None:
            reports.append(report)

        bus.subscribe(ExecutionReport, collect)
        cleared = await reconciler.reconcile_inflight()
        return cleared, reports

    with capture_events() as events:
        cleared, reports = asyncio.run(main())

    # Frozen: the in-flight saga stays unresolved (no barrier clear), nothing
    # synthetic reaches the bus, and the freeze is named for triage.
    assert cleared is PassResult.FAILED
    assert reports == []
    assert any(e["event"] == NamedEvent.RECONCILE_FROZEN for e in events)


def test_a_read_refused_for_the_ip_rate_limit_stops_the_pass_and_marks_no_order() -> None:
    async def main() -> tuple[PassResult, list[ExecutionReport], FakeExchangeApi, Cache]:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=0)
        # The venue answers every read with a 429. Reading the second order
        # would only spend more of the limit to learn the same thing.
        post = FakeExchangeApi({"orderStatus": IpRateLimited("429 from the venue")})
        exchange = _make_exchange(post, bus, clock)
        store = SQLiteStore(":memory:")
        store.checkpoint(_saga(POISON, OrderState.SUBMITTED), ts_ns=500)
        store.checkpoint(_saga(HEALTHY, OrderState.SUBMITTED), ts_ns=500)
        cache = Cache(store=store)
        cache.rebuild()
        reconciler = Reconciler(
            bus=bus,
            clock=clock,
            exchange=exchange,
            account=exchange,
            cache=cache,
            config=ReconcileConfig(),
        )

        reports: list[ExecutionReport] = []

        async def collect(report: ExecutionReport) -> None:
            reports.append(report)

        bus.subscribe(ExecutionReport, collect)
        cleared = await reconciler.reconcile_inflight()
        return cleared, reports, post, cache

    with capture_events() as events:
        cleared, reports, post, cache = asyncio.run(main())

    # Its own result, so a caller can wait the limit out (ADR-0060).
    assert cleared is PassResult.RATE_LIMITED
    assert reports == []
    assert [o.state for o in cache.open_orders()] == [OrderState.SUBMITTED] * 2
    assert len(post.requests) == 1
    assert any(e["event"] == NamedEvent.RECONCILE_FROZEN for e in events)


def test_a_permanent_refusal_leaves_the_cycle_instead_of_spending_the_span() -> None:
    # The other half of the guard, and the reason it needs two outcomes and not
    # one (ADR-0048). A fee settled in a token this ledger cannot hold is not an
    # outage: the venue's fill row is already settled, so every later pass reads
    # it to the same refusal. Answered with the `VenueReadFailure` above, this
    # order would be skipped and re-read for the whole `unreadable_grace_seconds`
    # span before faulting — waiting to discover what is already known at the
    # first read, and faulting on the cloid alone, where this refusal can name
    # the offending token. Nothing between the adapter and the runner may absorb
    # it: it has to reach the TaskGroup and fault the engine, where an operator
    # can see it (ADR-0036 §4; ADR-0049 §4 for the span it skips).
    async def main() -> None:
        bus = InMemoryBus()
        clock = ManualClock(start_ns=0)
        post = FakeExchangeApi(
            {
                "orderStatus": order_status_response(
                    oid=91, status="filled", cloid="0x" + "ab" * 16
                ),
                "userFillsByTime": [
                    fill_entry(
                        oid=91, tid=556, px="43250.0", sz="0.5", fee="0.02", fee_token="HYPE"
                    )
                ],
            }
        )
        exchange = _make_exchange(post, bus, clock)
        store = SQLiteStore(":memory:")
        store.checkpoint(_submitted_saga(), ts_ns=500)
        cache = Cache(store=store)
        cache.rebuild()
        reconciler = Reconciler(
            bus=bus,
            clock=clock,
            exchange=exchange,
            account=exchange,
            cache=cache,
            config=ReconcileConfig(),
        )
        await reconciler.reconcile_inflight()

    with capture_events() as events:
        with pytest.raises(VenueFactUnsupported, match="HYPE"):
            asyncio.run(main())

    # It escalated rather than freezing: a freeze here is the failure mode this
    # test exists to catch, because it is the one that looks like nothing.
    assert not any(e["event"] == NamedEvent.RECONCILE_FROZEN for e in events)
