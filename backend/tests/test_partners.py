"""Partners and Backgrounds in the command zone (plan F4, second part).

Pair rules come from the Comprehensive Rules of 2026-11-06, 702.124: both commanders
share one partner ability (partner, the same "partner—[text]", or "partner with" each
other), or "Choose a Background" beside a legendary Background, or "Doctor's companion"
beside a Time Lord Doctor; never more than two. Cards are named from the card file.

Endpoint tests run the real Store on the test database: Thrasios, Triton Hero (G/U) and
Tormod, the Desecrator (B) both have Partner and both have EDHREC pages there.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import config  # noqa: E402
from app import store as store_mod  # noqa: E402
from app.commanders import command_zone_problem, is_partner_pair  # noqa: E402
from app.main import app  # noqa: E402
from app.store import EDHREC_SIGNAL_ENV, Store, get_store  # noqa: E402
from app.suggest import edhrec_for_zone  # noqa: E402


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


# ---- which two cards may share the command zone -----------------------------

@pytest.mark.parametrize("a, b", [
    ("Thrasios, Triton Hero", "Ardenn, Intrepid Archaeologist"),       # Partner
    ("Frodo, Adventurous Hobbit", "Sam, Loyal Attendant"),             # Partner with
    ("Will Kenrith", "Rowan Kenrith"),                                 # Partner with, walkers
    ("Atreus, Impulsive Son", "Kratos, Stoic Father"),                 # Partner—Father & son
    ("Bjorna, Nightfall Alchemist", "Cecily, Haunted Mage"),           # Partner—Friends forever
    ("Wilson, Refined Grizzly", "Raised by Giants"),                   # Choose a Background
    ("Raised by Giants", "Wilson, Refined Grizzly"),
    ("Faceless One", "Raised by Giants"),                              # a Background that chooses
    ("Rose Tyler", "The Tenth Doctor"),                                # Doctor's companion
    ("The Tenth Doctor", "Rose Tyler"),
])
def test_legal_pairs(card, a, b):
    assert is_partner_pair(card(a), card(b))


@pytest.mark.parametrize("a, b", [
    ("Thrasios, Triton Hero", "Krenko, Mob Boss"),                     # one has no partner
    ("Krenko, Mob Boss", "Kodama of the West Tree"),
    ("Frodo, Adventurous Hobbit", "Thrasios, Triton Hero"),            # 702.124f: not combined
    ("Frodo, Adventurous Hobbit", "Pippin, Warden of Isengard"),       # partner with someone else
    ("Atreus, Impulsive Son", "Thrasios, Triton Hero"),
    ("Abby, Merciless Soldier", "Bjorna, Nightfall Alchemist"),        # Survivors vs Friends forever
    ("Krenko, Mob Boss", "Raised by Giants"),                          # no Choose a Background
    ("Wilson, Refined Grizzly", "Thrasios, Triton Hero"),              # chooser, not a Background
    ("Raised by Giants", "Agent of the Iron Throne"),                  # two Backgrounds
    ("Rose Tyler", "Krenko, Mob Boss"),
    ("Rose Tyler", "Missy"),                                           # Time Lord, not a Doctor
    ("The Tenth Doctor", "The Eleventh Doctor"),
    ("Thrasios, Triton Hero", "Thrasios, Triton Hero"),                # the same card twice
])
def test_illegal_pairs(card, a, b):
    assert not is_partner_pair(card(a), card(b))


def test_command_zone_problem(card):
    assert command_zone_problem([card("Krenko, Mob Boss")]) is None
    assert command_zone_problem([card("Wilson, Refined Grizzly"), card("Raised by Giants")]) is None
    assert command_zone_problem([]) is not None
    alone = command_zone_problem([card("Raised by Giants")])
    assert alone and "Raised by Giants" in alone
    bad = command_zone_problem([card("Thrasios, Triton Hero"), card("Krenko, Mob Boss")])
    assert bad and "Thrasios, Triton Hero" in bad and "Krenko, Mob Boss" in bad
    three = command_zone_problem([card("Thrasios, Triton Hero"),
                                  card("Ardenn, Intrepid Archaeologist"),
                                  card("Akiri, Line-Slinger")])
    assert three and "two" in three


def test_pre_errata_friends_forever_wording_still_pairs():
    """The old wording, as printed on the Secret Lair cards (printed_text of Bjorna,
    Cecily, Sophina and Wernog in simmander/data/default-cards.2026-10-05.json):
    "Friends forever (You can have two commanders if both have friends forever.)".
    An older card file carries it as oracle text; it is the same ability as
    "Partner—Friends forever" (CR 702.124i), so old and new wordings pair."""
    from app.commanders import partner_abilities

    def legend(name, text):
        return {"name": name, "type_line": "Legendary Creature — Human", "oracle_text": text}
    old = "Friends forever (You can have two commanders if both have friends forever.)"
    new = "Partner—Friends forever (You can have two commanders if both have this ability.)"
    a, b, c = legend("A", old), legend("B", old), legend("C", new)
    assert partner_abilities(a) == partner_abilities(c) == {("partner_text", "friends forever")}
    assert is_partner_pair(a, b) and is_partner_pair(a, c) and is_partner_pair(c, a)
    assert not is_partner_pair(a, legend("D", "Partner—Survivors"))


# ---- the pairing the API states on every card ------------------------------------

PAIRING_FIELDS = [
    # card, partner_seeks, partner_fills
    ("Thrasios, Triton Hero", ["partner"], ["partner"]),
    ("Atreus, Impulsive Son", ["partner—father & son"], ["partner—father & son"]),
    ("Bjorna, Nightfall Alchemist", ["partner—friends forever"], ["partner—friends forever"]),
    ("Wyll, Blade of Frontiers", ["background"], []),
    ("Raised by Giants", [], ["background"]),
    ("Faceless One", ["background"], ["background"]),
    ("Rose Tyler", ["time lord doctor"], []),
    ("The Tenth Doctor", [], ["time lord doctor"]),
    ("Krenko, Mob Boss", [], []),
    ("Sol Ring", [], []),
]


@pytest.mark.parametrize("name,seeks,fills", PAIRING_FIELDS)
def test_every_api_card_says_what_it_pairs_by(card, name, seeks, fills):
    # The front end pairs two cards by these fields, so it keeps no copy of the rule (its
    # own copy read "Partner—Father & son" as plain Partner).
    got = TestClient(app).get(f"/cards/{card(name)['id']}").json()
    assert (got["partner_seeks"], got["partner_fills"]) == (seeks, fills)


def test_partner_with_names_both_cards(card):
    client = TestClient(app)
    will, rowan = (client.get(f"/cards/{card(n)['id']}").json()
                   for n in ("Will Kenrith", "Rowan Kenrith"))
    assert will["partner_seeks"] == rowan["partner_seeks"] == ["partner with: rowan kenrith + will kenrith"]
    assert will["partner_fills"] == rowan["partner_fills"] == will["partner_seeks"]


# ---- EDHREC rows for a pair ---------------------------------------------------

def test_store_keeps_a_pair_page_under_both_ids(monkeypatch):
    """EDHREC names a pair page 'A // B' (data/edhrec.sqlite has one: Frodo // Sam). It
    was dropped because the whole name resolves to no card; now it is kept as a pair."""
    s = Store.__new__(Store)            # no DB, no card file
    s._name_to_id = {"frodo, adventurous hobbit": "frodo", "sam, loyal attendant": "sam",
                     "krenko, mob boss": "krenko", "goblin": "gob", "sol ring": "ring",
                     "esika, god of the tree // the prismatic bridge": "esika",
                     "esika, god of the tree": "esika"}
    rows = [("Frodo, Adventurous Hobbit // Sam, Loyal Attendant", "Sol Ring", 0.1, 0.9),
            ("Krenko, Mob Boss", "Goblin", 0.5, 0.6),
            ("Esika, God of the Tree // The Prismatic Bridge", "Sol Ring", 0.2, 0.3),
            ("Nobody Known // Sam, Loyal Attendant", "Sol Ring", 0.1, 0.1),
            ("Sam, Loyal Attendant // Sam, Loyal Attendant", "Sol Ring", 0.1, 0.1)]
    monkeypatch.setattr(store_mod.db, "query", lambda *_a, **_k: rows)
    monkeypatch.setenv(EDHREC_SIGNAL_ENV, "on")
    s._load_edhrec()
    assert s.edhrec_for("krenko") == {"gob": (0.5, 0.6)}
    assert s.edhrec_for("esika") == {"ring": (0.2, 0.3)}       # a double-faced name is one card
    assert s.edhrec_pair("frodo", "sam") == {"ring": (0.1, 0.9)} == s.edhrec_pair("sam", "frodo")
    assert s.edhrec_for("frodo") == {} and s.edhrec_for("sam") == {}
    assert len(s._edhrec_pairs) == 1 and len(s._edhrec) == 2
    monkeypatch.setenv(EDHREC_SIGNAL_ENV, "off")
    assert s.edhrec_pair("frodo", "sam") == {}


def test_store_object_without_pair_pages_answers_empty(monkeypatch):
    monkeypatch.setenv(EDHREC_SIGNAL_ENV, "on")
    s = Store.__new__(Store)            # e.g. a stand-in built without _load_edhrec
    assert s.edhrec_pair("a", "b") == {}


class _Pages:
    def __init__(self, pages, pairs=None):
        self.pages, self.pairs = pages, pairs or {}

    def edhrec_for(self, cid):
        return self.pages.get(cid, {})

    def edhrec_pair(self, a, b):
        return self.pairs.get(frozenset((a, b)), {})


class _OldPages:
    """A stand-in store from before pair pages: edhrec_for only."""

    def __init__(self, pages):
        self.pages = pages

    def edhrec_for(self, cid):
        return self.pages.get(cid, {})


PAGES = {"a": {"x": (0.5, 0.1), "y": (0.3, 0.3)},
         "b": {"x": (0.2, 0.4), "z": (-0.1, 0.2)}}


def test_zone_rows_for_one_commander_are_its_page():
    assert edhrec_for_zone(_Pages(PAGES), ["a"]) == PAGES["a"]
    assert edhrec_for_zone(_Pages(PAGES), ["a", "a", None]) == PAGES["a"]
    assert edhrec_for_zone(_Pages(PAGES), []) == {}


@pytest.mark.parametrize("store", [_Pages(PAGES), _OldPages(PAGES)])
def test_zone_rows_for_a_pair_without_its_page_take_the_larger_of_each(store):
    assert edhrec_for_zone(store, ["a", "b"]) == {
        "x": (0.5, 0.4), "y": (0.3, 0.3), "z": (-0.1, 0.2)}


def test_zone_rows_for_a_pair_prefer_the_pairs_own_page():
    pair = {"w": (0.9, 0.8)}
    store = _Pages(PAGES, {frozenset(("a", "b")): pair})
    assert edhrec_for_zone(store, ["b", "a"]) == pair


# ---- every suggestion endpoint takes the whole command zone ------------------

client = TestClient(app)
store = get_store()
TH, TO = "Thrasios, Triton Hero", "Tormod, the Desecrator"
GU, GUB = {"G", "U"}, {"G", "U", "B"}


def _id(name: str) -> str:
    cid = store._name_to_id.get(name.lower())
    if cid is None or (name in (TH, TO) and not store.edhrec_for(cid)):
        pytest.skip(f"{name} (with its EDHREC page) is not in the test database")
    return cid


def _body(cmd: str, partners=(), cards=(), **extra) -> dict:
    zone = [{"id": _id(cmd), "zone": "Commanders"}]
    zone += [{"id": _id(p), "zone": "Commanders"} for p in partners]
    return {"commander_id": _id(cmd), "cards": zone + [{"id": _id(c), "zone": "Utility"}
                                                      for c in cards], **extra}


def _ci(c: dict) -> set[str]:
    return set(c.get("color_identity") or [])


def _tormod_only_black() -> set[str]:
    """Black nonland cards on Tormod's page and not on Thrasios's."""
    th, to = store.edhrec_for(_id(TH)), store.edhrec_for(_id(TO))
    return {c for c in to if c not in th and "B" in _ci(store.get(c) or {})
            and "Land" not in (store.get(c) or {}).get("type_line", "")}


def test_recommend_uses_both_partners_colors_and_pages():
    single = client.post("/deck/recommend?limit=40", json=_body(TH)).json()["suggestions"]
    r = client.post("/deck/recommend?limit=40&explain=true", json=_body(TH, [TO]))
    assert r.status_code == 200
    pair = r.json()["suggestions"]
    assert all(_ci(s["card"]) <= GU for s in single)
    assert all(_ci(s["card"]) <= GUB for s in pair)
    ids = {s["card"]["id"] for s in pair}
    assert ids & _tormod_only_black()                 # Tormod's page is read
    assert _id(TO) not in ids and _id(TH) not in ids  # partners are never suggested


def test_complete_fills_in_both_colors_and_never_adds_a_partner():
    r = client.post("/deck/complete", json=_body(TH, [TO]))
    assert r.status_code == 200
    res = r.json()
    ids = [a["card"]["id"] for a in res["added"]]
    assert _id(TO) not in ids and _id(TH) not in ids
    assert all(_ci(a["card"]) <= GUB for a in res["added"])
    assert any("B" in _ci(a["card"]) for a in res["added"])
    assert res["final_size"] == 100


def test_lands_count_the_partners_pips():
    single = client.post("/deck/lands", json=_body(TH)).json()["added"]
    pair = client.post("/deck/lands", json=_body(TH, [TO])).json()["added"]
    assert not any(a["card"]["name"] == "Swamp" for a in single)
    assert any(a["card"]["name"] == "Swamp" for a in pair)
    assert all(_ci(a["card"]) <= GUB for a in pair)


def test_card_upgrade_uses_the_union_and_never_replaces_a_partner():
    body = _body(TH, [TO], cards=["Doom Blade"])
    r = client.post(f"/deck/card-upgrade?target_id={_id('Doom Blade')}", json=body)
    assert r.status_code == 200
    opts = r.json()["options"]
    assert opts and all(_ci(o["card"]) <= GUB for o in opts)
    assert any("B" in _ci(o["card"]) for o in opts)
    single = client.post(f"/deck/card-upgrade?target_id={_id('Doom Blade')}",
                         json=_body(TH, cards=["Doom Blade"])).json()["options"]
    assert not any("B" in _ci(o["card"]) for o in single)
    partner = client.post(f"/deck/card-upgrade?target_id={_id(TO)}", json=body)
    assert partner.status_code == 200 and partner.json()["options"] == []


def test_upgrade_sweep_never_targets_a_partner_and_stays_in_the_union():
    # Night's Whisper and Sign in Blood get black replacements once Tormod is in the
    # zone (Thrasios alone: none); a sweep that ignored the partner would offer no black.
    deck = ["Doom Blade", "Sol Ring", "Counterspell", "Cultivate", "Go for the Throat",
            "Night's Whisper", "Sign in Blood"]
    r = client.post("/deck/upgrade-sweep?weak=12", json=_body(TH, [TO], cards=deck))
    assert r.status_code == 200
    swaps = r.json()["swaps"]
    assert swaps
    assert all(s["target"]["id"] not in (_id(TH), _id(TO)) for s in swaps)
    assert all(_ci(o["card"]) <= GUB for s in swaps for o in s["options"])
    assert any("B" in _ci(o["card"]) for s in swaps for o in s["options"])
    single = client.post("/deck/upgrade-sweep?weak=12", json=_body(TH, cards=deck)).json()
    assert not any("B" in _ci(o["card"]) for s in single["swaps"] for o in s["options"])


def test_pivot_scores_the_current_pair_on_the_union():
    th, to = store.edhrec_for(_id(TH)), store.edhrec_for(_id(TO))
    gu_cards = sorted(c for c in th if _ci(store.get(c) or {}) and _ci(store.get(c)) <= GU)[:10]
    b_cards = sorted(_tormod_only_black())[:10]
    cards = [{"id": c, "zone": "Utility"} for c in gu_cards + b_cards]
    pair = _body(TH, [TO]); pair["cards"] += cards
    single = _body(TH); single["cards"] += cards
    rp = client.post("/deck/pivot?include_all=true&limit=50", json=pair)
    assert rp.status_code == 200
    res = rp.json()
    assert res["current"]["metrics"]["off_color_count"] == 0
    assert not {c["commander"]["id"] for c in res["candidates"]} & {_id(TH), _id(TO)}
    rs = client.post("/deck/pivot?include_all=true&limit=50", json=single).json()
    assert rs["current"]["metrics"]["off_color_count"] == len(b_cards)
    # The pair is scored on both pages: Tormod's black cards are EDHREC hits only there.
    assert len(to) > 0
    assert res["current"]["metrics"]["hits"] > rs["current"]["metrics"]["hits"]


def _edhrec_value(cuts: list[dict], cid: str) -> float | None:
    """The value of the card's EDHREC reason; None when it has none (it is on no page read)."""
    cut = next(c for c in cuts if c["card"]["id"] == cid)
    return next((r["value"] for r in cut["reasons"] if r["signal"] == "edhrec"), None)


def test_cuts_never_list_a_partner_and_read_its_page():
    to = store.edhrec_for(_id(TO))
    piece = max(sorted(_tormod_only_black()), key=lambda c: to[c][1])   # highest inclusion
    name = store.get(piece)["name"]
    body = _body(TH, [TO], cards=[name, "Counterspell", "Cultivate"])
    res = client.post("/deck/cuts?limit=10", json=body).json()["cuts"]
    assert _id(TO) not in {c["card"]["id"] for c in res}
    _syn, inc = to[piece]
    assert _edhrec_value(res, piece) >= min(1.0, inc) - 1e-4       # Tormod's inclusion
    single = client.post("/deck/cuts?limit=10",
                         json=_body(TH, cards=[name, "Counterspell", "Cultivate"])).json()["cuts"]
    assert _edhrec_value(single, piece) is None                    # only on Tormod's page
    to100 = client.post("/deck/cuts?to_100=true&target=3", json=body).json()["cuts"]
    assert _id(TO) not in {c["card"]["id"] for c in to100}


def test_default_cuts_protect_a_partners_must_be_commander_combo():
    """Review of 2026-12-22: Dargo, the Shipwrecker + Thermopod is a Spellbook combo only
    with Dargo as a commander. With Dargo beside Tymna the Weaver, /deck/combos called it
    complete while the default /deck/cuts offered Thermopod."""
    tymna, dargo, pod = "Tymna the Weaver", "Dargo, the Shipwrecker", "Thermopod"
    combos = [c for c in store.spellbook_with(_id(pod)) if _id(dargo) in c["members"]
              and _id(dargo) in (c.get("commander_only") or [])]
    if not combos:
        pytest.skip("the test database has no Dargo + Thermopod commander combo")
    body = _body(tymna, [dargo], cards=[pod, "Sol Ring", "Lightning Bolt"])
    complete = client.post("/deck/combos", json=body).json()["complete"]
    assert any(c["combo_id"] == combos[0]["combo_id"] for c in complete)
    cuts = client.post("/deck/cuts?limit=10", json=body).json()["cuts"]
    ids = {c["card"]["id"] for c in cuts}
    assert _id(pod) not in ids and _id(dargo) not in ids and _id("Sol Ring") in ids
    to100 = client.post("/deck/cuts?to_100=true&target=3", json=body).json()["cuts"]
    to100_ids = {c["card"]["id"] for c in to100}
    assert _id(dargo) not in to100_ids and _id(pod) not in to100_ids
    # Dargo in the 99 beside Tymna alone: the combo is not live, so neither is protected.
    in_99 = _body(tymna, cards=[dargo, pod, "Sol Ring", "Lightning Bolt"])
    cuts99 = {c["card"]["id"] for c in client.post("/deck/cuts?limit=10", json=in_99).json()["cuts"]}
    assert {_id(dargo), _id(pod)} <= cuts99
    to99 = client.post("/deck/cuts?to_100=true&target=4", json=in_99).json()["cuts"]
    assert {_id(dargo), _id(pod)} <= {c["card"]["id"] for c in to99}


@pytest.mark.parametrize("path", [
    "/deck/recommend", "/deck/complete", "/deck/lands", "/deck/upgrade-sweep",
    "/deck/cuts", "/deck/pivot", "/deck/card-upgrade?target_id={sol}",
])
def test_an_illegal_command_zone_is_a_400(path):
    url = path.format(sol=_id("Sol Ring"))
    bad_pair = _body(TH, ["Krenko, Mob Boss"], cards=["Sol Ring"])
    r = client.post(url, json=bad_pair)
    assert r.status_code == 400 and "Krenko, Mob Boss" in r.json()["detail"]
    alone = _body("Raised by Giants", cards=["Sol Ring"])
    assert client.post(url, json=alone).status_code == 400


def _green_page() -> dict[str, tuple[float, float]]:
    """Mono-green nonland cards from Thrasios's page, as an EDHREC page of their own."""
    th = store.edhrec_for(_id(TH))
    green = sorted(c for c in th if _ci(store.get(c) or {}) == {"G"}
                   and "Land" not in (store.get(c) or {}).get("type_line", ""))[:15]
    return {c: (0.8, 0.6) for c in green}


def test_a_background_beside_its_chooser_reads_the_backgrounds_colors(monkeypatch):
    wyll, giants = "Wyll, Blade of Frontiers", "Raised by Giants"      # R + G
    # The test database has no Background page and Wyll's page holds no green card, so
    # Raised by Giants is given a page of green cards here: green suggestions then show
    # that the zone's union colors and the Background's page are both read.
    # Patch the Store the app serves now: other test modules clear get_store's cache.
    live = get_store()
    page, real, gid = _green_page(), live.edhrec_for, _id(giants)
    assert page
    monkeypatch.setattr(live, "edhrec_for", lambda cid: page if cid == gid else real(cid))
    r = client.post("/deck/recommend?limit=40", json=_body(wyll, [giants]))
    assert r.status_code == 200
    sug = r.json()["suggestions"]
    assert sug and all(_ci(s["card"]) <= {"R", "G"} for s in sug)
    assert any("G" in _ci(s["card"]) for s in sug) and any("R" in _ci(s["card"]) for s in sug)
    single = client.post("/deck/lands", json=_body(wyll)).json()["added"]
    pair = client.post("/deck/lands", json=_body(wyll, [giants])).json()["added"]
    assert not any(a["card"]["name"] == "Forest" for a in single)
    assert any(a["card"]["name"] == "Forest" for a in pair)     # the Background's {G}
    # The Background named as commander_id, its chooser beside it: the same zone.
    r2 = client.post("/deck/recommend?limit=40", json=_body(giants, [wyll]))
    assert r2.status_code == 200
    sug2 = r2.json()["suggestions"]
    assert sug2 and all(_ci(s["card"]) <= {"R", "G"} for s in sug2)
    assert any("G" in _ci(s["card"]) for s in sug2) and any("R" in _ci(s["card"]) for s in sug2)


# ---- Faceless One: a five-color commander (owner ruling of 2026-12-22) ---------
# "If Faceless One is your commander, choose a color before the game begins. Faceless One
# is the chosen color." The back end does not know the chosen color, so all five are
# allowed, alone or beside any Background. The test database has no page for it.

FACELESS, GIANTS, WYLL = "Faceless One", "Raised by Giants", "Wyll, Blade of Frontiers"
WUBRG = {"W", "U", "B", "R", "G"}


def _colors(sug) -> set[str]:
    return set().union(*(_ci(s["card"]) for s in sug))


def test_faceless_one_alone_gets_suggestions_of_more_than_one_color():
    r = client.post("/deck/recommend?limit=40", json=_body(FACELESS))
    assert r.status_code == 200, r.text
    sug = r.json()["suggestions"]
    assert sug and len(_colors(sug)) > 1
    assert _id(FACELESS) not in {s["card"]["id"] for s in sug}


def test_faceless_one_beside_a_background_gets_more_than_its_colors():
    for body in (_body(FACELESS, [GIANTS]), _body(GIANTS, [FACELESS])):
        r = client.post("/deck/recommend?limit=40", json=body)
        assert r.status_code == 200, r.text
        sug = r.json()["suggestions"]
        assert sug and len(_colors(sug)) > 1
        assert _colors(sug) - {"G"}                     # more than the Background's green
        assert not {_id(FACELESS), _id(GIANTS)} & {s["card"]["id"] for s in sug}


def test_faceless_one_as_the_background_of_another_chooser(monkeypatch):
    """Wyll has "Choose a Background"; Faceless One is a Background. The zone's identity
    is the pair's union, and Faceless One, a commander there too, gives all five. (Wyll's
    page in the test database holds only red cards, so its suggestions can't show it;
    the zone's identity and the combos color gate do.)"""
    from app.suggest import zone_identity
    live = get_store()
    assert zone_identity(live, [_id(WYLL), _id(FACELESS)]) == WUBRG
    assert client.post("/deck/recommend?limit=40",
                       json=_body(WYLL, [FACELESS])).status_code == 200
    seen = {}

    def spy(ids, near_ok=None, commander_ids=None):
        seen["ok"] = near_ok
        return {"complete": [], "near": [], "needs_template": [], "templates_known": True}
    monkeypatch.setattr(live, "deck_spellbook", spy)
    assert client.post("/deck/combos", json=_body(WYLL, [FACELESS])).status_code == 200
    assert seen["ok"](_id("Counterspell"))


def test_every_suggestion_endpoint_reads_faceless_one_as_five_colors():
    from app.suggest import zone_identity
    live = get_store()
    assert zone_identity(live, [_id(FACELESS)]) == WUBRG
    assert zone_identity(live, [_id(FACELESS), _id(GIANTS)]) == WUBRG
    assert zone_identity(live, [_id(WYLL), _id(GIANTS)]) == {"R", "G"}
    lands = client.post("/deck/lands", json=_body(FACELESS)).json()["added"]
    basics = {a["card"]["name"] for a in lands if "Basic" in a["card"]["type_line"]}
    assert len(basics) > 1


def test_combos_near_check_reads_faceless_one_as_five_colors(monkeypatch):
    live = get_store()
    seen = {}

    def spy(ids, near_ok=None, commander_ids=None):
        seen["ok"] = near_ok
        return {"complete": [], "near": [], "needs_template": [], "templates_known": True}
    monkeypatch.setattr(live, "deck_spellbook", spy)
    assert client.post("/deck/combos", json=_body(FACELESS)).status_code == 200
    assert seen["ok"](_id("Counterspell")) and seen["ok"](_id("Lightning Bolt"))
    assert client.post("/deck/combos", json=_body(WYLL, [GIANTS])).status_code == 200
    assert not seen["ok"](_id("Counterspell")) and seen["ok"](_id("Lightning Bolt"))


def test_pivot_reads_a_faceless_one_candidate_as_five_colors(monkeypatch):
    live = get_store()
    fid = _id(FACELESS)
    deck = ["Counterspell", "Lightning Bolt", "Swords to Plowshares"]
    page = {_id(n): (0.5, 0.5) for n in deck}
    real = live.edhrec_for
    monkeypatch.setattr(live, "edhrec_for", lambda cid: page if cid == fid else real(cid))
    body = {"commander_id": _id(TH), "cards": [{"id": _id(TH), "zone": "Commanders"}]
            + [{"id": _id(n), "zone": "Utility"} for n in deck]}
    r = client.post("/deck/pivot?include_all=true&limit=50", json=body)
    assert r.status_code == 200, r.text
    got = [c for c in r.json()["candidates"] if c["commander"]["id"] == fid]
    assert got and got[0]["in_identity"] and not got[0]["off_color_names"]


# ---- /deck/theme-suggest takes the command zone too (review of 2026-12-22) ----

def _themes(body: dict, themes, limit=60) -> dict:
    r = client.post(f"/deck/theme-suggest?limit={limit}",
                    json={**body, "themes": list(themes), "free_text": ""})
    assert r.status_code == 200, r.text
    return r.json()


def test_theme_suggest_reads_both_partners_colors_and_pages():
    from app.templates import theme_suggest
    single = theme_suggest(store, _id(TH), ["aristocrats"], limit=5000)["cards"]
    pair = theme_suggest(store, _id(TH), ["aristocrats"], limit=5000,
                         partner_ids=[_id(TO)])["cards"]
    assert single and all(_ci(c["card"]) <= GU for c in single)
    assert pair and all(_ci(c["card"]) <= GUB for c in pair)
    ids = {c["card"]["id"] for c in pair}
    assert ids & _tormod_only_black()                 # Tormod's colors are read
    assert not {c["card"]["id"] for c in single} & _tormod_only_black()
    # Tormod's page is read. With one theme a card scores 0.5 * ier_norm + 0.5 * synergy,
    # so a card on no page that was read scores at most 0.5. A card on Tormod's page and
    # not on Thrasios's can pass 0.5 only by its synergy on Tormod's page (review of B2:
    # the colour checks above still passed with Thrasios's page alone).
    assert any(c["score"] > 0.5 for c in pair if c["card"]["id"] in _tormod_only_black())
    assert _id(TO) not in ids and _id(TH) not in ids
    # Through the endpoint: the Commanders-zone cards of the body are the zone.
    top = _themes(_body(TH, [TO]), ["aristocrats"])["cards"]
    assert top and all(_ci(c["card"]) <= GUB for c in top)
    assert any("B" in _ci(c["card"]) for c in top)


def test_theme_suggest_never_suggests_the_partner():
    """Kydele, Chosen of Kruphix has Partner and is in the ramp theme's pool: offered to
    Thrasios alone, it must not be offered once it is Thrasios's partner."""
    from app.templates import theme_suggest
    kydele = _id("Kydele, Chosen of Kruphix")
    alone = theme_suggest(store, _id(TH), ["ramp"], limit=5000)["cards"]
    if kydele not in {c["card"]["id"] for c in alone}:
        pytest.skip("Kydele is not in the ramp pool of this test database")
    pair = theme_suggest(store, _id(TH), ["ramp"], limit=5000, partner_ids=[kydele])
    assert pair["cards"] and kydele not in {c["card"]["id"] for c in pair["cards"]}
    assert pair["total"] == len(alone) - 1


def test_theme_suggest_takes_a_background_named_as_commander_id():
    wyll, giants = "Wyll, Blade of Frontiers", "Raised by Giants"      # R + G
    for body in (_body(giants, [wyll]), _body(wyll, [giants])):
        cards = _themes(body, ["ramp"])["cards"]
        assert cards and all(_ci(c["card"]) <= {"R", "G"} for c in cards)
        assert any("G" in _ci(c["card"]) for c in cards)
        assert {_id(wyll), _id(giants)}.isdisjoint({c["card"]["id"] for c in cards})


def test_theme_suggest_refuses_an_illegal_zone_and_keeps_old_bodies():
    bad = client.post("/deck/theme-suggest",
                      json={**_body(TH, ["Krenko, Mob Boss"]), "themes": ["ramp"]})
    assert bad.status_code == 400 and "Krenko, Mob Boss" in bad.json()["detail"]
    alone = client.post("/deck/theme-suggest",
                        json={"commander_id": _id("Raised by Giants"), "themes": ["ramp"]})
    assert alone.status_code == 400 and "Background" in alone.json()["detail"]
    old = client.post("/deck/theme-suggest",
                      json={"commander_id": _id(TH), "themes": ["ramp"], "free_text": ""})
    assert old.status_code == 200
    assert all(_ci(c["card"]) <= GU for c in old.json()["cards"])


def test_old_bodies_without_a_commanders_zone_still_work():
    body = {"commander_id": _id(TH), "cards": [{"id": _id("Sol Ring")}]}
    for path in ("/deck/recommend", "/deck/cuts", "/deck/lands", "/deck/pivot"):
        assert client.post(path, json=body).status_code == 200
