"""Store.cooccurrence_totals and recommend(): every stored partner of the deck's cards,
read in one aggregate query (plan F6).

The fixture tables live in a throwaway schema of the *_test database, created inside one
transaction that is rolled back, and `db.query` is pointed at that connection with
errors RAISED: the pooled `db.query` returns [] on any SQL error, which would make a
broken query look like a deck with no partners. The same aggregate through the offline
eval's SQLite stand-in is tested in tools/eval/test_suggest_eval.py.
"""

import contextlib
import random
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg2  # noqa: E402
import pytest  # noqa: E402

from app import config, db, suggest  # noqa: E402
from app.store import Store  # noqa: E402
from app.suggest import LIFT_K, LIFT_NORM_CAP, NEIGHBOR_K, lift_to_norm, recommend  # noqa: E402
from tests.conftest import assert_safe_destructive_db  # noqa: E402

SCHEMA = "f6_cooc_totals_fx"
TABLE = ("CREATE TABLE card_cooccurrence (a TEXT, b TEXT, co_count BIGINT, "
         "lift DOUBLE PRECISION, jaccard DOUBLE PRECISION, support BIGINT)")


@contextlib.contextmanager
def cooc_table(monkeypatch, rows):
    """`card_cooccurrence` holding `rows` [(a, b, lift)], served to `db.query` (raising)."""
    assert_safe_destructive_db()
    conn = psycopg2.connect(config.DATABASE_URL)
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            cur.execute(f"SET search_path = {SCHEMA}, public")
            cur.execute(TABLE)
            cur.executemany("INSERT INTO card_cooccurrence VALUES (%s, %s, 1, %s, 0.1, 1)",
                            [(min(a, b), max(a, b), lift) for a, b, lift in rows])

        def query(sql, params=()):
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall()

        monkeypatch.setattr(db, "query", query)
        yield
    finally:
        conn.rollback()
        conn.close()


def python_totals(rows, deck) -> dict[str, tuple[float, int]]:
    """The accumulation recommend() did per card, over EVERY partner (no top K): each
    deck card adds lift_to_norm(lift) to each partner; a hit is a pair with lift > 1."""
    deck = set(deck)
    acc: dict[str, list] = defaultdict(lambda: [0.0, 0])
    for a, b, lift in rows:
        for mine, other in ((a, b), (b, a)):
            if mine in deck:
                norm = lift_to_norm(lift if lift is not None else 0.0)
                if norm > 0.0:
                    acc[other][0] += norm
                    acc[other][1] += 1
    return {k: (v[0], v[1]) for k, v in acc.items()}


def random_rows(seed=6, n_cards=60, n_pairs=900):
    rng = random.Random(seed)
    cards = [f"c{i:03d}" for i in range(n_cards)]
    pairs = set()
    while len(pairs) < n_pairs:
        a, b = sorted(rng.sample(cards, 2))
        pairs.add((a, b))
    rows = []
    for k, (a, b) in enumerate(sorted(pairs)):
        lift = (rng.choice([None, 1.0, 0.4, 1.000001, 4754.0]) if k % 37 == 0
                else rng.uniform(0.2, 9.0))
        rows.append((a, b, lift))
    return cards, rows


def totals(deck):
    return Store.cooccurrence_totals(Store.__new__(Store), deck, LIFT_K, LIFT_NORM_CAP)


def assert_same(got, expected):
    assert set(got) == set(expected)
    for cid, (total, hits) in expected.items():
        assert got[cid][0] == pytest.approx(total, abs=1e-6), cid
        assert got[cid][1] == hits, cid


# ---- the aggregate equals the Python accumulation over every partner ---------------
def sides(rows, deck):
    """Non-deck candidates reached only as b, only as a, and from both sides."""
    deck = set(deck)
    as_b = {b for a, b, _l in rows if a in deck and b not in deck}
    as_a = {a for a, b, _l in rows if b in deck and a not in deck}
    return as_b - as_a, as_a - as_b, as_a & as_b


