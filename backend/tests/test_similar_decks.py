"""Similar decks (plan F8): "Fits your deck" also counts what the most alike real decks play.

The index is the product's own (scoring/build_similar_decks.py), built from small hand-made
decks; the Store parts read it through SQLite, as the offline eval does."""

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scoring"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import build_similar_decks as bsd  # noqa: E402
from app import main, similar, suggest  # noqa: E402
from app import store as store_mod  # noqa: E402
from app.similar import SIMILAR_DECKS_ENV, SimilarDecks  # noqa: E402
from app.store import Store  # noqa: E402
from app.suggest import recommend  # noqa: E402
from tests.fixtures.sqlite_db import use_sqlite  # noqa: E402
from tests.test_suggest_combo_bonus import CMD, FAST_MANA  # noqa: E402
from tests.test_suggest_two_lists import DECK, ListsStore, ids, lists_store  # noqa: E402

BLUE, RED, FIVE = 2, 8, 31


def c(*spans) -> list[str]:
    return [f"c{i:03d}" for a, b in spans for i in range(a, b)]


def table(decks, colors=None, extra=()) -> list[tuple]:
    """similar_deck_index's rows for `decks` = [(commander, card ids)]. Every card is blue
    except those `colors` names; four red decks of other cards keep the weights above 0 (a
    card every deck plays says nothing)."""
    colors = {"cmdR": ["R"], **(colors or {})}
    decks = [*decks, *(("cmdR", [f"red{n}-{i}" for i in range(5)]) for n in range(4))]
    names = {x for cmd, deck in decks for x in (cmd, *deck)} | set(extra)
    cards = bsd.Cards([(n, n, "Artifact", colors.get(n, ["U"])) for n in names])
    kept = [(cards.index[cmd], sorted(cards.index[x] for x in deck)) for cmd, deck in decks]
    con = sqlite3.connect(":memory:")
    bsd.write_table(con, bsd.index_arrays(kept, cards, [0.1] * len(cards.ids)))
    return con.execute("SELECT name, dtype, data FROM similar_deck_index").fetchall()


def index(decks, **kw) -> SimilarDecks:
    return SimilarDecks(table(decks, **kw))


def near(ix, given, commanders=("cmdA",), colors=BLUE) -> list[set[str]]:
    """The card sets of the neighbors, most alike first."""
    return [ix.cards_of(n) for _likeness, n in ix.neighbors(given, commanders, colors)]


# ---- the neighbors ---------------------------------------------------------------------
def test_the_decks_that_share_the_most_telling_cards_come_first():
    """Sharing two cards that half the decks play is worth less than one that few play."""
    common = [("cmdA", c((0, 2), (20 + 10 * i, 30 + 10 * i))) for i in range(5)]
    ix = index([*common, ("cmdA", c((5, 6), (80, 90)))])
    got = near(ix, c((0, 2), (5, 6)))
    assert got[0] == set(c((5, 6), (80, 90)))
    assert len(got) == 6


def test_at_most_ten_neighbors_and_only_decks_that_share_a_card():
    ix = index([("cmdA", c((0, 3), (10 + i, 30 + i))) for i in range(15)]
               + [("cmdA", c((100, 120)))])
    assert similar.K == 10
    got = near(ix, c((0, 3)))
    assert len(got) == 10 and set(c((100, 120))) not in got
    assert near(ix, c((200, 210))) == []                 # nobody plays these cards
    assert near(ix, []) == []


def test_other_commanders_of_the_same_colors_join_below_the_threshold(monkeypatch):
    decks = [("cmdA", c((0, 5), (20, 40))), ("cmdA", c((0, 4), (40, 60))),
             ("cmdB", c((0, 6), (60, 80))), ("cmdR", c((0, 6), (80, 100)))]
    ix = index(decks)
    assert similar.THRESHOLD == 100
    assert near(ix, c((0, 6))) == [set(d) for _cmd, d in (decks[2], decks[0], decks[1])]
    monkeypatch.setattr(similar, "THRESHOLD", 2)          # two of its own: enough
    assert near(ix, c((0, 6))) == [set(d) for _cmd, d in decks[:2]]


def test_a_deck_this_one_already_holds_is_no_neighbor():
    """A corpus deck of which this deck has 80%: mostly the person's own published list."""
    own = c((0, 60))
    ix = index([("cmdA", own), ("cmdA", c((12, 72))), ("cmdA", c((13, 73)))])
    assert similar.NEAR_COPY == 0.8
    assert near(ix, own) == [set(c((13, 73)))]            # 47 of 60 shared; 48 are 80%


def test_a_deck_just_begun_keeps_the_decks_that_play_all_its_cards():
    """The rule looks at how much of the corpus deck is here, not at how much of this deck
    is there: with ten cards chosen, the decks that play all ten are the ones to look at."""
    ix = index([("cmdA", c((0, 60))), ("cmdA", c((5, 65)))])
    assert near(ix, c((0, 10))) == [set(c((0, 60))), set(c((5, 65)))]


