"""``Checkpointer`` — the ``Store``'s two read-models and the ordered writes
that keep all three in step.

The order ``Cache`` (ADR-0009) and the ``PortfolioProjection`` (ADR-0035) are
projections of *one* ``Store``, and a fill's write spans both in a single
transaction (ADR-0043 §4). That identity — ``store is cache._store is
portfolio._store`` — is what the atomicity argument rests on, and no type
expressed it: the three arrived at the ``ExecutionManager`` as three parameters
that a caller had to remember to point at one store. This constructs both from
the one ``Store`` it is given, so an engine whose two read-models write
different stores is not constructible.

Enforcing it here rather than with a runtime check is ADR-0047's rule read the
way its closing consequence permits — *"type-level enforcement is not
foreclosed"* — and the store identity is a wiring **choice**, so it belongs where
it is declared rather than on a write verb that could only discover it too late.

The run's ``Clock`` is held for the same reason and on the same argument: the
stamps on a saga's events and on its durable writes must come from one timeline,
and two parameters could be pointed at two.

The write verbs are the other half. Each ordering this owns is a rule a caller
would otherwise have to know and could silently invert:

- **the fill write** — fold, then one transaction, then project both read-models
  (``checkpoint_fill``)
- **the funding write** — gate on the durable mark, then one transaction that
  carries the mark's advance beside the line it guards (``checkpoint_funding``)
- **the non-fill write** — store first, then project (``checkpoint``)
- **recovery** — the ledger before the order cache (``recover``, ADR-0043 §6/§10)
- **the open row** — no ledger write before the account row is open. Only the
  two openers may create it (``_require_open_ledger``, ADR-0043 §6, #565)

Reads stay on the projections themselves: ``cache`` and ``portfolio`` are lent
out for the ``Reconciler``'s worklist, the manager's saga lookups and the scoped
facade a strategy holds.

A lent projection is therefore written through in two places — the barrier's
account materialisation and the Tier-2 mark cache, both from ``runner.py`` — and
that is the rule above read in the other direction rather than a hole in it:
this type owns the movements whose **ordering** a caller could invert, and a
write with no ordering inside it has nothing here to protect. See ``portfolio``
below, where the rule is stated on the borrow itself.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal

from tickwright.domain import (
    EMPTY_LEVERAGE_BOOK,
    UNATTRIBUTED,
    AccountSpec,
    CashCorrection,
    Clock,
    FundingAccrual,
    InstrumentSpec,
    InvariantViolation,
    LeverageBook,
    Order,
    OrderFillEvent,
    PartitionFill,
    PreTradeReading,
    ReconciliationFill,
    Side,
    Store,
    VenueAccountState,
)

from .cache import Cache
from .flatten_split import flatten_split
from .marks import LatestMarks
from .portfolio import HealChange, PortfolioProjection


class Checkpointer:
    """The one writer of the order ``Cache`` and the ``PortfolioProjection``."""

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
        self._store = store
        self._clock = clock
        # Both projections, from the one store above — the identity the fill's
        # single transaction rests on, made structural by being unable to take a
        # second store at all. The account the ledger opens against is the
        # venue's own declaration, and the spec goes over rather than an
        # ``Account`` opened from it: recovery reads ``genesis_collateral is not
        # None`` to tell a *declared* opening balance from an *ingested* one
        # (ADR-0043 §10), and an ``Account`` has resolved that away.
        #
        # ``specs`` travels the same route for the same reason: it is the second
        # of the margin model's two venue-sourced inputs (ADR-0040 §4), and this
        # constructor is where the venue's declarations are already arriving.
        self._specs = dict(specs or {})
        self._cache = Cache(store=store)
        self._portfolio = PortfolioProjection(
            spec=spec, store=store, clock=clock, leverage=leverage, specs=specs, marks=marks
        )

    @property
    def clock(self) -> Clock:
        """The run's one timeline, lent to the ``ExecutionManager`` beside the
        read-models.

        Held here for the same reason as the ``Store``: a saga's event stamps
        (``ts_init``) and the durable stamps of the writes below must come from
        one clock, or a store's order history and the events announcing it read
        two timelines. Two ``Clock`` parameters could be pointed at two, exactly
        as two ``Store`` parameters could — so there is one, and it arrives with
        the projections it timestamps.
        """
        return self._clock

    @property
    def cache(self) -> Cache:
        """The order read-model, lent for reads (the reconciler's worklist, the
        manager's saga lookups). Writes go through this type's verbs."""
        return self._cache

    @property
    def portfolio(self) -> PortfolioProjection:
        """The accounting read-model, lent for reads, for the scoped
        ``Portfolio`` facade the composition root injects into a strategy, and —
        for the borrows that *write* — for the startup barrier's account
        materialisation and for taking a ``MarkTick`` into the Tier-2 latest-value
        cache (both ``runner.py``).

        Those writes stay off this type's verbs by a rule rather than by
        exception, so a third can be placed without re-deciding: **what these
        verbs own is an ordering a caller could silently invert** — a fold whose
        result must be durable before it is readable, a watermark that must land
        in the same transaction as the line it guards. A write with no such
        ordering inside it has nothing for a verb to protect. Opening a ledger is
        one write to one read-model; taking a mark is one in-memory assignment
        with no store behind it at all. The ordering they *do* have is the
        barrier's and the subscription's, which is the runner's to keep."""
        return self._portfolio

    def pre_trade_reading(self, symbol: str, side: Side, *, strategy_id: str) -> PreTradeReading:
        """The account state the guard judges a placement on ``symbol`` against.

        It lives here because this type owns both read-models it folds. A second
        place that folded them would be a second definition to drift (ADR-0051).
        """
        own = self._portfolio.position(symbol, strategy_id=strategy_id)
        return PreTradeReading(
            symbol=symbol,
            side=side,
            account_net_size=self._portfolio.account_net().get(symbol, Decimal("0")),
            strategy_net_size=own.size if own is not None else Decimal("0"),
            open_remainder=sum(
                (
                    order.quantity - order.cum_qty
                    for order in self._cache.open_orders(symbol=symbol)
                    if order.side is side
                ),
                Decimal("0"),
            ),
            mark=self._portfolio.latest_mark(symbol),
        )

    def recover(self) -> None:
        """Restore both read-models from the store — the ledger first.

        The order is load-bearing rather than tidy (ADR-0043 §6/§10): the ledger
        asks for the account row and the partitions behind it, where the rebuild
        deserializes every saga in the store — partitions are bounded by strategy
        × symbol, sagas by all the history the store holds. Behind the rebuild, a
        restart that must not trade at all would pay that mass read before
        finding out; the refusal that makes such a restart possible is the ledger
        step's own first act, and it asks ``has_orders()`` rather than the mass
        read precisely so a refused store costs one existence question.

        It is also where paper's genesis row is written, so ``account()`` has a
        cash line long before a strategy is ever let near one.
        """
        self._portfolio.recover()
        self._cache.rebuild()

    def raise_seq(self, strategy_id: str, seq: int) -> None:
        """Make a sent seq durable (ADR-0016, ADR-0055).

        Every emitter the engine builds writes here before it publishes. The
        manager writes a handled cancel all's seq here too. No read-model holds
        seqs, so there is nothing to project (issue #728).

        A failed write already raises ``InvariantViolation`` that names
        ``raise_seq``, so there is nothing to relabel here."""
        self._store.raise_seq(strategy_id, seq)

    def checkpoint(self, order: Order) -> None:
        """Make a **non-fill** transition durable, then project it.

        Store first — the projection must never be ahead of the durable record,
        or a crash between the two would recover less than readers already saw.
        None of these transitions touches the ledger, so the narrow
        ``Store.checkpoint`` is the right write for them (ADR-0043 §4).

        A checkpoint the store cannot make durable is a broken engine assumption
        (ADR-0014): fail fast rather than run a saga whose memory and durable
        states silently diverge.
        """
        try:
            self._cache.checkpoint(order, ts_ns=self._clock.timestamp_ns())
        except InvariantViolation as exc:
            # Only the seam's own failure type is relabelled (the same rule
            # ``checkpoint_fill`` states in full below) — and this wrapper spans
            # ``Cache.checkpoint``, which writes the store and *then* projects,
            # so a broader catch could report a failed write for a row already
            # durable.
            raise InvariantViolation(
                f"checkpoint write failed for cloid {order.cloid} in state {order.state.value}"
            ) from exc

    def checkpoint_fill(self, order: Order, event: OrderFillEvent, *, side: Side) -> None:
        """Make a fill durable across both read-models in one transaction.

        The fill is the only transition that mutates two read-models, and as two
        writes either ordering loses (ADR-0043 §4): order row first drops the
        fill from the ledger on a crash between them, ledger first double-counts
        it. On paper neither ever heals — the in-process venue holds no position
        state, so this store is the ledger's sole authority.

        The three steps cannot collapse into one call, which is why the ordering
        is a rule and not an implementation detail: the write takes the *folded*
        state as its input, so the fold cannot follow the write, and the
        projections must not precede it or a reader could reach state the store
        never recorded. ``side`` rides the saga because the event carries the
        trade and the order carries the direction.

        A refused write therefore leaves both aggregates ahead of the store —
        ``Order.record_fill`` has already advanced the saga the ``Cache`` holds
        by reference, and the fold has already moved the position and the cash
        line. What makes that safe is the raise rather than the ordering: an
        ``InvariantViolation`` faults the run (ADR-0014), so nothing goes on to
        trade or report against a read-model the store never recorded.
        """
        self._require_open_ledger()
        if order.split_basis is None:
            changes = [self._portfolio.apply_fill(event, side=side)]
        else:
            changes = [
                self._portfolio.apply_fill(piece, side=piece_side)
                for piece, piece_side in self._split(order.split_basis, event)
            ]
        ts_ns = self._clock.timestamp_ns()
        try:
            self._store.checkpoint_ledger(
                order=order,
                positions=tuple(change.position for change in changes),
                # Every change holds the one account aggregate (ADR-0038).
                account=changes[0].account,
                ts_ns=ts_ns,
            )
        except InvariantViolation as exc:
            # Only the seam's own failure type is relabelled. ``InvariantViolation``
            # is the whole of the ``Store``'s error contract (ADR-0019), so anything
            # else crossing it is a bug *below* the seam, not a failed write — and
            # "the ledger did not move" is exactly the diagnosis a store broken
            # that way does not license.
            raise InvariantViolation(
                f"ledger checkpoint write failed for cloid {order.cloid} "
                f"in state {order.state.value}"
            ) from exc
        self._cache.project(order, ts_ns=ts_ns)
        for change in changes:
            self._portfolio.project(change)

    def split_basis(self, symbol: str) -> tuple[tuple[str, Decimal], ...]:
        """Every partition's size on ``symbol``, for a flatten order to store at place.

        Owners go by their stored names, sorted, so a split tie breaks the same
        way after a restart (ADR-0056)."""
        return tuple(
            sorted(
                (UNATTRIBUTED if owner is None else owner, size)
                for owner, size in self._portfolio.partition_sizes(symbol)
            )
        )

    def _split(
        self, basis: tuple[tuple[str, Decimal], ...], event: OrderFillEvent
    ) -> list[tuple[PartitionFill, Side]]:
        """One flatten fill as one piece per partition it moves (ADR-0054, ADR-0056).

        ``flatten_split`` decides each move and fee. This turns them into fills
        the ledger books, one per partition."""
        spec = self._specs.get(event.symbol)
        if spec is None:
            # Without the lot size the split cannot be computed, and a guess
            # could leave a partition short of flat.
            raise InvariantViolation(
                f"no InstrumentSpec for {event.symbol!r}; a flatten fill needs its lot size"
            )
        moves = flatten_split(
            basis,
            Decimal(1).scaleb(-spec.sz_decimals),
            cum_qty=event.cum_qty,
            quantity=event.quantity,
            fee=event.fee,
        )
        if not moves:
            # A fill smaller than one lot moves no partition. The venue fills on
            # its lot grid, so this is a broken assumption, not a case to skip.
            raise InvariantViolation(
                f"flatten fill {event.event_id} of {event.quantity} moves no partition"
            )
        return [
            (
                PartitionFill(
                    event_id=f"{event.event_id}:{owner}",
                    strategy_id=None if owner == UNATTRIBUTED else owner,
                    symbol=event.symbol,
                    quantity=abs(move.size),
                    price=event.price,
                    fee=move.fee,
                ),
                Side.BUY if move.size > 0 else Side.SELL,
            )
            for owner, move in moves.items()
        ]

    def checkpoint_leftover(self, symbol: str) -> None:
        """Move every strategy's size on ``symbol`` into the unattributed partition.

        Only for a venue that reads flat, where no order can close the size
        (ADR-0054). Each strategy leaves at its own entry price, so its realized
        PnL does not change. The unattributed side is one piece at the cost the
        strategies paid together, so no cash moves (ADR-0054). With strategies of
        opposite sign, that price is a cost figure, not a traded price. It can be
        zero or negative. No order and no fee, and every partition moves in one
        transaction.
        """
        ts_ns = self._clock.timestamp_ns()
        pieces: list[tuple[PartitionFill, Side]] = []
        moved = cost = Decimal(0)
        for owner, size in self._portfolio.partition_sizes(symbol):
            view = self._portfolio.position(symbol, strategy_id=owner)
            if owner is None or not size or view is None:
                continue
            pieces.append(
                _leftover_piece(owner, symbol, -size, price=view.entry_price, ts_ns=ts_ns)
            )
            moved += size
            cost += size * view.entry_price
        if moved:
            pieces.append(_leftover_piece(None, symbol, moved, price=cost / moved, ts_ns=ts_ns))
        if not pieces:
            return
        changes = [self._portfolio.apply_fill(piece, side=side) for piece, side in pieces]
        try:
            self._store.checkpoint_ledger(
                account=changes[0].account,
                positions=tuple(change.position for change in changes),
                ts_ns=ts_ns,
            )
        except InvariantViolation as exc:
            # Only the seam's own failure type is relabelled, as its siblings do.
            raise InvariantViolation(f"leftover move write failed for {symbol}") from exc
        for change in changes:
            self._portfolio.project(change)

    def checkpoint_heal(
        self,
        fills: Sequence[ReconciliationFill],
        *,
        cash: CashCorrection | None = None,
        snapshot: VenueAccountState | None = None,
    ) -> HealChange | None:
        """Make one reconcile cycle's Tier-1 heal durable — fold, write, project.

        The same three steps in the same order as ``checkpoint_fill``, and for
        the same reason: the write takes the *folded* state as its input, so the
        fold must come before the write. The projections must come after it, or a
        reader could see state the store never recorded. What differs is the
        absent order row — a heal has no cloid behind it, because
        ``clearinghouseState`` reports positions and never the trades that made
        them — so ``order`` stays ``None`` and the ledger's three aggregates go
        alone.

        **One transaction for the whole cycle**, not one per symbol. A pass that
        healed BTC and then failed on SOL would leave the account matching the
        venue on one symbol and not the other, with nothing durable recording
        which half landed; ADR-0034's cycle is meant to be repeatable from
        whatever it finds, and it only is if a refused heal leaves the book
        exactly as it was.

        **Every part of the cycle's answer rides that one transaction**, which
        is why the cash correction arrives here rather than through a verb of
        its own: a cycle's size heals and its cash correction are one answer to
        one snapshot, and split across two writes either ordering leaves a
        durable state the venue never held — a corrected line against
        uncorrected positions, or the reverse. The fold that puts them in order
        is the projection's (``apply_heal``); what this owns is that they land
        together. The locked collateral on ``snapshot`` is the third part and
        joins on the same terms. It is not a heal but a re-ingest of a Tier-1
        field the venue authors on live (ADR-0043 §3). It arrives on the very
        snapshot the other two were read from. That is why the snapshot itself
        is handed through and not a map read off it.

        The rows written are the **union** of what the fills moved and what the
        ingest moved, deduped by partition: one symbol can be in both, and the
        object is the same one either way — advanced in place by the fold — so
        a repeated row would be the same write twice rather than a conflict.

        A heal that **moved nothing** writes nothing at all, on
        ``checkpoint_funding``'s rule below: a pass over an agreeing book has no
        state to persist, and re-stamping the account row would make it
        indistinguishable from a correction by anything but the number. That is
        ``apply_heal``'s judgement rather than this method's, and it is made on
        the fold rather than on the synthetics — a retried pass arrives here with
        a full complement of fills the aggregate deduped away, and is as empty as
        one that found nothing.

        **Returns the fold it kept**, where its siblings return nothing, because
        a heal is the one path whose caller still has something to say after the
        write: the synthetic it handed in may have been deduped away by
        ``Position.apply``, and the change is where that shows — a fill the
        aggregate refused carries no ``changes``. The caller announces off this
        rather than off what it asked for (``LedgerReconciliation._record_heals``).
        """
        self._require_open_ledger()
        change = self._portfolio.apply_heal(fills, cash=cash, snapshot=snapshot)
        if change is None:
            return None
        # Keyed rather than concatenated, so a symbol both healed and re-ingested
        # is written once. ``dict`` keeps insertion order, so the fills' rows
        # still lead and the write order is the fold's.
        rows = {
            (position.strategy_id, position.symbol): position
            for position in [fill.position for fill in change.fills] + list(change.collateral)
        }
        try:
            self._store.checkpoint_ledger(
                account=change.account,
                positions=tuple(rows.values()),
                ts_ns=self._clock.timestamp_ns(),
            )
        except InvariantViolation as exc:
            # Only the seam's own failure type is relabelled, as its siblings do:
            # anything else crossing it is a bug below the store, not a failed
            # write.
            # Named by what the pass was correcting, all three parts: a
            # cash-only heal carries no symbol and a collateral-only one carries
            # no fill, and reporting either as a failure for the empty string
            # would hide which correction was lost. The ingest's symbols come
            # off the fold rather than off the argument, so a cycle that found
            # every bucket unchanged names only what it actually meant to write,
            # and a symbol in both parts is named once — the rows were deduped
            # for the write and the label says the same thing the write did.
            sized = [fill.symbol for fill in fills]
            healed = (
                sized
                + ([] if cash is None else ["cash"])
                + sorted({position.symbol for position in change.collateral} - set(sized))
            )
            raise InvariantViolation(
                f"ledger heal checkpoint write failed for {', '.join(healed)}"
            ) from exc
        self._portfolio.project_heal(change)
        return change

    def checkpoint_funding(self, accrual: FundingAccrual) -> None:
        """Make one settled funding boundary durable — gate, then one transaction.

        The ordering a caller could invert is the same one ``checkpoint_fill``
        keeps, minus the order row and plus the watermark: the projection folds
        the accrual across its partitions and the cash line, and the write that
        makes that durable is the write that advances the mark. **The only write
        that may advance the mark is the one that applies the accrual**
        (ADR-0043 §9) — split them and the mark falls behind the sum it guards,
        which is §5.2's double-count reached from the other side.

        A **dropped** accrual writes nothing at all. The gate is the projection's
        (it holds the store read and the partitions), so a ``None`` here means
        the boundary was already applied and there is no state to persist —
        re-stamping the row would make a re-delivery indistinguishable from a
        payment by anything but the number.

        There **is** something to project behind the write, and it is narrower
        than the fill path's: no partition to file — an accrual only ever splits
        across partitions the projection already holds — but one
        ``position.changed`` per partition it moved, which is what ADR-0045 §2
        names for "a fill or accrual moves a non-flat record". Behind the write
        for the fill path's reason: a record naming a payment a crash could still
        undo would report money that never left.

        **Synchronous, like its siblings**, even though its one production caller
        is a bus subscriber and subscribers are ``async``. The adapting belongs
        to the runner that does the subscribing, not here: what makes the fold
        and the write safe is that no yield point separates them, and a
        coroutine on this verb would put the seam that guarantees it inside the
        type rather than around it.
        """
        self._require_open_ledger()
        change = self._portfolio.apply_funding(accrual)
        if change is None:
            return
        try:
            self._store.checkpoint_ledger(
                account=change.account,
                positions=change.positions,
                funding_mark=change.funding_mark,
                ts_ns=self._clock.timestamp_ns(),
            )
        except InvariantViolation as exc:
            # Only the seam's own failure type is relabelled, as above: anything
            # else crossing it is a bug below the store, not a failed write.
            raise InvariantViolation(
                f"funding checkpoint write failed for {accrual.symbol} "
                f"at boundary {accrual.boundary_ts_ns}"
            ) from exc
        self._portfolio.project_funding(change)

    def _require_open_ledger(self) -> None:
        """Refuse a ledger write before the account row is open (ADR-0043 §6).

        Checked before the fold, so a refusal leaves memory untouched too. Only
        the two openers may create the row. A write that created it would open a
        live ledger at zero, and the barrier would then keep that zero as the
        genesis for good.
        """
        if not self._portfolio.is_opened():
            raise InvariantViolation(
                "ledger write refused: the account row is not open yet. A live row "
                "opens only at the startup barrier (ADR-0043 §6)"
            )


def _leftover_piece(
    owner: str | None, symbol: str, size: Decimal, *, price: Decimal, ts_ns: int
) -> tuple[PartitionFill, Side]:
    """One partition's signed ``size`` move of a leftover, at ``price`` and with no fee."""
    return (
        PartitionFill(
            event_id=f"leftover:{symbol}:{ts_ns}:{UNATTRIBUTED if owner is None else owner}",
            strategy_id=owner,
            symbol=symbol,
            quantity=abs(size),
            price=price,
            fee=Decimal(0),
        ),
        Side.BUY if size > 0 else Side.SELL,
    )