def test_postgres_aggregate_equals_the_python_accumulation(monkeypatch):
    cards, rows = random_rows()
    # Every fifth id, so a non-deck candidate is paired with the deck on the a side, on
    # the b side and on both (the first 12 ids would put every candidate on the b side).
    deck = cards[::5] + ["not-a-card"]
    assert all(sides(rows, deck))
    expected = python_totals(rows, deck)
    assert len(expected) > 40                     # most of the pool is someone's partner
    with cooc_table(monkeypatch, rows):
        got = totals(deck)
    assert_same(got, expected)
    assert all(isinstance(h, int) for _t, h in got.values())


def test_lift_at_or_below_one_and_null_lift_add_nothing(monkeypatch):
    rows = [("d1", "x", 1.0), ("d1", "y", 0.5), ("d1", "z", None), ("d1", "w", 3.0)]
    with cooc_table(monkeypatch, rows):
        got = totals(["d1"])
    assert got == {"w": (pytest.approx(lift_to_norm(3.0), abs=1e-9), 1)}


def test_a_lift_that_is_not_a_finite_number_adds_nothing(monkeypatch):
    """Review D: in Postgres 'NaN' > 1 is true and LEAST turned it into the cap. Python's
    lift_to_norm and the SQL now agree: NaN and infinity add nothing."""
    rows = [("d1", "n", float("nan")), ("d1", "i", float("inf")), ("d1", "w", 3.0)]
    with cooc_table(monkeypatch, rows):
        got = totals(["d1"])
    assert got == {"w": (pytest.approx(lift_to_norm(3.0), abs=1e-9), 1)}
    assert lift_to_norm(float("nan")) == lift_to_norm(float("inf")) == 0.0


def test_a_huge_lift_gives_the_cap_and_no_error(monkeypatch):
    """A huge lift saturates at lift_to_norm's cap, in SQL as in Python. Postgres raises
    on exp() underflow (exponent below about -745, i.e. lift above about 2,981 here; the
    eval's production-size table has lifts up to about 4,754), which the pooled db.query
    would have turned into no co-occurrence for the whole deck."""
    with cooc_table(monkeypatch, [("d1", "x", 1e6), ("d1", "y", 4754.0), ("d1", "z", 2.0)]):
        got = totals(["d1"])
    assert got["x"][0] == pytest.approx(LIFT_NORM_CAP, abs=1e-12)
    assert got["y"][0] == pytest.approx(LIFT_NORM_CAP, abs=1e-12)
    assert got["z"][0] == pytest.approx(lift_to_norm(2.0), abs=1e-12)
    assert lift_to_norm(1e6) == lift_to_norm(4754.0) == LIFT_NORM_CAP


def test_empty_and_unknown_ids_return_nothing(monkeypatch):
    with cooc_table(monkeypatch, [("d1", "x", 3.0)]):
        assert totals([]) == {}
        assert totals(["no-such-card", "nor-this"]) == {}


# ---- recommend() reads every partner -------------------------------------------------
CMD = "cmd"
DECK = ["d1", "m2", "z3"]
REACH = "m-reach"


def reach_rows():
    """Each deck card has 30 partners of its own at lift 4.0, which fill its top 30.
    REACH is played with all three at lift 2.0: never in a top 30, but its sum
    (3 x 0.221) beats any private partner's (0.528). Rows are stored (min, max), so
    REACH sits on the b side of d1 and on the a side of m2 and z3, and z3's private
    partners sit on the a side: both halves of the aggregate are needed."""
    rows = [(d, f"p-{d}-{i:02d}", 4.0) for d in DECK for i in range(30)]
    rows += [(d, REACH, 2.0) for d in DECK]
    return rows


def test_the_reach_fixture_uses_both_sides():
    stored = [(min(a, b), max(a, b)) for a, b, _l in reach_rows()]
    assert ("d1", REACH) in stored and (REACH, "m2") in stored and (REACH, "z3") in stored
    assert ("p-z3-00", "z3") in stored