def test_two_commanders_look_in_the_decks_of_both():
    decks = [("cmdA", c((0, 5), (20, 40))), ("cmdP", c((0, 4), (40, 60))),
             ("cmdX", c((0, 3), (60, 80))), ("cmdB", c((0, 6), (80, 100)))]
    ix = index(decks, colors={"cmdP": ["R"], "cmdX": ["U", "R"]})
    got = near(ix, c((0, 6)), commanders=("cmdA", "cmdP"), colors=BLUE | RED)
    # cmdX has the two commanders' colors together; cmdB, blue alone, has not.
    assert got == [set(d) for _cmd, d in decks[:3]]


def test_an_unknown_commander_still_has_the_decks_of_its_colors():
    ix = index([("cmdA", c((0, 5), (20, 40)))])
    assert near(ix, c((0, 5)), commanders=("brand new",)) == [set(c((0, 5), (20, 40)))]
    assert near(ix, c((0, 5)), commanders=("brand new",), colors=FIVE) == []


def test_picks_count_the_decks_and_weigh_them_by_likeness():
    ix = index([("cmdA", c((0, 10), (20, 30))), ("cmdA", c((0, 5), (25, 35)))])
    found = ix.neighbors(c((0, 10)), ("cmdA",), BLUE)
    picks = ix.played_by(found)
    assert set(picks) == set(c((0, 10), (20, 35)))
    (s1, _), (s2, _) = found
    assert picks["c027"][1] == 2 and picks["c022"][1] == picks["c032"][1] == 1
    # 0.1 is every card's overall play rate here; its power Q discounts popular cards.
    assert picks["c027"][0] == pytest.approx(1 / 0.1 ** similar.Q, rel=1e-5)
    assert picks["c022"][0] == pytest.approx(s1 / (s1 + s2) / 0.1 ** similar.Q, rel=1e-5)


def test_the_numbers_are_the_ones_the_benchmark_chose():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "eval"))
    import similar_decks as bench
    assert (similar.K, similar.THRESHOLD, similar.Q, similar.WEIGHT, similar.NEAR_COPY,
            similar.RATE_FLOOR) == (bench.K, bench.THRESHOLD, bench.Q, bench.W,
                                    bench.NEAR_COPY, bench.RATE_FLOOR)


def changed(rows, name, change):
    """The rows with one array passed through `change`, still the same type and length."""
    def new(dtype, data):
        array = similar.np.frombuffer(data, dtype=dtype).copy()
        change(array)
        return array.tobytes()
    return [(n, t, new(t, d) if n == name else d) for n, t, d in rows]


def put(at, value):
    return lambda array: array.__setitem__(at, value)


@pytest.mark.parametrize("spoil", [
    # Review by Neon: these loaded, and then failed or counted wrong in a request.
    lambda rows: [(n, t, "a\nb" if n == "cards" else d) for n, t, d in rows],
    lambda rows: [(n, t, "text" if n == "flat" else d) for n, t, d in rows],
    lambda rows: [(n, t, 12345 if n == "flat" else d) for n, t, d in rows],
    lambda rows: [(n, "<u2" if n == "cards" else t, d) for n, t, d in rows],
    lambda rows: changed(rows, "norm", put(0, float("inf"))),
    lambda rows: changed(rows, "norm", put(0, -1.0)),
    lambda rows: changed(rows, "norm", put(0, 0.0)),
    lambda rows: changed(rows, "rate", put(0, float("inf"))),
    lambda rows: changed(rows, "rate", put(0, float("nan"))),
    lambda rows: changed(rows, "idf2", put(0, float("nan"))),
    lambda rows: changed(rows, "idf2", put(0, -1.0)),
    lambda rows: changed(rows, "flat", lambda a: put(1, a[0])(a)),     # a card twice in a deck
    lambda rows: changed(rows, "cmd", lambda a: put(slice(None), a[::-1].copy())(a)),
    lambda rows: [(n, t, bytes(d).replace(b"c001", b"c000") if n == "cards" else d)
                  for n, t, d in rows],                                # one card, two numbers
    lambda rows: rows[1:],                                             # an array is missing
    lambda rows: [(n, t, b"" if n == "norm" else d) for n, t, d in rows],
    lambda rows: [(n, t, d[:-1] if n == "flat" else d) for n, t, d in rows],
    lambda rows: [(n, t, b"\xff" * len(d) if n == "flat" else d) for n, t, d in rows],
    lambda rows: [(n, t, b"\xff" * len(d) if n == "off" else d) for n, t, d in rows],
    lambda rows: [(n, "nonsense" if n == "cmd" else t, d) for n, t, d in rows],
    lambda rows: [(n, t, None if n == "cards" else d) for n, t, d in rows],
    lambda rows: [],
])
def test_arrays_that_do_not_belong_together_are_refused(spoil):
    rows = sorted(table([("cmdA", c((0, 20))), ("cmdB", c((5, 25)))]))
    assert len(SimilarDecks(rows)) == 6
    with pytest.raises(ValueError):
        SimilarDecks(spoil(rows))


@pytest.mark.parametrize("norm,idf2", [(1e38, 100.0), (1e-42, 1e-10)])
def test_weights_far_too_large_or_small_still_give_numbers(norm, idf2):
    """Neon's second review: finite in the table, but their product was not (float32), and
    the request failed on 0/0 or on a score that JSON cannot carry."""
    rows = table([("cmdA", c((0, 20))), ("cmdA", c((5, 25)))])
    ix = SimilarDecks(changed(changed(rows, "norm", put(slice(None), norm)),
                              "idf2", put(slice(None), idf2)))
    for near_, count in ((ix.neighbors, ix.played_by), (ix.core_neighbors, ix.shares)):
        picks = count(near_(c((0, 8)), ("cmdA",), BLUE))
        assert picks and all(0.0 < s < 100.0 for s, _n in picks.values())


