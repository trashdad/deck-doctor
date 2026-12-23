"""suggest.recommend: two lists, each scored for its own job (plan F7).

Beside today's `suggestions` (unchanged, for old clients) recommend returns:
  core  - cards most decks of this commander play that the deck lacks, by EDHREC
          inclusion alone; a commander with no page gets the color staples, labelled;
  fits  - cards that go with this deck: co-occurrence, commander synergy, text pairs and
          the combo bonus, no inclusion term; nothing core shows;
  lands - non-basic lands (by the front face), out of the other two, ranked as today.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app import similar, suggest  # noqa: E402
from app.suggest import FITS_WEIGHTS, SPELLBOOK_BONUS, recommend  # noqa: E402
from tests.test_suggest_combo_bonus import CMD, FAST_MANA, FakeStore, combo  # noqa: E402


class ListsStore(FakeStore):
    """FakeStore with type lines, two-faced cards, text pairs, color staples and,
    optionally, the corpus frequency a real Store keeps (`_deck_freq`, `_staples`)."""

    def __init__(self, edh, *, types=None, faces=None, struct=None, staples=(), freq=None,
                 **kw):
        extra = set(kw.pop("extra", ())) | set(types or {}) | set(faces or {})
        extra |= {c for c, _f in staples}
        extra |= {o for pairs in (struct or {}).values() for o, _v in pairs}
        super().__init__(edh, extra=extra, **kw)
        for cid, type_line in (types or {}).items():
            self._cards[cid]["type_line"] = type_line
        for cid, (front, back) in (faces or {}).items():
            self._cards[cid]["type_line"] = f"{front} // {back}"
            self._cards[cid]["card_faces"] = [{"name": f"{cid} front", "type_line": front},
                                              {"name": f"{cid} back", "type_line": back}]
        self._struct = struct or {}
        self._staple_rows = list(staples)
        if freq is not None:
            self._deck_freq = dict(freq)
            self._staples = sorted(freq.items(), key=lambda kv: (-kv[1], kv[0]))

    def synergy_neighbors(self, d, _k):
        return self._struct.get(d, [])

    def staples_for_colors(self, _ci, limit=50, exclude=(), keep=None):
        return [(c, f) for c, f in self._staple_rows
                if c not in exclude and (keep is None or keep(self._cards[c]))][:limit]


DECK = ["Have", "Also"]


def lists_store(edh=None, **kw):
    """A commander page with staples, a niche card, a land, a land creature, a modal
    spell with a land on its back, a card nobody links to the deck, and a combo piece."""
    edh = {"Staple A": (0.0, 0.9), "Staple B": (0.05, 0.8), "Niche": (0.4, 0.1),
           "Tower": (0.0, 0.95), "Lonely": (0.0, 0.7), "Modal": (0.3, 0.2),
           "Piece": (0.1, 0.0), "Arbor": (0.2, 0.3)} if edh is None else edh
    cooc = {"Have": [("Niche", 5.0, 0.1), ("Friend", 3.0, 0.1), ("Piece", 2.0, 0.1),
                     ("Staple A", 1.5, 0.1), ("Tower", 2.0, 0.1), ("Modal", 4.0, 0.1),
                     ("Arbor", 1.2, 0.1)],
            "Also": [("Friend", 6.0, 0.1), ("Niche", 1.1, 0.1)]}
    struct = {"Have": [("Friend", 0.6), ("Text", 0.9)]}
    kw.setdefault("types", {"Tower": "Land", "Arbor": "Land Creature — Forest Dryad",
                            "Outpost": "Land"})
    kw.setdefault("faces", {"Modal": ("Sorcery", "Land")})
    kw.setdefault("staples", [("Sol", 100), ("Outpost", 90), ("Signet", 80), ("Tower", 70)])
    return ListsStore(edh, combos=[combo("trio", ["Have", "Also", "Piece"])], cooc=cooc,
                      struct=struct, **kw)


def ids(entries):
    return [e["card"]["id"] for e in entries]


# ---- old clients: `suggestions` is what it was -----------------------------------------
# Recorded from recommend() at 1cd67cf, before the sections existed, for the requests
# below. The list, its order, scores and reasons must not change.
OLD_SUGGESTIONS = json.loads((Path(__file__).parent / "fixtures" /
                              "suggestions_before_two_lists.json").read_text(encoding="utf-8"))


def old_requests():
    return [("page", 3, True), ("page", 12, True), ("page", 12, False),
            ("none", 12, True), ("none", 3, False)]


@pytest.mark.parametrize("page,limit,explain", old_requests())
def test_suggestions_are_byte_for_byte_what_they_were(page, limit, explain):
    """Apart from the bracket-floor note every entry gained after (raises_floor_to,
    floor_reason: both None here, where no card raises the floor)."""
    store = lists_store() if page == "page" else lists_store(edh={})
    got = recommend(store, CMD, DECK, limit=limit, explain=explain)["suggestions"]
    assert all(e.pop("raises_floor_to") is None and e.pop("floor_reason") is None
               for e in got)
    want = OLD_SUGGESTIONS[f"{page}|{limit}|{explain}"]
    assert json.dumps(got, sort_keys=True) == json.dumps(want, sort_keys=True)


# ---- the three sections ----------------------------------------------------------------
def test_every_response_has_the_three_sections():
    res = recommend(lists_store(), CMD, DECK, limit=12)
    assert {"core", "fits", "lands", "core_source"} <= set(res)
    assert res["core_source"] == "edhrec"


def test_no_card_appears_in_two_sections():
    for limit in (2, 6, 12, 40):
        res = recommend(lists_store(), CMD, DECK, limit=limit, explain=True)
        core, fits, lands = ids(res["core"]), ids(res["fits"]), ids(res["lands"])
        everything = core + fits + lands
        assert len(everything) == len(set(everything)), limit
        assert not set(everything) & (set(DECK) | {CMD})


def test_core_is_inclusion_order_and_nothing_else():
    res = recommend(lists_store(), CMD, DECK, limit=12, core_limit=5, explain=True)
    # Tower (95%) is a land and Arbor a land creature: both go to lands, not core.
    assert ids(res["core"]) == ["Staple A", "Staple B", "Lonely", "Modal", "Niche"]
    assert [e["score"] for e in res["core"]] == [0.9, 0.8, 0.7, 0.2, 0.1]
    for e in res["core"]:
        assert e["reasons"][0]["signal"] == "edhrec_inclusion"


def test_core_ties_go_to_the_more_played_card():
    store = lists_store(edh={"Rare": (0.0, 0.5), "Common": (0.0, 0.5), "Top": (0.0, 0.6)},
                        freq={"Rare": 3, "Common": 40, "Top": 1})
    assert ids(recommend(store, CMD, DECK, limit=6, core_limit=3)["core"]) == [
        "Top", "Common", "Rare"]


def test_core_keeps_the_reasons_it_has_today_with_inclusion_first():
    res = recommend(lists_store(), CMD, DECK, limit=12, core_limit=12, explain=True)
    old = {e["card"]["id"]: e for e in recommend(lists_store(), CMD, DECK, limit=40,
                                                  explain=True)["suggestions"]}
    niche = next(e for e in res["core"] if e["card"]["id"] == "Niche")
    assert [r["signal"] for r in niche["reasons"]][0] == "edhrec_inclusion"
    assert sorted(map(json.dumps, niche["reasons"])) == sorted(
        map(json.dumps, old["Niche"]["reasons"]))


def test_fits_has_no_inclusion_term():
    # Lonely: in 70% of the commander's decks, no synergy, no link to this deck.
    res = recommend(lists_store(), CMD, DECK, limit=20, core_limit=0, explain=True)
    assert "Lonely" not in ids(res["fits"])
    assert "Lonely" in ids(recommend(lists_store(), CMD, DECK, limit=20)["suggestions"])
    # Niche: its fits score is the deck-specific terms alone (no frequency data here,
    # so no popularity discount).
    niche = next(e for e in res["fits"] if e["card"]["id"] == "Niche")
    n = len(set(DECK) | {CMD})
    cooc = suggest.lift_to_norm(5.0) + suggest.lift_to_norm(1.1)
    expected = (FITS_WEIGHTS["edh"] * 0.4 + FITS_WEIGHTS["cooc"] * cooc / n) / sum(
        FITS_WEIGHTS.values())
    assert niche["score"] == pytest.approx(expected, abs=1e-6)
    assert "edhrec_inclusion" in {r["signal"] for r in niche["reasons"]}


def test_inclusion_does_not_change_a_fits_score():
    low = lists_store()
    high = lists_store(edh={**lists_store()._edh, "Niche": (0.4, 0.99)})
    def score(store):
        res = recommend(store, CMD, DECK, limit=20, core_limit=0)
        return next(e["score"] for e in res["fits"] if e["card"]["id"] == "Niche")
    assert score(low) == score(high)


def test_fits_leaves_out_what_core_shows_and_only_that():
    shown = recommend(lists_store(), CMD, DECK, limit=12, core_limit=1)
    assert ids(shown["core"]) == ["Staple A"]
    assert "Staple A" not in ids(shown["fits"])
    # Staple A is linked to the deck (lift 1.5 with Have): with no core it fits.
    assert "Staple A" in ids(recommend(lists_store(), CMD, DECK, limit=12,
                                       core_limit=0)["fits"])


def test_list_lengths():
    res = recommend(lists_store(), CMD, DECK, limit=6)
    assert len(res["core"]) == 3                         # half of limit by default
    assert len(res["fits"]) <= 6 - len(res["core"])
    res = recommend(lists_store(), CMD, DECK, limit=40, core_limit=2)
    assert len(res["core"]) == 2
    assert len(res["fits"]) <= 38 and len(res["lands"]) <= 40
    assert recommend(lists_store(), CMD, DECK, limit=4, core_limit=9)["core"].__len__() == 4


def test_without_a_page_core_shows_six_cards_not_twelve():
    """Owner decision of 2026-12-23. Without an EDHREC page, and without real decks to ask
    (this store has none; tests/test_similar_decks.py has some), Core is generic staples in
    the deck's colors: half as many leave the room to "Fits your deck". With a page: half
    of the list, as before. The page asks for 24."""
    many = [(f"Card {i:02d}", 100 - i) for i in range(30)]
    linked = {"Have": [(f"Linked {i:02d}", 5.0, 0.1) for i in range(30)]}
    def store(edh):
        return ListsStore(edh, staples=many, cooc=linked)
    paged = store({name: (0.0, freq / 100) for name, freq in many})
    for limit, with_page, without in ((24, 12, 6), (25, 12, 6), (12, 6, 3), (60, 30, 15)):
        page = recommend(paged, CMD, DECK, limit=limit)
        none = recommend(store({}), CMD, DECK, limit=limit)
        assert (page["core_source"], none["core_source"]) == ("edhrec", "color_staple")
        assert (len(page["core"]), len(none["core"])) == (with_page, without)
        assert len(none["fits"]) == min(30, limit - without)          # fits takes the rest
        assert suggest.core_length(limit, generic=False) == with_page
        assert suggest.core_length(limit, generic=True) == without
    # A caller that says how many gets as many, page or not.
    assert len(recommend(store({}), CMD, DECK, limit=24, core_limit=12)["core"]) == 12


def test_lands_by_the_front_face_ranked_as_today():
    res = recommend(lists_store(), CMD, DECK, limit=40, core_limit=10, explain=True)
    lands = ids(res["lands"])
    assert {"Tower", "Arbor"} <= set(lands)
    assert "Modal" not in lands                          # a sorcery with a land on its back
    assert "Modal" in ids(res["core"]) + ids(res["fits"])
    old = recommend(lists_store(), CMD, DECK, limit=40, explain=True)["suggestions"]
    old_order = [e["card"]["id"] for e in old if e["card"]["id"] in set(lands)]
    assert lands[:len(old_order)] == old_order
    old_score = {e["card"]["id"]: e["score"] for e in old}
    for e in res["lands"]:
        if e["reasons"][0]["signal"] != "staple":       # a staple fill sits below its list
            assert e["score"] == old_score[e["card"]["id"]]
    for section in ("core", "fits"):
        assert not {"Tower", "Arbor", "Outpost"} & set(ids(res[section]))


def test_lands_fill_from_land_staples_when_short():
    res = recommend(lists_store(), CMD, DECK, limit=12, explain=True)
    lands = ids(res["lands"])
    assert "Outpost" in lands and "Sol" not in lands and "Signet" not in lands
    outpost = next(e for e in res["lands"] if e["card"]["id"] == "Outpost")
    assert outpost["reasons"][0]["signal"] == "staple"
    assert lands.index("Outpost") > max(lands.index("Tower"), lands.index("Arbor"))


def test_staple_fills_filter_before_they_count():
    """Review E: the fill read a fixed number of staples and then dropped the ones of the
    wrong kind, so a color whose top staples are lands left Core short, and one whose top
    staples are not left Lands short."""
    spells, lands = [f"Spell {i:03}" for i in range(200)], [f"Land {i:03}" for i in range(200)]
    types = {**{c: "Land" for c in lands}, **{c: "Artifact" for c in spells}}
    for first, second, section, wanted in ((lands, spells, "core", spells),
                                           (spells, lands, "lands", lands)):
        rows = [(c, 1000 - i) for i, c in enumerate(first + second)]
        res = recommend(ListsStore({}, types=types, staples=rows), CMD, [], limit=12,
                        core_limit=6, explain=True)
        assert ids(res[section]) == wanted[:6 if section == "core" else 12]


def test_no_page_commander_core_is_the_labelled_fallback():
    res = recommend(lists_store(edh={}), CMD, DECK, limit=12, explain=True)
    assert res["core_source"] == "color_staple"
    assert ids(res["core"]) == ["Sol", "Signet"]          # Outpost and Tower are lands
    for e in res["core"]:
        assert e["reasons"][0]["signal"] == "staple"
        assert "generic fallback" in e["reasons"][0]["detail"]
    assert "Friend" in ids(res["fits"])                   # the deck's own signals still count
    assert not set(ids(res["core"])) & set(ids(res["fits"]))


def test_explain_false_gives_no_reasons_in_any_section():
    res = recommend(lists_store(), CMD, DECK, limit=12)
    for section in ("core", "fits", "lands"):
        assert res[section] and all(e["reasons"] == [] for e in res[section]), section


# ---- the lead reason is the term that contributed most to the section's score ----------
def test_fits_leads_with_its_largest_term():
    res = recommend(lists_store(), CMD, DECK, limit=20, core_limit=0, explain=True)
    for e in res["fits"]:
        a = {r["signal"]: r["value"] for r in e["reasons"]}
        parts = {"edhrec": FITS_WEIGHTS["edh"] * a.get("edhrec", 0.0),
                 "cooccurrence": FITS_WEIGHTS["cooc"] * a.get("cooccurrence", 0.0),
                 "synergy": FITS_WEIGHTS["struct"] * a.get("synergy", 0.0),
                 "engine": FITS_WEIGHTS["engine"] * a.get("engine", 0.0)}
        assert e["reasons"][0]["signal"] == max(parts, key=parts.get), e["card"]["id"]


def test_lands_lead_with_their_largest_term():
    res = recommend(lists_store(), CMD, DECK, limit=12, explain=True)
    arbor = next(e for e in res["lands"] if e["card"]["id"] == "Arbor")
    # today's score: 0.3 x 30% inclusion (0.09) beats 0.7 x 0.45 x 0.2 synergy (0.063),
    # though today's reason order puts synergy first
    assert [r["signal"] for r in arbor["reasons"]][:2] == ["edhrec_inclusion", "edhrec"]


# ---- sections follow the combo rules of `suggestions` ----------------------------------
def fits_of(store, deck, limit=20):
    res = recommend(store, CMD, deck, limit=limit, core_limit=0, explain=True)
    return {e["card"]["id"]: e for e in res["fits"]}


def bonus_reason(entry):
    return next((r for r in entry["reasons"] if r["signal"] == "engine"), None)


def test_fits_two_card_completion_below_bracket_4_gets_no_bonus():
    store = ListsStore({"Piece": (0.1, 0.0)}, combos=[combo("pair", ["Have", "Piece"])])
    got = fits_of(store, ["Have"])
    assert "Piece" in got and bonus_reason(got["Piece"]) is None


def test_fits_two_card_completion_in_a_bracket_4_deck_gets_the_bonus():
    store = ListsStore({"Piece": (0.1, 0.0)}, combos=[combo("pair", ["Have", "Piece"])])
    got = fits_of(store, ["Have", FAST_MANA])
    assert bonus_reason(got["Piece"])["value"] == SPELLBOOK_BONUS


def test_fits_template_slot_gets_no_bonus():
    store = ListsStore({"Piece": (0.1, 0.0)},
                       combos=[combo("t", ["Have", "Also", "Piece"], templates=["Any outlet"])])
    assert bonus_reason(fits_of(store, ["Have", "Also"])["Piece"]) is None


def test_fits_at_most_three_cards_on_the_bonus_alone():
    fill = {f"Fill {i}": (0.3 - 0.01 * i, 0.0) for i in range(6)}
    pieces = {f"Piece {i}": (0.10 - 0.01 * i, 0.0) for i in range(5)}
    store = ListsStore({**fill, **pieces},
                       combos=[combo(f"t{i}", ["Have", "Also", p]) for i, p in enumerate(pieces)])
    got = fits_of(store, ["Have", "Also"], limit=6)
    assert [c for c in got if c.startswith("Piece")] == ["Piece 0", "Piece 1", "Piece 2"]
    assert [c for c in got if c.startswith("Fill")] == ["Fill 0", "Fill 1", "Fill 2"]
    assert all(bonus_reason(got[c]) for c in ("Piece 0", "Piece 1", "Piece 2"))


def test_a_bonus_stripped_in_one_section_still_counts_in_another():
    """_rank_with_cap clears the combo bonus of a card it ranks without it. Each section
    ranks its own copy: a card stripped in `suggestions` keeps its bonus in `fits`."""
    # fills: inclusion only, so they rank in `suggestions` (0.3 x 20% = 0.06, between a
    # piece's 0.03 without its bonus and 0.15 with it) and are absent from `fits`
    fill = {f"Fill {i}": (0.0, 0.2 - 0.001 * i) for i in range(6)}
    pieces = {f"Piece {i}": (0.10 - 0.01 * i, 0.0) for i in range(5)}
    store = ListsStore({**fill, **pieces},
                       combos=[combo(f"t{i}", ["Have", "Also", p]) for i, p in enumerate(pieces)])
    res = recommend(store, CMD, ["Have", "Also"], limit=20, core_limit=0, explain=True)
    sugg = {e["card"]["id"]: e for e in res["suggestions"]}
    fits = {e["card"]["id"]: e for e in res["fits"]}
    # suggestions: three promotions, then Piece 3 and 4 on their no-bonus score
    assert [c for c in pieces if bonus_reason(sugg[c]) is None] == ["Piece 3", "Piece 4"]
    # fits: no card without a bonus outscores them, so none is a promotion; all keep it
    assert list(fits) == list(pieces)
    assert all(bonus_reason(fits[c])["value"] == SPELLBOOK_BONUS for c in pieces)


def test_core_keeps_a_combo_reason_that_suggestions_stripped():
    fill = {f"Fill {i}": (0.0, 0.2 - 0.001 * i) for i in range(6)}
    pieces = {f"Piece {i}": (0.10 - 0.01 * i, 0.05) for i in range(5)}
    store = ListsStore({**fill, **pieces},
                       combos=[combo(f"t{i}", ["Have", "Also", p]) for i, p in enumerate(pieces)])
    res = recommend(store, CMD, ["Have", "Also"], limit=20, core_limit=20, explain=True)
    sugg = {e["card"]["id"]: e for e in res["suggestions"]}
    core = {e["card"]["id"]: e for e in res["core"]}
    assert [c for c in pieces if bonus_reason(sugg[c]) is None] == ["Piece 3", "Piece 4"]
    assert all(bonus_reason(core[c])["value"] == SPELLBOOK_BONUS for c in pieces)
    assert all(core[c]["reasons"][0]["signal"] == "edhrec_inclusion" for c in pieces)


# ---- disclosure: an entry that would raise the deck's bracket floor says so ------------
# Game Changers and Permanent Fast Mana by the rules file's dated list (these stand-in
# cards carry no game_changer field): Cyclonic Rift is a Game Changer, Ancient Tomb and
# Chrome Mox are Game Changers and Permanent Fast Mana. The deck has none: floor 1.
FLOOR_FIELDS = ("raises_floor_to", "floor_reason")


def floor_store():
    edh = {**lists_store()._edh, "Cyclonic Rift": (0.0, 0.6), "Ancient Tomb": (0.0, 0.5),
           FAST_MANA: (0.1, 0.3), "Pair Piece": (0.2, 0.0)}
    store = lists_store(edh=edh, types={"Tower": "Land", "Arbor": "Land Creature — Forest Dryad",
                                        "Outpost": "Land", "Ancient Tomb": "Land"})
    store._spellbook.append(combo("pair", ["Have", "Pair Piece"]))
    return store


def floor_requests():
    return [(12, None, True), (6, 2, False), (40, 10, True)]


def strip_floor(res):
    return {k: ([{f: v for f, v in e.items() if f not in FLOOR_FIELDS} for e in v]
                 if isinstance(v, list) else v) for k, v in res.items()}


SECTIONS_BEFORE = json.loads((Path(__file__).parent / "fixtures" /
                              "sections_before_floor_notes.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("limit,core_limit,explain", floor_requests())
def test_the_floor_note_changes_no_order_score_or_reason(limit, core_limit, explain):
    """Recorded before the note existed (d88dd9e): every section, stripped of the note,
    is what it was."""
    res = recommend(floor_store(), CMD, DECK, limit=limit, core_limit=core_limit,
                    explain=explain)
    for section in ("suggestions", "core", "fits", "lands"):
        assert all(set(FLOOR_FIELDS) <= set(e) for e in res[section]), section
    want = SECTIONS_BEFORE[f"{limit}|{core_limit}|{explain}"]
    assert json.dumps(strip_floor(res), sort_keys=True) == json.dumps(want, sort_keys=True)


def notes(res):
    return {e["card"]["id"]: (e["raises_floor_to"], e["floor_reason"])
            for section in ("suggestions", "core", "fits", "lands") for e in res[section]}


def test_a_game_changer_says_it_raises_the_floor():
    res = recommend(floor_store(), CMD, DECK, limit=12)
    assert "Cyclonic Rift" in ids(res["core"])
    assert notes(res)["Cyclonic Rift"] == (
        3, "Game Changer: the deck would then fit Bracket 3 or higher")


def test_fast_mana_says_both_and_a_land_carries_it_too():
    res = recommend(floor_store(), CMD, DECK, limit=12)
    assert "Ancient Tomb" in ids(res["lands"]) and FAST_MANA in ids(res["core"])
    for cid in ("Ancient Tomb", FAST_MANA):
        assert notes(res)[cid] == (
            4, "Permanent Fast Mana, Game Changer: the deck would then fit Bracket 4 or higher")


def test_a_two_card_completion_names_the_other_card():
    res = recommend(floor_store(), CMD, DECK, limit=12)
    assert "Pair Piece" in ids(res["fits"])
    assert notes(res)["Pair Piece"] == (
        4, "completes a two-card combo with Have: the deck would then fit Bracket 4 or higher")


def test_a_card_that_completes_two_combos_names_both_partners():
    """Review E: "with A or B" read as if one of them were enough to know; the card makes a
    two-card combo with each."""
    from types import SimpleNamespace
    from app import brackets
    store = SimpleNamespace(get=lambda cid: {"name": cid.title()})
    facts = SimpleNamespace(floor=2)

    def note(*others):
        combos = tuple({"members": ["new", o]} for o in others)
        return brackets.raise_note(store, facts, brackets.AddEffect(
            card_id="new", game_changer=False, fast_mana=False, completes_two_card=combos,
            floor_after=4))
    tail = ": the deck would then fit Bracket 4 or higher"
    assert note("ann") == "completes a two-card combo with Ann" + tail
    assert note("bob", "ann") == "completes two-card combos with Ann and Bob" + tail
    assert note("cy", "bob", "ann") == "completes two-card combos with Ann, Bob and Cy" + tail


def test_cards_that_raise_nothing_carry_none():
    got = notes(recommend(floor_store(), CMD, DECK, limit=12))
    for cid in ("Staple A", "Niche", "Tower", "Piece"):       # Piece completes a three-card one
        assert got[cid] == (None, None), cid


def test_a_deck_already_at_the_floor_is_told_nothing():
    """A Game Changer in a deck that already fits Bracket 4 (Chrome Mox) raises nothing."""
    res = recommend(floor_store(), CMD, [*DECK, FAST_MANA], limit=12)
    assert notes(res)["Cyclonic Rift"] == (None, None)
    assert notes(res)["Pair Piece"] == (None, None)


# ---- what How We Calc and the README say about the weights ---------------------------------
def test_the_weights_are_what_how_we_calc_says():
    """HowWeCalcModal.tsx and README section 4 say: EDHREC counts for the most in the one
    blended list (and so in Lands); in Fits your deck, what similar decks play does, and
    after that being played with your cards."""
    w, inc = suggest.WEIGHTS, suggest.INCLUSION_WEIGHT
    blended = {"EDHREC": inc + (1 - inc) * w["edh"], "played with": (1 - inc) * w["cooc"],
               "texts": (1 - inc) * w["struct"], "combo": w["engine"]}
    assert {k: round(v, 3) for k, v in blended.items()} == {
        "EDHREC": 0.615, "played with": 0.21, "texts": 0.105, "combo": 0.1}
    assert similar.WEIGHT == 0.6
    assert FITS_WEIGHTS == {"cooc": 0.45, "edh": 0.27, "struct": 0.18, "engine": 0.10}
    assert suggest.SPELLBOOK_BONUS_ONLY_CAP == 3
