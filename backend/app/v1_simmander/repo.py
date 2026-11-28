"""Read-only Postgres access for the serving API.

Every statement runs inside its own `SET TRANSACTION READ ONLY` transaction that
is always rolled back, so even a buggy query here cannot write: Postgres itself
refuses (ReadOnlySqlTransaction). All user input travels as bound parameters;
the only SQL text that varies is chosen from fixed, code-defined column lists.
"""

from __future__ import annotations

import contextlib
from typing import Callable, Iterator

from .. import db
from . import settings

ConnectFn = Callable[[], "contextlib.AbstractContextManager"]


class Repo:
    def __init__(self, connect: ConnectFn | None = None, schema: str | None = None,
                 statement_timeout_ms: int | None = None):
        self._connect = connect or db.connection
        self._schema = schema
        self._timeout = statement_timeout_ms

    @contextlib.contextmanager
    def cursor(self) -> Iterator:
        with self._connect() as conn:
            conn.rollback()                       # never inherit a pooled open txn
            cur = conn.cursor()
            try:
                cur.execute("SET TRANSACTION READ ONLY")
                timeout = (settings.statement_timeout_ms() if self._timeout is None
                           else self._timeout)
                cur.execute("SELECT set_config('statement_timeout', %s, true)", (str(timeout),))
                if self._schema:
                    cur.execute("SELECT set_config('search_path', %s, true)", (self._schema,))
                yield cur
            finally:
                cur.close()
                conn.rollback()

    @contextlib.contextmanager
    def snapshot(self) -> Iterator:
        """A raw connection inside ONE repeatable-read, read-only transaction (the
        decklists export: COUNT(*) and the streamed rows see the same snapshot)."""
        with self._connect() as conn:
            conn.rollback()
            cur = conn.cursor()
            try:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                timeout = (settings.statement_timeout_ms() if self._timeout is None
                           else self._timeout)
                cur.execute("SELECT set_config('statement_timeout', %s, true)", (str(timeout),))
                if self._schema:
                    cur.execute("SELECT set_config('search_path', %s, true)", (self._schema,))
                cur.close()
                yield conn
            finally:
                conn.rollback()

    def rows(self, sql: str, params: tuple | dict = ()) -> list[tuple]:
        with self.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def one(self, sql: str, params: tuple | dict = ()) -> tuple | None:
        r = self.rows(sql, params)
        return r[0] if r else None

    def columns(self, table: str) -> set[str]:
        """Column names of `table` in the active schema; empty set = table absent."""
        return {r[0] for r in self.rows(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s", (table,))}

    def table_oids(self, tables: list[str]) -> tuple:
        """Identity of the named tables (changes when load_to_postgres recreates one)."""
        return tuple(self.one(
            "SELECT " + ", ".join("to_regclass(%s)::oid" for _ in tables), tuple(tables)) or ())
