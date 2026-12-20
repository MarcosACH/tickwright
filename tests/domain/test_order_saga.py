"""The ``Order`` saga record and its idempotent ``apply`` (ADR-0007 / ADR-0025).

``apply`` is the single authority for transition legality and dedup: it is a
no-op on an already-reflected ``event_id`` (so duplicate delivery converges) and
raises ``InvariantViolation`` on an illegal transition (fail-fast, ADR-0014). The
tracer exercises the happy-path subset ``PENDING → SUBMITTED → FILLED``.
"""

from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal

import pytest

from tickwright.domain import (
    InvariantViolation,
    LimitOrder,
    MarketOrder,
    Order,
    OrderCancelled,
    OrderDenied,
    OrderFailed,
    OrderFilled,
    OrderLive,
    OrderPartiallyFilled,
    OrderRejected,
    OrderState,
    OrderSubmitted,
    OrderType,
    Side,
    TimeInForce,
    place_order_of,
)


def _order() -> Order:
    return Order(
        cloid="0xabc",
        strategy_id="trivial",
        signal_id="trivial:BTC:1",
        symbol="BTC",
        side=Side.BUY,
        quantity=Decimal("2"),
        order_type=OrderType.MARKET,
    )


def _submitted() -> OrderSubmitted:
    return OrderSubmitted(
        ts_event=1,
        ts_init=1,
        cloid="0xabc",
        strategy_id="trivial",
        signal_id="trivial:BTC:1",
        symbol="BTC",
        venue_oid="oid-1",
    )


def _filled(trade_id: str = "v1", cum_qty: str = "2") -> OrderFilled:
    return OrderFilled(
        ts_event=2,
        ts_init=2,
        cloid="0xabc",
        strategy_id="trivial",
        signal_id="trivial:BTC:1",
        symbol="BTC",
        trade_id=trade_id,
        quantity=Decimal("2"),
        price=Decimal("100"),
        cum_qty=Decimal(cum_qty),
    )


def _live() -> OrderLive:
    return OrderLive(
        ts_event=2,
        ts_init=2,
        cloid="0xabc",
        strategy_id="trivial",
        signal_id="trivial:BTC:1",
        symbol="BTC",
        venue_oid="oid-1",
    )


def _partial(trade_id: str = "v1", quantity: str = "1", cum_qty: str = "1") -> OrderPartiallyFilled:
    return OrderPartiallyFilled(
        ts_event=2,
        ts_init=2,
        cloid="0xabc",
        strategy_id="trivial",
        signal_id="trivial:BTC:1",
        symbol="BTC",
        trade_id=trade_id,
        quantity=Decimal(quantity),
        price=Decimal("100"),
        cum_qty=Decimal(cum_qty),
    )


def test_apply_partial_fill_after_submitted_records_cum_qty() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_partial(trade_id="v1", quantity="1", cum_qty="1"))
    assert order.state is OrderState.PARTIALLY_FILLED
    assert order.cum_qty == Decimal("1")


def test_repeated_partial_fills_self_loop_and_accumulate() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_partial(trade_id="v1", quantity="1", cum_qty="1"))
    order.apply(_partial(trade_id="v2", quantity="0.5", cum_qty="1.5"))
    assert order.state is OrderState.PARTIALLY_FILLED
    assert order.cum_qty == Decimal("1.5")


def test_duplicated_partial_fill_same_trade_id_never_double_counts() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_partial(trade_id="v1", quantity="1", cum_qty="1"))
    # Redelivered: same trade_id -> same event_id -> no-op, cum_qty unchanged.
    assert order.apply(_partial(trade_id="v1", quantity="1", cum_qty="2")) is False
    assert order.cum_qty == Decimal("1")


def test_apply_live_after_submitted_advances_to_live() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_live())
    assert order.state is OrderState.LIVE


def test_live_order_fills_through_partial_to_filled() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_live())
    order.apply(_partial(trade_id="v1", quantity="1", cum_qty="1"))
    order.apply(_filled(trade_id="v2", cum_qty="2"))
    assert order.state is OrderState.FILLED
    assert order.cum_qty == Decimal("2")


def test_live_order_fills_fully_in_one_report() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_live())
    order.apply(_filled())
    assert order.state is OrderState.FILLED


def test_guard_denied_order_terminates_with_reason_before_any_send() -> None:
    order = _order()
    order.apply(
        OrderDenied(
            ts_event=1,
            ts_init=1,
            cloid="0xabc",
            strategy_id="trivial",
            signal_id="trivial:BTC:1",
            symbol="BTC",
            reason="below min notional",
        )
    )
    assert order.state is OrderState.DENIED
    assert order.reason == "below min notional"


