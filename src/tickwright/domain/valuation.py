"""Tier-2 view assembly: pure functions over an explicit input set (ADR-0041).

Every quantity here is **recomputed on read** from the current position and the
current mark, and **nothing here is ever stored** (ADR-0034's two-tier rule,
ADR-0043 §3). These are functions and not methods on ``Position``/``Account``
because the position-grain numbers come off the symbol's *account-net* size, a
sum over every partition (ADR-0035).

Assembling a whole view in one call is what makes it **internally coherent by
construction**: every field comes from one ``(position, mark)`` read, so two
fields of one view can never straddle a fill (ADR-0041 §1).
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Self

from .account import Account, AccountView
from .errors import InvariantViolation
from .instrument import InstrumentSpec
from .leverage import LeverageBook, LeverageSpec, MarginMode
from .position import Position, PositionView, account_net_size

_ZERO = Decimal("0")
_ONE = Decimal("1")


@dataclass(frozen=True, slots=True, kw_only=True)
class LiquidationSource:
    """Where a position's liquidation price comes from: our formula, or the venue's.

    Live reads this one figure through instead of solving it (ADR-0040 §3).

    **Two facts, not one nullable number.** ``reported(None)`` is the venue
    saying this position *has* no liquidation price, the common case for a long
    (ADR-0046 §6). ``computed()`` means no venue reports one, so the formula
    answers. With a bare ``Decimal | None``, live would fall back to the formula
    and fabricate a number.

    Live always reads ``reported``. Before its first account read the price is
    ``reported(None)``, because the venue has not spoken yet. So ``computed()``
    is paper's branch only, never "live has not read yet" (#515).
    """

    _price: Decimal | None
    _reported: bool

    @classmethod
    def computed(cls) -> Self:
        """Paper's branch. No venue reports this price, so the formula's answer holds."""
        return cls(_price=None, _reported=False)

    @classmethod
    def reported(cls, price: Decimal | None) -> Self:
        """The venue's own field, read through verbatim — ``None`` included."""
        return cls(_price=price, _reported=True)

    def resolve(self, computed: Decimal | None) -> Decimal | None:
        """The venue's number wherever one was read, else the formula's."""
        return self._price if self._reported else computed


def position_view(
    position: Position,
    *,
    row: "SymbolValuation",
    account_equity: Decimal | None,
    account_maintenance_margin: Decimal | None,
    mark: Decimal | None,
    mark_ts: int | None,
    spec: InstrumentSpec | None,
    liquidation: LiquidationSource,
) -> PositionView:
    """One partition's frozen snapshot, Tier-1 and Tier-2 in one read.

    Every input is required, because any default would be a wrong answer a
    caller could take silently. All of them must come from one state of the
    book.

    - ``row`` is the symbol's ``account_valuation`` row, folded over **every**
      partition. The venue holds one position per symbol, so the margin figures
      describe that whole position (ADR-0041 §4, #520). The Tier-1
      fields and ``unrealized_pnl`` are this partition's own.
    - ``account_equity`` and ``account_maintenance_margin`` are the whole
      pool's. Only the cross branches read them. Either is ``None`` when any
      symbol in the book has an unknown term.
    - ``mark`` must be the one the row was folded at, and ``mark_ts`` is when it
      was observed. The mark's value is not on the view, because it is an
      accounting input and not a strategy signal (ADR-0039).
    - ``spec`` must be the one the row was folded with. It is ``None`` for a
      symbol outside the configured universe, which the unattributed partition
      can hold.
    - ``liquidation`` says whether the price is ours or the venue's.

    Nullability is **per-term, not per-field** (ADR-0041 §6). A Tier-2 field
    reads ``None`` when one of its own terms is unknown, so a flat slice still
    reads a real ``0``. Two fields can also be ``None`` with every term known:

    - ``effective_leverage``, when the backing is zero or negative.
    - ``liquidation_price``, when the position has no such price. See
      ``_liquidation_price`` and ``LiquidationSource``.
    """
    if row.symbol != position.symbol:
        # Every margin figure below comes off the row. Another symbol's row
        # would value this position with that position's numbers, silently.
        raise InvariantViolation(
            f"row for {row.symbol} passed to the view of position "
            f"({position.strategy_id}, {position.symbol})"
        )
    backing = _backing_collateral(
        mode=row.margin_mode,
        isolated_collateral=row.isolated_collateral,
        account_unrealized_pnl=row.unrealized_pnl,
        account_equity=account_equity,
    )
    return PositionView(
        symbol=position.symbol,
        size=position.signed_size,
        entry_price=position.entry_price,
        realized_pnl=position.realized_pnl,
        fees=position.fees,
        funding=position.funding,
        unrealized_pnl=_unrealized_pnl(position, mark),
        notional=row.notional,
        leverage=row.leverage,
        margin_mode=row.margin_mode,
        margin_used=row.margin_used,
        maintenance_margin=row.maintenance_margin,
        liquidation_price=liquidation.resolve(
            _liquidation_price(
                account_net=row.net,
                mark=mark,
                backing=backing,
                maintenance=_liquidation_maintenance(
                    mode=row.margin_mode,
                    maintenance_margin=row.maintenance_margin,
                    account_maintenance_margin=account_maintenance_margin,
                ),
                spec=spec,
            )
        ),
        effective_leverage=_effective_leverage(row.notional, backing=backing),
        mark_ts=mark_ts,
    )


