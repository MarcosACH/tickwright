"""The account half of the Hyperliquid boundary: venue account facts, normalized.

The one place that composes a Hyperliquid account id or names a
``clearinghouseState`` field. A change to what a field means is a change to this
file only (ADR-0031, ADR-0045 §3).
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Final, assert_never, cast, get_args

from tickwright.domain import (
    AccountSpec,
    LeverageSpec,
    MarginMode,
    Netting,
    VenueAccountState,
    VenuePositionState,
)

from .config import HyperliquidConfig
from .reading import figure

_REPORTED_MARGIN_MODES: Final = frozenset(get_args(MarginMode.__value__))
"""The two ``leverage.type`` literals, derived from ``domain``'s own alias so the
two cannot drift apart.

``__value__`` is needed because ``MarginMode`` is a PEP 695 ``type`` statement.
``get_args`` of the alias itself is empty, which would refuse **every** mode."""

_NS_PER_MS = 1_000_000

_USDC_QUANTUM: Final = Decimal("0.000001")
"""Account figures come back in USDC to 6 decimals, e.g. ``"297.783945"``."""


def account_spec(config: HyperliquidConfig, *, address: str) -> AccountSpec:
    """The venue's static declaration about the account this process trades.

    The id is **venue + network + venue-native identifier** (ADR-0038, ADR-0042
    §5). ``address`` is the *trading* account. It is the signing key's own address
    only when the key is not an API/agent wallet acting for a master account.

    ``genesis_collateral`` is ``None`` because live reads the opening state from
    the venue (ADR-0042 §6). The startup checks use that ``None`` to tell live
    from paper.
    """
    network = "testnet" if config.testnet else "mainnet"
    return AccountSpec(
        account_id=f"hyperliquid-{network}-{address}",
        netting=Netting.NET,
        genesis_collateral=None,
    )


def held_leverage(response: object) -> dict[str, LeverageSpec]:
    """The margin setting the venue stores per held symbol, as config's type.

    The boot-time leverage push reads this from ``clearinghouseState``. It is
    separate from ``normalize_account_state``, which would refuse the whole body
    over a figure the push does not need.

    A symbol the account is flat in is **absent** (ADR-0044 §4).

    **Every field is checked and none is coerced.** ``LeverageSpec`` is a plain
    dataclass, so it would accept a bad value silently:

    - A bad **mode** or **value** equals no configured spec. The boot would report
      a venue contract change as a leverage disagreement.
    - A bad **coin** is worse, because it fails **open**. The held symbol would
      read as flat, and flat is the branch that writes. The push would send a
      signed ``updateLeverage`` onto live risk (ADR-0044 §5).

    A refusal is a ``TypeError`` or ``ValueError``, both in ``reading.UNREADABLE``.
    The push retries the read, then faults on it.
    """
    if not isinstance(response, Mapping):
        raise TypeError(f"non-mapping clearinghouseState response {response!r}")
    held: dict[str, LeverageSpec] = {}
    for row in response["assetPositions"]:
        position = row["position"]
        setting = position["leverage"]
        coin = position["coin"]
        if not isinstance(coin, str):
            raise TypeError(f"non-string position coin {coin!r} in clearinghouseState")
        held[coin] = reported_leverage(setting)
    return held


def reported_leverage(setting: Mapping[str, Any]) -> LeverageSpec:
    """One ``leverage`` sub-object as the pair an operator configures.

    The boot-time push and the post-boot drift check both compare this pair with
    config, so both need the same strictness. A re-typed value would equal nothing
    and read as a disagreement the venue never stated. It raises into
    ``reading.UNREADABLE`` instead.
    """
    leverage = setting["value"]
    # ``bool`` is an ``int`` subclass, and a ``True`` taken for ``1`` would
    # read a re-typed field as agreement with a configured ``1x``.
    if not isinstance(leverage, int) or isinstance(leverage, bool):
        raise TypeError(f"non-integer leverage value {leverage!r} in clearinghouseState")
    return LeverageSpec(mode=reported_margin_mode(setting), leverage=leverage)


def reported_margin_mode(setting: Mapping[str, Any]) -> MarginMode:
    """One ``leverage`` sub-object's ``type``, as ``domain``'s own literal.

    The single gate on what this venue may call a margin mode. An unknown mode
    raises ``ValueError``, which is in ``reading.UNREADABLE``. Accepting one would
    do harm in two places:

    - In ``LeverageSpec`` it equals no configured spec. The boot would report a
      disagreement and send an operator to fix a leverage that was never wrong.
    - In ``_isolated_collateral`` it could be answered as cross. That claims the
      account pool backs the position.
    """
    mode = setting["type"]
    if mode not in _REPORTED_MARGIN_MODES:
        raise ValueError(f"unrecognized margin mode {mode!r} in clearinghouseState")
    return cast(MarginMode, mode)


def normalize_account_state(response: object) -> VenueAccountState:
    """A ``clearinghouseState`` body as ``domain``.

    The account figures, each from the field that measurement pinned (ADR-0046
    §2, §2.1):

    - **equity** is ``marginSummary.accountValue``: the whole account marked to
      market, isolated positions included.
    - **free margin** is ``crossMarginSummary.accountValue −
      crossMarginSummary.totalMarginUsed``. The root ``withdrawable`` is **not
      read**. It also deducts margin reserved by resting orders and a withdrawal
      haircut, so its gap is unbounded.
    - **cross maintenance margin** is the root ``crossMaintenanceMarginUsed``. It
      is **cross-only**, while ``marginSummary.totalMarginUsed`` *includes*
      isolated positions.

    There is one row per open position. A coin the account is flat in is absent.

    The root ``time`` is the venue's own clock in ms. A live first boot stamps
    genesis from it, and the funding gate compares payments with that instant
    (#349). A ``True`` would read as ``1`` ms and put genesis at the epoch. Every
    historical payment would then count as new money, so it is refused.

    A body this cannot read **raises** into ``UNREADABLE``, and ``read`` turns
    that into a ``VenueReadFailure``. The result is a whole state or none, never
    a partial account (ADR-0011 inv 1). That includes a non-finite figure. A
    ``NaN`` equity never equals the ledger, so a reconcile would heal toward a
    figure no venue holds.
    """
    match response:
        case {
            "marginSummary": {"accountValue": str(equity)},
            "crossMarginSummary": {
                "accountValue": str(cross_equity),
                "totalMarginUsed": str(cross_margin_used),
            },
            "crossMaintenanceMarginUsed": str(cross_maintenance),
            "assetPositions": list(entries),
            "time": int(as_of_ms),
        }:
            if isinstance(as_of_ms, bool):
                raise TypeError(f"non-integer time {as_of_ms!r} in clearinghouseState")
            return VenueAccountState(
                equity=figure(equity),
                free_margin=figure(cross_equity) - figure(cross_margin_used),
                cross_maintenance_margin=figure(cross_maintenance),
                as_of_ts_ns=as_of_ms * _NS_PER_MS,
                cash_quantum=_USDC_QUANTUM,
                positions=tuple(_position(entry["position"]) for entry in entries),
            )
    raise ValueError("unrecognized clearinghouseState response")


def _position(reported: Mapping[str, Any]) -> VenuePositionState:
    """One ``assetPositions[].position`` row as ``domain``.

    ``liquidationPx`` passes through verbatim, ``null`` included. The venue omits
    it when the price would be non-positive, which is the usual case for a long
    (ADR-0046 §6). Nothing here may substitute a number for it.

    ``entryPx`` is not read. The venue types it optional and displays it
    truncated, so the entry comes from required fields instead (issue #582).
    Every field read here is required, and a missing one fails the whole read.
    """
    margin_used = figure(reported["marginUsed"])
    unrealized_pnl = figure(reported["unrealizedPnl"])
    signed_size = figure(reported["szi"])
    notional = figure(reported["positionValue"])
    # The displayed entryPx is truncated, and a size heal copies this entry into
    # the ledger's cost basis. So the entry comes from the exact cost basis
    # instead (issue #582). A zero szi divides by zero, which fails the read.
    cost_basis = notional.copy_sign(signed_size) - unrealized_pnl
    liquidation_price = reported["liquidationPx"]
    leverage = reported_leverage(reported["leverage"])
    return VenuePositionState(
        symbol=str(reported["coin"]),
        signed_size=signed_size,
        entry_price=cost_basis / signed_size,
        notional=notional,
        unrealized_pnl=unrealized_pnl,
        margin_used=margin_used,
        isolated_collateral=_isolated_collateral(
            leverage.mode, margin_used=margin_used, unrealized_pnl=unrealized_pnl
        ),
        liquidation_price=None if liquidation_price is None else figure(liquidation_price),
        leverage=leverage,
    )


def _isolated_collateral(
    mode: MarginMode, *, margin_used: Decimal, unrealized_pnl: Decimal
) -> Decimal | None:
    """The position's own locked bucket, or ``None`` when it is cross-margined.

    It is ``marginUsed − unrealizedPnl``, **never** ``leverage.rawUsd``. That
    field is the cash leg net of cost basis, so it is *negative* for a long
    (ADR-0040).

    ``None`` does not mean "unknown". It claims the account pool backs the
    position. An isolated position answered as cross would inflate free margin by
    its whole bucket. So ``mode`` is a ``MarginMode``, which only
    ``reported_margin_mode`` can produce from a body.
    """
    match mode:
        case "cross":
            return None
        case "isolated":
            return margin_used - unrealized_pnl
    # A new ``MarginMode`` literal makes this call a *type* error. That works only
    # because ``mode`` is typed. Matched straight off the sub-object it would be
    # ``Any``, which ``assert_never`` accepts, and mypy would check nothing.
    assert_never(mode)