def test_a_corpus_of_one_deck_loads_and_suggests_nothing():
    """The builder writes it: a card every deck plays weighs 0, and so does the deck."""
    cards = bsd.Cards([(n, n, "Artifact", ["U"]) for n in ("cmdA", *c((0, 20)))])
    con = sqlite3.connect(":memory:")
    bsd.write_table(con, bsd.index_arrays(
        [(cards.index["cmdA"], sorted(cards.index[x] for x in c((0, 20))))], cards,
        [0.1] * len(cards.ids)))
    ix = SimilarDecks(con.execute("SELECT name, dtype, data FROM similar_deck_index").fetchall())
    assert len(ix) == 1
    assert ix.neighbors(c((0, 5)), ("cmdA",), BLUE) == [] == ix.core_neighbors(
        c((0, 5)), ("cmdA",), BLUE)


def test_a_commander_in_two_places_is_refused():
    """Its decks would be looked up in the second place alone."""
    rows = table([("cmdA", c((0, 20))), ("cmdB", c((5, 25))), ("cmdC", c((9, 29)))])
    at = {x: i for i, x in enumerate(bytes(dict((n, d) for n, _t, d in rows)["cards"])
                                     .decode().split("\n"))}
    blue = [at["cmdA"], at["cmdB"], at["cmdA"]]
    with pytest.raises(ValueError, match="sorted"):
        SimilarDecks(changed(rows, "cmd", put(slice(0, 3), blue)))


# ---- "Fits your deck" -------------------------------------------------------------------
# Decks like DECK = ["Have", "Also"]: two of the three play Hidden, which nothing else in
# the store names; all play Friend, which co-occurrence names already.
LIKE = [(CMD, ["Have", "Also", "Hidden", "Friend", "Pad 1", "Pad 2"]),
        (CMD, ["Have", "Also", "Hidden", "Friend", "Pad 3", "Pad 4"]),
        (CMD, ["Have", "Friend", "Pad 5", "Pad 6", "Pad 7", "Pad 8"])]


def with_index(store, decks=LIKE, **kw):
    ix = index(decks, colors={CMD: [], **kw.pop("colors", {})}, **kw)
    store.similar_decks = lambda: ix
    return store


def similar_store(decks=LIKE, edh=None, **kw):
    return with_index(lists_store(edh, extra=["Hidden", *(f"Pad {i}" for i in range(1, 9))],
                                  **kw), decks)


def fits_of(store, **kw):
    kw = {"limit": 40, "core_limit": 0, "explain": True, **kw}
    return {e["card"]["id"]: e for e in recommend(store, CMD, DECK, **kw)["fits"]}


def test_a_card_the_similar_decks_play_is_suggested_and_says_so():
    fits = fits_of(similar_store())
    assert fits["Hidden"]["reasons"] == [
        {"signal": "similar_decks", "value": round(2 / 3, 4),
         "detail": "2 of the 3 decks most like yours play it"}]
    assert "Hidden" not in fits_of(lists_store(extra=["Hidden"]))
    assert not set(fits) & {*DECK, CMD}


@pytest.mark.parametrize("decks,said", [
    (LIKE[:1], "the deck most like yours plays it"),
    ([LIKE[0], LIKE[2]], "1 of the 2 decks most like yours plays it"),
    (LIKE[:2], "both decks most like yours play it"),
    ([(CMD, ["Have", "Also", "Hidden", f"Pad {i}", f"Pad {i + 1}"]) for i in range(1, 8)],
     "all 7 decks most like yours play it"),
])
def test_the_reason_in_plain_words(decks, said):
    reasons = fits_of(similar_store(decks))["Hidden"]["reasons"]
    assert [r["detail"] for r in reasons if r["signal"] == "similar_decks"] == [said]


def test_the_reason_that_added_the_most_comes_first():
    """Friend: co-occurrence and text pairs, and every similar deck plays it."""
    fits = fits_of(similar_store())
    assert [r["signal"] for r in fits["Friend"]["reasons"]] == [
        "similar_decks", "cooccurrence", "synergy"]
    # Niche: no similar deck plays it, so nothing says so.
    assert "similar_decks" not in {r["signal"] for r in fits["Niche"]["reasons"]}


def test_the_score_is_the_weighted_sum_on_the_scale_of_fits():
    """(1 - w) * today's score + w * the picks', the best pick as good as today's best."""
    before, after = fits_of(lists_store()), fits_of(similar_store())
    top = max(e["score"] for e in before.values())
    ix = similar_store().similar_decks()
    picks = ix.played_by(ix.neighbors(DECK, (CMD,), 0))
    best = max(s for card, (s, _n) in picks.items() if card not in DECK)
    w = similar.WEIGHT
    for card, entry in after.items():
        old = before[card]["score"] if card in before else 0.0
        want = (1 - w) * old + w * top * picks.get(card, (0.0, 0))[0] / best
        assert entry["score"] == pytest.approx(want, abs=2e-6), card


