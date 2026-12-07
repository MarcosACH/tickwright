"""One SQL body for both ``Store`` adapters (ADR-0019).

``SQLiteStore`` and ``PostgresStore`` hold the same six tables, write the same
rows and answer the same reads. ``_records`` fixes what a row is. This module
fixes what a member does, once, so a new member is written one time and the
two backends cannot drift on it. The contract suite still proves the parity
over a real server each; this is what makes that parity structural rather
than transcribed.

What an adapter still owns is its dialect, and nothing else: the driver's
error base (``_durability``), the parameter marker, the DDL column types, the
catalog query behind ``_has_column``, the connection, and how that driver
scopes a transaction and runs a batch write.

One member is the exception. Each adapter writes its own ``lock()``, for the
reason the ``SqlStore`` docstring gives.
"""

import weakref
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from functools import wraps
from types import TracebackType
from typing import Any, ClassVar, Concatenate, Protocol, Self

from tickwright.domain import (
    TERMINAL_STATES,
    Account,
    KillSwitchState,
    Order,
    OrderState,
    Position,
    SignalId,
)

from ._durability import durable
from ._records import (
    ACCOUNT_COLUMN_LIST,
    ADDED_ORDER_COLUMNS,
    POSITION_COLUMN_LIST,
    READ_COLUMN_LIST,
    account_values,
    funding_mark_values,
    next_history,
    position_values,
    record_values,
    restore_account,
    restore_history,
    restore_order,
    restore_position,
    upserts_for,
)

# A row in ``store_upgrades`` marks one data upgrade as done, so it runs once
# per store and not on every boot (#734, ADR-0043 §8).
SEQ_BACKFILL = "seq_backfill"
SEQ_BACKFILL_DONE = f"SELECT 1 FROM store_upgrades WHERE name = '{SEQ_BACKFILL}'"


def _consumed_seq(signal_id: str, cancel_signal_id: str | None) -> int:
    """The highest seq one order consumed: its place seq, or its cancel's if higher.

    A cancel consumes a seq too, so a restart must not reuse it (ADR-0026)."""
    seq = SignalId.parse(signal_id).seq
    if cancel_signal_id is not None:
        seq = max(seq, SignalId.parse(cancel_signal_id).seq)
    return seq


class _Rows(Protocol):
    """What a driver hands back from one statement: the rows, when it has any."""

    def fetchall(self) -> Sequence[Sequence[Any]]: ...


def _member[S: "SqlStore", **P, R](
    method: Callable[Concatenate[S, P], R],
) -> Callable[Concatenate[S, P], R]:
    """A ``Store`` member: the schema first, then the body, both under ``durable``.

    A decorator rather than a line in each body, so a new member cannot forget
    the schema. It would only show on an older store, where no test looks first.
    """

    @wraps(method)
    def body(store: S, /, *args: P.args, **kwargs: P.kwargs) -> R:
        store._ready()
        return method(store, *args, **kwargs)

    return durable(body)


