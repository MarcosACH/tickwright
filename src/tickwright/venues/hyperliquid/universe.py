"""The venue's instrument universe (ADR-0030): specs plus asset indexing.

Every order action addresses a perp by its position in the meta ``universe``
array. One value object carries those indices beside the ``InstrumentSpec``s, so
the composition root fetches once and wires each half where it belongs (ADR-0031).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

from tickwright.domain import InstrumentSpec

from . import transport
from .config import HyperliquidConfig
from .transport import PostJson

# Perp price-grid constants (ADR-0017/0030): prices carry at most 5 significant
# figures and MAX_DECIMALS − szDecimals decimal places, MAX_DECIMALS = 6 for
# perps (spot's 8 is a later, additive extension).
_PERP_MAX_DECIMALS = 6
_PERP_MAX_SIG_FIGS = 5
# The venue-wide minimum order value: $10 notional.
_MIN_NOTIONAL = Decimal("10")


@dataclass(frozen=True, slots=True, kw_only=True)
class HyperliquidUniverse:
    """The meta endpoint's perp universe: per-symbol specs and asset indices."""

    specs: Mapping[str, InstrumentSpec]
    asset_indices: Mapping[str, int]


async def fetch_instrument_specs(
    config: HyperliquidConfig, *, post: PostJson | None = None
) -> HyperliquidUniverse:
    """Source the ``InstrumentSpec`` universe from the venue meta endpoint.

    Each ``universe`` entry becomes one spec, and its array position is the asset
    index order actions address (ADR-0031). The composition root reads this once.
    Nothing above it retries, so any failure raises.
    """
    # Resolved at call time. A default argument would capture the real client, and
    # a test could not patch it.
    send = post if post is not None else transport.post_json
    response = await send(f"{config.api_url}/info", {"type": "meta"})
    match response:
        case {"universe": list(entries)}:
            pass
        case _:
            raise ValueError(f"unrecognized Hyperliquid meta response: {response!r}")
    specs: dict[str, InstrumentSpec] = {}
    asset_indices: dict[str, int] = {}
    for index, entry in enumerate(entries):
        name = str(entry["name"])
        # The venue's own leverage cap (ADR-0040 §4). An entry that publishes no cap
        # gets ``1``, the strictest one. A cap that is present and non-positive is
        # refused, because defaulting it would invent a bound.
        max_leverage = int(entry.get("maxLeverage", 1))
        if max_leverage < 1:
            raise ValueError(
                f"Hyperliquid meta publishes an unusable leverage cap for {name}: "
                f"maxLeverage={max_leverage!r} (expected >= 1)"
            )
        specs[name] = InstrumentSpec(
            symbol=name,
            sz_decimals=int(entry["szDecimals"]),
            max_decimals=_PERP_MAX_DECIMALS,
            min_notional=_MIN_NOTIONAL,
            max_sig_figs=_PERP_MAX_SIG_FIGS,
            max_leverage=max_leverage,
            margin_maint=_flat_maintenance_rate(max_leverage),
        )
        asset_indices[name] = index
    return HyperliquidUniverse(specs=specs, asset_indices=asset_indices)


def _flat_maintenance_rate(max_leverage: int) -> Decimal:
    """Hyperliquid's tier-0 maintenance fraction: half the initial margin at the
    asset's max leverage, i.e. ``1/(2·max_leverage)`` (ADR-0040 §4).

    Flat tier-0 only. It is exact **below** an asset's first margin-tier band and
    under-reports above it, where ``meta.marginTables`` takes over. Support for
    those tables is deferred, and ``InstrumentSpec`` has no field for them yet.

    Needs ``max_leverage >= 1``, which the caller has already checked.
    """
    return Decimal(1) / (2 * max_leverage)
