"""The offline suggestion eval: its maths, its leak guards, and one tiny end-to-end run.

Run: python -m pytest tools/eval/test_suggest_eval.py -q   (no database, no network)
"""

import json
import random
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402

import evaldb  # noqa: E402
import suggest_eval  # noqa: E402
from cooccurrence import mine as pmine  # noqa: E402


# ---- SQL shim ----------------------------------------------------------------------
def test_translate_placeholders():
    assert evaldb.translate("SELECT b FROM t WHERE a=%s LIMIT %s", ("x", 3)) == (
        "SELECT b FROM t WHERE a=? LIMIT ?", ("x", 3))
    sql, params = evaldb.translate("SELECT a FROM t WHERE a = ANY(%s) AND b=%s", (["x", "y"], 1))
    assert sql == "SELECT a FROM t WHERE a IN (SELECT value FROM json_each(?)) AND b=?"
    assert params == ('["x", "y"]', 1)
    assert evaldb.translate("SELECT 1 WHERE n LIKE 'a%%'") == ("SELECT 1 WHERE n LIKE 'a%'", ())


def test_translate_refuses_what_it_cannot_do():
    with pytest.raises(ValueError):
        evaldb.translate("SELECT 1 WHERE a=%s", ())
    with pytest.raises(ValueError):
        evaldb.translate("SELECT 1", ("x",))
    with pytest.raises(TypeError):
        evaldb.translate("SELECT 1 WHERE a IN %s", (("x", "y"),))


def test_backend_raises_instead_of_returning_nothing(tmp_path):
    part = tmp_path / "a.sqlite"
    sqlite3.connect(part).executescript("CREATE TABLE t (a TEXT); INSERT INTO t VALUES ('x');")
    backend = evaldb.SqliteBackend([part])
    assert backend.query("SELECT a FROM t WHERE a = ANY(%s)", (["x", "z"],)) == [("x",)]
    assert backend.query("SELECT LEAST(%s, 2.0), GREATEST(1, 3), EXP(0)", (5,)) == [(2.0, 3, 1.0)]
    with pytest.raises(sqlite3.Error):
        backend.query("SELECT a FROM missing_table")
    with pytest.raises(sqlite3.Error):
        backend.query("DELETE FROM t")              # read-only


def test_store_cooccurrence_totals_through_the_stand_in(tmp_path, monkeypatch):
    """Plan F6: the Store's one-query co-occurrence aggregate runs through the stand-in
    and equals the Python accumulation over every partner (no top K). The same check on
    Postgres is backend/tests/test_cooccurrence_totals.py."""
    from app.store import Store
    from app.suggest import LIFT_K, LIFT_NORM_CAP, lift_to_norm
    rng = random.Random(6)
    cards = [f"c{i:03d}" for i in range(60)]
    pairs = set()
    while len(pairs) < 900:
        pairs.add(tuple(sorted(rng.sample(cards, 2))))
    rows = [(a, b, rng.choice([None, 1.0, 0.4, 1e6]) if k % 37 == 0 else rng.uniform(0.2, 9.0))
            for k, (a, b) in enumerate(sorted(pairs))]
    part = tmp_path / "cooc.sqlite"
    con = sqlite3.connect(part)
    con.execute("CREATE TABLE card_cooccurrence (a TEXT, b TEXT, co_count INT, lift REAL, "
                "jaccard REAL, support INT, PRIMARY KEY (a, b)) WITHOUT ROWID")
    con.executemany("INSERT INTO card_cooccurrence VALUES (?, ?, 1, ?, 0.1, 1)", rows)
    con.commit()
    con.close()
    # Every fifth id: non-deck candidates on the a side, the b side and both.
    deck = cards[::5] + ["not-a-card"]
    in_deck = set(deck)
    as_b = {b for a, b, _l in rows if a in in_deck and b not in in_deck}
    as_a = {a for a, b, _l in rows if b in in_deck and a not in in_deck}
    assert as_b - as_a and as_a - as_b and as_a & as_b
    expected: dict = {}
    for a, b, lift in rows:
        for mine, other in ((a, b), (b, a)):
            norm = lift_to_norm(lift or 0.0)
            if mine in deck and norm > 0.0:
                total, hits = expected.get(other, (0.0, 0))
                expected[other] = (total + norm, hits + 1)
    assert len(expected) > 40

    _keep_db(monkeypatch)
    evaldb.SqliteBackend([part]).install()
    store = Store.__new__(Store)
    got = store.cooccurrence_totals(deck, LIFT_K, LIFT_NORM_CAP)
    assert set(got) == set(expected)
    for cid, (total, hits) in expected.items():
        assert got[cid][0] == pytest.approx(total, abs=1e-6) and got[cid][1] == hits, cid
    assert store.cooccurrence_totals([], LIFT_K, LIFT_NORM_CAP) == {}
    assert store.cooccurrence_totals(["no-such-card"], LIFT_K, LIFT_NORM_CAP) == {}


