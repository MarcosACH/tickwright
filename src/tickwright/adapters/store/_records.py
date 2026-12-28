"""Shared row shape for the ``Store`` adapters (ADR-0019).

This module owns the columns, their encoding and the upserts. So the two
backends cannot drift on what a row is or how it is written.

Money is written ``str(value)`` and read ``Decimal(text)``. That keeps the exact
representation: trailing zeros, ``-0`` and exponent forms (ADR-0043 §7).
"""

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from tickwright.domain import (
    UNATTRIBUTED,
    Account,
    Order,
    OrderState,
    OrderType,
    Position,
    Side,
    TimeInForce,
)

_ZERO = Decimal("0")

# The saga columns, in write order. ``history`` (ADR-0008) must stay last:
# ``READ_COLUMNS`` drops it, because recovery does not read it.
RECORD_COLUMNS: tuple[str, ...] = (
    "cloid",
    "strategy_id",
    "signal_id",
    "symbol",
    "side",
    "quantity",
    "order_type",
    "state",
    "cum_qty",
    "venue_oid",
    "acked_ts_ns",
    "created_ts_ns",
    "reason",
    "cancel_requested",
    "cancel_requested_ts",
    "cancel_signal_id",
    "split_basis",
    "price",
    "time_in_force",
    "post_only",
    "reduce_only",
    "applied_event_ids",
    "history",
)

RECORD_KEY_COLUMNS: tuple[str, ...] = ("cloid",)

# What an upsert may move: every column but the key.
RECORD_UPDATE_COLUMNS: tuple[str, ...] = tuple(
    column for column in RECORD_COLUMNS if column not in RECORD_KEY_COLUMNS
)

# What a read selects to rebuild an ``Order``: every column but ``history``.
READ_COLUMNS: tuple[str, ...] = RECORD_COLUMNS[:-1]

READ_COLUMN_LIST = ", ".join(READ_COLUMNS)


def record_values(order: Order, *, history: Sequence[Any]) -> tuple[Any, ...]:
    """The full write tuple for ``order``, in ``RECORD_COLUMNS`` order.

    Decimals and enums become text. The dedup set and ``history`` become JSON.
    """
    return (
        order.cloid,
        order.strategy_id,
        order.signal_id,
        order.symbol,
        order.side.value,
        str(order.quantity),
        order.order_type.value,
        order.state.value,
        str(order.cum_qty),
        order.venue_oid,
        order.acked_ts_ns,
        order.created_ts_ns,
        order.reason,
        order.cancel_requested,
        order.cancel_requested_ts,
        order.cancel_signal_id,
        _encode_split_basis(order.split_basis),
        str(order.price) if order.price is not None else None,
        order.time_in_force.value if order.time_in_force is not None else None,
        order.post_only,
        order.reduce_only,
        json.dumps(sorted(order.applied_event_ids)),
        json.dumps(list(history)),
    )


def _encode_split_basis(basis: tuple[tuple[str, Decimal], ...] | None) -> str | None:
    # Sizes as text, so the exact representation survives.
    if basis is None:
        return None
    return json.dumps([[owner, str(size)] for owner, size in basis])


def _decode_split_basis(text: str | None) -> tuple[tuple[str, Decimal], ...] | None:
    if text is None:
        return None
    return tuple((owner, Decimal(size)) for owner, size in json.loads(text))


def next_history(existing_json: str | None, state: OrderState, ts_ns: int) -> list[list[Any]]:
    """The transition trail with ``(state, ts_ns)`` appended (ADR-0008)."""
    history: list[list[Any]] = json.loads(existing_json) if existing_json else []
    history.append([state.value, ts_ns])
    return history