def test_core_lands_and_the_old_list_do_not_change():
    plain, mixed = (recommend(s, CMD, DECK, limit=12, explain=True)
                    for s in (lists_store(), similar_store()))
    for key in ("tier", "suggestions", "core", "core_source", "lands"):
        assert json.dumps(plain[key]) == json.dumps(mixed[key]), key
    assert ids(plain["fits"]) != ids(mixed["fits"])
    assert not set(ids(mixed["core"])) & set(ids(mixed["fits"]))


def test_what_may_not_be_suggested_is_not():
    """No land by its front face, no basic, nothing outside the colors, no unknown card, and
    none of them sets the scale: the best card that may be suggested does."""
    bad = ["Tower", "Offcolor", "Unknown", "Basic"]
    decks = [(CMD, [*deck, *bad]) for _cmd, deck in LIKE]
    store = similar_store(decks, types={"Tower": "Land", "Arbor": "Land Creature — Dryad",
                                        "Outpost": "Land", "Offcolor": "Instant",
                                        "Basic": "Basic Land — Island"})
    store._cards["Offcolor"]["color_identity"] = ["R"]
    store._cards.pop("Unknown", None)
    index = store.similar_decks()
    index._discount = index._discount * [5.0 if x in bad else 1.0 for x in index.cards]
    fits = fits_of(store)
    assert "Hidden" in fits and not set(bad) & set(fits)
    # Friend, in all three decks, is the best pick: worth as much as today's best score.
    today = {card: e["score"] for card, e in fits_of(lists_store()).items()}
    w = similar.WEIGHT
    assert fits["Friend"]["score"] == pytest.approx(
        (1 - w) * today["Friend"] + w * max(today.values()), abs=2e-6)


def test_a_spell_with_a_land_on_its_back_can_be_picked():
    fits = fits_of(similar_store([(CMD, [*deck, "Modal"]) for _cmd, deck in LIKE]))
    assert "similar_decks" in {r["signal"] for r in fits["Modal"]["reasons"]}


def test_a_long_list_starts_with_the_short_one():
    store = similar_store()
    long, short = (ids(recommend(store, CMD, DECK, limit=n, core_limit=0)["fits"])
                   for n in (40, 5))
    assert len(short) == 5 and long[:5] == short


def test_combo_pieces_keep_the_rules_they_had():
    """A missing piece of a two-card combo gets no bonus below Bracket 4, similar or not."""
    from tests.test_suggest_combo_bonus import combo
    store = similar_store()
    store._spellbook = [combo("pair", ["Have", "Hidden"])]
    reasons = fits_of(store)["Hidden"]["reasons"]
    assert [r["signal"] for r in reasons] == ["similar_decks"]
    store._cards[FAST_MANA]["game_changer"] = True
    four = recommend(store, CMD, [*DECK, FAST_MANA], limit=40, core_limit=0, explain=True)
    hidden = next(e for e in four["fits"] if e["card"]["id"] == "Hidden")
    assert {r["signal"] for r in hidden["reasons"]} == {"similar_decks", "engine"}


def test_two_commanders_and_their_colors_reach_the_index(monkeypatch):
    seen = []

    class Spy:
        def neighbors(self, *args):
            seen.append(args)
            return []
        core_neighbors = neighbors
        played_by = shares = None                           # no deck found: never called
    store = lists_store(extra=["Second"])
    store._cards[CMD]["color_identity"] = ["U"]
    store._cards["Second"].update(type_line="Legendary Creature", color_identity=["R"])
    store.similar_decks = lambda: Spy()
    recommend(store, CMD, [*DECK, "Second"], partner_ids=["Second"])
    recommend(store, CMD, [CMD, *DECK])
    # A deck of one commander may hold the other as a card, so with two both count as cards.
    assert [(set(given), list(zone), colors) for given, zone, colors in seen] == [
        ({CMD, "Second", *DECK}, [CMD, "Second"], BLUE | RED), (set(DECK), [CMD], BLUE)]


# ---- Core for a commander without an EDHREC page (owner's decision, 2026-12-23) ------------
def core_near(ix, given, commanders=("cmdA",), colors=BLUE) -> list[set[str]]:
    return [ix.cards_of(n) for _likeness, n in ix.core_neighbors(given, commanders, colors)]


def test_core_asks_twenty_decks_of_the_commander_and_of_its_colors(monkeypatch):
    """Always both: Fits leaves the other commanders out once there are THRESHOLD decks."""
    own = [("cmdA", c((0, 3), (10 + i, 30 + i))) for i in range(15)]
    others = [("cmdB", c((0, 3), (60 + i, 80 + i))) for i in range(15)]
    ix = index([*own, *others, ("cmdR", c((0, 3), (100, 120)))])
    monkeypatch.setattr(similar, "THRESHOLD", 1)
    assert similar.CORE_K == 20
    got = core_near(ix, c((0, 3)))
    assert len(got) == 20 and set(c((0, 3), (100, 120))) not in got
    assert sum(set(d) in got for _cmd, d in own) == 15     # doubled, they come first
    assert core_near(ix, []) == [] == core_near(ix, c((200, 210)))


