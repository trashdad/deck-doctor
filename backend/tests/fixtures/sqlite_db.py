"""Point app.db at one SQLite connection for a test, as the offline eval does.

SQLite raises on a missing table or column, where the Postgres `db.query` returns [];
so a Store loader that works here does not depend on swallowed errors."""

from __future__ import annotations

import sqlite3

from app import db


def use_sqlite(monkeypatch, con: sqlite3.Connection) -> None:
    """`db.query` and `db.has_column` read `con` until the test (or context) ends."""
    monkeypatch.setattr(db, "query", lambda sql, params=(): con.execute(sql, params).fetchall())
    monkeypatch.setattr(db, "has_column", lambda table, column: any(
        row[0] == column for row in con.execute("SELECT name FROM pragma_table_info(?)",
                                                (table,))))
