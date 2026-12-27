"""The per-``(strategy, symbol)`` economic aggregate (ADR-0035).

``Position`` is the one place average-cost accounting is written. It is idempotent
on ``event_id`` (ADR-0025). It raises ``InvariantViolation`` on a fill it cannot
book, and never skips one silently (ADR-0014).

``strategy_id`` is ``None`` for the unattributed partition, which holds flow the
engine never placed (ADR-0038).
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

from .enums import Side
from .errors import InvariantViolation
from .events import OrderFillEvent, PlaceSignal, ReconciliationFill
from .leverage import MarginMode

_ZERO = Decimal("0")

# The unattributed partition's name on disk (ADR-0043 §2). In memory it is
# ``strategy_id: None``, but the store column is ``NOT NULL``. The store writes
# this name, and ``reserved_id_refusal`` refuses it as a strategy id. Both must
# read this one constant.
UNATTRIBUTED = "__unattributed__"

# The owner of a flatten order (ADR-0054). It never owns a partition. Its fills only feed the
# split. A reduce-only order from it skips the kill switch, so a strategy may not take the name.
OPERATOR = "__operator__"


def is_flatten(signal: PlaceSignal) -> bool:
    """Whether ``signal`` places a flatten order: reduce-only and from ``OPERATOR`` (ADR-0054).

    The guard and the ``ExecutionManager`` both read this, so they agree on which orders split.
    Reduce-only is what lets the split assume the order closes the net."""
    return signal.strategy_id == OPERATOR and signal.reduce_only


def reserved_id_refusal(strategy_id: str) -> str | None:
    """The sentence refusing a reserved ``strategy_id``, or ``None`` if the id is free.

    ``StrategyConfig`` and ``StrategyHost.register`` both refuse these ids, each with its own
    exception type. The rule and its wording live here, so the two gates cannot drift apart."""
    if strategy_id == UNATTRIBUTED:
        # A strategy with this id would merge its book with flow the engine never placed.
        return f"{UNATTRIBUTED} is the reserved unattributed partition, not a strategy id"
    if strategy_id == OPERATOR:
        # A reduce-only order from this id skips the kill switch (ADR-0054).
        return f"{OPERATOR} is reserved for operator orders, not a strategy id"
    return None


@dataclass(frozen=True, slots=True, kw_only=True)
class PartitionFill:
    """One partition's piece of a flatten order's fill (ADR-0054, ADR-0056).

    A flatten fill has no single owner, so the ``Checkpointer`` books it as one piece per
    partition. Each piece carries only what ``Position.apply`` reads."""

    event_id: str
    """The fill's ``event_id`` and the owner, so a replayed fill dedups in each partition."""
    strategy_id: str | None
    symbol: str
    quantity: Decimal
    price: Decimal
    fee: Decimal


class PositionChange(StrEnum):
    """What a fill did to a position, as ``Position.apply`` reports it.

    A flip through zero returns ``(CLOSED, OPENED)``, because the rest of the fill
    opens a fresh average-cost record (ADR-0045 §2).
    """

    OPENED = "opened"
    CHANGED = "changed"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True, kw_only=True)
