"""``LedgerReconciliation`` — the account grain's healing cycle (ADR-0034).

Its own module rather than a third cadence on ``Reconciler``: that one is
anchored on a **cloid** and asks whether an order converged, this one is
anchored on an **account snapshot** and asks whether the ledger still matches
what the venue holds. Different anchor, different freeze grain, its own alert
types — folded together, one class would carry two of each.

**Live only.** Paper has no second account to compare against — ``PaperExchange``
persists nothing and holds no position state (ADR-0043 §4) — and manufacturing
one would be the second internal projection ADR-0035 rejects, agreeing only ever
with itself. What paper has in its place is the atomic ledger write.
"""

import asyncio
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_EVEN, Decimal
from enum import Enum

from tickwright.domain import (
    AccountAnchor,
    AccountModeVerdict,
    CashCorrection,
    ReconciliationFill,
    Side,
    SymbolValuation,
    VenueAccountState,
    VenuePositionState,
    duration_ns,
    venue_net_cash,
)
from tickwright.observability import NamedEvent, named_event

from .checkpoint import Checkpointer
from .portfolio import HealChange, LedgerReading

_ZERO = Decimal("0")
# How long a Tier-2 alert waits for a closing mark before it stands (#682, #690).
# Testnet sends a mark about once a second, and the soak saw the next one
# 0.0 to 1.1 s after the comparison. Far below the 60 s account interval.
_RECHECK_WAIT_SECONDS = 5.0
# How close, as a share of the notional, the ledger's mark must be to the
# venue's to count as the same mark (#695). It only absorbs float noise in the
# venue's notional.
_SAME_MARK_RTOL = Decimal("1e-9")
_NS_PER_SECOND = Decimal(1_000_000_000)
_MILLISECOND = Decimal("0.001")


class _FreezeCaller(Enum):
    """Which of the account anchor's two readers a failed read froze — the
    ``scope`` field on ``account.reconcile_frozen``.

    The two differ in **cost**. ``CADENCE`` loses this pass, and the next
    deadline reads again. ``BARRIER`` spends the startup budget and then
    faults the process (``invariants.md`` inv 3).
    """

    BARRIER = "barrier"
    CADENCE = "cadence"


class DivergenceTier(Enum):
    """Which of ADR-0034's two tiers a disagreement was found at.

    Tier-1 is *accumulated* state. A gap there compounds, so it has zero
    economic tolerance and is healed through a synthetic event. Tier-2 is
    *recomputed on every read*, so it is only ever alerted on, outside a band.
    """

    TIER_1 = "tier-1"
    TIER_2 = "tier-2"


class DivergenceField(Enum):
    """Which figure of the account snapshot a disagreement was found on.

    Closed rather than a free string, because the heal plan and the band both
    branch on it. A typo in a literal would be a case that never fires.
    """

    NET_CASH = "net_cash"
    SIGNED_SIZE = "signed_size"
    EQUITY = "equity"
    FREE_MARGIN = "free_margin"
    UNREALIZED_PNL = "unrealized_pnl"
    NOTIONAL = "notional"
    MARGIN_USED = "margin_used"
    MAINTENANCE_MARGIN = "maintenance_margin"


@dataclass(frozen=True, slots=True, kw_only=True)
class Divergence:
    """One figure on which the ledger and the venue's snapshot disagree.

    Both sides are carried, never their difference. The heal needs the venue's
    number as its **target** (ADR-0034), and an operator needs the pair to tell
    a missed fill from a duplicated one.

    ``symbol`` is ``None`` for a figure held at the account grain, where the
    account has one collateral pool and no symbol to attribute it to.
    """

    tier: DivergenceTier
    field: DivergenceField
    symbol: str | None
    ledger: Decimal
    venue: Decimal


@dataclass(frozen=True, slots=True, kw_only=True)
class ValuationBand:
    """The tolerance a Tier-2 disagreement clears before it is alerted on
    (ADR-0040 §6).

    A gate on the **alert** and never on the classification: a figure inside the
    band is still counted in the pass's summary. The venue's mark is a median
    this engine does not replicate exactly (ADR-0034). So the two sides never
    agree to the last digit, and Tier-2 needs a band.
    """

    atol: Decimal = Decimal("0.01")
    """The rounding floor, in quote currency, and *only* that (ADR-0046 §5).
    ``rtol`` is the working term."""

    rtol: Decimal = Decimal("0.001")
    """The working term, scaled by the **notional** reference (ADR-0046 §5).

    It absorbs **mark skew and nothing else**. Every formula here matches the
    venue exactly when fed the venue's own mark (#142). The ADR has the measured
    headroom, and why the value is not widened for ``free_margin``.
    """

    mark_max_age_seconds: float = 10.0
    """Beyond this, a figure is not banded wider — it is not alerted at all.

    It is the oldest mark the check judges a figure at (#730). It no longer
    claims to be the age where skew stays inside ``rtol``. On the 2026-12-04
    testnet, 4.7% of 3 s skews were already over ``rtol``. The recheck handles
    skew on a fresh mark, because it waits for the venue's own mark (#682, #690,
    #695).

    Why 10 s: a healthy feed never leaves a mark this old. In 24 h of testnet
    soak, every mark gap over 10 s was a feed failure. The longest healthy
    silence on the market-data socket was 6.7 s (#729). The guard's own mark age
    is also 10 s. A real gap seen at an old mark is judged again on the next pass.

    It is not a mark outage. That is logged later, at
    ``mark_stale_after_seconds`` (#717). So a figure can be suppressed with no
    ``feed.mark_stale`` line. The ``suppressed`` count on ``account.reconciled``
    is then the only record.

    Not derived from ``reconcile.account_interval_seconds``, or a slower cadence
    would silently tolerate an older mark.
    """

    def __post_init__(self) -> None:
        # A bad age stops the boot, not the reconcile pass.
        duration_ns(self.mark_max_age_seconds, name="mark_max_age_seconds")

    def stale(self, *, age_ns: int) -> bool:
        """Whether a mark that old puts its figures past the band's evidence."""
        return age_ns > duration_ns(self.mark_max_age_seconds, name="mark_max_age_seconds")

    def covers(self, divergence: Divergence, *, reference: Decimal | None) -> bool:
        """Whether the band absorbs ``divergence``, leaving it unalerted.

        ``reference`` is ``_reference``'s notional, never the venue's side of the
        comparison. ``free_margin`` passes through zero on a fully deployed
        account, so a band scaled by it would vanish where the skew is worst
        (ADR-0046 §5).

        A ``None`` reference falls back to ``atol`` alone, the direction that
        alerts. No cadence reaches that arm, because classification already
        drops any figure whose reference is unknown.
        ``tests/engine/test_reconcile_findings.py`` pins it on a hand-built
        reading.
        """
        floor = self.atol if reference is None else max(self.atol, self.rtol * abs(reference))
        return abs(divergence.ledger - divergence.venue) <= floor


