"""Honest combo lists (plan F2): Store.deck_spellbook, /deck/combos and the cut guard
judge every Commander Spellbook combo with app/brackets.combo_status.

Synthetic combos over real card names, written by the real importer to a throwaway
SQLite file and loaded by the real Store loader on top of the test store's cards.
"""

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "import_spellbook"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db, doctor  # noqa: E402
from app import main as main_module  # noqa: E402
from app.store import Store, get_store  # noqa: E402

client = TestClient(main_module.app)
HASTE = "Creature with haste"


def _use(name, must_be_commander=False):
    out = {"card": {"name": name}, "quantity": 1}
    if must_be_commander:
        out["mustBeCommander"] = True
    return out


def _raw(cid, uses, templates=(), popularity=10):
    return {"id": cid, "status": "OK", "legalities": {"commander": True}, "identity": "",
            "popularity": popularity, "uses": uses,
            "requires": [{"quantity": 1, "template": {"name": t, "scryfallQuery": ""}}
                         for t in templates],
            "produces": [{"feature": {"name": "Infinite mana"}}]}


RAW = [
    _raw("pair", [_use("Lightning Bolt"), _use("Counterspell")], popularity=90),
    _raw("trio", [_use("Lightning Bolt"), _use("Counterspell"), _use("Llanowar Elves")],
         popularity=80),
    _raw("slot", [_use("Sol Ring"), _use("Mana Vault")], templates=[HASTE], popularity=70),
    _raw("cmdr", [_use("Krenko, Mob Boss", must_be_commander=True), _use("Lightning Bolt")],
         popularity=60),
]


@pytest.fixture
def sb(tmp_path, monkeypatch):
    """The test store's cards with the RAW combos (new schema) in place of its own."""
    import load_spellbook
    raw = tmp_path / "raw.jsonl"
    raw.write_text("\n".join(json.dumps(v) for v in RAW), encoding="utf-8")
    out = tmp_path / "spellbook.sqlite"
    assert load_spellbook.load(raw, out)["kept"] == len(RAW)
    con = sqlite3.connect(out)
    real = get_store()
    ids = {}
    for name in ("Lightning Bolt", "Counterspell", "Llanowar Elves", "Sol Ring", "Mana Vault",
                 "Krenko, Mob Boss", "The Ur-Dragon"):
        ids[name] = real._name_to_id.get(name.lower())
        if ids[name] is None:
            pytest.skip(f"{name!r} not in the card pool")
    store = Store.__new__(Store)
    store.__dict__.update({k: v for k, v in real.__dict__.items() if k != "_bracket_index"})
    with monkeypatch.context() as m:
        m.setattr(db, "query", lambda sql, params=(): con.execute(sql, params).fetchall())
        store._load_spellbook()
    assert store.spellbook_templates_known and len(store._spellbook) == len(RAW)
    monkeypatch.setattr(main_module, "get_store", lambda: store)
    return store, ids


def _groups(res):
    return ({c["combo_id"] for c in res["complete"]},
            {n["combo"]["combo_id"]: n["missing"] for n in res["near"]},
            {c["combo_id"] for c in res["needs_template"]})


# ---- Store.deck_spellbook ----------------------------------------------------------
def test_template_combo_is_its_own_group_and_never_complete(sb):
    store, i = sb
    deck = [i["Lightning Bolt"], i["Counterspell"], i["Sol Ring"], i["Mana Vault"],
            i["The Ur-Dragon"]]
    res = store.deck_spellbook(deck, commander_ids=[i["The Ur-Dragon"]])
    complete, near, needs = _groups(res)
    assert complete == {"pair"}
    assert needs == {"slot"}
    assert res["needs_template"][0]["templates"] == [HASTE]
    assert near == {"trio": i["Llanowar Elves"]}
    assert res["templates_known"] is True


def test_a_near_combo_with_a_template_slot_carries_it(sb):
    store, i = sb
    res = store.deck_spellbook([i["Sol Ring"], i["The Ur-Dragon"]],
                               commander_ids=[i["The Ur-Dragon"]])
    (entry,) = res["near"]
    assert entry["missing"] == i["Mana Vault"] and entry["combo"]["templates"] == [HASTE]