def test_backend_refuses_a_table_in_two_parts(tmp_path):
    for name in ("a", "b"):
        sqlite3.connect(tmp_path / f"{name}.sqlite").executescript("CREATE TABLE t (a TEXT);")
    with pytest.raises(RuntimeError):
        evaldb.SqliteBackend([tmp_path / "a.sqlite", tmp_path / "b.sqlite"]).tables()


# ---- mining equals the product's miner ---------------------------------------------
def _random_decks(seed, n_decks=400, n_cards=120, size=30):
    rng = random.Random(seed)
    pool = [f"card-{i:03d}" for i in range(n_cards)]
    weights = [1.0 / (i + 1) ** 0.7 for i in range(n_cards)]
    return [frozenset(rng.choices(pool, weights=weights, k=size)) for _ in range(n_decks)]


@pytest.mark.parametrize("workers", [1, 3])
def test_fast_miner_equals_the_product_miner(workers, monkeypatch):
    decks = _random_decks(7)
    expected = pmine.mine_pairs(decks, min_support=20)
    assert len(expected) > 200
    monkeypatch.setattr(evaldb, "PARALLEL_MIN_CARDS", 0)     # take the multi-process path
    got = {(a, b): {"co_count": c, "lift": lift, "jaccard": jac, "support": c}
           for a, b, c, lift, jac in evaldb.mine_pairs_fast(decks, 20, workers)}
    assert got == expected


# ---- a tiny corpus, end to end through the real Store and recommend() ----------------
SPLIT = "2026-06-01"


def _synthetic(tmp_path):
    rng = random.Random(3)
    colors = {"A": ["G"], "B": ["U"]}
    cards = [{"id": f"cmd-{k}", "name": f"Commander {k}", "type_line": "Legendary Creature",
              "color_identity": colors[k], "oracle_text": ""} for k in colors]
    pools = {}
    for k, ci in colors.items():
        pools[k] = []
        for i in range(110):
            land = i >= 95
            cid = f"{k.lower()}-{i:03d}"
            cards.append({"id": cid, "name": f"{k} Card {i}", "color_identity": ci,
                          "type_line": "Land" if land else "Creature", "oracle_text": ""})
            pools[k].append(cid)
    cards.append({"id": "basic", "name": "Forest", "type_line": "Basic Land — Forest",
                  "color_identity": ["G"], "oracle_text": ""})
    name = {c["id"]: c["name"] for c in cards}
    cards_path = tmp_path / "cards.json"
    cards_path.write_text(json.dumps(cards), encoding="utf-8")

    decks_db = tmp_path / "decks.sqlite"
    con = sqlite3.connect(decks_db)
    con.executescript("""
        CREATE TABLE decks (deck_id TEXT PRIMARY KEY, source TEXT NOT NULL, commander TEXT,
            deck_date TEXT, deck_date_kind TEXT, deck_fetched_at TEXT, deck_companion TEXT);
        CREATE TABLE deck_cards (deck_id TEXT NOT NULL, card_name TEXT NOT NULL,
            PRIMARY KEY (deck_id, card_name));""")
    n = 0
    for k in colors:
        for side, count in (("train", 60), ("test", 6), ("late", 2)):
            for _ in range(count):
                n += 1
                deck_id = f"{side}-{n:03d}"
                picks = pools[k][:20] + rng.sample(pools[k][20:95], 50) + pools[k][95:]
                fetched = None if side == "train" else "2026-07-01T00:00:00Z"
                kind = "updated" if side == "test" else "estimated_id"
                con.execute("INSERT INTO decks VALUES (?,?,?,?,?,?,NULL)",
                            (deck_id, "fixture", f"Commander {k}", "2026-07-01", kind, fetched))
                con.executemany("INSERT INTO deck_cards VALUES (?,?)",
                                [(deck_id, name[c]) for c in picks + [f"cmd-{k}"]])
    con.commit()
    con.close()

    edhrec_db = tmp_path / "edhrec.sqlite"
    con = sqlite3.connect(edhrec_db)
    con.execute("CREATE TABLE edhrec_metrics (commander TEXT, card_name TEXT, synergy REAL, "
                "inclusion REAL, lift REAL)")
    con.executemany("INSERT INTO edhrec_metrics VALUES (?,?,?,?,?)", [
        ("Commander A", name[c], 0.1, 0.9 - i * 0.005, 2.0) for i, c in enumerate(pools["A"][:95])])
    con.commit()
    con.close()
    return cards_path, decks_db, edhrec_db


