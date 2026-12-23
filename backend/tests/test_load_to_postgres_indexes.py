"""tools/load_to_postgres.py index step: one failure must not roll back the others,
absent tables/columns are skipped, real failures are reported (-> exit 1), ANALYZE runs.
Runs in a throwaway schema of the *_test database."""

import importlib.util
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg2  # noqa: E402
import pytest  # noqa: E402

from app import config  # noqa: E402
from tests.conftest import assert_safe_destructive_db  # noqa: E402

SCHEMA = "v1loader_fx"
_PATH = Path(__file__).resolve().parents[2] / "tools" / "load_to_postgres.py"


def _loader():
    spec = importlib.util.spec_from_file_location("load_to_postgres_under_test", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def conn():
    assert_safe_destructive_db()
    admin = psycopg2.connect(config.DATABASE_URL)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        cur.execute(f"CREATE SCHEMA {SCHEMA}")
        cur.execute(f"CREATE TABLE {SCHEMA}.corpus_decks (deck_id TEXT, commander TEXT)")
        cur.execute(f"CREATE TABLE {SCHEMA}.corpus_deck_cards (deck_id TEXT, card_name TEXT)")
    c = psycopg2.connect(config.DATABASE_URL, options=f"-c search_path={SCHEMA}")
    yield c
    c.close()
    with admin.cursor() as cur:
        cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
    admin.close()


def _indexes(c) -> set[str]:
    with c.cursor() as cur:
        cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname = %s", (SCHEMA,))
        return {r[0] for r in cur.fetchall()}


def test_failure_keeps_earlier_indexes_and_is_reported(conn):
    lp = _loader()
    stmts = [
        "CREATE INDEX IF NOT EXISTS idx_a ON corpus_decks(deck_id)",
        "CREATE INDEX IF NOT EXISTS idx_bad ON corpus_decks(deck_id) WHERE no_such_fn(deck_id)",
        "CREATE INDEX IF NOT EXISTS idx_date ON corpus_decks(deck_date)",     # column absent
        "CREATE INDEX IF NOT EXISTS idx_x ON no_such_table(a)",               # table absent
        "CREATE INDEX IF NOT EXISTS idx_b ON corpus_deck_cards(deck_id)",
    ]
    failed = lp.create_indexes(conn, stmts)
    assert failed == [stmts[1]]
    assert {"idx_a", "idx_b"} <= _indexes(conn) and "idx_bad" not in _indexes(conn)


def test_real_index_list_and_analyze(conn):
    lp = _loader()
    assert "CREATE INDEX IF NOT EXISTS idx_corpus_deck_cards_deck ON corpus_deck_cards(deck_id)" \
        in lp.INDEXES
    assert lp.create_indexes(conn) == []          # every other table is absent -> skipped
    assert {"idx_corpus_decks_id", "idx_corpus_deck_cards_deck",
            "idx_corpus_decks_cmd"} <= _indexes(conn)
    lp.analyze_tables(conn, ["corpus_decks", "corpus_deck_cards"])
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM pg_stat_user_tables WHERE schemaname = %s "
                    "AND last_analyze IS NOT NULL", (SCHEMA,))
        assert cur.fetchone()[0] == 2


def test_a_column_list_and_include_are_checked_like_one_column(conn):
    """A composite or covering index is skipped when its table or any column is absent,
    and created when all are there (the old pattern only understood `ON t(col)`)."""
    lp = _loader()
    with conn.cursor() as cur:
        cur.execute("CREATE TABLE pairs_fx (a TEXT, b TEXT, lift DOUBLE PRECISION)")
    stmts = [
        "CREATE INDEX IF NOT EXISTS idx_x2 ON no_such_table(a, lift) INCLUDE (b)",
        "CREATE INDEX IF NOT EXISTS idx_c2 ON pairs_fx(a, no_such_col) INCLUDE (b)",
        "CREATE INDEX IF NOT EXISTS idx_i2 ON pairs_fx(a, lift) INCLUDE (no_such_col)",
        "CREATE INDEX IF NOT EXISTS idx_ok2 ON pairs_fx(a, lift DESC) INCLUDE (b)",
    ]
    assert lp.create_indexes(conn, stmts) == []
    assert {"idx_x2", "idx_c2", "idx_i2"}.isdisjoint(_indexes(conn))
    assert "idx_ok2" in _indexes(conn)


