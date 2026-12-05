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

    One name covers both because one anchor failing one way is one failure, and
    a second event name would make an operator learn two vocabularies for it.
    What the two do not share is the **cost**: ``CADENCE`` loses this pass and
    the next deadline reads again, while ``BARRIER`` spends the startup budget
    and then faults the process (``invariants.md`` inv 1). A field rather than a
    second name is the call ``reconcile.frozen`` already makes for its own two
    scopes — the catalog is closed (ADR-0020/0045) and nothing routes on the
    difference, but plenty reads it.
    """

    BARRIER = "barrier"
    CADENCE = "cadence"


class DivergenceTier(Enum):
    """Which of ADR-0034's two tiers a disagreement was found at.

    The tier is the whole of what classification decides, because it is what
    every later response turns on: Tier-1 is *accumulated* state — a gap there
    compounds into every future number, so it carries zero economic tolerance
    and is healed through a synthetic event — while Tier-2 is *recomputed on
    every read* and can only ever be alerted on, inside a band. Carrying the
    tier on the record rather than in the shape of two collections keeps that
    single decision in one place for the two slices that act on it.
    """

    TIER_1 = "tier-1"
    TIER_2 = "tier-2"


class DivergenceField(Enum):
    """Which figure of the account snapshot a disagreement was found on.

    Closed rather than a free string, and for the same reason ``tier`` beside it
    is: the two slices that consume the classification both **branch** on it —
    #178 heals a cash line and a size through different synthetic events, and
    #194 bands a Tier-2 figure against the notional its own mark-sensitivity
    flows through — so a name is a case label, not a caption. Left as literals
    across four construction sites here and every branch there, a typo is a case
    that silently never fires, on a cadence whose whole job is to notice what
    nothing else would.

    The account grain's figures carry no symbol; the per-symbol ones do
    (``Divergence.symbol``), which is the other half of what a consumer keys on.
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

    Both sides are carried, never their difference: the heal that lands next
    needs the venue's number as its **target** (ADR-0034 makes the venue
    authoritative), and an operator reading the record needs to see the pair to
    tell a missed fill from a duplicated one. A delta alone answers neither.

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
    band is still a pair the cycle found and recorded, it is simply not one an
    operator is woken for. Putting it at classification instead would leave the
    pass's own summary claiming agreement on a book it had measured a gap in.

    Tier-2 has a band at all — where Tier-1 carries zero economic tolerance —
    because the venue's mark is a robust median this engine does not replicate
    bit-for-bit (ADR-0034). The two sides therefore never agree exactly, and an
    unbanded alert fires on every healthy cycle, which is how an alert channel
    becomes one nobody reads.
    """

    atol: Decimal = Decimal("0.01")
    """The rounding floor, in quote currency, and *only* that (ADR-0046 §5).

    It is not the band's working term: what a real skew moves scales with the
    notional the figure's mark-sensitivity flows through, and the relative term
    carrying that reference lands with it. ``atol`` is what remains when the
    reference is small enough that nothing else does — the last cent, below
    which two sides disagreeing is arithmetic rather than a finding.
    """

    rtol: Decimal = Decimal("0.001")
    """The working term, scaled by the **notional** reference (ADR-0046 §5).

    Every formula in this surface reproduces the venue exactly when fed the
    venue's own mark (#142), so what the band absorbs is **mark skew and nothing
    else** — one relative error ``ε`` from which each quantity's own error
    follows, and each follows it through a notional. Hence a relative term at
    all, and hence a reference that is a notional rather than the quantity being
    compared.

    ``0.001`` against #142's measured 3 s p99 skew of ``1.4e-04`` is about 7x
    headroom on the self-scaled quantities and about 3.6x on ``free_margin``,
    which is the tightest case at ``(1 + 1/L)·ε·Σnotional``. Deliberately not
    widened to give the worst quantity the same margin as the best: that buys
    ``free_margin`` headroom by blinding every figure beside it.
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

    An explicit term rather than a multiple of ``reconcile.account_interval_seconds``,
    which is the runner's pacing: deriving it there would make a slower cadence
    silently tolerate an older mark, coupling how often we look to how stale a
    price may be — two decisions with no reason to move together.
    """

    def __post_init__(self) -> None:
        # A bad age stops the boot, not the reconcile pass.
        duration_ns(self.mark_max_age_seconds, name="mark_max_age_seconds")

    def stale(self, *, age_ns: int) -> bool:
        """Whether a mark that old puts its figures past the band's evidence."""
        return age_ns > duration_ns(self.mark_max_age_seconds, name="mark_max_age_seconds")

    def covers(self, divergence: Divergence, *, reference: Decimal | None) -> bool:
        """Whether the band absorbs ``divergence``, leaving it unalerted.

        ``reference`` is the notional the divergent quantity's mark-sensitivity
        flows through — the position's for a per-symbol uPnL, the book's total
        for an account-grain figure (ADR-0046 §5). It is emphatically **not**
        either side of the comparison: ``free_margin`` passes through zero on a
        fully-deployed account, so a self-scaled band collapses onto ``atol``
        exactly where the book is largest and the skew it must absorb is worst.

        A ``None`` reference is a book whose notional is waiting on a mark, and
        it falls back to ``atol`` alone — the conservative direction, since a
        narrower band alerts rather than stays quiet.

        **No cadence reaches that arm today**, and it is worth saying so here
        rather than leaving a reader to believe a live path depends on it: a
        reference this method cannot compute belongs to a figure the
        classification already dropped (see ``_reference``).

        This paragraph used to expect the three fields #291 adds to break that,
        being folded per symbol and so free to fail apart from the reference.
        They do not, and each closes it differently. ``notional``'s reference is
        the figure itself. A cross ``margin_used`` is ``notional / L`` and an
        isolated one inherits from the uPnL computed off the same absent mark,
        so both go unknown exactly when the notional does — and the one shape
        where they come apart, an account-net flat over offsetting legs, is not
        ``holds`` and never reaches a classifier. Account ``maintenance_margin``
        closes it from the other end: ``_account_grain`` drops the finding
        when the cross-subset Σ is ``None``, so ``_reference`` only ever
        recomputes a Σ already proven to exist.

        Unreached is not untested: ``ReconcileFindings.classify`` takes the
        reading as an argument, so ``tests/engine/test_reconcile_findings.py``
        pins the fallback on a reading built by hand.
        """
        floor = self.atol if reference is None else max(self.atol, self.rtol * abs(reference))
        return abs(divergence.ledger - divergence.venue) <= floor


