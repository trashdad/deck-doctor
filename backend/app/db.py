"""Postgres access for the deckdoctor database (psycopg2, pooled).

The whole app — the read-only analytical tables and the read-write userdecks —
lives in one Postgres database (DATABASE_URL, default localhost/deckdoctor). The
analytical tables are loaded from the offline SQLite build artifacts by
scoring/load_to_postgres.py; userdecks is owned by app/decks.py.

A single ThreadedConnectionPool backs everything: FastAPI's sync endpoints run in
a threadpool, so connections are borrowed per call and returned. JSON-ish columns
are stored as TEXT (not jsonb) so existing json.loads(...) call-sites are unchanged.
"""

from __future__ import annotations

import contextlib
import threading

import psycopg2
from psycopg2 import pool as _pgpool

from . import config

_POOL: _pgpool.ThreadedConnectionPool | None = None
_LOCK = threading.Lock()


# psycopg2's putconn() CLOSES a returned connection when more than `minconn` are already idle,
# so minconn=1 meant every concurrent request opened (and dropped) a fresh Postgres session
# per query. Keep a warm floor sized for the typical page load (3+ parallel requests).
def init_pool(minconn: int = 8, maxconn: int = 16) -> _pgpool.ThreadedConnectionPool:
    global _POOL
    if _POOL is None:
        with _LOCK:
            if _POOL is None:
                _POOL = _pgpool.ThreadedConnectionPool(
                    minconn, maxconn, dsn=config.DATABASE_URL)
    return _POOL


def reset_pool() -> None:
    """Drop the pool (used by /admin/reload so the next request reconnects)."""
    global _POOL
    with _LOCK:
        if _POOL is not None:
            try:
                _POOL.closeall()
            except Exception:  # noqa: BLE001
                pass
            _POOL = None


@contextlib.contextmanager
def connection():
    pool = init_pool()
    conn = pool.getconn()
    try:
        yield conn
    finally:
        # reset_pool() may have closed the pool, and with it this connection, since. What
        # the caller committed is saved, so giving the connection back must not raise.
        try:
            pool.putconn(conn)
        except _pgpool.PoolError:
            if not pool.closed:
                raise


@contextlib.contextmanager
def cursor(commit: bool = False):
    """Borrow a cursor. Rolls back on error (so the connection is reusable),
    commits on success when commit=True."""
    with connection() as conn:
        cur = conn.cursor()
        try:
            yield cur
            if commit:
                conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()


def query(sql: str, params: tuple = ()) -> list[tuple]:
    """Run a read query, returning all rows. A database error RAISES (psycopg2.Error),
    after cursor() rolled the connection back so it stays usable. It used to answer []:
    a busy or broken database then gave weaker suggestions with no sign of it, and a
    Store built during an outage kept empty tables until a restart. A caller whose table
    may be absent asks first (has_table / has_column); the API turns an error into a 503
    (main.py)."""
    with cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def has_column(table: str, column: str) -> bool:
    """True when the table an unqualified `table` resolves to (the first on search_path,
    as `SELECT ... FROM table` finds it: pg_table_is_visible) has `column`; False when
    either is missing. Only relations one can select from count (tables, partitioned
    tables, views, materialized views, foreign tables): pg_class also lists indexes and
    composite types with columns. Unlike query(), an error (no connection, ...) raises: a
    loader that picks its SQL by this answer must not take "could not ask" for "absent"."""
    with cursor() as cur:
        cur.execute(
            "SELECT 1 FROM pg_catalog.pg_attribute a "
            "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
            "WHERE c.relname = %s AND pg_catalog.pg_table_is_visible(c.oid) "
            "AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
            "AND a.attname = %s AND a.attnum > 0 AND NOT a.attisdropped",
            (table, column))
        return cur.fetchone() is not None


def has_table(table: str, *columns: str) -> bool:
    """True when `table` exists with every one of `columns` (at least one): the way a
    loader says its table may be absent. Built on has_column, so it raises when it cannot
    ask, and the eval's stand-in for has_column (tools/eval/evaldb.py) answers it too."""
    if not columns:
        raise ValueError("has_table needs at least one column to look for")
    return all(has_column(table, c) for c in columns)


def query_one(sql: str, params: tuple = ()) -> tuple | None:
    rows = query(sql, params)
    return rows[0] if rows else None
