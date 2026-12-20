"""``ExecutionManager`` — the one engine-internal saga orchestrator (ADR-0015).

It subscribes to ``Signal``s and raw ``ExecutionReport``s: on a ``PlaceSignal`` it
derives the ``cloid`` from the ``signal_id``, records the ``PENDING`` intent, and
publishes ``OrderPlaced`` → ``OrderSubmitted`` while sending to the exchange; on
the resulting ``FillReport`` it applies the saga transition and publishes the
canonical ``OrderFilled``. The exchange is real (``PaperExchange``) — we never mock
our own classes.
"""

import asyncio
import random
from collections.abc import Callable, MutableMapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pytest
from ledgers import GENESIS, checkpointer
from venue_doubles import SendCrashed, SendDies, VenueLink

from tickwright.adapters.bus import InMemoryBus
from tickwright.adapters.clock import ManualClock
from tickwright.adapters.paper import (
    ImmediateFillModel,
    PaperExchange,
    StochasticFillModel,
    StochasticParams,
)
from tickwright.adapters.store import SQLiteStore
from tickwright.domain import (
    OPERATOR,
    Account,
    AggressorSide,
    Approved,
    CancelAllSignal,
    CancelSignal,
    Exchange,
    ExecutionReport,
    ExternalOrderRef,
    FillReport,
    GuardDecision,
    InstrumentSpec,
    InvariantViolation,
    MarketTick,
    Order,
    OrderCancelled,
    OrderEvent,
    OrderFilled,
    OrderLive,
    OrderPartiallyFilled,
    OrderPlaced,
    OrderRef,
    OrderRejected,
    OrderState,
    OrderStatusReport,
    OrderSubmitted,
    PlaceOrder,
    PlaceSignal,
    Position,
    PreTradeGuard,
    PreTradeReading,
    Side,
    Signal,
    TimeInForce,
    VenueOpenOrder,
    derive_cloid,
)
from tickwright.domain.enums import OrderType
from tickwright.engine.cache import Cache
from tickwright.engine.checkpoint import Checkpointer
from tickwright.engine.execution import ExecutionManager
from tickwright.engine.guard import RealGuard
from tickwright.engine.portfolio import PortfolioProjection
from tickwright.observability.testing import capture_events


def _market_signal(seq: int = 1) -> PlaceSignal:
    return PlaceSignal(
        ts_event=1_000,
        ts_init=1_000,
        strategy_id="trivial",
        symbol="BTC",
        seq=seq,
        side=Side.BUY,
        quantity=Decimal("0.5"),
        order_type=OrderType.MARKET,
        time_in_force=TimeInForce.IOC,
    )


def _limit_signal(
    price: str,
    *,
    seq: int = 1,
    side: Side = Side.BUY,
    time_in_force: TimeInForce = TimeInForce.GTC,
    post_only: bool = False,
) -> PlaceSignal:
    return PlaceSignal(
        ts_event=1_000,
        ts_init=1_000,
        strategy_id="trivial",
        symbol="BTC",
        seq=seq,
        side=side,
        quantity=Decimal("0.5"),
        order_type=OrderType.LIMIT,
        time_in_force=time_in_force,
        price=Decimal(price),
        post_only=post_only,
    )


def _cancel_signal(target_signal_id: str, *, seq: int = 2) -> CancelSignal:
    return CancelSignal(
        ts_event=1_000,
        ts_init=1_000,
        strategy_id="trivial",
        symbol="BTC",
        seq=seq,
        target_signal_id=target_signal_id,
    )


def _tick(price: str = "42000") -> MarketTick:
    return MarketTick(
        ts_event=1_000,
        ts_init=1_000,
        symbol="BTC",
        price=Decimal(price),
        size=Decimal("10"),
        aggressor_side=AggressorSide.BUY,
        trade_id="t1",
        seq=0,
    )


@dataclass(frozen=True, slots=True)
class _Wiring:
    """The manager's collaborators, for the cases that read the two read-models
    rather than the durable record. ``_harness`` hands back the four every other
    case needs; this is the same wiring with the projections still in reach."""

    bus: InMemoryBus
    clock: ManualClock
    store: SQLiteStore
    checkpointer: Checkpointer
    order_events: list[OrderEvent]
    manager: ExecutionManager

    @property
    def cache(self) -> Cache:
        return self.checkpointer.cache

    @property
    def portfolio(self) -> PortfolioProjection:
        return self.checkpointer.portfolio


def _wiring(
    store: SQLiteStore,
    *,
    guard: PreTradeGuard | None = None,
    link: Callable[[PaperExchange], Exchange] | None = None,
    exit_run: bool = False,
) -> _Wiring:
    """The manager over its real collaborators, on the ``store`` handed in — so a
    case can substitute one that fails at a chosen seam. ``link`` puts a
    ``VenueLink`` in front of the paper venue, for a case where the network fails.
    ``exit_run`` builds the manager as an exit run's engine does.

    Both read-models come from the one ``Checkpointer`` built on that store, so
    this harness cannot express the split write the atomic path exists to close
    (ADR-0043 §4) even by accident."""
    bus = InMemoryBus()
    clock = ManualClock(start_ns=1_000)
    exchange = PaperExchange(
        bus=bus,
        clock=clock,
        fill_model=ImmediateFillModel(),
        genesis_collateral=GENESIS,
        account_net=dict,
        applied_fills=lambda cloid: (),
        resting_orders=list,
    )
    checks = checkpointer(store, clock=clock)
    # Recovered before a signal can reach it, exactly as the runner starts it
    # (ADR-0043 §6): the paper genesis row is seeded here or never, and a life
    # that skipped this step would leave behind the one shape #188 refuses —
    # order history with no ledger — for whatever life reopens the store next.
    checks.recover()
    venue = link(exchange) if link is not None else exchange
    manager = ExecutionManager(
        bus=bus, exchange=venue, checkpointer=checks, guard=guard, exit_run=exit_run
    )

    bus.subscribe(Signal, manager.on_signal)
    bus.subscribe(ExecutionReport, manager.on_execution_report)

    order_events: list[OrderEvent] = []
    bus.subscribe(OrderEvent, lambda ev: _record(order_events, ev))
    return _Wiring(
        bus=bus,
        clock=clock,
        store=store,
        checkpointer=checks,
        order_events=order_events,
        manager=manager,
    )


def _harness(
    path: str | Path = ":memory:",
    *,
    link: Callable[[PaperExchange], Exchange] | None = None,
) -> tuple[InMemoryBus, ManualClock, SQLiteStore, list[OrderEvent]]:
    """The manager over its real collaborators. ``path`` backs the store with a
    file for the cases that must reopen it — closing a ``:memory:`` store takes
    the durable record with it, so a "what survived?" assertion needs a file."""
    wiring = _wiring(SQLiteStore(path), link=link)
    return wiring.bus, wiring.clock, wiring.store, wiring.order_events


def test_pending_intent_is_durable_before_the_send_can_crash() -> None:
    bus, _, store, _ = _harness(link=SendDies)
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        # The send crashes mid-flight. The write-ahead intent (ADR-0008 rule 1)
        # must already be durable, with the full params recovery needs to
        # reconcile by cloid.
        with pytest.raises(SendCrashed):
            await bus.publish(_market_signal())

    asyncio.run(scenario())

    record = store.get_order(cloid)
    assert record is not None
    assert record.state is OrderState.PENDING
    assert record.side is Side.BUY
    assert record.quantity == Decimal("0.5")
    # PENDING is the only checkpoint so far: nothing was written after the send.
    assert store.history(cloid) == [(OrderState.PENDING, 1_000)]


def test_a_new_order_is_stamped_with_the_time_the_engine_created_it() -> None:
    # The stamp is what a venue read compares a record's placement time
    # against, so a record from an earlier life under the same cloid is never
    # taken for this order (#354). It is engine time, not the signal's.
    wiring = _wiring(SQLiteStore(":memory:"), link=SendDies)
    wiring.clock.advance_to(1_500)
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        with pytest.raises(SendCrashed):
            await wiring.bus.publish(_market_signal())

    asyncio.run(scenario())

    order = wiring.cache.get_order(cloid)
    assert order is not None
    assert order.created_ts_ns == 1_500