def test_venue_rejection_terminates_a_submitted_order_with_reason() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(
        OrderRejected(
            ts_event=2,
            ts_init=2,
            cloid="0xabc",
            strategy_id="trivial",
            signal_id="trivial:BTC:1",
            symbol="BTC",
            reason="perp not listed",
        )
    )
    assert order.state is OrderState.REJECTED
    assert order.reason == "perp not listed"


def test_proven_non_landing_fails_a_submitted_order_with_reason() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(
        OrderFailed(
            ts_event=2,
            ts_init=2,
            cloid="0xabc",
            strategy_id="trivial",
            signal_id="trivial:BTC:1",
            symbol="BTC",
            reason="connection refused before send",
        )
    )
    assert order.state is OrderState.FAILED
    assert order.reason == "connection refused before send"


def _cancelled() -> OrderCancelled:
    return OrderCancelled(
        ts_event=3,
        ts_init=3,
        cloid="0xabc",
        strategy_id="trivial",
        signal_id="trivial:BTC:1",
        symbol="BTC",
    )


def _rejected(reason: str = "venue said no") -> OrderRejected:
    return OrderRejected(
        ts_event=3,
        ts_init=3,
        cloid="0xabc",
        strategy_id="trivial",
        signal_id="trivial:BTC:1",
        symbol="BTC",
        reason=reason,
    )


def test_live_order_can_be_cancelled() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_live())
    order.apply(_cancelled())
    assert order.state is OrderState.CANCELLED


def test_submitted_order_can_cancel_without_ever_resting() -> None:
    # An unfilled IOC LIMIT never rests (LIVE); the venue cancels it straight
    # from SUBMITTED (ADR-0007, extended for the IOC no-fill path).
    order = _order()
    order.apply(_submitted())
    order.apply(_cancelled())
    assert order.state is OrderState.CANCELLED


def test_ghost_live_order_with_no_fills_resolves_to_rejected() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_live())
    order.apply(_rejected(reason="vanished with no fills recorded"))
    assert order.state is OrderState.REJECTED


def test_ghost_partially_filled_order_cancels_with_fills_preserved() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_partial(trade_id="v1", quantity="1", cum_qty="1"))
    order.apply(_cancelled())
    assert order.state is OrderState.CANCELLED
    assert order.cum_qty == Decimal("1")  # recorded fills preserved (ADR-0010)


def test_new_order_starts_pending() -> None:
    order = _order()
    assert order.state is OrderState.PENDING
    assert order.cum_qty == Decimal("0")


def test_apply_submitted_advances_to_submitted_and_records_venue_oid() -> None:
    order = _order()
    order.apply(_submitted())
    assert order.state is OrderState.SUBMITTED
    assert order.venue_oid == "oid-1"


def test_apply_filled_after_submitted_sets_filled_and_cum_qty() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_filled())
    assert order.state is OrderState.FILLED
    assert order.cum_qty == Decimal("2")


def test_apply_is_idempotent_on_a_reapplied_event() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_filled())
    # A redelivered fill (same trade_id -> same event_id) must not double-count.
    order.apply(_filled())
    assert order.state is OrderState.FILLED
    assert order.cum_qty == Decimal("2")


def test_illegal_transition_raises_invariant_violation() -> None:
    order = _order()
    # A fill on a still-PENDING order (never submitted) is not a legal entry.
    with pytest.raises(InvariantViolation):
        order.apply(_filled())


# --- cancel_requested marker: metadata, not a state (ADR-0026) --------------


def test_request_cancel_marks_intent_without_changing_state() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_live())
    assert order.request_cancel(signal_id="trivial:BTC:2", ts_ns=5) is True
    assert order.cancel_requested is True
    assert order.cancel_requested_ts == 5
    # The cancel's own signal_id is retained so a restart can recover the seq
    # high-water-mark and never re-issue it (ADR-0026/0016).
    assert order.cancel_signal_id == "trivial:BTC:2"
    # The marker is metadata: the saga stays LIVE and can still fill.
    assert order.state is OrderState.LIVE


def test_request_cancel_is_idempotent_and_keeps_the_first_request() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_live())
    order.request_cancel(signal_id="trivial:BTC:2", ts_ns=5)
    assert order.request_cancel(signal_id="trivial:BTC:9", ts_ns=9) is False
    # The first request wins: neither timestamp nor signal_id is overwritten.
    assert order.cancel_requested_ts == 5
    assert order.cancel_signal_id == "trivial:BTC:2"