@dataclass(frozen=True, slots=True, kw_only=True)
class _SizeHeal:
    """A Tier-1 size finding and the synthetic fill built to close it.

    Kept as a pair because the announcement needs both: the ``event_id`` off the
    synthetic, and the ledger/venue pair off the finding.
    """

    divergence: Divergence
    fill: ReconciliationFill


@dataclass(frozen=True, slots=True, kw_only=True)
class _CashHeal:
    """The Tier-1 cash finding and the correction built to close it.

    ``_SizeHeal``'s account-grain sibling, and there is at most one per pass:
    the account has one collateral pool (ADR-0041 §2).
    """

    divergence: Divergence
    correction: CashCorrection


@dataclass(frozen=True, slots=True, kw_only=True)
class Standing:
    """The Tier-2 alerts a pass raises, with the reading and instant they
    were compared at (#682).

    The three travel together so the alert can name the mark each figure was
    valued at, and that mark's age, from the same comparison. No alerts means
    the pass has nothing left to raise.

    ``terms`` are the symbols the alerts sum over, of every check so far and
    not only the one the alerts come from. A symbol that alerts for the first
    time in the wait joins them. The wait is for a new mark on each, and the
    alerts clear only with each at the venue's mark (#695).

    ``rechecked`` counts the mark updates checked in the wait (#690). Zero
    means no new mark was checked. None came in time, a write ended the wait
    first, or the pass did not wait (#694, #696, #698). It tells that apart from
    several marks that all left the gap open. It can count later checks than the
    one the alerts come from (#695).
    """

    alerts: tuple[Divergence, ...]
    reading: LedgerReading
    now_ns: int
    terms: frozenset[str]
    rechecked: int = 0


_Finding = tuple[DivergenceField, str | None, Decimal]
"""A finding's identity across passes: its field, its symbol and its gap (#574).

The gap is ``venue − ledger``. A fill both sides have booked moves both
figures and leaves the gap where it was, so a real gap keeps its identity
while trading goes on. Two venue-first fills of different sizes do not.
"""


def _finding(divergence: Divergence) -> _Finding:
    return (divergence.field, divergence.symbol, divergence.venue - divergence.ledger)


def _healed(divergence: Divergence, *, event_id: str) -> None:
    """Record the correction that closed ``divergence``, under the key it was
    applied with."""
    named_event(
        NamedEvent.ACCOUNT_HEALED,
        field=divergence.field.value,
        symbol=divergence.symbol,
        ledger=str(divergence.ledger),
        venue=str(divergence.venue),
        event_id=event_id,
    )


def _diverged(divergence: Divergence, standing: Standing) -> None:
    """Alert on a Tier-2 figure the venue disagrees with (ADR-0040 §6).

    The same shape ``_healed`` records, minus the ``event_id``, because nothing
    was applied.

    ``marks`` names the mark behind each term of the figure and its age (#682),
    as ``"BTC=65100 age=0.300s, ETH=3000 age=0.410s"``. One string, because
    ADR-0020 keeps every log value a scalar.

    ``rechecked`` is the number of mark updates the wait checked (#690).
    """
    reading = standing.reading
    marks = ", ".join(
        _mark_text(symbol, reading, now_ns=standing.now_ns)
        for symbol in sorted(_terms(reading, field=divergence.field, symbol=divergence.symbol))
    )
    named_event(
        NamedEvent.VALUATION_DIVERGENCE,
        field=divergence.field.value,
        symbol=divergence.symbol,
        ledger=str(_shown(divergence.ledger, beside=divergence.venue)),
        venue=str(divergence.venue),
        marks=marks,
        rechecked=standing.rechecked,
    )


def _shown(ledger: Decimal, *, beside: Decimal) -> Decimal:
    """The ledger figure without trailing zeros past the venue figure's decimals.

    For the log only (#682). The ledger's exact arithmetic can leave a long
    tail of zeros, such as ``281.7231110000000000000000000``. Only zeros go,
    never a nonzero digit, so the value shown is the value compared. They go
    no further than the venue's decimals, so the two sides line up.
    """
    places = beside.as_tuple().exponent
    own = ledger.as_tuple().exponent
    bare = ledger.normalize().as_tuple().exponent
    if not (isinstance(places, int) and isinstance(own, int) and isinstance(bare, int)):
        return ledger
    return ledger.quantize(Decimal(1).scaleb(max(own, min(places, bare))))


def _mark_text(symbol: str, reading: LedgerReading, *, now_ns: int) -> str:
    """One symbol's mark and age, as the alert's ``marks`` field shows it.

    A missing price or stamp reads ``none`` rather than failing the pass that
    is trying to report a gap.
    """
    price = reading.mark_prices.get(symbol)
    observed = reading.mark_observed.get(symbol)
    age = (
        "none"
        if observed is None
        else f"{(Decimal(now_ns - observed) / _NS_PER_SECOND).quantize(_MILLISECOND)}s"
    )
    return f"{symbol}={'none' if price is None else price} age={age}"


def _tier_1_grains(divergences: tuple[Divergence, ...]) -> frozenset[str | None]:
    """The grains a Tier-1 finding already explains this cycle (ADR-0040 §6).

    A ``Divergence.symbol`` **is** the grain — a symbol for the per-symbol
    checks, ``None`` for the account's own pool. A Tier-2 figure on a grain in
    here is the same missed fill restated in dollars, so alerting on it is
    noise. ``_explained_by_tier_1`` extends this to the account figures (#322).

    Read off the **findings**, not the heal plan. An unverifiable account mode
    refuses the cash heal but still counts the finding (ADR-0046 §4), and an
    equity alert against that snapshot would mean nothing.
    """
    return frozenset(
        divergence.symbol for divergence in divergences if divergence.tier is DivergenceTier.TIER_1
    )


def _stale_symbols(reading: LedgerReading, *, now_ns: int, band: ValuationBand) -> frozenset[str]:
    """The held symbols whose mark is too old to band (ADR-0040 §6).

    **Held** symbols only, or a symbol closed hours ago could silence the book.
    ``_rests_on_stale`` decides which figures a stale symbol silences.
    """
    return frozenset(
        symbol
        for symbol, ts_ns in reading.mark_observed.items()
        if reading.holds(symbol) and band.stale(age_ns=now_ns - ts_ns)
    )


def _terms(reading: LedgerReading, *, field: DivergenceField, symbol: str | None) -> frozenset[str]:
    """The symbols whose valuations a compared figure is a Σ over (#304).

    The one answer for the staleness rule, the band's reference and the
    maintenance Σ, so none of them can miss the narrowing below (#305).

    A per-symbol figure is a Σ over one term, its own symbol. An account-grain
    figure is a Σ over the **held** symbols, on the cycle's one held-ness rule.
    ``maintenance_margin`` alone narrows further, to the held symbols the
    ledger holds **cross**, because that is the subset its venue side counts
    (ADR-0046 §2.1).

    Cross-ness is the run's config, read off the ledger's own row and never off
    the venue snapshot. A venue that disagrees on the mode is already a
    ``LEVERAGE_DIVERGENCE`` (ADR-0044 §10).
    """
    if symbol is not None:
        return frozenset((symbol,))
    return frozenset(
        candidate
        for candidate in reading.rows
        if reading.holds(candidate) and _counted(reading, candidate, field=field)
    )


