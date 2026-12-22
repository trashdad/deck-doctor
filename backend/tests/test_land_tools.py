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


def test_lands_without_card_text_still_fit():
    """A card dict without oracle text (an old record) is judged by nothing new."""
    assert land_fits({"name": "Bare Land", "type_line": "Land"}, {"R"})


# ---- the count: a deck the tools finish has exactly 100 cards ---------------

store = get_store()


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