def test_core_counts_a_deck_of_the_same_commander_double():
    """Two equally alike decks: the card this commander's deck plays wins two to one."""
    ix = index([("cmdA", c((0, 5), (20, 40))), ("cmdB", c((0, 5), (40, 60)))])
    assert similar.CORE_OWN_BOOST == 2.0
    found = ix.core_neighbors(c((0, 5)), ("cmdA",), BLUE)
    assert found[0][0] == pytest.approx(2 * found[1][0])
    shares = ix.shares(found)
    # A plain share: not divided by how popular the card is anywhere else.
    assert shares["c020"] == (pytest.approx(2 / 3), 1)
    assert shares["c040"] == (pytest.approx(1 / 3), 1)
    assert shares["c000"] == (pytest.approx(1.0), 2)


def test_a_deck_this_one_already_holds_does_not_fill_core():
    own = c((0, 60))
    ix = index([("cmdA", own), ("cmdA", c((13, 73)))])
    assert core_near(ix, own) == [set(c((13, 73)))]


CORE_CARDS = [f"Core {i:02d}" for i in range(16)]


def no_page(decks, **kw) -> ListsStore:
    """A commander without a page and 30 staples, beside an index of `decks`."""
    many = [(f"Staple {i:02d}", 100 - i) for i in range(30)]
    linked = {"Have": [(f"Linked {i:02d}", 5.0, 0.1) for i in range(30)]}
    names = {x for _cmd, deck in decks for x in deck if x != "Unknown"} - set(DECK)
    return with_index(ListsStore({}, staples=many, cooc=linked, extra=names, **kw), decks)


def test_without_a_page_core_is_what_similar_decks_play():
    """Twelve of the 24 the page asks for, most played first; Fits takes the rest."""
    decks = [(CMD, [*DECK, *CORE_CARDS[:n], f"Pad {n}"]) for n in (16, 12, 10)]
    res = recommend(no_page(decks), CMD, DECK, limit=24, explain=True)
    assert res["core_source"] == "similar_decks"
    assert ids(res["core"]) == CORE_CARDS[:12]
    assert [e["score"] for e in res["core"]] == sorted(
        (e["score"] for e in res["core"]), reverse=True)
    assert res["core"][0]["score"] == 1.0
    assert res["core"][0]["reasons"][0] == {
        "signal": "similar_decks", "value": 1.0,
        "detail": "all 3 decks most like yours play it"}
    assert res["core"][11]["reasons"][0]["detail"] == "2 of the 3 decks most like yours play it"
    assert len(res["fits"]) == 12 and not set(ids(res["core"])) & set(ids(res["fits"]))
    assert all(e["reasons"] == [] for e in recommend(
        no_page(decks), CMD, DECK, limit=24)["core"])


def test_core_from_similar_decks_shows_only_what_may_be_suggested():
    bad = ["Tower", "Offcolor", "Unknown", "Basic", "Dockside Extortionist"]
    decks = [(CMD, [*DECK, *bad, *CORE_CARDS[:12]])] * 2
    store = no_page(decks, types={"Tower": "Land", "Offcolor": "Instant",
                                  "Basic": "Basic Land — Island"})
    store._cards["Offcolor"]["color_identity"] = ["G"]
    res = recommend(store, CMD, DECK, limit=24)
    assert ids(res["core"]) == CORE_CARDS[:12]


def test_a_short_core_is_filled_with_staples_that_say_so():
    """Similar decks name three cards: nine staples follow, each scored below them."""
    res = recommend(no_page([(CMD, [*DECK, *CORE_CARDS[:3]])]), CMD, DECK, limit=24, explain=True)
    assert res["core_source"] == "similar_decks"
    assert ids(res["core"]) == [*CORE_CARDS[:3], *(f"Staple {i:02d}" for i in range(9))]
    assert [e["reasons"][0]["signal"] for e in res["core"]] == (
        ["similar_decks"] * 3 + ["staple"] * 9)
    scores = [e["score"] for e in res["core"]]
    assert scores == sorted(scores, reverse=True) and scores[3] < scores[2]


def test_no_similar_deck_leaves_the_six_staples():
    """No index, no deck that shares a card, or nothing chosen for a commander nobody
    published a deck of: not twelve staples."""
    decks = [(CMD, [*DECK, *CORE_CARDS])]
    bare = no_page(decks)
    bare.similar_decks = lambda: None
    stranger = no_page([(CMD, c((0, 9)))])
    unpublished = no_page([("cmdB", [*DECK, *CORE_CARDS])])
    for store, deck in ((bare, DECK), (bare, []), (stranger, DECK), (unpublished, [])):
        res = recommend(store, CMD, deck, limit=24, explain=True)
        assert res["core_source"] == "color_staple"
        assert ids(res["core"]) == [f"Staple {i:02d}" for i in range(6)]


# ---- nothing chosen yet, no EDHREC page: the commander's own decks (2026-12-23) -----------
# Four decks of CMD: Core 00 to Core 11 are in 4, 3, 2 or 1 of them, Core 12 to 15 in one.
OWN = [(CMD, [*CORE_CARDS[:3], *CORE_CARDS[3:6], *CORE_CARDS[6:9], *CORE_CARDS[9:16]]),
       (CMD, [*CORE_CARDS[:3], *CORE_CARDS[3:6], *CORE_CARDS[6:9]]),
       (CMD, [*CORE_CARDS[:3], *CORE_CARDS[3:6], "Pad 1"]),
       (CMD, [*CORE_CARDS[:3], "Pad 2"])]