@pytest.mark.parametrize("cancel", [Order.request_cancel, Order.request_cancel_all])
def test_a_cancel_with_a_malformed_id_raises_and_marks_nothing(
    cancel: Callable[..., bool],
) -> None:
    """The cancel's id becomes the order's ``cancel_signal_id``, which every
    later write reads a seq from (#734). So a malformed one is refused before
    the marker is set, as at build (ADR-0014)."""
    order = _order()
    order.apply(_submitted())
    order.apply(_live())
    with pytest.raises(InvariantViolation, match="malformed signal_id"):
        cancel(order, signal_id="cxl-1", ts_ns=5)
    assert order.cancel_requested is False
    assert order.cancel_signal_id is None


def test_request_cancel_on_a_terminal_order_is_a_no_op() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_filled())  # FILLED is terminal
    assert order.request_cancel(signal_id="trivial:BTC:2", ts_ns=5) is False
    assert order.cancel_requested is False
    assert order.cancel_signal_id is None


def test_operator_cancel_marks_an_unmarked_order_and_consumes_no_seq() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_live())
    order.mark_operator_cancel(ts_ns=5)
    assert order.cancel_requested is True
    assert order.cancel_requested_ts == 5
    # The operator sends no strategy signal, so no seq is recorded (ADR-0052).
    assert order.cancel_signal_id is None
    assert order.state is OrderState.LIVE


def test_operator_cancel_marks_an_order_a_strategy_already_marked() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_live())
    order.request_cancel(signal_id="trivial:BTC:2", ts_ns=5)
    order.mark_operator_cancel(ts_ns=9)
    assert order.cancel_requested is True
    # The first request time stays. The strategy's seq stays too, so the seq a
    # restart recovers does not move (ADR-0052).
    assert order.cancel_requested_ts == 5
    assert order.cancel_signal_id == "trivial:BTC:2"


def test_operator_cancel_on_a_terminal_order_is_a_no_op() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_filled())  # FILLED is terminal
    order.mark_operator_cancel(ts_ns=5)
    assert order.cancel_requested is False
    assert order.cancel_requested_ts is None


@pytest.mark.parametrize("seq", [1, 0])
def test_request_cancel_all_skips_an_order_sent_at_or_after_it(seq: int) -> None:
    order = _order()  # sent with seq 1
    order.apply(_submitted())
    order.apply(_live())
    # A cancel all reaches only orders with a lower seq, so a redelivered one can
    # never cancel an order sent after it (ADR-0055).
    assert order.request_cancel_all(signal_id=f"trivial:BTC:{seq}", ts_ns=5) is False
    assert order.cancel_requested is False
    assert order.cancel_signal_id is None


@pytest.mark.parametrize("seq", [3, 4])
def test_request_cancel_all_skips_a_marker_with_the_same_or_a_higher_seq(seq: int) -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_live())
    order.request_cancel_all(signal_id=f"trivial:BTC:{seq}", ts_ns=5)
    # A redelivered cancel all must not send the cancel twice (ADR-0055).
    assert order.request_cancel_all(signal_id="trivial:BTC:3", ts_ns=9) is False
    assert order.cancel_signal_id == f"trivial:BTC:{seq}"


def test_a_newer_cancel_all_takes_the_marker_and_keeps_the_first_time() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_live())
    order.request_cancel(signal_id="trivial:BTC:2", ts_ns=5)
    # The first cancel may never have reached the venue, so a newer cancel all
    # sends again. The first request time stays (ADR-0055).
    assert order.request_cancel_all(signal_id="trivial:BTC:3", ts_ns=9) is True
    assert order.cancel_signal_id == "trivial:BTC:3"
    assert order.cancel_requested_ts == 5


@pytest.mark.parametrize(
    ("signal_id", "cancel_signal_id", "consumed"),
    [
        ("trivial:BTC:4", None, 4),
        ("trivial:BTC:4", "trivial:BTC:9", 9),
        ("trivial:BTC:9", "trivial:BTC:4", 9),
    ],
)
def test_an_order_consumed_the_higher_of_its_place_and_cancel_seqs(
    signal_id: str, cancel_signal_id: str | None, consumed: int
) -> None:
    """A cancel consumes a seq too, so a restart must not reuse it (ADR-0026).
    The store raises the seq record to this on every order write (#734)."""
    order = replace(_order(), signal_id=signal_id, cancel_signal_id=cancel_signal_id)
    assert order.consumed_seq == consumed


