"""Property suite: average-cost accounting, against oracles it does not compute.

Every expectation here is derived a *different way* from the reducer — a sum of
signed quantities, a single notional-weighted division, total proceeds minus
total cost — so a property can genuinely disagree with the code rather than
recompute it. What the aggregate does incrementally, one fill at a time, these
oracles do in one shot.

``_QUANTITIES`` is **total over what the aggregate accepts**: it reaches down to
zero, which ``Position.apply`` refuses (#208), so every property here also
exercises the refusal and the oracles account for a fill that was never booked.
"""

from dataclasses import dataclass
from decimal import Decimal

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from tickwright.domain import (
    InvariantViolation,
    OrderFilled,
    OrderFillEvent,
    Position,
    PositionChange,
    Side,
)

# The relative band an oracle allows, scaled by the magnitude of its own terms.
_WORKING_PRECISION = Decimal("1e-24")
# The quantity that is not a trade. ``_QUANTITIES`` generates it deliberately:
# the aggregate refuses it, so it is a term no oracle may sum (#208).
_NOTHING = Decimal("0")

_PRICES = st.decimals(
    min_value=Decimal("1"), max_value=Decimal("100000"), places=2, allow_nan=False
)
_QUANTITIES = st.decimals(
    min_value=Decimal("0"), max_value=Decimal("1000"), places=3, allow_nan=False
)
_FILLS = st.lists(st.tuples(st.sampled_from(Side), _QUANTITIES, _PRICES), min_size=1, max_size=8)


def _event(index: int, quantity: Decimal, price: Decimal) -> OrderFillEvent:
    return OrderFilled(
        ts_event=1_000,
        ts_init=1_000,
        cloid=f"0x{index}",
        strategy_id="alpha",
        signal_id=f"alpha:BTC:{index}",
        symbol="BTC",
        trade_id=f"f{index}",
        quantity=quantity,
        price=price,
        cum_qty=quantity,
    )


def _offer(
    position: Position, index: int, fill: tuple[Side, Decimal, Decimal]
) -> tuple[PositionChange, ...] | None:
    """Offer one generated fill, holding the aggregate to its precondition.

    Returns the changes booked, or ``None`` for a fill refused as non-positive
    — which is what makes the generator's zero a legal input to every property
    below rather than a value ``_QUANTITIES`` has to exclude (#208). Asserting
    the refusal here rather than swallowing it means every fold in this module
    also checks that a zero is refused, and the oracles drop exactly the terms
    the refusals never booked.
    """
    side, quantity, price = fill
    event = _event(index, quantity, price)
    if quantity > _NOTHING:
        return position.apply(event, side=side)
    # Matched on the message, not just the type: every fill generated here is
    # well-routed, so a refusal naming the *partition* would mean the fold broke
    # somewhere this helper is not looking.
    with pytest.raises(InvariantViolation, match="non-positive quantity"):
        position.apply(event, side=side)
    return None


def _fold(fills: list[tuple[Side, Decimal, Decimal]]) -> Position:
    position = Position(strategy_id="alpha", symbol="BTC")
    for index, fill in enumerate(fills):
        _offer(position, index, fill)
    return position


@dataclass(frozen=True, slots=True)
class _Oracle:
    """An expectation and the agreement band its own terms earn.

    "Oracle" here is the testing sense the module docstring uses — a value
    derived a different way from the code under test — not GLOSSARY.md's oracle
    price.

    The two travel together because they are computed from the same terms, and
    #207 was them drifting apart: the band was scaled by the value instead. The
    aggregate folds one fill at a time, rounding at 28 significant digits on
    every weighted-average division, while the oracles divide once or not at
    all, so the error is inherited from the *intermediates*. A result that
    cancelled down to a fraction of them — a round trip closed near its entry
    realizing cents out of tens of thousands — carries an error its own
    magnitude cannot pay for. Only whatever summed the terms knows how big they
    were, so ``scale`` is settled by the constructors below and never passed in
    by a test.

    ADR-0034's "Tier-1 is exact at venue precision" is a claim about
    venue-quantized quantities, not about an arbitrary generated fold.
    """

    value: Decimal
    scale: Decimal

    def agrees_with(self, actual: Decimal) -> bool:
        """Whether ``actual`` matches to within the working precision, with room
        to spare — the fold and the oracle agree to ~1e-27 relative, never
        bit-for-bit."""
        return abs(actual - self.value) <= max(self.scale, Decimal(1)) * _WORKING_PRECISION


def _weighted_mean(fills: list[tuple[Decimal, Decimal]]) -> _Oracle:
    """Σ(price × qty) / Σ qty in one division — the entry price of an
    accumulating position, computed without touching the reducer.

    Every term the division rounds against is a price, so the dearest of them
    bounds the magnitude the error is carried at.

    A refused fill is not a term: it never reached the reducer, so summing it
    would be an oracle disagreeing with the aggregate over a fill neither of
    them booked. With none left the position never opened, and its untouched
    entry of zero is what the oracle predicts.
    """
    booked = [(q, p) for q, p in fills if q > _NOTHING]
    if not booked:
        return _Oracle(value=_NOTHING, scale=_NOTHING)
    return _Oracle(
        value=sum((p * q for q, p in booked), start=Decimal("0"))
        / sum((q for q, _p in booked), start=Decimal("0")),
        scale=max(p for _q, p in booked),
    )