class PositionView:
    """The frozen read-only snapshot the ``Portfolio`` seam returns (ADR-0041 §1).

    Tier-1 fields are never ``None``, even before the first mark (ADR-0041 §6).

    Built by ``domain.valuation``, because the position-grain fields use the
    symbol's *account-net* size, which no single partition holds (ADR-0035).

    **No field has a default**, the ones that can be ``None`` included. A default
    would let a caller build a view that says "no mark was ever seen" without
    checking. So every view must come from ``domain.valuation``.
    """

    symbol: str
    size: Decimal
    entry_price: Decimal
    realized_pnl: Decimal
    fees: Decimal
    funding: Decimal
    unrealized_pnl: Decimal | None
    """This partition's own open exposure at the latest mark (ADR-0034).

    ``None`` when the mark is absent and the position is open. A flat one reads
    ``0``, which needs no mark (ADR-0041 §6). An unknown value is never shown as
    zero."""
    notional: Decimal | None
    """The symbol's exposure: ``|account net size| × mark``, never negative.

    **Not** this strategy's slice. The venue holds one position per symbol, so two
    strategies on one symbol read the same notional (ADR-0041 §4). ``None`` on an
    absent mark, unless the account nets flat, which reads zero."""
    leverage: int
    """The **configured cap** for the symbol, which fixes the initial margin at
    ``1/leverage`` (ADR-0041 §4.1). The engine pushed it to the venue at boot
    (ADR-0044 §4). The realized ratio is ``effective_leverage``."""
    margin_mode: MarginMode
    """Which of the two margin rules produced this view's amounts (ADR-0040 §1).
    See ``margin_used``."""
    margin_used: Decimal | None
    """The collateral this position has posted, at position grain (ADR-0040 §2).

    Cross posts ``notional / leverage`` out of the shared pool. Isolated reports
    ``isolated_collateral + unrealized_pnl``. That PnL is the symbol's
    **account-net** total, not the field above, because the venue holds one bucket
    per position (ADR-0041 §4). ``None`` when the mark it needs is absent, and
    while a live isolated bucket is unposted (#516). See ``Position``."""
    maintenance_margin: Decimal | None
    """The collateral that must remain before liquidation: ``notional ×
    margin_maint`` at the flat first-tier rate (ADR-0040 §4).

    Above the venue's first margin tier this reads too low, on purpose. On live
    the divergence alert reports that gap, for cross positions only (ADR-0046
    §2.1). ``None`` when ``notional`` is, and when the symbol has no
    ``InstrumentSpec`` and so no rate (ADR-0041 §6)."""
    liquidation_price: Decimal | None
    """The mark at which the position is liquidated (ADR-0040 §3).

    **On live this is the venue's own number. Only paper computes it.** So it is
    not part of the divergence check.

    ``None`` on a flat account-net position, on a missing term, and when the price
    would be **zero or negative**. The last is common for a long (ADR-0046 §6)."""
    effective_leverage: Decimal | None
    """The **realized** leverage: ``notional`` over what backs the position
    (ADR-0041 §4.1). The venue publishes no such field, so the divergence check
    leaves it out (ADR-0040 §6).

    Isolated divides by the position's own bucket, ``isolated_collateral +
    unrealized_pnl`` at account-net grain. So adding isolated margin lowers it.
    Cross divides by whole-account ``equity``.

    ``None`` on a missing term, an unposted bucket included (#516), and also when
    the divisor is **zero or negative**. A fresh mark does not fix the last two
    (ADR-0041 §6)."""
    mark_ts: int | None
    """When the mark behind this view was observed, or ``None`` with no mark
    (ADR-0041 §6).

    The engine sets no maximum age. A strategy must compare this to its ``Clock``,
    because a stale mark still produces normal-looking numbers."""


def account_net_size(positions: Iterable["Position"]) -> dict[str, Decimal]:
    """The **account net size** per symbol: the sum over every partition (ADR-0034).

    It must equal the size the venue holds. So pass every partition, the
    unattributed one included (ADR-0043 §9). A symbol that nets to flat is kept,
    at zero.
    """
    net: dict[str, Decimal] = {}
    for position in positions:
        net[position.symbol] = net.get(position.symbol, _ZERO) + position.signed_size
    return net


