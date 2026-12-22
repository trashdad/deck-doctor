"""app/brackets.py: card limits, combo legality, bracket floor. Pure (no database)."""

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "import_spellbook"))

import pytest  # noqa: E402

from app import brackets  # noqa: E402
from app.store import Store  # noqa: E402
from tests.fixtures.sqlite_db import use_sqlite  # noqa: E402

RULES = brackets.rules()
GC_NAMES = RULES["game_changers_snapshot"]["names"]
FAST = RULES["permanent_fast_mana"]


class FakeStore:
    """The four things brackets.py reads from a Store."""

    def __init__(self, names, combos=(), flagged=None, templates_known=True):
        self._cards = {}
        for n in names:
            card = {"id": n, "name": n}
            if flagged is not None:
                card["game_changer"] = n in flagged
            self._cards[n] = card
        self._name_to_id = {n.lower(): n for n in names}
        self._spellbook = [dict(c) for c in combos]
        self.spellbook_templates_known = templates_known

    def get(self, cid):
        return self._cards.get(cid)


def combo(cid, members, templates=(), commander_only=(), extra_copies=0):
    return {"combo_id": cid, "members": list(members), "templates": list(templates),
            "commander_only": list(commander_only), "extra_copies": extra_copies,
            "produces": ["Win the game"]}


ORACLE = combo("oracle", ["Thassa's Oracle", "Demonic Consultation"])
FILLER = [f"Filler {i}" for i in range(30)]


# ---- the rules file ----------------------------------------------------------------
def test_rules_file_is_the_december_2026_update():
    assert RULES["effective"] == "2026-12-14"
    assert len(GC_NAMES) == 59 and len(set(GC_NAMES)) == 59
    assert len(FAST) == 12 and set(FAST) <= set(GC_NAMES)
    assert "Sol Ring" not in GC_NAMES
    assert [RULES["brackets"][str(b)]["name"] for b in brackets.BRACKETS] == [
        "Exhibition", "Battlecruiser", "Clash", "High-Power", "Unlimited"]


@pytest.mark.parametrize("gc,fast,pairs,floor", [
    (0, 0, 0, 1),      # nothing notable (Sol Ring, Thran Dynamo): no limit triggered
    (1, 0, 0, 3),      # any Game Changer leaves Brackets 1 and 2
    (3, 0, 0, 3),
    (4, 0, 0, 4),      # Bracket 3 allows three
    (6, 3, 0, 4),
    (7, 0, 0, 5),      # Bracket 4 allows six
    (10, 0, 0, 5),
    (1, 1, 0, 4),      # one Permanent Fast Mana card: Bracket 4 or higher
    (4, 4, 0, 5),      # Bracket 4 allows three of them
    (0, 0, 1, 4),      # a two-card combo is barred below Bracket 4
])
def test_floor_for_matches_the_card_limits(gc, fast, pairs, floor):
    assert brackets.floor_for(gc, fast, pairs) == floor


# ---- combos ------------------------------------------------------------------------
def test_two_card_means_two_named_cards_and_nothing_else():
    assert brackets.is_two_card(ORACLE)
    assert not brackets.is_two_card(combo("t", ["A", "B"], templates=["a sacrifice outlet"]))
    assert not brackets.is_two_card(combo("3", ["A", "B", "C"]))
    assert not brackets.is_two_card(combo("q", ["A", "B"], extra_copies=1))


def test_combo_status_states():
    three = combo("3", ["A", "B", "C"])
    assert brackets.combo_status(three, {"A", "B", "C"})["state"] == "complete"
    one = brackets.combo_status(three, {"A", "B"})
    assert one["state"] == "one_short" and one["missing"] == ["C"]
    assert brackets.combo_status(three, {"A"})["state"] == "far"


def test_a_template_slot_is_never_complete():
    slot = combo("t", ["A", "B"], templates=["Permanent that can be cast using {C}"])
    full = brackets.combo_status(slot, {"A", "B"})
    assert full["state"] == "needs_template"
    assert full["templates"] == ["Permanent that can be cast using {C}"]
    short = brackets.combo_status(slot, {"A"})
    assert short["state"] == "one_short" and short["templates"], "caller must mention the slot"


def test_must_be_commander_card():
    c = combo("c", ["Cmd", "B"], commander_only=["Cmd"])
    assert brackets.combo_status(c, {"Cmd", "B"}, ["Cmd"])["state"] == "complete"
    assert brackets.combo_status(c, {"B"}, ["Cmd"])["state"] == "one_short"
    # in the 99, or absent while another card commands: this deck cannot have the combo
    assert brackets.combo_status(c, {"Cmd", "B"}, ["Other"])["state"] == "unavailable"
    assert brackets.combo_status(c, {"B"}, ["Other"])["state"] == "unavailable"