def test_every_transition_is_checkpointed_on_the_happy_path() -> None:
    bus, _, store, _ = _harness()
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick())
        await bus.publish(_market_signal())

    asyncio.run(scenario())

    record = store.get_order(cloid)
    assert record is not None
    assert record.state is OrderState.FILLED
    assert record.cum_qty == Decimal("0.5")
    assert [state for state, _ in store.history(cloid)] == [
        OrderState.PENDING,
        OrderState.SUBMITTED,
        OrderState.FILLED,
    ]


def test_a_fill_makes_the_order_row_and_the_ledger_durable_together() -> None:
    """The money line's crash-safety rests on this one write (ADR-0043 §4).

    ``PaperExchange`` holds no position state and has no venue to heal from, so
    the store is the paper ledger's sole authority: a fill that reached the
    order row without reaching the positions row is a fill lost for good.
    """
    bus, _, store, _ = _harness()
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick())
        await bus.publish(_market_signal())

    asyncio.run(scenario())

    record = store.get_order(cloid)
    assert record is not None
    assert record.state is OrderState.FILLED
    # The signal's quantity at the tick's price — the two literals the harness
    # declares, not a number re-derived the way the ledger derives it.
    assert [
        (position.strategy_id, position.symbol, position.signed_size, position.entry_price)
        for position in store.all_positions()
    ] == [("trivial", "BTC", Decimal("0.5"), Decimal("42000"))]
    account = store.load_account()
    assert account is not None
    assert account.cash == GENESIS  # An opening fill realizes nothing.


def test_a_refused_ledger_write_leaves_neither_the_order_row_nor_the_ledger(
    tmp_path: Path,
) -> None:
    """Half a fill is the state the atomic write exists to make unreachable, so a
    write the store refuses must advance neither side of it (ADR-0043 §4).

    It must also raise ``InvariantViolation`` rather than let the driver's own
    error cross: that type is what pierces the engine's containment net and
    faults the run (ADR-0014), while a raw ``sqlite3.Error`` would be filed as a
    caller's bug and survived — the process running on with a ledger it can no
    longer make durable.

    A closed store stands in for any backend the write cannot reach. The saga is
    left in-flight first, so the store is alive for the write-ahead intent and
    dead only for the fill.
    """
    bus, _, store, _ = _harness(tmp_path / "saga.db", link=SendDies)
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        # The send crashes, leaving the saga in-flight with its
        # PENDING intent durable — then the venue's fill arrives against a store
        # that can no longer be written.
        with pytest.raises(SendCrashed):
            await bus.publish(_market_signal())
        store.close()
        with pytest.raises(InvariantViolation, match="ledger checkpoint write failed"):
            await bus.publish(_fill_report(cloid, trade_id="f1", quantity="0.5"))

    asyncio.run(scenario())

    with SQLiteStore(tmp_path / "saga.db") as reopened:
        record = reopened.get_order(cloid)
        assert record is not None
        assert record.state is OrderState.PENDING  # the fill never advanced it
        assert reopened.all_positions() == []
        # The ledger is the genesis row recovery seeded and nothing more: the
        # refused write moved neither the cash line nor a partition.
        account = reopened.load_account()
        assert account is not None
        assert account.cash == GENESIS


def test_a_refused_ledger_write_leaves_the_read_models_ahead_of_the_store(
    tmp_path: Path,
) -> None:
    """What the atomic write does *not* buy, pinned where the claim is easy to
    overstate: the durable record is all-or-nothing, the in-memory read-models
    are not.

    Both aggregates advance before the write is attempted, and they must —
    ``checkpoint_ledger`` takes the *folded* state as its input, so the fold
    cannot follow the write (ADR-0043 §4). ``Order.record_fill`` has likewise
    already advanced the saga the ``Cache`` holds by reference. A refused write
    therefore leaves both projections ahead of the store, and what makes that
    survivable is the ``InvariantViolation``: it pierces containment and faults
    the run (ADR-0014), so nothing goes on to trade or report against them.

    The saga is left partially filled first, so the refused fill is one the
    aggregates genuinely move on — a *first* fill would file its partition in
    ``project``, behind the write, and hide the divergence this pins.
    """
    wiring = _wiring(SQLiteStore(tmp_path / "saga.db"))
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await wiring.bus.publish(_tick("42000"))
        # A BUY LIMIT far below the market rests unfilled, so the saga stays
        # open across two partials rather than resolving on the first.
        await wiring.bus.publish(_limit_signal("1"))
        await wiring.bus.publish(_fill_report(cloid, trade_id="f1", quantity="0.4"))
        wiring.store.close()
        with pytest.raises(InvariantViolation):
            await wiring.bus.publish(_fill_report(cloid, trade_id="f2", quantity="0.4"))

    asyncio.run(scenario())

    order = wiring.cache.get_order(cloid)
    assert order is not None
    assert order.state is OrderState.FILLED  # the refused fill, readable in memory
    assert order.cum_qty == Decimal("0.8")
    position = wiring.portfolio.position("BTC", strategy_id="trivial")
    assert position is not None
    assert position.size == Decimal("0.8")

    with SQLiteStore(tmp_path / "saga.db") as reopened:
        record = reopened.get_order(cloid)
        assert record is not None
        assert record.state is OrderState.PARTIALLY_FILLED  # only the fill that landed
        assert record.cum_qty == Decimal("0.4")
        assert [stored.signed_size for stored in reopened.all_positions()] == [Decimal("0.4")]


class _StoreThatBreaksTheLedgerWrite(SQLiteStore):
    """The real store, except that the ledger write raises something the seam's
    error contract does not admit. Every other member is the real one, so the
    saga reaches its fill with the write-ahead intent durable.

    **Armed by the case rather than from birth**: recovery's genesis seed takes
    this same write (ADR-0043 §6), so a store broken from the first call never
    gets a life at all — and the subject here is what happens to a *fill*, on a
    ledger that opened normally."""

    def __init__(self, path: str) -> None:
        super().__init__(path)
        self.armed = False

    def checkpoint_ledger(
        self,
        *,
        account: Account,
        positions: Sequence[Position] = (),
        order: Order | None = None,
        funding_mark: tuple[str, int] | None = None,
        ts_ns: int,
    ) -> None:
        if not self.armed:
            super().checkpoint_ledger(
                account=account,
                positions=positions,
                order=order,
                funding_mark=funding_mark,
                ts_ns=ts_ns,
            )
            return
        raise RuntimeError("driver bug below the seam")


class _StoreThatBreaksTheOrderWrite(SQLiteStore):
    """The same contract break, on the narrow write every non-fill transition
    takes (ADR-0043 §4) — the other half of the manager's checkpoint surface."""

    def checkpoint(self, order: Order, *, ts_ns: int) -> None:
        raise RuntimeError("driver bug below the seam")


def test_a_broken_seam_contract_is_not_reported_as_a_failed_ledger_write() -> None:
    """``InvariantViolation`` is the whole of the ``Store`` seam's error contract
    (ADR-0019), and both adapters keep it through ``_durability``. Anything else
    crossing it is a bug *below* the seam, not a durability failure — so the
    manager must not relabel it as one: "ledger checkpoint write failed" is the
    one diagnosis that says the ledger did not move, and a store broken this way
    may well have moved it.

    The run faults either way — the manager's handlers are subscribed raw, so
    every exception reaches the runner. What the type decides is what the
    operator is told, not whether the engine survives.
    """
    store = _StoreThatBreaksTheLedgerWrite(":memory:")
    wiring = _wiring(store)
    store.armed = True  # the ledger opened; from here the write is broken

    async def scenario() -> None:
        await wiring.bus.publish(_tick())
        with pytest.raises(RuntimeError, match="driver bug below the seam"):
            await wiring.bus.publish(_market_signal())

    asyncio.run(scenario())


def test_a_broken_seam_contract_is_not_reported_as_a_failed_checkpoint() -> None:
    """The non-fill half of the same rule. This path's wrapper spans
    ``Cache.checkpoint``, which writes the store and *then* projects — so a
    failure it did not narrow could report "checkpoint write failed" for a row
    that is already durable."""
    wiring = _wiring(_StoreThatBreaksTheOrderWrite(":memory:"))

    async def scenario() -> None:
        await wiring.bus.publish(_tick())
        with pytest.raises(RuntimeError, match="driver bug below the seam"):
            await wiring.bus.publish(_market_signal())

    asyncio.run(scenario())