OTHER = [("cmdB", [*DECK, *(f"Other {i:02d}" for i in range(12))])] * 5


def own_of(ix, commanders) -> list[set[str]]:
    return [ix.cards_of(n) for _one, n in ix.own_decks(commanders)]


def test_own_decks_are_all_decks_of_the_commander_and_count_the_same():
    decks = [("cmdA", c((i, i + 5))) for i in range(25)]
    ix = index([*decks, ("cmdB", c((0, 5)))])
    assert own_of(ix, ["cmdA"]) == [set(d) for _cmd, d in decks]         # no K, no THRESHOLD
    assert {one for one, _n in ix.own_decks(["cmdA"])} == {1.0}
    assert own_of(ix, ["brand new"]) == []
    assert ix.shares([]) == {} == ix.played_by([])


def test_own_decks_of_two_commanders_are_those_that_play_both():
    decks = [("cmdA", ["cmdP", *c((0, 5))]), ("cmdA", c((5, 10))),
             ("cmdP", ["cmdA", *c((10, 15))]), ("cmdP", c((15, 20)))]
    ix = index(decks)
    assert own_of(ix, ["cmdA", "cmdP"]) == [set(decks[0][1]), set(decks[2][1])]
    assert own_of(ix, ["cmdA", "cmdA"]) == [set(decks[0][1]), set(decks[1][1])]
    assert own_of(ix, ["cmdA", "brand new"]) == []


def test_an_empty_deck_shows_what_the_commanders_own_decks_play():
    """Twelve in Core, those most of its decks play first; the next ones in Fits."""
    res = recommend(no_page([*OWN, *OTHER]), CMD, [], limit=24, explain=True)
    assert res["core_source"] == "commander_decks"
    assert ids(res["core"]) == CORE_CARDS[:12]
    assert [e["score"] for e in res["core"]] == [1.0] * 3 + [0.75] * 3 + [0.5] * 3 + [0.25] * 3
    assert [e["reasons"] for e in res["core"][:10:3]] == [
        [{"signal": "commander_decks", "value": v, "detail": d}] for v, d in (
            (1.0, "all 4 public decks we have for this commander play it"),
            (0.75, "3 of the 4 public decks we have for this commander play it"),
            (0.5, "2 of the 4 public decks we have for this commander play it"),
            (0.25, "1 of the 4 public decks we have for this commander plays it"))]
    # Fits: the six cards of its decks that Core has no room for, nobody else's.
    assert sorted(ids(res["fits"])) == [*CORE_CARDS[12:16], "Pad 1", "Pad 2"]
    assert all(e["reasons"][0]["signal"] == "commander_decks" for e in res["fits"])
    assert all(e["reasons"] == [] for key in ("core", "fits") for e in recommend(
        no_page([*OWN, *OTHER]), CMD, [], limit=24)[key])


@pytest.mark.parametrize("n,playing,said", [
    (1, 1, "the one public deck we have for this commander plays it"),
    (2, 2, "both public decks we have for this commander play it"),
    (2, 1, "1 of the 2 public decks we have for this commander plays it"),
    (7, 7, "all 7 public decks we have for this commander play it"),
    (7, 3, "3 of the 7 public decks we have for this commander play it"),
])
def test_own_decks_in_plain_words(n, playing, said):
    decks = [(CMD, [f"Pad {i}", *(["Hidden"] if i < playing else [])]) for i in range(n)]
    core = {e["card"]["id"]: e["reasons"] for e in recommend(
        no_page(decks), CMD, [], limit=24, explain=True)["core"]}
    assert core["Hidden"] == [
        {"signal": "commander_decks", "value": round(playing / n, 4), "detail": said}]


def test_two_commanders_are_named_as_two():
    store = no_page([(CMD, ["Second", *CORE_CARDS]), (CMD, OTHER[0][1])])
    store._cards["Second"]["type_line"] = "Legendary Creature"
    res = recommend(store, CMD, [], partner_ids=["Second"], limit=24, explain=True)
    assert res["core_source"] == "commander_decks" and set(ids(res["core"])) <= set(CORE_CARDS)
    assert res["core"][0]["reasons"][0]["detail"] == (
        "the one public deck we have for these commanders plays it")


def test_from_the_first_card_on_similar_decks_decide():
    """Lands say nothing about likeness, so a deck of lands alone still counts as empty."""
    lands = {"Tower": "Land", "Forest": "Basic Land — Forest"}
    def store():
        return no_page([*OWN, *OTHER], types=lands)
    empty, some_lands, begun = (recommend(store(), CMD, deck, limit=24, explain=True)
                                for deck in ([], ["Tower", "Forest"], ["Core 00"]))
    assert some_lands["core"] == empty["core"] and some_lands["fits"] == empty["fits"]
    assert begun["core_source"] == "similar_decks"
    assert "commander_decks" not in json.dumps(begun)


