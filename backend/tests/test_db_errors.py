"""A database error is an error (review of 2026-12-22).

`db.query` used to answer [] on any psycopg2 error, so a busy or broken database gave
weaker suggestions with no sign of it, and a Store built during an outage kept empty
tables until a restart. Now it raises. A table that may be absent is asked about first
(`db.has_column`, which the eval's SQLite stand-in also answers), and an API request that
meets a database error answers 503 with a plain sentence instead of an empty list.

Optional, by the Store's own loaders: the scores build's `cards` (IER, mechanic tags), the
semantic tag tables, `edhrec_metrics`, `engines`, `corpus_decks` and the Spellbook tables.
Required (store.REQUIRED_TABLES): `card_cooccurrence` (the staples and every suggestion),
`synergies` (/deck/analyze), `card_relationships` (suggestions, cuts, completion). The Store
does not build without them, and /health says which are missing.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg2  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app import store as store_mod  # noqa: E402
from app.store import Store, get_store  # noqa: E402


# ---- db.query ---------------------------------------------------------------

def test_a_failing_query_raises_and_the_connection_stays_usable():
    with pytest.raises(psycopg2.Error):
        db.query("SELECT * FROM no_such_table_for_this_test")
    assert db.query("SELECT 1") == [(1,)]
    assert db.query_one("SELECT 2") == (2,)


def test_query_one_raises_too():
    with pytest.raises(psycopg2.Error):
        db.query_one("SELECT * FROM no_such_table_for_this_test")


# ---- the Store's loaders ------------------------------------------------------

OPTIONAL = ("cards", "card_ability_tags", "card_flat_tags", "tag_inverted_index",
            "edhrec_metrics", "engines", "corpus_decks", "combos", "combo_cards",
            "combo_templates")


class _Db:
    """A database where `absent` tables do not exist and `broken` tables fail to read
    (as on a dropped connection). Every other query answers no rows."""

    def __init__(self, absent=(), broken=()):
        self.absent, self.broken = set(absent), set(broken)

    @staticmethod
    def _tables(sql: str) -> set[str]:
        words = sql.replace("(", " ").replace(",", " ").split()
        return {words[i + 1] for i, w in enumerate(words) if w.upper() == "FROM"
                and i + 1 < len(words)}

    def query(self, sql, params=()):
        tables = self._tables(sql)
        if tables & self.absent:
            raise psycopg2.errors.UndefinedTable(f"relation {sorted(tables)} does not exist")
        if tables & self.broken:
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        return []

    def has_column(self, table, column):
        if table in self.broken:
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        return table not in self.absent


@pytest.fixture
def fake_db(monkeypatch):
    def install(**kw):
        fake = _Db(**kw)
        monkeypatch.setattr(store_mod.db, "query", fake.query)
        monkeypatch.setattr(store_mod.db, "query_one",
                            lambda sql, params=(): (fake.query(sql, params) or [None])[0])
        monkeypatch.setattr(store_mod.db, "has_column", fake.has_column)
        return fake
    return install


def _store() -> Store:
    s = Store.__new__(Store)              # no card file: the loaders alone
    s._cards, s._ier, s._tags, s.scores_loaded = {}, {}, {}, False
    s._load_name_index()
    return s


def _load_all(s: Store) -> None:
    s._load_score_enrichment()
    s._load_semantics()
    s._load_edhrec()
    s._load_engines()
    s._load_staples()
    s._load_spellbook()
    s._load_commander_decks()


def test_missing_optional_tables_still_load(fake_db):
    fake_db(absent=OPTIONAL)
    s = _store()
    _load_all(s)
    assert not s.scores_loaded and s._flat_tags_sem == {} and s._engines == []
    assert s._edhrec == {} and s._commander_decks == {} and s._spellbook == []


@pytest.mark.parametrize("table", ["card_cooccurrence"])
def test_a_missing_required_table_raises(fake_db, table):
    fake_db(absent=[table])
    with pytest.raises(psycopg2.Error):
        _load_all(_store())


@pytest.fixture
def fresh_store_cache():
    """Let a test make get_store() build again, and leave the real Store to the others."""
    get_store.cache_clear()
    yield
    get_store.cache_clear()


REQUIRED = ("card_cooccurrence", "card_relationships", "synergies")


@pytest.mark.parametrize("table", REQUIRED)
def test_the_store_does_not_build_without_a_required_table(fake_db, tmp_path, table):
    """`synergies` and `card_relationships` were read only per request, so a Store without
    them started, /health said ok, and /deck/analyze or /deck/recommend then failed."""
    fake_db(absent=[table])
    with pytest.raises(store_mod.MissingTables) as caught:
        Store(tmp_path / "no-cards.json")
    assert caught.value.tables == [table] and table in str(caught.value)


def test_every_missing_required_table_is_named_at_once(fake_db, tmp_path):
    fake_db(absent=REQUIRED)
    with pytest.raises(store_mod.MissingTables) as caught:
        Store(tmp_path / "no-cards.json")
    assert caught.value.tables == sorted(REQUIRED)


def test_a_store_with_the_required_tables_alone_builds(fake_db, tmp_path):
    fake_db(absent=OPTIONAL)
    assert Store(tmp_path / "no-cards.json")._engines == []


def test_health_says_what_is_missing(fake_db, fresh_store_cache):
    from app.main import DATABASE_UNAVAILABLE, app
    fake_db(absent=["synergies", "card_relationships", "engines"])
    client = TestClient(app, raise_server_exceptions=False)
    r = client.get("/health")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "unavailable"
    assert body["missing_tables"] == ["card_relationships", "synergies"]    # engines may be absent
    # every other request that needs the Store gives the sentence, not a table name
    other = client.get("/cards/commanders")
    assert other.status_code == 503 and other.json()["detail"] == DATABASE_UNAVAILABLE


@pytest.mark.parametrize("table", OPTIONAL[:7] + ("card_cooccurrence",))
def test_a_failing_read_raises_even_on_an_optional_table(fake_db, table):
    """"May be absent" is not "may fail": a dropped connection while loading engines is
    an error, not a Store without engines."""
    fake_db(broken=[table])
    with pytest.raises(psycopg2.Error):
        _load_all(_store())


@pytest.mark.parametrize("call", [
    lambda s: s.cooccurrence_totals(["x"], 1.0, 0.9),
    lambda s: s.cooccurrence_neighbors("x"),
    lambda s: s.synergy_neighbors("x"),
    lambda s: s.similarity_neighbors("x"),
    lambda s: s.neighbours("x"),
    lambda s: s.pair("x", "y"),
    lambda s: s.relationship("x", "y"),
    lambda s: s.cooccurrence("x", "y"),
])
def test_per_request_reads_raise(fake_db, call):
    fake_db(broken=["card_cooccurrence", "synergies", "card_relationships"])
    with pytest.raises(psycopg2.Error):
        call(_store())


# ---- the API ------------------------------------------------------------------

def _krenko(store) -> str:
    cid = store._name_to_id.get("krenko, mob boss")
    if cid is None:
        pytest.skip("Krenko is not in the test database")
    return cid


def test_a_request_that_meets_a_database_error_is_a_503_with_a_sentence(monkeypatch):
    from app.main import app
    live = get_store()
    krenko = _krenko(live)

    def down(*_a, **_k):
        raise psycopg2.OperationalError("server closed the connection unexpectedly")
    monkeypatch.setattr(live, "cooccurrence_totals", down)
    client = TestClient(app, raise_server_exceptions=False)
    r = client.post("/deck/recommend", json={"commander_id": krenko, "cards": []})
    assert r.status_code == 503
    detail = r.json()["detail"]
    assert isinstance(detail, str) and detail.endswith(".") and "database" in detail
    assert "server closed" not in detail            # the driver's words stay in the log
    assert r.headers.get("retry-after")


@pytest.mark.parametrize("error", [
    psycopg2.OperationalError("server closed the connection unexpectedly"),
    psycopg2.InterfaceError("connection already closed"),
    psycopg2.errors.UndefinedTable("relation \"card_cooccurrence\" does not exist"),
])
def test_every_could_not_read_error_is_a_503(monkeypatch, error):
    import app.main as main_mod

    def failing_store():
        raise error
    monkeypatch.setattr(main_mod, "get_store", failing_store)
    client = TestClient(main_mod.app, raise_server_exceptions=False)
    r = client.get("/cards/commanders")
    assert r.status_code == 503 and r.json()["detail"] == main_mod.DATABASE_UNAVAILABLE


def test_an_error_that_retrying_cannot_cure_stays_a_500(monkeypatch):
    """A broken unique key (a deck saved with one card twice) is no outage: a 503 asking
    to try again would mislead."""
    import app.main as main_mod

    def failing_store():
        raise psycopg2.errors.UniqueViolation("duplicate key value")
    monkeypatch.setattr(main_mod, "get_store", failing_store)
    client = TestClient(main_mod.app, raise_server_exceptions=False)
    assert client.get("/cards/commanders").status_code == 500


def test_a_store_that_cannot_load_is_a_503_and_is_retried(monkeypatch):
    """The Store is built on the first request. A database error then used to leave an
    empty Store in the cache until a restart; now the request is a 503 and the next one
    builds the Store again."""
    import app.main as main_mod
    calls = []

    def failing_store():
        calls.append(1)
        raise psycopg2.OperationalError("could not connect to server")
    monkeypatch.setattr(main_mod, "get_store", failing_store)
    client = TestClient(main_mod.app, raise_server_exceptions=False)
    body = {"commander_id": "anything", "cards": []}
    assert client.post("/deck/recommend", json=body).status_code == 503
    assert client.post("/deck/recommend", json=body).status_code == 503
    assert len(calls) == 2