def _net_proceeds(fills: list[tuple[Side, Decimal, Decimal]]) -> _Oracle:
    """Total taken in less total paid out — what a round trip realized, knowing
    nothing of average cost.

    The band is the **gross** notional, not the netted result: the error rides
    on the legs, and the two differ by orders of magnitude when they cancel.

    Refused fills need no filtering here, unlike ``_weighted_mean``: a
    zero-quantity term contributes zero to a sum of proceeds and zero to the
    band, which is already what a fill the reducer never saw is worth.
    """
    return _Oracle(
        value=sum(
            ((q * p if side is Side.SELL else -q * p) for side, q, p in fills),
            start=Decimal("0"),
        ),
        scale=sum((abs(q * p) for _side, q, p in fills), start=Decimal("0")),
    )


def test_the_band_is_paid_for_by_the_terms_summed_not_by_the_cancelled_result() -> None:
    """#207, pinned on the oracle that was wrong rather than the fold that was right.

    A round trip closed near its entry cancels ~1.7e4 of gross notional down to
    ~1.9. The error the fold's divisions carried out of prices near 16113 is
    ~2e-24 — larger than a band the *answer* could pay for, comfortably inside
    one the *terms* pay for. Asserting both directions is what keeps a future
    oracle from reintroducing the result-scaled band.
    """
    sequence = [
        (Side.SELL, Decimal("0.002"), Decimal("1.00")),
        (Side.SELL, Decimal("0.541"), Decimal("16113.91")),
        (Side.BUY, Decimal("0.541"), Decimal("16107.44")),
        (Side.BUY, Decimal("0.002"), Decimal("777.77")),
    ]
    oracle = _net_proceeds(sequence)
    realized = _fold(sequence).realized_pnl

    assert abs(realized - oracle.value) > abs(oracle.value) * _WORKING_PRECISION
    assert oracle.agrees_with(realized)


@given(fills=_FILLS)
def test_signed_size_is_the_sum_of_the_signed_fills(
    fills: list[tuple[Side, Decimal, Decimal]],
) -> None:
    """Size is linear in the fills and blind to every regime the reducer picks —
    open, add, reduce, close and flip alike. Exact, and the bridge the
    Σ-invariant over partitions is built on (ADR-0034/0038)."""
    expected = sum((q if side is Side.BUY else -q for side, q, _price in fills), start=Decimal("0"))

    assert _fold(fills).signed_size == expected


@given(
    fills=st.lists(st.tuples(_QUANTITIES, _PRICES), min_size=1, max_size=6),
    side=st.sampled_from(Side),
    permutation=st.randoms(use_true_random=False),
)
def test_average_entry_is_the_weighted_mean_whatever_order_the_fills_arrive_in(
    fills: list[tuple[Decimal, Decimal]], side: Side, permutation: object
) -> None:
    """Accumulating on one side, the entry is Σ(price × qty) / Σ qty — one
    division, computed here without touching the reducer. Both orderings are
    held against that same oracle, which is the reorder-invariance claim: no
    permutation may walk the entry off the value the unordered sum predicts."""
    oracle = _weighted_mean(fills)
    shuffled = list(fills)
    permutation.shuffle(shuffled)  # type: ignore[attr-defined]

    entry = _fold([(side, q, p) for q, p in fills]).entry_price
    reordered = _fold([(side, q, p) for q, p in shuffled]).entry_price

    assert oracle.agrees_with(entry)
    assert oracle.agrees_with(reordered)


@example(
    fills=[
        (Side.SELL, Decimal("0.002"), Decimal("1.00")),
        (Side.SELL, Decimal("0.541"), Decimal("16113.91")),
        (Side.BUY, Decimal("0.541"), Decimal("16107.44")),
    ]
)
@given(fills=_FILLS)
def test_a_sequence_that_ends_flat_realizes_proceeds_minus_cost(
    fills: list[tuple[Side, Decimal, Decimal]],
) -> None:
    """A position that opens from flat and returns to flat has realized exactly
    what it took in less what it paid out — whatever path it took through adds,
    reduces and flips. The oracle knows nothing of average cost.

    Appending the closing fill is what makes the case reachable at all: a
    generated sequence lands flat too rarely to test by filtering.

    The pinned example is #207's, riding in the source because ``.hypothesis/``
    is gitignored and CI would otherwise never see the sequence that found the
    bad band.
    """
    net = sum((q if side is Side.BUY else -q for side, q, _p in fills), start=Decimal("0"))
    closing_price = Decimal("777.77")
    sequence = list(fills)
    if net != 0:
        sequence.append((Side.SELL if net > 0 else Side.BUY, abs(net), closing_price))

    position = _fold(sequence)
    oracle = _net_proceeds(sequence)

    assert position.is_flat
    assert position.entry_price == Decimal("0")
    assert oracle.agrees_with(position.realized_pnl)


@given(fills=_FILLS, redelivery=st.randoms(use_true_random=False))
def test_redelivering_applied_fills_changes_no_outcome(
    fills: list[tuple[Side, Decimal, Decimal]], redelivery: object
) -> None:
    """At-least-once delivery converges: replaying any subset of already-applied
    fills, in any order, leaves every Tier-1 line where it was (ADR-0025).

    A redelivered fill the aggregate refused is refused again, not absorbed as a
    duplicate: the guard precedes the dedup, so a refusal never burns the
    ``event_id`` a corrected resend would need (#208).
    """
    position = _fold(fills)
    settled = (position.signed_size, position.entry_price, position.realized_pnl)

    replay = [
        (index, fill)
        for index, fill in enumerate(fills)
        if redelivery.random() < 0.5  # type: ignore[attr-defined]
    ]
    redelivery.shuffle(replay)  # type: ignore[attr-defined]
    for index, fill in replay:
        changes = _offer(position, index, fill)
        assert changes is None or changes == ()

    assert (position.signed_size, position.entry_price, position.realized_pnl) == settled
