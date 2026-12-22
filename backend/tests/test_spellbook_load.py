"""Store._load_spellbook picks its queries by the columns that exist (db.has_column),
never by an error the database layer swallowed. Every layout below is SQLite, which
raises on a missing table or column, as the offline eval's backend does."""

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg2  # noqa: E402
import pytest  # noqa: E402

from app import brackets, config, db  # noqa: E402
from app.store import Store  # noqa: E402
from tests.fixtures.sqlite_db import use_sqlite  # noqa: E402

NAMES = {"alpha": "A", "beta": "B", "gamma": "G"}
COMBO_COLS = ("combo_id TEXT, identity TEXT, popularity INTEGER, bracket_tag TEXT, "
              "description TEXT, mana_needed TEXT, produces TEXT")


def _load(monkeypatch, script: str) -> Store:
    con = sqlite3.connect(":memory:")
    con.executescript(script)
    store = Store.__new__(Store)
    store._name_to_id = dict(NAMES)
    use_sqlite(monkeypatch, con)
    store._load_spellbook()
    return store


def _combo(cid, template_count=None):
    tc = "" if template_count is None else f", {template_count}"
    return f"INSERT INTO combos VALUES ('{cid}', '', 1, '', '', '', '[]'{tc});"


def test_an_empty_new_schema_table_knows_its_template_slots(monkeypatch):
    store = _load(monkeypatch, f"""
        CREATE TABLE combos ({COMBO_COLS}, template_count INTEGER);
        CREATE TABLE combo_cards (combo_id TEXT, card_name TEXT, quantity INTEGER,
                                  must_be_commander INTEGER);
        CREATE TABLE combo_templates (combo_id TEXT, template_name TEXT, quantity INTEGER);
    """)
    assert store._spellbook == [] and store.spellbook_templates_known is True


def test_a_template_count_without_template_rows_is_never_complete(monkeypatch):
    # combo_templates missing altogether, then present but without this combo's rows
    for extra in ("", "CREATE TABLE combo_templates "
                      "(combo_id TEXT, template_name TEXT, quantity INTEGER);"):
        store = _load(monkeypatch, f"""
            CREATE TABLE combos ({COMBO_COLS}, template_count INTEGER);
            CREATE TABLE combo_cards (combo_id TEXT, card_name TEXT, quantity INTEGER,
                                      must_be_commander INTEGER);
            {extra}
            {_combo("slot", 2)}
            INSERT INTO combo_cards VALUES ('slot', 'Alpha', 1, 0), ('slot', 'Beta', 1, 0);
        """)
        (combo,) = store._spellbook
        assert store.spellbook_templates_known is True
        assert combo["templates"] == ["unnamed template slot"] * 2
        assert not brackets.is_two_card(combo)
        assert brackets.combo_status(combo, {"A", "B"})["state"] == "needs_template"


def test_named_template_rows_are_used(monkeypatch):
    store = _load(monkeypatch, f"""
        CREATE TABLE combos ({COMBO_COLS}, template_count INTEGER);
        CREATE TABLE combo_cards (combo_id TEXT, card_name TEXT, quantity INTEGER,
                                  must_be_commander INTEGER);
        CREATE TABLE combo_templates (combo_id TEXT, template_name TEXT, quantity INTEGER);
        {_combo("slot", 2)}
        {_combo("pair", 0)}
        INSERT INTO combo_cards VALUES ('slot', 'Alpha', 1, 0), ('slot', 'Gamma', 1, 1),
                                       ('pair', 'Alpha', 1, 0), ('pair', 'Beta', 1, 0);
        INSERT INTO combo_templates VALUES ('slot', 'Creature with haste', 2);
    """)
    by_id = {c["combo_id"]: c for c in store._spellbook}
    assert by_id["slot"]["templates"] == ["Creature with haste"] * 2
    assert by_id["slot"]["commander_only"] == ["G"]
    assert by_id["pair"]["templates"] == [] and brackets.is_two_card(by_id["pair"])


def test_productions_old_tables_load(monkeypatch):
    # no combos.template_count, no combo_templates; combo_cards has both newer columns
    store = _load(monkeypatch, f"""
        CREATE TABLE combos ({COMBO_COLS}, card_count INTEGER);
        CREATE TABLE combo_cards (combo_id TEXT, card_name TEXT, quantity INTEGER,
                                  must_be_commander INTEGER);
        INSERT INTO combos VALUES ('cmd', '', 1, '', '', '', '[]', 2);
        INSERT INTO combo_cards VALUES ('cmd', 'Alpha', 2, 0), ('cmd', 'Gamma', 1, 1);
    """)
    (combo,) = store._spellbook
    assert store.spellbook_templates_known is False
    assert combo["templates"] == [] and combo["commander_only"] == ["G"]
    assert combo["extra_copies"] == 1