def test_a_non_fill_transition_writes_the_order_row_and_no_ledger_row() -> None:
    """A fill is the only transition that moves the ledger, so every other one
    keeps the narrow ``Store.checkpoint`` (ADR-0043 §4).

    Not a redundant restatement of what the ledger holds: routing the whole saga
    through ``checkpoint_ledger`` would still pass every fill assertion in this
    file, while writing an account row on every ``PENDING`` intent and a position
    row for an order that never traded — a partition that reports a traded-flat
    record for a symbol nothing filled on.
    """
    bus, _, store, order_events = _harness()
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        # A BUY LIMIT below the market rests unfilled: PENDING -> SUBMITTED ->
        # LIVE, three checkpoints and not one fill.
        await bus.publish(_limit_signal("41000"))

    asyncio.run(scenario())

    assert [type(ev) for ev in order_events] == [OrderPlaced, OrderSubmitted, OrderLive]
    record = store.get_order(cloid)
    assert record is not None
    assert record.state is OrderState.LIVE
    assert store.all_positions() == []
    # The account row is recovery's genesis seed, untouched: a non-fill
    # transition never re-stamps the cash line.
    account = store.load_account()
    assert account is not None
    assert account.cash == GENESIS


def _fill_report(
    cloid: str, trade_id: str, quantity: str, *, ts_event: int = 1_000, fee: str = "0"
) -> FillReport:
    return FillReport(
        ts_event=ts_event,
        ts_init=ts_event,
        cloid=cloid,
        symbol="BTC",
        trade_id=trade_id,
        quantity=Decimal(quantity),
        price=Decimal("42000"),
        fee=Decimal(fee),
    )


def test_partial_fills_accumulate_to_filled_with_checkpoints() -> None:
    bus, _, store, order_events = _harness(link=SendDies)
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        # The send crashes, leaving the saga in-flight — then
        # the venue's fills arrive in two parts, as a live venue would push them.
        with pytest.raises(SendCrashed):
            await bus.publish(_market_signal())
        await bus.publish(_fill_report(cloid, trade_id="f1", quantity="0.2"))
        await bus.publish(_fill_report(cloid, trade_id="f2", quantity="0.3"))

    asyncio.run(scenario())

    fills = [ev for ev in order_events if isinstance(ev, OrderPartiallyFilled | OrderFilled)]
    assert [type(ev) for ev in fills] == [OrderPartiallyFilled, OrderFilled]
    assert [ev.cum_qty for ev in fills] == [Decimal("0.2"), Decimal("0.5")]

    record = store.get_order(cloid)
    assert record is not None
    assert record.state is OrderState.FILLED
    assert record.cum_qty == Decimal("0.5")
    assert [state for state, _ in store.history(cloid)] == [
        OrderState.PENDING,
        OrderState.PARTIALLY_FILLED,
        OrderState.FILLED,
    ]


def test_a_place_answer_after_a_part_fill_keeps_the_oid_and_publishes_nothing(
    tmp_path: Path,
) -> None:
    # #666: a reconcile fill reached the saga first, then the place answer
    # came. It used to raise on PARTIALLY_FILLED -> LIVE and fault the engine.
    # Now the saga keeps the oid durably and stays where the fill put it.
    db = tmp_path / "saga.db"
    bus, _, store, order_events = _harness(db, link=SendDies)
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        with pytest.raises(SendCrashed):
            await bus.publish(_market_signal())
        await bus.publish(_fill_report(cloid, trade_id="f1", quantity="0.2"))
        await bus.publish(_late_report(cloid, OrderState.LIVE, reconciliation=False))

    asyncio.run(scenario())

    assert not [ev for ev in order_events if isinstance(ev, OrderLive)]
    store.close()
    reopened = SQLiteStore(db)
    try:
        record = reopened.get_order(cloid)
        assert record is not None
        assert (record.state, record.venue_oid) == (OrderState.PARTIALLY_FILLED, "77")
    finally:
        reopened.close()


def test_each_fill_event_carries_the_fee_the_venue_reported_for_that_trade() -> None:
    # The venue is the fee's authority, so the manager propagates rather than
    # derives it — exactly as it already does for the report's ``ts_event`` and
    # ``reconciliation`` (ADR-0036). Per ``trade_id``, so two partials of one
    # order carry two independently reported fees and neither is a running total.
    bus, _, _, order_events = _harness(link=SendDies)
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        with pytest.raises(SendCrashed):
            await bus.publish(_market_signal())
        await bus.publish(_fill_report(cloid, trade_id="f1", quantity="0.2", fee="3.78"))
        await bus.publish(_fill_report(cloid, trade_id="f2", quantity="0.3", fee="5.67"))

    asyncio.run(scenario())

    fills = [ev for ev in order_events if isinstance(ev, OrderPartiallyFilled | OrderFilled)]
    assert [ev.fee for ev in fills] == [Decimal("3.78"), Decimal("5.67")]


def test_a_failed_checkpoint_write_is_an_invariant_violation() -> None:
    bus, _, store, _ = _harness()

    async def scenario() -> None:
        await bus.publish(_tick())
        # A dead store at checkpoint time must fail fast (ADR-0014): the saga
        # may not advance past a write it cannot make durable.
        store.close()
        with pytest.raises(InvariantViolation):
            await bus.publish(_market_signal())

    asyncio.run(scenario())


def test_time_passing_never_transitions_an_in_flight_saga() -> None:
    bus, clock, store, order_events = _harness(link=SendDies)
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        with pytest.raises(SendCrashed):
            await bus.publish(_market_signal())
        # An hour of dead air. A timeout is never a transition (ADR-0007 inv 1):
        # only a venue fact or reconciliation may move an in-flight saga.
        clock.advance_to(1_000 + 3_600_000_000_000)

    asyncio.run(scenario())

    assert store.history(cloid) == [(OrderState.PENDING, 1_000)]
    assert order_events == []


def test_place_signal_drives_placed_submitted_filled_in_order() -> None:
    bus, _, _, order_events = _harness()

    async def scenario() -> None:
        await bus.publish(_tick())
        await bus.publish(_market_signal())

    asyncio.run(scenario())

    assert [type(ev) for ev in order_events] == [OrderPlaced, OrderSubmitted, OrderFilled]


def test_cloid_is_derived_from_the_signal_id() -> None:
    bus, _, _, order_events = _harness()
    expected = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick())
        await bus.publish(_market_signal())

    asyncio.run(scenario())

    assert {ev.cloid for ev in order_events} == {expected}
    assert all(ev.signal_id == "trivial:BTC:1" for ev in order_events)


def test_order_filled_carries_the_fill_details() -> None:
    bus, _, _, order_events = _harness()

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(_market_signal())

    asyncio.run(scenario())

    filled = next(ev for ev in order_events if isinstance(ev, OrderFilled))
    assert filled.price == Decimal("42000")
    assert filled.quantity == Decimal("0.5")
    assert filled.cum_qty == Decimal("0.5")
    assert filled.event_id == f"{filled.cloid}:fill:{filled.trade_id}"


def test_fill_preserves_the_venue_ts_event_while_ts_init_is_engine_time() -> None:
    bus, clock, _, order_events = _harness(link=SendDies)
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        # Leave the saga in-flight (the send crashes), so the
        # order exists in cache to accept a hand-built venue fill.
        with pytest.raises(SendCrashed):
            await bus.publish(_market_signal())
        # The engine receives the fill strictly later than the venue stamped it.
        # On the paper path both clocks coincide, so the gap is only observable
        # by injecting a report whose ts_event predates the clock's current time.
        clock.advance_to(5_000)
        await bus.publish(
            FillReport(
                ts_event=2_000,  # venue fill instant, strictly earlier than now
                ts_init=2_000,
                cloid=cloid,
                symbol="BTC",
                trade_id="f1",
                quantity=Decimal("0.5"),
                price=Decimal("42000"),
            )
        )

    asyncio.run(scenario())

    filled = next(ev for ev in order_events if isinstance(ev, OrderFilled))
    assert filled.ts_event == 2_000  # venue fill instant preserved (when the fact occurred)
    assert filled.ts_init == 5_000  # engine construction time (clock at processing)