class FakeStore:
    """A commander with no EDHREC page; co-occurrence from the fixture table."""

    cooccurrence_totals = Store.cooccurrence_totals
    cooccurrence_neighbors = Store.cooccurrence_neighbors

    def __init__(self, ids):
        self._cards = {c: {"id": c, "name": c, "type_line": "Artifact", "color_identity": []}
                       for c in ids}
        self._cards[CMD] = {"id": CMD, "name": "Commander", "type_line": "Legendary Creature",
                            "color_identity": []}
        self._name_to_id = {c["name"].lower(): c["id"] for c in self._cards.values()}
        self._spellbook, self._engines = [], []
        self.spellbook_templates_known = True

    def get(self, cid):
        return self._cards.get(cid)

    def edhrec_for(self, _cmd):
        return {}

    def synergy_neighbors(self, _d, _k):
        return []

    def engines_with(self, _d):
        return []

    def spellbook_with(self, _d):
        return []

    def staples_for_colors(self, _ci, limit=50, exclude=(), keep=None):
        return []


def _store(rows):
    return FakeStore({c for a, b, _l in rows for c in (a, b)})


def test_recommend_finds_a_card_only_the_full_read_reaches(monkeypatch):
    rows = reach_rows()
    with cooc_table(monkeypatch, rows):
        store = _store(rows)
        top30 = {o for d in [CMD, *DECK] for o, _l, _j in store.cooccurrence_neighbors(d, NEIGHBOR_K)}
        assert REACH not in top30                 # the old per-card read never saw it
        res = recommend(store, CMD, DECK, limit=10, explain=True)
    assert res["tier"] == "cooccurrence"
    ids = [s["card"]["id"] for s in res["suggestions"]]
    assert ids[0] == REACH
    weights = dict(suggest.WEIGHTS, edh=0.0)
    expected = weights["cooc"] * 3 * lift_to_norm(2.0) / 4 / sum(weights.values())   # 4 members
    assert res["suggestions"][0]["score"] == pytest.approx(expected, abs=1e-6)


def test_reasons_still_count_the_deck_cards_played_alongside(monkeypatch):
    rows = reach_rows()
    with cooc_table(monkeypatch, rows):
        res = recommend(_store(rows), CMD, DECK, limit=100, explain=True)
    by_id = {s["card"]["id"]: s for s in res["suggestions"]}
    reach = [r for r in by_id[REACH]["reasons"] if r["signal"] == "cooccurrence"]
    assert reach == [{"signal": "cooccurrence", "value": round(3 * lift_to_norm(2.0) / 4, 4),
                      "detail": "played alongside 3 of your cards"}]
    for partner in ("p-d1-00", "p-z3-00"):                # b side, a side
        private = [r for r in by_id[partner]["reasons"] if r["signal"] == "cooccurrence"]
        assert private[0]["detail"] == "played alongside 1 of your cards"


def test_recommend_with_an_empty_deck_or_unknown_ids(monkeypatch):
    rows = reach_rows()
    with cooc_table(monkeypatch, rows):
        store = _store(rows)
        empty = recommend(store, CMD, [], limit=10, explain=True)
        unknown = recommend(store, CMD, ["no-such-card", "nor-this"], limit=10, explain=True)
    assert empty["suggestions"] == [] and unknown["suggestions"] == []


