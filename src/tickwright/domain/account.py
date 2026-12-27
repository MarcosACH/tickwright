"""The single-account aggregate and the venue's static declaration about it.

One ``Engine`` process trades exactly one account (ADR-0038).

**The cash line has exactly four accruing inputs** (ADR-0042 §4): genesis,
``+`` realized PnL, ``−`` fees, ``+`` funding. Nothing else may accrue to it, or
the equity identity cannot be checked. Live reconciliation may also *correct* the
line toward venue truth. That is ``correct_cash``, not a fifth input.
"""

from dataclasses import dataclass
from decimal import Decimal

from .enums import Netting
from .venue import VenueAccountState

_ZERO = Decimal("0")


def venue_cash(state: VenueAccountState) -> Decimal:
    """The cash line a venue snapshot implies: ``equity − Σ unrealized_pnl``.

    The venue reports no cash line, so this reads ADR-0040 §7's identity
    backwards. The venue's equity already contains open PnL. Using it as cash
    without the subtraction would count that PnL twice.

    The genesis and the live reconcile (through ``venue_net_cash``) must both use
    this one definition. Two that drift apart would read as a permanent cash
    divergence, and the heal would chase a number no venue holds.

    It is not in ``valuation.py``, because that module imports this one.
    """
    return state.equity - sum((position.unrealized_pnl for position in state.positions), _ZERO)


def venue_net_cash(state: VenueAccountState) -> Decimal:
    """The venue's cash line minus the cost basis of its open positions.

    It works out to ``equity − Σ signed notional``. The live cash check compares
    this and not ``venue_cash`` (#582). A venue may round its cost basis on a
    partial close. That moves its cash line by the rounding and leaves net cash
    alone. On Hyperliquid this equals ``totalRawUsd``, measured on testnet.
    """
    return venue_cash(state) - sum((position.cost_basis for position in state.positions), _ZERO)


@dataclass(frozen=True, slots=True, kw_only=True)
class AccountSpec:
    """The venue adapter's static declarations about the account it trades, never
    live balances (ADR-0038).

    ``account_id`` is qualified: ``paper-<label>`` on paper, and venue + network +
    venue-native identifier on live. ``genesis_collateral`` is the operator's
    opening cash on paper. It is ``None`` on live, where the number comes from the
    venue (ADR-0042 §6). Read that difference through ``declares_genesis``.
    """

    account_id: str
    netting: Netting = Netting.NET
    genesis_collateral: Decimal | None = None

    @property
    def declares_genesis(self) -> bool:
        """Whether the opening balance was **declared** rather than ingested
        (ADR-0043 §10).

        This is the one paper-or-live test for the ledger. ``True`` on paper,
        where the operator declares the opening cash. ``False`` on live, which
        reads it from the venue at the startup barrier (ADR-0042 §6). Use it
        instead of comparing ``genesis_collateral`` to ``None``.
        """
        return self.genesis_collateral is not None


@dataclass(frozen=True, slots=True, kw_only=True)
class AccountView:
    """The frozen account-wide snapshot the ``Portfolio`` seam returns.

    It has no realized PnL and no liquidation price, because both are wrong at
    this grain (ADR-0041 §2/§4). ``cash`` is Tier-1, so it is never ``None``
    (ADR-0041 §6).

    Built by ``domain.valuation``, because every total here covers positions the
    ``Account`` does not hold. **No field has a default**, for the reason
    ``PositionView`` states.
    """

    cash: Decimal
    equity: Decimal | None
    """``cash + Σ unrealized_pnl`` over **every** position (ADR-0041 §4).

    ``None`` if any position needs a mark that is absent. So one symbol with no
    mark makes equity unknown for every strategy, because a partial sum is not
    equity (ADR-0041 §6). An account holding nothing reads its cash line."""
    total_margin_used: Decimal | None
    """Σ ``margin_used`` over every position the account holds (ADR-0041 §4).

    One term per symbol, at the size the venue holds, and never one per strategy.
    Two strategies with offsetting legs post no margin (ADR-0035). Isolated
    buckets are included, which keeps them out of ``free_margin`` (ADR-0040 §7).
    ``None`` when any term is, a live bucket the venue has not posted included
    (#516). ``free_margin`` is then ``None`` too."""
    total_maintenance_margin: Decimal | None
    """Σ ``maintenance_margin`` over every position, the floor the whole account
    must stay above (ADR-0041 §4).

    It covers cross and isolated positions. The venue's own figure covers only
    cross ones, so a comparison must narrow this first (ADR-0046 §2.1)."""
    free_margin: Decimal | None
    """``equity − total_margin_used``, the pool left to open against.

    **Reported when negative, with no rejection and no liquidation** (ADR-0040
    §7). A negative value says a live venue would have rejected the order or
    liquidated the account. Never clamp it at zero."""
    effective_leverage: Decimal | None
    """``total_notional / equity``, the whole account's realized leverage
    (ADR-0041 §4).

    ``None`` when a term is missing, and also when equity is zero or negative. A
    fresh mark does not fix the second case (ADR-0041 §6)."""


