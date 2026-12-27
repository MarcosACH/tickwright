"""The per-symbol leverage and margin-mode input (ADR-0040 §5, ADR-0044 §2).

The operator writes a ``LeverageSpec`` per symbol. A ``LeverageBook`` is the
**resolved** map that the margin model and the ``Exchange`` both receive.

It belongs to no venue, because the margin model needs it on paper and on live.
So it must never live in a venue's config block (ADR-0042 §1).
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Final, Literal, Self

from .errors import LeverageOutOfBounds
from .instrument import InstrumentSpec

type MarginMode = Literal["cross", "isolated"]
"""How a symbol's collateral is posted: pooled across the account, or ring-fenced
per position. The venue's own two states, spelled as it spells them."""


@dataclass(frozen=True, slots=True, kw_only=True)
class LeverageSpec:
    """One symbol's margin mode and leverage. They are one value because the venue
    sets both in a single signed action (ADR-0044 §2).

    The defaults are the safest pair: ``1x`` isolated (ADR-0040 §5).
    """

    mode: MarginMode = "isolated"
    leverage: int = 1


DEFAULT_LEVERAGE: Final = LeverageSpec()
"""What a symbol nobody configured gets (ADR-0040 §5). ``LeverageBook.resolve`` and
``for_symbol`` both use this object, so they cannot disagree."""


@dataclass(frozen=True, slots=True, kw_only=True)
class LeverageBook:
    """The **resolved** map: one ``LeverageSpec`` per strategy-traded symbol.

    The operator's own map may leave symbols out. ``resolve`` fills them in. The
    composition root passes in the traded symbols, because no ``domain`` type may
    see the strategy config (ADR-0044 §2).

    An **empty** book is valid. It means a run with nothing traded.
    """

    entries: Mapping[str, LeverageSpec] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Copied, so a caller that still holds the dict cannot change the book.
        object.__setattr__(self, "entries", dict(self.entries))

    @classmethod
    def resolve(cls, configured: Mapping[str, LeverageSpec], *, traded: Iterable[str]) -> Self:
        """Complete the ``configured`` map over the ``traded`` symbols (ADR-0044 §3).

        A traded symbol with no entry gets ``DEFAULT_LEVERAGE``. So the margin
        model and the venue use the same numbers. A ``configured`` entry outside
        ``traded`` is dropped, but config validation refuses that one first.
        """
        return cls(entries={symbol: configured.get(symbol, DEFAULT_LEVERAGE) for symbol in traded})

    def for_symbol(self, symbol: str) -> LeverageSpec:
        """The margin mode and leverage this run computes ``symbol`` against.

        A symbol outside the book gets ``DEFAULT_LEVERAGE``. That can happen,
        because a reconcile heal can bring in a position nobody configured, and
        ``valuation`` margins it at this pair. ``declares`` tells the two apart.
        """
        return self.entries.get(symbol, DEFAULT_LEVERAGE)

    def declares(self, symbol: str) -> bool:
        """Whether ``symbol`` has an entry, rather than ``for_symbol``'s fallback.

        For the drift alert only, which reports the pair as one the operator set
        (ADR-0044 §10). A margin figure must never branch on this.
        """
        return symbol in self.entries

    def validate_against(self, specs: Mapping[str, InstrumentSpec]) -> None:
        """Raise ``LeverageOutOfBounds`` if any instrument cannot carry this book
        (ADR-0044 §9).

        Every symbol must have an ``InstrumentSpec``, and its leverage must satisfy
        ``1 ≤ leverage ≤ spec.max_leverage``. One error reports every offence.

        Every adapter must use this one check. Otherwise paper could accept a
        leverage that live refuses.
        """
        unbounded: list[str] = []
        out_of_bounds: list[str] = []
        for symbol in sorted(self.entries):
            spec = specs.get(symbol)
            if spec is None:
                unbounded.append(symbol)
                continue
            configured = self.entries[symbol].leverage
            if not 1 <= configured <= spec.max_leverage:
                out_of_bounds.append(f"{symbol} {configured} not in 1..{spec.max_leverage}")
        if not unbounded and not out_of_bounds:
            return
        clauses = ["leverage refused at startup (ADR-0044 §9)."]
        if unbounded:
            clauses.append(
                "The exchange publishes no InstrumentSpec for these traded symbols, so nothing "
                f"bounds them (ADR-0031): {', '.join(unbounded)}."
            )
        if out_of_bounds:
            clauses.append(
                f"Configured leverage outside its instrument's bound: {'; '.join(out_of_bounds)}."
            )
        raise LeverageOutOfBounds(" ".join(clauses))


EMPTY_LEVERAGE_BOOK: Final = LeverageBook()
"""A book for a run with nothing traded, and the default for direct construction."""