def _counted(reading: LedgerReading, symbol: str, *, field: DivergenceField) -> bool:
    """Whether an account figure's Σ counts a symbol that is on the book.

    The narrowing half of ``_terms``. It stands alone because
    ``_explained_by_tier_1`` asks it about a symbol the ledger may not hold
    (#322). Every account figure counts every position, except
    ``maintenance_margin``, which counts the cross subset alone (ADR-0046 §2.1).
    Cross-ness is read off the ledger's row and nowhere else (#304). A symbol
    without a row has no mode to read, so it is not counted there. That errs
    toward a maintenance alert, never toward silencing one.
    """
    if field is not DivergenceField.MAINTENANCE_MARGIN:
        return True
    row = reading.rows.get(symbol)
    return row is not None and row.margin_mode == "cross"


def _alert_terms(alerts: tuple[Divergence, ...], reading: LedgerReading) -> frozenset[str]:
    """Every symbol that at least one of these alerts sums over."""
    return frozenset().union(
        *(_terms(reading, field=alert.field, symbol=alert.symbol) for alert in alerts)
    )


def _at_venue_marks(
    state: VenueAccountState, reading: LedgerReading, terms: frozenset[str]
) -> bool:
    """Whether the ledger marks every symbol in ``terms`` at the venue's price (#695).

    The venue's mark is ``notional / |signed_size|``. The sides are compared
    as notionals, so nothing divides by a size.

    A symbol the venue does not hold has no mark to match, so the answer is
    no. That errs toward alerting.
    """
    held = {position.symbol: position for position in state.positions if position.signed_size}
    for symbol in terms:
        position = held.get(symbol)
        mark = reading.mark_prices.get(symbol)
        if position is None or mark is None:
            return False
        gap = abs(mark * abs(position.signed_size) - position.notional)
        if gap > _SAME_MARK_RTOL * abs(position.notional):
            return False
    return True


def _sum(figures: Iterable[Decimal | None]) -> Decimal | None:
    """Σ over a figure's terms, unknown when any one term is.

    The propagation ``domain.valuation`` uses, at the Σs this module builds
    itself. A partial Σ compared against the venue's whole one is a divergence
    about arithmetic, not the book. A partial Σ used as a band reference is a
    band silently narrowed by whichever term was left out.
    """
    total = _ZERO
    for figure in figures:
        if figure is None:
            return None
        total += figure
    return total


def _rests_on_stale(divergence: Divergence, stale: frozenset[str], reading: LedgerReading) -> bool:
    """Whether the compared figure contains a term valued off a stale mark.

    A Σ is stale on its worst term, never its average, so one frozen term is
    enough. Which terms the Σ contains is ``_terms``'s answer. An isolated
    symbol's mark age says nothing about the cross maintenance Σ it is not
    part of, and before #305 it silenced that alert anyway.
    """
    return not stale.isdisjoint(_terms(reading, field=divergence.field, symbol=divergence.symbol))


def _explained_by_tier_1(
    divergence: Divergence, explained: frozenset[str | None], reading: LedgerReading
) -> bool:
    """Whether a Tier-1 finding this cycle already explains the compared figure.

    Two ways in. The finding's own grain is in ``explained``, which is how a
    cash finding freezes the whole account grain (ADR-0046 §4) and how a size
    finding covers its symbol's own figures. Or the figure is an account Σ and
    a Tier-1 symbol is a term of it, which is how a size finding on BTC
    reaches ``equity`` (#322).

    Ranged over the Tier-1 symbols, not over what the ledger holds. A missed
    opening fill is a symbol the ledger is flat in, and its uPnL is the whole
    equity gap.
    """
    if divergence.symbol in explained:
        return True
    if divergence.symbol is not None:
        return False
    return any(
        _counted(reading, symbol, field=divergence.field)
        for symbol in explained
        if symbol is not None
    )


def _reference(divergence: Divergence, reading: LedgerReading) -> Decimal | None:
    """The notional ADR-0046 §5 scales the band's relative term by.

    The ADR's table has the reasons. In short:

    - A per-symbol figure uses its position's notional.
    - Cross ``margin_used`` uses ``notional / L``. Isolated ``margin_used`` uses
      the full notional, because no leverage divides a locked bucket.
    - ``equity`` and ``free_margin`` use the book's total notional.
    - ``maintenance_margin`` uses the Σ it is compared on, the cross subset
      (ADR-0046 §2.1). The book's total would widen the band without bound.

    ``None`` when a term is unknown. That is a guard and not a live path. A
    figure with an unknown term is dropped at classification, so every
    divergence that gets here has its reference.
    """
    if divergence.symbol is not None:
        row = reading.rows[divergence.symbol]
        if row.notional is None or divergence.field is not DivergenceField.MARGIN_USED:
            return row.notional
        if row.margin_mode == "isolated":
            return row.notional
        return row.notional / row.leverage
    if divergence.field is DivergenceField.MAINTENANCE_MARGIN:
        return _cross_maintenance(reading)
    terms = _terms(reading, field=divergence.field, symbol=None)
    return _sum(reading.rows[symbol].notional for symbol in terms)


def _net_cash(
    state: VenueAccountState, reading: LedgerReading, size_findings: tuple[Divergence, ...]
) -> tuple[Divergence, ...]:
    """Tier-1: the ledger's net cash against the venue's (#582).

    Net cash is the cash line minus the cost basis of every open position. The
    venue side is ``venue_net_cash(state)``. It is built on ``venue_cash``, the
    function the genesis was ingested through, so the two are one derivation.

    ``size_findings`` is this pass's ``_sizes``. The cash heal waits on those
    same findings, so the check and the heal cannot disagree on which symbols
    diverged.
    """
    venue = venue_net_cash(state)
    # Net cash and not the cash line. A venue may round its cost basis on a
    # partial close, which moves its cash line and leaves net cash alone (#582).
    # A symbol with a size finding takes the venue's cost basis on both sides.
    # Its gap is the size finding's to report, and counted here too it would
    # read as a cash gap the size of the missed fill.
    venue_basis = {position.symbol: position.cost_basis for position in state.positions}
    # A size finding always carries its symbol. The filter only narrows the type.
    diverged = {finding.symbol for finding in size_findings if finding.symbol is not None}
    ledger_net = reading.account.cash - sum(
        (
            venue_basis.get(symbol, Decimal(0)) if symbol in diverged else row.cost_basis
            for symbol, row in reading.rows.items()
        ),
        Decimal(0),
    )
    # A diverged symbol the ledger never held has no row.
    ledger_net -= sum(
        (venue_basis[symbol] for symbol in diverged - reading.rows.keys()), Decimal(0)
    )
    # Tier 1 is exact at the venue's unit, not at Decimal's 28 digits. The
    # ledger's sums are exact, so a division leaves a remainder far below one
    # unit that no venue figure can hold (#580). The finding keeps both raw
    # figures, so the record shows the gap the venue unit absorbed.
    unit = state.cash_quantum
    if ledger_net.quantize(unit, ROUND_HALF_EVEN) == venue.quantize(unit, ROUND_HALF_EVEN):
        return ()
    return (
        Divergence(
            tier=DivergenceTier.TIER_1,
            field=DivergenceField.NET_CASH,
            symbol=None,
            ledger=ledger_net,
            venue=venue,
        ),
    )


