"""``PaperExchange`` — the deterministic in-process ``Exchange`` and default v1
target (ADR-0012).

It fills orders against the latest tick per symbol and publishes raw
``FillReport`` and ``OrderStatusReport`` facts. The injected ``FillModel`` decides
price and quantity. The ``ExecutionManager`` owns the saga (ADR-0015).

Order rules:

- A MARKET fills on receipt.
- A LIMIT that crosses on arrival fills then, or is rejected if ``post_only``.
- An IOC never rests. Whatever did not fill on arrival is cancelled.
- A GTC rests until a later tick crosses it.

It also computes each fill's signed fee (ADR-0036) and generates funding
(ADR-0037, ``funding.py``).

The venue holds no position state. The ``Store`` is the only authority for the
paper ledger (ADR-0043 §4), and sizes are read from it through ``account_net``.
A published fill is not in the store until the bus delivers it. So the venue
counts its own unapplied fills on top of the store net (ADR-0057).
"""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal

from tickwright.domain import (
    EMPTY_LEVERAGE_BOOK,
    AccountModeVerdict,
    AccountSpec,
    Clock,
    EventBus,
    ExternalOrderRef,
    FillReport,
    InstrumentSpec,
    InvariantViolation,
    LeverageBook,
    LimitOrder,
    MarketOrder,
    MarketTick,
    Order,
    OrderRef,
    OrderState,
    OrderStatusReport,
    PlaceOrder,
    Side,
    TimeInForce,
    VenueAccountState,
    VenueOpenOrder,
    VenueOrderView,
    VenueReadFailure,
    fill_fee,
    min_notional_refuses,
    place_order_of,
)

from .book import RestingBook
from .config import DEFAULT_ACCOUNT_LABEL
from .fill_model import Fill, FillModel
from .funding import HOUR_NS, FundingBasis, run_funding
from .unapplied import UnappliedFills


def _trade_id(cloid: str, number: int) -> str:
    """Paper names each fill of an order by its number, counting from 1."""
    return f"{cloid}-{number}"


def _fill_number(report: FillReport) -> int | None:
    """The number ``_trade_id`` put in this fill's trade id, or ``None`` if
    paper did not name this fill."""
    prefix, _, number = report.trade_id.rpartition("-")
    if prefix != report.cloid or not number.isdecimal():
        return None
    return int(number)


