"""``HyperliquidExchange``: the live ``Exchange``, with signed placement over
async HTTP.

A thin venue boundary (ADR-0015): it translates and sends, and owns no saga. Every
venue quirk stays here, never in the engine (ADR-0030):

- MARKET becomes an aggressive IOC limit at ``latest × (1 ± slippage_bound)``,
  capped by ``mark × (1 ± slippage_bound)`` (ADR-0059). It is quantized by the
  ADR-0017 price rule.
- ``post_only`` becomes ALO. LIMIT passes through as GTC or IOC.

Only the SDK's signing utilities are used (ADR-0021). The HTTP client is ours, and
the nonce comes from the injected ``Clock`` (ADR-0005). The last trade comes from
the market data stream. The mark comes from the engine's latest-mark view, because
the bus can hold a fresh mark behind a slow venue call (#714).
"""

import functools
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any, assert_never

from tickwright.domain import (
    EMPTY_LEVERAGE_BOOK,
    AccountModeVerdict,
    AccountSpec,
    Clock,
    Deadline,
    EventBus,
    ExternalOrderRef,
    FillReport,
    InstrumentSpec,
    LatestMarkReader,
    LeverageBook,
    LimitOrder,
    MarketOrder,
    MarketTick,
    OrderRef,
    OrderRefusal,
    OrderRefusedReport,
    OrderState,
    OrderStatusReport,
    PlaceOrder,
    Side,
    TimeInForce,
    VenueAccountState,
    VenueOpenOrder,
    VenueOrderView,
    VenueReadFailure,
    duration_ns,
    quantize_price,
)
from tickwright.observability import NamedEvent, named_event

from . import transport
from .account import account_spec, normalize_account_state
from .config import HyperliquidConfig
from .cut_part import CutPartWait, cut_part_reason
from .funding import FundingIngest
from .preflight import push_leverage, reverify_account_mode, verify_account_mode
from .reading import figure, read, refuse_non_usdc
from .transport import Connect, PostJson, open_websocket
from .universe import HyperliquidUniverse

_NS_PER_MS = 1_000_000

# How far before our own ack time the fill-history read starts once the venue
# has dropped the order record. Our ack time is our clock, and the venue's fill
# time is theirs. The allowance covers the skew between the two (ADR-0011 inv 2).
# The same allowance decides whether a record read by cloid was placed before
# this saga was created, for the same reason (#354).
_ACK_SKEW_ALLOWANCE_MS = 60_000

# The waits before each new fills read when the read after placement comes back
# short (#575). 3.5 s in total. After that the open-order cycle heals the rest.
_SHORT_FILLS_RETRY_SECONDS = (0.5, 1.0, 2.0)

# The most cancels one venue action carries. A longer list is split (ADR-0055).
_CANCEL_BATCH_LIMIT = 200

_TIF_WIRE = {TimeInForce.GTC: "Gtc", TimeInForce.IOC: "Ioc"}

# How the venue words a refusal over the address limit. The venue sends it as
# an action error at HTTP 200, so its text is the only way to tell it apart.
# Evidence: docs/research/hyperliquid-rate-limit-window-probe.md.
_ADDRESS_LIMIT_PREFIX = "Too many cumulative requests"

# How the venue words a per-order reject against its oracle, lower case. The docs say
# "Order price too far from oracle". Testnet said "Price too far from oracle" (#600).
# Evidence: docs/research/hyperliquid-oracle-price-band.md.
_ORACLE_REJECT = "too far from oracle"

# How the venue words an IOC order that matched nothing, lower case. The docs say
# "Order could not immediately match against any resting orders." (iocCancelRejected).
# Testnet added " asset=78" after it, so this matches a part of the text.
# Evidence: docs/research/hyperliquid-reduce-only-cancel-market-probes.md.
_IOC_NO_MATCH = "could not immediately match"


class _MissingPrice(Exception):
    """A market order has no price to bound it, so it cannot be sent."""


@dataclass(frozen=True, slots=True)
class _BoundPrices:
    """The last trade and the mark a MARKET's bound was taken from (ADR-0059).

    One value, because the bound always needs both.
    """

    last_trade: Decimal
    mark: Decimal


@dataclass(frozen=True, slots=True)
class _Pricing:
    """The price an order is sent at, and for a MARKET the prices its bound
    came from. A LIMIT has none. A rejected or unmatched order logs them all
    (#601, #632)."""

    price: Decimal
    bound_prices: _BoundPrices | None = None