def test_an_empty_deck_shows_only_what_may_be_suggested():
    bad = ["Tower", "Offcolor", "Unknown", "Basic"]
    store = no_page([(CMD, [*bad, *deck]) for _cmd, deck in OWN], types={
        "Tower": "Land", "Offcolor": "Instant", "Basic": "Basic Land — Island"})
    store._cards["Offcolor"]["color_identity"] = ["G"]
    res = recommend(store, CMD, [], limit=24)
    assert ids(res["core"]) == CORE_CARDS[:12] and not set(bad) & set(ids(res["fits"]))


def test_an_empty_deck_shows_no_card_that_is_blocked_by_name(monkeypatch):
    monkeypatch.setattr(suggest, "BANLIST", frozenset({"Core 00", "Core 12"}))
    res = recommend(no_page(OWN), CMD, [], limit=24)
    assert ids(res["core"]) == CORE_CARDS[1:12] + ["Core 13"]
    assert "Core 12" not in ids(res["fits"])


def test_own_decks_without_a_card_that_may_be_suggested_leave_the_six_staples():
    store = no_page([(CMD, ["Tower", "Outpost"])], types={"Tower": "Land", "Outpost": "Land"})
    res = recommend(store, CMD, [], limit=24, explain=True)
    assert res["core_source"] == "color_staple" and res["fits"] == []
    assert ids(res["core"]) == [f"Staple {i:02d}" for i in range(6)]


@pytest.mark.parametrize("card,empty", [
    ("Tower", True), ("Land first", True), ("Spell first", False), ("not a card", False)])
def test_what_counts_as_a_card_chosen(card, empty):
    """All but a land by its front face, as the index sees it; an id nobody knows too."""
    store = no_page(OWN, types={"Tower": "Land"}, faces={
        "Land first": ("Land", "Creature"), "Spell first": ("Sorcery", "Land")})
    source = recommend(store, CMD, [card], limit=24)["core_source"]
    assert source == ("commander_decks" if empty else "color_staple")     # no deck plays it


def test_the_reason_that_added_the_most_leads_in_an_empty_deck_too():
    """Both cards are played with the commander, too. All four decks play Core 00: that
    adds more. One of them plays Core 12: there co-occurrence does."""
    store = no_page(OWN)
    store._cooc = {CMD: [("Core 00", 50.0, 0.5), ("Core 12", 50.0, 0.5)]}
    fits = {e["card"]["id"]: [r["signal"] for r in e["reasons"]] for e in recommend(
        store, CMD, [], limit=24, core_limit=0, explain=True)["fits"]}
    assert fits["Core 00"] == ["commander_decks", "cooccurrence"]
    assert fits["Core 12"] == ["cooccurrence", "commander_decks"]
    assert fits["Core 13"] == ["commander_decks"]


def test_two_commanders_nobody_plays_together_are_compared_as_cards():
    """As before own decks were asked: the decks that play one of the two as a card."""
    decks = [(CMD, OTHER[0][1]), ("cmdB", ["Second", *CORE_CARDS])]
    store = with_index(no_page(decks), decks, colors={"cmdB": []})
    store._cards["Second"]["type_line"] = "Legendary Creature"
    res = recommend(store, CMD, [], partner_ids=["Second"], limit=24, explain=True)
    assert res["core_source"] == "similar_decks" and ids(res["core"]) == CORE_CARDS[:12]
    assert res["core"][0]["reasons"][0]["detail"] == "the deck most like yours plays it"


def test_own_decks_with_few_cards_are_filled_up_with_staples():
    res = recommend(no_page([(CMD, CORE_CARDS[:3])]), CMD, [], limit=24, explain=True)
    assert res["core_source"] == "commander_decks"
    assert ids(res["core"]) == [*CORE_CARDS[:3], *(f"Staple {i:02d}" for i in range(9))]


def test_an_empty_deck_changes_nothing_but_core_and_fits(monkeypatch):
    """Not the old single list, not Lands; and with a page, or switched off, nothing."""
    plain = no_page([*OWN, *OTHER])
    plain.similar_decks = lambda: None
    old, new = (recommend(s, CMD, [], limit=24, explain=True)
                for s in (plain, no_page([*OWN, *OTHER])))
    for key in ("tier", "suggestions", "lands"):
        assert json.dumps(old[key]) == json.dumps(new[key]), key
    paged, asked = similar_store(), similar_store()
    asked.similar_decks().own_decks = None                 # calling it would fail
    assert json.dumps(recommend(paged, CMD, [], limit=24, explain=True)) == json.dumps(
        recommend(asked, CMD, [], limit=24, explain=True))


def test_a_caller_that_says_how_many_core_cards_gets_as_many():
    decks = [(CMD, [*DECK, *CORE_CARDS])]
    for n in (0, 3, 14):
        assert ids(recommend(no_page(decks), CMD, DECK, limit=24, core_limit=n)["core"]) == (
            CORE_CARDS[:n])


def test_core_keeps_the_other_reasons_of_a_card():
    """After the count of decks: what else speaks for it, as in the other lists."""
    decks = [(CMD, [*DECK, "Linked 00", "Core 00"])]
    core = {e["card"]["id"]: e["reasons"] for e in recommend(
        no_page(decks), CMD, DECK, limit=24, explain=True)["core"]}
    assert [r["signal"] for r in core["Linked 00"]] == ["similar_decks", "cooccurrence"]
    assert [r["signal"] for r in core["Core 00"]] == ["similar_decks"]