# ---- deck facts --------------------------------------------------------------------
def test_sol_ring_alone_triggers_nothing():
    store = FakeStore(["Sol Ring", "Thran Dynamo"] + GC_NAMES + FILLER)
    facts = brackets.deck_facts(store, ["Sol Ring", "Thran Dynamo"] + FILLER, ["Filler 0"])
    assert facts.floor == 1 and not facts.game_changers
    assert facts.gc_source.startswith("list saved")
    assert any("extra turns" in n for n in facts.not_checked), "the floor must say what it skipped"


def test_ten_game_changers_is_bracket_5():
    non_fast = [n for n in GC_NAMES if n not in FAST][:10]
    store = FakeStore(GC_NAMES + FILLER)
    facts = brackets.deck_facts(store, non_fast + FILLER)
    assert len(facts.game_changers) == 10 and facts.floor == 5


def test_chrome_mox_and_mox_diamond_is_bracket_4():
    store = FakeStore(GC_NAMES + FILLER)
    facts = brackets.deck_facts(store, ["Chrome Mox", "Mox Diamond"] + FILLER)
    assert sorted(facts.fast_mana) == ["Chrome Mox", "Mox Diamond"] and facts.floor == 4


def test_oracle_consultation_is_bracket_4():
    store = FakeStore(GC_NAMES + FILLER, combos=[ORACLE])
    facts = brackets.deck_facts(store, ["Thassa's Oracle", "Demonic Consultation"] + FILLER)
    assert [c["combo_id"] for c in facts.two_card_combos] == ["oracle"]
    assert facts.floor == 4                      # two Game Changers alone would allow 3
    as_dict = facts.as_dict(store)
    assert as_dict["label"] == "fits the card limits of Bracket 4 or higher"
    assert as_dict["two_card_combos"][0]["cards"] == ["Thassa's Oracle", "Demonic Consultation"]


def test_card_file_flag_wins_over_the_snapshot():
    # A card file that carries the flag is the source of truth, even where it disagrees.
    store = FakeStore(["Sol Ring", "Rhystic Study", "New Changer"], flagged={"New Changer"})
    facts = brackets.deck_facts(store, ["Rhystic Study", "New Changer"])
    assert facts.game_changers == ("New Changer",) and facts.gc_source == "card file"


def test_fast_mana_does_not_depend_on_an_unrelated_flag():
    # With the card file's flags, Permanent Fast Mana is the named list AND flagged; an
    # unrelated card's flag changes nothing. Without the flags, the named list alone.
    for flagged in (set(), {"Other"}):
        store = FakeStore(["Chrome Mox", "Other"], flagged=flagged)
        assert not brackets.is_fast_mana(store, "Chrome Mox"), flagged
    assert brackets.is_fast_mana(FakeStore(["Chrome Mox", "Other"], flagged={"Chrome Mox"}),
                                 "Chrome Mox")
    assert brackets.is_fast_mana(FakeStore(["Chrome Mox", "Other"]), "Chrome Mox")


def test_unknown_templates_are_reported_not_assumed():
    store = FakeStore(GC_NAMES, combos=[ORACLE], templates_known=False)
    facts = brackets.deck_facts(store, ["Thassa's Oracle", "Demonic Consultation"])
    assert any("template" in n for n in facts.not_checked)
    empty = brackets.deck_facts(FakeStore(GC_NAMES), ["Thassa's Oracle"])
    assert any("no combo data" in n for n in empty.not_checked)


# ---- asserted engines rows ---------------------------------------------------------
def test_an_asserted_engines_row_is_in_spellbook_by_id_or_by_its_named_cards():
    store = FakeStore(GC_NAMES, combos=[ORACLE])
    pair = ["Demonic Consultation", "Thassa's Oracle"]
    assert brackets.in_spellbook(store, {"engine_id": "oracle", "members": ["x", "y"]})
    assert brackets.in_spellbook(store, {"engine_id": "hand-made", "members": pair})
    assert not brackets.in_spellbook(store, {"engine_id": "other", "members": pair[:1]})
    store._spellbook = []                                  # a reload: the answer follows
    assert not brackets.in_spellbook(store, {"engine_id": "oracle", "members": pair})
    assert not brackets.in_spellbook(object(), {"engine_id": "oracle", "members": pair})


