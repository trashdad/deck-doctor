"""The similar-decks benchmark (plan F8): its neighbor rules, its leak guards, its lists.

Run: python -m pytest tools/eval/test_similar_decks.py -q   (no database, no network)
"""

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402

import evaldb  # noqa: E402
import similar_decks as sd  # noqa: E402
import suggest_eval  # noqa: E402
from test_suggest_eval import tiny  # noqa: E402, F401  (the tiny corpus fixture)


class _Cards:
    """200 blue cards, c190 and up lands; commanders cmdA and cmdB (blue), cmdR (red)."""

    def __init__(self):
        self.ids = [f"c{i:03d}" for i in range(200)] + ["cmdA", "cmdB", "cmdR"]
        self.index = {c: i for i, c in enumerate(self.ids)}
        self.ci = [2] * 202 + [8]
        self.land = [190 <= i < 200 for i in range(203)]
        self.basic = [False] * 203


def _c(*spans) -> list[str]:
    return [f"c{i:03d}" for a, b in spans for i in range(a, b)]


def _index(rows):
    """With unrelated decks of another color: a card every train deck plays weighs nothing."""
    return sd.Index(rows + [(f"red{i}", "cmdR", _c((170, 190))) for i in range(4)], _Cards())


def _near(ix, deck, commander="cmdA", **kw):
    kw = {"k": 10, "threshold": 0, "near_copy": 0.8, **kw}
    ids = {ix.cards.index[c] for c in deck}
    return [ix.deck_ids[n] for _s, n in ix.neighbors(ids, frozenset(ids),
                                                     ix.cards.index[commander], **kw)]


def test_a_near_copy_is_dropped_whichever_deck_is_the_smaller():
    """Jaccard misses the subset case: 60 cards inside a list of 100 are 60% of the union."""
    ix = _index([("bigger", "cmdA", _c((0, 100))), ("smaller", "cmdA", _c((0, 50))),
                 ("at-80", "cmdA", _c((12, 72))), ("below-80", "cmdA", _c((13, 73)))])
    assert _near(ix, _c((0, 60))) == ["below-80"]               # 47 of 60 shared: 78%
    assert _near(ix, _c((0, 60)), near_copy=0.6) == []
    # The other way round: the test deck is the bigger one.
    assert "smaller" not in _near(ix, _c((0, 100)))


def test_near_copies_are_judged_on_the_whole_test_deck_not_on_what_is_shown():
    """The cards hidden from the method still make a train deck a near-copy."""
    ix = _index([("copy", "cmdA", _c((0, 60))), ("other", "cmdA", _c((40, 100)))])
    given = {ix.cards.index[c] for c in _c((30, 60))}
    full = frozenset(ix.cards.index[c] for c in _c((0, 60)))
    got = ix.neighbors(given, full, ix.cards.index["cmdA"], k=5, threshold=0, near_copy=0.8)
    assert [ix.deck_ids[n] for _s, n in got] == ["other"]


def test_lands_do_not_make_decks_alike():
    ix = _index([("lands", "cmdA", _c((100, 160), (190, 200))),
                 ("spells", "cmdA", _c((30, 90)))])
    near = _near(ix, _c((0, 60), (190, 200)))
    assert near == ["spells"]                                   # nothing shared: no neighbor


def test_decks_of_the_same_colors_join_only_below_the_threshold():
    rows = [("a1", "cmdA", _c((30, 90))), ("a2", "cmdA", _c((35, 95))),
            ("b1", "cmdB", _c((15, 75))), ("r1", "cmdR", _c((15, 75)))]
    ix, deck = _index(rows), _c((0, 60))
    assert _near(ix, deck, threshold=2) == ["a1", "a2"]
    # b1 is the closest, but another commander's. Red decks never join a blue one.
    assert _near(ix, deck, threshold=3) == ["b1", "a1", "a2"]
    assert _near(ix, deck, threshold=3, k=1) == ["b1"]