def test_a_must_be_commander_card_counts_only_in_the_command_zone(sb):
    store, i = sb
    krenko, bolt, ur = i["Krenko, Mob Boss"], i["Lightning Bolt"], i["The Ur-Dragon"]
    as_commander = store.deck_spellbook([krenko, bolt], commander_ids=[krenko])
    assert "cmdr" in _groups(as_commander)[0]
    in_the_99 = store.deck_spellbook([krenko, bolt, ur], commander_ids=[ur])
    assert all("cmdr" not in g for g in _groups(in_the_99))
    absent = store.deck_spellbook([bolt, ur], commander_ids=[ur])
    assert all("cmdr" not in g for g in _groups(absent)), "it cannot be added to the 99"


def test_the_old_call_signature_still_works(sb):
    store, i = sb
    deck = [i["Krenko, Mob Boss"], i["Lightning Bolt"], i["Sol Ring"], i["Mana Vault"]]
    res = store.deck_spellbook(deck)                  # command zone unknown: not checked
    complete, _near, needs = _groups(res)
    assert "cmdr" in complete and "slot" in needs and "slot" not in complete
    gated = store.deck_spellbook([i["Lightning Bolt"]], lambda _missing: False)
    assert gated["near"] == []


# ---- /deck/combos ------------------------------------------------------------------
def test_endpoint_returns_templates_two_card_flag_and_the_third_group(sb):
    _store, i = sb
    body = {"commander_id": i["The Ur-Dragon"],
            "cards": [{"id": i[n]} for n in ("Lightning Bolt", "Counterspell", "Sol Ring",
                                              "Mana Vault", "Krenko, Mob Boss")]}
    r = client.post("/deck/combos", json=body)
    assert r.status_code == 200
    data = r.json()
    assert data["templates_known"] is True
    (pair,) = data["complete"]                         # Krenko is in the 99: cmdr is out
    assert pair["combo_id"] == "pair" and pair["two_card"] is True and pair["templates"] == []
    (slot,) = data["needs_template"]
    assert slot["combo_id"] == "slot" and slot["templates"] == [HASTE]
    assert slot["two_card"] is False
    (trio,) = data["near"]
    assert trio["combo"]["combo_id"] == "trio" and trio["combo"]["two_card"] is False
    assert trio["missing"]["name"] == "Llanowar Elves"


def test_endpoint_counts_a_commanders_zone_card_as_commander(sb):
    _store, i = sb
    body = {"commander_id": i["The Ur-Dragon"],
            "cards": [{"id": i["Lightning Bolt"]},
                      {"id": i["Krenko, Mob Boss"], "zone": "Commanders"}]}
    data = client.post("/deck/combos", json=body).json()
    assert "cmdr" in {c["combo_id"] for c in data["complete"]}


def test_card_combos_endpoint_carries_the_new_fields(sb):
    _store, i = sb
    combos = client.get(f"/cards/{i['Sol Ring']}/spellbook-combos").json()
    (slot,) = combos
    assert slot["templates"] == [HASTE] and slot["two_card"] is False


# ---- the cut guard -----------------------------------------------------------------
def test_cuts_protect_only_truly_complete_combos(sb, monkeypatch):
    store, i = sb
    monkeypatch.setattr(store, "deck_engines", lambda _ids: {"engines": [], "combos": []})
    ur = i["The Ur-Dragon"]
    deck = [i[n] for n in ("Lightning Bolt", "Counterspell", "Sol Ring", "Mana Vault",
                           "Krenko, Mob Boss")]
    cut_ids = {c["card_id"] for c in doctor.suggest_cuts(store, ur, deck, limit=100)}
    # Bolt + Counterspell is complete: protected. Sol Ring + Mana Vault still needs a
    # creature with haste, and Krenko must be the commander: neither combo is live.
    assert cut_ids == {i["Sol Ring"], i["Mana Vault"], i["Krenko, Mob Boss"]}