def test_an_asserted_engines_row_is_judged_on_its_named_cards():
    row = {"engine_id": "e", "members": ["A", "B"], "asserted": True, "kind": "combo"}
    as_combo = brackets.engine_combo(row)
    assert brackets.is_two_card(as_combo)
    assert brackets.combo_status(as_combo, {"A"})["state"] == "one_short"


# ---- adding a card -----------------------------------------------------------------
def test_adding_the_second_half_of_a_two_card_combo():
    store = FakeStore(GC_NAMES + FILLER, combos=[ORACLE])
    facts = brackets.deck_facts(store, ["Thassa's Oracle"] + FILLER)
    assert facts.floor == 3
    effect = brackets.add_effect(store, facts, "Demonic Consultation")
    assert [c["combo_id"] for c in effect.completes_two_card] == ["oracle"]
    assert effect.floor_after == 4
    assert brackets.violations(effect, 3) == [
        "completes a two-card combo, which Bracket 3 does not allow"]
    assert brackets.violations(effect, 4) == []
    assert brackets.add_effect(store, facts, "Filler 29").floor_after == 3


def test_game_changer_and_fast_mana_limits_on_add():
    store = FakeStore(GC_NAMES + FILLER)
    three = [n for n in GC_NAMES if n not in FAST][:3]
    facts = brackets.deck_facts(store, three + FILLER)
    fourth = brackets.add_effect(store, facts, [n for n in GC_NAMES if n not in FAST][3])
    assert fourth.game_changer and fourth.floor_after == 4
    assert brackets.violations(fourth, 3) == ["Game Changer 4: Bracket 3 allows 3"]
    assert brackets.violations(fourth, 2) == ["Game Changer 4: Bracket 2 allows none"]
    mox = brackets.add_effect(store, brackets.deck_facts(store, FILLER), "Chrome Mox")
    assert mox.fast_mana and mox.floor_after == 4
    assert brackets.violations(mox, 3)[0] == "Permanent Fast Mana: Bracket 3 allows none"
    assert brackets.violations(mox, 4) == []
    # a plain card is never blamed for a deck that is already over a limit
    over = brackets.deck_facts(store, GC_NAMES[:20] + FILLER)
    assert brackets.violations(brackets.add_effect(store, over, "Filler 29"), 3) == []


# ---- importer -> tables -> Store ---------------------------------------------------
RAW = [
    {"id": "two", "status": "OK", "legalities": {"commander": True}, "identity": "U",
     "popularity": 9, "uses": [{"card": {"name": "Alpha"}, "quantity": 1},
                               {"card": {"name": "Beta"}, "quantity": 1}],
     "requires": [], "produces": [{"feature": {"name": "Infinite mana"}}]},
    {"id": "slot", "status": "OK", "legalities": {"commander": True}, "identity": "U",
     "popularity": 99, "uses": [{"card": {"name": "Alpha"}, "quantity": 1},
                                {"card": {"name": "Gamma"}, "quantity": 1,
                                 "mustBeCommander": True}],
     "requires": [{"quantity": 2, "template": {"name": "Creature with haste",
                                                "scryfallQuery": "t:creature kw:haste"}}],
     "produces": []},
]


def test_templates_survive_import_and_reach_the_store(tmp_path, monkeypatch):
    import load_spellbook
    raw = tmp_path / "raw.jsonl"
    raw.write_text("\n".join(json.dumps(v) for v in RAW), encoding="utf-8")
    out = tmp_path / "spellbook.sqlite"
    assert load_spellbook.load(raw, out)["kept"] == 2
    con = sqlite3.connect(out)
    assert con.execute("SELECT template_count FROM combos WHERE combo_id='slot'").fetchone() == (2,)
    assert con.execute("SELECT template_name, quantity, scryfall_query FROM combo_templates"
                       ).fetchall() == [("Creature with haste", 2, "t:creature kw:haste")]

    use_sqlite(monkeypatch, con)
    store = Store.__new__(Store)
    store._name_to_id = {"alpha": "A", "beta": "B", "gamma": "G"}
    store._load_spellbook()
    by_id = {c["combo_id"]: c for c in store._spellbook}
    assert store.spellbook_templates_known
    assert by_id["slot"]["templates"] == ["Creature with haste", "Creature with haste"]
    assert by_id["slot"]["commander_only"] == ["G"]
    assert by_id["two"]["templates"] == [] and by_id["two"]["commander_only"] == []
    assert brackets.is_two_card(by_id["two"]) and not brackets.is_two_card(by_id["slot"])