def test_partial_fill_ts_event_tracks_each_report_while_ts_init_is_engine_time() -> None:
    bus, clock, _, order_events = _harness(link=SendDies)
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        # In-flight saga, then two venue fills arriving after their own instants,
        # each received at a distinct (later) engine time.
        with pytest.raises(SendCrashed):
            await bus.publish(_market_signal())
        clock.advance_to(5_000)
        await bus.publish(_fill_report(cloid, trade_id="f1", quantity="0.2", ts_event=2_000))
        clock.advance_to(9_000)
        await bus.publish(_fill_report(cloid, trade_id="f2", quantity="0.3", ts_event=4_000))

    asyncio.run(scenario())

    fills = [ev for ev in order_events if isinstance(ev, OrderPartiallyFilled | OrderFilled)]
    assert [type(ev) for ev in fills] == [OrderPartiallyFilled, OrderFilled]
    # Each fill carries its own report's venue instant in ts_event...
    assert [ev.ts_event for ev in fills] == [2_000, 4_000]
    # ...while ts_init is engine construction time, monotonic in receipt order.
    assert [ev.ts_init for ev in fills] == [5_000, 9_000]


def test_duplicate_fill_report_yields_a_single_order_filled() -> None:
    bus, _, _, order_events = _harness()
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick())
        await bus.publish(_market_signal())
        # Redeliver the exact fill (same trade_id -> same event_id): the saga is
        # already FILLED, so this must not publish a second OrderFilled.
        await bus.publish(
            FillReport(
                ts_event=1_000,
                ts_init=1_000,
                cloid=cloid,
                symbol="BTC",
                trade_id=f"{cloid}-1",
                quantity=Decimal("0.5"),
                price=Decimal("42000"),
            )
        )

    asyncio.run(scenario())

    filled = [ev for ev in order_events if isinstance(ev, OrderFilled)]
    assert len(filled) == 1
    assert filled[0].cum_qty == Decimal("0.5")


def test_fill_report_for_an_unknown_cloid_is_dropped() -> None:
    bus, _, _, order_events = _harness()

    async def scenario() -> None:
        # A fill for an order this manager never placed (reconciliation's concern
        # once it lands). It must be dropped silently: no OrderFilled, no raise.
        await bus.publish(
            FillReport(
                ts_event=1_000,
                ts_init=1_000,
                cloid="0xdeadbeef",
                symbol="BTC",
                trade_id="stray-1",
                quantity=Decimal("0.5"),
                price=Decimal("42000"),
            )
        )

    asyncio.run(scenario())

    assert order_events == []


def test_duplicate_signal_does_not_place_a_second_order() -> None:
    bus, _, _, order_events = _harness()

    async def scenario() -> None:
        await bus.publish(_tick())
        await bus.publish(_market_signal(seq=1))
        await bus.publish(_market_signal(seq=1))  # same signal_id -> same cloid

    asyncio.run(scenario())

    # Only the first signal produces a saga; the resent one is a no-op.
    assert [type(ev) for ev in order_events] == [OrderPlaced, OrderSubmitted, OrderFilled]


class _ReadingRecorder:
    """A user's own guard: it approves everything and keeps each reading it gets."""

    def __init__(self) -> None:
        self.readings: list[PreTradeReading] = []

    @property
    def kill_switch_tripped(self) -> bool:
        return False

    def check(self, signal: PlaceSignal, reading: PreTradeReading) -> GuardDecision:
        self.readings.append(reading)
        return Approved(quantity=signal.quantity, price=signal.price)

    def trip_kill_switch(self, reason: str) -> None:
        pass

    def reset_kill_switch(self) -> None:
        pass


def test_the_guard_gets_a_reading_for_the_signals_symbol_and_side() -> None:
    guard = _ReadingRecorder()
    bus = _wiring(SQLiteStore(":memory:"), guard=guard).bus

    async def scenario() -> None:
        await bus.publish(_tick())
        await bus.publish(_market_signal(seq=1))
        await bus.publish(_market_signal(seq=1))  # re-seen: dedup runs before the guard

    asyncio.run(scenario())

    assert [(r.symbol, r.side) for r in guard.readings] == [("BTC", Side.BUY)]


def test_the_reading_holds_the_book_before_the_order_being_checked() -> None:
    guard = _ReadingRecorder()
    bus = _wiring(SQLiteStore(":memory:"), guard=guard).bus

    async def scenario() -> None:
        await bus.publish(_tick())
        await bus.publish(_market_signal(seq=1))  # fills 0.5 on the paper exchange
        await bus.publish(_market_signal(seq=2))

    asyncio.run(scenario())

    # The position cap adds the new order on top of the reading (ADR-0051). A
    # reading that already held the order's own PENDING intent would count it twice.
    assert [(r.account_net_size, r.open_remainder) for r in guard.readings] == [
        (Decimal("0"), Decimal("0")),
        (Decimal("0.5"), Decimal("0")),
    ]


# --- LIMIT resting, cancel, and status handling (issue #13) -----------------


def test_resting_limit_drives_the_saga_to_live() -> None:
    bus, _, store, order_events = _harness()
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        # A BUY LIMIT below the market rests: the venue reports it working, and
        # the manager drives PENDING -> SUBMITTED -> LIVE.
        await bus.publish(_limit_signal("41000"))

    asyncio.run(scenario())

    assert [type(ev) for ev in order_events] == [OrderPlaced, OrderSubmitted, OrderLive]
    record = store.get_order(cloid)
    assert record is not None
    assert record.state is OrderState.LIVE
    assert [state for state, _ in store.history(cloid)] == [
        OrderState.PENDING,
        OrderState.SUBMITTED,
        OrderState.LIVE,
    ]


def test_a_resting_order_row_keeps_the_terms_the_venue_got() -> None:
    # Paper rebuilds its book from these after a restart (#484), so the row must
    # hold the price the venue got, not the strategy's raw price.
    store = SQLiteStore(":memory:")
    spec = InstrumentSpec(
        symbol="BTC", sz_decimals=3, max_decimals=6, max_sig_figs=5, min_notional=Decimal("0")
    )
    guard = RealGuard(specs={"BTC": spec}, store=store, clock=ManualClock(start_ns=1_000))
    wiring = _wiring(store, guard=guard)

    async def scenario() -> None:
        await wiring.bus.publish(_tick("42000"))
        await wiring.bus.publish(_limit_signal("41000.7", post_only=True))

    asyncio.run(scenario())

    record = store.get_order(derive_cloid("trivial:BTC:1"))
    assert record is not None
    assert record.state is OrderState.LIVE
    # Five significant figures, and a BUY rounds down (ADR-0017).
    assert record.price == Decimal("41000")
    assert record.time_in_force is TimeInForce.GTC
    assert record.post_only is True
    assert record.reduce_only is False


def test_duplicate_status_report_yields_a_single_order_live() -> None:
    bus, _, _, order_events = _harness()
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(_limit_signal("41000"))  # rests LIVE
        # Redeliver the venue's LIVE status (same {cloid}:LIVE event_id): the saga
        # already reflects it, so at-least-once delivery must not republish a
        # second OrderLive (ADR-0002 idempotency).
        await bus.publish(
            OrderStatusReport(
                ts_event=1_000,
                ts_init=1_000,
                cloid=cloid,
                symbol="BTC",
                status=OrderState.LIVE,
            )
        )

    asyncio.run(scenario())

    live = [ev for ev in order_events if isinstance(ev, OrderLive)]
    assert len(live) == 1


def test_resting_limit_fills_when_a_later_tick_crosses() -> None:
    bus, _, _, order_events = _harness()

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(_limit_signal("41000"))  # rests LIVE
        await bus.publish(_tick("41000"))  # crosses -> fills

    asyncio.run(scenario())

    assert [type(ev) for ev in order_events] == [
        OrderPlaced,
        OrderSubmitted,
        OrderLive,
        OrderFilled,
    ]


def test_post_only_that_would_cross_is_rejected_with_the_venue_reason() -> None:
    bus, _, store, order_events = _harness()
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        # post_only BUY LIMIT above the market would cross on arrival -> rejected.
        await bus.publish(_limit_signal("43000", post_only=True))

    asyncio.run(scenario())

    rejected = [ev for ev in order_events if isinstance(ev, OrderRejected)]
    assert len(rejected) == 1
    assert rejected[0].reason == "post_only order would cross"
    record = store.get_order(cloid)
    assert record is not None
    assert record.state is OrderState.REJECTED