class SqlStore(ABC):
    """The ``Store`` members, over four driver hooks an adapter fills in.

    Every member is decorated ``@_member`` here, so the seam's error contract
    (ADR-0019) holds for both backends by construction. ``close()`` is the one
    deliberate exception, for the reason ``_durability`` states. ``lock()`` is
    the one member each adapter writes itself, with plain ``@durable``. The two
    backends lock in ways that share no SQL, and the lock must come before the
    schema (ADR-0052).
    """

    _driver_error: ClassVar[type[Exception]]
    # The parameter marker the driver reads: ``?`` for sqlite3, ``%s`` for
    # psycopg. Every statement below renders through it.
    _placeholder: ClassVar[str]

    def __init__(
        self,
        *,
        schema: Iterable[str],
        added_column_types: Mapping[str, str],
        release: Callable[[], None],
    ) -> None:
        self._p = self._placeholder
        self._upserts = upserts_for(self._placeholder)
        # Tie the connection's lifetime to this store: close it on ``close()`` or,
        # failing that, when the store is collected — so a store that outlives its
        # explicit close (e.g. a hypothesis example) never leaks a connection.
        self._finalizer = weakref.finalize(self, release)
        # The schema waits for the store's first use, not its open. An upgrade
        # writes, and an engine's first call is ``lock()``, which needs no
        # schema. So an engine refused the lock leaves an older store's tables
        # as it found them (ADR-0052).
        self._schema = tuple(schema)
        self._added_column_types = added_column_types
        self._schema_ready = False

    def _ready(self) -> None:
        """Bring the schema up to date, once, before this store's first real use."""
        if self._schema_ready:
            return
        with self._transaction():
            for statement in self._schema:
                self._execute(statement)
            # ``_records`` says which columns may be missing from a database
            # written before they existed, and how to fill them. The backend
            # only says their type.
            missing = [
                column for column in ADDED_ORDER_COLUMNS if not self._has_column("orders", column)
            ]
            for column in missing:
                declaration = self._added_column_types[column]
                self._execute(f"ALTER TABLE orders ADD COLUMN {column} {declaration}")
            if missing:
                self._backfill(missing)
            if self._one(SEQ_BACKFILL_DONE) is None:
                self._backfill_seq_records()
                self._execute(
                    f"INSERT INTO store_upgrades (name) VALUES ({self._p})", (SEQ_BACKFILL,)
                )
        self._schema_ready = True

    def _backfill(self, columns: Sequence[str]) -> None:
        """Fill ``columns`` on every existing row from its transition history.

        Runs once, when the columns are added. The history has the checkpoint
        each column reads, so no row from before the upgrade starts blind.
        What a blind row would cost is each extractor's docstring.
        """
        rows = self._execute("SELECT cloid, history FROM orders").fetchall()
        for column in columns:
            from_history = ADDED_ORDER_COLUMNS[column]
            updates = [
                (value, cloid)
                for cloid, history in rows
                if (value := from_history(history)) is not None
            ]
            if updates:
                self._executemany(
                    f"UPDATE orders SET {column} = {self._p} WHERE cloid = {self._p}", updates
                )

    def _backfill_seq_records(self) -> None:
        """Raise each strategy's seq record to the seqs its stored orders consumed.

        Runs once per store. Before v0.5.0 an order could consume a seq that no
        record holds (#442). Since #734 every order write raises the record, so
        after this the high-water reads the records alone."""
        rows = self._execute("SELECT strategy_id, signal_id, cancel_signal_id FROM orders")
        high_water: dict[str, int] = {}
        for strategy_id, signal_id, cancel_signal_id in rows.fetchall():
            seq = _consumed_seq(signal_id, cancel_signal_id)
            high_water[strategy_id] = max(high_water.get(strategy_id, 0), seq)
        for strategy_id, seq in high_water.items():
            self._raise_seq(strategy_id, seq)

    @abstractmethod
    def _has_column(self, table: str, column: str) -> bool:
        """Whether ``table`` already carries ``column``, by the driver's catalog."""

    @abstractmethod
    def _transaction(self) -> AbstractContextManager[object]:
        """One transaction: commit on exit, roll back on raise."""

    @abstractmethod
    def _execute(self, sql: str, params: Sequence[Any] = ()) -> _Rows:
        """Run one statement, inside the open transaction if there is one."""

    @abstractmethod
    def _executemany(self, sql: str, rows: Sequence[Sequence[Any]]) -> None:
        """Run one write once per row, inside the open transaction."""

    def _one(self, sql: str, params: Sequence[Any] = ()) -> Sequence[Any] | None:
        rows = self._execute(sql, params).fetchall()
        return rows[0] if rows else None

    @_member
    def checkpoint(self, order: Order, *, ts_ns: int) -> None:
        """Durably record ``order``'s full saga state as of ``ts_ns``.

        Upserts the record and appends ``(state, ts_ns)`` to its transition
        history, atomically — one transaction per checkpoint.
        """
        with self._transaction():
            self._write_order(order, ts_ns=ts_ns)

    def _write_order(self, order: Order, *, ts_ns: int) -> None:
        """Upsert the saga record and append its transition entry.

        The caller owns the transaction, because ``checkpoint_ledger`` runs this
        same body inside a wider one (ADR-0043 §4). Shared rather than repeated
        so the two writes can never disagree about what a saga row is.
        """
        row = self._one(f"SELECT history FROM orders WHERE cloid = {self._p}", (order.cloid,))
        history = next_history(row[0] if row else None, order.state, ts_ns)
        self._execute(self._upserts.order, record_values(order, history=history))
        # The record must cover every stored order, whatever path wrote it. So
        # the high-water reads the records alone and never scans the orders (#734).
        self._raise_seq(order.strategy_id, _consumed_seq(order.signal_id, order.cancel_signal_id))

    @_member
    def get_order(self, cloid: str) -> Order | None:
        """Rebuild the checkpointed saga for ``cloid``, or ``None`` if unknown."""
        row = self._one(f"SELECT {READ_COLUMN_LIST} FROM orders WHERE cloid = {self._p}", (cloid,))
        if row is None:
            return None
        return restore_order(row)

    @_member
    def all_orders(self) -> list[Order]:
        """Rebuild every checkpointed saga, finished ones included.

        Not a ``Store`` member. The engine never reads the whole history, so a
        new backend does not owe it (issue #728). Tests and audits read it here."""
        rows = self._execute(f"SELECT {READ_COLUMN_LIST} FROM orders ORDER BY cloid").fetchall()
        return [restore_order(row) for row in rows]

    @_member
    def open_orders(self) -> list[Order]:
        """Rebuild every saga not yet in a terminal state — the boot's read.

        It names the terminal states rather than the open ones, so a state added
        later is loaded, not lost."""
        terminal = sorted(state.value for state in TERMINAL_STATES)
        marks = ", ".join(self._p for _ in terminal)
        rows = self._execute(
            f"SELECT {READ_COLUMN_LIST} FROM orders WHERE state NOT IN ({marks}) ORDER BY cloid",
            terminal,
        ).fetchall()
        return [restore_order(row) for row in rows]

    @_member
    def save_strategy_snapshot(self, strategy_id: str, data: bytes, *, ts_ns: int) -> None:
        """Durably record ``strategy_id``'s opaque state bytes; latest wins (ADR-0016)."""
        with self._transaction():
            self._execute(self._upserts.snapshot, (strategy_id, data, ts_ns))

    @_member
    def load_strategy_snapshot(self, strategy_id: str) -> bytes | None:
        """The last persisted snapshot for ``strategy_id``, or ``None`` if never saved."""
        row = self._one(
            f"SELECT data FROM strategy_snapshots WHERE strategy_id = {self._p}", (strategy_id,)
        )
        return None if row is None else bytes(row[0])

    @_member
    def save_kill_switch(self, *, tripped: bool, reason: str | None, ts_ns: int) -> None:
        """Durably record the single-row kill-switch state (ADR-0026).

        ``tripped`` goes over as the ``bool`` it is. Postgres stores it in a
        ``BOOLEAN`` column; sqlite3 adapts a ``bool`` to its ``INTEGER``, and
        ``load_kill_switch`` reads both back through ``bool``.
        """
        with self._transaction():
            self._execute(self._upserts.kill_switch, (tripped, reason, ts_ns))

    @_member
    def load_kill_switch(self) -> KillSwitchState | None:
        """The persisted kill-switch state, or ``None`` if never written."""
        row = self._one("SELECT tripped, reason, ts_ns FROM kill_switch WHERE id = 1")
        if row is None:
            return None
        return KillSwitchState(tripped=bool(row[0]), reason=row[1], ts_ns=row[2])

    @_member
    def raise_seq(self, strategy_id: str, seq: int) -> None:
        """Keep the higher of the stored seq and ``seq`` for ``strategy_id`` (ADR-0055).

        The ``WHERE`` makes a lower seq a no-op. Both backends read this one
        statement, so neither can let the record go down."""
        with self._transaction():
            self._raise_seq(strategy_id, seq)

    def _raise_seq(self, strategy_id: str, seq: int) -> None:
        """``raise_seq``'s one statement, inside the caller's transaction."""
        self._execute(
            f"INSERT INTO seq_records (strategy_id, seq) VALUES ({self._p}, {self._p}) "
            "ON CONFLICT (strategy_id) DO UPDATE SET seq = EXCLUDED.seq "
            "WHERE EXCLUDED.seq > seq_records.seq",
            (strategy_id, seq),
        )

    @_member
    def seq_high_water(self) -> dict[str, int]:
        """The highest seq each strategy consumed: its seq record.

        Every order write raises the record, and ``_ready`` backfills a store
        older than that once. So one row per strategy answers, and the read
        does not grow with the order history (#734)."""
        rows = self._execute("SELECT strategy_id, seq FROM seq_records").fetchall()
        return {strategy_id: int(seq) for strategy_id, seq in rows}

    @_member
    def checkpoint_ledger(
        self,
        *,
        account: Account,
        positions: Sequence[Position] = (),
        order: Order | None = None,
        funding_mark: tuple[str, int] | None = None,
        ts_ns: int,
    ) -> None:
        """Durably record the ledger as of ``ts_ns`` — one transaction (ADR-0043 §4).

        The order row, the position rows and the account row commit together or
        not at all: as two transactions either ordering is unsound, and on paper
        the resulting half-fill never heals, because the in-process venue holds
        no position state and this store is the ledger's sole authority.

        A write the backend refuses raises ``InvariantViolation`` — the
        transaction has already rolled back, so what the caller must not do is
        run on believing the ledger moved (ADR-0014). That translation is the
        seam's, not this method's (``_durability``): it was the one member that
        made the promise, and now every member does.
        """
        with self._transaction():
            if order is not None:
                self._write_order(order, ts_ns=ts_ns)
            self._execute(self._upserts.account, account_values(account, ts_ns=ts_ns))
            self._executemany(
                self._upserts.position,
                [position_values(position, ts_ns=ts_ns) for position in positions],
            )
            if funding_mark is not None:
                self._execute(
                    self._upserts.funding_mark, funding_mark_values(funding_mark, ts_ns=ts_ns)
                )

    @_member
    def all_positions(self) -> list[Position]:
        """Every persisted partition — the recovery mass-read (ADR-0043 §9)."""
        rows = self._execute(
            f"SELECT {POSITION_COLUMN_LIST} FROM positions ORDER BY strategy_id, symbol"
        ).fetchall()
        return [restore_position(row) for row in rows]

    @_member
    def has_orders(self) -> bool:
        """Whether any saga history exists at all — the existence question the
        startup refusal asks before ``cache.rebuild()`` (ADR-0043 §9). A store
        whose orders have all finished still has a history, so ``open_orders()``
        cannot answer it (issue #728)."""
        return self._one("SELECT 1 FROM orders LIMIT 1") is not None

    @_member
    def funding_mark(self, symbol: str) -> int | None:
        """The last funding boundary applied to ``symbol``, or ``None`` if none
        ever was — the "never accrued" state ADR-0043 §3 encodes as row absence,
        which admits any boundary since nothing has been applied to contradict
        it."""
        row = self._one(
            f"SELECT last_funding_ts_ns FROM funding_marks WHERE symbol = {self._p}", (symbol,)
        )
        return None if row is None else int(row[0])

    @_member
    def load_account(self) -> Account | None:
        """The persisted account, or ``None`` if the ledger was never opened."""
        row = self._one(f"SELECT {ACCOUNT_COLUMN_LIST} FROM account WHERE id = 1")
        return None if row is None else restore_account(row)

    @_member
    def history(self, cloid: str) -> list[tuple[OrderState, int]]:
        """The durable transition trail: one ``(state, ts_ns)`` per checkpoint.

        On the ``Store`` Protocol as the seam's audit surface: recovery rebuilds
        from the current record alone, but the engine's tests read the trail to
        assert what a saga did, so it is part of what an implementation must
        provide.
        """
        row = self._one(f"SELECT history FROM orders WHERE cloid = {self._p}", (cloid,))
        return restore_history(row[0] if row else None)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the connection, once. A file-backed store reopens on the same path."""
        self._finalizer()
