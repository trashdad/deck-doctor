"""Who may lead a deck (plan F4): app/commanders.py against named cards from the card file.

Rules from the Comprehensive Rules of 2026-11-06: 903.3 (a legendary creature card, a
Vehicle card, or a Spacecraft card with power/toughness boxes), 903.3a (a card whose
text says it can be your commander) and 702.124k (a Background is never a commander on
its own). Only the front face counts.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app import config  # noqa: E402
from app.commanders import front_face, is_commander  # noqa: E402
from app.store import Store  # noqa: E402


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


@pytest.mark.parametrize("name", [
    "Krenko, Mob Boss",                                   # legendary creature
    "Esika, God of the Tree // The Prismatic Bridge",     # front face a legendary creature
    "Jace, Vryn's Prodigy // Jace, Telepath Unbound",     # creature front, walker back
    "Shorikai, Genesis Engine",                           # legendary Vehicle (8/8)
    "Weatherlight",                                       # legendary Vehicle (4/5)
    "The Seriema",                                        # legendary Spacecraft, 5/5
    "Daretti, Scrap Savant",                              # "can be your commander"
    "Will Kenrith",                                       # "can be your commander"
    "Grist, the Hunger Tide",                             # a creature card off the battlefield
])
def test_can_lead_a_deck(card, name):
    assert is_commander(card(name))


@pytest.mark.parametrize("name", [
    "Llanowar Elves",                                     # not legendary
    "Sol Ring",
    "Jace, the Mind Sculptor",                            # planeswalker, no commander text
    "Ajani Goldmane",
    "Westvale Abbey // Ormendahl, Profane Prince",        # legendary only on the back
    "Bushi Tenderfoot // Kenzo the Hardhearted",
    "Invasion of New Phyrexia // Teferi Akosa of Zhalfir",
    "The Eternity Elevator",                              # Spacecraft without P/T boxes
    "Smuggler's Copter",                                  # Vehicle, not legendary
    "Raised by Giants",                                   # Background: only beside a chooser
    "Faceless One",                                       # a Background creature, same rule
])
def test_cannot_lead_a_deck(card, name):
    assert not is_commander(card(name))


def test_none_and_empty_cards_are_not_commanders():
    assert not is_commander(None)
    assert not is_commander({})


# ---- old card files: no card_faces ------------------------------------------

def test_without_card_faces_the_front_half_of_the_type_line_decides():
    """A card file built before card_faces were kept still has 'A // B' type lines."""
    back_only = {"name": "Westvale Abbey // Ormendahl, Profane Prince",
                 "type_line": "Land // Legendary Creature — Demon", "oracle_text": ""}
    front = {"name": "Jace, Vryn's Prodigy // Jace, Telepath Unbound",
             "type_line": "Legendary Creature — Human Wizard // Legendary Planeswalker — Jace",
             "oracle_text": ""}
    assert front_face(back_only)["type_line"] == "Land"
    assert front_face(back_only)["name"] == "Westvale Abbey"
    assert not is_commander(back_only)
    assert is_commander(front)


def test_text_rule_reads_the_front_face_only():
    walker = {"name": "Front // Back", "type_line": "Legendary Planeswalker — X // Legendary Planeswalker — Y",
              "card_faces": [
                  {"name": "Front", "type_line": "Legendary Planeswalker — X", "oracle_text": "+1: Draw."},
                  {"name": "Back", "type_line": "Legendary Planeswalker — Y",
                   "oracle_text": "Back can be your commander."}]}
    assert not is_commander(walker)


def test_short_name_in_the_commander_text_counts():
    """Newer cards name themselves by the part before the comma in their own text."""
    c = {"name": "Quintorius, History Chaser", "type_line": "Legendary Planeswalker — Quintorius",
         "oracle_text": "Quintorius can be your commander.\n+1: Draw a card."}
    assert is_commander(c)
    other = {"name": "Someone Else", "type_line": "Legendary Planeswalker — X",
             "oracle_text": "Quintorius can be your commander."}
    assert not is_commander(other)


# ---- one rule everywhere ----------------------------------------------------

def _store_with(cards: dict) -> Store:
    s = Store.__new__(Store)            # no DB, no card file
    s._cards = cards
    s._ier, s._tags, s._flat_tags_sem = {}, {}, {}
    s._commander_decks = {}
    return s


def test_store_commanders_uses_the_same_rule(card):
    names = ["Krenko, Mob Boss", "Shorikai, Genesis Engine", "Jace, the Mind Sculptor",
             "Westvale Abbey // Ormendahl, Profane Prince", "Daretti, Scrap Savant",
             "Raised by Giants", "Llanowar Elves"]
    cards = {card(n)["id"]: card(n) for n in names}
    got = {c["name"] for c in _store_with(cards).commanders()}
    assert got == {"Krenko, Mob Boss", "Shorikai, Genesis Engine", "Daretti, Scrap Savant"}


def test_suggest_and_pivot_reexport_the_one_rule():
    from app import commanders, pivot, suggest, templates
    assert suggest.is_commander is commanders.is_commander
    assert pivot.is_commander is commanders.is_commander
    assert templates.is_commander is commanders.is_commander


def test_recommend_endpoint_accepts_a_vehicle_and_refuses_a_plain_planeswalker(card, monkeypatch):
    from fastapi.testclient import TestClient
    import app.main as main_mod
    shorikai, jace = card("Shorikai, Genesis Engine"), card("Jace, the Mind Sculptor")

    class _S:
        def get(self, cid):
            return {shorikai["id"]: shorikai, jace["id"]: jace}.get(cid)

    monkeypatch.setattr(main_mod, "get_store", lambda: _S())
    monkeypatch.setattr(main_mod, "recommend", lambda *a, **k: {"tier": "edhrec", "suggestions": []})
    client = TestClient(main_mod.app)
    ok = client.post("/deck/recommend", json={"commander_id": shorikai["id"], "cards": []})
    assert ok.status_code == 200
    bad = client.post("/deck/recommend", json={"commander_id": jace["id"], "cards": []})
    assert bad.status_code == 400 and "Jace, the Mind Sculptor" in bad.json()["detail"]