def test_unfilled_ioc_limit_cancels_straight_from_submitted() -> None:
    bus, _, store, order_events = _harness()
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(_limit_signal("41000", time_in_force=TimeInForce.IOC))

    asyncio.run(scenario())

    # Never LIVE: an unfilled IOC goes SUBMITTED -> CANCELLED.
    assert [type(ev) for ev in order_events] == [OrderPlaced, OrderSubmitted, OrderCancelled]
    record = store.get_order(cloid)
    assert record is not None
    assert record.state is OrderState.CANCELLED


def test_cancel_signal_checkpoints_the_marker_and_cancels_the_derived_cloid() -> None:
    bus, _, store, order_events = _harness()
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(_limit_signal("41000"))  # rests LIVE
        # The strategy cancels by the signal_id it emitted; the manager re-derives
        # the cloid, marks intent durably, and the venue confirms the cancel.
        await bus.publish(_cancel_signal("trivial:BTC:1"))

    asyncio.run(scenario())

    assert isinstance(order_events[-1], OrderCancelled)
    record = store.get_order(cloid)
    assert record is not None
    assert record.state is OrderState.CANCELLED
    # The cancel_requested marker was checkpointed (durable before the send),
    # including the cancel's own signal_id for the seq high-water-mark (ADR-0026).
    assert record.cancel_requested is True
    assert record.cancel_requested_ts is not None
    assert record.cancel_signal_id == "trivial:BTC:2"


def test_a_venue_fill_wins_the_race_and_a_later_cancel_is_a_no_op() -> None:
    bus, _, store, order_events = _harness()
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(_limit_signal("41000"))  # rests LIVE
        # The venue fills the resting order (pushes the fill) before our cancel
        # lands: FILLED is terminal and wins (ADR-0026).
        await bus.publish(_fill_report(cloid, trade_id="v1", quantity="0.5"))
        await bus.publish(_cancel_signal("trivial:BTC:1"))

    asyncio.run(scenario())

    assert isinstance(order_events[-1], OrderFilled)
    record = store.get_order(cloid)
    assert record is not None
    assert record.state is OrderState.FILLED  # the late cancel did not move it


def test_a_late_cancel_ack_on_a_terminal_saga_is_an_idempotent_no_op() -> None:
    bus, _, store, order_events = _harness()
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(_limit_signal("41000"))  # rests LIVE
        # The fill wins the cancel/fill race: FILLED, terminal (ADR-0026).
        await bus.publish(_fill_report(cloid, trade_id="v1", quantity="0.5"))
        # The venue's ack for the cancel that lost arrives late. A terminal
        # saga absorbs it silently — routing it into Order.apply would raise
        # InvariantViolation on FILLED -> CANCELLED (ADR-0026; #13 R001).
        await bus.publish(
            OrderStatusReport(
                ts_event=2_000,
                ts_init=2_000,
                cloid=cloid,
                symbol="BTC",
                status=OrderState.CANCELLED,
                reason="cancel acknowledged",
            )
        )

    asyncio.run(scenario())

    assert isinstance(order_events[-1], OrderFilled)
    assert not [ev for ev in order_events if isinstance(ev, OrderCancelled)]
    record = store.get_order(cloid)
    assert record is not None
    assert record.state is OrderState.FILLED


def _late_report(cloid: str, status: OrderState, *, reconciliation: bool) -> OrderStatusReport:
    return OrderStatusReport(
        ts_event=2_000,
        ts_init=2_000,
        cloid=cloid,
        symbol="BTC",
        status=status,
        venue_oid="77",
        reconciliation=reconciliation,
    )


_CLOID_1 = derive_cloid("trivial:BTC:1")


def _ended(status: OrderState, *, reconciliation: bool) -> OrderStatusReport:
    """A status with no oid that ends the saga, as reconcile or the venue sends it."""
    return OrderStatusReport(
        ts_event=1_500,
        ts_init=1_500,
        cloid=_CLOID_1,
        symbol="BTC",
        status=status,
        reconciliation=reconciliation,
    )


# What ends a saga before its place answer comes. Every report carries no oid,
# as reconcile's fills and verdicts do, so only the late answer can supply one.
_ENDINGS: dict[OrderState, list[ExecutionReport]] = {
    # The order filled at the venue before its answer reached the saga (#666).
    OrderState.FILLED: [_fill_report(_CLOID_1, trade_id="v1", quantity="0.5")],
    # An IOC filled in part, and the venue cancelled the rest.
    OrderState.CANCELLED: [
        _fill_report(_CLOID_1, trade_id="v1", quantity="0.2"),
        _ended(OrderState.CANCELLED, reconciliation=True),
    ],
    # The engine proved the order never landed.
    OrderState.FAILED: [_ended(OrderState.FAILED, reconciliation=True)],
    # The venue answered the place with a rejection.
    OrderState.REJECTED: [_ended(OrderState.REJECTED, reconciliation=False)],
}


def _place_answer_lines(
    ending: OrderState, late: OrderStatusReport
) -> tuple[Order | None, list[MutableMapping]]:
    """End an in-flight saga in ``ending``, then deliver ``late`` against it.
    Returns the durable saga and the ``order.place_answer_after_terminal`` lines."""
    bus, _, store, _ = _harness(link=SendDies)

    async def scenario() -> None:
        with pytest.raises(SendCrashed):
            await bus.publish(_market_signal())  # in flight, SUBMITTED
        for report in _ENDINGS[ending]:
            await bus.publish(report)
        await bus.publish(late)

    with capture_events() as events:
        asyncio.run(scenario())
    lines = [e for e in events if e["event"] == "order.place_answer_after_terminal"]
    return store.get_order(_CLOID_1), lines


@pytest.mark.parametrize("ending", [OrderState.FILLED, OrderState.CANCELLED])
def test_a_place_answer_after_the_venue_ended_the_order_keeps_its_oid(
    ending: OrderState,
) -> None:
    # #666: the venue's fills reached the saga before the place answer. The
    # venue order is over, so nothing rests and there is no stray to report.
    # The terminal saga stays put and keeps the oid only the answer carries
    # (ADR-0026, ADR-0011 inv 2).
    late = _late_report(_CLOID_1, OrderState.LIVE, reconciliation=False)
    saga, lines = _place_answer_lines(ending, late)

    assert saga is not None
    assert (saga.state, saga.venue_oid) == (ending, "77")
    assert lines == []


@pytest.mark.parametrize("ending", [OrderState.FAILED, OrderState.REJECTED])
def test_a_place_answer_on_a_saga_that_never_landed_is_logged_and_never_applied(
    ending: OrderState,
) -> None:
    # The engine holds that the venue never took the order, yet the venue says
    # it did. The saga stays put (ADR-0026), and the line tells the operator an
    # order may rest that the engine no longer tracks. The stray pass cancels
    # it (ADR-0063).
    late = _late_report(_CLOID_1, OrderState.LIVE, reconciliation=False)
    saga, lines = _place_answer_lines(ending, late)

    assert saga is not None
    assert (saga.state, saga.venue_oid) == (ending, None)
    [line] = lines
    assert (line["saga_state"], line["venue_oid"], line["cloid"]) == (
        ending.value,
        "77",
        _CLOID_1,
    )


@pytest.mark.parametrize(
    ("status", "reconciliation"),
    [(OrderState.CANCELLED, False), (OrderState.LIVE, True)],
    ids=["cancel-ack", "reconciler-verdict"],
)
def test_other_late_reports_on_a_terminal_saga_log_no_place_answer(
    status: OrderState, reconciliation: bool
) -> None:
    # A FAILED saga logs a place answer. A late cancel ack or
    # a reconciler verdict reaching it is routine. Neither is a place answer.
    late = _late_report(_CLOID_1, status, reconciliation=reconciliation)
    _, lines = _place_answer_lines(OrderState.FAILED, late)

    assert lines == []


def test_cancel_signal_for_an_unknown_order_is_a_benign_no_op() -> None:
    bus, _, _, order_events = _harness()

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        # No order was ever placed for this target: nothing to cancel, nothing raised.
        await bus.publish(_cancel_signal("trivial:BTC:999"))

    asyncio.run(scenario())

    assert order_events == []


def _foreign_cancel_signal(target_signal_id: str) -> CancelSignal:
    """A cancel from strategy ``other`` for an order it did not place (#740)."""
    return CancelSignal(
        ts_event=1_000,
        ts_init=1_000,
        strategy_id="other",
        symbol="BTC",
        seq=5,
        target_signal_id=target_signal_id,
    )


