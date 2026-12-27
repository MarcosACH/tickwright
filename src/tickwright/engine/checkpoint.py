"""``Checkpointer``: the ``Store``'s two read-models and the ordered writes
that keep all three in step.

The order ``Cache`` (ADR-0009) and the ``PortfolioProjection`` (ADR-0035) both
project one ``Store``, and a fill writes both in a single transaction (ADR-0043
§4). This type builds both from the one store it is given, so they cannot point
at two. It holds the run's ``Clock`` for the same reason. A saga's events and its
durable writes must share one timeline.

Each write verb owns an order that a caller could silently get wrong:

- **a fill**: fold, then one transaction, then project both read-models
  (``checkpoint_fill``)
- **a heal**: the same three steps, one transaction for the whole cycle
  (``checkpoint_heal``)
- **a flatten leftover**: the same three steps, one transaction for every
  partition it moves (``checkpoint_leftover``, ADR-0054)
- **funding**: check the durable mark, then one transaction that moves the mark
  and the cash line together (``checkpoint_funding``)
- **any other transition**: store first, then project (``checkpoint``)
- **recovery**: the ledger before the order cache (``recover``, ADR-0043 §6/§10)
- **the open row**: no ledger write before the account row is open
  (``_require_open_ledger``, ADR-0043 §6, #565)

Reads stay on the projections, which ``cache`` and ``portfolio`` lend out.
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
        self._specs = dict(specs or {})
        self._cache = Cache(store=store)
        # The spec goes over, not an ``Account`` opened from it. Recovery must
        # tell a declared opening balance from an ingested one (ADR-0043 §10),
        # and an ``Account`` no longer shows which it was.
        self._portfolio = PortfolioProjection(
            spec=spec, store=store, clock=clock, leverage=leverage, specs=specs, marks=marks
        )

    @property
    def clock(self) -> Clock:
        """The run's one timeline. A saga's event stamps must come from the same
        clock as the durable stamps of the writes below."""
        return self._clock

    @property
    def cache(self) -> Cache:
        """The order read-model, lent for reads (the reconciler's worklist, the
        manager's saga lookups). Its saga writes go through this type's verbs."""
        return self._cache

    @property
    def portfolio(self) -> PortfolioProjection:
        """The accounting read-model, lent for reads.

        Some writes go straight to it. ``LedgerReconciliation`` opens the account
        row at the barrier and takes the venue's liquidation prices. ``Engine``
        takes each ``MarkTick``. Each is one write to one read-model, with no
        order inside it to get wrong. A write that has such an order belongs on a
        verb here."""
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
        """Restore both read-models from the store, the ledger first.

        The ledger step can refuse the whole store, so it must run before any
        other recovery work (ADR-0043 §6/§10). It also writes paper's genesis
        row, so ``account()`` has a cash line before any strategy starts.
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

        Store first. A projection ahead of the store would show readers a state
        that a crash then loses. None of these transitions touches the ledger.

        A failed write raises, which faults the engine (ADR-0014). A saga must not
        run on with memory and store apart.
        """
        try:
            self._cache.checkpoint(order, ts_ns=self._clock.timestamp_ns())
        except InvariantViolation as exc:
            # Nothing broader, as ``checkpoint_fill`` explains. This call also
            # projects after the write, so a broader catch could report a failed
            # write for a row that is already durable.
            raise InvariantViolation(
                f"checkpoint write failed for cloid {order.cloid} in state {order.state.value}"
            ) from exc

    def checkpoint_fill(self, order: Order, event: OrderFillEvent, *, side: Side) -> None:
        """Make a fill durable across both read-models in one transaction.

        Two writes would lose either way on a crash between them (ADR-0043 §4).
        Order row first drops the fill from the ledger. Ledger first counts it
        twice. On paper neither ever heals.

        The order is fixed. The write takes the folded state, so the fold comes
        first. The projections come last, or a reader could see state the store
        never recorded.

        A refused write leaves the saga and the ledger in memory ahead of the
        store. The raise makes that safe, because it faults the run (ADR-0014) and
        nothing trades on that state.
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
            # Only the ``Store``'s own failure type is relabelled (ADR-0019).
            # Anything else is a bug below the seam, and it does not prove that
            # the ledger did not move.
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
        self._require_open_ledger()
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
        """Make one reconcile cycle's Tier-1 heal durable: fold, write, project.

        The order is ``checkpoint_fill``'s, for the same reason. There is no order
        row, because the venue's account snapshot names no trades.

        **One transaction for the whole cycle.** The size heals, the cash
        correction and the locked collateral on ``snapshot`` (ADR-0043 §3) all
        answer one venue snapshot. A crash between two writes would leave a state
        the venue never held. A refused heal leaves the store as it was, so the
        next cycle can repeat it.

        A heal that moved nothing writes nothing and returns ``None``.
        ``apply_heal`` judges that on the fold, because a retried pass brings
        fills the ledger already holds.

        Returns the fold it kept, so the caller announces only what moved. A fill
        the ledger already held carries no ``changes``.
        """
        self._require_open_ledger()
        change = self._portfolio.apply_heal(fills, cash=cash, snapshot=snapshot)
        if change is None:
            return None
        # Keyed, so a symbol both healed and re-ingested is written once. The
        # fold advances each position in place, so both parts hold one object.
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
            # Name all three parts. A cash-only heal has no symbol and a
            # collateral-only one has no fill, so the fills alone could name
            # nothing.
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
        """Make one settled funding boundary durable: check, then one transaction.

        **Only the write that applies the accrual may advance the mark** (ADR-0043
        §9). Split in two, a crash leaves the mark behind the cash it guards, and
        the payment is counted twice.

        An accrual that is already counted writes nothing. ``apply_funding``
        decides that.

        The projection comes after the write. It logs ``position.changed``, and
        that must not name a payment a crash could still undo (ADR-0045 §2).

        Synchronous on purpose. Nothing may run between the fold and the write.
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
            raise InvariantViolation(
                f"funding checkpoint write failed for {accrual.symbol} "
                f"at boundary {accrual.boundary_ts_ns}"
            ) from exc
        self._portfolio.project_funding(change)

    def _require_open_ledger(self) -> None:
        """Refuse a ledger write before the account row is open (ADR-0043 §6).

        Checked before the fold, so a refusal leaves memory untouched too. Only
        ``recover`` on paper and the startup barrier on live may create the row.
        A write that created it would open a live ledger at zero, and the barrier
        would then keep that zero as the genesis for good.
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
