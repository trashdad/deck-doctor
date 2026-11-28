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