def _keep_db(monkeypatch) -> None:
    """Have `monkeypatch` put back, after the test, every app.db function
    SqliteBackend.install() replaces."""
    from app import db
    for attr in ("query", "has_column", "init_pool", "connection", "cursor"):
        monkeypatch.setattr(db, attr, getattr(db, attr))


@pytest.fixture
def tiny(tmp_path, monkeypatch):
    _keep_db(monkeypatch)                                       # restored after the test
    monkeypatch.setattr(suggest_eval, "G", {})
    cards_path, decks_db, edhrec_db = _synthetic(tmp_path)
    backend, testset, cards = evaldb.prepare(cards_path, decks_db, edhrec_db, SPLIT,
                                             tmp_path / "cache")
    store = suggest_eval.make_store(backend, cards_path)
    rate = testset["rate"]
    suggest_eval.G.update(
        store=store, cards=cards, rate=rate, new=set(), pop_order={}, partial=True,
        methods=["pop", "inc", "engine"],
        staples={c for c, r in rate.items() if r >= evaldb.STAPLE_RATE
                 and not cards.land[cards.index[c]]})
    return {"backend": backend, "testset": testset, "store": store, "tmp": tmp_path}


def test_split_is_by_date_and_never_leaks(tiny):
    backend, testset = tiny["backend"], tiny["testset"]
    test_ids = {d["deck_id"] for d in testset["decks"]}
    assert len(test_ids) == 12 and all(i.startswith("test-") for i in test_ids)
    mined = {r[0] for r in backend.query("SELECT deck_id FROM corpus_decks")}
    assert len(mined) == 120 and all(i.startswith("train-") for i in mined)
    assert not (mined & test_ids)
    assert testset["skipped_undated"] == 4          # fetched late without a real date
    assert testset["train_decks_mined"] == 120
    assert backend.tables()["card_cooccurrence"] == "main"
    # every pair count is bounded by the number of TRAIN decks of one commander
    assert backend.query("SELECT MAX(co_count) FROM card_cooccurrence")[0][0] <= 60


def test_eval_deck_hides_scores_and_repeats(tiny):
    testset = tiny["testset"]
    deck = testset["decks"][0]
    rec = suggest_eval.eval_deck(deck)
    assert len(rec["hidden"]) == suggest_eval.HOLDOUT
    assert set(rec["hidden"]) <= set(deck["cards"])
    for method in ("pop", "inc", "engine"):
        assert len(rec["ranks"][method]) == suggest_eval.HOLDOUT
        assert not (set(rec["top"][method]) & (set(deck["cards"]) - set(rec["hidden"])))
    assert rec == suggest_eval.eval_deck(deck), "scoring a deck twice must give the same record"
    # the popular core of the pool is in every train deck, so popularity finds hidden cards
    assert any(rec["ranks"]["pop"])


def test_aggregate_render_and_compare(tiny):
    testset = tiny["testset"]
    records = [suggest_eval.eval_deck(d) for d in testset["decks"]]
    summary = suggest_eval.aggregate(records, testset)
    engine = summary["methods"]["engine"]
    assert engine["recall25"]["overall|all"]["n"] == 12 * suggest_eval.HOLDOUT
    assert engine["recall25"]["page fresh|all"]["n"] == 60     # Commander A has a page
    assert engine["recall25"]["page none|all"]["n"] == 60      # Commander B has none
    meta = {"label": "t", "git": "x", "split": SPLIT, "testset": "k", "test_decks": 12,
            "train_decks_mined": 120, "pairs": 1, "seconds": 1.0}
    result = {"meta": meta, "summary": summary,
              "per_deck": suggest_eval.per_deck_compact(records)}
    text = suggest_eval.render(result)
    assert "| engine |" in text and "Partial-deck precision" in text
    same = suggest_eval.compare(result, json.loads(json.dumps(result)))
    assert "+0.0000" in same and "-0." not in same
    other = json.loads(json.dumps(result))
    other["meta"]["testset"] = "different"
    with pytest.raises(SystemExit):
        suggest_eval.compare(result, other)