def test_the_test_fixtures_old_tables_load(monkeypatch):
    # neither newer column on combo_cards, no template_count, no combo_templates
    store = _load(monkeypatch, f"""
        CREATE TABLE combos ({COMBO_COLS});
        CREATE TABLE combo_cards (combo_id TEXT, card_name TEXT);
        {_combo("pair")}
        INSERT INTO combo_cards VALUES ('pair', 'Alpha'), ('pair', 'Beta');
    """)
    (combo,) = store._spellbook
    assert store.spellbook_templates_known is False
    assert combo["commander_only"] == [] and combo["extra_copies"] == 0
    assert brackets.is_two_card(combo)


def test_no_combo_tables_at_all(monkeypatch):
    store = _load(monkeypatch, "")
    assert store._spellbook == [] and store.spellbook_templates_known is False


# ---- db.has_column on Postgres -----------------------------------------------------
def test_has_column_answers_for_a_table_in_the_current_schema():
    assert db.has_column("engines", "engine_id") is True
    assert db.has_column("engines", "no_such_column") is False
    assert db.has_column("no_such_table_for_has_column", "engine_id") is False


def test_has_column_raises_when_it_cannot_ask(monkeypatch):
    def broken(*_a, **_k):
        raise psycopg2.OperationalError("connection refused")

    monkeypatch.setattr(db, "cursor", broken)
    with pytest.raises(psycopg2.OperationalError):
        db.has_column("engines", "engine_id")


def test_has_column_follows_the_unqualified_lookup(monkeypatch):
    """Review of A2: with search_path = "<empty schema>", public, an unqualified
    "SELECT ... FROM engines" reads public.engines, but current_schema() is the empty
    schema, so has_column answered False and the loader would read nothing. It must
    answer for the table an unqualified name resolves to (pg_table_is_visible), and a
    table of the same name earlier on the path hides public's. All in one transaction
    that is rolled back."""
    import contextlib

    conn = psycopg2.connect(config.DATABASE_URL)
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE SCHEMA b2_has_column_shadow")
            cur.execute("SET search_path = b2_has_column_shadow, public")

        @contextlib.contextmanager
        def one_cursor(commit=False):
            with conn.cursor() as cur:
                yield cur

        monkeypatch.setattr(db, "cursor", one_cursor)
        assert db.has_column("engines", "engine_id") is True
        assert db.has_column("engines", "no_such_column") is False
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE b2_has_column_shadow.engines (shadow_only int)")
        assert db.has_column("engines", "shadow_only") is True
        assert db.has_column("engines", "engine_id") is False
    finally:
        conn.rollback()
        conn.close()


def test_has_column_answers_only_for_tables_and_views(monkeypatch):
    """Review of B2: pg_class also lists indexes and composite types, and pg_attribute
    their columns, but "SELECT ... FROM" one of those fails. has_column must answer False
    for them and still answer for tables, views and materialized views. All in one
    transaction that is rolled back."""
    import contextlib

    conn = psycopg2.connect(config.DATABASE_URL)
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE SCHEMA c_has_column_kinds")
            cur.execute("SET search_path = c_has_column_kinds, public")
            cur.execute("CREATE TABLE c_hc_table (k int, v int)")
            cur.execute("CREATE INDEX c_hc_index ON c_hc_table (k)")
            cur.execute("CREATE TYPE c_hc_type AS (f int)")
            cur.execute("CREATE VIEW c_hc_view AS SELECT k FROM c_hc_table")
            cur.execute("CREATE MATERIALIZED VIEW c_hc_matview AS SELECT v FROM c_hc_table")

        @contextlib.contextmanager
        def one_cursor(commit=False):
            with conn.cursor() as cur:
                yield cur

        monkeypatch.setattr(db, "cursor", one_cursor)
        assert db.has_column("c_hc_table", "k") is True
        assert db.has_column("c_hc_index", "k") is False
        assert db.has_column("c_hc_type", "f") is False
        assert db.has_column("c_hc_view", "k") is True
        assert db.has_column("c_hc_matview", "v") is True
    finally:
        conn.rollback()
        conn.close()
