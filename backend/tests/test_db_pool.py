"""Regression: psycopg2 closes returned connections beyond `minconn` idle ones, so a tiny floor
made concurrent requests open a new Postgres session per query (4 parallel /deck/recommend
calls took 35 s and opened ~880 sessions in a real-backend run, 2026-11-24)."""
import inspect
import threading
import time

import pytest

from app import db


def test_default_pool_keeps_a_warm_floor():
    assert inspect.signature(db.init_pool).parameters["minconn"].default >= 4


def test_concurrent_queries_reuse_connections():
    db.reset_pool()
    pool = db.init_pool()
    seen = set()

    def work():
        for _ in range(20):
            with db.cursor() as cur:
                cur.execute("select pg_backend_pid()")
                seen.add(cur.fetchone()[0])

    threads = [threading.Thread(target=work) for _ in range(6)]
    t0 = time.time()
    [t.start() for t in threads]
    [t.join() for t in threads]
    # 6 workers can never need more than 6 sessions if returned connections are kept.
    assert len(seen) <= 8, f"{len(seen)} distinct sessions for 6 threads: pool is churning"
    assert time.time() - t0 < 10
    assert pool.minconn >= 4


def test_a_pool_closed_after_the_commit_does_not_turn_the_save_into_an_error():
    """/admin/reload closes the pool. A save that had just committed then answered 503,
    "nothing was loaded or saved" (Neon's review of b32f148): giving the connection back to
    the closed pool raised."""
    with db.connection() as conn:
        conn.commit()
        db.reset_pool()
    assert conn.closed
    with db.connection() as conn:                       # the next request gets a new pool
        cur = conn.cursor()
        cur.execute("select 1")
        assert cur.fetchone() == (1,)
    with pytest.raises(ZeroDivisionError):              # an error of the caller's own stays
        with db.connection():
            db.reset_pool()
            raise ZeroDivisionError


def test_a_connection_the_open_pool_does_not_know_is_still_an_error():
    """Only a closed pool is forgiven: anything else psycopg2 says about it is a bug here."""
    from psycopg2 import pool as pgpool
    with pytest.raises(pgpool.PoolError, match="unkeyed"):
        with db.connection() as conn:
            db.init_pool().putconn(conn)                # given back twice