def test_cooccurrence_indexes_serve_the_store_reads(conn, monkeypatch):
    """Plan F6: the loader's own indexes, then its VACUUM ANALYZE, serve the Store's deck
    aggregate (an index scan on the a side, which reads the heap; an index-only scan with
    no heap fetches on the b side) and the per-card top K as a backward index scan. Seq and bitmap scans are switched off so the planner shows
    whether the indexes CAN serve the reads; a tiny table would otherwise be scanned."""
    from app import db
    from app.store import Store
    from app.suggest import LIFT_K, LIFT_NORM_CAP

    lp = _loader()
    with conn.cursor() as cur:
        cur.execute("CREATE TABLE card_cooccurrence (a TEXT, b TEXT, co_count BIGINT, "
                    "lift DOUBLE PRECISION, jaccard DOUBLE PRECISION, support BIGINT)")
        cur.execute("INSERT INTO card_cooccurrence SELECT 'c' || i, 'c' || j, 20, "
                    "1 + ((i * 7 + j) % 13) / 4.0, 0.1, 20 FROM generate_series(1, 60) i, "
                    "generate_series(1, 60) j WHERE 'c' || i < 'c' || j")
    conn.commit()
    assert lp.create_indexes(conn) == []
    assert {"idx_cooc_a_lift", "idx_cooc_b_lift"} <= _indexes(conn)
    lp.analyze_tables(conn, ["card_cooccurrence"])

    seen = []
    monkeypatch.setattr(db, "query", lambda sql, params=(): seen.append((sql, params)) or [])
    store = Store.__new__(Store)
    store.cooccurrence_totals(["c1", "c2", "c3"], LIFT_K, LIFT_NORM_CAP)
    store.cooccurrence_neighbors("c1", 30)

    def plan(sql, params):
        with conn.cursor() as cur:
            cur.execute("SET enable_seqscan = off")
            cur.execute("SET enable_bitmapscan = off")
            cur.execute("EXPLAIN (ANALYZE, COSTS OFF) " + sql, params)
            return "\n".join(r[0] for r in cur.fetchall())

    totals = plan(*seen[0])
    # The a side reads the heap, which is loaded in (a, b) order (no INCLUDE: review D).
    assert "Index Scan using idx_cooc_a_lift" in totals, totals
    assert "Index Only Scan using idx_cooc_b_lift" in totals, totals
    assert totals.count("Heap Fetches: 0") == 1, totals
    for sql_params, index in ((seen[1], "idx_cooc_a_lift"), (seen[2], "idx_cooc_b_lift")):
        top_k = plan(*sql_params)
        assert f"Index Scan Backward using {index}" in top_k, top_k
        assert "Sort" not in top_k, top_k
    conn.rollback()


def test_a_partial_reload_retires_the_old_cooccurrence_indexes_and_vacuums(conn):
    """Review D: a run whose --data dir has no scores.sqlite does not reload
    card_cooccurrence, but create_indexes still gives it the new indexes. The old
    single-column ones go, and the table is VACUUMed for its index-only scans."""
    lp = _loader()
    with conn.cursor() as cur:
        cur.execute("CREATE TABLE card_cooccurrence (a TEXT, b TEXT, co_count BIGINT, "
                    "lift DOUBLE PRECISION, jaccard DOUBLE PRECISION, support BIGINT)")
        cur.execute("CREATE INDEX idx_cooc_a ON card_cooccurrence(a)")
        cur.execute("CREATE INDEX idx_cooc_b ON card_cooccurrence(b)")
    conn.commit()
    assert lp.create_indexes(conn) == []
    assert lp.drop_retired_indexes(conn) == ["idx_cooc_a", "idx_cooc_b"]
    have = _indexes(conn)
    assert {"idx_cooc_a_lift", "idx_cooc_b_lift"} <= have
    assert {"idx_cooc_a", "idx_cooc_b"}.isdisjoint(have)
    assert lp.drop_retired_indexes(conn) == []
    tables = lp.tables_to_analyze(conn, ["corpus_decks"])
    assert tables == ["corpus_decks", "card_cooccurrence"]
    lp.analyze_tables(conn, tables)
    with conn.cursor() as cur:
        cur.execute("SELECT last_vacuum IS NOT NULL FROM pg_stat_user_tables "
                    "WHERE schemaname = %s AND relname = 'card_cooccurrence'", (SCHEMA,))
        assert cur.fetchone()[0] is True


def test_an_old_index_stays_when_its_replacement_could_not_be_made(conn):
    lp = _loader()
    with conn.cursor() as cur:                 # an old schema: no lift column
        cur.execute("CREATE TABLE card_cooccurrence (a TEXT, b TEXT)")
        cur.execute("CREATE INDEX idx_cooc_a ON card_cooccurrence(a)")
    conn.commit()
    assert lp.create_indexes(conn) == []       # idx_cooc_*_lift skipped: lift absent
    assert lp.drop_retired_indexes(conn) == []
    assert "idx_cooc_a" in _indexes(conn)


def test_the_similar_deck_index_survives_the_way_through_postgres(conn, tmp_path):
    """Packed bytes: BLOB in the scores file, BYTEA in Postgres, the same arrays in the Store."""
    import sqlite3

    from app.similar import SimilarDecks
    from tests.test_similar_decks import c, table
    rows = table([("cmdA", c((0, 60))), ("cmdA", c((30, 90)))])
    scores = sqlite3.connect(tmp_path / "scores.sqlite")
    scores.execute("CREATE TABLE similar_deck_index (name TEXT PRIMARY KEY, dtype TEXT, data BLOB)")
    scores.executemany("INSERT INTO similar_deck_index VALUES (?,?,?)", rows)
    scores.commit()
    with conn.cursor() as cur:
        assert _loader().load_table(scores.cursor(), cur, "scores", "similar_deck_index") == 8
        cur.execute("SELECT name, dtype, data FROM similar_deck_index")
        got = cur.fetchall()
    assert {n: (t, bytes(d)) for n, t, d in got} == {n: (t, bytes(d)) for n, t, d in rows}
    index = SimilarDecks(got)
    assert len(index) == 6 and index.cards_of(0) == set(c((0, 60)))