def restore_order(row: Sequence[Any]) -> Order:
    """One saga row, in ``READ_COLUMNS`` order, back into an ``Order``.

    Flags go through ``bool``, because SQLite stores them as integers and
    Postgres as booleans.
    """
    column = dict(zip(READ_COLUMNS, row, strict=True))
    return Order.restore(
        cloid=column["cloid"],
        strategy_id=column["strategy_id"],
        signal_id=column["signal_id"],
        symbol=column["symbol"],
        side=Side(column["side"]),
        quantity=Decimal(column["quantity"]),
        order_type=OrderType(column["order_type"]),
        state=OrderState(column["state"]),
        cum_qty=Decimal(column["cum_qty"]),
        venue_oid=column["venue_oid"],
        acked_ts_ns=column["acked_ts_ns"],
        created_ts_ns=column["created_ts_ns"],
        reason=column["reason"],
        cancel_requested=bool(column["cancel_requested"]),
        cancel_requested_ts=column["cancel_requested_ts"],
        cancel_signal_id=column["cancel_signal_id"],
        applied_event_ids=json.loads(column["applied_event_ids"]),
        split_basis=_decode_split_basis(column["split_basis"]),
        price=Decimal(column["price"]) if column["price"] is not None else None,
        time_in_force=(
            TimeInForce(column["time_in_force"]) if column["time_in_force"] is not None else None
        ),
        post_only=bool(column["post_only"]),
        reduce_only=bool(column["reduce_only"]),
    )


def restore_history(history_json: str | None) -> list[tuple[OrderState, int]]:
    """The durable ``(state, ts_ns)`` trail, decoded."""
    if not history_json:
        return []
    return [(OrderState(state), ts_ns) for state, ts_ns in json.loads(history_json)]


def acked_ts_from_history(history_json: str | None) -> int | None:
    """The first ``LIVE`` checkpoint's time, or ``None`` if the history has none.

    Backfills ``acked_ts_ns`` on a database older than the column (ADR-0011).
    The checkpoint follows the ack on the same clock, and the gap is well inside
    the skew allowance of the fill-history read. Left at ``None``, that read has
    no start time, and on an active account it can miss the fill.
    """
    for state, ts_ns in restore_history(history_json):
        if state is OrderState.LIVE:
            return ts_ns
    return None


def created_ts_from_history(history_json: str | None) -> int | None:
    """The first checkpoint's time, or ``None`` for a row with no history.

    Backfills ``created_ts_ns`` on a database older than the column (ADR-0011).
    The first checkpoint follows creation on the same clock, within the write
    latency. Left at ``None``, a saga with no oid would take any record the venue
    holds under its cloid. That record can be from an earlier life of the account.
    """
    history = restore_history(history_json)
    return history[0][1] if history else None


def no_split_basis(history_json: str | None) -> None:
    """Always ``None``. No order written before the column existed was a flatten order."""
    return None


def no_order_terms(history_json: str | None) -> None:
    """Always ``None``. The history holds no order terms.

    So an old row has no price. Paper leaves it out of the book it rebuilds, and
    reconcile ghosts it (ADR-0012).
    """
    return None


# ``orders`` columns that an older database may lack, each with the function that
# fills it from a row's history. ``CREATE TABLE IF NOT EXISTS`` never changes an
# existing table, so the store adds and backfills them on first use. Open sagas
# then survive the upgrade. Each column must also be in every backend's DDL.
ADDED_ORDER_COLUMNS: Mapping[str, Callable[[str | None], int | None]] = MappingProxyType(
    {
        "acked_ts_ns": acked_ts_from_history,
        "created_ts_ns": created_ts_from_history,
        "split_basis": no_split_basis,
        "price": no_order_terms,
        "time_in_force": no_order_terms,
        "post_only": no_order_terms,
        "reduce_only": no_order_terms,
    }
)


# The account row, in write order. ``account_id``, ``genesis_collateral`` and
# ``genesis_ts_ns`` are written once, with the row, and never updated
# (ADR-0043 §3).
ACCOUNT_COLUMNS: tuple[str, ...] = (
    "account_id",
    "genesis_collateral",
    "genesis_ts_ns",
    "cash",
    "ts_ns",
)

ACCOUNT_COLUMN_LIST = ", ".join(ACCOUNT_COLUMNS)

# ``CHECK (id = 1)`` keeps the account to one row, so the SQL writes ``id`` as a
# literal and no caller supplies it.
ACCOUNT_KEY_COLUMNS: tuple[str, ...] = ("id",)