class PaperExchange:
    """An ``Exchange`` that fills against replayed/live ticks, deterministically."""

    def __init__(
        self,
        *,
        bus: EventBus,
        clock: Clock,
        fill_model: FillModel,
        genesis_collateral: Decimal,
        account_label: str = DEFAULT_ACCOUNT_LABEL,
        account_net: Callable[[], Mapping[str, Decimal]],
        applied_fills: Callable[[str], Collection[str]],
        resting_orders: Callable[[], Iterable[Order]],
        instrument_specs: Mapping[str, InstrumentSpec] | None = None,
        leverage: LeverageBook = EMPTY_LEVERAGE_BOOK,
        funding_interval_ns: int = HOUR_NS,
    ) -> None:
        self._bus = bus
        self._clock = clock
        self._fill_model = fill_model
        # The account net size per symbol, read from the ledger (ADR-0043 §4).
        # Required, because an empty default would silently charge no funding.
        self._account_net = account_net
        # Required, because a default would let two quick reduce-only orders
        # both fill past the position (ADR-0057).
        self._unapplied = UnappliedFills(applied=applied_fills)
        # The orders an earlier run left resting, read at ``start()``. Required,
        # because an empty default would silently forget them on restart (#484).
        self._resting_orders = resting_orders
        self._funding_interval_ns = funding_interval_ns
        # The operator declares the opening cash. It has no default, because
        # nobody would have chosen that number (ADR-0042 §1).
        self._account_spec = AccountSpec(
            account_id=f"paper-{account_label}",
            genesis_collateral=genesis_collateral,
        )
        # Config-sourced venue metadata (ADR-0031).
        self._specs = dict(instrument_specs or {})
        # The resolved map, complete over every strategy-traded symbol. The
        # margin model gets the same one, so the two cannot disagree about an
        # unconfigured symbol (ADR-0044 §2). An empty default is safe: it only
        # means ``start()`` has nothing to validate.
        self._leverage = leverage
        self._latest_tick: dict[str, MarketTick] = {}
        self._fill_counts: dict[str, int] = {}
        self._book = RestingBook()
        # What this process knows per cloid: the last status and every fill.
        # ``fetch_order`` answers reconciliation from it.
        self._statuses: dict[str, OrderStatusReport] = {}
        self._fills: dict[str, list[FillReport]] = {}
        # Subscribed here so no caller can forget it. Only paper fills off our
        # ticks, so this is not on the ``Exchange`` seam. The feed starts last
        # (ADR-0024), so no tick is published before this.
        bus.subscribe(MarketTick, self.on_tick)
        # On Kafka, a fill published just before a crash comes back after the
        # restart. Paper must book it on the order it rebuilt, or it fills that
        # size again (#484).
        bus.subscribe(FillReport, self._on_fill_report)

    async def start(self) -> None:
        """Check the leverage bounds, then put back the orders an earlier run left resting.

        Both run before the barrier. A leverage past the instrument's cap is
        refused before any order can go out. Without this, paper would accept a
        leverage that fails at boot on live (ADR-0044 §9).

        A live venue still holds its resting orders after a restart, so paper
        must too (#484). Reconcile then reads the same book a live venue gives.
        """
        self._leverage.validate_against(self._specs)
        for saga in self._resting_orders():
            order = place_order_of(saga)
            if not isinstance(order, LimitOrder):
                # Only a LIMIT rests, so only LIMIT rows are handed over (#513).
                raise InvariantViolation(f"order {saga.cloid} to rebuild is not a LIMIT")
            self._book.rest(order, working=self._working_size(order))
            # ``fetch_order`` answers from this memory. Without a status here,
            # reconcile reads the order as absent and ghosts it while paper can
            # still fill it. The saga's own state replays as a no-op.
            self._status_report(order, saga.state)
            # Trade ids count from 1 in each process. Start after the fills the
            # saga booked, or the next fill reuses a booked id and is dropped.
            self._fill_counts[saga.cloid] = saga.fill_count

    async def _on_fill_report(self, report: FillReport) -> None:
        """Book a fill an earlier run made on an order this run rebuilt.

        Fills and ticks are keyed by symbol, so a redelivered fill arrives before
        any new tick on its symbol. It is booked before paper can fill again.
        Paper has already counted a fill this run made and a fill the saga
        booked before the rebuild. Their numbers are not past its count, so
        both are skipped. So is a fill paper did not name.
        """
        number = _fill_number(report)
        if number is None or number <= self._fill_counts.get(report.cloid, 0):
            return
        order = self._book.working(report.cloid)
        if order is None:
            return
        self._book.apply_fill(report.cloid, report.quantity)
        self._fill_counts[report.cloid] = number
        self._fills.setdefault(report.cloid, []).append(report)
        self._unapplied.record(report, order.side)

    async def run(self) -> None:
        """Settle funding boundaries until the runner cancels this (ADR-0037).

        The loop is awaited here and never spawned as a task. ``InMemoryBus``
        re-raises a refused ledger write into this loop. Awaited, that reaches
        the runner's ``TaskGroup`` and faults the run (ADR-0024). A spawned task
        could die alone, and the engine would run on without charging funding.
        """
        await run_funding(
            bus=self._bus,
            clock=self._clock,
            account_id=self._account_spec.account_id,
            basis=self._funding_basis,
            interval_ns=self._funding_interval_ns,
        )

    async def stop(self) -> None:
        """Nothing to release. The runner cancels ``run()`` itself, before the bus
        drain (ADR-0044 §7)."""
        return None

    def _funding_basis(self) -> tuple[FundingBasis, ...]:
        """What each held symbol's accrual is computed from, as of now.

        The size is the ledger's account net, read fresh on each call. A tally
        kept here would be lost on restart while the position lives on. After a
        partial close it could even have the wrong sign (ADR-0043 §4).

        A flat symbol stays in, and ``run_funding`` skips its zero amount. A
        symbol with no spec or no tick yet is left out, because paper must not
        invent a rate or a price. A recovered position has no tick at first. The boundaries
        before its first tick are part of the restart gap (ADR-0043 §5.1).
        """
        return tuple(
            FundingBasis(
                symbol=symbol,
                signed_size=signed_size,
                price=tick.price,
                spec=self._specs[symbol],
            )
            for symbol, signed_size in self._account_net().items()
            if (tick := self._latest_tick.get(symbol)) is not None and symbol in self._specs
        )

    async def on_tick(self, tick: MarketTick) -> None:
        self._latest_tick[tick.symbol] = tick
        # A plain order never reads the net, so nothing else drains the fills
        # the store has applied since the last tick (ADR-0057).
        self._unapplied.drain()
        await self._match_book(tick)

    async def _match_book(self, tick: MarketTick) -> None:
        for snapshot in self._book.resting():
            # An earlier fill on this tick can cancel or shrink this order, so
            # read it again. The fill model must see the size it works now.
            order = self._book.working(snapshot.cloid)
            if order is None:
                continue
            if order.symbol == tick.symbol and self._crosses(order, tick):
                # The order was resting, so it is the maker (ADR-0036). A
                # ``post_only`` order can fill only here.
                await self._fill_crossing_limit(order, tick, maker=True)

    async def _fill_crossing_limit(
        self, order: LimitOrder, tick: MarketTick, *, maker: bool
    ) -> bool:
        """Fill a crossing LIMIT by the model, and say whether it is now complete.

        ``False`` means a queue miss or a partial, and the remainder stays on the
        book. The order must already be on the book, which caps the fill.

        ``maker`` picks the fee rate. It is ``False`` for a fill on arrival and
        ``True`` for a fill off the book on a later tick (ADR-0036).
        """
        fill = await self._fill_model.limit_fill(order, tick)
        if fill is None:
            return False  # A queue miss (ADR-0012).
        quantity, complete, shrunk = self._book.apply_fill(order.cloid, fill.quantity)
        await self._bus.publish(
            self._fill_report(order, Fill(quantity=quantity, price=fill.price), maker=maker)
        )
        if shrunk:
            await self._end_shrunk(order)
        await self._recheck_reduce_only(order.symbol)
        return complete

    async def place(self, order: PlaceOrder) -> None:
        if order.reduce_only and not self._reduces(order):
            # The venue checks a reduce-only order against the account net, not
            # a strategy's partition. A flat net, or a net on the order's own
            # side, has nothing to reduce, so it refuses the order (ADR-0057).
            await self._bus.publish(
                self._status_report(
                    order,
                    OrderState.REJECTED,
                    reason="reduce-only order would increase position",
                )
            )
            return
        tick = self._latest_tick.get(order.symbol)
        if tick is None:
            # No price, so nothing fills or rests and the order never landed
            # (ADR-0010). A raise here would fault the whole engine for one
            # order (#509).
            await self._bus.publish(
                self._status_report(
                    order, OrderState.FAILED, reason=f"no market tick cached for {order.symbol!r}"
                )
            )
            return
        if isinstance(order, MarketOrder):
            await self._place_market(order, tick)
        else:
            await self._place_limit(order, tick)

    def _working_size(self, order: PlaceOrder) -> Decimal:
        """The size the venue works ``order`` at.

        A reduce-only order larger than the net works only the net's size
        (ADR-0057). Any other order works the size it asked for.
        """
        if not order.reduce_only:
            return order.quantity
        return min(order.quantity, abs(self._net(order.symbol)))

    async def _end_shrunk(self, order: PlaceOrder) -> None:
        """End a shrunk order once its working size has filled in full.

        The saga still asks for the full size, so the venue cancels the cut
        part, or the saga never ends (ADR-0057).
        """
        await self._bus.publish(
            self._status_report(order, OrderState.CANCELLED, reason="reduce-only shrink")
        )

    async def _place_market(self, order: MarketOrder, tick: MarketTick) -> None:
        asked = order.quantity
        order = replace(order, quantity=self._working_size(order))
        spec = self._specs.get(order.symbol)
        if spec is not None and min_notional_refuses(
            tick.price,
            order.quantity,
            spec,
            side=order.side,
            reduce_only=order.reduce_only,
            account_net=self._net(order.symbol),
        ):
            # Only the venue knows a MARKET's price, so min-notional is judged
            # here. The guard denies a LIMIT that is too small (ADR-0017).
            await self._bus.publish(
                self._status_report(order, OrderState.REJECTED, reason="below min notional")
            )
            return

        fill = await self._fill_model.market_fill(order, tick)
        # A MARKET always takes liquidity (ADR-0036).
        await self._bus.publish(self._fill_report(order, fill, maker=False))
        if order.quantity < asked:
            # A MARKET always fills in full, in both fill models. So a shrunk
            # one ends right here, and the book never has to hold it.
            await self._end_shrunk(order)
        await self._recheck_reduce_only(order.symbol)

    async def _recheck_reduce_only(self, symbol: str) -> None:
        """Fit each resting reduce-only order in ``symbol`` to the net a fill
        left behind.

        An order with nothing left to reduce is cancelled. One larger than the
        net shrinks to it. Only paper's own fills move the net, so right after
        one is the only moment to check. The venue cancels in the closing
        fill's message too (ADR-0057).
        """
        for order in self._book.resting():
            if order.symbol != symbol or not order.reduce_only:
                continue
            if not self._reduces(order):
                self._book.remove(order.cloid)
                await self._bus.publish(
                    self._status_report(order, OrderState.CANCELLED, reason="reduce-only cancelled")
                )
            else:
                self._book.shrink(order.cloid, abs(self._net(symbol)))

    async def _place_limit(self, order: LimitOrder, tick: MarketTick) -> None:
        if self._crosses(order, tick):
            if order.post_only:
                await self._bus.publish(
                    self._status_report(
                        order, OrderState.REJECTED, reason="post_only order would cross"
                    )
                )
                return
            # Rest it before the fill, because the book caps each fill and
            # keeps the remainder.
            working = self._book.rest(order, working=self._working_size(order))
            # It crossed on arrival, so it is the taker. A remainder that fills
            # on a later tick is a maker (ADR-0036).
            if await self._fill_crossing_limit(working, tick, maker=False):
                return
            if order.time_in_force is TimeInForce.IOC:
                self._book.remove(order.cloid)
                await self._bus.publish(self._status_report(order, OrderState.CANCELLED))
                return
            # A partial already moved the saga to PARTIALLY_FILLED, which is a
            # working state. So report LIVE only when nothing filled.
            if not self._book.has_partial(order.cloid):
                await self._bus.publish(self._status_report(order, OrderState.LIVE))
            return

        if order.time_in_force is TimeInForce.IOC:
            await self._bus.publish(self._status_report(order, OrderState.CANCELLED))
            return

        self._book.rest(order, working=self._working_size(order))
        await self._bus.publish(self._status_report(order, OrderState.LIVE))

    async def cancel(self, refs: Sequence[OrderRef | ExternalOrderRef]) -> None:
        for ref in refs:
            if isinstance(ref, ExternalOrderRef):
                # Paper assigns no oids, so no oid names one of its orders. It
                # is an order this venue does not know: a benign no-op (ADR-0026).
                continue
            order = self._book.remove(ref.cloid)
            if order is None:
                # Already filled, already cancelled or never placed. Also a
                # benign no-op.
                continue
            await self._bus.publish(self._status_report(order, OrderState.CANCELLED))

    def _reduces(self, order: PlaceOrder) -> bool:
        """Whether the account net lies on the other side of ``order``."""
        net = self._net(order.symbol)
        return net > 0 if order.side is Side.SELL else net < 0

    def _net(self, symbol: str) -> Decimal:
        """The account net in ``symbol``: the store net plus this venue's own
        fills the store has not applied yet (ADR-0057).

        Both reads run with no await between them, so no store write lands in
        between. The order row and the position move in one transaction
        (ADR-0043 §4), so no fill is counted twice.
        """
        unapplied = self._unapplied.signed_size(symbol)
        return self._account_net().get(symbol, Decimal("0")) + unapplied

    def _crosses(self, order: LimitOrder, tick: MarketTick) -> bool:
        """Whether a trade at ``tick.price`` reaches ``order``'s limit. Equal counts."""
        if order.side is Side.BUY:
            return tick.price <= order.price
        return tick.price >= order.price

    def instrument_specs(self) -> Mapping[str, InstrumentSpec]:
        """The per-symbol specs from config (ADR-0031). A copy, so a caller cannot
        change the venue's own."""
        return dict(self._specs)

    def account_spec(self) -> AccountSpec:
        """The paper account's id and opening cash (ADR-0038, ADR-0042)."""
        return self._account_spec

    async def fetch_order(self, ref: OrderRef) -> VenueOrderView | VenueReadFailure:
        """The last status and every fill this process holds for ``ref.cloid``.

        An in-process read cannot fail, so this never returns a
        ``VenueReadFailure``. An unknown cloid gets an empty view, which is
        proof that the venue has no record of it.
        """
        return VenueOrderView(
            status=self._statuses.get(ref.cloid),
            fills=tuple(self._fills.get(ref.cloid, [])),
        )

    async def fetch_open_orders(self) -> list[VenueOpenOrder | ExternalOrderRef] | VenueReadFailure:
        """The resting book. Paper places only engine orders and assigns no oid,
        and an in-process read cannot fail."""
        return [
            VenueOpenOrder(symbol=order.symbol, cloid=order.cloid) for order in self._book.resting()
        ]

    async def fetch_positions(self) -> dict[str, Decimal] | VenueReadFailure:
        """The account net per symbol, counting fills the store has not applied
        yet, so a close sized from it never misses a fill in flight."""
        symbols = set(self._account_net()) | self._unapplied.symbols()
        nets = {symbol: self._net(symbol) for symbol in sorted(symbols)}
        return {symbol: net for symbol, net in nets.items() if net != 0}

    async def fetch_account_state(self) -> VenueAccountState | None:
        """Always ``None``: this venue holds no cash, equity or position state
        (ADR-0043 §4).

        ``None`` means there is nothing to compare, so reconcile freezes and
        heals nothing (ADR-0011 inv 1). Never return a zero-filled state here. It
        would heal a restored ledger down to flat.
        """
        return None

    async def verify_account_mode(self) -> AccountModeVerdict:
        """Always ``VERIFIED``: paper has no account abstraction mode (ADR-0046 §4).

        This cannot let a wrong heal through. The heal it gates needs
        ``fetch_account_state``, which answers ``None`` here.
        """
        return AccountModeVerdict.VERIFIED

    def _status_report(
        self, order: PlaceOrder, status: OrderState, *, reason: str | None = None
    ) -> OrderStatusReport:
        now = self._clock.timestamp_ns()
        report = OrderStatusReport(
            ts_event=now,
            ts_init=now,
            cloid=order.cloid,
            symbol=order.symbol,
            status=status,
            reason=reason,
        )
        self._statuses[order.cloid] = report
        return report

    def _fill_report(self, order: PlaceOrder, fill: Fill, *, maker: bool) -> FillReport:
        index = self._fill_counts.get(order.cloid, 0) + 1
        self._fill_counts[order.cloid] = index
        now = self._clock.timestamp_ns()
        report = FillReport(
            ts_event=now,
            ts_init=now,
            cloid=order.cloid,
            symbol=order.symbol,
            trade_id=_trade_id(order.cloid, index),
            quantity=fill.quantity,
            price=fill.price,
            fee=self._fee(order.symbol, fill, maker=maker),
        )
        self._fills.setdefault(order.cloid, []).append(report)
        self._unapplied.record(report, order.side)
        return report

    def _fee(self, symbol: str, fill: Fill, *, maker: bool) -> Decimal:
        """This fill's signed fee, computed after matching (ADR-0036).

        A symbol with no spec pays zero. A fill does not need a spec, and
        ``_place_market`` skips min-notional the same way.
        """
        spec = self._specs.get(symbol)
        if spec is None:
            return Decimal("0")
        return fill_fee(price=fill.price, quantity=fill.quantity, maker=maker, spec=spec)