def test_shares_are_weighted_by_likeness_and_leave_out_what_cannot_be_suggested():
    ix = _index([("near", "cmdA", _c((20, 80), (190, 195))), ("far", "cmdA", _c((50, 110)))])
    deck = {ix.cards.index[c] for c in _c((0, 60))}
    got = ix.neighbors(deck, frozenset(deck), ix.cards.index["cmdA"], k=5, threshold=0,
                       near_copy=0.8)
    share = {ix.cards.ids[i]: s for i, s in ix.shares(got, deck, ix.cards.index["cmdA"]).items()}
    assert set(share) == set(_c((60, 110)))                     # no deck card, no land
    (s_near, _), (s_far, _) = got
    assert s_near > s_far
    assert share["c070"] == pytest.approx(1.0)                  # both play it
    assert share["c065"] == share["c070"]
    assert share["c090"] == pytest.approx(s_far / (s_near + s_far))


def test_the_train_deck_table_is_filtered_and_holds_no_test_deck(tiny):  # noqa: F811
    backend, testset, cards = tiny["backend"], tiny["testset"], suggest_eval.G["cards"]
    rows = backend.query("SELECT deck_id, commander, cards FROM eval_train_decks")
    assert rows
    ids = [r[0] for r in rows]
    test_ids = {d["deck_id"] for d in testset["decks"]}
    assert len(set(ids)) == len(ids) and not set(ids) & test_ids
    train = {r[0] for r in backend.query("SELECT deck_id FROM corpus_decks")}
    assert set(ids) <= train
    seen = set()
    for _d, cmd, raw in rows:
        deck = json.loads(raw)
        assert cmd in cards.index and cmd not in deck
        assert sum(not cards.basic[cards.index[c]] for c in deck) >= evaldb.MIN_DISTINCT
        assert (cmd, tuple(deck)) not in seen                   # exact duplicates dropped
        seen.add((cmd, tuple(deck)))


def test_an_index_with_a_test_deck_in_it_refuses_to_load(tmp_path):
    part = tmp_path / "p.sqlite"
    con = sqlite3.connect(part)
    con.execute("CREATE TABLE eval_train_decks (deck_id TEXT, commander TEXT, cards TEXT)")
    con.execute("INSERT INTO eval_train_decks VALUES ('t1', 'cmdA', ?)", (json.dumps(_c((0, 60))),))
    con.commit()
    con.close()
    backend = evaldb.SqliteBackend([part])
    assert sd.Index.load(backend, _Cards(), {"other"}).deck_ids == ["t1"]
    with pytest.raises(AssertionError, match="test deck"):
        sd.Index.load(backend, _Cards(), {"t1"})


def test_the_two_methods_are_scored_only_when_named_and_repeat(tiny, monkeypatch):  # noqa: F811
    assert not {"knn", "fits+knn"} & set(suggest_eval.default_methods(None))
    assert suggest_eval.default_methods(["fits", "knn"]) == ["pop", "inc", "fits", "knn"]
    backend, testset, cards = tiny["backend"], tiny["testset"], suggest_eval.G["cards"]
    ix = sd.Index.load(backend, cards, {d["deck_id"] for d in testset["decks"]})
    monkeypatch.setitem(suggest_eval.G, "similar", ix)
    monkeypatch.setitem(suggest_eval.G, "near_copy", 0.8)
    monkeypatch.setitem(suggest_eval.G, "methods", ["fits", "knn", "fits+knn"])
    for d in testset["decks"][:3]:
        rec = suggest_eval.eval_deck(d)
        assert rec == suggest_eval.eval_deck(d)
        land = {c for c in cards.ids if cards.land[cards.index[c]]}
        for name in ("knn", "fits+knn"):
            top = rec["top"][name]
            assert top and len(set(top)) == len(top) and not set(top) & land


def test_the_fusion_is_the_weighted_sum_it_says():
    fits = [("a", 0.8), ("b", 0.4), ("c", 0.2)]
    similar = {"b": 0.5, "d": 0.25}
    got = dict(sd.fuse(fits, similar, 0.5))
    assert got == {"a": 0.5, "b": 0.75, "c": 0.125, "d": 0.25}
    assert [c for c, _s in sd.fuse(fits, similar, 0.0)][:3] == ["a", "b", "c"]
    assert [c for c, _s in sd.fuse(fits, similar, 1.0)][:2] == ["b", "d"]


