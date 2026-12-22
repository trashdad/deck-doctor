"""Load the offline SQLite build artifacts into the deckdoctor Postgres database.

The scoring/ pipeline + the scrapers emit SQLite files (data/*.sqlite) as the
deterministic, stdlib-only build output. This step mirrors those tables into
Postgres — which is what the running app actually reads. Run it after a rebuild
(or after rsyncing fresh artifacts onto a box):

    python tools/load_to_postgres.py
    python tools/load_to_postgres.py --database-url postgresql://user:pw@host/deckdoctor

Idempotent: each analytical table is dropped, recreated, and reloaded. JSON-ish
columns stay TEXT so the backend's json.loads(...) call-sites are unchanged. The
corpus decks/deck_cards tables are renamed corpus_decks/corpus_deck_cards so they
don't collide with the read-write userdecks tables (decks/deck_cards) that live in
the same database and are owned by backend/app/decks.py — which this never touches.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from pathlib import Path

import psycopg2
from psycopg2.extras import execute_values

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

# store label -> sqlite file. Every user table in each file is loaded.
STORES = {
    "scores": DATA / "scores.sqlite",
    "edhrec": DATA / "edhrec.sqlite",
    "decks": DATA / "decks.sqlite",
    "spellbook": DATA / "spellbook.sqlite",
}

# (store, sqlite_table) -> postgres table name, to dodge the userdecks collision.
RENAME = {
    ("decks", "decks"): "corpus_decks",
    ("decks", "deck_cards"): "corpus_deck_cards",
}

# Indexes the Store's per-request reads depend on (created after load).
INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_cards_id ON cards(id)",
    "CREATE INDEX IF NOT EXISTS idx_syn_a ON synergies(card_a)",
    "CREATE INDEX IF NOT EXISTS idx_syn_b ON synergies(card_b)",
    "CREATE INDEX IF NOT EXISTS idx_rel_a ON card_relationships(a)",
    "CREATE INDEX IF NOT EXISTS idx_rel_b ON card_relationships(b)",
    # card_cooccurrence, one per side. Key (side, lift) serves the per-card top K
    # (Store.cooccurrence_neighbors: WHERE a = %s ORDER BY lift DESC LIMIT k, a backward
    # scan with no sort) and the deck aggregate (Store.cooccurrence_totals: WHERE
    # a = ANY(..) AND lift > 1). Chosen from the plans on a 2.73M-pair table (plan F6,
    # 2026-12-22): with single-column (a) and (b) the b side read ~45k scattered heap
    # blocks (aggregate 123-133 ms median for a 99-card deck, top-K path 312-372 ms).
    # The b side INCLUDEs a, so its half of the aggregate is an index-only scan once
    # VACUUM has set the visibility map (VACUUM_TABLES). The a side does not INCLUDE b:
    # the heap is loaded in (a, b) order, so its rows sit together. Measured on that
    # table, 20 real 99-card decks (review D): with INCLUDE (b) 63.8 / 58.5 ms median,
    # without 64.2 / 62.1 ms (two rounds), worst 77-79 vs 82-92 ms; the index is
    # 177 MB without against 295 MB with. (b, lift) INCLUDE (a) is 295 MB.
    "CREATE INDEX IF NOT EXISTS idx_cooc_a_lift ON card_cooccurrence(a, lift)",
    "CREATE INDEX IF NOT EXISTS idx_cooc_b_lift ON card_cooccurrence(b, lift) INCLUDE (a)",
    "CREATE INDEX IF NOT EXISTS idx_edhrec_cmd ON edhrec_metrics(commander)",
    "CREATE INDEX IF NOT EXISTS idx_corpus_decks_cmd ON corpus_decks(commander)",
    # /v1/simmander per-commander + decklist reads (and the export's ordered stream)
    "CREATE INDEX IF NOT EXISTS idx_corpus_decks_id ON corpus_decks(deck_id)",
    "CREATE INDEX IF NOT EXISTS idx_corpus_deck_cards_deck ON corpus_deck_cards(deck_id)",
    "CREATE INDEX IF NOT EXISTS idx_corpus_decks_date ON corpus_decks(deck_date)",  # ?since=
    "CREATE INDEX IF NOT EXISTS idx_combo_cards_combo ON combo_cards(combo_id)",
    "CREATE INDEX IF NOT EXISTS idx_combo_cards_name ON combo_cards(card_name)",
    "CREATE INDEX IF NOT EXISTS idx_combo_templates_combo ON combo_templates(combo_id)",
    "CREATE INDEX IF NOT EXISTS idx_tag_inv_tag ON tag_inverted_index(tag)",
]


def pg_type(sqlite_decl: str) -> str:
    d = (sqlite_decl or "").upper()
    if "INT" in d:
        return "BIGINT"
    if any(x in d for x in ("REAL", "FLOA", "DOUB", "NUMERIC")):
        return "DOUBLE PRECISION"
    if "BLOB" in d:
        return "BYTEA"
    return "TEXT"  # TEXT + anything JSON-ish stays text


def load_table(scur, pcur, store: str, table: str) -> int:
    cols = scur.execute(f"PRAGMA table_info({table})").fetchall()
    if not cols:
        return 0
    names = [c[1] for c in cols]
    decls = [pg_type(c[2]) for c in cols]
    pg_table = RENAME.get((store, table), table)

    pcur.execute(f'DROP TABLE IF EXISTS "{pg_table}"')
    coldefs = ", ".join(f'"{n}" {t}' for n, t in zip(names, decls))
    pcur.execute(f'CREATE TABLE "{pg_table}" ({coldefs})')

    collist = ", ".join(f'"{n}"' for n in names)
    insert = f'INSERT INTO "{pg_table}" ({collist}) VALUES %s'
    total = 0
    batch: list[tuple] = []
    for row in scur.execute(f"SELECT {collist} FROM {table}"):
        batch.append(tuple(row))
        if len(batch) >= 5000:
            execute_values(pcur, insert, batch, page_size=5000)
            total += len(batch)
            batch = []
    if batch:
        execute_values(pcur, insert, batch, page_size=5000)
        total += len(batch)
    return total


# Tables VACUUMed (not only ANALYZEd) after a reload: their reads are index-only scans,
# which need the visibility map that only VACUUM sets on freshly loaded rows.
VACUUM_TABLES = frozenset({"card_cooccurrence"})

# Indexes an older loader made, dropped once their replacement exists. A full reload
# drops them with the table; a partial one (a --data dir without that store) would
# otherwise keep both the old and the new index on the table it did not reload.
RETIRED_INDEXES = {"idx_cooc_a": "idx_cooc_a_lift", "idx_cooc_b": "idx_cooc_b_lift"}

# `ON table (col [DESC], ...) [INCLUDE (col, ...)]`
_INDEX_TARGET = re.compile(r"\bON\s+(\w+)\s*\(([^)]*)\)(?:\s*INCLUDE\s*\(([^)]*)\))?",
                           re.IGNORECASE)


def _index_columns(m: re.Match) -> list[str]:
    """Column names of an index statement's key list and INCLUDE list."""
    parts = (m.group(2) or "").split(",") + (m.group(3) or "").split(",")
    return [p.split()[0] for p in parts if p.strip()]


