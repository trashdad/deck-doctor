"""Who may lead a deck (plan F4): app/commanders.py against named cards from the card file.

Rules from the Comprehensive Rules of 2026-11-06: 903.3 (a legendary creature card, a
Vehicle card, or a Spacecraft card with power/toughness boxes), 903.3a (a card whose
text says it can be your commander) and 702.124k (a Background is never a commander on
its own, unless it is a creature card: owner ruling of 2026-12-22). Only the front face
counts.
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
    "Faceless One",                                       # a Background that is a creature card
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
])
def test_cannot_lead_a_deck(card, name):
    assert not is_commander(card(name))


# The card file keeps a standalone record for each meld result (CR 713.2 names seven).
# CR 713.1b / 713.5a: the combined back face exists only as a melded permanent on the
# battlefield, so it can never be in a deck, let alone lead one. Five are legendary
# creatures and would otherwise pass 903.3.
@pytest.mark.parametrize("name", [
    "Brisela, Voice of Nightmares",
    "Hanweir, the Writhing Township",
    "Mishra, Lost to Phyrexia",
    "Ragnarok, Divine Deliverance",
    "Titania, Gaea Incarnate",
    "Chittering Host",                                    # not legendary anyway
    "Urza, Planeswalker",                                 # planeswalker anyway
])
def test_a_meld_result_cannot_lead_a_deck(card, name):
    assert not is_commander(card(name))


def test_the_meld_halves_still_lead():
    """The front faces that meld (Gisela, Titania, Mishra) are ordinary commanders."""
    gisela = {"name": "Gisela, the Broken Blade", "mana_cost": "{2}{W}{W}", "cmc": 4.0,
              "type_line": "Legendary Creature — Angel Horror", "oracle_text": ""}
    assert is_commander(gisela)


def test_meld_shape_spares_cards_without_a_mana_cost_and_old_double_faced_records():
    """The meld-result shape is: a mana_cost field that is empty, a mana value above 0, no
    card_faces and no " // " in the name. A card printed with no mana cost has mana value
    0 (CR 202.3a); an old card file (before card_faces were kept) gives a transform card an
    empty top-level mana_cost and the front face's mana value, but an "A // B" name; a test
    dict with no mana_cost field at all says nothing about meld."""
    no_cost = {"name": "No Cost Legend", "mana_cost": "", "cmc": 0.0,
               "type_line": "Legendary Creature — Human", "oracle_text": ""}
    old_dfc = {"name": "Esika, God of the Tree // The Prismatic Bridge", "mana_cost": "",
               "cmc": 3.0, "oracle_text": "",
               "type_line": "Legendary Creature — God // Legendary Enchantment"}
    bare = {"name": "Bare", "cmc": 5.0, "type_line": "Legendary Creature — Elf"}
    assert is_commander(no_cost) and is_commander(old_dfc) and is_commander(bare)
    meld = {"name": "Brisela, Voice of Nightmares", "mana_cost": "", "cmc": 11.0,
            "type_line": "Legendary Creature — Eldrazi Angel", "oracle_text": ""}
    assert not is_commander(meld)
    from app.commanders import command_zone_problem
    assert command_zone_problem([meld]) is not None


def test_faceless_one_leads_alone_by_owner_ruling(card):
    """Owner ruling of 2026-12-22: Faceless One (Legendary Enchantment Creature —
    Background, with "Choose a Background" itself) is a legal commander on its own. It is
    a creature card, so 903.3 lets it lead; its own "Choose a Background" is the chooser
    702.124k asks for. The rule is the card's shape, not its name: a legendary creature
    card that is also a Background may lead alone; a Background that is not a creature
    card still may not."""
    from app.commanders import command_zone_problem
    faceless = card("Faceless One")
    assert is_commander(faceless)
    assert command_zone_problem([faceless]) is None
    shape = {"name": "Unnamed Shape", "mana_cost": "{3}", "cmc": 3.0, "oracle_text": "",
             "type_line": "Legendary Enchantment Creature — Background"}
    assert is_commander(shape)
    plain = {"name": "Plain Background", "mana_cost": "{1}{G}", "cmc": 2.0, "oracle_text": "",
             "type_line": "Legendary Enchantment — Background"}
    assert not is_commander(plain)
    assert "Background" in (command_zone_problem([plain]) or "")


@pytest.mark.parametrize("name", [
    "Faceless One",                                       # Legendary Enchantment Creature — Background
    "The Prismatic Piper",                                # the same line, with Partner
    "Clara Oswald",                                       # the same line after an ability word
])
def test_a_commander_that_chooses_its_color_gives_all_five(card, name):
    """Owner ruling of 2026-12-22: "If <name> is your commander, choose a color before the
    game begins. <name> is the chosen color." The back end does not know the chosen
    color, so the command zone may hold all five. The rule reads that line in the card
    file, so every card that carries it is treated alike."""
    from app.commanders import chooses_its_color, commander_identity
    c = card(name)
    assert c.get("color_identity") == []                  # the card file says colorless
    assert chooses_its_color(c)
    assert commander_identity(c) == {"W", "U", "B", "R", "G"}


def test_other_cards_give_their_own_identity(card):
    from app.commanders import chooses_its_color, commander_identity
    for name in ("Krenko, Mob Boss", "Raised by Giants", "Thrasios, Triton Hero"):
        c = card(name)
        assert not chooses_its_color(c)
        assert commander_identity(c) == set(c.get("color_identity") or [])
    # The line names the card itself: another card's name does not count.
    other = {"name": "Someone Else", "type_line": "Legendary Creature — Human",
             "color_identity": ["R"],
             "oracle_text": "If Faceless One is your commander, choose a color before the "
                            "game begins. Faceless One is the chosen color."}
    assert commander_identity(other) == {"R"}
    assert commander_identity(None) == set() and commander_identity({}) == set()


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
    s._name_to_id = {c["name"].lower(): cid for cid, c in cards.items()}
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


def test_store_commanders_color_filter_reads_the_zone_identity(card):
    """Faceless One gives all five colors (owner ruling of 2026-12-22), so every color
    filter of the commander list finds it; Krenko only under red."""
    names = ["Faceless One", "Krenko, Mob Boss"]
    s = _store_with({card(n)["id"]: card(n) for n in names})
    assert {c["name"] for c in s.commanders(colors="UB")} == {"Faceless One"}
    assert {c["name"] for c in s.commanders(colors="R")} == set(names)


def test_store_commanders_lists_who_can_partner_a_commander(card):
    """The partner picker's list: Backgrounds cannot lead alone, so the commander list
    never had them and Faceless One was offered no partner at all (review-G finding 1)."""
    names = ["Faceless One", "Raised by Giants", "Wyll, Blade of Frontiers",
             "Krenko, Mob Boss", "Thrasios, Triton Hero", "Ardenn, Intrepid Archaeologist"]
    s = _store_with({card(n)["id"]: card(n) for n in names})

    def partners(name, **kw):
        return {c["name"] for c in s.commanders(partner_for=card(name)["id"], **kw)}
    assert partners("Faceless One") == {"Raised by Giants", "Wyll, Blade of Frontiers"}
    assert partners("Wyll, Blade of Frontiers") == {"Raised by Giants", "Faceless One"}
    assert partners("Thrasios, Triton Hero") == {"Ardenn, Intrepid Archaeologist"}
    assert partners("Krenko, Mob Boss") == set()
    assert partners("Faceless One", colors="G") == {"Raised by Giants"}
    assert s.commanders(partner_for="no such card") == []


def test_the_api_lists_who_can_partner_a_commander(card):
    from fastapi.testclient import TestClient
    from app.main import app
    r = TestClient(app).get("/cards/commanders",
                            params={"partner_for": card("Faceless One")["id"], "sort": "name"})
    assert r.status_code == 200
    got = {c["name"]: c for c in r.json()}
    assert "Raised by Giants" in got and "Wyll, Blade of Frontiers" in got
    assert "Faceless One" not in got and "Krenko, Mob Boss" not in got
    assert got["Raised by Giants"]["is_commander"] is False


COMMANDER_FLAG_CASES = [
    ("Krenko, Mob Boss", True),                           # legendary creature
    ("Shorikai, Genesis Engine", True),                   # legendary Vehicle with P/T
    ("Daretti, Scrap Savant", True),                      # says it can be your commander
    ("Jace, the Mind Sculptor", False),                   # planeswalker without that text
    ("Westvale Abbey // Ormendahl, Profane Prince", False),  # creature on the back face only
    ("Raised by Giants", False),                          # Background: never alone
    ("Faceless One", True),                               # a Background creature card (ruling)
    ("Llanowar Elves", False),
]


@pytest.mark.parametrize("name,expected", COMMANDER_FLAG_CASES)
def test_every_api_card_carries_the_one_rule_as_is_commander(card, name, expected):
    # The front end decides "Set as commander" and the Commanders lane from this flag,
    # so it never keeps a copy of the rule (the old copy matched "Legendary Creature").
    from fastapi.testclient import TestClient
    from app.main import app
    client = TestClient(app)
    got = client.get(f"/cards/{card(name)['id']}").json()
    assert got["is_commander"] is expected is is_commander(card(name))
    by_name = {c["name"]: c for c in client.get("/cards", params={"q": name}).json()}
    assert by_name[name]["is_commander"] is expected


@pytest.mark.parametrize("name,expected", [
    ("Faceless One", ["W", "U", "B", "R", "G"]),         # chooses its color (ruling)
    ("Krenko, Mob Boss", ["R"]),
    ("Thrasios, Triton Hero", ["U", "G"]),                # WUBRG order (the file has G, U)
    ("Sol Ring", []),
])
def test_every_api_card_carries_the_identity_it_gives_a_command_zone(card, name, expected):
    # The front end's color gate reads this field, so it keeps no copy of the rule.
    from fastapi.testclient import TestClient
    from app.main import app
    got = TestClient(app).get(f"/cards/{card(name)['id']}").json()
    assert got["commander_identity"] == expected


def test_the_commander_list_is_all_flagged():
    from fastapi.testclient import TestClient
    from app.main import app
    listed = TestClient(app).get("/cards/commanders", params={"q": "krenko"}).json()
    assert listed and all(c["is_commander"] for c in listed)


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
