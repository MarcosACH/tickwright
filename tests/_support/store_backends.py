"""One store per backend, for the contract suite shared across both (ADR-0019).

The parity promise is that swapping the store changes durability, never
behavior, so the store contract suite takes a ``backend`` parameter and drives
the same scenario through whichever one it names. ``SQLiteStore`` is the
hermetic real thing (a temp file, so a reopen reads it back); ``PostgresStore``
runs against a real server addressed by ``STORE_POSTGRES_DSN`` and is
auto-skipped when none is reachable, so the default suite stays zero-setup.

A backend exposes ``open()`` — a fresh store over the *same* durable backing —
so a test can checkpoint, close, reopen, and prove the record survived.
"""

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from tickwright.adapters.store import SQLiteStore
from tickwright.adapters.store.postgres import PostgresStore
from tickwright.domain import Order, Store

POSTGRES_DSN_ENV = "STORE_POSTGRES_DSN"

# Every store AppConfig can select, checked against its Literal both ways in
# tests/app/test_seam_answers.py (#303).
STORE_BACKENDS = ["sqlite", "postgres"]

# Parametrization for the contract suite: the Postgres arm carries the
# ``postgres`` marker so ``-m "not postgres"`` deselects it wholesale, on top of
# the fixture's DSN-availability auto-skip.
STORE_BACKEND_PARAMS = [
    pytest.param(backend, marks=pytest.mark.postgres) if backend == "postgres" else backend
    for backend in STORE_BACKENDS
]


class SQLiteBackend:
    """A file-backed SQLite store at a fixed path — a reopen reads the same file."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def open(self) -> SQLiteStore:
        return SQLiteStore(self._path)

    def drop_column(self, table: str, column: str) -> None:
        """Age the backing file: remove a column a newer schema added, so a
        reopen sees a database written before that column existed."""
        # ``closing`` because a sqlite3 connection's own ``with`` only commits.
        with closing(sqlite3.connect(self._path)) as conn, conn:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")

    def run(self, statement: str) -> None:
        """Age the backing file by one raw statement, for a past state that no
        drop of a column can reach. Write it in SQL both backends accept."""
        with closing(sqlite3.connect(self._path)) as conn, conn:
            conn.execute(statement)

    def has_column(self, table: str, column: str) -> bool:
        """Whether the backing file's ``table`` carries ``column``, read past the store."""
        with closing(sqlite3.connect(self._path)) as conn:
            rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return any(row[1] == column for row in rows)


class PostgresBackend:
    """A Postgres store at a fixed DSN — a reopen reconnects to the same server."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    @property
    def dsn(self) -> str:
        return self._dsn

    def open(self) -> PostgresStore:
        return PostgresStore(self._dsn)

    def drop_column(self, table: str, column: str) -> None:
        """Age the database: remove a column a newer schema added, so a reopen
        sees a database written before that column existed."""
        with psycopg.connect(self._dsn, autocommit=True) as conn:
            conn.execute(
                sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                    sql.Identifier(table), sql.Identifier(column)
                )
            )

    def run(self, statement: str) -> None:
        """Age the database by one raw statement, for a past state that no drop
        of a column can reach. Write it in SQL both backends accept."""
        with psycopg.connect(self._dsn, autocommit=True) as conn:
            conn.execute(statement.encode())

    def has_column(self, table: str, column: str) -> bool:
        """Whether the database's ``table`` carries ``column``, read past the store."""
        with psycopg.connect(self._dsn, autocommit=True) as conn:
            row = conn.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = %s AND column_name = %s",
                (table, column),
            ).fetchone()
        return row is not None

    def session(self, pid: int) -> tuple[str, str]:
        """The client address and start time of server session ``pid``, read from
        a separate connection, as the operator would read them."""
        with psycopg.connect(self._dsn, autocommit=True) as conn:
            row = conn.execute(
                "SELECT client_addr, backend_start FROM pg_stat_activity WHERE pid = %s", (pid,)
            ).fetchone()
        assert row is not None, f"no server session {pid}"
        return str(row[0]), str(row[1])

    def terminate(self, pid: int) -> None:
        """End the server session ``pid``, the way the operator would."""
        with psycopg.connect(self._dsn, autocommit=True) as conn:
            conn.execute("SELECT pg_terminate_backend(%s)", (pid,))

    def reset(self) -> None:
        """Create the schema (a store's first use runs the DDL) and truncate every table,
        so each test starts from a clean, isolated slate against the shared server.

        The table list comes from the server's own catalog rather than a literal
        here. A transcribed list goes stale silently and in the one direction
        nothing catches: a table omitted from it leaks rows between Postgres
        tests without failing anything, and the always-on SQLite arm cannot
        notice, because ``conftest`` hands that arm a fresh ``tmp_path`` per test.
        So the isolation of the arm that only runs under ``-m postgres`` would
        rest on someone remembering to edit this string.

        **The fixture therefore owns the whole schema, not three named tables**,
        and ``STORE_POSTGRES_DSN`` must address a database dedicated to this
        suite — the ``docker compose up -d postgres`` service is exactly that.
        Pointed at a database holding anything else, this truncates it. That is
        the price of asking the server instead of transcribing the answer, and
        it is the cheaper side: a too-narrow list corrupts test results silently,
        while a too-wide one can only destroy data the suite was already told to
        treat as disposable.

        It truncates before the store opens too. A first use backfills from the
        rows a failed test left behind, and a malformed one would refuse the open
        and break every later test on this server (#734).
        """
        self._truncate()
        with PostgresStore(self._dsn) as store:
            store.has_orders()
        self._truncate()

    def _truncate(self) -> None:
        """Empty every table this database holds, read from its catalog."""
        with psycopg.connect(self._dsn, autocommit=True) as conn:
            tables = [
                name
                for (name,) in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
                ).fetchall()
            ]
            if tables:
                conn.execute(
                    sql.SQL("TRUNCATE {}").format(
                        sql.SQL(", ").join(sql.Identifier(name) for name in tables)
                    )
                )


def resolve_backend(name: str, sqlite_path: Path) -> SQLiteBackend | PostgresBackend:
    """The backend named ``name``, or a ``pytest.skip`` when Postgres is unavailable.

    ``sqlite`` is always available. ``postgres`` needs a reachable server: with no
    ``STORE_POSTGRES_DSN`` the arm skips (default zero-setup path); with one set
    but unreachable it skips with the connection error, never a hard failure.
    """
    match name:
        case "sqlite":
            return SQLiteBackend(sqlite_path)
        case "postgres":
            dsn = os.environ.get(POSTGRES_DSN_ENV)
            if not dsn:
                pytest.skip(f"no {POSTGRES_DSN_ENV}: Postgres store contract skipped")
            backend = PostgresBackend(dsn)
            try:
                backend.reset()
            except psycopg.OperationalError as exc:
                pytest.skip(f"{POSTGRES_DSN_ENV} set but Postgres unreachable: {exc}")
            return backend
        case unknown:
            raise ValueError(f"unknown store backend {unknown!r}")


def all_orders(store: Store) -> list[Order]:
    """Every saga ``store`` holds, finished ones included.

    The engine never reads the whole history, so this is not a ``Store`` member
    (issue #728). Both real backends still have it, for tests like these."""
    assert isinstance(store, SQLiteStore | PostgresStore), type(store)
    return store.all_orders()