def create_indexes(pconn, indexes=INDEXES) -> list[str]:
    """Create each index in its own SAVEPOINT, so one failure never rolls back the
    others. An index whose table or any column (key or INCLUDE) does not exist (a store
    file was absent, or an older schema) is skipped with a note; any other error is
    returned so the caller exits non-zero."""
    failed: list[str] = []
    with pconn.cursor() as cur:
        for stmt in indexes:
            m = _INDEX_TARGET.search(stmt)
            if m:
                cur.execute("SELECT column_name FROM information_schema.columns WHERE "
                            "table_schema = current_schema() AND table_name = %s",
                            (m.group(1),))
                have = {r[0] for r in cur.fetchall()}
                missing = [c for c in _index_columns(m) if c not in have]
                if missing:
                    print(f"[index] skip, {m.group(1)}.{','.join(missing)} absent: {stmt}",
                          file=sys.stderr)
                    continue
            cur.execute("SAVEPOINT idx")
            try:
                cur.execute(stmt)
                cur.execute("RELEASE SAVEPOINT idx")
            except psycopg2.Error as e:
                cur.execute("ROLLBACK TO SAVEPOINT idx")
                print(f"[index] FAILED {stmt}: {e}", file=sys.stderr)
                failed.append(stmt)
    pconn.commit()
    return failed