# What an upsert may move: everything but the key and the write-once columns.
ACCOUNT_UPDATE_COLUMNS: tuple[str, ...] = ("cash", "ts_ns")


def account_values(account: Account, *, ts_ns: int) -> tuple[Any, ...]:
    """The account write tuple, in ``ACCOUNT_COLUMNS`` order."""
    return (
        account.account_id,
        str(account.genesis_collateral),
        account.genesis_ts_ns,
        str(account.cash),
        ts_ns,
    )


# The position columns, in write order. On disk ``strategy_id: None`` is the
# ``UNATTRIBUTED`` literal, never ``NULL``. SQLite would insert a new row on each
# upsert of a ``NULL`` key, and sums would count them all (ADR-0043 §2).
POSITION_COLUMNS: tuple[str, ...] = (
    "strategy_id",
    "symbol",
    "signed_size",
    "entry_price",
    "realized_pnl",
    "fees",
    "funding",
    "isolated_collateral",
    "ts_ns",
)

POSITION_COLUMN_LIST = ", ".join(POSITION_COLUMNS)

POSITION_KEY_COLUMNS: tuple[str, ...] = ("strategy_id", "symbol")

# What an upsert may move: every column but the key.
POSITION_UPDATE_COLUMNS: tuple[str, ...] = tuple(
    column for column in POSITION_COLUMNS if column not in POSITION_KEY_COLUMNS
)


def position_values(position: Position, *, ts_ns: int) -> tuple[Any, ...]:
    """The position write tuple, in ``POSITION_COLUMNS`` order.

    ``entry_price`` is ``NULL`` on a flat row, because ``0`` would look like a
    real price (ADR-0043 §3).

    ``isolated_collateral`` is ``NULL`` when the venue has not posted the bucket
    yet. A restart must read that as unknown, not as a real ``0`` (ADR-0043 §3).
    A cross row writes ``0``. Its mode comes from config, not from the row.
    """
    return (
        UNATTRIBUTED if position.strategy_id is None else position.strategy_id,
        position.symbol,
        str(position.signed_size),
        None if position.is_flat else str(position.entry_price),
        str(position.realized_pnl),
        str(position.fees),
        str(position.funding),
        None if position.isolated_collateral is None else str(position.isolated_collateral),
        ts_ns,
    )


def restore_position(row: Sequence[Any]) -> Position:
    """One position row, in ``POSITION_COLUMNS`` order, back into a ``Position``.

    A ``NULL`` ``entry_price`` restores to ``0``, which is what a flat position
    reads (ADR-0041 §3). A ``NULL`` ``isolated_collateral`` stays ``None``, because
    no other field can say the bucket is unknown.
    """
    return Position(
        strategy_id=None if row[0] == UNATTRIBUTED else row[0],
        symbol=row[1],
        signed_size=Decimal(row[2]),
        entry_price=_ZERO if row[3] is None else Decimal(row[3]),
        realized_pnl=Decimal(row[4]),
        fees=Decimal(row[5]),
        funding=Decimal(row[6]),
        isolated_collateral=None if row[7] is None else Decimal(row[7]),
    )


# The funding watermark row (ADR-0043 §5.2).
FUNDING_MARK_COLUMNS: tuple[str, ...] = ("symbol", "last_funding_ts_ns", "ts_ns")

FUNDING_MARK_KEY_COLUMNS: tuple[str, ...] = ("symbol",)

FUNDING_MARK_UPDATE_COLUMNS: tuple[str, ...] = ("last_funding_ts_ns", "ts_ns")


def funding_mark_values(funding_mark: tuple[str, int], *, ts_ns: int) -> tuple[Any, ...]:
    """The watermark write tuple, in ``FUNDING_MARK_COLUMNS`` order."""
    symbol, boundary_ts_ns = funding_mark
    return (symbol, boundary_ts_ns, ts_ns)


def restore_account(row: Sequence[Any]) -> Account:
    """One account row, in ``ACCOUNT_COLUMNS`` order, back into an ``Account``."""
    return Account.restore(
        account_id=row[0],
        genesis_collateral=Decimal(row[1]),
        genesis_ts_ns=row[2],
        cash=Decimal(row[3]),
    )


