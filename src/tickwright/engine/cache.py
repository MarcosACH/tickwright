"""``Cache``: the working orders in memory, for fast reads (ADR-0009).

The ``Store`` is the source of truth. ``rebuild`` reloads the cache from it at
startup. Orders are written only by the ``Checkpointer``. A finished order leaves
memory, so memory does not grow with the order history.

The marks for open place calls are the exception. The ``ExecutionManager`` sets
them here directly, and the store never holds them.
"""

from tickwright.domain import Order, Store


class Cache:
    """The working sagas, as of their last checkpoint."""

    def __init__(self, *, store: Store) -> None:
        self._store = store
        self._orders: dict[str, Order] = {}
        # The last write per cloid, this session only. The ghost check uses it to
        # protect an order the venue may not list yet (ADR-0011 inv 3). ``rebuild``
        # clears it, because a recovered saga was not acked this session.
        self._last_event_ns: dict[str, int] = {}
        # The cloids whose place call is still open. Until it returns, a "no record"
        # read is not proof that the send failed (ADR-0011).
        self._sending: set[str] = set()

    def checkpoint(self, order: Order, *, ts_ns: int) -> None:
        """Durably checkpoint ``order``, then update memory. Not for a fill.

        Store first. Otherwise a crash between the two would recover less than
        readers already saw. A fill also moves the ledger, so it goes through
        ``Checkpointer.checkpoint_fill`` (ADR-0043 §4).
        """
        self._store.checkpoint(order, ts_ns=ts_ns)
        self.project(order, ts_ns=ts_ns)

    def project(self, order: Order, *, ts_ns: int) -> None:
        """Update memory only. The caller must have made ``order`` durable first.

        ``Checkpointer.checkpoint_fill`` calls this after its own ledger write. A
        finished order leaves memory here.
        """
        if order.is_terminal:
            self._orders.pop(order.cloid, None)
            self._last_event_ns.pop(order.cloid, None)
            return
        self._orders[order.cloid] = order
        self._last_event_ns[order.cloid] = ts_ns

    def rebuild(self) -> None:
        """Reload the working orders from the store (recovery step 2)."""
        self._orders = {order.cloid: order for order in self._store.open_orders()}
        self._last_event_ns = {}

    def get_order(self, cloid: str) -> Order | None:
        """The saga for ``cloid`` as of the last checkpoint, or ``None`` if unknown.

        A miss reads the store, because a finished order is still looked up, for
        example by a late fill or a redelivered signal. The result is not kept, or
        memory would grow with the history.
        """
        order = self._orders.get(cloid)
        if order is None:
            return self._store.get_order(cloid)
        return order

    def last_event_ts(self, cloid: str) -> int | None:
        """The ``ts_ns`` of ``cloid``'s last write since ``rebuild``. ``None`` if there
        was none, or if the order finished."""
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

        A ``PENDING`` intent counts as open, because it may be at the venue already
        (ADR-0008).
        """
        return [
            order
            for order in self._orders.values()
            if not order.is_terminal
            and (strategy_id is None or order.strategy_id == strategy_id)
            and (symbol is None or order.symbol == symbol)
        ]