def drop_retired_indexes(pconn) -> list[str]:
    """Drop each RETIRED_INDEXES entry whose replacement exists in the current schema;
    returns the names dropped. An old table without the replacement keeps its index."""
    dropped = []
    with pconn.cursor() as cur:
        cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")
        have = {r[0] for r in cur.fetchall()}
        for old, new in RETIRED_INDEXES.items():
            if old in have and new in have:
                cur.execute(f'DROP INDEX "{old}"')
                dropped.append(old)
    pconn.commit()
    return dropped


def tables_to_analyze(pconn, loaded: list[str]) -> list[str]:
    """The reloaded tables, plus each VACUUM_TABLES table that exists but was not
    reloaded: create_indexes may just have given it new index-only indexes, which need
    its visibility map set."""
    with pconn.cursor() as cur:
        cur.execute("SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()")
        present = {r[0] for r in cur.fetchall()}
    return list(loaded) + sorted(t for t in VACUUM_TABLES if t in present and t not in loaded)


def analyze_tables(pconn, tables: list[str]) -> None:
    """Fresh planner statistics for the reloaded tables (they are empty after a
    DROP/CREATE until autovacuum gets to them). VACUUM_TABLES are vacuumed as well, so
    their index-only scans need no heap fetches from the first request on. PARALLEL 0
    (Postgres 13 or later; production runs 14): on this branch's test database a
    parallel vacuum of the 2.7M-pair table asked for a 64 MB shared-memory segment and
    was refused ("No space left on device"); a freshly loaded table has no dead rows
    for parallel workers to clean anyway."""
    pconn.commit()
    old = pconn.autocommit
    pconn.autocommit = True
    try:
        with pconn.cursor() as cur:
            for t in tables:
                if t in VACUUM_TABLES:
                    cur.execute(f'VACUUM (ANALYZE, PARALLEL 0) "{t}"')
                else:
                    cur.execute(f'ANALYZE "{t}"')
    finally:
        pconn.autocommit = old


def _safe_target(conn) -> str:
    """host/dbname of an open connection — never the DSN (it may carry a password)."""
    params = conn.get_dsn_parameters()
    return f"{params.get('host', '?')}/{params.get('dbname', '?')}"


def main() -> int:
    ap = argparse.ArgumentParser(description="Mirror SQLite build artifacts into Postgres.")
    ap.add_argument("--database-url",
                    default=os.environ.get("DATABASE_URL",
                                           "postgresql://deckdoctor:deckdoctor@localhost:5432/deckdoctor"))
    ap.add_argument("--data", default=str(DATA), help="dir holding the *.sqlite artifacts")
    args = ap.parse_args()

    data_dir = Path(args.data)
    pconn = psycopg2.connect(args.database_url)
    pconn.autocommit = False
    pcur = pconn.cursor()

    grand = 0
    loaded: list[str] = []
    for store, default_path in STORES.items():
        path = data_dir / default_path.name
        if not path.exists():
            print(f"[skip] {store}: {path} not found", file=sys.stderr)
            continue
        sconn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        scur = sconn.cursor()
        tables = [r[0] for r in scur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for t in tables:
            n = load_table(scur, pcur, store, t)
            pg_table = RENAME.get((store, t), t)
            grand += n
            loaded.append(pg_table)
            print(f"  {store}.{t:<22} -> {pg_table:<22} {n:>9,} rows")
        sconn.close()
        pconn.commit()

    pcur.close()
    failed = create_indexes(pconn)
    for old in drop_retired_indexes(pconn):
        print(f"[index] dropped {old}, replaced by {RETIRED_INDEXES[old]}")
    analyze_tables(pconn, tables_to_analyze(pconn, loaded))
    target = _safe_target(pconn)
    pconn.close()
    print(f"loaded {grand:,} rows into Postgres ({target})")
    if failed:
        print(f"[index] {len(failed)} index(es) FAILED — queries that need them will be slow",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