def test_a_commander_with_a_page_never_asks_the_index_for_core():
    store = similar_store()
    ix = store.similar_decks()
    ix.core_neighbors = None                               # calling it would fail
    assert recommend(store, CMD, DECK, limit=24)["core_source"] == "edhrec"


# ---- off, or no table: exactly today ------------------------------------------------------
def _as_json(store, **kw):
    return json.dumps(recommend(store, CMD, DECK, limit=24, explain=True, **kw))


def test_no_index_no_neighbor_or_nothing_to_pick_is_exactly_today():
    today = _as_json(lists_store(extra=["Hidden"]))
    none = lists_store(extra=["Hidden"])
    none.similar_decks = lambda: None
    stranger = with_index(lists_store(extra=["Hidden"]), [(CMD, c((0, 9)))])
    nothing_new = with_index(lists_store(extra=["Hidden"]), [(CMD, ["Have", "Not A Card"])])
    assert _as_json(none) == _as_json(stranger) == _as_json(nothing_new) == today


# ---- the Store and the switch ---------------------------------------------------------------
def _bare_store(monkeypatch, rows) -> Store:
    con = sqlite3.connect(":memory:")
    if rows is not None:
        con.execute("CREATE TABLE similar_deck_index (name TEXT, dtype TEXT, data BLOB)")
        con.executemany("INSERT INTO similar_deck_index VALUES (?,?,?)", rows)
    use_sqlite(monkeypatch, con)
    s = Store.__new__(Store)
    s._load_similar_decks()
    return s


@pytest.fixture(autouse=True)
def switch_unset(monkeypatch):
    monkeypatch.delenv(SIMILAR_DECKS_ENV, raising=False)


def test_the_store_loads_the_table(monkeypatch):
    s = _bare_store(monkeypatch, table(LIKE))
    assert len(s.similar_decks()) == 3 + 4
    assert s.similar_status() == {"optional": True, "status": "on", "decks": 7}


def test_without_the_table_the_store_loads_and_says_so(monkeypatch):
    s = _bare_store(monkeypatch, None)
    assert s.similar_decks() is None
    assert s.similar_status() == {"optional": True, "status": "no table", "decks": 0}


def test_a_table_that_cannot_be_read_is_as_good_as_none(monkeypatch, caplog):
    s = _bare_store(monkeypatch, table(LIKE)[2:])
    assert s.similar_decks() is None
    assert s.similar_status() == {"optional": True, "status": "unreadable", "decks": 0}
    assert "similar_deck_index" in caplog.text


def test_without_numpy_the_store_loads_and_says_so(monkeypatch):
    monkeypatch.setattr(similar, "np", None)
    s = _bare_store(monkeypatch, table(LIKE))
    assert s.similar_decks() is None and s.similar_status()["status"] == "numpy missing"


@pytest.mark.parametrize("value,on", [("off", False), (" OFF ", False), ("0", False),
                                      ("false", False), ("no", False), ("disabled", False),
                                      ("on", True), ("", True), ("typo", True)])
def test_the_switch(monkeypatch, value, on):
    s = _bare_store(monkeypatch, table(LIKE))
    monkeypatch.setenv(SIMILAR_DECKS_ENV, value)
    assert (s.similar_decks() is not None) is on
    assert s.similar_status()["status"] == ("on" if on else "off")


def test_switched_off_the_table_is_not_read(monkeypatch):
    monkeypatch.setenv(SIMILAR_DECKS_ENV, "off")
    s = _bare_store(monkeypatch, table(LIKE))
    assert s.similar_status() == {"optional": True, "status": "off", "decks": 0}
    monkeypatch.delenv(SIMILAR_DECKS_ENV)                  # on again, but nothing was loaded
    assert s.similar_decks() is None and s.similar_status()["status"] == "off"


def test_switched_off_is_exactly_today(monkeypatch):
    s = _bare_store(monkeypatch, table(LIKE, colors={CMD: []}))
    fake = lists_store(extra=["Hidden"])
    fake.similar_decks = s.similar_decks
    assert _as_json(fake) != _as_json(lists_store(extra=["Hidden"]))
    monkeypatch.setenv(SIMILAR_DECKS_ENV, "off")
    assert _as_json(fake) == _as_json(lists_store(extra=["Hidden"]))


def test_health_and_reload_name_it_as_optional(monkeypatch):
    class Loaded:
        scores_loaded, _cards, _edhrec, _spellbook, _engines = True, {"a": 1}, {}, [], []

        def similar_status(self):
            return {"optional": True, "status": "no table", "decks": 0}
    get = lambda: Loaded()  # noqa: E731
    get.cache_clear = lambda: None
    monkeypatch.setattr(main, "get_store", get)
    monkeypatch.setattr(main.db, "reset_pool", lambda: None)
    client = TestClient(main.app)
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert r.json()["similar_decks"] == {"optional": True, "status": "no table", "decks": 0}
    assert main.admin_reload()["similar_decks"]["status"] == "no table"


def test_it_is_not_a_required_table():
    assert "similar_deck_index" not in store_mod.REQUIRED_TABLES
    assert suggest.SIMILAR_SIGNAL == "similar_decks"
