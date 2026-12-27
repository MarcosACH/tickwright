"""Which strategy owns which symbol (ADR-0034).

A ``NET`` venue merges two strategies on one symbol into a single real position.
Their separate books would then describe an isolation the venue does not give. So
one symbol has one owner. To run two strategies on one symbol, use a separate
account and process (ADR-0038). A ``HEDGE`` adapter could relax this rule.

``AppConfig`` refuses a configured overlap at load, and ``StrategyHost.register``
refuses a registered one. Each raises its own exception type. The rule and its
wording live here, so the two cannot drift apart.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Self


@dataclass(frozen=True, slots=True, kw_only=True)
class SymbolOwnership:
    """Symbol → the strategy that declared it, plus the one refusal over it.

    Frozen. ``claim`` returns a new value, so a refused claim leaves nothing to
    undo. Not keyed by account, because one process has one account (ADR-0038).
    """

    owners: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Copied, so a caller that still holds the dict cannot change this value.
        object.__setattr__(self, "owners", dict(self.owners))

    def refusal(self, claimant: str, *, symbols: Collection[str]) -> str | None:
        """The sentence refusing ``claimant``'s declaration, or ``None`` if clear.

        It names every taken symbol with its owner. The operator needs both names
        to choose which strategy moves to its own account.
        """
        taken = sorted(
            (symbol, self.owners[symbol]) for symbol in set(symbols) if symbol in self.owners
        )
        if not taken:
            return None
        collisions = ", ".join(f"{symbol} (owned by {owner})" for symbol, owner in taken)
        return (
            f"{claimant} declares symbols another strategy already owns: "
            f"{collisions} — same-symbol isolation needs a separate account"
        )

    def claim(self, claimant: str, *, symbols: Collection[str]) -> Self:
        """``self`` with every symbol in ``symbols`` recorded to ``claimant``.

        **Call ``refusal`` first.** This records without checking, so it would
        overwrite an owner.

        ``symbols`` is a ``Collection`` and not an ``Iterable``, because the two
        calls read it twice. A one-shot iterator would be empty here, and nothing
        would be claimed.
        """
        return type(self)(owners={**self.owners, **dict.fromkeys(symbols, claimant)})