def test_a_strategy_cannot_cancel_another_strategys_order() -> None:
    bus, _, store, order_events = _harness()

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(_limit_signal("41000"))  # trivial's order rests LIVE
        # A signal_id is deterministic, so "other" can build trivial's by hand.
        await bus.publish(_foreign_cancel_signal("trivial:BTC:1"))

    asyncio.run(scenario())

    assert not any(isinstance(event, OrderCancelled) for event in order_events)
    record = store.get_order(derive_cloid("trivial:BTC:1"))
    assert record is not None
    assert record.state is OrderState.LIVE
    assert record.cancel_requested is False
    assert record.cancel_signal_id is None
    # The foreign seq is never written onto the owner's record.
    assert store.seq_high_water() == {"trivial": 1}


@pytest.mark.parametrize("filled", [False, True], ids=["live_target", "filled_target"])
def test_a_foreign_cancel_is_reported_as_a_strategy_bug(filled: bool) -> None:
    bus, _, store, _ = _harness()
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(_limit_signal("41000"))  # rests LIVE
        if filled:
            # The bug is the same whether or not the order is still open.
            await bus.publish(_fill_report(cloid, trade_id="v1", quantity="0.5"))
        await bus.publish(_foreign_cancel_signal("trivial:BTC:1"))

    with capture_events() as events:
        asyncio.run(scenario())

    # Without this, a fill that never applied would leave the order LIVE and
    # the filled case would prove nothing new.
    record = store.get_order(cloid)
    assert record is not None
    assert record.state is (OrderState.FILLED if filled else OrderState.LIVE)
    lines = [e for e in events if e["event"] == "strategy.foreign_cancel"]
    assert len(lines) == 1
    assert lines[0]["log_level"] == "warning"
    assert lines[0]["strategy_id"] == "other"
    assert lines[0]["target_signal_id"] == "trivial:BTC:1"
    assert lines[0]["owner_strategy_id"] == "trivial"
    assert lines[0]["cloid"] == cloid


def _cancel_all_signal(*, seq: int) -> CancelAllSignal:
    return CancelAllSignal(
        ts_event=1_000, ts_init=1_000, strategy_id="trivial", symbol="BTC", seq=seq
    )


def test_a_cancel_all_leaves_an_order_sent_after_it_open() -> None:
    bus, _, store, order_events = _harness()

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(_limit_signal("41000", seq=1))
        await bus.publish(_limit_signal("41000", seq=3))
        # The cancel all with seq 2 arrives after the order with seq 3, as on a
        # redelivery or a replay. Seq 3 was sent after it, so it stays open (ADR-0055).
        await bus.publish(_cancel_all_signal(seq=2))

    asyncio.run(scenario())

    earlier = store.get_order(derive_cloid("trivial:BTC:1"))
    later = store.get_order(derive_cloid("trivial:BTC:3"))
    assert earlier is not None and earlier.state is OrderState.CANCELLED
    assert later is not None and later.state is OrderState.LIVE
    assert later.cancel_requested is False
    cancelled = [ev.cloid for ev in order_events if isinstance(ev, OrderCancelled)]
    assert cancelled == [derive_cloid("trivial:BTC:1")]


class _CancelsLost(VenueLink):
    """Every cancel is lost on the way to the venue, so the order stays open."""

    def __init__(self, venue: Exchange) -> None:
        super().__init__(venue)
        self.cancels_sent: list[OrderRef | ExternalOrderRef] = []

    async def cancel(self, refs: Sequence[OrderRef | ExternalOrderRef]) -> None:
        self.cancels_sent.extend(refs)


def test_a_redelivered_cancel_all_sends_no_cancel_twice() -> None:
    links: list[_CancelsLost] = []

    def link(venue: PaperExchange) -> Exchange:
        links.append(_CancelsLost(venue))
        return links[-1]

    wiring = _wiring(SQLiteStore(":memory:"), link=link)

    async def scenario() -> None:
        await wiring.bus.publish(_tick("42000"))
        await wiring.bus.publish(_limit_signal("41000", seq=1))
        await wiring.bus.publish(_cancel_all_signal(seq=2))
        # The first cancel was lost, so the order is still open with its marker.
        # A redelivery of the same cancel all must not send it again (ADR-0055).
        await wiring.bus.publish(_cancel_all_signal(seq=2))

    asyncio.run(scenario())

    order = wiring.store.get_order(derive_cloid("trivial:BTC:1"))
    assert order is not None
    assert links[0].cancels_sent == [OrderRef.of(order)]
    assert order.state is OrderState.LIVE
    assert order.cancel_signal_id == "trivial:BTC:2"


def test_a_newer_cancel_all_resends_the_cancel_for_an_order_still_open() -> None:
    links: list[_CancelsLost] = []

    def link(venue: PaperExchange) -> Exchange:
        links.append(_CancelsLost(venue))
        return links[-1]

    wiring = _wiring(SQLiteStore(":memory:"), link=link)

    async def scenario() -> None:
        await wiring.bus.publish(_tick("42000"))
        await wiring.bus.publish(_limit_signal("41000", seq=1))
        await wiring.bus.publish(_cancel_all_signal(seq=2))
        # The first cancel was lost. A newer cancel all is how a strategy retries,
        # so it sends the cancel again and takes over the marker (ADR-0055).
        await wiring.bus.publish(_cancel_all_signal(seq=3))

    asyncio.run(scenario())

    order = wiring.store.get_order(derive_cloid("trivial:BTC:1"))
    assert order is not None
    assert links[0].cancels_sent == [OrderRef.of(order), OrderRef.of(order)]
    assert order.cancel_signal_id == "trivial:BTC:3"


def test_a_cancel_all_goes_out_while_the_kill_switch_is_tripped() -> None:
    store = SQLiteStore(":memory:")
    spec = InstrumentSpec(symbol="BTC", sz_decimals=3, max_decimals=6, min_notional=Decimal("0"))
    guard = RealGuard(specs={"BTC": spec}, store=store, clock=ManualClock(start_ns=1_000))
    wiring = _wiring(store, guard=guard)

    async def scenario() -> None:
        await wiring.bus.publish(_tick("42000"))
        await wiring.bus.publish(_limit_signal("41000", seq=1))
        # The kill switch halts new places only. A tripped engine must still be
        # able to take its orders off the book (ADR-0055, ADR-0053).
        guard.trip_kill_switch("test")
        await wiring.bus.publish(_cancel_all_signal(seq=2))

    asyncio.run(scenario())

    order = wiring.store.get_order(derive_cloid("trivial:BTC:1"))
    assert order is not None
    assert order.state is OrderState.CANCELLED


class _CancelCalls(VenueLink):
    """Records the refs of each ``cancel`` call, then lets the venue cancel them."""

    def __init__(self, venue: Exchange) -> None:
        super().__init__(venue)
        self.calls: list[list[OrderRef | ExternalOrderRef]] = []

    async def cancel(self, refs: Sequence[OrderRef | ExternalOrderRef]) -> None:
        self.calls.append(list(refs))
        await super().cancel(refs)


def test_a_cancel_all_sends_every_cancel_in_one_call() -> None:
    links: list[_CancelCalls] = []

    def link(venue: PaperExchange) -> Exchange:
        links.append(_CancelCalls(venue))
        return links[-1]

    wiring = _wiring(SQLiteStore(":memory:"), link=link)

    async def scenario() -> None:
        await wiring.bus.publish(_tick("42000"))
        for seq in (1, 2, 3):
            await wiring.bus.publish(_limit_signal("41000", seq=seq))
        # One call lets Hyperliquid take the whole cancel all as one request (ADR-0055).
        await wiring.bus.publish(_cancel_all_signal(seq=4))

    asyncio.run(scenario())

    orders = [wiring.store.get_order(derive_cloid(f"trivial:BTC:{seq}")) for seq in (1, 2, 3)]
    assert all(order is not None and order.state is OrderState.CANCELLED for order in orders)
    assert links[0].calls == [[OrderRef.of(order) for order in orders if order is not None]]