@dataclass(frozen=True, slots=True, kw_only=True)
class _SizeHeal:
    """A Tier-1 size finding and the synthetic fill built to close it.

    The pair is carried from the moment it exists rather than rebuilt at the
    announcement, because the two are only relatable by the predicate that
    produced them: ``ReconcileFindings.classify`` decides which findings heal, and anything
    downstream re-deriving that decision is a second statement of it that can
    drift. The announcement needs both halves — the ``event_id`` off the
    synthetic, and the ledger/venue pair off the finding, since a fill carries
    only its delta and the pair is what an operator reads.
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
    means no new mark arrived, or the pass did not wait (#694, #696, #698). It
    tells that apart from several marks that all left the gap open. It can count
    later checks than the one the alerts come from (#695).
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
    applied with.

    Decimals are stringified for the reason every other record's are: a figure
    an operator greps for has to render identically wherever the line lands,
    and a ``Decimal`` is at the renderer's mercy on the way out.
    """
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

    The same shape ``_healed`` records, minus the ``event_id`` it has nothing to
    carry: Tier-2 is recomputed on every read and never stored, so there is no
    key it was applied under because nothing was applied. That absence *is* the
    tier — an alert here and a heal there are the two responses ADR-0034 splits
    the surface into, and they are deliberately one vocabulary otherwise.

    ``marks`` names the mark behind each term of the figure and its age (#682),
    as ``"BTC=65100 age=0.300s, ETH=3000 age=0.410s"``. Without it, the soak
    had to line each alert up against the feed by hand. One string, because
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
    checks, ``None`` for the account's own pool. A Tier-2 figure landing on a
    grain in here is the same missed fill restated in dollars: Tier-1 alerts
    and heals it, so the second report is noise an operator cannot act on, and
    it is loudest exactly when the ledger is worst.

    Grains only. A symbol in here also explains the account figures whose Σ
    counts it, and that is ``_explained_by_tier_1``'s question, asked per
    finding through ``_counted`` (#322).

    Read off the **findings** rather than the heal plan, which matters for the
    account grain: ADR-0046 §4 refuses a cash heal on an unverifiable account
    mode while still counting the finding, and a snapshot that cycle has
    declared unreliable is the last one to alert an equity against. Keyed on the
    plan, that pass would fall silent on Tier-1 and shout on Tier-2.
    """
    return frozenset(
        divergence.symbol for divergence in divergences if divergence.tier is DivergenceTier.TIER_1
    )


def _stale_symbols(reading: LedgerReading, *, now_ns: int, band: ValuationBand) -> frozenset[str]:
    """The held symbols whose mark is too old to band (ADR-0040 §6).

    Ranged over **held** symbols, on the cycle's own held-ness rule: a stale
    mark for a symbol carrying no exposure values nothing, and counting it would
    let a symbol closed hours ago silence the book it is no longer part of. That
    rule is ``LedgerReading.holds`` and not a second spelling of it — this
    function used to re-write the expression inline because a module-level
    helper could not reach the method it lived on.

    Symbols only. Which figures a stale symbol silences is ``_rests_on_stale``'s
    question, asked per finding, because the account-grain figures are not all
    Σs over the same terms.
    """
    return frozenset(
        symbol
        for symbol, ts_ns in reading.mark_observed.items()
        if reading.holds(symbol) and band.stale(age_ns=now_ns - ts_ns)
    )


def _terms(reading: LedgerReading, *, field: DivergenceField, symbol: str | None) -> frozenset[str]:
    """The symbols whose valuations a compared figure is a Σ over (#304).

    One answer, asked by every rule that ranges over a figure's terms: the
    staleness rule, the band's reference and the maintenance Σ itself. Before
    this each spelled the subset on its own, and #305 was one of them missing
    the narrowing the other two had.

    A per-symbol figure is a Σ over one term, its own symbol. An account-grain
    figure is a Σ over the **held** symbols, on the cycle's one held-ness rule.
    ``maintenance_margin`` alone narrows further, to the held symbols the
    ledger holds **cross**, because that is the subset its venue side counts
    (ADR-0046 §2.1).

    Cross-ness is the run's config, read off the ledger's own row and never
    off the venue snapshot. The Σ being scoped is the ledger's, and a venue
    that disagrees on the mode is already a ``LEVERAGE_DIVERGENCE`` (ADR-0044
    §10). Taking its word here would move a symbol in or out of our subset on
    the strength of the very setting that check exists to report.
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

    The narrowing half of ``_terms``, on its own because rule (1) asks it
    about a symbol the ledger may not hold (#322). Every account figure counts
    every position, except ``maintenance_margin``, which counts the cross
    subset alone (ADR-0046 §2.1). Cross-ness is read off the ledger's row and
    nowhere else (#304). A symbol without a row has no mode to read, so it is
    not counted there. That errs toward a maintenance alert, never toward
    silencing one.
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

    Ranged over the Tier-1 symbols, not over what the ledger holds. A size
    finding puts its symbol on at least one side by definition, and the
    compared figure is the difference between the two sides' Σs. A missed
    opening fill is a symbol the ledger is flat in, and its uPnL is the whole
    equity gap. Ranging over held symbols, as the staleness rule does, would
    miss exactly that case. The narrowing is still ``_counted``, the one the
    staleness rule reads through ``_terms``, so the two rules cannot disagree
    about which figures a symbol flows into.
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

    One rule with two grains, and the grain is the divergence's own: a per-symbol
    figure carries a ``symbol`` and errs by that position's notional, while an
    account-grain figure carries none and errs by at most the book's total —
    ``equity`` and ``free_margin`` are both Σs over every position's valuation,
    so a skew reaches them through every notional at once.

    ``margin_used`` is the exception, and it is the same rule rather than a
    second one: the quantity is *self-scaling* (ADR-0046 §5), so its reference
    is the notional a skew reaches **it** through — which the margin mode
    decides, because the two modes post by different rules. Cross posts
    ``notional / L`` out of the shared pool and is referenced against that, not
    the exposure above it: referenced against the exposure the band would be
    ``L`` times too wide, and widest at the leverage where a margin gap is worth
    the most. Isolated posts a locked bucket marked to market — ``collateral +
    uPnL``, which no leverage divides — so the skew arrives at full exposure and
    the reference is the position's own notional. Divided anyway, the band is
    ``L`` times too *narrow* on every isolated book, and narrowest at the
    leverage an operator reached for to hold a larger position.

    ``maintenance_margin`` is the second exception and, again, the same rule:
    it is the one field whose reported and compared quantities differ, and the
    reference follows the **compared** one. ADR-0046 §2.1 narrows the comparison
    to the cross subset because the venue's field omits isolated positions, so
    the reference is that subset's Σ and not the book's — recomputed here rather
    than read off ``divergence.ledger``, which would make the band a function of
    the number under test. Left at the account-grain default the band widens by
    ``Σ_all / Σ_cross``, which is unbounded and largest on an account holding a
    big isolated leg beside a small cross one — the primary shape in practice,
    and exactly where the tier-crossing signal ADR-0040 §4 exists for is worth
    the most.

    The Σ propagates the unknown the way ``domain.valuation`` does: one symbol
    waiting on a mark makes the *total* unknown, because a partial Σ used as a
    reference is a band silently narrowed by whichever symbol was left out —
    and narrowed most on the largest book, which is the one it least suits.

    **Unreachable through the three fields this cycle compares**, and stated
    because it is a guard rather than a path: the mark whose absence makes a
    notional unknown is the same one ``equity``, ``free_margin`` and a
    position's ``unrealized_pnl`` are computed from, so a divergence that
    survives classification always has its reference. Per symbol that is
    ``_per_symbol``'s own range — a held symbol whose ledger valuation is not
    ``None`` has a mark, hence a notional — and at the account grain the Σ goes
    unknown only when some held symbol lacks a mark, which drops both
    account-grain figures before the band is asked. It is kept, rather than
    narrowed to a total that cannot be ``None``, for #291's ``notional``,
    ``margin_used`` and ``maintenance_margin``: ``maintenance_margin``'s
    reference is the cross-subset Σ (ADR-0046 §2.1), which an absent
    ``InstrumentSpec`` can make unknown with every mark in place.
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

    ``size_findings`` is this pass's ``_sizes``, taken as an input and not
    worked out again. The cash heal waits on those same findings, so the check
    and the heal cannot disagree on which symbols diverged.

    Account grain, so the record carries no symbol: the account has one
    collateral pool and open PnL is not attributable to it. Ahead of the
    per-symbol findings because that is the order the two are read in — the
    pool first, then what it is backing.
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

    The cycle's one definition of "these two nets differ". ``_sizes`` reads it
    for the ledger against the venue. The size heal read it too, for the
    ledger before the venue read against the ledger after it (#284), until
    #324 replaced that compare with the fill stamps. It stays named
    because the grain below is a claim of its own, not a detail of one caller.

    Ranged over the **union** of both symbol sets, with an absent side reading
    flat. Either half alone is a check that cannot see the direction it is not
    looking in: one side's symbols miss a position only the other side still
    carries. Flat and absent are one state, the same answer ``holds`` gives, so
    a symbol traded to flat sits in one fold at zero and agrees with the other
    omitting it.

    Exact inequality is the whole tolerance. Tier-1 accumulates, so any gap is
    a missed or duplicated fill rather than noise (ADR-0034). Sorted by symbol
    so a caller's report is a function of the book and not of dict order.
    """
    sizes = (
        (symbol, left.get(symbol, _ZERO), right.get(symbol, _ZERO))
        for symbol in sorted(left.keys() | right.keys())
    )
    return tuple(row for row in sizes if row[1] != row[2])


def _sizes(state: VenueAccountState, reading: LedgerReading) -> tuple[Divergence, ...]:
    """Tier-1: the account-net signed size per symbol against the venue's.

    Over the union of both sides (``_net_diff``): comparing only what the venue
    returned misses a position the ledger believes it holds and the venue has
    closed, and comparing only what the ledger knows about misses flow the
    engine never placed (ADR-0038's unattributed partition), which the account
    is nonetheless carrying margin for.

    The ledger's half is the reading's net fold, which is also what ``holds``
    reads: the grain that decides a symbol is flat and the grain that decides
    it is unheld cannot be looking at two folds.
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

    ``_PerSymbol``'s sibling one grain up. It is a sibling and not the same
    type because the two grains read different things (ADR-0041 §4). A
    per-symbol figure reads a row against a venue position. An account figure
    reads the whole reading against the whole snapshot. The classifier and
    the ``unvalued`` count both range over ``_ACCOUNT_GRAIN``. Before it
    (#335), the three figures were three classifiers of one shape. The count
    kept a fourth tuple by hand, and fell a figure short in silence when one
    was forgotten.
    """

    field: DivergenceField
    ledger: Callable[[LedgerReading], Decimal | None]
    """The figure as the ledger computed it, unknown when a term is."""
    venue: Callable[[VenueAccountState], Decimal]
    """The same figure as the venue published it."""


def _cross_maintenance(reading: LedgerReading) -> Decimal | None:
    """The ledger's maintenance Σ over its **cross** held symbols, or ``None``.

    The one figure whose two sides are scoped differently, and the narrowing is
    ours to do: the venue's ``crossMaintenanceMarginUsed`` counts cross
    positions and silently omits isolated ones (ADR-0046 §2.1), while ADR-0040
    §2's account row is a Σ over every position. A total handed over whole
    cannot be narrowed to a subset afterwards, which is why the reading carries
    the terms and this adds them up.

    Which symbols count is ``_terms``'s answer, and why the mode is read off
    the ledger's row is stated there. The missing term that makes this Σ
    unknown is an absent ``InstrumentSpec`` as often as an absent mark, so
    this figure can go unknown with every mark in place.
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
    # The pool left to open against. Mark-dependent through both its terms
    # (``equity − total_margin_used``, and at the default isolated 1x the
    # margin term is each locked bucket marked to market), so it is recomputed
    # on every read and alerted on rather than healed. Compared at all because
    # the venue publishes it: ``effective_leverage`` has no venue counterpart
    # and is never cross-checked. What the venue's side is *not* is
    # ``withdrawable``, which also deducts margin reserved by resting orders,
    # the normal state of a running engine and a gap no band absorbs (ADR-0046
    # §2). The adapter hands over the cross pair's difference, and that pair
    # needs no narrowing to the cross subset the way maintenance does: each
    # half drops the same isolated term and it cancels.
    _AccountGrain(
        field=DivergenceField.FREE_MARGIN,
        ledger=lambda reading: reading.account.free_margin,
        venue=lambda state: state.free_margin,
    ),
    # The cross subset's maintenance, against the venue's own field. Compared
    # because it is the number ADR-0040 §4's tier-crossing alert is computed
    # off, and because the venue publishes one, narrowly. The cost ADR-0046
    # §2.1 states rather than hides is that isolated maintenance has no venue
    # cross-check at all: the venue publishes neither a per-position figure nor
    # an isolated total, so that half is computed-only. The *reported* figure
    # stays Σ-over-all, which is the honest account-wide maintenance a strategy
    # reads. Only the comparison narrows, which is why the ledger side is
    # ``_cross_maintenance`` and not ``reading.account.total_maintenance_margin``.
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

    Un-banded here, deliberately: the band gates the **alert** and never the
    classification, so a difference dropped at this step is one no band was ever
    asked about and the pass's own summary would claim agreement on.

    A ``None`` on the ledger's side is **not a divergence**: it means a term
    the Σ needs is unknown, a mark for equity and free margin, a mark or a rate
    for maintenance, so the figure is uncomputable rather than wrong (ADR-0041
    §6). Reporting the absence as a disagreement would alert on our own
    missing input while claiming the venue's number is at fault. Dropped from
    the findings, it is still counted on the cycle's record (``_unvalued``), so
    the pass that could not look is not read as the pass that agreed.

    Account grain, so the record carries no symbol: every figure here is owed
    against the one collateral pool (ADR-0041 §2).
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

    The declaration every per-symbol site follows: the classifier, the
    ``unvalued`` count and the band's reference all range over ``_PER_SYMBOL``
    rather than over a hand-kept list each (#304). Before it, the three
    classifiers were the same fourteen statements and the roster was spelled in
    four places, three of which failed silently when one was forgotten.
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
    # ``positionValue``, the venue's own exposure figure. Compared because it
    # is the band's **own input**: ADR-0046 §5 scales every Tier-2 tolerance on
    # this grain by the notional, so a drifted notional is a drifted tolerance
    # for every figure beside it. Unchecked, the band would widen exactly when
    # the book it measures is worst.
    _PerSymbol(
        field=DivergenceField.NOTIONAL,
        ledger=lambda row: row.notional,
        venue=lambda position: position.notional,
    ),
    # Posted margin, against the venue's own ``marginUsed``. Per symbol because
    # that is the grain the venue publishes it at (ADR-0041 §4). Compared
    # because it is the figure a margin call is computed off: free margin,
    # effective leverage and the distance to liquidation are this number or a
    # fold over it.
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

    Ranged over ``holds`` against the venue's own roster, where the Tier-1
    checks range over the union, and the asymmetry is the point. A symbol only
    one side carries has already been reported as a size divergence, and its
    Tier-2 gap is that same disagreement restated in another unit rather than
    a second finding: the valuation is not wrong, the book is. Reporting it
    twice would hand the alert step a record whose only honest response is to
    suppress it.

    Held-ness is the ledger's **net**, never presence in the rows: a closed
    position leaves its record behind, valuing flat at a real zero
    (``domain.valuation``'s per-term exemption), so a symbol traded back to
    flat would otherwise read as held here while reading as absent at Tier-1.
    One missed fill, reported once as size and once as valuation.

    ``None`` is skipped for the reason equity's is: a valuation waiting on a
    mark is unknown, not divergent. It is counted by ``_unvalued`` instead.
    Alerted and never healed, like the rest of the tier: a mark this engine
    has not seen yet is not a wrong ledger (ADR-0034).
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

    The account grain's **three** figures, plus every per-symbol figure that is
    waiting on a mark on a symbol **both** sides hold — the same ``holds``
    range the classifiers use, since a symbol only one side carries is already
    a Tier-1 size finding rather than a missing valuation. A symbol the ledger
    holds flat, or does not carry at all, reads as not held and so is never
    unvalued: nothing was going to value it.

    Per **figure** and not per symbol, which is the same rule the account grain
    below is counted by and the reason one unmarked symbol now costs three: its
    uPnL, its exposure and the margin posted against it are three comparisons
    the pass did not make, and a count of symbols would report a book with three
    figures missing and a book with nine as equally unlooked-at (ADR-0011 inv 1).

    ``margin_used`` is counted on the predicate it is *dropped* on and not on
    the mark behind it, which is the same reason ``free_margin`` is asked for
    separately below: an isolated figure is its bucket plus the uPnL, so the two
    go unknown together — an equivalence between two derivations rather than a
    rule either states, and one the cross arm does not share.

    ``maintenance_margin`` is asked for by **recomputing the Σ**, not read off
    ``reading.account.total_maintenance_margin`` beside the other two account
    figures, because those are two different quantities: the reported total is
    Σ-over-all and what this pass compared is the cross subset (ADR-0046 §2.1),
    so the reported one can be a number while the compared one is unknown. It is
    also the only member here that goes unknown with **every mark in place** —
    the missing term is an absent ``InstrumentSpec`` as often as an absent mark
    — which is exactly why the mark-keyed arm above could never stand in for it.

    Counted **one per figure the classification dropped**, which is why
    ``free_margin`` is asked for separately rather than read off ``equity``
    beside it. The two go unknown together today — a free margin is
    ``equity − total_margin_used``, and the missing mark that makes the
    margin term unknown is the one that makes equity unknown — but that is
    an equivalence between two derivations, not a rule either of them
    states. Read off equity alone, the count would answer for a figure it
    does not measure, and would fall a figure short the moment the two stop
    failing together. The count's whole job is to say how many figures went
    unlooked-at (ADR-0011 inv 1), so it ranges over ``_ACCOUNT_GRAIN``, the
    same roster ``_account_grain`` drops on, on the same predicate.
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
        # have woken someone": a gap the band absorbs was never going to
        # alert, and counting it would report a frozen mark stream on every
        # healthy cycle — the same noise the band exists to prevent, moved
        # into the record.
        if _rests_on_stale(divergence, stale, reading):
            suppressed += 1
            continue
        alerts.append(divergence)
    return tuple(alerts), suppressed


@dataclass(frozen=True, slots=True, kw_only=True)
class ReconcileFindings:
    """What one pass concluded about one snapshot: the cycle's pure core.

    Built by ``classify`` and by nothing else, from a ``VenueAccountState``, a
    ``LedgerReading``, a band and an instant. It emits nothing and reads nothing
    — every ``named_event`` stays on ``LedgerReconciliation``, which owns the
    order the records land in relative to the write between them.

    That split is what gives the five classifiers, the suppression rules and the
    band a seam of their own. Reached only through a whole cadence, three of
    their arms are unaddressable: they need a reading a real projection cannot
    produce — a notional unknown while the valuation beside it is known — and a
    projection is not the place to fake one.

    ``divergences`` is **everything measured** and ``alerts`` is the subset an
    operator is woken for; the two are deliberately not one filtered list. A
    pass records what it found whatever the band absorbs, so the counts on
    ``account.reconciled`` come off the first. The ``valuation.divergence``
    lines come off the second, once the cycle has checked them again on each
    new mark in the wait (#682, #690).

    The Tier-1 findings come with their heal plan (#335). Which findings heal
    is decided here, once, beside the findings themselves. The cycle applies
    the mode gate and writes what is left. A finding held back is counted, so
    a pass that deferred reads differently from one that healed.
    """

    divergences: tuple[Divergence, ...]
    alerts: tuple[Divergence, ...]
    """The Tier-2 findings that cleared the band, the Tier-1 grains and staleness."""
    suppressed: int
    """Findings that would have alerted but rest on a mark too old to band."""
    unvalued: int
    """Tier-2 figures dropped at classification for want of a mark (ADR-0041 §6)."""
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

        A named constructor rather than a free function, on the idiom
        ``Account.open``/``restore``/``ingest`` already established: the verb and
        the thing it produces get one name, and there is no way to hold findings
        that were not classified.

        ``now_ns`` is handed in rather than read from a clock, because a mark's
        age is a fact about the snapshot this comparison was made on — read
        later, beside the alerts, it would be measured against a clock the pass's
        own heal has already moved forward. The same instant stamps the heal.
        One key for the pass, so a size heal and the cash correction beside it
        retry as one unit.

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

        The leverage pair is read off each row of the reading, never from a
        book handed in beside it (#304). The row reports the pair the ledger
        valued that symbol against, which is the run's own config and the one
        thing the cross subset depends on. Read there, the classification cannot
        range over entries the venue never returned, and it cannot disagree
        with the margin figure it sits next to.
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
            # none is not healed this pass. ADR-0034's synthetic needs a price
            # to book against, and there is no honest substitute: a size booked
            # at an invented price puts a real number on ``entry_price`` and
            # makes every valuation off it wrong in a way no later cycle
            # re-examines. An unhealed symbol diverges again at the next
            # deadline and stays visible as a finding. The venue omits the
            # field on a position it does not carry, so a *closing* heal falls
            # under this too. Counted apart from ``deferred`` because it does
            # not clear on its own. A size finding always carries its symbol,
            # and the ``None`` arm only narrows the type. A finding with no
            # symbol has no price either, so it lands on the same count.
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
            # §2), and the unpack says so rather than assuming it: a second
            # would mean ``_net_cash`` had grown a grain, and healing to
            # whichever came first is the failure a ``next`` hides. Deliberately
            # not an ``InvariantViolation``, on ``exchange.py``'s adjudicator
            # idiom: no input through this seam reaches it, and the two fault
            # the run the same way. The target is the finding's own venue side,
            # so the figure healed to is the figure classified against.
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
        # The **account** anchor and not the whole ``Exchange``: one snapshot
        # read and the mode guard on it are the only venue members this cycle
        # touches, so the constructor states that it cannot place an order —
        # a claim the class docstring used to have to make in prose.
        self._exchange = exchange
        # The ``Checkpointer`` rather than the projection it lends, because this
        # cycle **writes**: a Tier-1 heal is one fold, one durable write and one
        # projection, in that order and with no yield between them — the exact
        # ordering ADR-0043 §4 gives that type to own. Taking the read-model
        # alone and reaching for a ``Store`` beside it would be the second store
        # parameter the ``Checkpointer`` exists to make unwireable.
        self._checkpointer = checkpointer
        self._portfolio = checkpointer.portfolio
        # Defaulted here rather than demanded, on the same terms as the runner's
        # own optional configs: every case that is not *about* the tolerance
        # gets the documented one, and the composition root passes the
        # operator's when there is one (``EngineConfig.band``).
        self._band = band if band is not None else ValuationBand()
        # In memory only. After a restart the first pass heals nothing, which
        # costs one pass and never heals a gap that was not seen twice.
        self._previous: frozenset[_Finding] = frozenset()

    async def materialise_account(self) -> bool:
        """The startup barrier's live-only first step: create the account row
        when the store holds none (ADR-0042 §6, ADR-0043 §6).

        Here rather than on the runner because this is the account grain's other
        venue read, and the grain now has an owner. The barrier composes two
        bound methods on the two components that own what each step proves —
        this one and ``Reconciler.reconcile_startup`` — so the runner keeps the
        *ordering* and nothing else, which is the only part of the barrier that
        is genuinely lifecycle.

        The predicate is the *row*, not the venue: paper reaches here already
        opened, seeded inside ``recover()`` from a config value that could not
        fail on connectivity, and a live restart reaches here opened by an
        earlier life. So the one state that reads the venue is a live **first**
        start, and both of the other two skip the read entirely rather than
        making one they would then discard.

        What that check decides here is only whether a **read is owed**, not
        whether the write is allowed. ADR-0042 §3's write-once rule is stated on
        ``materialise`` itself, which refuses an already-open ledger (ADR-0047
        §1): on live the genesis is *provenance only* — nothing cross-checks it,
        because there is no configured counterpart — so a second derivation would
        move a recorded number no later check could ever contradict, and a rule
        that lived only in this method would be one the next caller of that verb
        inherits nothing from. The two read the same predicate off the same
        store, so they cannot disagree about the row.

        ``False`` is a failed venue read, and the barrier retries it inside the
        one startup budget before faulting. Clearing the barrier on an account
        the venue never answered for is not an available outcome: that is
        ADR-0011's freeze-don't-guess applied to the cash line, and what keeps
        ADR-0041 §6's "``cash`` is never ``None``" true rather than intended.
        It is recorded under the same name the cadence's freeze uses — one
        anchor, one failure, one vocabulary — and it earns the record more,
        since this freeze faults the process where that one loses a pass.

        The write itself is the projection's rather than a ``Checkpointer``
        verb, for the same reason paper's genesis seed is: the ``Checkpointer``
        owns the orderings a caller could silently invert — fold before write
        before project, ledger before order cache — and opening a ledger is one
        write to one read-model with no ordering inside it.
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

        The single ``fetch_account_state`` read is the anchor and the whole
        cycle's venue cost (ADR-0034) — the account snapshot carries every
        symbol, so nothing here polls per symbol.

        ``None`` is a **frozen** cycle: the read failed, so there is nothing to
        reconcile against and nothing may be inferred from its absence — least
        of all a flat book (ADR-0011 inv 1). An empty tuple is the opposite
        answer, a book that agreed, and the two are deliberately not collapsed
        into one. The freeze costs this cycle alone; the next deadline reads
        again.

        The ledger's side is one ``LedgerReading``, taken in one call, as the
        venue's is one snapshot. Every member of it is a fold over every
        partition, so taking them together both halves the folds and gives the
        comparison one reading per side — the property ``domain.valuation``
        states about assembling a view in one call, kept by a named type rather
        than by the checks happening to be consecutive. Which is load-bearing
        rather than tidy: the heal below moves the cash line, and ``equity`` is
        ``cash + Σ uPnL``, so a reading taken again after it would report the
        venue as disagreeing by exactly the amount this cycle just moved — an
        alert about our own arithmetic, and one no Tier-1 equity finding exists
        to suppress it against.

        The checks in the wait (#682, #690) do read the ledger again after
        the heal. That is safe because a heal moves only figures a Tier-1
        finding explained, and those checks leave every such figure out. See
        ``ReconcileFindings.recheck``.

        ``wait_for_marks=False`` skips those checks, so the first comparison's
        alerts stand. Flatten passes it, because it holds back every close
        while a pass runs, and it reads no alert (#694). The heals are the
        same either way.

        One thing does come between that reading and the write, and only on a
        pass with a cash gap to close: the mode guard's venue read. A write that
        lands there drops the heals it made stale, and a later pass makes them
        (#700). The wait is skipped too, so the first comparison's alerts stand
        (#698).

        The classification itself is ``ReconcileFindings.classify``, which reads
        nothing and emits nothing: what stays here is the venue read, the write
        and the order the records land in around it.

        The pass is recorded with **what it found**, not merely that it ran, and
        the counts come off the findings rather than off the alerts — a figure
        the band absorbed was still measured. ``unvalued`` is the third outcome
        the two tier counts would otherwise hide: a Tier-2 figure the ledger
        cannot compute is dropped rather than reported (ADR-0041 §6), which is
        correct and leaves a pass that never looked indistinguishable from one
        that agreed. ``deferred`` and ``unpriced`` are the Tier-1 half of the
        same point: a finding held back is still counted in ``tier_1``, and
        without them a pass that deferred reads like one that healed (#335).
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
        # The pull is also the channel ADR-0039 kept alive for the one Tier-2
        # figure live reads through instead of computing (ADR-0040 §3), so the
        # snapshot is handed to the projection before anything is compared
        # against it — a cycle that classified first would leave the cadence's
        # own reader one pass behind the read it just made. It is not a
        # divergence input: we report the venue's own number, so there is
        # nothing here to diverge against.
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
            # The locked buckets ride the same snapshot and the same transaction
            # (ADR-0043 §3). Not a divergence input: live never computes this
            # number — the venue posts it, and ``updateIsolatedMargin`` is an
            # action this engine does not model — so there is one figure rather
            # than two, and nothing to compare. What the band eventually watches
            # is the ``margin_used`` computed *from* it (ADR-0040 §6). The
            # snapshot goes through whole. Which field the bucket is read from
            # is the projection's knowledge, not the cycle's.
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

        Neither a tier nor a band. It is not a ``Divergence`` because every
        member of that type is a **number** the two sides computed and this is a
        discrete pair an operator wrote: routed through the tuple it would take
        a tolerance that has nothing to measure, a heal that must never happen,
        and a place in the tier counts, where it would report the money line as
        disagreeing over a setting the money line is not affected by until the
        next position opens.

        The check is free and could not be bought more cheaply anywhere else:
        the setting rides the anchor snapshot the cycle already reads, so a
        cadence that skipped it would still have had the answer in hand.

        Ranged over the **venue's** rows rather than the cycle's net fold, which
        is the one place this check parts from Tier-2's held-ness predicate. The
        subject here is a setting the venue stores against a position the venue
        holds, and it is stored for exactly those; a symbol our ledger reads flat
        and the venue does not is a book we are already reporting a Tier-1 size
        finding on, and its leverage is live risk either way.

        That range reaches past the resolved book, which is why ``declared``
        rides the record. ``leverage_for`` answers a symbol no strategy trades
        with the safe fallback, and the answer is honest — the Tier-1 heal
        beside this one books that row into the ledger and ``valuation`` margins
        it at exactly that pair, so the disagreement is real and worth alerting.
        What would not be honest is the *name*: ``configured_*`` reads as a pair
        an operator chose, and for such a symbol nobody chose one. The bit
        separates the two pieces of advice — a declared drift is two settings
        that were both meant to apply, an undeclared one is a position this run
        never pushed a leverage for and does not trade.

        Never a write, and the seam says so rather than the code: this class is
        constructed against ``AccountAnchor``, whose two members are the snapshot
        read and the mode verdict, so there is no ``update_leverage`` here to
        call by accident. The refusal to re-push is structural.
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

        Asked **only when there is a cash heal to make**, which is the whole of
        why this check is affordable: ``userAbstraction`` is weight 20 against
        the anchor read's 2, so a per-cycle guard would spend ten times on the
        watchman what it spends on the thing watched, forever, to catch an event
        that takes a deliberate master-wallet action. On the divergence path it
        costs nothing in steady state and sits on the code path that does the
        damage rather than on a timer hoping to reach it first. A mode switch
        that produces no cash divergence is empty as a concern — the switch *is*
        a re-pooling of balances.

        Both non-verified verdicts take this branch, because an unverified mode
        is not evidence of an unchanged one: proceeding would heal on exactly
        the assumption the guard exists to stop the engine making. They differ
        only on the record, which is where an operator reads them.

        A **freeze and not a fault**, and the caller's shape says so — the cash
        correction is dropped and the pass runs on. Our fills are still our
        fills and every Tier-2 number is computed from ``(position, mark)``
        rather than from the venue, so what has become invalid is the
        cross-check and the heal, not the ledger.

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

        Driven off what the **fold kept**, never off the findings and never off
        the synthetics alone: a Tier-1 divergence the cycle declined to heal — a
        size it could not price — is reported on the pass's own record and has
        moved nothing, so a record here would answer an operator's "why did the
        ledger move" with a move that never happened.

        A synthetic the aggregate *refused* is the same claim reached through the
        one door the producer-side checks do not cover. ``classify`` can only
        decline to build a fill; whether the fill it built moved anything is
        ``Position.apply``'s answer, and on a retried pass it is no — the key is
        the cycle's stamp, so the second run of one pass mints the first's
        ``event_id`` and is deduped as a redelivery. ``apply_heal`` reports that
        verdict as the set of keys it kept, so this reads a membership rather
        than pairing its own input against the fold's output by position. The
        cash correction is not in it and needs no such check: it is an
        assignment against a line the same pass found unequal, so it always
        moved.

        The figures come back off the ``Divergence`` the synthetic was built
        from rather than off the synthetic itself, because a fill carries only
        its delta and the pair is what an operator reads: the same reason the
        finding carries both sides instead of their difference. The pair arrives
        already made (``_SizeHeal``, ``_CashHeal``) — a heal is announced against
        the finding it was built to close, not against one matched back to it
        here.

        Emitted **after** the checkpoint, so nothing is announced that the
        transaction could still refuse to keep.
        """
        kept = frozenset[str]() if booked is None else booked.applied
        for heal in heals:
            if heal.fill.event_id in kept:
                _healed(heal.divergence, event_id=heal.fill.event_id)
        if cash is not None:
            _healed(cash.divergence, event_id=cash.correction.event_id)