def test_the_paired_gain_counts_hits_of_the_same_hidden_cards():
    """Two lists of one run: found in the top 25 or not, card by card; whole commanders are
    resampled, so one commander's decks never pretend to be independent."""
    per_deck = {f"d{i}": {"c": f"cmd{i % 5}", "h": ["a", "b"],
                          "r": {"old": [3, 0], "new": [3, 25 if i % 2 else 26]}} for i in range(20)}
    before, after, low, high = sd.paired_gain(per_deck, "new", "old", lambda _c, _card: True)
    assert (before, after) == (0.5, 0.75) and low <= 0.25 <= high and low >= 0.0
    only_a = sd.paired_gain(per_deck, "new", "old", lambda _c, card: card == "a")
    assert only_a == (1.0, 1.0, 0.0, 0.0)
    assert sd.paired_gain(per_deck, "new", "old", lambda _c, _card: False) is None


# ---- the product's index (scoring/build_similar_decks.py, app/similar.py) in the eval --
def _bench(tiny):  # noqa: F811
    backend, testset = tiny["backend"], tiny["testset"]
    return sd.Index.load(backend, suggest_eval.G["cards"],
                         {d["deck_id"] for d in testset["decks"]}, testset["rate"])


def test_the_product_keeps_the_same_decks_and_rates_as_the_benchmark(tiny):  # noqa: F811
    """evaldb.py chooses the train decks by its own fixed filter; the step that ships has to
    choose the same ones from the same corpus, or the eval measures something else."""
    import build_similar_decks as bsd
    backend, testset, cards = tiny["backend"], tiny["testset"], suggest_eval.G["cards"]
    mine = bsd.Cards(evaldb.card_rows(tiny["tmp"] / "cards.json"))
    train = {r[0] for r in backend.query("SELECT deck_id FROM corpus_decks")}
    kept, rate, _dropped = bsd.choose((d for d in bsd.read_decks(
        str(tiny["tmp"] / "decks.sqlite"), mine) if d[0] in train), mine)
    want = [(cmd, {c for c in json.loads(raw) if not cards.land[cards.index[c]]})
            for cmd, raw in backend.query(
                "SELECT commander, cards FROM eval_train_decks ORDER BY deck_id")]
    assert want and [(mine.ids[cmd], {mine.ids[i] for i in deck}) for cmd, deck in kept] == want
    assert {c: round(float(r), 6) for c, r in zip(mine.ids, rate) if r > 0} == testset["rate"]


def test_the_eval_runs_the_products_index_built_from_train_decks_alone(tiny):  # noqa: F811
    backend, store = tiny["backend"], tiny["store"]
    n = backend.query("SELECT COUNT(*) FROM eval_train_decks")[0][0]
    assert store.similar_status() == {"optional": True, "status": "on", "decks": n}
    assert backend.tables()["similar_deck_index"] not in ("main", "part1", "part2")
    for d in tiny["testset"]["decks"]:
        mine = {c for c in d["cards"] if not suggest_eval.G["cards"].land[
            suggest_eval.G["cards"].index[c]]}
        assert not any(store.similar_decks().cards_of(n) == mine for n in range(n))


def test_product_and_benchmark_find_the_same_neighbors_and_shares(tiny, monkeypatch):  # noqa: F811
    """Two programs, one answer: the packed arrays against the benchmark's plain sets."""
    cards, bench = suggest_eval.G["cards"], _bench(tiny)
    product = tiny["store"].similar_decks()
    for d in tiny["testset"]["decks"]:
        full = frozenset(cards.index[c] for c in d["cards"])
        monkeypatch.setitem(suggest_eval.G, "full", full)
        given, cmd = d["cards"][::2], cards.index[d["commander"]]
        want = bench.neighbors({cards.index[c] for c in given}, full, cmd)
        got = product.neighbors(given, [d["commander"]], cards.ci[cmd])
        assert [s for s, _n in got] == pytest.approx([s for s, _n in want], rel=1e-5)
        assert len(got) == sd.K
        shares = {cards.ids[i]: s for i, s in bench.shares(
            want, {cards.index[c] for c in given}, cmd, sd.Q).items()}
        picks = {c: s for c, (s, _n) in product.played_by(got).items() if c not in given}
        assert picks == pytest.approx(shares, rel=1e-5)