def _backing_collateral(
    *,
    mode: MarginMode,
    isolated_collateral: Decimal | None,
    account_unrealized_pnl: Decimal | None,
    account_equity: Decimal | None,
) -> Decimal | None:
    """What actually stands behind the position, by the mode's own rule.

    It feeds isolated ``margin_used``, ``effective_leverage`` and
    ``liquidation_price``, so the mode split lives here once.

    Isolated is the position's own locked bucket marked to market (ADR-0041
    §4.1). The uPnL term is the symbol's account-net Σ and never one strategy's
    slice, because the bucket backs the whole venue position. Cross draws on the
    shared pool, so its backing is whole-account ``equity`` (ADR-0038).

    A ``None`` bucket is one the venue has not posted yet (#516). Cross never
    reads it, because cross has no bucket.
    """
    if mode == "isolated":
        if isolated_collateral is None or account_unrealized_pnl is None:
            return None
        return isolated_collateral + account_unrealized_pnl
    return account_equity


def _liquidation_maintenance(
    *,
    mode: MarginMode,
    maintenance_margin: Decimal | None,
    account_maintenance_margin: Decimal | None,
) -> Decimal | None:
    """The maintenance owed **on the pool the backing is drawn from** (§3).

    It must be read at the same grain as ``_backing_collateral``. Isolated
    measures its own bucket against its own maintenance. Cross measures the
    account's equity against what the **whole book** owes. With only this
    position's maintenance, a cross level would sit too far from the mark and
    understate the risk.

    **Known error on a book that holds both modes**, accepted in ADR-0040 §3.
    The cross terms also count the isolated positions. This affects paper only,
    since live reads the price from the venue, so no divergence alert covers it.
    """
    if mode == "isolated":
        return maintenance_margin
    return account_maintenance_margin


def _liquidation_price(
    *,
    account_net: Decimal,
    mark: Decimal | None,
    backing: Decimal | None,
    maintenance: Decimal | None,
    spec: InstrumentSpec | None,
) -> Decimal | None:
    """``mark − side · margin_available / size / (1 − l · side)`` (ADR-0040 §3).

    The paper branch only, exact below the venue's first margin tier (§4). Live
    reads the price through from the venue.

    ``margin_available`` is ``backing − maintenance``, ``size`` is ``|account
    net|`` and the first term is the **mark**, all settled against the venue by
    #142. ``side`` puts a short's price *above* the mark.

    ``None`` on a flat account-net, as live reports for a position the venue no
    longer holds (ADR-0041 §3). ``None`` too when the result is
    **non-positive**, which is what the venue does and is common for a long
    (ADR-0046 §6). The threshold is **zero** and not the venue's minimum tick,
    because a clamp would invent a level for a position that has none.
    """
    if account_net == _ZERO:
        return None
    if mark is None or backing is None or maintenance is None or spec is None:
        return None
    side = _ONE if account_net > _ZERO else -_ONE
    margin_available = backing - maintenance
    price = mark - side * margin_available / abs(account_net) / (_ONE - spec.margin_maint * side)
    return price if price > _ZERO else None