# The strategy snapshot row (ADR-0016): opaque bytes per strategy, latest wins.
SNAPSHOT_COLUMNS: tuple[str, ...] = ("strategy_id", "data", "ts_ns")

SNAPSHOT_KEY_COLUMNS: tuple[str, ...] = ("strategy_id",)

SNAPSHOT_UPDATE_COLUMNS: tuple[str, ...] = ("data", "ts_ns")

# The kill-switch row (ADR-0026). One row, with a literal ``id`` like the account.
KILL_SWITCH_COLUMNS: tuple[str, ...] = ("tripped", "reason", "ts_ns")

KILL_SWITCH_KEY_COLUMNS: tuple[str, ...] = ("id",)

KILL_SWITCH_UPDATE_COLUMNS: tuple[str, ...] = KILL_SWITCH_COLUMNS


_NO_LITERALS: Mapping[str, str] = MappingProxyType({})


def _upsert(
    *,
    table: str,
    columns: Sequence[str],
    key_columns: Sequence[str],
    update_columns: Sequence[str],
    placeholder: str,
    literals: Mapping[str, str] = _NO_LITERALS,
) -> str:
    """One ``INSERT … ON CONFLICT … DO UPDATE``, in the caller's dialect.

    ``columns`` are the parameterized columns, in write-tuple order. ``literals``
    are columns written as SQL literals, such as ``id = 1``. ``update_columns`` is
    what a collision may move. Leaving a column out makes it write-once.
    """
    return (
        f"INSERT INTO {table} ({', '.join((*literals, *columns))}) "
        f"VALUES ({', '.join((*literals.values(), *([placeholder] * len(columns))))}) "
        f"ON CONFLICT ({', '.join(key_columns)}) DO UPDATE SET "
        + ", ".join(f"{column} = EXCLUDED.{column}" for column in update_columns)
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class Upserts:
    """The store's row upserts, rendered for one backend's dialect.

    The seq record is not here. Its write only ever raises the stored seq, and
    it lives in ``_sql.py`` (``_raise_seq``).
    """

    order: str
    account: str
    position: str
    funding_mark: str
    snapshot: str
    kill_switch: str


def upserts_for(placeholder: str) -> Upserts:
    """The ``Upserts`` statements, with ``placeholder`` (``?`` or ``%s``) as the marker."""
    return Upserts(
        order=_upsert(
            table="orders",
            columns=RECORD_COLUMNS,
            key_columns=RECORD_KEY_COLUMNS,
            update_columns=RECORD_UPDATE_COLUMNS,
            placeholder=placeholder,
        ),
        account=_upsert(
            table="account",
            columns=ACCOUNT_COLUMNS,
            key_columns=ACCOUNT_KEY_COLUMNS,
            update_columns=ACCOUNT_UPDATE_COLUMNS,
            placeholder=placeholder,
            literals={"id": "1"},
        ),
        position=_upsert(
            table="positions",
            columns=POSITION_COLUMNS,
            key_columns=POSITION_KEY_COLUMNS,
            update_columns=POSITION_UPDATE_COLUMNS,
            placeholder=placeholder,
        ),
        funding_mark=_upsert(
            table="funding_marks",
            columns=FUNDING_MARK_COLUMNS,
            key_columns=FUNDING_MARK_KEY_COLUMNS,
            update_columns=FUNDING_MARK_UPDATE_COLUMNS,
            placeholder=placeholder,
        ),
        snapshot=_upsert(
            table="strategy_snapshots",
            columns=SNAPSHOT_COLUMNS,
            key_columns=SNAPSHOT_KEY_COLUMNS,
            update_columns=SNAPSHOT_UPDATE_COLUMNS,
            placeholder=placeholder,
        ),
        kill_switch=_upsert(
            table="kill_switch",
            columns=KILL_SWITCH_COLUMNS,
            key_columns=KILL_SWITCH_KEY_COLUMNS,
            update_columns=KILL_SWITCH_UPDATE_COLUMNS,
            placeholder=placeholder,
            literals={"id": "1"},
        ),
    )