def test_two_list_adapters(tiny):
    """Plan F7: `core`, `fits` ranked on its own, and `split` (the core cards a user
    sees, then fits without them) come from the real recommend(); no lands in either."""
    from app.suggest import recommend
    cards, store = suggest_eval.G["cards"], tiny["store"]
    pages = set()
    for d in tiny["testset"]["decks"]:
        deck = d["cards"][:40]
        core = suggest_eval.ranked("core", d["commander"], deck, 30)
        fits = suggest_eval.ranked("fits", d["commander"], deck, 30)
        split = suggest_eval.ranked("split", d["commander"], deck, 25)
        n_core = len(suggest_eval.seen(store, d["commander"], deck, 25)["core"])
        shown = core[:n_core]
        assert len(shown) == n_core and fits
        beside = [s["card"]["id"] for s in recommend(
            store, d["commander"], deck, limit=25, core_limit=n_core)["fits"]]
        assert beside == [c for c in fits if c not in shown][:len(beside)]
        assert split == shown + beside and len(split) <= 25
        assert not any(cards.land[cards.index[c]] for c in core + fits)
        pages.add(bool(store.edhrec_for(d["commander"])))
    assert pages == {True, False}                     # Commander B has no page


def test_cache_is_reused(tiny):
    tmp = tiny["tmp"]
    before = sorted(p.name for p in (tmp / "cache").iterdir())
    evaldb.prepare(tmp / "cards.json", tmp / "decks.sqlite", tmp / "edhrec.sqlite", SPLIT,
                   tmp / "cache")
    assert sorted(p.name for p in (tmp / "cache").iterdir()) == before


def test_backend_has_column_across_its_parts(tmp_path, monkeypatch):
    _keep_db(monkeypatch)
    sqlite3.connect(tmp_path / "a.sqlite").executescript("CREATE TABLE t (a TEXT);")
    sqlite3.connect(tmp_path / "b.sqlite").executescript("CREATE TABLE u (b TEXT, c TEXT);")
    backend = evaldb.SqliteBackend([tmp_path / "a.sqlite", tmp_path / "b.sqlite"])
    assert backend.has_column("t", "a") and backend.has_column("u", "c")
    assert not backend.has_column("t", "b") and not backend.has_column("missing", "a")
    backend.install()
    from app import db
    assert db.has_column("u", "b") and not db.has_column("u", "a")


def test_install_is_undone_after_a_test(tmp_path):
    """Review of A2: install() also sets db.has_column, which the tests did not put back,
    so later code in the same process asked a deleted SQLite file (and init_pool,
    connection, cursor stayed refusing when a test installed without monkeypatch)."""
    from app import db
    sqlite3.connect(tmp_path / "a.sqlite").executescript("CREATE TABLE t (a TEXT);")
    before = {k: v for k, v in vars(db).items() if callable(v)}
    with pytest.MonkeyPatch.context() as mp:
        _keep_db(mp)
        evaldb.SqliteBackend([tmp_path / "a.sqlite"]).install()
    after = {k: v for k, v in vars(db).items() if callable(v)}
    assert {k for k in before if after.get(k) is not before[k]} == set()


def test_split_shows_as_many_core_cards_as_the_page_does(tiny, monkeypatch):
    """12 of 25 with an EDHREC page or similar decks, 6 staples with neither (owner's
    decision of 2026-12-23): Commander B has no page."""
    store = tiny["store"]
    paged, bare = (next(d for d in tiny["testset"]["decks"]
                        if bool(store.edhrec_for(d["commander"])) is page) for page in (True, False))
    def n_core(d):
        return len(suggest_eval.seen(store, d["commander"], d["cards"][:40], 25)["core"])
    assert (n_core(paged), n_core(bare)) == (12, 12)
    monkeypatch.setenv("DECKDOCTOR_SIMILAR_DECKS", "off")
    assert (n_core(paged), n_core(bare)) == (12, 6)


def test_split_is_what_recommend_gives_a_page_that_asks_for_that_many(tiny):
    from app.suggest import recommend
    store = tiny["store"]
    for d in tiny["testset"]["decks"]:
        deck = d["cards"][::2]
        res = recommend(store, d["commander"], deck, limit=suggest_eval.TOP)
        seen = [e["card"]["id"] for e in res["core"] + res["fits"]]
        assert suggest_eval.split_list(store, d["commander"], deck, 200)[:len(seen)] == seen


