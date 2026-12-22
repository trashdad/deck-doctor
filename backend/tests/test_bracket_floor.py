"""Plan F5: /deck/analyze reports the bracket floor of app/brackets.py, not keywords.

The ten rows of the engine review's table (data/workshop/research/engine/
map-cuts-upgrades.md, Q6), on real cards from the test card file, resolved by name
through the Store. The old keyword heuristic got every row wrong in one direction or the
other: the words "sol ring" gave 3, ten Game Changers gave 2, Thassa's Oracle with
Demonic Consultation gave 2. The floor counts card limits only (Game Changers, Permanent
Fast Mana, two-card combos). Extra turns and mass land denial are not counted, so for
those rows the response must say they were not checked, and may only point at cards to
check by hand, apart from the floor.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import brackets  # noqa: E402
from app.analysis import HAND_CHECK_NOTES, bracket_hand_checks  # noqa: E402
from app.main import app  # noqa: E402
from app.store import get_store  # noqa: E402

client = TestClient(app)
STORE = get_store()
RULES = brackets.rules()
SNAPSHOT = f"list saved {RULES['game_changers_snapshot']['as_of']}"
FILLER = ["Llanowar Elves", "Counterspell", "Lightning Bolt", "Command Tower", "Cultivate"]
EXTRA_TURNS = "extra turns"
LAND_DENIAL = "mass land denial"


def cid(name: str) -> str:
    found = STORE._name_to_id.get(name.lower())
    assert found, f"{name!r} is not in the test card file"
    return found


def analyze(names, commander=None):
    cards = [{"id": cid(n)} for n in names]
    if commander:
        cards.append({"id": cid(commander), "zone": "Commanders"})
    r = client.post("/deck/analyze", json={
        "commander_id": cid(commander) if commander else None, "cards": cards})
    assert r.status_code == 200, r.text
    return r.json()


def floor_of(names, commander=None):
    """(response, bracket_floor) for `names` plus plain filler cards."""
    body = analyze(list(names) + FILLER, commander)
    floor = body["bracket_floor"]
    # Old clients read `bracket` and `bracket_reasons`: the floor and the limits it
    # triggered. They draw every reason as a red flag, so a deck that triggers none gets [].
    assert body["bracket"] == floor["floor"]
    triggered = floor["game_changers"] or floor["fast_mana"] or floor["two_card_combos"]
    assert body["bracket_reasons"] == (floor["reasons"] if triggered else [])
    assert floor["label"] == f"fits the card limits of Bracket {floor['floor']} or higher"
    assert floor["rules"]["effective"] == "2026-12-14"
    return body, floor


def not_checked(floor, topic):
    return [n for n in floor["not_checked"] if n.startswith(topic)]


def hand_check(body, topic):
    rows = [h for h in body["bracket_check_by_hand"] if h["topic"] == topic]
    return rows[0]["cards"] if rows else []


NON_FAST_GC = [n for n in RULES["game_changers_snapshot"]["names"]
               if n not in RULES["permanent_fast_mana"] and n.lower() in STORE._name_to_id]


# ---- the review's ten rows ---------------------------------------------------------
def test_row1_sol_ring_alone_triggers_no_limit():
    body, floor = floor_of(["Sol Ring"])
    assert floor["floor"] == 1 and floor["floor_name"] == "Exhibition"
    assert floor["game_changers"] == [] and floor["fast_mana"] == []
    assert floor["reasons"] == ["no Game Changers and no two-card combos found"]
    assert body["bracket"] == 1 and body["bracket_reasons"] == []    # as before the floor
    assert body["bracket_check_by_hand"] == []


def test_row2_ten_game_changers_is_bracket_5():
    ten = NON_FAST_GC[:10]
    assert len(ten) == 10
    _, floor = floor_of(ten)
    assert floor["floor"] == 5 and floor["floor_name"] == "Unlimited"
    assert floor["game_changers"] == sorted(ten)
    assert "10 Game Changers" in floor["reasons"]
    assert floor["game_changers_source"] == SNAPSHOT


def test_row3_oracle_and_consultation_is_at_least_bracket_4():
    _, floor = floor_of(["Thassa's Oracle", "Demonic Consultation"])
    pair = {"Thassa's Oracle", "Demonic Consultation"}
    assert [c for c in floor["two_card_combos"] if set(c["cards"]) == pair]
    assert floor["floor"] == 4               # two Game Changers alone would allow 3
    assert "2 Game Changers" in floor["reasons"]
    assert any(r.endswith("two-card combo") or r.endswith("two-card combos")
               for r in floor["reasons"])
    if not STORE.spellbook_templates_known:  # old combo tables: say a pair may need more
        assert not_checked(floor, "combo template slots")


def test_row4_chrome_mox_and_mox_diamond_is_bracket_4():
    _, floor = floor_of(["Chrome Mox", "Mox Diamond"])
    assert floor["fast_mana"] == ["Chrome Mox", "Mox Diamond"]
    assert floor["floor"] == 4
    assert "2 Permanent Fast Mana cards" in floor["reasons"]


def test_row5_thran_dynamo_triggers_no_limit():
    _, floor = floor_of(["Thran Dynamo"])
    assert floor["floor"] == 1 and floor["fast_mana"] == []


@pytest.mark.parametrize("card", ["Armageddon", "Winter Orb", "Blood Moon", "Obliterate"])
def test_rows6_7_land_denial_is_not_claimed_as_checked(card):
    body, floor = floor_of([card])
    # The floor counts card limits only; it must not look like a verdict on land denial.
    assert not_checked(floor, LAND_DENIAL), floor["not_checked"]
    assert not any("land" in r.lower() for r in floor["reasons"])
    assert floor["floor"] == 1               # no Game Changer, no combo: nothing counted
    assert hand_check(body, LAND_DENIAL) == [card]
    assert hand_check(body, EXTRA_TURNS) == []


@pytest.mark.parametrize("card", ["Temporal Manipulation", "Time Warp"])
def test_rows8_9_extra_turns_are_not_claimed_as_checked(card):
    body, floor = floor_of([card])
    assert not_checked(floor, EXTRA_TURNS), floor["not_checked"]
    assert not any("turn" in r.lower() for r in floor["reasons"])
    assert floor["floor"] == 1
    assert hand_check(body, EXTRA_TURNS) == [card]
    assert hand_check(body, LAND_DENIAL) == []


def test_row10_two_energy_cards_trigger_no_limit():
    _, floor = floor_of(["Harnessed Lightning", "Longtusk Cub"])
    assert floor["floor"] == 1
    assert floor["reasons"] == ["no Game Changers and no two-card combos found"]


# ---- the command zone --------------------------------------------------------------
def test_a_must_be_commander_combo_counts_only_from_the_command_zone():
    # Commander Spellbook: Prossh, Skyraider of Kher must be the commander for its
    # two-card combo with Food Chain.
    pair = {"Prossh, Skyraider of Kher", "Food Chain"}
    _, led = floor_of(["Food Chain"], commander="Prossh, Skyraider of Kher")
    assert [c for c in led["two_card_combos"] if set(c["cards"]) == pair]
    _, in_99 = floor_of(["Food Chain", "Prossh, Skyraider of Kher"])
    assert not [c for c in in_99["two_card_combos"] if set(c["cards"]) == pair]


def test_a_partner_in_the_commanders_zone_counts_for_a_must_be_commander_combo():
    # Commander Spellbook 3327-4050: Dargo, the Shipwrecker must be a commander for its
    # two-card combo with Phyrexian Altar. Thrasios is the commander_id; Dargo is the
    # partner, sent only as a card in the "Commanders" zone.
    pair = {"Dargo, the Shipwrecker", "Phyrexian Altar"}
    thrasios, dargo, altar = (cid(n) for n in ("Thrasios, Triton Hero",
                                                "Dargo, the Shipwrecker", "Phyrexian Altar"))

    def floor(dargo_zone):
        r = client.post("/deck/analyze", json={"commander_id": thrasios, "cards": [
            {"id": thrasios, "zone": "Commanders"}, {"id": dargo, "zone": dargo_zone},
            {"id": altar}] + [{"id": cid(n)} for n in FILLER]})
        assert r.status_code == 200, r.text
        return r.json()["bracket_floor"]

    led = floor("Commanders")
    assert [c for c in led["two_card_combos"] if set(c["cards"]) == pair]
    assert led["floor"] == 4
    in_99 = floor("Creatures")
    assert not [c for c in in_99["two_card_combos"] if set(c["cards"]) == pair]
    assert in_99["floor"] == 1


def test_an_illegal_command_zone_still_gets_an_analysis():
    # A non-legendary card in the Commanders zone: other endpoints refuse (400); the stats
    # panel still reads the deck, judging combos by commander_id alone. Prossh must be the
    # commander for its combo with Food Chain, so the floor shows commander_id was used.
    sol, prossh, elves = cid("Sol Ring"), cid("Prossh, Skyraider of Kher"), cid("Llanowar Elves")
    r = client.post("/deck/analyze", json={"commander_id": prossh, "cards": [
        {"id": sol}, {"id": cid("Food Chain")},
        {"id": prossh, "zone": "Commanders"}, {"id": elves, "zone": "Commanders"}]})
    assert r.status_code == 200, r.text
    floor = r.json()["bracket_floor"]
    assert [set(c["cards"]) for c in floor["two_card_combos"]] == [
        {"Prossh, Skyraider of Kher", "Food Chain"}]
    assert floor["floor"] == 4


# ---- where the Game Changers came from ---------------------------------------------
def test_card_file_without_the_flag_uses_the_dated_list():
    assert not any("game_changer" in c for c in STORE._cards.values()), \
        "this test expects the test card file to predate the game_changer flag"
    _, floor = floor_of(["Demonic Tutor"])
    assert floor["game_changers_source"] == SNAPSHOT
    assert floor["game_changers"] == ["Demonic Tutor"] and floor["floor"] == 3


@pytest.fixture
def flagged_card_file(monkeypatch):
    """The live Store as if its card file carried Scryfall's flag, set on Sol Ring only:
    the card file is the source of truth once it has the field, even where it disagrees
    with the dated list."""
    sol = cid("Sol Ring")
    monkeypatch.setattr(STORE, "_cards", {k: dict(v, game_changer=(k == sol))
                                          for k, v in STORE._cards.items()})
    for cache in ("_bracket_index", "_bracket_game_changers"):
        monkeypatch.setattr(STORE, cache, None, raising=False)


def test_card_file_with_the_flag_is_the_source(flagged_card_file):
    _, floor = floor_of(["Sol Ring", "Demonic Tutor"])
    assert floor["game_changers_source"] == "card file"
    assert floor["game_changers"] == ["Sol Ring"] and floor["floor"] == 3
    names = {c["name"]: c["game_changer"] for c in client.get("/cards?q=sol ring").json()}
    assert names["Sol Ring"] is True


# ---- the card's own flag -----------------------------------------------------------
def test_cards_carry_the_game_changer_flag():
    by_name = {c["name"]: c for c in client.get("/cards?q=rhystic study").json()}
    assert by_name["Rhystic Study"]["game_changer"] is True
    assert client.get(f"/cards/{cid('Sol Ring')}").json()["game_changer"] is False
    assert client.get(f"/cards/{cid('Demonic Tutor')}").json()["game_changer"] is True


def test_game_changer_lookup_does_not_need_combo_data():
    # Store.get asks for the flag; it must not build the combo index on a Store that
    # has not loaded its combos yet (that index would be cached with no combos).
    class Bare:
        _cards = {"x": {"id": "x", "name": "Demonic Tutor"}}
        _name_to_id = {"demonic tutor": "x"}
    bare = Bare()
    assert brackets.is_game_changer(bare, "x")
    assert getattr(bare, "_bracket_index", None) is None


# ---- cards to check by hand: by wording, never a bracket input -----------------------
def _card(name):
    return STORE.get(cid(name))


@pytest.mark.parametrize("name", ["Armageddon", "Obliterate", "Winter Orb", "Blood Moon",
                                  "Ravages of War", "Wildfire", "Sunder"])
def test_land_denial_wording_on_real_cards(name):
    assert bracket_hand_checks([_card(name)]) == [
        {"topic": LAND_DENIAL, "cards": [name], "note": HAND_CHECK_NOTES[LAND_DENIAL]}]


@pytest.mark.parametrize("name", ["From the Ashes", "Ajani Vengeant"])
def test_land_denial_note_says_what_to_judge(name):
    """Review of 2026-12-22 (C2, check-by-hand list): From the Ashes gives each player a
    basic land for every land it destroys, and Ajani Vengeant's -7 hits one target player.
    Both stay listed, since a person decides, and the note says what to look for."""
    assert [(h["topic"], h["cards"]) for h in bracket_hand_checks([_card(name)])] == [
        (LAND_DENIAL, [name])]
    note = HAND_CHECK_NOTES[LAND_DENIAL]
    assert "one player" in note and "basic land" in note


@pytest.mark.parametrize("name", ["Time Warp", "Temporal Manipulation", "Nexus of Fate",
                                  # "two extra turns"
                                  "Time Stretch", "Teferi, Master of Time"])
def test_extra_turn_wording_on_real_cards(name):
    assert [h["cards"] for h in bracket_hand_checks([_card(name)])] == [[name]]


@pytest.mark.parametrize("name", [
    "Winter Moon",        # players can't untap more than one nonbasic land
    "Back to Basics",     # nonbasic lands don't untap during their controllers' untap steps
    "Hokori, Dust Drinker", "Rising Waters"])
def test_untap_lock_wording_on_real_cards(name):
    assert [(h["topic"], h["cards"]) for h in bracket_hand_checks([_card(name)])] == [
        (LAND_DENIAL, [name])]


@pytest.mark.parametrize("name,topic", [
    # Each has an empty top-level oracle_text; the words are on a face.
    ("Boom // Bust", LAND_DENIAL),                              # Bust: destroy all lands
    ("Twice Upon a Time // Unlikely Meeting", EXTRA_TURNS),
    ("Ultimecia, Time Sorceress // Ultimecia, Omnipotent", EXTRA_TURNS),
    ("The Legend of Kuruk // Avatar Kuruk", EXTRA_TURNS)])
def test_every_face_of_a_multi_face_card_is_read(name, topic):
    card = _card(name)
    assert not card.get("oracle_text") and card.get("card_faces")
    assert [(h["topic"], h["cards"]) for h in bracket_hand_checks([card])] == [(topic, [name])]


@pytest.mark.parametrize("name", [
    "Mungha Wurm",                 # you can't untap more than one land: its controller only
    "Perch Protection",            # gift: an opponent takes the extra turn
    "Eon Frolicker",               # target opponent takes an extra turn
    "Emrakul, the Promised End"])  # that player (the opponent) takes an extra turn
def test_no_hand_check_for_a_drawback_on_its_controller_or_an_opponents_extra_turn(name):
    assert bracket_hand_checks([_card(name)]) == []


def test_a_commander_sent_only_as_commander_id_is_checked_by_hand():
    # Medomai the Ageless: "take an extra turn after this one"; not listed in `cards`.
    r = client.post("/deck/analyze", json={"commander_id": cid("Medomai the Ageless"),
                                           "cards": [{"id": cid("Sol Ring")}]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert hand_check(body, EXTRA_TURNS) == ["Medomai the Ageless"]
    assert body["bracket_floor"]["floor"] == 1       # never a bracket input


@pytest.mark.parametrize("name", ["Strip Mine", "Sol Ring", "Thran Dynamo", "Cyclonic Rift",
                                  "Stranglehold", "Cultivate", "Harnessed Lightning"])
def test_no_hand_check_for_cards_that_only_touch_lands_or_turns(name):
    # Strip Mine destroys one land; Stranglehold stops extra turns rather than granting one.
    assert bracket_hand_checks([_card(name)]) == []


def test_hand_checks_list_each_card_once_in_deck_order():
    cards = [_card(n) for n in ["Time Warp", "Armageddon", "Time Warp", "Temporal Manipulation"]]
    assert [(h["topic"], h["cards"]) for h in bracket_hand_checks(cards)] == [
        (EXTRA_TURNS, ["Time Warp", "Temporal Manipulation"]), (LAND_DENIAL, ["Armageddon"])]