@pytest.mark.parametrize(
    ("signal_id", "cancel_signal_id"),
    [
        ("sig-1", None),
        ("trivial:BTC:one", None),
        ("trivial:BTC:1", "cxl-1"),
    ],
)
def test_an_order_with_a_malformed_id_is_refused_where_it_is_built(
    signal_id: str, cancel_signal_id: str | None
) -> None:
    """Every order write reads the seq from these ids (#734). A malformed one
    is an engine bug, so it fails here and faults the engine (ADR-0014). As a
    bare ``ValueError`` from the store, a strategy's containment net would log
    it as a strategy bug and run on (ADR-0024)."""
    with pytest.raises(InvariantViolation, match="malformed signal_id"):
        replace(_order(), signal_id=signal_id, cancel_signal_id=cancel_signal_id)


def test_a_fill_after_cancel_requested_still_transitions_to_filled() -> None:
    order = _order()
    order.apply(_submitted())
    order.apply(_live())
    order.request_cancel(signal_id="trivial:BTC:2", ts_ns=5)
    # The cancel/fill race: the marker is set, but a venue fill still wins the
    # race to a terminal state (ADR-0026). The marker does not block it.
    order.apply(_filled())
    assert order.state is OrderState.FILLED
    assert order.cancel_requested is True  # marker preserved, just not a state


# --- record_fill: Order owns fill accounting (ADR-0007) ---------------------


def test_record_fill_for_the_full_quantity_returns_order_filled() -> None:
    order = _order()
    order.apply(_submitted())
    event = order.record_fill(
        trade_id="v1", quantity=Decimal("2"), price=Decimal("100"), ts_event=2, ts_init=2
    )
    assert isinstance(event, OrderFilled)
    assert order.state is OrderState.FILLED
    assert order.cum_qty == Decimal("2")


def test_record_fill_leaving_quantity_working_returns_partially_filled() -> None:
    order = _order()
    order.apply(_submitted())
    event = order.record_fill(
        trade_id="v1", quantity=Decimal("0.5"), price=Decimal("100"), ts_event=2, ts_init=2
    )
    assert isinstance(event, OrderPartiallyFilled)
    assert order.state is OrderState.PARTIALLY_FILLED
    assert order.cum_qty == Decimal("0.5")


def test_record_fill_builds_the_event_from_the_orders_identity_and_the_fill() -> None:
    order = _order()
    order.apply(_submitted())  # records venue_oid "oid-1"
    event = order.record_fill(
        trade_id="v1", quantity=Decimal("2"), price=Decimal("100"), ts_event=7, ts_init=8
    )
    assert event is not None
    assert event.cloid == "0xabc"
    assert event.strategy_id == "trivial"
    assert event.signal_id == "trivial:BTC:1"
    assert event.symbol == "BTC"
    assert event.venue_oid == "oid-1"
    assert event.trade_id == "v1"
    assert event.quantity == Decimal("2")
    assert event.price == Decimal("100")
    assert event.cum_qty == Decimal("2")
    assert event.ts_event == 7
    assert event.ts_init == 8


def test_record_fill_accumulates_parts_and_converges_to_filled() -> None:
    order = _order()
    order.apply(_submitted())
    first = order.record_fill(
        trade_id="v1", quantity=Decimal("1.5"), price=Decimal("100"), ts_event=2, ts_init=2
    )
    second = order.record_fill(
        trade_id="v2", quantity=Decimal("0.5"), price=Decimal("100"), ts_event=3, ts_init=3
    )
    assert isinstance(first, OrderPartiallyFilled)
    assert isinstance(second, OrderFilled)
    assert order.state is OrderState.FILLED
    assert order.cum_qty == Decimal("2")


def test_record_fill_dedups_a_redelivered_trade_id_without_double_counting() -> None:
    order = _order()
    order.apply(_submitted())
    order.record_fill(
        trade_id="v1", quantity=Decimal("1"), price=Decimal("100"), ts_event=2, ts_init=2
    )
    # Same trade_id -> same event_id: a deduped no-op returns None, cum_qty held.
    duplicate = order.record_fill(
        trade_id="v1", quantity=Decimal("1"), price=Decimal("100"), ts_event=3, ts_init=3
    )
    assert duplicate is None
    assert order.state is OrderState.PARTIALLY_FILLED
    assert order.cum_qty == Decimal("1")


