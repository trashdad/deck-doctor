"""The land tools, "Fill in my lands" (/deck/lands) and "Complete my deck" (/deck/complete),
review item Q10 of 2026-12-22.

* A basic land sent once with `quantity` N is N cards: the tools count it so, and add to
  it, so a deck they finish holds exactly the land quota and exactly 100 cards.
* Command Tower, and every land whose text says it adds "one mana of any color in your
  commander's color identity", is offered to any deck of two or more colors (its
  produced-mana list names all five colors, which the price data read as off-color).
* A fetch land whose search names basic land types is offered only when one of those types
  makes a color of the deck ("Search your library for a Plains or Island card" is no use to
  a red deck); a search for "a basic land card" names no type and stays.

Card text comes from the card file; the endpoint tests run the real Store on the test
database (Krenko, Mob Boss is mono-red; Thrasios, Triton Hero is green-blue).
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import config  # noqa: E402
from app.land_fit import fetchable_colors, land_fits, taps_for_commander_colors  # noqa: E402
from app.main import app  # noqa: E402
from app.store import get_store  # noqa: E402

client = TestClient(app)
store = get_store()


@pytest.fixture(scope="module")
def card():
    data = json.loads(Path(config.CARDS_PATH).read_text(encoding="utf-8"))
    cards = data["data"] if isinstance(data, dict) and "data" in data else data
    by_name = {c["name"]: c for c in cards}

    def get(name: str) -> dict:
        if name not in by_name:
            pytest.skip(f"{name} is not in this card file")
        return by_name[name]
    return get


# ---- which lands fit, by the card's own text --------------------------------

@pytest.mark.parametrize("name", ["Command Tower", "Path of Ancestry", "Opal Palace",
                                  "Hidden Hideout"])
def test_commander_identity_lands_fit_two_or_more_colors(card, name):
    c = card(name)
    assert taps_for_commander_colors(c)
    assert land_fits(c, {"U", "G"}) and land_fits(c, {"W", "U", "B", "R", "G"})
    assert not land_fits(c, {"R"})          # one color: a basic does the same job
    assert not land_fits(c, set())          # colorless: it makes no mana at all


@pytest.mark.parametrize("name, colors", [
    ("Flooded Strand", {"W", "U"}),                       # a Plains or Island card
    ("Bloodstained Mire", {"B", "R"}),
    ("Krosan Verge", {"G", "W"}),                         # a Forest card and a Plains card
    ("Bant Panorama", {"G", "W", "U"}),                   # a basic Forest, Plains, or Island
    ("Evolving Wilds", set()),                            # a basic land card: no type named
    ("Myriad Landscape", set()),                          # basic land cards that share a type
    ("Command Tower", set()),                             # no search at all
])
def test_fetchable_colors_read_the_search(card, name, colors):
    assert fetchable_colors(card(name)) == colors


def test_a_fetch_land_fits_only_if_it_finds_a_type_the_deck_uses(card):
    assert not land_fits(card("Flooded Strand"), {"B", "R"})
    assert not land_fits(card("Marsh Flats"), {"U", "G"})
    assert land_fits(card("Polluted Delta"), {"U", "G"})          # finds an Island
    assert land_fits(card("Bloodstained Mire"), {"R"})            # finds a Mountain
    assert land_fits(card("Evolving Wilds"), {"R"})               # any basic land card
    assert not land_fits(card("Flooded Strand"), set())           # colorless deck


@pytest.mark.parametrize("name, fits, refused", [
    # makes all five colors, at a price: worth a slot when it makes four of the deck's
    ("City of Brass", [{"W", "U", "B", "G"}, {"W", "U", "B", "R", "G"}],
     [set(), {"R"}, {"U", "G"}, {"B", "R", "G"}]),
    ("Reflecting Pool", [{"W", "U", "B", "G"}], [{"R"}, {"U", "G"}, {"B", "R", "G"}]),
    # any color an opponent's lands make, at no price: worth it when it makes two
    ("Exotic Orchard", [{"U", "G"}, {"B", "R", "G"}], [set(), {"W"}]),
    # one color's mana in quantity: one-color decks play Nykthos, others hardly
    ("Nykthos, Shrine to Nyx", [{"R"}], [set(), {"U", "G"}, {"W", "U", "B", "R", "G"}]),
    # ... but by the creatures of one type: for a deck built on that type
    ("Three Tree City", [], [set(), {"R"}, {"W", "U"}, {"W", "U", "B", "G"}]),
    # becomes one basic land type: nothing for Wastes, and in one color a basic does it
    ("Multiversal Passage", [{"U", "G"}, {"W", "U", "B"}], [set(), {"R"}]),
    ("Thran Portal", [{"U", "G"}], [set(), {"R"}]),
    # colored mana for certain spells only: for a deck built on them, which no land tool sees
    ("Secluded Courtyard", [], [set(), {"R"}, {"W", "U"}, {"W", "U", "B", "R", "G"}]),
    ("Cavern of Souls", [], [set(), {"R"}, {"W", "U", "R"}, {"W", "U", "B", "G"}]),
    ("Sliver Hive", [], [{"W", "U"}, {"W", "U", "B", "R", "G"}]),
    ("Lilypad Village", [], [{"U"}, {"U", "G"}]),
    # one ability restricted, another free: judged by the colors it makes
    ("White Lotus Hideout", [{"W", "U", "B", "G"}], [{"W", "U"}]),
    # two basics "that share a land type": Wastes has none
    ("Myriad Landscape", [{"R"}, {"U", "G"}], [set()]),
    # makes black alone (its text turns every land into a Swamp)
    ("Urborg, Tomb of Yawgmoth", [{"B"}, {"B", "R"}], [set(), {"R"}, {"U", "G"}]),
    # colorless mana alone, and a basic-like land of the deck's color
    ("Reliquary Tower", [set(), {"R"}, {"U", "G"}], []),
    ("Castle Embereth", [{"R"}, {"B", "R"}], []),
])
def test_which_lands_fit_by_the_mana_they_make(card, name, fits, refused):
    """The produced-mana list (land_meta) and the text. Real decks, share that play the land
    by the commander's number of colors, 0 to 5 (102,921 decks, 2026-12-22): Exotic Orchard
    1, 1, 32, 57, 63, 66%; City of Brass 0, 0, 8, 12, 20, 27%; Nykthos 0, 24, 3, 1, 1, 1%;
    Secluded Courtyard 1, 1, 6, 7, 4, 22%."""
    c = card(name)
    meta = store.land_meta[c["id"]]
    for colors in fits:
        assert land_fits(c, colors, meta), colors
    for colors in refused:
        assert not land_fits(c, colors, meta), colors


def test_a_land_without_price_data_is_judged_by_its_text_alone(card):
    for meta in (None, {}, {"produced_mana": None}, {"produced_mana": []}):
        assert land_fits(card("City of Brass"), {"R"}, meta)
        assert not land_fits(card("Flooded Strand"), {"R"}, meta)


def test_lands_without_card_text_still_fit():
    """A card dict without oracle text (an old record) is judged by nothing new."""
    assert land_fits({"name": "Bare Land", "type_line": "Land"}, {"R"})


# ---- the count: a deck the tools finish has exactly 100 cards ---------------

def _id(name: str) -> str:
    cid = store._name_to_id.get(name.lower())
    if cid is None:
        pytest.skip(f"{name} is not in the test database")
    return cid


def _nonlands(ci: set[str], n: int, skip: set[str]) -> list[str]:
    out = []
    for cid, c in store._cards.items():
        if cid in skip or "Land" in (c.get("type_line") or ""):
            continue
        if set(c.get("color_identity") or []) <= ci:
            out.append(cid)
            if len(out) == n:
                return out
    pytest.skip("not enough nonland cards in the card file")


def _body(commander: str, nonlands: list[str], basic: str, qty: int) -> dict:
    return {"commander_id": _id(commander),
            "cards": [{"id": _id(commander), "zone": "Commanders"}]
            + [{"id": c, "zone": "Utility"} for c in nonlands]
            + [{"id": _id(basic), "zone": "Lands", "quantity": qty}]}


def _added_lands(res: dict) -> int:
    return sum(a["quantity"] for a in res["added"] if "Land" in a["card"]["type_line"])


def test_fill_lands_counts_basics_by_quantity_and_ends_at_100():
    """Krenko, 62 nonland cards and 30 Mountains sent as one entry: 93 cards, 30 lands.
    The tool must add 7 lands and say 100. Counting the Mountains as one card, it added
    36 and the board, which overwrote the 30 Mountains with its own count, ended short."""
    krenko = _id("Krenko, Mob Boss")
    nonlands = _nonlands({"R"}, 62, {krenko})
    r = client.post("/deck/lands", json=_body("Krenko, Mob Boss", nonlands, "Mountain", 30))
    assert r.status_code == 200, r.text
    res = r.json()
    added = sum(a["quantity"] for a in res["added"])
    assert added == 7
    assert 1 + 62 + 30 + added == 100 == res["final_size"]


def test_complete_counts_basics_by_quantity_and_ends_at_100():
    """Krenko, 20 nonland cards and 30 Mountains (one entry): 51 cards. Complete my deck
    must end at exactly 100 with the 37-land quota met: 7 lands, not 36."""
    krenko = _id("Krenko, Mob Boss")
    nonlands = _nonlands({"R"}, 20, {krenko})
    r = client.post("/deck/complete", json=_body("Krenko, Mob Boss", nonlands, "Mountain", 30))
    assert r.status_code == 200, r.text
    res = r.json()
    added = sum(a["quantity"] for a in res["added"])
    assert 1 + 20 + 30 + added == 100 == res["final_size"]
    assert 30 + _added_lands(res) == 37


@pytest.mark.parametrize("nonland, mountains, lands_added, lands_over, nonlands_over", [
    (20, 40, 0, 3, 0),      # 61 cards: 3 lands over 37, so 39 other cards and not 42 (was 103)
    (70, 20, 9, 0, 8),      # 91 cards: 8 others over 62, so 9 lands and not 17 (was 108)
    (62, 37, 0, 0, 0),      # finished
    (70, 45, 0, 8, 8),      # 116 cards: over on both, nothing to add
])
def test_complete_never_adds_past_100_and_says_what_is_over(
        nonland, mountains, lands_added, lands_over, nonlands_over):
    """A deck past the template's lands, or past the other cards that fit beside them, was
    filled as if it were not. What it holds too many of now comes out of the other half."""
    krenko = _id("Krenko, Mob Boss")
    nonlands = _nonlands({"R"}, nonland, {krenko})
    r = client.post("/deck/complete",
                    json=_body("Krenko, Mob Boss", nonlands, "Mountain", mountains))
    assert r.status_code == 200, r.text
    res = r.json()
    start = 1 + nonland + mountains
    assert res["final_size"] == start + sum(a["quantity"] for a in res["added"]) == max(100, start)
    assert _added_lands(res) == lands_added
    assert (res["lands_over"], res["nonlands_over"]) == (lands_over, nonlands_over)


@pytest.mark.parametrize("nonland, mountains, template, added, over", [
    (70, 0, {"land": 37}, 29, 8),        # 71 cards: 29 lands and not 37 (was 108)
    (80, 10, {"land": 37}, 9, 18),       # 91 cards: 9 lands and not 27 (was 118)
    (70, 35, {"land": 37}, 0, 8),        # 106 cards: nothing to add (was 108)
    (1, 0, {"land": 100}, 98, 1),        # a quota past the slots (was 101)
    (62, 30, {"land": 37}, 7, 0),        # room for all of them
])
def test_fill_lands_never_adds_past_100_and_says_why(nonland, mountains, template, added, over):
    """Neon's second review: other cards beyond those that fit beside the template's lands
    were ignored, though Complete my deck counts them. Both tools now stop at 100."""
    body = _body("Krenko, Mob Boss", _nonlands({"R"}, nonland, {_id("Krenko, Mob Boss")}),
                 "Mountain", max(mountains, 1))
    if not mountains:
        body["cards"].pop()
    res = client.post("/deck/lands", json={**body, "template": template}).json()
    start = 1 + nonland + mountains
    assert _added_lands(res) == added and res["final_size"] == start + added
    assert res["nonlands_over"] == over and not res["lands_over"]


def test_fill_lands_leaves_room_for_cards_the_store_does_not_know():
    body = _body("Krenko, Mob Boss", _nonlands({"R"}, 62, {_id("Krenko, Mob Boss")}), "Mountain", 30)
    body["cards"] += [{"id": f"no-such-card-{i}"} for i in range(5)]
    res = client.post("/deck/lands", json=body).json()
    assert res["final_size"] == 100 and _added_lands(res) == 2 and res["nonlands_over"] == 5


def test_complete_with_partners_and_too_many_lands_ends_at_100():
    pair = [_id("Thrasios, Triton Hero"), _id("Vial Smasher the Fierce")]
    nonlands = _nonlands({"G", "U"}, 10, set(pair))
    body = _body("Thrasios, Triton Hero", nonlands, "Forest", 45)
    body["cards"].insert(1, {"id": pair[1], "zone": "Commanders"})
    res = client.post("/deck/complete", json=body).json()
    assert res["final_size"] == 100 and res["lands_over"] == 8
    assert 2 + 10 + 45 + sum(a["quantity"] for a in res["added"]) == 100


def test_a_card_the_store_does_not_know_takes_a_slot():
    """An id missing from the card file (a card newer than it) is still a card in the deck."""
    krenko = _id("Krenko, Mob Boss")
    nonlands = _nonlands({"R"}, 20, {krenko})
    body = _body("Krenko, Mob Boss", nonlands, "Mountain", 37)
    body["cards"] += [{"id": f"no-such-card-{i}"} for i in range(5)]
    res = client.post("/deck/complete", json=body).json()
    assert res["final_size"] == 100 == 1 + 20 + 37 + 5 + sum(a["quantity"] for a in res["added"])


def test_a_deck_already_at_its_quota_by_quantity_gets_no_lands():
    krenko = _id("Krenko, Mob Boss")
    nonlands = _nonlands({"R"}, 62, {krenko})
    r = client.post("/deck/lands", json=_body("Krenko, Mob Boss", nonlands, "Mountain", 37))
    assert r.status_code == 200, r.text
    assert r.json()["added"] == [] and r.json()["final_size"] == 100


# ---- what the tools offer -----------------------------------------------------

def _names(res: dict) -> set[str]:
    return {a["card"]["name"] for a in res["added"]}


def test_command_tower_is_offered_to_a_two_color_deck_not_to_a_mono_color_one():
    two = client.post("/deck/lands", json={"commander_id": _id("Thrasios, Triton Hero"),
                                           "cards": []}).json()
    assert "Command Tower" in _names(two)
    for path in ("/deck/lands", "/deck/complete"):
        mono = client.post(path, json={"commander_id": _id("Krenko, Mob Boss"),
                                       "cards": []}).json()
        assert not {"Command Tower", "Path of Ancestry"} & _names(mono), path


@pytest.mark.parametrize("path", ["/deck/lands", "/deck/complete"])
@pytest.mark.parametrize("commander, colors, never", [
    ("Krenko, Mob Boss", {"R"},
     {"Flooded Strand", "Marsh Flats", "Polluted Delta", "Misty Rainforest"}),
    ("Thrasios, Triton Hero", {"U", "G"},
     {"Marsh Flats", "Arid Mesa", "Bloodstained Mire"}),
])
def test_no_fetch_land_that_finds_nothing_the_deck_uses(path, commander, colors, never):
    res = client.post(path, json={"commander_id": _id(commander), "cards": []}).json()
    for a in res["added"]:
        found = fetchable_colors(a["card"])
        assert not found or found & colors, (a["card"]["name"], commander)
    assert not never & _names(res)


@pytest.mark.parametrize("path", ["/deck/lands", "/deck/complete"])
@pytest.mark.parametrize("commander", ["Kozilek, the Great Distortion", "Krenko, Mob Boss"])
def test_no_land_for_other_colors_in_a_deck_of_one_color_or_none(path, commander):
    """Complete my deck gave colorless Kozilek an Urborg and a City of Brass; Fill in my
    lands did not. One rule now (land_fit.land_fits)."""
    res = client.post(path, json={"commander_id": _id(commander), "cards": []}).json()
    assert res["final_size"] > 30
    assert not {"Urborg, Tomb of Yawgmoth", "Exotic Orchard", "City of Brass",
                "Mana Confluence", "Cavern of Souls"} & _names(res)


@pytest.mark.parametrize("path", ["/deck/lands", "/deck/complete"])
def test_any_color_lands_are_offered_to_a_four_color_deck(path):
    """Fill in my lands refused every land that makes all five colors to a deck of two to
    four; 58% of four-color decks play Exotic Orchard."""
    res = client.post(path, json={"commander_id": _id("Atraxa, Praetors' Voice"),
                                  "cards": []}).json()
    assert "Exotic Orchard" in _names(res)


@pytest.mark.parametrize("path", ["/deck/lands", "/deck/complete"])
@pytest.mark.parametrize("commander", ["Shorikai, Genesis Engine", "Narset, Enlightened Master"])
def test_no_land_for_one_creature_type_in_a_deck_without_one(path, commander):
    """Neon's review of 2aa5145: Shorikai, a Vehicle, was given Secluded Courtyard and
    Unclaimed Territory; Narset Cavern of Souls."""
    names = _names(client.post(path, json={"commander_id": _id(commander), "cards": []}).json())
    assert {"Command Tower", "Exotic Orchard"} <= names
    assert not {"Secluded Courtyard", "Unclaimed Territory", "Cavern of Souls",
                "Three Tree City", "Ancient Ziggurat", "City of Brass"} & names


def test_a_one_color_deck_is_offered_nykthos():
    """24% of real one-color decks play it, second only to War Room. Three Tree City counts
    creatures of one type, which the tool cannot see: 12%, fewer than play what comes next."""
    res = client.post("/deck/lands", json={"commander_id": _id("Krenko, Mob Boss"),
                                           "cards": []}).json()
    assert "Nykthos, Shrine to Nyx" in _names(res) and "Three Tree City" not in _names(res)


# ---- odd templates (Neon's review of 4f88c98) --------------------------------

@pytest.mark.parametrize("land, partners, cards, over", [
    (100, [], [], (0, 0)),                               # more lands than the deck has slots
    (99, ["Vial Smasher the Fierce"], [], (0, 0)),       # two commanders leave 98 slots
    (250, [], [("Mountain", 40)], (0, 0)),
])
def test_a_land_quota_past_the_free_slots_means_all_of_them(land, partners, cards, over):
    """`nonlands_over` said 1 for a deck without a single nonland card. The template panel
    lets a person type any number."""
    lead = "Thrasios, Triton Hero" if partners else "Krenko, Mob Boss"
    body = {"commander_id": _id(lead), "template": {"land": land},
            "cards": [{"id": _id(p), "zone": "Commanders"} for p in partners]
            + [{"id": _id(n), "quantity": q} for n, q in cards]}
    res = client.post("/deck/complete", json=body).json()
    assert (res["lands_over"], res["nonlands_over"]) == over and res["final_size"] == 100
    lands = client.post("/deck/lands", json=body).json()
    assert lands["final_size"] == 100
    assert all("Land" in a["card"]["type_line"] for a in res["added"] + lands["added"])


@pytest.mark.parametrize("path", ["/deck/lands", "/deck/complete", "/deck/cuts?to_100=true"])
@pytest.mark.parametrize("template, says", [
    ({"land": -5}, "land"), ({"synergy": 0, "counters": 0, "tokens": 0}, "synergy")])
def test_a_template_that_makes_no_sense_is_refused(path, template, says):
    """-5 lands reported 5 lands too many in a deck without one; a quota for synergy, the
    overflow, stopped the fill at 70 cards."""
    r = client.post(path, json={"commander_id": _id("Krenko, Mob Boss"), "cards": [],
                                "template": template})
    assert r.status_code == 422 and says in r.json()["detail"]


# ---- how much one request may send (Neon's review of ba179b0) -----------------

@pytest.mark.parametrize("path", ["/deck/lands", "/deck/complete"])
def test_the_land_tools_refuse_a_deck_of_more_than_300_cards(path):
    """50,000 lines of 99 Mountains were expanded into 4,950,000 copies."""
    ask = lambda q: client.post(path, json={  # noqa: E731
        "commander_id": _id("Krenko, Mob Boss"),
        "cards": [{"id": _id("Mountain"), "quantity": 99}] * 3 + [
            {"id": _id("Mountain"), "quantity": q}]})
    assert ask(3).status_code == 200
    r = ask(4)
    assert r.status_code == 400 and r.json()["detail"] == "deck has 301 cards; at most 300 allowed"


@pytest.mark.parametrize("path", ["analyze", "diagnose", "graph", "upgrade-sweep", "combos",
                                  "engines", "complete", "cuts", "recommend", "export"])
def test_no_deck_request_may_have_more_than_1000_lines(path):
    r = client.post(f"/deck/{path}", json={
        "commander_id": _id("Krenko, Mob Boss"), "cards": [{"id": _id("Mountain")}] * 1001})
    assert r.status_code == 422