def test_a_run_names_the_commit_it_started_on(monkeypatch):
    """A run takes minutes, and a commit made meanwhile is not what it measured."""
    order = []
    monkeypatch.setattr(suggest_eval, "git_rev", lambda: order.append("commit") or "abc")
    def stop(*_a, **_kw):
        order.append("work")
        raise RuntimeError("far enough")
    monkeypatch.setattr(evaldb, "prepare", stop)
    monkeypatch.setattr(suggest_eval.os, "nice", lambda _n: 0)   # not for the test process
    with pytest.raises(RuntimeError, match="far enough"):
        suggest_eval.main(["--no-save", "--decks", __file__, "--edhrec", __file__])
    assert order == ["commit", "work"]


# ---- the empty deck: nothing chosen but the commander (owner's decision, 2026-12-23) --------
def test_the_empty_deck_is_scored_against_the_whole_real_deck(tiny, monkeypatch):
    """Every card of the real deck but its lands counts, and the method is told none."""
    d = tiny["testset"]["decks"][0]
    nonland = [c for c in d["cards"] if "Land" not in tiny["store"].get(c)["type_line"]]
    told = []

    def fake(_store, commander, deck, limit):
        told.append(list(deck))
        others = [c for c in tiny["store"]._cards if c not in {*d["cards"], commander}]
        return [c for c in [*nonland[:7], *others[:20]] if c not in deck][:limit]
    monkeypatch.setitem(suggest_eval.METHODS, "engine", fake)
    suggest_eval.G["staples"] = set(nonland[:2])
    rec = suggest_eval.eval_deck(d)
    assert told.count([]) == 1
    assert rec["empty"]["engine"] == {"shown": 25, "staple": 2, "nonstaple": 5}


def test_the_empty_deck_in_the_report_and_the_comparison(tiny):
    """Cards of the real deck among the first 25, per deck, and the share of what is shown
    that is right, so that a longer list alone does not look better."""
    testset = tiny["testset"]
    records = [suggest_eval.eval_deck(d) for d in testset["decks"]]
    for r in records:
        r["empty"]["engine"] = {"shown": 10, "staple": 1, "nonstaple": 3}
    summary = suggest_eval.aggregate(records, testset)
    cell = summary["methods"]["engine"]["empty"]["overall"]
    assert cell == {"decks": 12, "shown": 10.0, "all": 4.0, "staple": 1.0, "nonstaple": 3.0,
                    "right": 0.4}
    assert summary["methods"]["engine"]["empty"]["page none"]["decks"] == 6
    # Commander B has complete train decks of its own; one without any is another group.
    assert summary["methods"]["engine"]["empty"]["page none, own decks"]["decks"] == 6
    assert "page none, no decks" not in summary["methods"]["engine"]["empty"]
    none = suggest_eval.aggregate(records, {**testset, "commanders_with_decks": []})
    assert none["methods"]["engine"]["empty"]["page none, no decks"]["decks"] == 6
    old_page = suggest_eval.aggregate(records, {**testset, "fresh_page": []})
    assert old_page["methods"]["engine"]["empty"]["page old"]["decks"] == 6
    meta = {"label": "t", "git": "x", "split": SPLIT, "testset": "k", "test_decks": 12,
            "train_decks_mined": 120, "pairs": 1, "seconds": 1.0}
    old = {"meta": meta, "summary": summary, "per_deck": suggest_eval.per_deck_compact(records)}
    assert "Empty deck" in suggest_eval.render(old)
    new = json.loads(json.dumps(old))
    for r in new["per_deck"].values():
        r["e"]["engine"] = {"shown": 25, "staple": 1, "nonstaple": 5}
    text = suggest_eval.compare(new, old, testset)
    assert "| engine | page none | nonstaple | 3.00 | 5.00 | +2.00 [+2.00, +2.00] |" in text
    assert "| engine | page fresh | staple | 1.00 | 1.00 | +0.00 [+0.00, +0.00] |" in text
    del old["per_deck"][next(iter(old["per_deck"]))]["e"]          # saved before the measure
    assert "page none | nonstaple" not in suggest_eval.compare(new, old, testset)
    assert "page none | nonstaple" not in suggest_eval.compare(old, new, testset)


def test_own_decks_are_the_complete_ones_the_product_gets(tiny):
    """Review by Neon: a commander whose train decks were all cut short counted as one with
    decks of its own, while the index has none of them."""
    backend, testset = tiny["backend"], tiny["testset"]
    kept = {r[0] for r in backend.query("SELECT DISTINCT commander FROM eval_train_decks")}
    assert set(testset["commanders_with_decks"]) == kept == {"cmd-A", "cmd-B"}
    index = tiny["store"].similar_decks()
    assert all(index.own_decks([c]) for c in kept)