class Account:
    """One collateral pool's Tier-1 cash line, plus the declaration it opened on."""

    __slots__ = ("_account_id", "_cash", "_genesis", "_genesis_ts_ns")

    def __init__(self, *, account_id: str, genesis_collateral: Decimal, genesis_ts_ns: int) -> None:
        self._account_id = account_id
        self._genesis = genesis_collateral
        self._genesis_ts_ns = genesis_ts_ns
        # Cash starts at genesis and moves away from it. The genesis is kept
        # apart and never recomputed from the line (ADR-0042 §3).
        self._cash = genesis_collateral

    @property
    def account_id(self) -> str:
        """The venue-qualified identity this ledger belongs to (ADR-0038)."""
        return self._account_id

    @property
    def genesis_collateral(self) -> Decimal:
        """The opening cash this account was created at. Written once."""
        return self._genesis

    @property
    def genesis_ts_ns(self) -> int:
        """When the account was opened, UTC epoch ns. Written once."""
        return self._genesis_ts_ns

    @property
    def cash(self) -> Decimal:
        """The Tier-1 collateral balance. After genesis it moves only through the
        ``accrue_*`` methods and ``correct_cash`` (ADR-0042 §4)."""
        return self._cash

    def accrue_realized(self, amount: Decimal, *, event_id: str) -> None:
        """``+`` realized PnL (ADR-0042 §4). Signed: a loss is negative.

        **No accrual here dedups. The caller must.** ``Position.apply`` dedups
        fills on ``event_id``, and the per-symbol watermark dedups funding
        (ADR-0037, ADR-0043 §5.2). An applied set here would also drop money: one
        fill's realized PnL and fee share one ``event_id``, so the second would
        look like a duplicate.

        ``event_id`` only says which fact moved the line. It is not a key.
        """
        self._cash += amount

    def accrue_fee(self, fee: Decimal, *, event_id: str) -> None:
        """``−`` fees (ADR-0042 §4).

        **This method does the negation, so callers must not.** ``fee`` is ``> 0``
        for a cost and ``< 0`` for a maker rebate (ADR-0036). A cost lowers cash
        and a rebate raises it. Like ``accrue_realized``, it does not dedup.
        """
        self._cash -= fee

    def accrue_funding(self, funding: Decimal, *, event_id: str) -> None:
        """``+`` funding (ADR-0042 §4).

        **Not negated, unlike a fee.** ``funding`` is ``< 0`` when paid and
        ``> 0`` when received. That is the venue's own sign, and it is the
        opposite of the sign on a fee (ADR-0037). Like ``accrue_realized``, it
        does not dedup.
        """
        self._cash += funding

    def correct_cash(self, target: Decimal, *, event_id: str) -> None:
        """Set the cash line to venue truth. This is a **correction**, not an
        accruing input (ADR-0042 §4, ADR-0034).

        **It takes a target, not a delta.** Size heals in the same cycle can
        realize PnL into this line first, and a delta would count that PnL twice.
        A target is also safe to apply again.

        Genesis does not move, so the correction stays visible (ADR-0042 §3).
        ``event_id`` only says which fact moved the line.
        """
        self._cash = target

    @classmethod
    def restore(
        cls,
        *,
        account_id: str,
        genesis_collateral: Decimal,
        genesis_ts_ns: int,
        cash: Decimal,
    ) -> "Account":
        """Rebuild a persisted account (ADR-0043 §9). Genesis and cash are
        separate, because cash has moved since the account opened."""
        account = cls(
            account_id=account_id,
            genesis_collateral=genesis_collateral,
            genesis_ts_ns=genesis_ts_ns,
        )
        account._cash = cash
        return account

    @classmethod
    def open(cls, spec: AccountSpec, *, ts_ns: int) -> "Account":
        """Seed a fresh ledger at the opening cash ``spec`` declares.

        Paper opens at exactly what the operator configured (ADR-0042 §1). Live
        declares ``None``, so it opens at zero until the startup barrier reads the
        real number from the venue (ADR-0042 §6, ADR-0043 §6).

        That zero means "not started yet". It is not a default balance. It has to
        be a number, because cash is never ``None`` (ADR-0041 §6).
        """
        genesis = spec.genesis_collateral
        return cls(
            account_id=spec.account_id,
            genesis_collateral=genesis if genesis is not None else Decimal("0"),
            genesis_ts_ns=ts_ns,
        )

    @classmethod
    def ingest(cls, spec: AccountSpec, state: VenueAccountState) -> "Account":
        """Open a fresh ledger at the genesis the *venue* reports (ADR-0042 §6).

        Live only. Genesis is ``venue_cash(state)``, never the raw equity.

        Call it once, at the startup barrier, and only when the store holds no
        account row (ADR-0043 §6). Genesis is written once, and nothing would
        notice if a later start moved it.

        The instant is the venue's own clock, from the same read as the number.
        The equity already includes every funding payment settled by then. The
        funding gate compares this instant to each payment's boundary, which is
        venue time too (#349). A local clock here could count a payment twice or
        drop it.
        """
        return cls(
            account_id=spec.account_id,
            genesis_collateral=venue_cash(state),
            genesis_ts_ns=state.as_of_ts_ns,
        )

    def __repr__(self) -> str:
        return (
            f"Account(account_id={self._account_id!r}, "
            f"genesis_collateral={self._genesis}, cash={self._cash})"
        )