def _effective_leverage(notional: Decimal | None, *, backing: Decimal | None) -> Decimal | None:
    """``notional`` over the position's backing collateral (ADR-0041 §4.1).

    ``None`` when a term is unknown, and also on a **non-positive** denominator,
    which a fresh mark does not cure (ADR-0041 §6). A closed isolated position
    reaches zero. Ordinary trading can go negative, because nothing here rejects
    an order or liquidates a position (ADR-0040 §7). A *negative* leverage would
    read as de-levered, the opposite of what has happened.
    """
    if notional is None or backing is None or backing <= _ZERO:
        return None
    return notional / backing


def _maintenance_margin(notional: Decimal | None, *, spec: InstrumentSpec | None) -> Decimal | None:
    """``notional × margin_maint`` at the flat tier-0 rate (ADR-0040 §4).

    Deliberately **flat**. Above the venue's first margin tier the true rate
    steps up, so a position there under-reports, by 9.3 % on #152's crossing.
    On live, ADR-0040 §6's divergence alert reports that gap for cross positions
    only. An isolated position under-reports with no alert (ADR-0046 §2.1). Paper
    has no alert at all.

    A symbol with no spec has no known rate, so the answer is ``None`` and never
    ``0``. A zero notional is still a real ``0`` at every rate (ADR-0041 §6).
    """
    if notional == _ZERO:
        return _ZERO
    if notional is None or spec is None:
        return None
    return notional * spec.margin_maint


def _margin_used(
    notional: Decimal | None, *, leverage: LeverageSpec, backing: Decimal | None
) -> Decimal | None:
    """The collateral posted behind the position, by the mode's own rule.

    Two different rules (ADR-0040 §3, as corrected by #142):

    - **Cross** draws ``notional / leverage`` from the shared account pool.
    - **Isolated** is ``_backing_collateral`` unchanged, the locked bucket marked
      to market. The configured leverage is *not* a term, because a later
      leverage change never re-margins a held position.

    Each mode is ``None`` only when its own term is unknown. Offsetting
    partitions with no mark give cross a real ``0`` and isolated ``None``.
    """
    if leverage.mode == "isolated":
        return backing
    if notional is None:
        return None
    return notional / leverage.leverage


def _notional(account_net: Decimal, mark: Decimal | None) -> Decimal | None:
    """The symbol's exposure at position grain — ``|account net| × mark``.

    A flat account-net is the per-term exemption, and it is a different fact
    from a flat *slice*: two strategies holding offsetting legs read a real
    ``0`` notional here while each still carries its own open exposure.
    """
    if account_net == _ZERO:
        return _ZERO
    if mark is None:
        return None
    return abs(account_net) * mark


def _unrealized_pnl(position: Position, mark: Decimal | None) -> Decimal | None:
    """The own-slice mark-to-market, or ``None`` when it genuinely needs a mark.

    A flat slice is zero at every mark.
    """
    if position.is_flat:
        return _ZERO
    if mark is None:
        return None
    return position.unrealized_pnl(mark)


@dataclass(frozen=True, slots=True, kw_only=True)
class SymbolValuation:
    """One symbol's account-grain figures, valued in one read (#304).

    A ``PositionView`` is one partition's slice. This row is the symbol's whole
    position, folded over every partition, the grain the venue holds it at and
    the reconcile cadence compares (ADR-0035, ADR-0041 §4).

    Every Tier-2 field follows the per-term rule (ADR-0041 §6). A held net
    without a mark reads ``None``. A flat net without one reads a real zero
    ``notional`` and ``maintenance_margin``. Its ``unrealized_pnl`` and isolated
    ``margin_used`` still read ``None`` while offsetting legs are open. The
    leverage pair is what the margin was valued against.
    """

    symbol: str
    net: Decimal
    """The account-net signed size, over every partition."""
    cost_basis: Decimal
    """Signed size times entry price, summed over every partition. Tier 1, so
    never ``None``. The cash check subtracts it to compare net cash (#582)."""
    unrealized_pnl: Decimal | None
    notional: Decimal | None
    isolated_collateral: Decimal | None
    """The symbol's isolated bucket, summed over every partition. The venue holds
    one bucket per position, so every partition's view reads this one (#520).
    ``None`` while any partition's live bucket is not posted yet (#516)."""
    margin_used: Decimal | None
    """Posted margin by the symbol's mode: cross ``notional / leverage``, isolated
    the locked bucket marked to market (ADR-0040 §3)."""
    maintenance_margin: Decimal | None
    """Owed on the exposure whichever pool backs it (ADR-0040 §4). ``None`` when
    the rate or the mark is unknown."""
    leverage: int
    margin_mode: MarginMode