def _net_diff(
    left: Mapping[str, Decimal], right: Mapping[str, Decimal]
) -> tuple[tuple[str, Decimal, Decimal], ...]:
    """The symbols two net folds disagree on, each with both sides' sizes.

    Ranged over the **union** of both symbol sets, with an absent side reading
    flat. Either set alone would miss a position only the other side carries.

    Exact inequality is the whole tolerance. Tier-1 accumulates, so any gap is
    a missed or duplicated fill rather than noise (ADR-0034). Sorted by symbol,
    so a report does not depend on dict order.
    """
    sizes = (
        (symbol, left.get(symbol, _ZERO), right.get(symbol, _ZERO))
        for symbol in sorted(left.keys() | right.keys())
    )
    return tuple(row for row in sizes if row[1] != row[2])


def _sizes(state: VenueAccountState, reading: LedgerReading) -> tuple[Divergence, ...]:
    """Tier-1: the account-net signed size per symbol against the venue's.

    Over the union of both sides (``_net_diff``), so it also sees flow the
    engine never placed (ADR-0038's unattributed partition).
    """
    venue = {position.symbol: position.signed_size for position in state.positions}
    return tuple(
        Divergence(
            tier=DivergenceTier.TIER_1,
            field=DivergenceField.SIGNED_SIZE,
            symbol=symbol,
            ledger=held,
            venue=seen,
        )
        for symbol, held, seen in _net_diff(reading.net, venue)
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class _AccountGrain:
    """One account-grain Tier-2 figure the cycle compares (ADR-0040 §6).

    ``_PerSymbol``'s sibling one grain up. It reads the whole reading against
    the whole snapshot. The classifier and the ``unvalued`` count both range
    over ``_ACCOUNT_GRAIN``, so a new figure cannot be missed by one of them
    (#335).
    """

    field: DivergenceField
    ledger: Callable[[LedgerReading], Decimal | None]
    """The figure as the ledger computed it, unknown when a term is."""
    venue: Callable[[VenueAccountState], Decimal]
    """The same figure as the venue published it."""


def _cross_maintenance(reading: LedgerReading) -> Decimal | None:
    """The ledger's maintenance Σ over its **cross** held symbols, or ``None``.

    The venue's ``crossMaintenanceMarginUsed`` silently omits isolated positions
    (ADR-0046 §2.1), while our reported total counts every position. An absent
    ``InstrumentSpec`` makes this unknown too, so it can be ``None`` with every
    mark in place.
    """
    terms = _terms(reading, field=DivergenceField.MAINTENANCE_MARGIN, symbol=None)
    return _sum(reading.rows[symbol].maintenance_margin for symbol in terms)


_ACCOUNT_GRAIN: tuple[_AccountGrain, ...] = (
    # The recomputed account equity against the venue's own. In the order the
    # account's own lines are read, ahead of the per-symbol figures.
    _AccountGrain(
        field=DivergenceField.EQUITY,
        ledger=lambda reading: reading.account.equity,
        venue=lambda state: state.equity,
    ),
    # The pool left to open against. The venue's side is *not* ``withdrawable``,
    # which also deducts margin reserved by resting orders (ADR-0046 §2). The
    # adapter hands over the cross pair's difference. That pair needs no
    # narrowing to the cross subset, because each half drops the same isolated
    # term and it cancels.
    _AccountGrain(
        field=DivergenceField.FREE_MARGIN,
        ledger=lambda reading: reading.account.free_margin,
        venue=lambda state: state.free_margin,
    ),
    # The cross subset's maintenance, against the venue's own field. The ledger
    # side is not ``reading.account.total_maintenance_margin``, which counts
    # isolated positions too. Isolated maintenance has no venue cross-check at
    # all, because the venue publishes no figure for it (ADR-0046 §2.1).
    _AccountGrain(
        field=DivergenceField.MAINTENANCE_MARGIN,
        ledger=_cross_maintenance,
        venue=lambda state: state.cross_maintenance_margin,
    ),
)


def _account_grain(
    state: VenueAccountState, reading: LedgerReading, compared: _AccountGrain
) -> tuple[Divergence, ...]:
    """Tier-2: one account-grain figure, ours against the venue's own.

    No band here, because the band gates the **alert** and never the
    classification. A ``None`` on the ledger's side is **not a divergence**. A
    term is unknown, so the figure cannot be computed (ADR-0041 §6), and
    ``_unvalued`` counts it.
    """
    ledger = compared.ledger(reading)
    venue = compared.venue(state)
    if ledger is None or ledger == venue:
        return ()
    return (
        Divergence(
            tier=DivergenceTier.TIER_2,
            field=compared.field,
            symbol=None,
            ledger=ledger,
            venue=venue,
        ),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class _PerSymbol:
    """One per-symbol Tier-2 figure the cycle compares (ADR-0040 §6).

    The classifier and the ``unvalued`` count both range over ``_PER_SYMBOL``,
    so a new figure cannot be missed by one of them (#304). Its band reference
    is separate. Check ``_reference`` when you add one.
    """

    field: DivergenceField
    ledger: Callable[[SymbolValuation], Decimal | None]
    """The figure on the ledger's row."""
    venue: Callable[[VenuePositionState], Decimal]
    """The same figure on the venue's position."""


_PER_SYMBOL: tuple[_PerSymbol, ...] = (
    # Open PnL, at the account grain both sides hold it. The ledger's side is
    # the Σ over every partition of the symbol, because the venue holds one
    # position per symbol and a partition's own slice would be a fraction
    # compared against a whole (ADR-0041 §4).
    _PerSymbol(
        field=DivergenceField.UNREALIZED_PNL,
        ledger=lambda row: row.unrealized_pnl,
        venue=lambda position: position.unrealized_pnl,
    ),
    # ``positionValue``, the venue's own exposure figure. Compared because the
    # band scales by the notional (ADR-0046 §5), so a drifted notional is a
    # drifted tolerance for every figure beside it.
    _PerSymbol(
        field=DivergenceField.NOTIONAL,
        ledger=lambda row: row.notional,
        venue=lambda position: position.notional,
    ),
    # Posted margin, against the venue's own ``marginUsed``, at the grain the
    # venue publishes it (ADR-0041 §4).
    _PerSymbol(
        field=DivergenceField.MARGIN_USED,
        ledger=lambda row: row.margin_used,
        venue=lambda position: position.margin_used,
    ),
)


def _per_symbol(
    state: VenueAccountState, reading: LedgerReading, compared: _PerSymbol
) -> tuple[Divergence, ...]:
    """Tier-2: one per-symbol figure, over the symbols **both** sides hold.

    The Tier-1 size check ranges over the union instead. A symbol only one side
    carries is already a size finding, and its Tier-2 gap would be the same
    disagreement reported twice. Held is ``holds``, never presence in the rows.

    ``None`` is skipped as in ``_account_grain``: unknown, not divergent, and
    counted by ``_unvalued``.
    """
    return tuple(
        Divergence(
            tier=DivergenceTier.TIER_2,
            field=compared.field,
            symbol=position.symbol,
            ledger=held,
            venue=compared.venue(position),
        )
        for position in sorted(state.positions, key=lambda p: p.symbol)
        if reading.holds(position.symbol)
        and (held := compared.ledger(reading.rows[position.symbol])) is not None
        and held != compared.venue(position)
    )


def _unvalued(state: VenueAccountState, reading: LedgerReading) -> int:
    """How many Tier-2 figures this pass could not compute at all.

    One per figure the classification **dropped**, on the same rosters and the
    same ``None`` test. So one unmarked symbol counts once for each of its
    figures, and a pass that could not look never reads as one that agreed
    (ADR-0011 inv 1). A symbol only one side holds is a Tier-1 size finding, so
    it is never counted here.
    """
    absent_marks = sum(
        1
        for position in state.positions
        if reading.holds(position.symbol)
        for compared in _PER_SYMBOL
        if compared.ledger(reading.rows[position.symbol]) is None
    )
    account_grain = sum(1 for compared in _ACCOUNT_GRAIN if compared.ledger(reading) is None)
    return absent_marks + account_grain


def _measured(state: VenueAccountState, reading: LedgerReading) -> tuple[Divergence, ...]:
    """Every figure that differs between one reading and one snapshot, at both tiers.

    The Tier-1 findings come first, in the order the record reads them. The
    Tier-2 rule needs them too, because a Tier-1 finding explains the Tier-2
    figures it flows into.
    """
    size_findings = _sizes(state, reading)
    divergences = _net_cash(state, reading, size_findings) + size_findings
    for account_figure in _ACCOUNT_GRAIN:
        divergences += _account_grain(state, reading, account_figure)
    for compared in _PER_SYMBOL:
        divergences += _per_symbol(state, reading, compared)
    return divergences


def _alerting(
    divergences: tuple[Divergence, ...],
    reading: LedgerReading,
    *,
    band: ValuationBand,
    now_ns: int,
) -> tuple[tuple[Divergence, ...], int]:
    """The Tier-2 rule: which figures alert, and how many a stale mark held back.

    One function, so the first check and each check in the wait (#682, #690)
    apply the same rule. A figure alerts when no Tier-1 finding explains
    it, the band does not cover it, and no term of it rests on a stale mark.
    """
    explained = _tier_1_grains(divergences)
    stale = _stale_symbols(reading, now_ns=now_ns, band=band)
    alerts: list[Divergence] = []
    suppressed = 0
    for divergence in divergences:
        if (
            divergence.tier is not DivergenceTier.TIER_2
            or _explained_by_tier_1(divergence, explained, reading)
            or band.covers(divergence, reference=_reference(divergence, reading))
        ):
            continue
        # Staleness is asked **after** the band, so the count means "would
        # have woken someone".
        if _rests_on_stale(divergence, stale, reading):
            suppressed += 1
            continue
        alerts.append(divergence)
    return tuple(alerts), suppressed


@dataclass(frozen=True, slots=True, kw_only=True)
class ReconcileFindings:
    """What one pass concluded about one snapshot: the cycle's pure core.

    Built by ``classify``. ``deferring`` returns a copy without the stale heals
    (#700). This class emits nothing and reads nothing, so tests can reach arms
    that a real projection cannot produce. ``LedgerReconciliation`` owns the
    records and the write between them.

    ``divergences`` is **everything measured**, and the counts on
    ``account.reconciled`` come off it. ``alerts`` is the subset an operator is
    woken for. The cycle checks those again on each new mark in the wait (#682,
    #690).

    The heal plan is decided here too (#335). The cycle applies the mode gate
    and writes what is left. A finding held back is counted.
    """

    divergences: tuple[Divergence, ...]
    alerts: tuple[Divergence, ...]
    """The Tier-2 findings that cleared the band, the Tier-1 grains and staleness."""
    suppressed: int
    """Findings that would have alerted but rest on a mark too old to band."""
    unvalued: int
    """Tier-2 figures dropped for want of a mark or an ``InstrumentSpec`` (ADR-0041 §6)."""
    heals: tuple[_SizeHeal, ...]
    """The Tier-1 size findings this pass heals, each with the fill that closes it."""
    cash: _CashHeal | None
    """The Tier-1 cash finding this pass heals, with the correction that closes it."""
    deferred: int
    """Tier-1 findings a fill inside the read held back. Clears on the next pass.
    Also the heals a write inside the mode check made stale (#700).
    Also a cash finding held back while an unconfirmed size finding waits (#582)."""
    unconfirmed: int
    """Tier-1 findings not in ``previous``. Heals on the next pass if the same gap is there."""
    unpriced: int
    """Tier-1 size findings the venue posts no entry price for. Persists while it does not.
    Also a cash finding held back while such a size finding waits (#582)."""
    seen: frozenset[_Finding]
    """The Tier-1 findings this pass neither healed nor deferred for a fill. The next
    pass's ``previous``."""

    # The two tier counts are derived and not stored, so they cannot disagree
    # with ``divergences``. They live here with the other four counts so the
    # pass's record is a readout of one object.
    @property
    def tier_1(self) -> int:
        """How many findings this pass made at Tier-1, healed or held back."""
        return sum(1 for divergence in self.divergences if divergence.tier is DivergenceTier.TIER_1)

    @property
    def tier_2(self) -> int:
        """How many findings this pass made at Tier-2, alerted or banded."""
        return sum(1 for divergence in self.divergences if divergence.tier is DivergenceTier.TIER_2)

    @classmethod
    def classify(
        cls,
        state: VenueAccountState,
        reading: LedgerReading,
        *,
        band: ValuationBand,
        now_ns: int,
        moved: frozenset[str],
        previous: frozenset[_Finding],
    ) -> "ReconcileFindings":
        """Compare one reading against one snapshot and decide what to say.

        ``now_ns`` is the instant of the comparison. It judges each mark's age
        and stamps the heal. One key for the pass, so a size heal and the cash
        correction beside it retry as one unit.

        ``moved`` is the set of symbols a fill touched while the venue read was
        in flight (#284, #324), from ``PortfolioProjection.filled_since``. It
        must be asked no earlier than the reading. Asked earlier, it can miss a
        fill the reading has.

        ``previous`` is the last pass's ``seen``. A finding heals only if the
        last pass found the same gap on the same figure (#574). The venue can
        book a fill or a funding payment before the engine learns of it. A pass
        that reads the venue in that gap sees a finding that is gone by the
        next pass. Healing it would count the movement twice. The fill count
        stays as well: a fill inside the read can leave a gap equal to the last
        pass's, and only the count sees that.
        """
        divergences = _measured(state, reading)
        # Only ``_sizes`` makes a ``signed_size`` finding, so this is its output.
        size_findings = tuple(
            divergence
            for divergence in divergences
            if divergence.field is DivergenceField.SIGNED_SIZE
        )
        alerts, suppressed = _alerting(divergences, reading, band=band, now_ns=now_ns)
        # The heal plan. One loop over the Tier-1 findings, so every reason a
        # finding is held back is stated once and counted where it is decided.
        # A finding on a symbol in ``moved`` compares a fresh fold against a
        # stale snapshot. It is reported and not healed, and the next
        # deadline reads a snapshot that carries the fill. The cash line moves
        # with every fill, by its fee and realized PnL (ADR-0042 §4), so any
        # symbol in ``moved`` defers the cash heal too (#330).
        prices = {position.symbol: position.entry_price for position in state.positions}
        heals: list[_SizeHeal] = []
        cash_findings: list[Divergence] = []
        deferred = 0
        unpriced = 0
        unconfirmed = 0
        # The findings the next pass must not count as seen (#574). A deferred
        # one compared a fresh ledger against a stale venue, so its gap says
        # nothing about the account. A healed one is closed, so the same gap
        # on the next pass is a new movement.
        forget: set[_Finding] = set()
        for divergence in divergences:
            if divergence.tier is not DivergenceTier.TIER_1:
                continue
            if divergence.field is DivergenceField.NET_CASH:
                cash_findings.append(divergence)
                continue
            if divergence.symbol in moved:
                deferred += 1
                forget.add(_finding(divergence))
                continue
            if _finding(divergence) not in previous:
                unconfirmed += 1
                continue
            # The price is the venue's own entry price, and a symbol that has
            # none is not healed this pass. An invented price would make every
            # later valuation wrong, and no later cycle re-examines it. The
            # venue omits the field on a position it does not carry, so a
            # *closing* heal falls under this too. Counted apart from
            # ``deferred`` because it does not clear on its own. The symbol's
            # ``None`` arm only narrows the type.
            if divergence.symbol is None or (price := prices.get(divergence.symbol)) is None:
                unpriced += 1
                continue
            # The delta is ``venue − ledger`` and the venue is authoritative
            # (ADR-0034), so the fill moves the ledger *to* the snapshot. It is
            # never zero here. ``_sizes`` reports on exact inequality, so a size
            # finding always has a gap behind it.
            delta = divergence.venue - divergence.ledger
            heals.append(
                _SizeHeal(
                    divergence=divergence,
                    fill=ReconciliationFill(
                        symbol=divergence.symbol,
                        side=Side.BUY if delta > _ZERO else Side.SELL,
                        quantity=abs(delta),
                        price=price,
                        ts_ns=now_ns,
                    ),
                )
            )
            forget.add(_finding(divergence))
        cash: _CashHeal | None = None
        # The cash heal adds the ledger's cost basis after the size fills
        # (#582). A size finding held back leaves that cost basis at the old
        # size, so the cash heal waits for it. Unlike a moved symbol, the gap
        # it compared is sound, so it stays seen and heals with the size.
        if cash_findings and moved:
            deferred += len(cash_findings)
            forget.update(_finding(finding) for finding in cash_findings)
        elif any(_finding(finding) not in previous for finding in cash_findings):
            unconfirmed += len(cash_findings)
        elif cash_findings and len(heals) < len(size_findings):
            # Counted with what holds it. An unpriced size does not clear on
            # its own, so neither does this wait.
            if unpriced:
                unpriced += len(cash_findings)
            else:
                deferred += len(cash_findings)
        elif cash_findings:
            # At most one, since the account has one collateral pool (ADR-0041
            # §2). The unpack faults on a second, where ``next`` would hide it.
            (cash_finding,) = cash_findings
            cash = _CashHeal(
                divergence=cash_finding,
                correction=CashCorrection(net_cash=cash_finding.venue, ts_ns=now_ns),
            )
            forget.add(_finding(cash_finding))
        # A planned heal the cycle then drops, at the mode gate or the store,
        # is forgotten too. That costs one more pass and never a false heal.
        seen = frozenset(
            _finding(divergence)
            for divergence in divergences
            if divergence.tier is DivergenceTier.TIER_1 and _finding(divergence) not in forget
        )
        return cls(
            divergences=divergences,
            alerts=alerts,
            suppressed=suppressed,
            unvalued=_unvalued(state, reading),
            heals=tuple(heals),
            cash=cash,
            deferred=deferred,
            unconfirmed=unconfirmed,
            unpriced=unpriced,
            seen=seen,
        )

    def deferring(self, moved: frozenset[str]) -> "ReconcileFindings":
        """These findings without the heals a write in the mode check made stale (#700).

        ``moved`` is the set of symbols a fill touched in the check. Any write
        moves the cash line, so the cash heal goes whatever ``moved`` holds. A
        size heal goes only when its own symbol moved. The rest compared a
        ledger that has not changed.

        Each heal dropped here is counted in ``deferred``. ``classify`` left it
        out of ``seen``, so it takes two more passes to heal.
        """
        heals = tuple(heal for heal in self.heals if heal.fill.symbol not in moved)
        dropped = len(self.heals) - len(heals) + (self.cash is not None)
        return replace(self, heals=heals, cash=None, deferred=self.deferred + dropped)

    def standing(self, reading: LedgerReading, *, now_ns: int) -> Standing:
        """The first check's alerts as they stand, before any wait.

        ``reading`` and ``now_ns`` are the pair ``classify`` was given.
        """
        return Standing(
            alerts=self.alerts,
            reading=reading,
            now_ns=now_ns,
            terms=_alert_terms(self.alerts, reading),
        )

    def recheck(
        self,
        standing: Standing,
        state: VenueAccountState,
        reading: LedgerReading,
        *,
        band: ValuationBand,
        now_ns: int,
    ) -> Standing:
        """What stands after one check on a new mark (#682, #690, #695).

        ``state`` is the snapshot this pass classified, ``reading`` is the
        ledger read again after a new mark, and ``standing`` is the answer of
        the check before. A check has one of three outcomes.

        - A figure is outside the band. The alerts are this check's, with this
          reading's figures, since that is the comparison they now stand on.
        - No figure is, and every term is at the venue's mark. The gap was the
          race, so no alert stands.
        - No figure is, but a term is at another mark. There, a price move can
          split one real gap into two small ones, so the check proves nothing.
          It has no figure to log, so the older alerts stand.

        The Tier-2 rule is the same as ``classify``'s. Every figure is judged,
        not only the ones this pass alerted on (#690). A mark move can close
        one figure's gap and open another's. Judging only the first would let a
        real gap hide behind a price move.

        One exception. The newer reading is taken after this pass's heals. A
        heal moves only figures a Tier-1 finding explained. Read again, they
        could look like fresh gaps. So a figure this pass's Tier-1 findings
        explained stays out, as it did at the first check.

        The heal plan is not asked again, so this takes no fill count and no
        ``previous``.
        """
        healed = _tier_1_grains(self.divergences)
        again, _ = _alerting(_measured(state, reading), reading, band=band, now_ns=now_ns)
        alerts = tuple(alert for alert in again if not _explained_by_tier_1(alert, healed, reading))
        terms = standing.terms | _alert_terms(alerts, reading)
        rechecked = standing.rechecked + 1
        if alerts or _at_venue_marks(state, reading, terms):
            return Standing(
                alerts=alerts, reading=reading, now_ns=now_ns, terms=terms, rechecked=rechecked
            )
        return replace(standing, rechecked=rechecked)


class LedgerReconciliation:
    """The cross-check between the ledger and the venue's own account truth."""

    def __init__(
        self,
        *,
        exchange: AccountAnchor,
        checkpointer: Checkpointer,
        band: ValuationBand | None = None,
    ) -> None:
        # The **account** anchor and not the whole ``Exchange``, so this cycle
        # cannot place an order.
        self._exchange = exchange
        # The ``Checkpointer`` and not the projection alone, because it owns the
        # order of a heal's fold, write and projection (ADR-0043 §4).
        self._checkpointer = checkpointer
        self._portfolio = checkpointer.portfolio
        self._band = band if band is not None else ValuationBand()
        # In memory only. After a restart the first pass heals nothing, which
        # costs one pass and never heals a gap that was not seen twice.
        self._previous: frozenset[_Finding] = frozenset()

    async def materialise_account(self) -> bool:
        """The startup barrier's live-only first step: create the account row
        when the store holds none (ADR-0042 §6, ADR-0043 §6).

        Only a live **first** start reads the venue. Paper's row was seeded in
        ``recover()``, and a live restart's row came from an earlier run.
        ``materialise`` itself refuses an already-open ledger, so the check here
        only decides whether a read is owed.

        ``False`` is a failed venue read. The barrier retries it inside the
        startup budget and then faults. It must never clear on an account the
        venue did not answer for (ADR-0011).
        """
        if self._portfolio.is_opened():
            return True
        state = await self._exchange.fetch_account_state()
        if state is None:
            self._freeze(_FreezeCaller.BARRIER)
            return False
        self._portfolio.materialise(state)
        return True

    @staticmethod
    def _freeze(caller: _FreezeCaller) -> None:
        """The account anchor came back empty: record it and infer nothing."""
        named_event(NamedEvent.ACCOUNT_RECONCILE_FROZEN, scope=caller.value)

    async def reconcile_account(
        self, *, wait_for_marks: bool = True
    ) -> tuple[Divergence, ...] | None:
        """One cycle: read the venue account once, classify what disagrees.

        ``fetch_account_state`` carries every symbol, so nothing here polls per
        symbol (ADR-0034). A pass with a cash gap to close also reads the account
        mode.

        ``None`` is a **frozen** cycle: the read failed, so nothing may be
        inferred, least of all a flat book (ADR-0011 inv 1). The next deadline
        reads again. An empty tuple means every figure the pass could compare
        agreed. ``unvalued`` on the record counts the ones it could not.

        Each side is read once, at one instant. ``LedgerReading`` says why, and
        why the checks in the wait may read again.

        ``wait_for_marks=False`` skips those checks, so the first comparison's
        alerts stand. Flatten passes it, because it holds back every close
        while a pass runs, and it reads no alert (#694). The heals are the
        same either way.

        A fill or a funding payment can land during the mode read. It drops the
        heals it made stale, and a later pass makes them (#700). The wait is
        skipped too, so the first comparison's alerts stand (#698).

        ``NamedEvent.ACCOUNT_RECONCILED`` says what each count on the pass's
        record means.
        """
        # The fill count is read *before* the read, so the pass can tell which
        # symbols a fill touched while the read was in flight (#284, #324). A
        # live read is a POST, and a fill delivered during it is in the ledger
        # but not in the body the venue already serialised. Compared as-is, the
        # ledger reads ahead and the heal books the engine's own fill out of the
        # account net. This is a movement detector, not a comparison input: the
        # comparison still runs off the one ``LedgerReading`` below. A count and
        # not a net fold, because a fill and its reverse net to no movement.
        fills_before = self._portfolio.fills_applied
        state = await self._exchange.fetch_account_state()
        if state is None:
            self._freeze(_FreezeCaller.CADENCE)
            return None
        # Live reads the liquidation price through and never computes it (ADR-0040
        # §3), so it is not a divergence input.
        self._portfolio.observe_venue_liquidation(state)
        reading = self._portfolio.ledger_reading(snapshot=state)
        # Beside the reading, so a change is a write the reading does not have.
        fills_at_reading = self._portfolio.fills_applied
        writes_at_reading = self._portfolio.writes_applied
        # The clock is read here rather than inside the classification,
        # because a mark's age is a fact about the snapshot this pass
        # compared against: taken beside the alerts instead, it would be
        # measured against a clock this pass's own heal has moved forward.
        # The one read also stamps the heal, so both halves share a key.
        now_ns = self._checkpointer.clock.timestamp_ns()
        findings = ReconcileFindings.classify(
            state,
            reading,
            band=self._band,
            now_ns=now_ns,
            # Nothing awaits between the reading and here, so both are one instant.
            moved=self._portfolio.filled_since(fills_before),
            previous=self._previous,
        )
        divergences = findings.divergences
        self._previous = findings.seen
        # The heal plan is the findings' (#335). What stays here is the one
        # decision that needs the venue: the mode gate on the cash correction
        # (ADR-0046 §4). A plan with no cash heal never asks.
        cash = findings.cash
        written = False
        if cash is not None:
            verified = await self._mode_verified()
            # Read before the heals, because a size heal raises this count too.
            written = self._portfolio.writes_applied != writes_at_reading
            # On every verdict, because the mode gates the cash heal alone (#700).
            if written:
                findings = findings.deferring(self._portfolio.filled_since(fills_at_reading))
            cash = findings.cash if verified else None
        booked = self._checkpointer.checkpoint_heal(
            tuple(heal.fill for heal in findings.heals),
            cash=None if cash is None else cash.correction,
            # The locked buckets ride the same transaction (ADR-0043 §3). The
            # venue authors them, so there is nothing to compare. The band
            # watches the ``margin_used`` computed *from* them.
            snapshot=state,
        )
        self._record_heals(findings.heals, cash=cash, booked=booked)
        standing = findings.standing(reading, now_ns=now_ns)
        # After the heals, so the wait never delays one (#682). A write in the
        # mode check is in the ledger but not in the snapshot. A second check
        # could read it as a gap that hides a real alert, so there is none (#698).
        if wait_for_marks and not written:
            standing = await self._recheck(state, findings, standing)
        alerts = standing.alerts
        # Ahead of the pass's own summary, as the heal records are: the summary
        # counts, and a count is read against the lines that produced it.
        for divergence in alerts:
            _diverged(divergence, standing)
        self._leverage_drift(state)
        # A readout of the findings, plus ``cleared``, which only the second
        # check knows (#682). One update clears every alert or none (#690).
        named_event(
            NamedEvent.ACCOUNT_RECONCILED,
            tier_1=findings.tier_1,
            tier_2=findings.tier_2,
            unvalued=findings.unvalued,
            suppressed=findings.suppressed,
            deferred=findings.deferred,
            unconfirmed=findings.unconfirmed,
            unpriced=findings.unpriced,
            cleared=0 if alerts else len(findings.alerts),
        )
        return divergences

    async def _recheck(
        self,
        state: VenueAccountState,
        findings: ReconcileFindings,
        standing: Standing,
    ) -> Standing:
        """The alerts still standing after the wait for new marks (#682, #690).

        The venue's read can be one mark update ahead of the feed. On testnet
        one update can move the mark past the band. So each alert waits for a
        new mark on every symbol its figure is computed from. The ledger is then
        read again and compared against the same snapshot. What stands after
        each check is ``ReconcileFindings.recheck``'s answer. This method owns
        the wait.

        The feed often repeats the old price with a newer stamp (#690). So the
        check runs on every update in the wait, not only the first.

        The wait is bounded. With no closing mark in time, the alerts stand. A
        missing mark must never hide a gap.
        """
        # With no alert there is nothing to check again. An account figure can
        # also have no terms. For example, a ``maintenance_margin`` alert has
        # none when the ledger holds no cross position. There is then no mark to
        # wait for, and ``marks_after`` returns at once for no symbols, so the
        # loop below would spin (#696). This pass's heal may already have closed
        # the gap. The alert still stands, and the next pass compares the healed
        # ledger (ADR-0040 §6).
        if not standing.terms:
            return standing
        writes_before = self._portfolio.writes_applied
        reading = standing.reading
        timer = asyncio.ensure_future(self._checkpointer.clock.sleep(_RECHECK_WAIT_SECONDS))
        try:
            # Every update in the wait, not only the first (#690). The feed
            # often repeats the old price with a newer stamp. A check on the
            # first update alone would compare the same gap twice.
            while True:
                # From the newest reading, not from ``standing``. A check that
                # kept the older alerts would otherwise see its own mark as new
                # again, and the loop would spin (#695).
                observed = {symbol: reading.mark_observed[symbol] for symbol in standing.terms}
                marks = asyncio.ensure_future(self._portfolio.marks_after(observed))
                try:
                    await asyncio.wait((marks, timer), return_when=asyncio.FIRST_COMPLETED)
                finally:
                    # Also on a cancel mid-wait, so no task outlives the pass.
                    marks.cancel()
                if timer.done() or not marks.done() or marks.cancelled():
                    return standing
                # A failed wait must not count as a new mark.
                marks.result()
                # A fill or a funding payment inside the wait is in the ledger
                # but not in the snapshot. A check would see it as a Tier-1
                # gap. A size gap silences its symbol's Tier-2 figures, and a
                # cash gap silences every account figure. Either would hide a
                # real gap. So the wait ends on the last update checked before
                # the write (#690).
                if self._portfolio.writes_applied != writes_before:
                    return standing
                reading = self._portfolio.ledger_reading(snapshot=state)
                standing = findings.recheck(
                    standing,
                    state,
                    reading,
                    band=self._band,
                    now_ns=self._checkpointer.clock.timestamp_ns(),
                )
                if not standing.alerts:
                    return standing
        finally:
            timer.cancel()

    def _leverage_drift(self, state: VenueAccountState) -> None:
        """Alert on a held symbol whose venue setting no longer matches config
        (ADR-0044 §10), and change nothing.

        Not a ``Divergence``, because it compares a setting an operator chose and
        not a computed number. An exact match, with no band and no heal.

        Ranged over the **venue's** rows, because the venue stores the setting
        for the positions it holds. That can include a symbol no strategy
        trades, where ``leverage_for`` answers the safe fallback that nobody
        chose. ``declared`` tells the two apart for the operator.
        """
        for position in state.positions:
            configured = self._portfolio.leverage_for(position.symbol)
            if position.leverage == configured:
                continue
            named_event(
                NamedEvent.LEVERAGE_DIVERGENCE,
                symbol=position.symbol,
                configured_mode=configured.mode,
                configured_leverage=configured.leverage,
                declared=self._portfolio.declares_leverage(position.symbol),
                venue_mode=position.leverage.mode,
                venue_leverage=position.leverage.leverage,
            )

    async def _mode_verified(self) -> bool:
        """Whether the venue still reports a mode this cycle may heal cash
        toward (ADR-0046 §4), recording the refusal when it does not.

        Asked **only when there is a cash heal to make**, because the read costs
        ten times the anchor read.

        A changed mode and an unreadable one both refuse the heal, because an
        unverified mode is not evidence of an unchanged one. This is a **freeze
        and not a fault**: the cash correction is dropped and the pass runs on.

        This is also the cycle's **one yield point between classifying and
        writing**. The cadence runs beside the saga in the runner's
        ``TaskGroup``, so a fill or a funding payment can be checkpointed while
        this read is in flight. The heals planned before it are then stale. The
        caller compares the write count after this call, on every verdict, and
        drops them (``ReconcileFindings.deferring``, #700). It does not plan
        them again, because the venue snapshot is older than the write.
        """
        verdict = await self._exchange.verify_account_mode()
        if verdict is AccountModeVerdict.VERIFIED:
            return True
        named_event(NamedEvent.ACCOUNT_MODE_UNVERIFIED, reason=verdict.value)
        return False

    @staticmethod
    def _record_heals(
        heals: tuple[_SizeHeal, ...],
        *,
        cash: _CashHeal | None,
        booked: HealChange | None,
    ) -> None:
        """One ``account.healed`` per correction this pass actually booked.

        Driven off what the **fold kept** (``HealChange.applied``). A retried pass
        mints the same ``event_id``s, so its fills are deduped and must not be
        announced as a move. The cash correction needs no such check: it is an
        assignment to a line this pass found unequal, so it always moved.

        Emitted **after** the checkpoint, so nothing is announced that the
        transaction could still refuse.
        """
        kept = frozenset[str]() if booked is None else booked.applied
        for heal in heals:
            if heal.fill.event_id in kept:
                _healed(heal.divergence, event_id=heal.fill.event_id)
        if cash is not None:
            _healed(cash.divergence, event_id=cash.correction.event_id)