# ---- the real Store on the test database -------------------------------------------
def test_real_store_aggregate_matches_its_own_neighbour_reads():
    """The pooled db.query on the branch's test database: the aggregate equals the
    accumulation over each card's full neighbour list (no top K)."""
    from app.store import get_store
    store = get_store()
    row = db.query_one("SELECT a FROM card_cooccurrence WHERE lift > 1 "
                       "GROUP BY a ORDER BY COUNT(*) DESC, a LIMIT 1")
    assert row, "the test database has no co-occurrence rows"
    seed = row[0]
    deck = [seed] + [o for o, _l, _j in store.cooccurrence_neighbors(seed, 8)]
    expected: dict[str, list] = defaultdict(lambda: [0.0, 0])
    for d in deck:
        for other, lift, _j in store.cooccurrence_neighbors(d, 10**7):
            if lift > 1.0:
                expected[other][0] += lift_to_norm(lift)
                expected[other][1] += 1
    got = store.cooccurrence_totals(deck, LIFT_K, LIFT_NORM_CAP)
    assert len(got) > 50
    assert_same(got, {k: tuple(v) for k, v in expected.items()})
    assert store.cooccurrence_totals([], LIFT_K, LIFT_NORM_CAP) == {}
    assert store.cooccurrence_totals(["no-such-card"], LIFT_K, LIFT_NORM_CAP) == {}


# ---- the endpoint: a cap on the different cards it reads --------------------------------
def test_recommend_refuses_too_many_different_cards():
    """Review D: one aggregate reads every partner of every card sent, so a pile of
    several hundred cards cost several times a deck's time. The query reads each card id
    once however many copies the deck has, so the cap counts different cards: 99 Relentless
    Rats is one, and a big land pile is not refused."""
    from fastapi.testclient import TestClient
    from app.main import MAX_DECK_CARDS, app
    from app.store import get_store
    store = get_store()
    commander = store._name_to_id["prossh, skyraider of kher"]
    others = [cid for cid in sorted(store._cards) if cid != commander]
    client = TestClient(app)

    def post(cards, path="/deck/recommend?limit=5"):
        return client.post(path, json={
            "commander_id": commander,
            "cards": [{"id": commander, "zone": "Commanders"}] + cards})

    # The commander counts too: 300 others make 301 different cards.
    over = post([{"id": cid} for cid in others[:MAX_DECK_CARDS]])
    assert over.status_code == 400, over.text
    assert over.json()["detail"] == (f"deck has {MAX_DECK_CARDS + 1} different cards; "
                                     f"at most {MAX_DECK_CARDS} allowed")
    at_cap = post([{"id": cid} for cid in others[:MAX_DECK_CARDS - 1]])
    assert at_cap.status_code == 200, at_cap.text
    # 397 copies of five cards, one of them sent twice: allowed here. /deck/cuts scores
    # every copy, so its cap stays on copies.
    copies = [{"id": cid, "quantity": 99} for cid in others[:4]] + [{"id": others[0]}]
    assert post(copies).status_code == 200
    refused = post(copies, "/deck/cuts?to_100=true")
    assert refused.status_code == 400
    assert refused.json()["detail"] == f"deck has 398 cards; at most {MAX_DECK_CARDS} allowed"
    # The commander counts when only `commander_id` names it (review-G finding 4).
    alone = client.post("/deck/recommend?limit=5", json={
        "commander_id": commander, "cards": [{"id": cid} for cid in others[:MAX_DECK_CARDS]]})
    assert alone.status_code == 400 and "301 different cards" in alone.json()["detail"]
    # And one card sent on many lines is still a long list.
    lines = post([{"id": others[0]}] * MAX_DECK_CARDS)
    assert lines.status_code == 400
    assert lines.json()["detail"] == f"deck list has 301 lines; at most {MAX_DECK_CARDS} allowed"


def test_complete_reads_no_suggestions_for_a_deck_with_no_room(monkeypatch):
    """/deck/complete has no cap on the cards sent; it asked for suggestions even when it
    had no slot to fill, and that query reads every partner of every card."""
    from app import doctor
    from app.store import get_store
    store = get_store()
    commander = store._name_to_id["prossh, skyraider of kher"]
    pile = [cid for cid in sorted(store._cards) if cid != commander][:400]
    monkeypatch.setattr(doctor, "recommend", lambda *_a, **_k: pytest.fail("asked anyway"))
    assert doctor.complete_deck(store, commander, pile)["added"] == []