class _MarksAtSend(VenueLink):
    """Records each ``cancel`` call, and whether the store held each saga's mark by then.

    It sends nothing on, because the test asks only what left and what was durable.
    """

    def __init__(self, venue: Exchange, store: SQLiteStore) -> None:
        super().__init__(venue)
        self._store = store
        self.calls: list[list[OrderRef | ExternalOrderRef]] = []
        self.marked: list[bool] = []

    async def cancel(self, refs: Sequence[OrderRef | ExternalOrderRef]) -> None:
        self.calls.append(list(refs))
        for ref in refs:
            stored = None if isinstance(ref, ExternalOrderRef) else self._store.get_order(ref.cloid)
            if stored is not None:
                self.marked.append(stored.cancel_requested)


def test_an_operator_cancel_marks_every_saga_durably_before_its_one_send() -> None:
    store = SQLiteStore(":memory:")
    links: list[_MarksAtSend] = []

    def link(venue: PaperExchange) -> Exchange:
        links.append(_MarksAtSend(venue, store))
        return links[-1]

    wiring = _wiring(store, link=link)
    first, second = derive_cloid("trivial:BTC:1"), derive_cloid("trivial:BTC:2")

    async def scenario() -> None:
        await wiring.bus.publish(_tick("42000"))
        for seq in (1, 2):
            await wiring.bus.publish(_limit_signal("41000", seq=seq))
        await wiring.manager.cancel_for_operator(
            [
                VenueOpenOrder(symbol="BTC", cloid=first),
                VenueOpenOrder(symbol="BTC", cloid=second),
                # A cloid with no saga here, and an order the engine never placed.
                VenueOpenOrder(symbol="BTC", cloid="0xnosaga", venue_oid="7"),
                ExternalOrderRef(symbol="BTC", venue_oid="9"),
            ]
        )

    asyncio.run(scenario())

    sagas = [wiring.cache.get_order(cloid) for cloid in (first, second)]
    assert all(saga is not None for saga in sagas)
    assert links[0].calls == [
        [
            *(OrderRef.of(saga) for saga in sagas if saga is not None),
            OrderRef(cloid="0xnosaga", symbol="BTC", venue_oid="7"),
            ExternalOrderRef(symbol="BTC", venue_oid="9"),
        ]
    ]
    # Durable before the send, so a crash between the two never lets reconcile
    # judge the order a ghost and mark it REJECTED.
    assert links[0].marked == [True, True]


class _Sends(VenueLink):
    """Records each place and cancel by cloid, in order, then lets the venue act."""

    def __init__(self, venue: Exchange) -> None:
        super().__init__(venue)
        self.sent: list[tuple[str, str | None]] = []

    async def place(self, order: PlaceOrder) -> None:
        self.sent.append(("place", order.cloid))
        await super().place(order)

    async def cancel(self, refs: Sequence[OrderRef | ExternalOrderRef]) -> None:
        self.sent.extend(("cancel", getattr(ref, "cloid", None)) for ref in refs)
        await super().cancel(refs)


def test_an_exit_run_denies_a_strategy_place_but_sends_its_cancel_and_the_operator_close() -> None:
    store = SQLiteStore(":memory:")
    first = _wiring(store)

    async def strategy_life() -> None:
        await first.bus.publish(_tick("42000"))
        await first.bus.publish(_market_signal(seq=1))
        await first.bus.publish(_limit_signal("41000", seq=2))

    asyncio.run(strategy_life())

    links: list[_Sends] = []

    def link(venue: PaperExchange) -> Exchange:
        links.append(_Sends(venue))
        return links[-1]

    exit_life = _wiring(store, link=link, exit_run=True)
    close = PlaceSignal(
        ts_event=1_000,
        ts_init=1_000,
        strategy_id=OPERATOR,
        symbol="BTC",
        seq=1,
        side=Side.SELL,
        quantity=Decimal("0.5"),
        order_type=OrderType.MARKET,
        time_in_force=TimeInForce.IOC,
        reduce_only=True,
    )

    async def exit_run() -> None:
        await exit_life.bus.publish(_tick("42000"))
        # A strategy signal a crashed life never handled, replayed at boot.
        await exit_life.bus.publish(_limit_signal("41000", seq=3))
        # A cancel cannot add exposure, so it still goes out.
        await exit_life.bus.publish(_cancel_signal("trivial:BTC:2", seq=4))
        await exit_life.bus.publish(close)

    asyncio.run(exit_run())

    replayed = store.get_order(derive_cloid("trivial:BTC:3"))
    assert replayed is not None and replayed.state is OrderState.DENIED
    assert links[0].sent == [
        ("cancel", derive_cloid("trivial:BTC:2")),
        ("place", derive_cloid(close.signal_id)),
    ]


@dataclass(frozen=True, slots=True, kw_only=True)
class _UnknownSignal(Signal):
    """A signal type the manager has no branch for."""


def test_a_signal_type_the_manager_does_not_know_faults() -> None:
    wiring = _wiring(SQLiteStore(":memory:"))
    signal = _UnknownSignal(
        ts_event=1_000, ts_init=1_000, strategy_id="trivial", symbol="BTC", seq=1
    )

    # Dropping it would lose the strategy's intent with no trace (invariant 13).
    with pytest.raises(InvariantViolation, match="_UnknownSignal"):
        asyncio.run(wiring.bus.publish(signal))


async def _record(sink: list, event: object) -> None:
    sink.append(event)


@pytest.mark.parametrize(
    ("signal", "state"),
    [
        # A GTC limit rests, so the restart loads it back into memory.
        (_limit_signal("41000"), OrderState.LIVE),
        # A market order fills, so the restart leaves it in the store. Only the
        # store read finds it. Without that read, the venue gets a second real
        # order under the same cloid (issue #728).
        (_market_signal(), OrderState.FILLED),
    ],
    ids=["working", "finished"],
)
def test_a_restart_rebuilt_cache_dedups_a_redelivered_place_signal(
    signal: PlaceSignal, state: OrderState
) -> None:
    bus, _, store, _ = _harness()
    cloid = derive_cloid("trivial:BTC:1")

    async def first_life() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(signal)

    asyncio.run(first_life())
    record = store.get_order(cloid)
    assert record is not None and record.state is state

    # Crash: every in-memory component dies; only the store survives. The
    # second life rebuilds the projection from it (ADR-0009 recovery step 2).
    bus2 = InMemoryBus()
    clock2 = ManualClock(start_ns=2_000)
    exchange2 = PaperExchange(
        bus=bus2,
        clock=clock2,
        fill_model=ImmediateFillModel(),
        genesis_collateral=GENESIS,
        account_net=dict,
        applied_fills=lambda cloid: (),
        resting_orders=list,
    )
    checkpointer2 = checkpointer(store, clock=clock2)
    checkpointer2.recover()
    manager2 = ExecutionManager(bus=bus2, exchange=exchange2, checkpointer=checkpointer2)
    bus2.subscribe(Signal, manager2.on_signal)
    bus2.subscribe(ExecutionReport, manager2.on_execution_report)
    second_life_events: list[OrderEvent] = []
    bus2.subscribe(OrderEvent, lambda ev: _record(second_life_events, ev))
    history_before = store.history(cloid)

    # At-least-once redelivery of the same signal across the restart: the
    # rebuilt projection recognizes the cloid — never a second placement.
    asyncio.run(bus2.publish(signal))

    assert second_life_events == []
    assert store.history(cloid) == history_before


