"""``Cache`` — the in-memory read-model of current order state (ADR-0009).

A write-through projection of the ``Store``, **never** the source of truth:
``rebuild`` reloads it from the store on startup (recovery step 2), and reads
are direct method calls — pull-then-subscribe, because startup events predate
any strategy's subscription. Writes flow only through the ``ExecutionManager``'s
checkpoint path.

Memory holds only working orders. A finished order leaves it, and the store
keeps the history, so memory stays one size however long the engine runs
(issue #728).

One exception holds no store state. The ``ExecutionManager`` marks a place call
open and returned directly here. That mark lives only in memory, so it has no
checkpoint to go through (#640).
"""

from tickwright.domain import Order, Store


class Cache:
    """The one owner of "what is true now": sagas projected from the ``Store``."""

    def __init__(self, *, store: Store) -> None:
        self._store = store
        self._orders: dict[str, Order] = {}
        # Last-event recency per cloid, tracked only from this session's writes so
        # the ghost cycle can protect a just-acked order the venue hasn't yet
        # propagated (ADR-0011 inv 3). Deliberately not restored on ``rebuild``:
        # a recovered saga is not "just-acked this session" — the startup barrier
        # re-proves it against venue truth before anything places (ADR-0009), the
        # same in-memory-and-reset-on-restart discipline the absence trackers keep.
        self._last_event_ns: dict[str, int] = {}
        # The cloids whose place call has not returned in this session. While a
        # send is open, a "no record" read is not proof it failed (#640). A
        # restart has no open sends, so ``rebuild`` keeps nothing here.
        self._sending: set[str] = set()

    def raise_seq(self, strategy_id: str, seq: int) -> None:
        """Durably raise ``strategy_id``'s seq record. It only goes up (ADR-0055)."""
        self._store.raise_seq(strategy_id, seq)

    def checkpoint(self, order: Order, *, ts_ns: int) -> None:
        """Write through: durably checkpoint ``order``, then project it.

        Store first — the projection must never be ahead of the durable record,
        or a crash between the two would recover less than readers already saw.

        This is the whole of every **non-fill** transition: none of them touches
        the ledger, so the narrow ``Store.checkpoint`` is the right write for
        them (ADR-0043 §4).
        """
        self._store.checkpoint(order, ts_ns=ts_ns)
        self.project(order, ts_ns=ts_ns)

    def project(self, order: Order, *, ts_ns: int) -> None:
        """Project ``order`` into the read-model, writing nothing durable.

        ``checkpoint``'s in-memory half, exposed on its own for the atomic fill
        path: there the order row is made durable *with the ledger rows* in one
        ``Store.checkpoint_ledger`` transaction (ADR-0043 §4), so the caller has
        already paid for durability and needs only the projection. Store-first
        is unchanged by the split — it is the ``ExecutionManager`` that now
        sequences the two halves on that one path, and it calls this only after
        its write returned.

        A finished order leaves memory here. The ghost cycle reads recency only
        for working orders, so its recency goes too.
        """
        if order.is_terminal:
            self._orders.pop(order.cloid, None)
            self._last_event_ns.pop(order.cloid, None)
            return
        self._orders[order.cloid] = order
        self._last_event_ns[order.cloid] = ts_ns

    def rebuild(self) -> None:
        """Reload the working orders from the durable store (recovery step 2).

        The finished history stays in the store, where ``get_order`` reads it."""
        self._orders = {order.cloid: order for order in self._store.open_orders()}
        self._last_event_ns = {}

    def get_order(self, cloid: str) -> Order | None:
        """The saga for ``cloid`` as of the last checkpoint, or ``None`` if unknown.

        Memory holds only working orders, so a miss reads the store. A finished
        order is still needed: a late fill, a redelivered signal, the stray pass
        and flatten all look one up (issue #728). The read is not kept, or
        memory would grow with history again.
        """
        order = self._orders.get(cloid)
        if order is None:
            return self._store.get_order(cloid)
        return order

    def seq_high_water(self) -> dict[str, int]:
        """Max consumed seq per strategy across every saga (ADR-0016).

        Every place consumed its ``signal_id``'s seq, and every requested
        cancel consumed its own (ADR-0026 — omitting cancels would let a
        restart reuse a consumed id). One per-strategy counter across all
        symbols, so this is a single max over the strategy's records. The
        strategies and the operator's emitter both start their counters here,
        so neither can reuse an id after a restart.

        A signal sent but unhandled at a crash, or a cancel all that marked no
        saga, leaves its seq only in the seq records. The fold starts from them
        (ADR-0016, ADR-0055).

        It reads the store, because memory no longer holds finished orders
        (issue #728). Callers ask once, when a strategy or emitter starts.
        """
        high_water = self._store.seq_records()
        for strategy_id, seq in self._store.order_seq_high_water().items():
            high_water[strategy_id] = max(high_water.get(strategy_id, 0), seq)
        return high_water

    def last_event_ts(self, cloid: str) -> int | None:
        """The ``ts_ns`` of ``cloid``'s most recent checkpoint *this session*, or
        ``None`` if it has not been written since the last ``rebuild`` — the
        recency the ghost cycle reads to protect a just-acked order (ADR-0011)."""
        return self._last_event_ns.get(cloid)

    def mark_sending(self, cloid: str) -> None:
        """Record that the place call for ``cloid`` has started."""
        self._sending.add(cloid)

    def mark_sent(self, cloid: str) -> None:
        """Record that the place call for ``cloid`` has returned or raised."""
        self._sending.discard(cloid)

    def is_sending(self, cloid: str) -> bool:
        """Whether the place call for ``cloid`` is still open in this session."""
        return cloid in self._sending

    def open_orders(
        self, *, strategy_id: str | None = None, symbol: str | None = None
    ) -> list[Order]:
        """Every non-terminal saga, optionally narrowed by strategy and symbol.

        "Open" means still awaiting a venue resolution — a ``PENDING`` intent is
        open exposure too (ADR-0008). Unfiltered, this is the reconciler's
        worklist; filtered, a strategy's ``on_start`` pull (ADR-0024).
        """
        return [
            order
            for order in self._orders.values()
            if not order.is_terminal
            and (strategy_id is None or order.strategy_id == strategy_id)
            and (symbol is None or order.symbol == symbol)
        ]
