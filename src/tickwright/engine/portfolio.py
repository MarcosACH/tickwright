"""``PortfolioProjection`` — the write-through projection of position and
account state (ADR-0035): the economic sibling of the order ``Cache``.

It is a **separate** projection from the ``Cache``, not a widening of it —
different key, different rows, different venue anchor — and, crucially, it is
**not a bus subscriber** for fills. Tier-1 is written synchronously on the
``ExecutionManager``'s fill-apply path, so the projection is the fill's *writer*
and applies it exactly once; a strategy reading its position from the
``OrderFilled`` handler reads the state that fill just produced (ADR-0045 §1).

The concrete carries a **wider read surface than the ``Portfolio`` seam** — every
partition including the reserved unattributed one — because reconciliation,
telemetry and the CLI read this class directly and a strategy must never make
those reads (ADR-0041 §8). The seam is implemented by ``ScopedPortfolio`` in
``scoped_portfolio.py``, which also reads open orders from the ``Cache``.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal

from tickwright.domain import (
    EMPTY_LEVERAGE_BOOK,
    Account,
    AccountSpec,
    AccountView,
    CashCorrection,
    Clock,
    FundingAccrual,
    InstrumentSpec,
    InvariantViolation,
    LeverageBook,
    LeverageSpec,
    LiquidationSource,
    MarkTick,
    OrderFillEvent,
    PartitionFill,
    Position,
    PositionChange,
    PositionView,
    ReconciliationFill,
    Side,
    Store,
    StoreAccountMismatch,
    SymbolValuation,
    VenueAccountState,
    account_net_size,
    account_valuation,
    account_view,
    position_view,
)
from tickwright.observability import NamedEvent, named_event

from .marks import LatestMarks

_ZERO = Decimal("0")

# What a fill did to a position → its cataloged name (ADR-0045 §2). A position
# change is never a bus event — it is an output derived from a fill already on
# the bus — so the named-event catalog is the only place it is observable from
# outside, and a ``PositionChange`` missing from this map fails with a KeyError.
_POSITION_EVENTS: dict[PositionChange, NamedEvent] = {
    PositionChange.OPENED: NamedEvent.POSITION_OPENED,
    PositionChange.CHANGED: NamedEvent.POSITION_CHANGED,
    PositionChange.CLOSED: NamedEvent.POSITION_CLOSED,
}


def _mismatch_report(disagreements: list[tuple[str, str, str]]) -> str:
    """Lay every disagreeing field out as a two-column diff (ADR-0042 §3).

    One line per field, both sides on it, remedy last. The store path in
    ADR-0042 §3's example is left out. The check holds a ``Store``, and the path
    or DSN is the adapter's own fact (ADR-0019).
    """
    label_width = max(len(label) for label, _, _ in disagreements) + 1
    stored_width = max(len(stored) for _, stored, _ in disagreements)
    rows = "\n".join(
        f"  {label + ':':<{label_width}} stored {stored:<{stored_width}}  "
        f"config declares {configured}"
        for label, stored, configured in disagreements
    )
    return (
        "the durable ledger belongs to a different account.\n"
        f"{rows}\n"
        "A different genesis is a different account history. Point the run at a "
        "fresh store to open a new ledger, or restore the declared values to "
        "resume this one."
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class LedgerChange:
    """One fill's effect on the ledger: folded in memory, not yet durable.

    The atomic path's hand-off (ADR-0043 §4). ``apply_fill`` returns it, the
    caller writes it with the order row in one transaction, then ``project``
    makes it readable.

    ``account`` and ``position`` are live references, not copies, and
    ``apply_fill`` has already advanced them. So a partition that traded before
    reads its new size as soon as the fold returns. Only a partition's **first**
    filing and the ``position.*`` announcement wait for the write. The caller
    keeps the rest off a reader by holding no ``await`` between the fold and
    the write.
    """

    account: Account
    position: Position
    changes: tuple[PositionChange, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class HealChange:
    """One reconcile cycle's whole Tier-1 heal: folded in memory, not yet durable.

    The unit is the whole cycle, written in one transaction. A crash mid-heal
    then leaves the ledger where the cycle found it, never half corrected, and
    the next deadline reads the same divergence again.

    ``fills`` are ``LedgerChange``es because a heal goes through the same
    idempotent path as a fill (ADR-0034). ``applied`` is the ``event_id`` of
    every synthetic the fold **kept**. One missing from it was deduped, moved
    nothing, and must not be announced.

    There is deliberately **no ``funding_mark``**. A funding correction
    re-enters as a keyed ``FundingAccrual`` through ``apply_funding``, the only
    write that may advance the watermark. A heal that moved the funding line
    without the mark would let the payment count twice (ADR-0043 §5.2/§9).
    """

    account: Account
    fills: tuple[LedgerChange, ...]
    applied: frozenset[str]
    collateral: tuple[Position, ...] = ()
    """The partitions whose locked bucket this cycle re-ingested (ADR-0043 §3).

    Apart from ``fills`` because this is an assignment, not a folded fill. A
    partition can be in both tuples, and the write dedupes. Non-empty is enough
    on its own to make a cycle worth writing."""


@dataclass(frozen=True, slots=True, kw_only=True)
class FundingChange:
    """One accrual's effect on the ledger: folded in memory, not yet durable.

    It carries many positions, because a symbol's accrual is split across every
    partition holding it. It carries no ``changes``, because an accrual never
    opens or closes a position, so each one announces ``position.changed``
    (ADR-0045 §2).

    ``funding_mark`` is the ``(symbol, boundary_ts)`` watermark advance. It must
    land in the same transaction as the funding line it guards (ADR-0043 §5.2).
    """

    account: Account
    positions: tuple[Position, ...]
    funding_mark: tuple[str, int]


@dataclass(frozen=True, slots=True, kw_only=True)
class LedgerReading:
    """The ledger's whole side of one reconcile pass, folded once.

    The counterpart of the venue's ``VenueAccountState``. ``account`` and
    ``rows`` are folds over **every** partition. The two mark maps cover every
    cached mark. All are taken at one instant. The pass must not mix two
    readings, because it writes. A figure read again after the heal would differ
    from the venue by exactly what the cycle just moved. The mode guard also
    awaits between the classification and the write (ADR-0046 §4).

    The checks in the wait for new marks do read again after the heal (#682,
    #690). They leave out every figure a Tier-1 finding explained. See
    ``ReconcileFindings.recheck``.

    It does not carry the leverage book, which is startup config that no fill
    can move. The folds are ``Mapping`` because ``frozen`` does not stop a
    caller changing a ``dict`` it points at.
    """

    account: AccountView
    rows: Mapping[str, SymbolValuation]
    """One row per symbol, every account-grain figure on it (#304).

    Per symbol because the venue publishes ``marginUsed`` per position (ADR-0041
    §4/§8), and because account maintenance is compared over the **cross
    subset** only (ADR-0046 §2.1). A total cannot be narrowed afterwards. Each
    row carries the leverage pair it was valued against, so the cross subset can
    be read off the reading."""
    mark_observed: Mapping[str, int]
    """When each cached mark was stamped: the age input, never a price."""
    mark_prices: Mapping[str, Decimal]
    """The mark each row was valued at. The ``valuation.divergence`` log shows
    it (#682), and an alert clears only when it equals the venue's mark (#695).
    No default, so a reading cannot drop the prices without saying so. An absent
    price shows as ``none`` in the log and never clears an alert."""

    @property
    def net(self) -> dict[str, Decimal]:
        """The account-net signed size per symbol, read off the rows.

        The Tier-1 size check ranges over this map's keys against the venue's,
        so it wants the map shape. The row is the source, so ``net`` and the
        Tier-2 figures beside it cannot come from two folds."""
        return {symbol: row.net for symbol, row in self.rows.items()}

    def holds(self, symbol: str) -> bool:
        """Whether the ledger carries exposure in ``symbol`` — the cycle's one
        held-ness predicate.

        Flat and absent are the **same** answer, as in the Tier-1 size check. A
        closed position leaves its row behind at zero, so presence in the map
        does not mean held.
        """
        row = self.rows.get(symbol)
        return row is not None and row.net != _ZERO


class PortfolioProjection:
    """The one owner of "what do I hold, and what has it earned"."""

    def __init__(
        self,
        *,
        spec: AccountSpec,
        store: Store,
        clock: Clock,
        leverage: LeverageBook = EMPTY_LEVERAGE_BOOK,
        specs: Mapping[str, InstrumentSpec] | None = None,
        marks: LatestMarks | None = None,
    ) -> None:
        # The venue's declaration, not just the account opened from it: it is
        # what tells the recovery path whether this run's genesis was *declared*
        # (paper) or is *ingested* (live, ``None``), which is the predicate the
        # genesis seed turns on (ADR-0043 §10).
        self._spec = spec
        self._store = store
        self._clock = clock
        self._account = Account.open(spec, ts_ns=clock.timestamp_ns())
        # Whether the durable account row exists. Latched once true, because
        # no row is ever deleted. See ``is_opened``.
        self._opened = False
        # Keyed ``(strategy_id, symbol)`` — the materialized runtime key of the
        # logical ``(account, strategy, symbol)`` grain, the account being a
        # deployment fact (ADR-0038). ``None`` is the reserved unattributed
        # partition, reachable here but never through the seam.
        self._positions: dict[tuple[str | None, str], Position] = {}
        # The fill stamp (#324). One count over every accepted fill, and per
        # symbol the count as of its last one. Run state, not ledger state: it
        # exists so the reconcile cycle can tell a symbol a fill moved during
        # a venue read from one that diverged, and a pass compares only stamps
        # taken on either side of its own reads. So it is not stored and starts
        # over at zero on a restart.
        self._fills_applied = 0
        self._last_fills: dict[str, int] = {}
        # Fills and funding payments together. Run state for the same reason
        # the fill stamp is. The Tier-2 recheck reads it (#682), and so does
        # the check after the mode read (#700).
        self._writes_applied = 0
        # The Tier-2 half. It is not ledger state, so it is not written on the
        # fill path. It is the process's one latest-mark view, written when the
        # feed publishes, so the guard and this projection read the same mark
        # even while the bus is held (ADR-0039, #714).
        self._marks = marks if marks is not None else LatestMarks()
        # The **resolved** per-symbol map (ADR-0044 §2), complete over the
        # strategy-traded set and identical to the one the ``Exchange`` holds,
        # because the composition root resolved it once and injected it twice.
        # The margin model reads it from here.
        self._leverage = leverage
        # The margin model's venue-sourced input (ADR-0040 §4), copied so the
        # venue's own universe is never mutated from here. A symbol absent from
        # it values to ``None``, never to a zero rate. Every production path
        # passes the venue's map.
        self._specs = dict(specs) if specs is not None else {}
        # The one Tier-2 figure live does not compute (ADR-0040 §3), cached off
        # the reconcile pull and **stale-frozen between cycles**. Empty before
        # the first read, so live reads ``None`` then. Paper never reads it.
        self._venue_liquidation: dict[str, Decimal | None] = {}

    def leverage_for(self, symbol: str) -> LeverageSpec:
        """The margin mode and leverage this run computes ``symbol`` against.

        Falls back to ADR-0040 §5's safest pair for a symbol the resolved map
        does not carry. A reconcile heal or a restored position can bring one in.
        ``declares_leverage`` tells the two cases apart.
        """
        return self._leverage.for_symbol(symbol)

    def declares_leverage(self, symbol: str) -> bool:
        """Whether the resolved book carries an entry for ``symbol``.

        For the one caller that reports the pair to an operator (ADR-0044 §10).
        Nothing in the valuation path may ask. An unconfigured symbol must be
        worth the same as one configured to the same pair.
        """
        return self._leverage.declares(symbol)

    def observe_mark(self, mark: MarkTick) -> None:
        """Take the latest mark for a symbol — the Tier-2 write verb (ADR-0039).

        Last value wins, with no history and deliberately **no store write**. A
        restart must recompute a valuation, never recover one. A late or
        superseded mark is harmless, so this half can be fed from the bus.
        """
        self._marks.observe_mark(mark)

    async def marks_after(self, observed: Mapping[str, int]) -> None:
        """Return once every symbol in ``observed`` has a mark newer than its stamp.

        ``observed`` is ``LedgerReading.mark_observed`` or a part of it. The
        reconcile cycle uses this to check a Tier-2 gap again on the next mark
        (#682). It never times out. The caller bounds the wait.
        """
        await self._marks.marks_after(observed)

    def latest_mark(self, symbol: str) -> MarkTick | None:
        """The last mark taken for ``symbol``, or ``None`` before the first one.

        The ``Checkpointer`` reads it for the guard's ``PreTradeReading``. Its
        age is not checked here. The guard holds the clock, so it judges that
        (ADR-0051).
        """
        return self._marks.latest_mark(symbol)

    def observe_venue_liquidation(self, state: VenueAccountState) -> None:
        """Take the venue's own liquidation prices — Tier-2's other write verb.

        On live they replace the formula (ADR-0040 §3). Last value wins, with
        **no store write** (ADR-0043 §3).

        The snapshot **replaces** the map and never merges into it. It carries
        every position the account holds, so a merge would keep the price of a
        position since closed. A *failed* read never reaches here, so the
        previous prices then stand (ADR-0011 inv 1).
        """
        self._venue_liquidation = {
            position.symbol: position.liquidation_price for position in state.positions
        }

    def apply_heal(
        self,
        fills: Sequence[ReconciliationFill],
        *,
        cash: CashCorrection | None = None,
        snapshot: VenueAccountState | None = None,
    ) -> HealChange | None:
        """Fold one cycle's Tier-1 heals — the account grain's write verb.

        Every fill goes through ``apply_fill``, never a write to
        ``signed_size``, so a heal gets the same dedup and checks as a venue
        fill (ADR-0034).

        The order is fixed:

        1. The fills. A size heal can open a partition that then takes a bucket.
        2. The locked collateral on ``snapshot`` (ADR-0043 §3). On live the
           venue authors this number, so it is ingested, not compared. It rides
           in this one transaction so a crash cannot leave a state the venue
           never held. A symbol of ours absent from the snapshot releases its
           bucket.
        3. The cash correction, **last**. A size heal that closes a position
           accrues realized PnL onto the cash line. Corrected first, that PnL
           would sit on top of the venue's figure and the next cycle would
           report it as a new divergence.

        The correction carries the venue's net cash (#582). The cash line
        becomes that figure plus the ledger's cost basis after the fills. So the
        venue's cost basis, which it may have rounded, never enters the line.

        Returns ``None`` when nothing moved, so the caller writes nothing. That
        is judged on ``applied`` and not on ``fills``: a retried cycle mints the
        same ``event_id``s and ``Position.apply`` refuses every one of them. A
        refused fill mutates neither aggregate. An ingest alone counts as a move.
        """
        folded: list[LedgerChange] = []
        applied: set[str] = set()
        for fill in fills:
            change = self.apply_fill(fill, side=fill.side)
            folded.append(change)
            if change.changes:
                # Unique within a pass: the key is ``reconcile:{symbol}:{ts_ns}``
                # and the cycle emits at most one size finding per symbol, so a
                # set loses nothing a list would have kept.
                applied.add(fill.event_id)
        # A heal can open a partition that ``project`` files only later. The
        # ingest and the cash line both need it now (#703).
        held = dict(self._positions)
        held.update(
            ((change.position.strategy_id, change.position.symbol), change.position)
            for change in folded
        )
        ingested = () if snapshot is None else self._ingest_collateral(snapshot, held.values())
        if not applied and cash is None and not ingested:
            return None
        if cash is not None:
            basis = sum((position.cost_basis for position in held.values()), _ZERO)
            self._account.correct_cash(cash.net_cash + basis, event_id=cash.event_id)
        return HealChange(
            account=self._account,
            fills=tuple(folded),
            applied=frozenset(applied),
            collateral=ingested,
        )

    def _ingest_collateral(
        self, snapshot: VenueAccountState, held: Iterable[Position]
    ) -> tuple[Position, ...]:
        """Take the venue's locked buckets onto the partitions holding them.

        ``held`` is the filed partitions plus any the same heal opened. The
        heal's are not filed yet, and skipping them left their bucket unposted
        for a whole pass (#703).

        Iterates **our** partitions, not the venue's positions, so a symbol the
        snapshot does not mention releases its bucket. A venue ``None`` is the
        same release: it means "cross, backed by the account pool" (ADR-0043
        §3). Both land on ``0``. Our own ``None`` means an unposted bucket
        (#522).

        Returns only the partitions it actually **moved**, so an unchanged book
        writes nothing.

        An unposted bucket is posted only by a snapshot that **carries** our
        position, meaning the venue's size for the symbol equals our account
        net (#516). The cadence reads the venue and then waits, and a fill can
        land in between. A snapshot older than that fill describes a position
        we no longer hold, so its bucket is not ours. A partition whose bucket
        is posted takes its share as before.
        """
        partitions = tuple(held)
        venue = {position.symbol: position.signed_size for position in snapshot.positions}
        carried = {
            symbol
            for symbol, net in account_net_size(partitions).items()
            if venue.get(symbol, _ZERO) == net
        }
        moved: list[Position] = []
        for position, share in self._venue_shares(snapshot, partitions):
            if position.isolated_collateral is None and position.symbol not in carried:
                continue
            if position.isolated_collateral != share:
                position.isolated_collateral = share
                moved.append(position)
        return tuple(moved)

    def _venue_shares(
        self, snapshot: VenueAccountState, held: Iterable[Position]
    ) -> list[tuple[Position, Decimal]]:
        """Each partition in ``held`` beside its share of the bucket the venue
        posts.

        Shared by the ingest and by ``ledger_reading``, so the reconcile
        compares against the same bucket the ingest is about to write (#402).
        """
        # The one place that decides which venue field the bucket is read from.
        venue = {position.symbol: position.isolated_collateral for position in snapshot.positions}
        by_symbol: dict[str, list[Position]] = {}
        for position in held:
            by_symbol.setdefault(position.symbol, []).append(position)
        shares: list[tuple[Position, Decimal]] = []
        for symbol, partitions in by_symbol.items():
            bucket = venue.get(symbol)
            across = tuple(partitions)
            # ``strict``: one share per partition is ``_share``'s own invariant,
            # and a silent truncation here would leave a partition holding the
            # previous cycle's bucket while the Σ still looked right.
            shares.extend(
                zip(
                    across,
                    self._share(_ZERO if bucket is None else bucket, across=across),
                    strict=True,
                )
            )
        return shares

    @staticmethod
    def _share(bucket: Decimal, *, across: tuple[Position, ...]) -> tuple[Decimal, ...]:
        """Divide one symbol's venue bucket across the partitions holding it.

        Pro-rata by **magnitude**, where ``_split`` is signed. A share of
        collateral cannot be negative, so offsetting legs each hold a positive
        share.

        **The last partition takes the residue**, so the shares sum to the
        venue's number exactly. ``Decimal`` division is inexact, and a rounded
        split would make our own ``margin_used`` drift from the venue's.

        With no exposure in the symbol every share is ``0``, since there is no
        weight to divide by.
        """
        exposure = sum((abs(position.signed_size) for position in across), _ZERO)
        if exposure == _ZERO:
            return tuple(_ZERO for _ in across)
        shares = []
        allocated = _ZERO
        for position in across[:-1]:
            share = bucket * abs(position.signed_size) / exposure
            shares.append(share)
            allocated += share
        shares.append(bucket - allocated)
        return tuple(shares)

    def apply_fill(
        self, event: OrderFillEvent | ReconciliationFill | PartitionFill, *, side: Side
    ) -> LedgerChange:
        """Fold a fill into its partition and the cash line — the single write
        verb of the Tier-1 path.

        ``side`` comes from the saga rather than the event: ``OrderFillEvent``
        carries the trade and the ``Order`` carries the direction, and the
        ``ExecutionManager`` holds both. A redelivered fill is a no-op in both
        aggregates and returns a change with nothing in it, so it announces
        nothing.

        Returns rather than publishes: the caller must make the returned change
        durable before handing it back to ``project`` (ADR-0043 §4).
        """
        key = (event.strategy_id, event.symbol)
        position = self._positions.get(key)
        if position is None:
            # Not filed here. ``project`` files it once the write has landed, so
            # a fill the aggregate refuses leaves no trace. Filed by a refusal,
            # it would report a symbol that was never traded as traded flat.
            position = Position(strategy_id=event.strategy_id, symbol=event.symbol)
        realized_before = position.realized_pnl
        fees_before = position.fees
        changes = position.apply(event, side=side)
        if changes:
            # Both cash deltas are read off the position, never off the event
            # (ADR-0042 §4). ``Position.apply`` dedups the fill, so a redelivery
            # adds zero and the cash line needs no applied set of its own.
            self._account.accrue_realized(
                position.realized_pnl - realized_before, event_id=event.event_id
            )
            # Not ``event.fee``, which would charge a redelivered fill again.
            # ``Account`` owns the sign (ADR-0042 §4).
            self._account.accrue_fee(position.fees - fees_before, event_id=event.event_id)
            # Stamped behind the same gatekeeper, so a redelivery that moved
            # nothing does not read as movement to the reconcile cycle (#324).
            self._fills_applied += 1
            self._writes_applied += 1
            self._last_fills[event.symbol] = self._fills_applied
        self._lock_isolated_collateral(position, changes)
        return LedgerChange(account=self._account, position=position, changes=changes)

    @property
    def fills_applied(self) -> int:
        """How many fills this ledger has accepted this run.

        The reconcile cycle reads it before its account read and again beside
        its ledger reading, for the mode check (#700). Each count goes to
        ``filled_since`` after. A symbol stamped above that count took a fill
        while the read was in flight (#324).
        """
        return self._fills_applied

    def filled_since(self, fills_before: int) -> frozenset[str]:
        """The symbols a fill touched after this ledger's count stood at
        ``fills_before``. The cycle's one movement predicate (#324).

        The cycle reads ``fills_applied`` before its account read and asks this
        beside the reading it takes after. It does the same around the mode
        check (#700), and takes no second reading to ask (#698). A symbol named
        here took a fill while that venue read was in flight. Its size finding
        may be stale, so it is reported rather than healed.

        Read off the stamps and not the net, because the rule is "any fill
        touched it". A fill and its reverse inside one read window leave the net
        where it was and are still movement. A symbol no fill touched this run
        has no stamp and is never named.
        """
        return frozenset(
            symbol for symbol, last_fill in self._last_fills.items() if last_fill > fills_before
        )

    @property
    def writes_applied(self) -> int:
        """How many fills and funding payments this ledger has accepted this run.

        The reconcile cycle's own size heals count too, because they go through
        ``apply_fill``. So each reader takes its first count where no heal of
        its own pass can land before the second.

        The cycle reads it beside its ledger reading and after the mode check
        (#700). A change means the planned cash heal is stale, and the pass
        skips the Tier-2 recheck (#698). The recheck reads it before its wait,
        which is after the heals, and on each new mark (#682, #690). Either
        write moves a figure the venue snapshot cannot see, so a change means
        no later check can be trusted.
        """
        return self._writes_applied

    def _lock_isolated_collateral(
        self, position: Position, changes: tuple[PositionChange, ...]
    ) -> None:
        """Set an isolated position's own margin after a fill moves the position.

        Paper does not model ``updateIsolatedMargin``, so the bucket is whatever
        the open put in it — ``notional / leverage`` at the entry the fold just
        booked — and nothing between the two ends moves it (ADR-0040 §1). That is
        why paper reads the two regime changes rather than running on every fill:
        an add on the same side reports ``CHANGED``, and recomputing there would
        silently top the bucket up.

        Live computes no bucket. An open, an add and a partial close all leave
        the bucket unposted until the next ingest (#516, #518, #522). The venue
        moves the bucket on each, by an amount we do not model.

        **The close releases on both paths.** A flat position holds no isolated
        margin on the venue, so zero is a fact and not a guess. A bucket left
        behind would count in ``total_margin_used``. Paper has no reconcile to
        clear it, and on live it raised a false ``free_margin`` divergence
        (#402).

        Release, then lock, and not exclusive branches: a flip through zero
        announces ``(CLOSED, OPENED)`` and owes the **residual's** bucket.
        Release runs whatever the mode is, because a symbol reconfigured to
        cross between two runs still has to give back its isolated bucket.

        A Tier-1 write, so a restart restores the number and never derives it
        again from a leverage that may have changed.
        """
        if PositionChange.CLOSED in changes:
            # A flat bucket of 0 is known, so it no longer waits for the venue.
            position.isolated_collateral = _ZERO
        opened = PositionChange.OPENED in changes
        if not opened and PositionChange.CHANGED not in changes:
            return
        leverage = self.leverage_for(position.symbol)
        if leverage.mode != "isolated":
            # Cross posts no bucket of its own — its margin comes out of the
            # account pool, which is the whole difference between the modes.
            return
        if not self._spec.declares_genesis:
            # Live ingests the bucket and never computes it (ADR-0043 §3/§10).
            # A computed one would be a number the venue never posted. The row
            # saves the unposted state too, so a restart reads it as unknown
            # (#522).
            position.isolated_collateral = None
            return
        if not opened:
            # Paper keeps the open's bucket until the close (ADR-0040 §1).
            return
        position.isolated_collateral = (
            abs(position.signed_size) * position.entry_price / leverage.leverage
        )

    def apply_funding(self, accrual: FundingAccrual) -> FundingChange | None:
        """Fold one settled boundary into the funding line and the cash line.

        Returns ``None`` for an accrual that is already counted. Two gates decide
        that, both read before the split (ADR-0043 §5.2):

        - **Genesis.** Opening cash already includes every payment settled at or
          before the genesis instant. The ``userFundings`` snapshot sends those
          payments again, and a fresh ledger has no mark to stop them (#349).
          Both sides of the comparison are venue time.
        - **The symbol's watermark.** It is a durable read, so an accrual applied
          before a restart is still dropped after it. One mark per symbol, never
          per partition: a partition created after a boundary would have no mark.

        Cash moves by the full amount **whether or not a partition is there to
        take it**, because the payment is a fact about the account. A fill can
        take the symbol flat between the venue's boundary and this fold. Then the
        partitions' funding lines sum to less than the cash moved, and no later
        pass corrects it. The cash line is the one that stays right. A replay on
        the in-memory bus cannot reach this. A ``LiveClock`` paper run or
        ``KafkaBus`` can.

        Returns rather than writes: the caller must make the change durable
        before the run goes on, as with ``apply_fill``.
        """
        if accrual.boundary_ts_ns <= self._account.genesis_ts_ns:
            return None
        mark = self._store.funding_mark(accrual.symbol)
        if mark is not None and accrual.boundary_ts_ns <= mark:
            return None
        exposed = tuple(
            position
            for (_owner, symbol), position in self._positions.items()
            if symbol == accrual.symbol and not position.is_flat
        )
        self._split(accrual.amount, across=exposed)
        # ``Account`` owns no sign here, unlike the fee's leg: the amount already
        # mirrors the venue's ``usdc``, so a payment arrives negative (ADR-0037).
        self._account.accrue_funding(accrual.amount, event_id=accrual.event_id)
        self._writes_applied += 1
        return FundingChange(
            account=self._account,
            positions=exposed,
            funding_mark=(accrual.symbol, accrual.boundary_ts_ns),
        )

    @staticmethod
    def _split(amount: Decimal, *, across: tuple[Position, ...]) -> None:
        """Attribute one symbol's accrual across the partitions holding it.

        Pro-rata by signed size. The amount is ``− net × price × rate``, so
        scaling by ``size_i / net`` gives each partition its own accrual. A short
        partition against a longer one therefore *receives*.

        **The last partition takes the residue**, so the shares sum to the amount
        exactly. ``Decimal`` division is inexact, and a rounded split would drift
        from the cash line at every boundary with nothing to correct it.

        With a net of zero the accrual stays on the cash line alone. See
        ``apply_funding``.
        """
        net = sum((position.signed_size for position in across), Decimal("0"))
        if not across or net == 0:
            return
        allocated = Decimal("0")
        for position in across[:-1]:
            share = amount * position.signed_size / net
            position.accrue_funding(share)
            allocated += share
        across[-1].accrue_funding(amount - allocated)

    def project_funding(self, change: FundingChange) -> None:
        """Announce the partitions one accrual moved — ``project``'s funding half.

        Funding has no ``order.*`` record beside it, so this line is the only
        place an operator sees the movement (ADR-0045 §1/§2). Nothing is filed,
        because an accrual splits only across partitions already held. The record
        has the same shape as the fill path's.
        """
        for position in change.positions:
            named_event(
                NamedEvent.POSITION_CHANGED,
                strategy_id=position.strategy_id,
                symbol=position.symbol,
                size=str(position.signed_size),
                funding=str(position.funding),
            )

    def project_heal(self, change: HealChange) -> None:
        """File the healed partitions and announce what the heal did, once the
        caller's write has landed.

        A heal fill announces itself as any fill does (ADR-0045 §1). The cycle's
        own ``account.healed`` record says that the move was a heal.
        """
        for fill in change.fills:
            self.project(fill)

    def project(self, change: LedgerChange) -> None:
        """File ``change``'s partition and announce what the fill did.

        The in-memory half of the atomic path, and the caller's promise that the
        change is already durable: a partition filed ahead of the write would be
        readable state the store never recorded, and a ``position.*`` record
        emitted ahead of it would name a change that a crash could still undo.

        The filing carries a partition's **first** fill and only that one: on
        every later fill the key already holds this very object, advanced in
        place by ``apply_fill``, so the announcement is the whole of what this
        step still keeps behind the write.
        """
        position = change.position
        self._positions[(position.strategy_id, position.symbol)] = position
        for change_kind in change.changes:
            named_event(
                _POSITION_EVENTS[change_kind],
                strategy_id=position.strategy_id,
                symbol=position.symbol,
                # The size *that change* produced, not the fill's end state. On a
                # flip the old leg closes at zero before the residual opens.
                size="0" if change_kind is PositionChange.CLOSED else str(position.signed_size),
                # Unchanged by a fill, but the accrual path carries it, and one
                # name has one shape (#338).
                funding=str(position.funding),
            )

    def recover(self) -> None:
        """Restore the ledger from the durable record, seeding paper's genesis
        row if the store holds none (ADR-0043 §6/§10).

        The runner's **first** recovery step, ahead of ``cache.rebuild()``:
        cumulative realized PnL, the fee and funding lines and per-strategy
        attribution are reconstructible from nowhere else (ADR-0043 §1), so a
        restart that skips this has silently lost them — and on paper there is no
        venue to heal them from.

        A store with no account row was never opened, so there is nothing to
        restore and the partitions are empty by the same fact; reading them would
        be a mass-read for rows that cannot exist.

        The store's disagreement refusals land **ahead of the seed**, on the one
        ``load_account`` this step already makes: a store this engine may not
        trade is refused before it is written to, and before the mass read behind
        this step ever runs.
        """
        stored = self._store.load_account()
        self._refuse_disagreement(stored)
        if stored is None:
            self._seed_genesis()
            return
        self._account = stored
        self._opened = True
        # The reserved unattributed partition comes back with everything else
        # (ADR-0043 §9): ADR-0034's Σ-invariant holds by construction only if it
        # is restored too, so the filtering belongs at the seam, not here.
        self._positions = {
            (position.strategy_id, position.symbol): position
            for position in self._store.all_positions()
        }

    def _refuse_disagreement(self, stored: Account | None) -> None:
        """Refuse a store this engine may not trade (ADR-0043 §10).

        Takes ``stored`` rather than reading it, so the field comparison is paid
        for by the one ``load_account`` ``recover`` already makes.

        **Two disjoint conditions**, and they cannot both fire: a missing account
        row leaves no fields to compare. The absent-row arm asks ``has_orders()``
        — an existence question, never the mass read — because this whole step
        runs *ahead* of ``cache.rebuild()`` precisely so a store that must not be
        traded is refused before its history is deserialized.
        """
        declared = self._spec.genesis_collateral
        if stored is None:
            # Paper-only, on ADR-0043 §10's one predicate: order history behind an
            # unopened ledger is the legitimate, self-healing state of a *live*
            # store that predates the ledger — the barrier materialises the row
            # and positions heal from venue truth. Paper has no venue to heal
            # from, so the same state is the §8 upgrade hazard.
            if self._spec.declares_genesis and self._store.has_orders():
                raise StoreAccountMismatch(
                    "this paper store holds order history but no ledger: its "
                    "positions, fees and funding cannot be reconstructed from "
                    "the orders alone (ADR-0043 §8), and seeding a fresh ledger "
                    "would report a flat account at full cash. Point the run at "
                    "a fresh store."
                )
            return
        disagreements = []
        if stored.account_id != self._spec.account_id:
            disagreements.append(
                ("account_id", repr(stored.account_id), repr(self._spec.account_id))
            )
        # Compared **only when the adapter declares one** (ADR-0043 §10). Live
        # declares ``None``, so without this gate every live restart would fail.
        if self._spec.declares_genesis and stored.genesis_collateral != declared:
            disagreements.append(
                ("genesis_collateral", str(stored.genesis_collateral), str(declared))
            )
        if disagreements:
            raise StoreAccountMismatch(_mismatch_report(disagreements))

    def _seed_genesis(self) -> None:
        """Open the durable ledger at the genesis the venue *declared* (ADR-0043 §6).

        Paper only, through ``declares_genesis`` (ADR-0043 §10). Live reads its
        number at the startup barrier, which has not run yet. Seeding here would
        persist a genesis of zero that nobody chose.
        """
        if not self._spec.declares_genesis:
            return
        self._store.checkpoint_ledger(account=self._account, ts_ns=self._clock.timestamp_ns())
        self._opened = True

    def is_opened(self) -> bool:
        """Whether the **durable** ledger holds this account's row yet.

        ``False`` is exactly one state: a live first start, before the barrier.
        Only then is a venue account read owed (ADR-0043 §6). It asks about the
        row and not the venue kind, because a live *restart* already has its row.

        Every ledger write asks this first, so a fill cannot create the row
        (#565). A ``False`` asks the store again. A ``True`` is latched, because
        no row is ever deleted, so the write path pays no store read.

        A method rather than a property, because it can reach the store.
        """
        if not self._opened:
            self._opened = self._store.load_account() is not None
        return self._opened

    def materialise(self, state: VenueAccountState) -> None:
        """Open the durable ledger at the genesis ``state`` implies (ADR-0043 §6).

        Live's counterpart to ``_seed_genesis``. The number comes from the venue,
        so it waits for the startup barrier.

        **Refuses an already-open ledger** (ADR-0042 §3, ADR-0047 §1). On live
        nothing later could catch an overwritten genesis, because there is no
        configured value to compare it with. The barrier's caller checks
        ``is_opened`` too, but only to decide whether it owes the venue a read.

        The caller must run this before the barrier's mass-rebuild. The rebuild
        emits fills, and every fill's write carries the account row (ADR-0043
        §9). In the wrong order the ``Checkpointer`` faults the run (#565).
        """
        if self.is_opened():
            raise InvariantViolation(
                f"ledger for {self._spec.account_id} is already open: genesis is "
                "written once and never re-derived (ADR-0042 §3)"
            )
        # Two instants on purpose. The genesis instant is the venue's, carried
        # on the state beside the number it dates, because the funding gate
        # compares it to payment boundaries on that same clock (#349). The
        # local clock stamps only when the row was made durable.
        self._account = Account.ingest(self._spec, state)
        self._store.checkpoint_ledger(account=self._account, ts_ns=self._clock.timestamp_ns())
        self._opened = True
        # Announced behind the write, as ``project`` is: a record naming an
        # opening balance a crash could still undo would be worse than none.
        named_event(
            NamedEvent.ACCOUNT_MATERIALISED,
            account_id=self._account.account_id,
            genesis_collateral=str(self._account.genesis_collateral),
        )

    def position(self, symbol: str, *, strategy_id: str | None) -> PositionView | None:
        """One partition's frozen snapshot, or ``None`` if never traded.

        **Recomputed on every call**, never memoized: the mark moves under the
        reader between two reads and a cached view would report the older one
        with no way to tell (ADR-0034).
        """
        position = self._positions.get((strategy_id, symbol))
        if position is None:
            return None
        rows = self._rows()
        return self._view(position, rows=rows, account=account_view(self._account, rows))

    def open_positions(self, *, strategy_id: str | None) -> tuple[PositionView, ...]:
        """Every partition of ``strategy_id`` still holding exposure.

        One fold for the whole call, and the account view is built off the
        **same** rows. So no two figures in the returned tuple can come from
        different states of the book.
        """
        rows = self._rows()
        account = account_view(self._account, rows)
        return tuple(
            self._view(position, rows=rows, account=account)
            for (owner, _symbol), position in self._positions.items()
            if owner == strategy_id and not position.is_flat
        )

    def ledger_reading(self, *, snapshot: VenueAccountState) -> LedgerReading:
        """The ledger's whole side of one reconcile pass, folded in one call.

        ``LedgerReading`` says why a pass must not mix two of these.

        The ``snapshot`` values each partition at the bucket the venue posts in
        it, not the one on the row. The ingest runs after the comparison, so the
        row's bucket can be one pass old. Compared against it, the cycle raised a
        false ``margin_used`` and ``free_margin`` divergence (#402). No row moves
        here.
        """
        rows = self._rows(
            [
                replace(position, isolated_collateral=share)
                for position, share in self._venue_shares(snapshot, self._positions.values())
            ]
        )
        return LedgerReading(
            account=account_view(self._account, rows),
            rows=rows,
            mark_observed=self._mark_observed(),
            mark_prices=self._mark_prices(),
        )

    def account_net(self) -> dict[str, Decimal]:
        """The account-net size per symbol, over *every* partition.

        The reserved unattributed one included: the venue holds one position per
        symbol, so the position-grain half is computed at that grain or it is
        computed against a book the venue does not have (ADR-0034/0041 §4).

        The ``Checkpointer`` reads it for the guard's ``PreTradeReading``. The
        venue caps one position per symbol, so the cap is judged at this grain
        (ADR-0051). The reconcile cycle reads ``ledger_reading().net`` instead,
        which is the same fold (#304).
        """
        return account_net_size(self._positions.values())

    def partition_sizes(self, symbol: str) -> tuple[tuple[str | None, Decimal], ...]:
        """Every partition on ``symbol`` that holds size, with its signed size.

        A flatten order reads this once at place, as its split basis (ADR-0054)."""
        return tuple(
            (owner, position.signed_size)
            for (owner, held), position in self._positions.items()
            if held == symbol and not position.is_flat
        )

    def _mark_prices(self) -> dict[str, Decimal]:
        """The price half of the mark cache, for the account-grain folds.

        ``_view`` reads the same field for its one symbol. Change both together,
        or one view is valued at two prices.
        """
        return {symbol: mark.price for symbol, mark in self._marks.by_symbol().items()}

    def _rows(self, positions: Iterable[Position] | None = None) -> dict[str, SymbolValuation]:
        """Every symbol's account-grain row, folded once over the book (#304).

        The one traversal behind every read: ``account()``, ``position()``,
        ``open_positions()`` and ``ledger_reading()``. So a figure the cadence
        compares can never disagree with the ``PositionView`` a strategy reads.
        """
        return account_valuation(
            self._positions.values() if positions is None else positions,
            self._mark_prices(),
            leverage=self._leverage,
            specs=self._specs,
        )

    def _mark_observed(self) -> dict[str, int]:
        """When each cached mark was stamped — the **age** input, not a price.

        The reconcile cycle holds a clock and judges staleness against this. The
        read path has no max-age (ADR-0039). ``ts_event`` and not ``ts_init``,
        because a feed with a real venue stamp should be measured on that stamp.
        Every cached mark is here, held or not.
        """
        return {symbol: mark.ts_event for symbol, mark in self._marks.by_symbol().items()}

    def _view(
        self,
        position: Position,
        *,
        rows: Mapping[str, SymbolValuation],
        account: AccountView,
    ) -> PositionView:
        """Assemble one partition's view against the mark held for its symbol.

        The caller owes ``rows`` and ``account`` off **one** state of the book,
        with no fill in between (ADR-0041 §1). ``account`` must be built from
        these same ``rows``. The signature cannot enforce this.

        The row lookup is strict on purpose. Every position has a row, flat ones
        included. A missing row means the rows came from another book, and a
        fallback would hide that as a flat symbol.
        """
        mark = self._marks.latest_mark(position.symbol)
        return position_view(
            position,
            row=rows[position.symbol],
            account_equity=account.equity,
            account_maintenance_margin=account.total_maintenance_margin,
            mark=mark.price if mark is not None else None,
            mark_ts=mark.ts_event if mark is not None else None,
            spec=self._specs.get(position.symbol),
            liquidation=self._liquidation_source(position.symbol),
        )

    def _liquidation_source(self, symbol: str) -> LiquidationSource:
        """Whether this symbol's liquidation price is the venue's or ours.

        The switch is ``declares_genesis``, the spec's paper-or-live fact, and
        not "has a venue read landed yet". Live never computes this number
        (ADR-0040 §3). Before the first read it is ``None``, because a formula
        run then would fabricate one (#515). A new live isolated position holds
        0 collateral until that read, and the formula put a long's liquidation
        price above its entry.
        """
        if self._spec.declares_genesis:
            return LiquidationSource.computed()
        return LiquidationSource.reported(self._venue_liquidation.get(symbol))

    def account(self) -> AccountView:
        """The account-wide pool — one collateral bucket, never scoped.

        Every partition contributes, the reserved unattributed one included:
        flow the engine never placed still backs the same collateral, so leaving
        it out would report an equity the venue does not hold.
        """
        return account_view(self._account, self._rows())