def test_a_resolved_terminal_keeps_the_oid_the_venues_ack_recorded() -> None:
    """A reconciler verdict carries no ``venue_oid``, so the saga's own is the
    only one there is (ADR-0010/0011).

    ``Reconciler._verdict`` mints its synthetic ``OrderStatusReport`` without the
    field, and it defaults ``None`` — so the id on the published terminal is the
    one the venue's ack put on the saga and the envelope declined to overwrite.
    Losing it would be silent: the event publishes either way, and an operator
    reading the audit trail for a ghost-resolved order would simply find nothing
    to look the order up by at the venue.

    The ``LIVE`` saga is put back rather than driven, because no venue in this
    suite can produce the state: ``PaperExchange`` supplies no oid at all, and a
    second ``LIVE`` report carrying one dedups on ``{cloid}:LIVE`` before
    ``Order.apply`` reaches the assignment. This is the shape a restart leaves —
    a durable acked order rebuilt into the cache, then resolved by a cycle that
    found it gone.

    Verified discriminating: against an envelope that takes the report's
    ``venue_oid`` unconditionally the assertion fails on ``None``.
    """
    wiring = _wiring(SQLiteStore(":memory:"))
    cloid = derive_cloid("trivial:BTC:1")
    acked = Order.restore(
        cloid=cloid,
        strategy_id="trivial",
        signal_id="trivial:BTC:1",
        symbol="BTC",
        side=Side.BUY,
        quantity=Decimal("0.5"),
        order_type=OrderType.LIMIT,
        state=OrderState.LIVE,
        cum_qty=Decimal("0"),
        venue_oid="0x7f3a",
        reason=None,
        cancel_requested=False,
        cancel_requested_ts=None,
        cancel_signal_id=None,
        # The three the saga already reflects, and deliberately not the terminal
        # below — a dedup set carrying it would make this case pass by silence.
        applied_event_ids=(f"{cloid}:PENDING", f"{cloid}:SUBMITTED", f"{cloid}:LIVE"),
    )
    wiring.checkpointer.checkpoint(acked)

    async def scenario() -> None:
        # Byte for byte what ``Reconciler._resolve_ghost`` publishes for an order
        # that vanished from the venue: provenance-flagged, reason-carrying, and
        # no venue oid.
        await wiring.bus.publish(
            OrderStatusReport(
                ts_event=2_000,
                ts_init=2_000,
                cloid=cloid,
                symbol="BTC",
                status=OrderState.REJECTED,
                reason="reconciliation: ghost: vanished from the venue",
                reconciliation=True,
            )
        )

    asyncio.run(scenario())

    rejected = [ev for ev in wiring.order_events if isinstance(ev, OrderRejected)]
    assert len(rejected) == 1
    assert rejected[0].venue_oid == "0x7f3a"
    # Provenance rides the same envelope, and it is the field that says an
    # operator is reading a reconciler's verdict rather than a venue push.
    assert rejected[0].reconciliation is True
    assert rejected[0].reason == "reconciliation: ghost: vanished from the venue"


def test_a_status_carrying_a_fresher_oid_puts_it_on_the_published_event() -> None:
    """The other arm of the same rule, and the pair is what makes either mean
    something: the saga starts with no oid, so the id on the terminal can only
    have come from the report.

    ``PaperExchange`` is an in-process venue and mints no oids — which is why the
    ``LIVE`` beside it carries ``None`` and the assertion is not vacuous. The
    ``CANCELLED`` is the shape a real venue's cancel-ack arrives in.

    Verified discriminating: against an envelope that always reads the order's
    own the terminal comes back ``None``.
    """
    bus, _, _, order_events = _harness()
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick("42000"))
        await bus.publish(_limit_signal("41000"))  # rests LIVE, with no oid
        await bus.publish(
            OrderStatusReport(
                ts_event=2_000,
                ts_init=2_000,
                cloid=cloid,
                symbol="BTC",
                status=OrderState.CANCELLED,
                venue_oid="0x9f21",
            )
        )

    asyncio.run(scenario())

    live = [ev for ev in order_events if isinstance(ev, OrderLive)]
    cancelled = [ev for ev in order_events if isinstance(ev, OrderCancelled)]
    assert len(live) == 1 and live[0].venue_oid is None
    assert len(cancelled) == 1 and cancelled[0].venue_oid == "0x9f21"


def _stochastic_harness(
    fill_model: object,
) -> tuple[InMemoryBus, ManualClock, SQLiteStore, list[OrderEvent]]:
    bus = InMemoryBus()
    clock = ManualClock(start_ns=1_000)
    store = SQLiteStore(":memory:")
    exchange = PaperExchange(
        bus=bus,
        clock=clock,
        fill_model=fill_model,  # type: ignore[arg-type]
        genesis_collateral=GENESIS,
        account_net=dict,
        applied_fills=lambda cloid: (),
        resting_orders=list,
    )
    manager = ExecutionManager(
        bus=bus, exchange=exchange, checkpointer=checkpointer(store, clock=clock)
    )

    bus.subscribe(Signal, manager.on_signal)
    bus.subscribe(ExecutionReport, manager.on_execution_report)

    order_events: list[OrderEvent] = []
    bus.subscribe(OrderEvent, lambda ev: _record(order_events, ev))
    return bus, clock, store, order_events


def test_stochastic_partials_drive_the_saga_from_live_to_filled() -> None:
    """The acceptance criterion end-to-end: a resting GTC LIMIT that the
    StochasticFillModel partial-fills across crossing ticks drives the real
    saga LIVE → PARTIALLY_FILLED* → FILLED, with a monotonic cum_qty that
    converges to exactly the order size — no report hand-fed, the paper venue
    and the seeded model produce every fill."""
    model = StochasticFillModel(
        rng=random.Random(0),
        clock=ManualClock(),
        params=StochasticParams(prob_fill_on_limit=1.0, partial_fill_fraction=Decimal("0.4")),
    )
    bus, _, store, order_events = _stochastic_harness(model)
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        await bus.publish(_tick("42000"))  # above the limit: the order rests
        await bus.publish(_limit_signal("41000"))  # GTC BUY, qty 0.5, rests LIVE
        for _ in range(3):
            await bus.publish(_tick("41000"))  # crossing ticks: 0.2, 0.2, 0.1

    asyncio.run(scenario())

    fills = [ev for ev in order_events if isinstance(ev, OrderPartiallyFilled | OrderFilled)]
    assert [type(ev) for ev in fills] == [
        OrderPartiallyFilled,
        OrderPartiallyFilled,
        OrderFilled,
    ]
    cum = [ev.cum_qty for ev in fills]
    assert cum == sorted(cum)  # monotonic
    assert cum == [Decimal("0.2"), Decimal("0.4"), Decimal("0.5")]

    record = store.get_order(cloid)
    assert record is not None
    assert record.state is OrderState.FILLED
    assert record.cum_qty == Decimal("0.5")
    assert [state for state, _ in store.history(cloid)] == [
        OrderState.PENDING,
        OrderState.SUBMITTED,
        OrderState.LIVE,
        OrderState.PARTIALLY_FILLED,
        OrderState.PARTIALLY_FILLED,
        OrderState.FILLED,
    ]


def test_a_fill_the_ledger_would_refuse_never_moves_the_saga_first() -> None:
    """The fill path crosses two aggregates, and the saga is the one it reaches
    first — so the saga is where a bookable fill has to be judged, not only at
    the ledger it ends up in.

    ``Order.record_fill`` accumulates ``cum_qty``, picks the terminal from it and
    burns the ``trade_id``; ``Position.apply`` refuses a non-positive quantity
    (#208, ADR-0047). Run in that order, a bad quantity advances the saga and
    only then faults, which spends the one thing the refusal was supposed to
    protect: the venue's own ``trade_id``. The trade comes back corrected — or
    simply comes back — and the saga now reads it as a redelivery of a fill it
    never booked, so the quantity is silently dropped rather than accounted.

    ADR-0047 §3 refuses defence in depth, and this is not that: the rule is
    stated twice because the path crosses **two aggregates**, each of which is
    independently corrupted without it, which is the case that ADR's Consequences
    leave open to this issue. ``Position.apply`` keeps its own because the
    reconciler's synthetics reach it with no saga in front of them at all.

    Contained today only because the process faults either way. That containment
    is not the behavior — a restart replaying an unburned saga is.
    """
    wiring = _wiring(SQLiteStore(":memory:"), link=SendDies)
    cloid = derive_cloid("trivial:BTC:1")

    async def scenario() -> None:
        with pytest.raises(SendCrashed):
            await wiring.bus.publish(_market_signal())  # the send crashes
        await wiring.bus.publish(_fill_report(cloid, trade_id="f1", quantity="0.2"))
        with pytest.raises(InvariantViolation):
            await wiring.bus.publish(_fill_report(cloid, trade_id="f2", quantity="0"))
        # The venue's real f2, arriving after the malformed one carried its id.
        await wiring.bus.publish(_fill_report(cloid, trade_id="f2", quantity="0.3"))

    asyncio.run(scenario())

    order = wiring.cache.get_order(cloid)
    assert order is not None
    assert order.state is OrderState.FILLED
    assert order.cum_qty == Decimal("0.5")
    position = wiring.portfolio.position("BTC", strategy_id="trivial")
    assert position is not None
    assert position.size == Decimal("0.5")