def test_the_eval_drops_near_copies_judged_on_the_hidden_cards_too(tiny, monkeypatch):  # noqa: F811
    """The product cannot know the hidden cards; the eval does, and is the stricter one."""
    cards, product = suggest_eval.G["cards"], tiny["store"].similar_decks()
    d = tiny["testset"]["decks"][0]
    colors = cards.ci[cards.index[d["commander"]]]
    monkeypatch.setitem(suggest_eval.G, "full", None)
    best = product.cards_of(product.neighbors(d["cards"][:30], [d["commander"]], colors)[0][1])
    monkeypatch.setitem(suggest_eval.G, "full", frozenset(cards.index[c] for c in best))
    again = product.neighbors(d["cards"][:30], [d["commander"]], colors)
    assert again and all(product.cards_of(n) != best for _s, n in again)


def test_the_near_copy_rule_counts_a_spell_with_a_land_on_its_back(tmp_path):
    """Review by Neon: the index holds these 82 cards, and the guard left them out of the
    test deck: 45 of 55 shared cards were counted as 40 of 55, and the copy stayed."""
    from app.similar import SimilarDecks
    both = [f"both{i:02d}" for i in range(40)] + [f"modal{i}" for i in range(5)]
    train = both + [f"train{i}" for i in range(10)]
    test = both + [f"test{i:02d}" for i in range(20)]
    other = [f"other{i}" for i in range(9)]
    names = sorted({"cmd", *train, *test, *other})
    path = tmp_path / "cards.json"
    path.write_text(json.dumps([
        {"id": n, "name": n, "color_identity": ["U"], "type_line":
         "Sorcery // Land" if n.startswith("modal") else "Artifact"} for n in names]))
    cards = evaldb.Cards(path)
    packed = evaldb.psimilar.Cards(evaldb.card_rows(path))
    con = sqlite3.connect(":memory:")
    evaldb.psimilar.write_table(con, evaldb.psimilar.index_arrays(
        [(packed.index["cmd"], sorted(packed.index[x] for x in deck)) for deck in (train, other)],
        packed, [0.1] * len(names)))
    ix = SimilarDecks(con.execute("SELECT name, dtype, data FROM similar_deck_index").fetchall())
    given = test[10:]                                    # ten cards hidden
    assert len(ix.neighbors(given, ["cmd"], 2)) == 1
    g = {"near_copy": 0.8, "cards": cards, "full": frozenset(cards.index[x] for x in test)}
    assert 45 >= 0.8 * 55 > 40
    assert sd.stricter(ix, g).neighbors(given, ["cmd"], 2) == []
    # An empty deck asks for every deck of the commander: the copy is no answer there either.
    kept = {n for _one, n in sd.stricter(ix, g).own_decks(["cmd"])}
    assert {frozenset(ix.cards_of(n)) for n in kept} == {frozenset(other)}
    assert len(ix.own_decks(["cmd"])) == 2


def test_the_benchmark_and_the_switch_leave_the_products_index_out(tiny, monkeypatch):  # noqa: F811
    """fits+knn mixes similar decks into `fits` itself: with them already inside, they
    would count twice."""
    monkeypatch.delenv("DECKDOCTOR_SIMILAR_DECKS", raising=False)
    store, d = tiny["store"], tiny["testset"]["decks"][0]
    deck = d["cards"][::2]
    with_index = suggest_eval.fits_list(store, d["commander"], deck, 40)
    plain = [c for c, _s in sd.fits_scored(store, d["commander"], deck)][:40]
    assert plain != with_index
    assert "DECKDOCTOR_SIMILAR_DECKS" not in sd.os.environ       # put back as it was
    monkeypatch.setenv("DECKDOCTOR_SIMILAR_DECKS", "off")
    assert suggest_eval.fits_list(store, d["commander"], deck, 40) == plain