class HyperliquidExchange:
    """The live ``Exchange`` adapter for Hyperliquid perps."""

    def __init__(
        self,
        *,
        config: HyperliquidConfig,
        bus: EventBus,
        clock: Clock,
        marks: LatestMarkReader,
        universe: HyperliquidUniverse,
        startup_timeout_seconds: float,
        cut_part_wait_seconds: float,
        leverage: LeverageBook = EMPTY_LEVERAGE_BOOK,
        post: PostJson | None = None,
        connect: Connect = open_websocket,
    ) -> None:
        if config.signing_key is None:
            raise ValueError(
                "HyperliquidExchange needs a signing key: set TICKWRIGHT_HYPERLIQUID__SIGNING_KEY"
            )
        # Imported here, not at module top: key material and the SDK's signing
        # stack load only when a live exchange is actually built.
        from eth_account import Account

        self._config = config
        self._bus = bus
        self._clock = clock
        self._universe = universe
        # Resolved at call time, as in ``fetch_instrument_specs``. A default
        # argument would capture the real client, and a test could not patch it.
        self._post = post if post is not None else transport.post_json
        # ADR-0024's barrier budget, handed down. The boot guards run before the
        # barrier but must not get a second timeout of their own (ADR-0044 §6).
        self._startup_timeout_seconds = startup_timeout_seconds
        # The resolved per-symbol map, complete over the strategy-traded set. It is
        # the *same* one the margin model holds (ADR-0044 §2).
        self._leverage = leverage
        self._wallet = Account.from_key(config.signing_key.get_secret_value())
        # /info queries ask about the account, which is the key's own address
        # unless the key is an API/agent wallet acting for a master account.
        self._user_address = config.account_address or self._wallet.address
        # Read once: the account is a deployment fact and does not move at runtime.
        self._account_spec = account_spec(config, address=self._user_address)
        self._latest_price: dict[str, Decimal] = {}
        # A stale trade can sit far from the market. The mark keeps a MARKET
        # within the bound of where the venue values the coin (ADR-0059).
        self._marks = marks
        # The last nonce sent. The venue refuses a reused one, and two sends inside
        # one millisecond would collide on the clock alone.
        self._last_nonce = 0
        # The wait is the engine's open-order interval, handed down by the
        # composition root (#478).
        self._cut_part_wait = CutPartWait(
            clock=clock, wait_ns=duration_ns(cut_part_wait_seconds, name="cut_part_wait_seconds")
        )
        # The MARKET slippage bound needs the latest traded price (ADR-0027).
        bus.subscribe(MarketTick, self.on_tick)
        # Live funding (ADR-0037). Built here, so ``stop()`` has something to close
        # even if the runner never started ``run()``.
        self._funding = FundingIngest(
            config=config,
            bus=bus,
            clock=clock,
            account_id=self._account_spec.account_id,
            address=self._user_address,
            connect=connect,
        )

    async def start(self) -> None:
        """Align the venue, in order, then open the funding socket.

        1. The account-mode gate. A wrong mode breaks the margin model that every
           later check assumes (ADR-0046 §3).
        2. The leverage bound check, then the leverage push (ADR-0044 §7, §9).
        3. The ``userFundings`` connect.

        Any refusal faults the boot before the barrier, so no order can go out.

        All the venue calls share **one** deadline, opened here (ADR-0044 §6). Time
        one step spends retrying is gone from what the next steps have left.
        """
        deadline = Deadline.opening(clock=self._clock, budget_seconds=self._startup_timeout_seconds)
        await verify_account_mode(
            info=self._info,
            address=self._user_address,
            clock=self._clock,
            deadline=deadline,
        )
        # The same ``domain`` check paper runs, against the venue's own specs
        # (ADR-0044 §9). It runs before the push, so a leverage above the cap is
        # refused as a config bug before anything reaches the venue.
        self._leverage.validate_against(self._universe.specs)
        await push_leverage(
            info=self._info,
            send=self._send_action,
            address=self._user_address,
            book=self._leverage,
            asset_indices=self._universe.asset_indices,
            clock=self._clock,
            deadline=deadline,
        )
        # Here, not inside ``run()``. There a refused connect would be retried
        # forever behind a ``RUNNING`` engine, ingesting nothing (#300).
        await self._funding.start(deadline=deadline)

    async def run(self) -> None:
        """Ingest the venue's funding payments for as long as the run lives
        (ADR-0037).

        The runner supervises this in its `TaskGroup`. A payment the engine cannot
        represent (`VenueFactUnsupported`) must fault the run. In a task of the
        adapter's own, the ingest would die alone, and the engine would keep
        running and accrue nothing.
        """
        await self._funding.run()

    async def stop(self) -> None:
        """Close the funding socket, which is what ends `run()`.

        It is the only thing this adapter holds open. Everything else is
        request-scoped HTTP.
        """
        await self._funding.stop()

    async def on_tick(self, tick: MarketTick) -> None:
        self._latest_price[tick.symbol] = tick.price

    async def place(self, order: PlaceOrder) -> None:
        try:
            pricing = self._pricing(order)
        except _MissingPrice as missing:
            # Nothing was sent, so the order provably never landed (ADR-0010).
            # A raise here would fault the whole engine for one order (#509).
            await self._bus.publish(
                self._status_report(
                    cloid=order.cloid,
                    symbol=order.symbol,
                    status=OrderState.FAILED,
                    reason=str(missing),
                )
            )
            return
        action = {
            "type": "order",
            "orders": [self._order_wire(order, pricing.price)],
            "grouping": "na",
        }
        # ``read`` guards the send and the pure parse, and nothing else. What sits
        # above this line is our own construction, where a raise is a bug and must
        # keep faulting.
        adjudication = await read(
            request="place",
            query=action,
            send=self._send_action,
            normalize=_placement_adjudication,
            cloids=[order.cloid],
        )
        if isinstance(adjudication, VenueReadFailure):
            # No fact about the order is held. A dead send leaves its truth
            # unknown, and an unreadable body says nothing we can trust (inv 1).
            # ``read`` named it, and reconcile-by-cloid resolves the order
            # (ADR-0008 rule 2). A send that got no usable answer still reports
            # its kind, so flatten can pick its wait (ADR-0056). An unreadable
            # body reports nothing, and the cloid verdict decides.
            match adjudication:
                case VenueReadFailure.SEND_FAILED:
                    await self._refused(order, OrderRefusal.SEND_FAILED)
                case VenueReadFailure.RATE_LIMITED_IP:
                    await self._refused(order, OrderRefusal.RATE_LIMITED_IP)
                case VenueReadFailure.UNREADABLE_BODY:
                    pass
                case unreachable:
                    assert_never(unreachable)
            return
        await self._apply_placement(order, adjudication, pricing)

    async def _apply_placement(
        self, order: PlaceOrder, adjudication: "_Adjudication", pricing: _Pricing
    ) -> None:
        """Carry out an adjudication that has already been read (ADR-0015): the
        raw venue facts onto the bus, and on a fill the follow-up fills read.

        This must stay outside ``read``'s unreadable-body guard. ``publish`` runs
        every subscriber inline and re-raises (ADR-0023). A guard here would catch
        an engine bug and log it as a bad venue answer, and the engine would keep
        running (ADR-0048 §4.1).
        """
        match adjudication:
            case _ActionError(message=message, address_limited=address_limited):
                # The venue refused the whole action, so the order never entered the
                # book. Emit no terminal: a transient refusal must leave the order
                # resendable, and reconcile-by-cloid resolves it (ADR-0008 rule 2).
                self._action_rejected("place", message, cloid=order.cloid, oid=None)
                if address_limited:
                    await self._refused(order, OrderRefusal.RATE_LIMITED_ADDRESS)
                else:
                    await self._refused(order, OrderRefusal.REFUSED)
            case _Resting(oid=oid):
                await self._ack(order, oid=oid)
            case _Unmatched(reason=reason):
                # The saga only says CANCELLED. A market order mostly matches
                # nothing when its bound was off, so the log keeps the prices (#632).
                _log_priced(NamedEvent.EXCHANGE_ORDER_UNMATCHED, order, reason, pricing)
                await self._bus.publish(
                    self._status_report(
                        cloid=order.cloid, symbol=order.symbol, status=OrderState.CANCELLED
                    )
                )
            case _Rejected(reason=reason, price_band=price_band):
                # REJECTED, never DENIED (ADR-0010): the venue judged the order. Its
                # reason alone cannot say why a price was refused, so the prices go
                # in the log beside it (#601).
                _log_priced(NamedEvent.EXCHANGE_ORDER_REJECTED, order, reason, pricing)
                # Flatten waits out an oracle reject instead of counting it (ADR-0056).
                # The engine never reads venue text, so the kind goes in a report.
                if price_band:
                    await self._refused(order, OrderRefusal.PRICE_BAND)
                await self._bus.publish(
                    self._status_report(
                        cloid=order.cloid,
                        symbol=order.symbol,
                        status=OrderState.REJECTED,
                        reason=reason,
                    )
                )
            case _Filled(oid=oid, total_sz=total_sz):
                # The ack goes out before the fills read. The saga keeps the oid from
                # the LIVE ack, and the fill history answers to nothing else once the
                # venue drops the order record (ADR-0011 inv 2). So if the fills read
                # fails, reconcile can still heal by the oid (#328).
                await self._ack(order, oid=oid)
                # The answer carries no trade ids. A made-up one would double-count
                # against reconciliation under the {cloid}:fill:{tid} dedup, so the
                # venue's own fill records are read and published. A failed read is
                # already named as a *fills* read. Emit nothing more, and let
                # reconcile's fetch_order heal the fills (ADR-0011).
                filled = await self._publish_placement_fills(order, oid=oid, total_sz=total_sz)
                if filled is None:
                    return
                # The cut part ends CANCELLED, as on paper (ADR-0057, #629). It
                # goes out after the fills, because reconcile stops watching a
                # terminal saga and would never heal fills that came later. For
                # the same reason it waits until the read holds every fill the
                # venue reported. A read still short after its retries leaves
                # the saga open for reconcile. IOC is read off the wire, because
                # what the venue got decides how it ends the order.
                cut_reason = cut_part_reason(
                    reduce_only=order.reduce_only,
                    ioc=self._wire_tif(order) == "Ioc",
                    asked=order.quantity,
                    filled=filled,
                )
                if filled == total_sz and cut_reason is not None:
                    await self._bus.publish(
                        self._end_cut_part(
                            cloid=order.cloid, symbol=order.symbol, reason=cut_reason
                        )
                    )
            case unreachable:
                # A new adjudication fails the type check here, instead of becoming
                # a silent no-op (ADR-0048 §4.1).
                assert_never(unreachable)

    async def _publish_placement_fills(
        self, order: PlaceOrder, *, oid: int, total_sz: Decimal
    ) -> Decimal | None:
        """Publish the fills of an order the venue answered ``filled``. Return
        their total, or ``None`` if a read failed.

        The venue can list a fill only after the first read (#575), so a short read
        is retried a few times. Without that, the account reconcile sees a position
        the saga does not hold until the next open-order cycle (#574).

        This runs inside the bus cascade, so the whole bus waits during the
        retries. Keep them few and short. Each fill is published once.
        """
        published: dict[str, FillReport] = {}
        retries = iter(_SHORT_FILLS_RETRY_SECONDS)
        while True:
            # No window is needed. Right after placement these fills are the newest.
            fills = await self._fetch_fills(cloid=order.cloid, symbol=order.symbol, oid=oid)
            # Checked explicitly, not by truthiness. A ``VenueReadFailure`` is
            # truthy and would otherwise be iterated.
            if isinstance(fills, VenueReadFailure):
                return None
            for fill in fills:
                if fill.trade_id not in published:
                    published[fill.trade_id] = fill
                    await self._bus.publish(fill)
            filled = _fill_total(list(published.values()))
            delay = next(retries, None)
            if filled >= total_sz or delay is None:
                return filled
            await self._clock.sleep(delay)

    async def _ack(self, order: PlaceOrder, *, oid: int) -> None:
        """Publish the venue's ack: the order is LIVE at ``oid``.

        Both placement answers that carry an oid come here, ``resting`` and
        ``filled``. LIVE means acked with an oid, not rested (ADR-0011 inv 2).
        This is where the venue's integer oid becomes the saga's string
        ``venue_oid``. ``_order_status`` makes the reverse crossing.
        """
        await self._bus.publish(
            self._status_report(
                cloid=order.cloid,
                symbol=order.symbol,
                status=OrderState.LIVE,
                venue_oid=str(oid),
            )
        )

    async def _refused(self, order: PlaceOrder, refusal: OrderRefusal) -> None:
        """Publish that the venue did not take ``order``. No saga moves (ADR-0056)."""
        now = self._clock.timestamp_ns()
        await self._bus.publish(
            OrderRefusedReport(
                ts_event=now, ts_init=now, cloid=order.cloid, symbol=order.symbol, refusal=refusal
            )
        )

    def _action_rejected(
        self, request: str, reason: str, *, cloid: str | None, oid: str | None
    ) -> None:
        # The venue refused the whole action, in a 200-OK `err` envelope. It is not
        # a transport failure and not a per-order REJECTED, so it is only named.
        # A hand-placed order has no cloid, so its oid is what names it.
        named_event(
            NamedEvent.EXCHANGE_ACTION_REJECTED,
            request=request,
            cloid=cloid,
            oid=oid,
            reason=reason,
        )

    async def cancel(self, refs: Sequence[OrderRef | ExternalOrderRef]) -> None:
        # Each venue action takes one kind of key, so the refs are grouped by
        # the action their key needs, then batched (ADR-0055).
        groups: dict[str, list[tuple[OrderRef | ExternalOrderRef, dict[str, object]]]] = {}
        for ref in refs:
            action_type, entry = _cancel_entry(ref, asset=self._universe.asset_indices[ref.symbol])
            groups.setdefault(action_type, []).append((ref, entry))
        for action_type, group in groups.items():
            for start in range(0, len(group), _CANCEL_BATCH_LIMIT):
                await self._cancel_batch(action_type, group[start : start + _CANCEL_BATCH_LIMIT])

    async def _cancel_batch(
        self,
        action_type: str,
        batch: Sequence[tuple[OrderRef | ExternalOrderRef, dict[str, object]]],
    ) -> None:
        """One venue cancel action of ``action_type``, one entry per ref."""
        refs = [ref for ref, _ in batch]
        action = {"type": action_type, "cancels": [entry for _, entry in batch]}
        adjudications = await read(
            request="cancel",
            query=action,
            send=self._send_action,
            normalize=functools.partial(_cancel_adjudications, count=len(refs)),
            # A failure names every order in the batch. Each may still rest, and
            # reconciliation never resends a saga's cancel (ADR-0055). Only a
            # stray's cancel is sent again, on the next pass (ADR-0063).
            cloids=[ref.cloid for ref in refs if isinstance(ref, OrderRef)],
        )
        if isinstance(adjudications, VenueReadFailure):
            # Nothing is proved, so nothing is emitted. ``read`` named the failure.
            # A saga's cancel_requested marker was durable before the send, so
            # reconciliation resolves the order either way (ADR-0026).
            return
        # A refused action refuses every order in it.
        per_order: Sequence[_CancelAdjudication] = (
            [adjudications] * len(refs)
            if isinstance(adjudications, _ActionError)
            else adjudications
        )
        for ref, adjudication in zip(refs, per_order, strict=True):
            await self._apply_cancellation(ref, adjudication)

    async def _apply_cancellation(
        self, ref: OrderRef | ExternalOrderRef, adjudication: "_CancelAdjudication"
    ) -> None:
        """Carry out a cancel adjudication that has already been read. It stays
        outside the unreadable-body guard, for ``_apply_placement``'s reason.

        The one place that decides what each outcome emits, for both kinds of ref."""
        match adjudication:
            case _ActionError(message=message):
                # The cancel action was refused, not adjudicated: a benign no-op.
                # Ours keeps its durable cancel_requested marker for
                # reconciliation. A hand-placed one shows in the next read. It
                # has no cloid, so its oid is what names it.
                cloid = ref.cloid if isinstance(ref, OrderRef) else None
                self._action_rejected("cancel", message, cloid=cloid, oid=ref.venue_oid)
            case _CancelVerdict.CANCELLED if isinstance(ref, OrderRef):
                await self._bus.publish(
                    self._status_report(
                        cloid=ref.cloid, symbol=ref.symbol, status=OrderState.CANCELLED
                    )
                )
            case _CancelVerdict.CANCELLED:
                # A hand-placed order has no saga to report to. Operator cancel
                # all trusts its next read, not this status (ADR-0060).
                return
            case _CancelVerdict.ALREADY_GONE:
                # Silent on purpose. The venue says the order is filled, cancelled,
                # or never landed. Its real state arrives as its own report or
                # through reconciliation (ADR-0026).
                return
            case unreachable:
                assert_never(unreachable)

    async def fetch_order(self, ref: OrderRef) -> VenueOrderView | VenueReadFailure:
        """Venue truth for ``ref``: the order record plus its fill history,
        the ADR-0011 cross-check in one read. ``unknownOid`` is positive proof
        of no record (an empty view). A read that *failed* is a
        ``VenueReadFailure``, because an outage must never look like "no record"
        (inv 1).

        The fills read starts at this order's own placement. On a busy account an
        unbounded read could push this order's fills past the venue's page cap.
        They would then be missing with no error.

        Where the window starts depends on who still remembers the placement:

        - With a record, the venue's own placement time. Clock skew cannot matter.
        - With the record dropped, our ack time less a skew allowance.
        - With no ack time either, the whole recent history is read.

        A failed fills read fails the whole read and carries its own cause
        out. Never a partial view: with a record that would read as "no
        fills", and without one as "no record" (inv 1).
        """
        record = await self._order_status(ref)
        if isinstance(record, VenueReadFailure):
            # The cause is carried out, not collapsed. An outage stops the
            # reconciler's whole pass, while an unreadable body skips only *this*
            # order (ADR-0049).
            return record
        # Taken on every answer, before any path below can return.
        seen = self._cut_part_wait.take(ref.cloid)
        if record is _OrderStatusRead.NO_RECORD:
            # unknownOid: a *successful* read that positively has no record.
            # Either the order never landed, or the venue has since dropped the
            # record while still holding the fills. The ref's oid tells the two
            # apart, and only the second has a history to read (ADR-0011 inv 2).
            if ref.venue_oid is None:
                return VenueOrderView(status=None)
            since_ms = (
                None
                if ref.acked_ts_ns is None
                else ref.acked_ts_ns // _NS_PER_MS - _ACK_SKEW_ALLOWANCE_MS
            )
            fills = await self._fetch_fills(
                cloid=ref.cloid, symbol=ref.symbol, oid=int(ref.venue_oid), since_ms=since_ms
            )
            if isinstance(fills, VenueReadFailure):
                return fills
            return VenueOrderView(status=None, fills=tuple(fills))
        if ref.venue_oid is None and _placed_before(record, created_ts_ns=ref.created_ts_ns):
            # A read by cloid answered with an order placed before this saga
            # existed: an earlier life's, not ours. Its fills are not read, and
            # to the reconciler this is a miss, which the in-flight budget
            # already knows how to count (#354).
            return VenueOrderView(status=None)
        fills = await self._fetch_fills(
            cloid=ref.cloid, symbol=record.coin, oid=record.oid, since_ms=record.timestamp
        )
        if isinstance(fills, VenueReadFailure):
            return fills
        filled = _fill_total(fills)
        cut_reason = (
            cut_part_reason(
                reduce_only=record.reduce_only, ioc=record.ioc, asked=ref.quantity, filled=filled
            )
            if record.state is OrderState.FILLED and ref.quantity is not None
            else None
        )
        if cut_reason is not None and self._cut_part_wait.held(ref.cloid, filled, seen=seen):
            # The venue answers `filled` for an order it ended short, and a
            # FILLED report moves no saga. The cut part ends CANCELLED, as it
            # does when the fills read at placement works (ADR-0057, #629).
            status = self._end_cut_part(
                cloid=ref.cloid, symbol=record.coin, reason=cut_reason, venue_oid=str(record.oid)
            )
            return VenueOrderView(status=status, fills=tuple(fills))
        status = self._status_report(
            cloid=ref.cloid, symbol=record.coin, status=record.state, venue_oid=str(record.oid)
        )
        return VenueOrderView(status=status, fills=tuple(fills))

    def _end_cut_part(
        self, *, cloid: str, symbol: str, reason: str, venue_oid: str | None = None
    ) -> OrderStatusReport:
        """The CANCELLED that ends the cut part of an order the venue ended
        short. Placement and reconcile both end it here (ADR-0057, #629)."""
        self._cut_part_wait.forget(cloid)
        return self._status_report(
            cloid=cloid,
            symbol=symbol,
            status=OrderState.CANCELLED,
            venue_oid=venue_oid,
            reason=reason,
        )

    async def fetch_open_orders(self) -> list[VenueOpenOrder | ExternalOrderRef] | VenueReadFailure:
        # frontendOpenOrders, not openOrders: only this one carries the cloid,
        # and the engine finds an order's saga by its cloid. No ``dex`` is sent,
        # so only the first perp dex is listed (ADR-0052, the #470 block).
        listed = await read(
            request="frontendOpenOrders",
            query={"type": "frontendOpenOrders", "user": self._user_address},
            send=self._info,
            normalize=functools.partial(_open_orders, perps=self._universe.asset_indices),
        )
        if isinstance(listed, VenueReadFailure):
            return listed
        for coin, oid in listed.spot:
            named_event(NamedEvent.EXCHANGE_SPOT_ORDER_SKIPPED, coin=coin, oid=oid)
        return listed.orders

    async def fetch_positions(self) -> dict[str, Decimal] | VenueReadFailure:
        # The same read as the account state, so a position and the account
        # figures never come from two different answers. Unlike that read, the
        # failure keeps its kind, because flatten waits out a rate limit (ADR-0060).
        state = await read(
            request="clearinghouseState",
            query={"type": "clearinghouseState", "user": self._user_address},
            send=self._info,
            normalize=normalize_account_state,
        )
        if isinstance(state, VenueReadFailure):
            return state
        return {position.symbol: position.signed_size for position in state.positions}

    async def fetch_account_state(self) -> VenueAccountState | None:
        """Venue truth for the account: one ``clearinghouseState`` read, the
        whole account-and-positions snapshot in one response.

        ``None`` only when the read itself failed. It never means a flat book
        (ADR-0011 inv 1).
        """
        state = await read(
            request="clearinghouseState",
            query={"type": "clearinghouseState", "user": self._user_address},
            send=self._info,
            normalize=normalize_account_state,
        )
        # The causes are collapsed, because no caller acts on the difference
        # (ADR-0049). The ``StartupBarrier`` retries its whole sequence, and an
        # account reconcile pass heals nothing and waits for the next pass.
        return None if isinstance(state, VenueReadFailure) else state

    async def verify_account_mode(self) -> AccountModeVerdict:
        """The boot gate's question, asked again before a cash heal writes a
        venue number to disk (ADR-0046 §4).

        No ``Deadline`` is opened. In flight, the retry is the next cadence pass.
        """
        return await reverify_account_mode(info=self._info, address=self._user_address)

    async def _order_status(self, ref: OrderRef) -> "_OrderDecode | VenueReadFailure":
        """The venue's ``orderStatus`` record for ``ref``, in saga vocabulary.

        By the oid once the saga holds one. The cloid is derived from the
        signal id, and the venue keeps every order ever placed under it, one
        per life of the account, so a read by cloid can answer with an earlier
        life's order. An oid names exactly one (#354). The venue takes either
        key under the same field. The cloid still names the saga in the log.

        A saga with no oid can be read by an oid the open-order list named under
        its cloid (#652). The saga does not hold that oid, so ``fetch_order``
        still refuses a record placed before the saga.
        """
        oid = ref.venue_oid or ref.listed_oid
        key: int | str = ref.cloid if oid is None else int(oid)
        return await read(
            request="orderStatus",
            query={"type": "orderStatus", "user": self._user_address, "oid": key},
            send=self._info,
            normalize=_decode_order_status,
            cloids=[ref.cloid],
        )

    async def _fetch_fills(
        self, *, cloid: str, symbol: str, oid: int, since_ms: int | None = None
    ) -> list[FillReport] | VenueReadFailure:
        """This order's fills from the venue's fill history, by its oid. Recent
        fill rows also carry an undocumented ``cloid``. It is absent on older
        fills and on some accounts, so the oid is the only key this read uses
        (``docs/research/hyperliquid-order-status-retention.md``).

        ``since_ms`` starts the read at a known time (``userFillsByTime``), so an
        old order's fills sit at the front of the window, inside the page cap.
        Without it the newest fills are read (``userFills``). That is safe right
        after placement. Later, a busy account can push the fills past the cap.

        Both queries are logged as ``userFills``, on purpose. The ``request`` label
        names the **read**, not the endpoint (ADR-0048 §6).
        """
        query: dict[str, Any] = (
            {"type": "userFills", "user": self._user_address}
            if since_ms is None
            else {"type": "userFillsByTime", "user": self._user_address, "startTime": since_ms}
        )

        def rows(response: object) -> list[FillReport]:
            if not isinstance(response, list):
                raise TypeError(f"fills response is not a list: {type(response).__name__}")
            # One malformed row fails the whole read, even a row of *another* order.
            # A partial list would read as the whole truth (ADR-0011 inv 1).
            return [
                FillReport(
                    ts_event=int(entry["time"]) * _NS_PER_MS,
                    ts_init=self._clock.timestamp_ns(),
                    cloid=cloid,
                    symbol=symbol,
                    trade_id=str(entry["tid"]),
                    # Without ``figure`` a ``NaN`` would poison ``cum_qty`` for good.
                    # The store writes ``"NaN"`` and reads it back on recovery.
                    quantity=figure(entry["sz"]),
                    price=figure(entry["px"]),
                    # Read, never reconstructed (ADR-0036). The venue's figure already
                    # holds the volume tier, any discount, the maker/taker rate, and
                    # its own 6-decimal truncation.
                    fee=_fee_settled_in_usdc(entry),
                )
                for entry in response
                if entry["oid"] == oid
            ]

        return await read(
            request="userFills", query=query, send=self._info, normalize=rows, cloids=[cloid]
        )

    def instrument_specs(self) -> Mapping[str, InstrumentSpec]:
        """The meta-sourced per-symbol specs (ADR-0031), for the Engine to wire
        into the guard. A copy, so a caller can never mutate the universe."""
        return dict(self._universe.specs)

    def account_spec(self) -> AccountSpec:
        """The venue's static declaration about this process's account, composed
        by ``account.py``."""
        return self._account_spec

    async def _info(self, query: dict[str, Any]) -> object:
        return await self._post(f"{self._config.api_url}/info", query)

    def _status_report(
        self,
        *,
        cloid: str,
        symbol: str,
        status: OrderState,
        venue_oid: str | None = None,
        reason: str | None = None,
    ) -> OrderStatusReport:
        now = self._clock.timestamp_ns()
        return OrderStatusReport(
            ts_event=now,
            ts_init=now,
            cloid=cloid,
            symbol=symbol,
            status=status,
            venue_oid=venue_oid,
            reason=reason,
        )

    def _order_wire(self, order: PlaceOrder, price: Decimal) -> dict[str, Any]:
        # Field order matters: the venue re-encodes the JSON action with
        # msgpack to verify the signature, so the wire must serialize exactly
        # as it was hashed — a/b/p/s/r/t/c, matching the SDK's encoder.
        return {
            "a": self._universe.asset_indices[order.symbol],
            "b": order.side is Side.BUY,
            "p": _wire_decimal(price),
            "s": _wire_decimal(order.quantity),
            "r": order.reduce_only,
            "t": {"limit": {"tif": self._wire_tif(order)}},
            "c": order.cloid,
        }

    def _pricing(self, order: PlaceOrder) -> _Pricing:
        if isinstance(order, LimitOrder):
            return _Pricing(price=order.price)
        # MARKET → aggressive IOC limit (ADR-0030). The venue has no market type.
        # The quantizer rounds a buy down and a sell up, so the price never goes
        # past the slippage cap.
        latest = self._latest_price.get(order.symbol)
        if latest is None:
            raise _MissingPrice(f"no market tick cached for {order.symbol!r}")
        # A trade alone could be stale, so a missing mark is a missing price
        # (ADR-0059).
        latest_mark = self._marks.latest_mark(order.symbol)
        if latest_mark is None:
            raise _MissingPrice(f"no mark cached for {order.symbol!r}")
        mark = latest_mark.price
        bound = (
            1 + self._config.slippage_bound
            if order.side is Side.BUY
            else 1 - self._config.slippage_bound
        )
        # The tighter of the two: a buy pays no more, a sell takes no less.
        tighter = min if order.side is Side.BUY else max
        price = tighter(latest * bound, mark * bound)
        return _Pricing(
            price=quantize_price(price, order.side, self._universe.specs[order.symbol]),
            bound_prices=_BoundPrices(last_trade=latest, mark=mark),
        )

    def _wire_tif(self, order: PlaceOrder) -> str:
        if isinstance(order, MarketOrder):
            return "Ioc"
        if order.post_only:
            return "Alo"
        return _TIF_WIRE[order.time_in_force]

    async def _send_action(self, action: dict[str, Any]) -> object:
        from hyperliquid.utils.signing import sign_l1_action

        # The clock's ms, floored to stay strictly above the last nonce, so no two
        # sends ever share one.
        nonce = max(self._clock.timestamp_ns() // _NS_PER_MS, self._last_nonce + 1)
        self._last_nonce = nonce
        signature = sign_l1_action(
            self._wallet, action, None, nonce, None, not self._config.testnet
        )
        payload = {"action": action, "nonce": nonce, "signature": signature}
        return await self._post(f"{self._config.api_url}/exchange", payload)


@dataclass(frozen=True, slots=True)
class _OrderRecord:
    """The venue's decoded ``orderStatus`` order record. ``timestamp`` is the
    venue's placement time in ms, and ``state`` is already in saga vocabulary.
    ``reduce_only`` and ``ioc`` tell an order the venue ended short from one it
    filled (ADR-0057, #629)."""

    coin: str
    oid: int
    timestamp: int
    state: OrderState
    reduce_only: bool = False
    ioc: bool = False


class _OrderStatusRead(Enum):
    """An ``orderStatus`` read that succeeded and holds no order record.

    ``NO_RECORD`` is a *positive* claim: the venue holds no record under this key.
    The order never landed, or the venue has since dropped the record.

    It is its own type, so it can never be mistaken for a ``VenueReadFailure``,
    which means the read failed. ADR-0008's resend gate depends on the difference.
    """

    NO_RECORD = "no_record"  # unknownOid — the venue positively has no record


# What the ``orderStatus`` decode below answers with. Never a
# ``VenueReadFailure``, which only ``read`` returns.
_OrderDecode = _OrderRecord | _OrderStatusRead


def _placed_before(record: "_OrderRecord", *, created_ts_ns: int | None) -> bool:
    """Whether the venue placed ``record`` before the saga was created, by more
    than the skew allowance between our clock and the venue's. A saga with no
    stamp cannot tell, and keeps the record."""
    if created_ts_ns is None:
        return False
    return record.timestamp < created_ts_ns // _NS_PER_MS - _ACK_SKEW_ALLOWANCE_MS


def _fill_total(fills: Sequence[FillReport]) -> Decimal:
    """How much ``fills`` filled, summed."""
    return sum((fill.quantity for fill in fills), Decimal("0"))


def _decode_order_status(response: object) -> _OrderDecode:
    """Decode a venue ``orderStatus`` response into its order record, or the
    venue's positive ``unknownOid``. Any other shape raises into ``UNREADABLE``: a
    failed read, never venue truth.

    A status outside the saga taxonomy is refused here too, inside ``read``. That
    way the venue's own string reaches the operator's log.
    """
    match response:
        case {"status": "unknownOid"}:
            return _OrderStatusRead.NO_RECORD
        case {
            "status": "order",
            "order": {
                "order": {
                    "coin": str(coin),
                    "oid": int(oid),
                    "timestamp": int(timestamp),
                    **record,
                },
                "status": str(status),
            },
        }:
            # A record without a flag reads as a plain order. That only keeps
            # a saga the venue ended short open, which is the safe side.
            return _OrderRecord(
                coin=coin,
                oid=oid,
                timestamp=timestamp,
                state=_order_state(status),
                reduce_only=record.get("reduceOnly") is True,
                ioc=record.get("tif") == "Ioc",
            )
    raise ValueError("unrecognized orderStatus response")


def _order_state(status: str) -> OrderState:
    """The saga vocabulary for a venue order-status string, raising into
    ``UNREADABLE`` for a status we cannot map (freeze, never misclassify).

    The venue's taxonomy is a long list of specific causes, but every entry
    resolves by suffix: ``…Rejected`` refusals, ``…Canceled`` / ``…Cancel``
    removals (``canceled``, ``marginCanceled``, ``scheduledCancel``, …).
    One entry is named before the suffixes: ``iocCancelRejected`` is not a
    refusal (#632).
    """
    match status:
        case "open":
            return OrderState.LIVE
        case "filled":
            return OrderState.FILLED
        case "iocCancelRejected":
            # An IOC order that matched nothing. The venue names it a reject,
            # but nothing was refused. It ends CANCELLED, as it does when
            # placement reads the answer (_Unmatched, ADR-0007, #632).
            return OrderState.CANCELLED
        case _ if status.endswith(("anceled", "ancel")):
            return OrderState.CANCELLED
        case _ if status.endswith("ejected"):
            return OrderState.REJECTED
    raise ValueError(f"unmappable order status {status!r}")


@dataclass(frozen=True, slots=True)
class _ActionError:
    """The venue refused the whole action before adjudication (the
    ``{"status": "err", ...}`` envelope), such as for a bad nonce or signature. It
    is not a per-order ``error`` status and not a transport failure. ``message`` is
    the venue's own reason.

    ``address_limited`` is whether the venue refused it over the address limit.
    The reader decides it from the text, so no caller reads venue wording."""

    message: str
    address_limited: bool


def _action_outcome(response: object) -> list[Any] | _ActionError:
    """The ``statuses`` array out of an ok /exchange action response (dicts for
    orders, bare strings for cancels), or an ``_ActionError`` for the venue's
    documented action-level ``err`` envelope.

    Any other shape raises into ``UNREADABLE``. Nothing is then reported, and
    reconciliation by cloid resolves the order.
    """
    match response:
        case {"status": "ok", "response": {"data": {"statuses": list(statuses)}}}:
            return statuses
        case {"status": "err", "response": message}:
            text = str(message)
            return _ActionError(text, address_limited=text.startswith(_ADDRESS_LIMIT_PREFIX))
    raise ValueError(f"unrecognized Hyperliquid action response: {response!r}")


@dataclass(frozen=True, slots=True)
class _Resting:
    """The venue booked the order: it is LIVE at ``oid``.

    The oid is the venue's integer, as on ``_Filled`` and ``_OrderRecord``. It
    becomes the saga's string ``venue_oid`` in ``_ack``.
    """

    oid: int


@dataclass(frozen=True, slots=True)
class _Rejected:
    """The venue judged the order and refused it, with its own reason.

    ``price_band`` is whether it refused the price as too far from its oracle.
    Flatten waits that out instead of counting it (ADR-0056).
    """

    reason: str
    price_band: bool


@dataclass(frozen=True, slots=True)
class _Unmatched:
    """An IOC order that matched nothing, so nothing filled.

    The venue answers it with an error, but it refused nothing. So it is not a
    ``_Rejected``. It ends as an unfilled IOC order ends on every venue
    (ADR-0007, #632). ``reason`` is the venue's text, kept for the log.
    """

    reason: str


@dataclass(frozen=True, slots=True)
class _Filled:
    """The order filled on arrival. The placement response has no trade ids, so the
    fills are read from the venue's own records (ADR-0011).

    ``total_sz`` is what the venue filled. It is less than the order's size when
    the venue shrank a reduce-only order to the position (ADR-0057), or filled
    an IOC order only in part (#629).
    """

    oid: int
    total_sz: Decimal


# One placement adjudication, read. An ``error`` status splits in two, because an
# unmatched IOC order is not a refusal. A union, so a combination the venue cannot
# produce cannot be represented (ADR-0048 §4.1).
_Adjudication = _ActionError | _Resting | _Rejected | _Unmatched | _Filled


class _CancelVerdict(Enum):
    """A cancel the venue adjudicated, either way it went.

    The adapter emits nothing for ``ALREADY_GONE``. It is a named member so that
    silence is visibly intended (ADR-0048 §4.1).
    """

    CANCELLED = "cancelled"  # the venue confirmed it
    ALREADY_GONE = "already_gone"  # filled, cancelled, or never landed


# One cancel adjudication, read: the verdict, or the action-level refusal that
# precedes any verdict.
_CancelAdjudication = _ActionError | _CancelVerdict


def _placement_adjudication(response: object) -> _Adjudication:
    """Read a venue placement response: one order in, one status out of
    ``statuses`` (ADR-0015).

    It must stay pure. ``read`` guards exactly this call, and never the publishing
    that follows it (ADR-0048 §4.1).

    The venue's wording is read here too, and nowhere after. The caller gets
    a typed answer and matches on it, so a new kind fails the type checker.

    Any undocumented shape raises into ``UNREADABLE``, so it is always logged.
    """
    outcome = _action_outcome(response)
    if isinstance(outcome, _ActionError):
        return outcome
    (status,) = outcome
    if "resting" in status:
        return _Resting(oid=int(status["resting"]["oid"]))
    if "error" in status:
        reason = str(status["error"])
        if _IOC_NO_MATCH in reason.lower():
            return _Unmatched(reason=reason)
        return _Rejected(reason=reason, price_band=_ORACLE_REJECT in reason.lower())
    if "filled" in status:
        filled = status["filled"]
        return _Filled(oid=int(filled["oid"]), total_sz=figure(filled["totalSz"]))
    raise ValueError(f"unrecognized placement status: {status!r}")


def _cancel_adjudications(response: object, *, count: int) -> _ActionError | list[_CancelVerdict]:
    """Read a venue cancel response for a batch of ``count`` cancels. Pure, for
    ``_placement_adjudication``'s reason.

    The venue answers one status per cancel, in the order sent. A status count
    that differs from ``count`` raises into ``UNREADABLE``. Pairing them by
    position anyway could report one order's outcome under another's cloid.

    A status outside the two documented ones raises too. ``ALREADY_GONE`` is a
    positive claim that the order is gone, so an unknown status must never be read
    as it (ADR-0048 §4.1). The durable ``cancel_requested`` marker leaves a saga's
    order to reconciliation either way (ADR-0026).
    """
    outcome = _action_outcome(response)
    if isinstance(outcome, _ActionError):
        return outcome
    if len(outcome) != count:
        raise ValueError(f"{len(outcome)} cancel statuses for {count} cancels: {outcome!r}")
    return [_cancel_verdict(status) for status in outcome]


def _cancel_entry(ref: OrderRef | ExternalOrderRef, *, asset: int) -> tuple[str, dict[str, object]]:
    """The one place a ref's cancel key is chosen: the venue action and its entry.

    The oid names exactly one order, where a cloid may not (#354). An acked
    order and a hand-placed one go by oid. An unacked order has only its cloid.
    The venue may hold an earlier life's order under it too. Which one that
    cancels is the venue's choice, and reconciliation is the backstop.
    """
    match ref:
        case ExternalOrderRef(venue_oid=oid) | OrderRef(venue_oid=str(oid)):
            return "cancel", {"a": asset, "o": int(oid)}
        case OrderRef(cloid=cloid):
            return "cancelByCloid", {"asset": asset, "cloid": cloid}
        case unreachable:
            assert_never(unreachable)


@dataclass(frozen=True, slots=True)
class _OpenOrders:
    """A read ``frontendOpenOrders`` answer: the perp orders, and the spot
    orders left out as ``(coin, oid)`` pairs for the caller to name."""

    orders: list[VenueOpenOrder | ExternalOrderRef]
    spot: list[tuple[str, str]]


def _open_orders(response: object, *, perps: Mapping[str, int]) -> _OpenOrders:
    """Read a ``frontendOpenOrders`` answer. The venue sends ``"cloid": null``
    for an order placed by hand, so a missing key is unreadable, not hand-placed.
    A hand-placed order is listed as the ``ExternalOrderRef`` its cancel needs.

    On the first perp dex the answer also holds spot orders, named ``@107`` or
    ``PURR/USDC``. The engine trades perps only, so they are left out. Any
    other coin outside ``perps`` is unreadable. The cancel could not address it,
    and a guess could leave a real order resting.

    A TP or SL nested under a parent as ``children`` is not listed. Cancelling
    the parent cancels them (the P5 probe in
    ``docs/research/hyperliquid-reduce-only-cancel-market-probes.md``). If one
    survives, the read after the cancel shows it.
    """
    if not isinstance(response, list):
        raise TypeError(f"open orders is not a list: {response!r}")
    orders: list[VenueOpenOrder | ExternalOrderRef] = []
    spot: list[tuple[str, str]] = []
    for entry in response:
        symbol = str(entry["coin"])
        oid = str(int(entry["oid"]))
        if symbol.startswith("@") or "/" in symbol:
            spot.append((symbol, oid))
            continue
        if symbol not in perps:
            raise KeyError(f"open order {oid} on {symbol!r}, outside the perp universe")
        cloid = entry["cloid"]
        if cloid is None:
            orders.append(ExternalOrderRef(symbol=symbol, venue_oid=oid))
        else:
            orders.append(VenueOpenOrder(symbol=symbol, cloid=str(cloid), venue_oid=oid))
    return _OpenOrders(orders=orders, spot=spot)


def _cancel_verdict(status: object) -> _CancelVerdict:
    if status == "success":
        return _CancelVerdict.CANCELLED
    if isinstance(status, Mapping) and "error" in status:
        return _CancelVerdict.ALREADY_GONE
    raise ValueError(f"unrecognized cancel status: {status!r}")


def _fee_settled_in_usdc(entry: Mapping[str, Any]) -> Decimal:
    """One fill's reported fee, refusing a fee settled in any other token.

    Perp fees are USDC-settled today, so there is no ``fee_currency`` field. The
    venue's ``feeToken`` is checked instead (ADR-0036 §4). A foreign token raises
    ``VenueFactUnsupported``, which faults the run and names the token. A retry
    would only re-read the same row (ADR-0048 §2, ADR-0049 §4).
    """
    token = entry["feeToken"]
    if token != "USDC":
        refuse_non_usdc(reported=f"fill fee settled in {token!r}, not USDC", row="fill")
    return figure(entry["fee"])


def _log_priced(event: NamedEvent, order: PlaceOrder, reason: str, pricing: _Pricing) -> None:
    """Log an order the venue did not take, with the venue's text and our prices.

    The text alone cannot say why a price missed. So the price sent goes beside
    it, and for a MARKET the trade and mark its bound came from (#601).
    """
    bound_prices = pricing.bound_prices
    named_event(
        event,
        cloid=order.cloid,
        reason=reason,
        price=_wire_decimal(pricing.price),
        last_trade=None if bound_prices is None else _wire_decimal(bound_prices.last_trade),
        mark=None if bound_prices is None else _wire_decimal(bound_prices.mark),
    )


def _wire_decimal(value: Decimal) -> str:
    """Render a ``Decimal`` in the venue's wire format: plain notation, no
    exponent, no trailing zeros (the SDK's ``float_to_wire`` normalization,
    minus the float round-trip)."""
    return f"{value.normalize():f}"