def account_view(account: Account, rows: Mapping[str, SymbolValuation]) -> AccountView:
    """The account-wide pool's frozen snapshot — one collateral bucket.

    Never scoped to a strategy, because collateral is one pool per process
    (ADR-0038, ADR-0041 §2). So ``rows`` must hold **every** symbol, the
    unattributed partition included.

    The Σs range over **symbols, not partitions**. Two strategies with offsetting
    legs net to no exposure. A sum over partitions would report collateral
    against a position the venue does not have (ADR-0035).

    A row with an unknown term makes its Σ unknown (ADR-0041 §6).
    """
    equity = _total(account.cash, _summed(row.unrealized_pnl for row in rows.values()))
    total_notional = _summed(row.notional for row in rows.values())
    total_margin_used = _summed(row.margin_used for row in rows.values())
    total_maintenance_margin = _summed(row.maintenance_margin for row in rows.values())
    return AccountView(
        cash=account.cash,
        equity=equity,
        total_margin_used=total_margin_used,
        total_maintenance_margin=total_maintenance_margin,
        free_margin=_total(equity, _negated(total_margin_used)),
        effective_leverage=_effective_leverage(total_notional, backing=equity),
    )


def _summed(terms: Iterable[Decimal | None]) -> Decimal | None:
    """Per-symbol terms added up under ``_total``'s rule."""
    total: Decimal | None = _ZERO
    for term in terms:
        total = _total(total, term)
    return total


def _total(running: Decimal | None, term: Decimal | None) -> Decimal | None:
    """One unknown term makes the whole Σ unknown (ADR-0041 §6).

    Nothing in a partial sum would say which symbol was left out of it.
    """
    if running is None or term is None:
        return None
    return running + term


def _negated(term: Decimal | None) -> Decimal | None:
    """``−term``, propagating the unknown — so ``free_margin`` is one Σ rule."""
    return None if term is None else -term


def account_valuation(
    positions: Iterable[Position],
    marks: Mapping[str, Decimal],
    *,
    leverage: LeverageBook,
    specs: Mapping[str, InstrumentSpec],
) -> dict[str, SymbolValuation]:
    """Every symbol's account-grain row, folded once over the book.

    The one place the per-symbol figures are computed. ``account_view``,
    ``position_view`` and the reconcile cadence all read these rows, so they
    cannot disagree (#304, #520).

    ``account_equity`` is ``None`` into ``_backing_collateral`` on purpose. It is
    cross's backing, and cross's margin never reads it (ADR-0040 §3).

    One unposted bucket makes its symbol's bucket unknown, because the symbol's
    bucket is the sum over its partitions (#516, #522).
    """
    held = tuple(positions)
    upnl: dict[str, Decimal | None] = {}
    buckets: dict[str, Decimal | None] = {}
    # Per partition and not off the net, because each partition holds its own
    # entry. Two strategies on opposite sides net to zero size but not to zero
    # cost basis.
    cost_basis: dict[str, Decimal] = {}
    for position in held:
        symbol = position.symbol
        upnl[symbol] = _total(upnl.get(symbol, _ZERO), _unrealized_pnl(position, marks.get(symbol)))
        buckets[symbol] = _total(buckets.get(symbol, _ZERO), position.isolated_collateral)
        cost_basis[symbol] = cost_basis.get(symbol, _ZERO) + position.cost_basis
    rows: dict[str, SymbolValuation] = {}
    for symbol, size in account_net_size(held).items():
        symbol_leverage = leverage.for_symbol(symbol)
        notional = _notional(size, marks.get(symbol))
        rows[symbol] = SymbolValuation(
            symbol=symbol,
            net=size,
            cost_basis=cost_basis[symbol],
            unrealized_pnl=upnl[symbol],
            notional=notional,
            isolated_collateral=buckets[symbol],
            margin_used=_margin_used(
                notional,
                leverage=symbol_leverage,
                backing=_backing_collateral(
                    mode=symbol_leverage.mode,
                    isolated_collateral=buckets[symbol],
                    account_unrealized_pnl=upnl[symbol],
                    account_equity=None,
                ),
            ),
            maintenance_margin=_maintenance_margin(notional, spec=specs.get(symbol)),
            leverage=symbol_leverage.leverage,
            margin_mode=symbol_leverage.mode,
        )
    return rows


__all__ = ["SymbolValuation", "account_valuation", "account_view", "position_view"]