def test_live_ack_records_its_time_and_a_redelivered_ack_is_a_no_op() -> None:
    # The ack time bounds the reconciler's fill-history read once the venue has
    # dropped the order record (ADR-0011 inv 2, #242). LIVE is only reached
    # from SUBMITTED, so the only way a second ack arrives is a redelivery.
    # It shares the first one's event_id and dedups before it can touch the
    # saga, so the time is never moved.
    order = _order()
    order.apply(_submitted())
    assert order.acked_ts_ns is None
    order.apply(_live())
    assert order.acked_ts_ns == 2
    redelivered = OrderLive(
        ts_event=99,
        ts_init=99,
        cloid="0xabc",
        strategy_id="trivial",
        signal_id="trivial:BTC:1",
        symbol="BTC",
        venue_oid="oid-1",
    )
    assert order.apply(redelivered) is False
    assert order.acked_ts_ns == 2


def test_a_place_answer_after_a_fill_records_the_oid_and_moves_no_state() -> None:
    # A fill can reach the saga before the place answer does (#666). The
    # answer then finds the saga past LIVE, so it is not a transition. It
    # still carries the oid, which the saga reads fills by later (ADR-0011
    # inv 2).
    order = _order()
    order.apply(replace(_submitted(), venue_oid=None))
    order.apply(_partial())

    assert order.record_ack(venue_oid="oid-7", ts_ns=5) is True
    assert (order.state, order.cum_qty) == (OrderState.PARTIALLY_FILLED, Decimal("1"))
    assert (order.venue_oid, order.acked_ts_ns) == ("oid-7", 5)
    # A redelivered answer has nothing new, so the caller writes nothing.
    assert order.record_ack(venue_oid="oid-7", ts_ns=9) is False
    assert order.acked_ts_ns == 5


@pytest.mark.parametrize("state", [OrderState.PENDING, OrderState.SUBMITTED])
def test_a_place_answer_before_the_ack_is_a_transition_not_a_late_answer(
    state: OrderState,
) -> None:
    # Before the ack, LIVE is a legal move, and only ``apply`` may make it.
    order = _order()
    if state is OrderState.SUBMITTED:
        order.apply(_submitted())

    with pytest.raises(InvariantViolation):
        order.record_ack(venue_oid="oid-7", ts_ns=5)
    assert order.state is state


def _limit() -> Order:
    return Order(
        cloid="0xabc",
        strategy_id="trivial",
        signal_id="trivial:BTC:1",
        symbol="BTC",
        side=Side.SELL,
        quantity=Decimal("2"),
        order_type=OrderType.LIMIT,
        price=Decimal("101"),
        time_in_force=TimeInForce.GTC,
        post_only=True,
        reduce_only=True,
    )


def test_the_venue_order_for_a_new_saga_carries_its_terms_at_full_size() -> None:
    assert place_order_of(_limit()) == LimitOrder(
        cloid="0xabc",
        symbol="BTC",
        side=Side.SELL,
        quantity=Decimal("2"),
        time_in_force=TimeInForce.GTC,
        price=Decimal("101"),
        post_only=True,
        reduce_only=True,
    )


def test_the_venue_order_for_a_market_saga_drops_a_price_from_before_513() -> None:
    # A market saga holds a price only if a strategy sent one before #513. No
    # venue filled a market order at it, so the venue order carries none.
    order = _limit()
    order.order_type = OrderType.MARKET
    assert place_order_of(order) == MarketOrder(
        cloid="0xabc",
        symbol="BTC",
        side=Side.SELL,
        quantity=Decimal("2"),
        time_in_force=TimeInForce.GTC,
        post_only=True,
        reduce_only=True,
    )


def test_the_venue_order_for_a_partly_filled_saga_works_only_the_size_still_open() -> None:
    # A restarted paper venue rebuilds the order from this. Working the full
    # size again would fill more than the saga asked for (#484).
    order = _limit()
    order.apply(_submitted())
    order.apply(_live())
    order.apply(_partial(quantity="0.5", cum_qty="0.5"))
    assert place_order_of(order).quantity == Decimal("1.5")


def test_the_venue_order_refuses_a_saga_with_no_time_in_force() -> None:
    # A row written before the store kept order terms reads back with none.
    # Every venue order needs one, so guessing it would send terms nobody chose.
    with pytest.raises(InvariantViolation, match="0xabc"):
        place_order_of(_order())


def test_the_venue_order_refuses_a_limit_saga_with_no_price() -> None:
    # The emitter refuses a LIMIT with no price, so a saga holding one is a bug
    # in this process. Every venue would have to check for it otherwise.
    order = _limit()
    order.price = None
    with pytest.raises(InvariantViolation, match="0xabc"):
        place_order_of(order)
