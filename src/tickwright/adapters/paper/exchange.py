"""``PaperExchange`` — the deterministic in-process ``Exchange`` and default v1
target (ADR-0012).

A *real* exchange, never a mock: it caches the latest tick per symbol, fills a
MARKET order on receipt against that price, and holds a book of resting LIMITs
re-checked on every tick — a fill decision it delegates to the injected
``FillModel``, then emits the raw ``FillReport``/``OrderStatusReport`` on the bus.
LIMIT semantics: a marketable order fills on arrival; ``post_only`` that would
cross is rejected; an unfilled IOC is cancelled on receipt; a GTC rests (LIVE)
until a later tick crosses it. ``cancel`` lifts a resting order off the book. It
owns no saga — the ``ExecutionManager`` turns these raw facts into canonical
``OrderEvent``s (ADR-0015).

It also stamps each fill's signed **fee**, the one economic figure it computes
rather than observes: the matching semantics above already say which side
provided liquidity, so the maker/taker bit is read off them and never configured
(ADR-0036). Margin and PnL remain deferred (ADR-0013).

**Funding** is the second thing it produces rather than observes, and the first
that arrives on no carrier: ``run()`` — the seam's supervised long-lived half —
*is* the boundary generator, so its life is the engine's ``TaskGroup`` and a
refused ledger write faults the run rather than killing a task nobody watches
(ADR-0037, ADR-0044 §7, ADR-0024). The loop lives in ``funding.py``;
what stays here is the pricing — the last tick and the instrument's rate — while
the *size* each accrual is computed from is read from the ledger through the
injected ``account_net``. So this venue **holds no position state at all**,
which is ADR-0043 §4 verbatim rather than narrowed: after a crash it reports
nothing, the ``Store`` remains the sole authority for the paper ledger, and
``fetch_account_state`` still has no account truth to answer with.

The one thing it keeps is short-lived. A fill it published is not in the store
until the bus delivers it, so the venue counts its own unapplied fills on top of
the store net. It drops each one once the store shows it applied (ADR-0057).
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
        # Where this venue's funding notional comes from: the **account net
        # size** per symbol, read from the ledger that owns it rather than
        # tallied here (ADR-0034's Σ-invariant, ADR-0043 §4). Required, and for
        # the same reason ``genesis_collateral`` is — a venue defaulted to
        # holding nothing is not a neutral default but a silent decision to
        # charge no funding, which is indistinguishable from a correct run right
        # up until it isn't.
        self._account_net = account_net
        # ``applied_fills`` is required for the same reason as ``account_net``:
        # a default would let two quick reduce-only orders both fill past the
        # position (ADR-0057).
        self._unapplied = UnappliedFills(applied=applied_fills)
        # The orders an earlier run left resting, read at ``start()``. Required
        # for the same reason: an empty default is a venue that silently forgot
        # every order it held when the process restarted (#484).
        self._resting_orders = resting_orders
        self._funding_interval_ns = funding_interval_ns
        # The account's opening cash is the operator's declaration, never the
        # venue's: the paper exchange has nobody to ask, and the engine supplies
        # no collateral of its own (ADR-0042 §1). Required rather than defaulted
        # for exactly that reason — a plausible-looking number nobody chose is
        # the silent fiction the whole surface refuses everywhere else.
        self._account_spec = AccountSpec(
            account_id=f"paper-{account_label}",
            genesis_collateral=genesis_collateral,
        )
        # Config-sourced venue metadata (ADR-0031). The exchange owns venue
        # knowledge, so min-notional a MARKET can only be judged at its fill
        # price is enforced here; the Engine also reads these to wire the guard.
        self._specs = dict(instrument_specs or {})
        # The **resolved** per-symbol map, complete over the strategy-traded set
        # (ADR-0044 §2) — the composition root resolves the sparse config against
        # that set and injects the same map here and into the margin model, so
        # the two cannot disagree about an unconfigured symbol. Defaulted to
        # empty rather than required, unlike ``account_net`` and
        # ``genesis_collateral``: an empty map is not a silent decision about
        # money, it is a venue with nothing configured to validate, and every
        # direct construction that does not exercise ``start()``'s bound would
        # otherwise carry a resolution only the root can do.
        self._leverage = leverage
        self._latest_tick: dict[str, MarketTick] = {}
        self._fill_counts: dict[str, int] = {}
        # Resting LIMITs and their working remainders. The fill model may
        # partial-fill a crossing LIMIT, so the book caps each fill to what is
        # still working and lifts the order off once it converges (ADR-0012).
        self._book = RestingBook()
        # The venue's own memory, per cloid: the last status and every fill it
        # reported. This is what ``fetch_order`` answers reconciliation from —
        # a real venue remembers the orders it saw; so does the paper one.
        self._statuses: dict[str, OrderStatusReport] = {}
        self._fills: dict[str, list[FillReport]] = {}
        # Filling off the tick stream *is* what a paper venue is (ADR-0012), so
        # it wires its own tick subscription here rather than leaving a line for
        # the composition root and every test to repeat (and be able to forget).
        # A real venue would not — it fills off its own matching engine, not our
        # replayed ticks — which is exactly why this lives in the paper adapter
        # and not on the ``Exchange`` seam. Safe against ordering: the feed
        # starts last (ADR-0024), so no tick is ever published before this.
        bus.subscribe(MarketTick, self.on_tick)
        # On Kafka, a fill published just before a crash comes back after the
        # restart. Paper must book it on the order it rebuilt, or it fills that
        # size again (#484).
        bus.subscribe(FillReport, self._on_fill_report)

    async def start(self) -> None:
        """Nothing to connect — the venue is in-process and its one link, the
        tick subscription, is wired at construction — but the leverage bound
        this step hosts on **both** paths (ADR-0044 §9).

        Paper validates and never writes. That is not an inconsistency but the
        venue-agnostic half of a check whose venue-specific half (the
        ``updateLeverage`` push) has nothing to act on here: leaving the whole
        check to the venue would let paper accept an impossible leverage
        *silently* and compute margin, liquidation price and effective leverage
        off it, so a strategy would behave one way in paper and fail at boot on
        promotion — the divergence ADR-0034's identical-compute grain exists to
        prevent. Refusing here precedes the barrier, so no order is ever placed
        against a leverage the venue would reject.

        It also puts back the orders an earlier run left resting. A live venue
        still holds them after a restart, so paper must too (#484). This runs
        before the barrier, so reconcile reads the same book a live venue gives.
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
        """Settle funding boundaries for as long as the engine supervises this.

        The funding generator is what this venue *runs* rather than what it is
        connected to (ADR-0037): a real venue pushes funding at its own
        boundaries, and paper has nobody to ask, so it settles them itself off
        the injected clock.

        Awaited **inline** rather than spawned, which is the whole of what this
        member buys. The loop's one failure mode is a ledger write the store
        refuses — ``InMemoryBus.publish`` re-raises the handler's
        ``InvariantViolation`` into its caller, and on this path the caller is
        this loop — and this venue runs nothing else that would notice. A task
        this adapter owned could therefore die alone, leaving an engine that
        ran on accruing nothing; awaited here, the refusal reaches the runner's
        ``TaskGroup`` and faults the run at the moment it happens, exactly as
        the fill path's does (ADR-0024 containment, ADR-0043 §4).

        So the loop's life is the runner's supervision rather than this class's
        bookkeeping, and the cancellation that ends it is the runner's too — the
        reference that used to live here, and the cancel-and-wait helper behind
        it, are both gone rather than merely unused.
        """
        await run_funding(
            bus=self._bus,
            clock=self._clock,
            account_id=self._account_spec.account_id,
            basis=self._funding_basis,
            interval_ns=self._funding_interval_ns,
        )

    async def stop(self) -> None:
        """Nothing to release: this venue is in-process, and the one loop it runs
        is the engine's to cancel (``run`` above), not this call's.

        Empty again, which is what ADR-0044 §7 originally said of it and stopped
        saying when the generator arrived owning a task. The teardown that
        section wanted still exists — it is simply the runner's cancellation of
        the supervised half, in this step's slot, ahead of the bus drain — and a
        release verb with nothing to release is the honest shape for an adapter
        that holds no connection.
        """
        return None

    def _funding_basis(self) -> tuple[FundingBasis, ...]:
        """What each held symbol's accrual is computed from, as of now.

        The size is the **account net** the ledger reports; the price and the
        spec are the venue's own. That split is the decision: a paper venue is
        in-process and non-durable, so a size it tallied itself would survive
        exactly as long as the process — and a position outlives processes.
        Tallying here would put a second, unpersisted answer to "how much of
        this symbol is held" beside the durable one, and every way the two can
        drift is a wrong number nobody is watching: after a restart the tally
        reads flat while the ledger holds a position, and after a restart
        *followed by a trade* it reads that trade alone, which for a partial
        close is the wrong **sign**.

        Reading it per span rather than seeding it once is what makes that
        structural instead of merely fixed: there is no second copy to keep in
        step, so no path — recovery, a reconciliation heal, an absorbed
        unattributed fill — can move the ledger without moving this.

        A flat symbol is **not** filtered out: it produces a zero, and the
        generator's single "a zero accrues nothing" rule then covers both the
        flat position and the default ``funding_rate`` of ``0`` — one rule for
        one fact, rather than the same skip expressed twice in two places that
        could disagree.

        A symbol with no cached tick is genuinely absent rather than
        zero-priced: paper cannot price what it has never seen trade. That is
        reachable now in a way it was not when the size was local — a recovered
        position is held before this life has seen a single tick in its symbol —
        and it is still the right answer, since the alternative is to invent a
        price for a boundary. The next tick restores pricing, and the boundaries
        crossed before it are the restart gap the loop already skips
        (ADR-0043 §5.1).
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
        # Cache the latest price per symbol; MARKET fills read it (ADR-0027).
        self._latest_tick[tick.symbol] = tick
        # A plain order never reads the net, so nothing else drains the fills
        # the store has applied since the last tick (ADR-0057).
        self._unapplied.drain()
        await self._match_book(tick)

    async def _match_book(self, tick: MarketTick) -> None:
        # Re-check resting LIMITs for this symbol: any the tick now crosses fills.
        # The book lifts a fully-filled order off itself, so a partial just stays.
        for snapshot in self._book.resting():
            # An earlier fill on this tick can cancel or shrink this order, so
            # read it again. The fill model must see the size it works now.
            order = self._book.working(snapshot.cloid)
            if order is None:
                continue
            if order.symbol == tick.symbol and self._crosses(order, tick):
                # Off the book on a later tick: this order was the resting side,
                # so it *made* liquidity (ADR-0036). ``post_only`` reaches a fill
                # only down this path — one that would have crossed on arrival is
                # already rejected — so its maker-only guarantee is structural
                # here rather than a flag anyone has to re-read.
                await self._fill_crossing_limit(order, tick, maker=True)

    async def _fill_crossing_limit(
        self, order: LimitOrder, tick: MarketTick, *, maker: bool
    ) -> bool:
        """Fill a crossing LIMIT per the model against its working remainder.

        Returns ``True`` once the order is fully filled. A ``None`` decision (a
        queue miss) or a partial returns ``False``; the book keeps the reduced
        remainder resting for a later tick. The order must already be on the
        book — the book caps the fill and lifts it off on completion.

        ``maker`` rides in from the caller because this is the one path both
        boundaries share and neither the order nor the book records which it
        came down: an arrival that crosses took liquidity, a later tick lifting a
        resting order provided it. The bit is consumed here and not stored — it
        selects the rate, and no v1 consumer reads it back (ADR-0036).
        """
        fill = await self._fill_model.limit_fill(order, tick)
        if fill is None:
            return False  # queue miss (ADR-0012): nothing fills this tick.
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
            # Only the venue knows a MARKET's fill price, so it is the one that
            # can judge min-notional (ADR-0017): a too-small order is REJECTED
            # (sent, venue-adjudicated), the twin of the guard's LIMIT DENIED.
            await self._bus.publish(
                self._status_report(order, OrderState.REJECTED, reason="below min notional")
            )
            return

        fill = await self._fill_model.market_fill(order, tick)
        # A MARKET fills on arrival against the price the venue already holds: it
        # takes liquidity by definition, so there is no maker branch (ADR-0036).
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
                # post_only is a maker-only guarantee: crossing on arrival would
                # take liquidity, so the venue refuses it rather than filling.
                await self._bus.publish(
                    self._status_report(
                        order, OrderState.REJECTED, reason="post_only order would cross"
                    )
                )
                return
            # Marketable on arrival. Rest it first so the book owns its
            # remainder, then fill: a full fill lifts it right back off; the
            # model may only partial-fill, and the remainder is then handled
            # exactly like a resting order's — GTC keeps it, IOC cancels it.
            working = self._book.rest(order, working=self._working_size(order))
            # Marketable on arrival: it crossed the moment it landed, so this
            # fill took liquidity exactly as a MARKET's does (ADR-0036). A
            # remainder that survives to a later tick is a *different* fill and
            # comes back down ``_match_book`` as a maker.
            if await self._fill_crossing_limit(working, tick, maker=False):
                return  # fully filled on arrival: the book already lifted it off.
            if order.time_in_force is TimeInForce.IOC:
                # IOC never rests: drop whatever remainder didn't fill now.
                self._book.remove(order.cloid)
                await self._bus.publish(self._status_report(order, OrderState.CANCELLED))
                return
            # GTC keeps the remainder resting for a later crossing tick. Announce
            # it working only if *nothing* filled (a queue miss); a partial
            # already drove the saga to PARTIALLY_FILLED, itself a working state.
            if not self._book.has_partial(order.cloid):
                await self._bus.publish(self._status_report(order, OrderState.LIVE))
            return

        if order.time_in_force is TimeInForce.IOC:
            # IOC never rests: an unfilled remainder is cancelled on receipt.
            await self._bus.publish(self._status_report(order, OrderState.CANCELLED))
            return

        # Not marketable on arrival: rest on the book and report it working (LIVE).
        # A later tick that crosses it fills it (see ``on_tick``).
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
                # Nothing resting under this cloid: already filled/cancelled or never
                # placed. A benign no-op — the venue has nothing to report (ADR-0026).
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
        """Whether a trade at ``tick.price`` matches ``order``'s LIMIT price.

        A BUY fills when the market trades at or below its limit; a SELL when the
        market trades at or above it.
        """
        if order.side is Side.BUY:
            return tick.price <= order.price
        return tick.price >= order.price

    def instrument_specs(self) -> Mapping[str, InstrumentSpec]:
        """The config-sourced per-symbol specs (ADR-0031), for the Engine to wire
        into the guard. A copy, so a caller can never mutate the venue's config."""
        return dict(self._specs)

    def account_spec(self) -> AccountSpec:
        """The paper account's static declaration (ADR-0038/0042).

        ``paper-<label>`` is deliberately **two** segments where a live venue's
        id is three (venue + network + address), and the label's slug
        constraint is what keeps that distinction unambiguous to a reader and to
        a parser. Netting is ``NET`` — the paper book fills one signed position
        per symbol, which is what the v1 model assumes throughout.
        """
        return self._account_spec

    async def fetch_order(self, ref: OrderRef) -> VenueOrderView | VenueReadFailure:
        """Venue truth for ``ref``: last reported status plus every fill.

        In-process reads cannot fail, so this never returns a
        ``VenueReadFailure`` — the startup reconciliation barrier always clears
        on paper (ADR-0024). An unknown cloid gets an empty view: positive proof
        of no record. The paper book never drops a record, so the cloid is the
        only part of the ref it reads.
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
        """``None`` **always — by construction, not by failure**.

        Unlike ``fetch_order`` above, which answers an empty view because this
        venue genuinely knows every cloid it was asked to place, there is no
        account truth here to answer with at all: this venue holds resting
        orders, per-cloid fill reports and the latest tick, and no position, cash
        or equity state (ADR-0043 §4). The ledger lives in the engine, and
        reconciling it against itself would answer nothing.

        ``None`` is therefore the only value that stays fail-closed under every
        wiring, including a future one that mistakenly points the reconcile
        cadence at paper: it freezes and heals nothing (ADR-0011 inv 1). A
        zero-filled ``VenueAccountState`` would be fail-*open* — precisely the
        fabricated flat ADR-0034 forbids — and would heal a restored ledger down
        to flat. This is not the outage sentinel abused; it is the same contract,
        *no truth to compare against ⇒ never heal*, reached by a different route.
        """
        return None

    async def verify_account_mode(self) -> AccountModeVerdict:
        """``VERIFIED`` **always**, and for the mirror of the reason above.

        The guard exists because a live venue's ``accountValue`` means something
        different under a pooled account abstraction mode (ADR-0046 §1). This
        venue has no abstraction mode to be in, no ``accountValue`` to be
        misread, and — by the method above — no account truth for a Tier-1 cash
        heal to move the ledger toward. So there is nothing to verify, which is
        a different answer from nothing verified.

        Fail-closed does not apply here the way it does to the read above: this
        verdict gates a heal that reads ``fetch_account_state``, so a paper
        cadence is already frozen one step earlier. Refusing here would add no
        safety and would make a venue that answers the question look like one
        that was never asked (ADR-0046 §4: paper performs no check).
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
        """This fill's signed fee, or zero for a symbol carrying no spec.

        Computed **after** matching, off the fill the model already decided, so
        the ``FillModel`` seam still emits price and quantity only and no money
        math enters the matching path — the principle ADR-0013 was protecting
        and ADR-0036 carries forward while lifting its fee deferral.

        An unspecced symbol charges nothing rather than raising: the venue is
        already tradable without a spec — min-notional is skipped the same way in
        ``_place_market`` — so a spec is what an operator adds to *model* venue
        friction, not a precondition for filling.
        """
        spec = self._specs.get(symbol)
        if spec is None:
            return Decimal("0")
        return fill_fee(price=fill.price, quantity=fill.quantity, maker=maker, spec=spec)