@dataclass(slots=True)
class Position:
    """One ``(strategy, symbol)`` partition's Tier-1 ledger, advanced by ``apply``.

    ``signed_size`` is positive long, negative short, zero flat; ``entry_price``
    is meaningful only while non-flat and resets on a full close. ``realized_pnl``
    is **gross**. Fees and funding accrue on their own lines (ADR-0045 §3).

    ``isolated_collateral`` is ``None`` for an unposted bucket. That is a live
    isolated bucket the venue has not posted since our last open, add or partial
    close, so we do not know it (#522). It is a different ``None`` from the one
    on ``VenuePositionState``, which means the venue holds the symbol cross.
    """

    strategy_id: str | None
    symbol: str
    signed_size: Decimal = _ZERO
    entry_price: Decimal = _ZERO
    realized_pnl: Decimal = _ZERO
    fees: Decimal = _ZERO
    funding: Decimal = _ZERO
    isolated_collateral: Decimal | None = _ZERO
    _applied_event_ids: set[str] = field(default_factory=set, init=False, repr=False)

    @property
    def applied_event_ids(self) -> frozenset[str]:
        """The ``event_id``s already applied **in this process**.

        Unlike ``Order``'s set, this one is *not* durable and must not become so.
        It holds every fill for the life of the ledger, so it would grow without
        limit on disk (ADR-0043 §4).

        It stops a redelivered fill within one run (ADR-0025). Across a restart,
        the order's own durable set does that. This is safe because the order and
        the ledger are written in one transaction (ADR-0043 §4).
        """
        return frozenset(self._applied_event_ids)

    @property
    def is_flat(self) -> bool:
        """Whether the partition holds no exposure. A flat record keeps its
        realized PnL, fees and funding (P1 #119)."""
        return self.signed_size == _ZERO

    @property
    def cost_basis(self) -> Decimal:
        """Signed size times entry price, what the open exposure cost (#582)."""
        return self.signed_size * self.entry_price

    def unrealized_pnl(self, mark: Decimal) -> Decimal:
        """This partition's open exposure at ``mark``: ``signed_size × (mark −
        entry_price)``. A short gains as the mark falls.

        **Gross**, like realized PnL (ADR-0045 §3).
        """
        return self.signed_size * (mark - self.entry_price)

    def apply(
        self, event: OrderFillEvent | ReconciliationFill | PartitionFill, *, side: Side
    ) -> tuple[PositionChange, ...]:
        """Book ``event`` into this partition. Idempotent and checked.

        A fill for another partition, or one with a quantity of zero or less, is
        an ``InvariantViolation``.

        The union names every type that may book a fill. A Protocol would let any
        object with these fields into the ledger.

        ``side`` is a parameter because an ``OrderFillEvent`` carries no direction.
        The ``Order`` does. For a ``ReconciliationFill``, pass its own ``side``.

        Returns the changes this fill made, or ``()`` for a fill already applied,
        so the caller does not announce it twice (ADR-0025).
        """
        if event.symbol != self.symbol or event.strategy_id != self.strategy_id:
            raise InvariantViolation(
                f"fill {event.event_id} for ({event.strategy_id}, {event.symbol}) applied to "
                f"position ({self.strategy_id}, {self.symbol})"
            )
        if event.quantity <= _ZERO:
            # Ahead of the dedup, so the refused id is not used up. A producer that
            # corrects the quantity and sends the trade again is still booked.
            raise InvariantViolation(
                f"fill {event.event_id} has non-positive quantity {event.quantity}"
            )
        if event.event_id in self._applied_event_ids:
            return ()  # Already reflected — duplicate delivery is a no-op.

        self._applied_event_ids.add(event.event_id)
        # Behind the dedup, so a fee is charged once. Outside ``_book``, because a
        # fee never reaches ``entry_price`` or ``realized_pnl`` (ADR-0036).
        self.fees += event.fee
        return self._book(
            signed=event.quantity if side is Side.BUY else -event.quantity, price=event.price
        )

    def accrue_funding(self, amount: Decimal) -> None:
        """Add one boundary's signed funding to this partition's own line.

        It never reaches ``entry_price`` or ``realized_pnl`` (ADR-0045 §3), and a
        close keeps it, because the venue does not refund it.

        **It dedups nothing, unlike ``apply``. The caller must.** The key is the
        ledger's durable per-symbol watermark (ADR-0043 §5.2). One accrual may be
        split across several partitions, so no single one can hold that key.
        """
        self.funding += amount

    def _book(self, *, signed: Decimal, price: Decimal) -> tuple[PositionChange, ...]:
        """Average-cost accounting, in four cases (P1 [#119]).

        - Open from flat: the entry is the fill price.
        - Add on the same side: the entry becomes the size-weighted mean.
        - Reduce or close: realize the closed part at the *old* entry.
        - Flip through zero: realize the **whole** old leg, then open the rest at
          the fill price.
        """
        if self.is_flat:
            self.signed_size = signed
            self.entry_price = price
            return (PositionChange.OPENED,)

        if (self.signed_size > _ZERO) == (signed > _ZERO):
            size = abs(self.signed_size)
            added = abs(signed)
            self.entry_price = (self.entry_price * size + price * added) / (size + added)
            self.signed_size += signed
            return (PositionChange.CHANGED,)

        # Opposite side: realize against the exposure this fill closes, signed
        # with that exposure — a short closed below its entry books a profit.
        closed = min(abs(self.signed_size), abs(signed))
        direction = Decimal(1) if self.signed_size > _ZERO else Decimal(-1)
        self.realized_pnl += (price - self.entry_price) * closed * direction
        remaining = self.signed_size + signed
        self.signed_size = remaining

        if remaining == _ZERO:
            self.entry_price = _ZERO
            return (PositionChange.CLOSED,)
        if (remaining > _ZERO) == (direction > _ZERO):
            return (PositionChange.CHANGED,)  # Partial reduce: the entry holds.
        # Flipped through zero: the residual is a fresh record at the fill price.
        self.entry_price = price
        return (PositionChange.CLOSED, PositionChange.OPENED)
