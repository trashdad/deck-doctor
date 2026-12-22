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

from app import doctor, graph  # noqa: E402
from app import main as main_module  # noqa: E402
from app.cut_to_100 import cut_to_100  # noqa: E402
from app.store import Store, get_store  # noqa: E402
from tests.fixtures.sqlite_db import use_sqlite  # noqa: E402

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
    # Commander Spellbook 5881-5975 as data/spellbook_raw.jsonl has it (review input).
    _raw("5881-5975", [_use("Anzrag, the Quake-Mole", must_be_commander=True),
                       _use("Anara, Wolvid Familiar")], popularity=50),
]
NAMES = ("Lightning Bolt", "Counterspell", "Llanowar Elves", "Sol Ring", "Mana Vault",
         "Krenko, Mob Boss", "The Ur-Dragon", "Anzrag, the Quake-Mole",
         "Anara, Wolvid Familiar", "Hullbreaker Horror")


def _store_with(tmp_path, monkeypatch, raw_combos, engines=()):
    """The test store's cards with `raw_combos` (new schema) in place of its combos and
    `engines` (name lists -> (engine_id, names, asserted)) in place of its engines rows."""
    import load_spellbook
    raw = tmp_path / "raw.jsonl"
    raw.write_text("\n".join(json.dumps(v) for v in raw_combos), encoding="utf-8")
    out = tmp_path / "spellbook.sqlite"
    assert load_spellbook.load(raw, out)["kept"] == len(raw_combos)
    con = sqlite3.connect(out)
    real = get_store()
    ids = {}
    for name in NAMES:
        ids[name] = real._name_to_id.get(name.lower())
        if ids[name] is None:
            pytest.skip(f"{name!r} not in the card pool")
    store = Store.__new__(Store)
    store.__dict__.update({k: v for k, v in real.__dict__.items()
                           if k not in ("_bracket_index", "_spellbook_keys")})
    with monkeypatch.context() as m:
        use_sqlite(m, con)
        store._load_spellbook()
    assert store.spellbook_templates_known and len(store._spellbook) == len(raw_combos)
    store._engines, store._engines_by_member = [], {}          # new lists: never the real ones
    for engine_id, names, asserted in engines:
        members = [ids[n] for n in names]
        store._engines.append({"engine_id": engine_id, "members": members,
                               "kind": "combo" if asserted else "cycle",
                               "asserted": asserted, "candidate": not asserted, "score": 1.0})
        for m_id in members:
            store._engines_by_member.setdefault(m_id, []).append(len(store._engines) - 1)
    monkeypatch.setattr(main_module, "get_store", lambda: store)
    return store, ids


@pytest.fixture
def sb(tmp_path, monkeypatch):
    """The test store's cards with the RAW combos and no engines rows."""
    return _store_with(tmp_path, monkeypatch, RAW)


def _combo_edges(g):
    return {frozenset((e["a"], e["b"])) for e in g["edges"] if e["kind"] == "combo"}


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
def test_cuts_protect_only_truly_complete_combos(sb):
    store, i = sb
    ur = i["The Ur-Dragon"]
    deck = [i[n] for n in ("Lightning Bolt", "Counterspell", "Sol Ring", "Mana Vault",
                           "Krenko, Mob Boss")]
    cut_ids = {c["card_id"] for c in doctor.suggest_cuts(store, ur, deck, limit=100)}
    # Bolt + Counterspell is complete: protected. Sol Ring + Mana Vault still needs a
    # creature with haste, and Krenko must be the commander: neither combo is live.
    assert cut_ids == {i["Sol Ring"], i["Mana Vault"], i["Krenko, Mob Boss"]}


def test_cut_to_100_and_the_graph_check_the_command_zone(sb):
    # Review input: The Ur-Dragon leads; Anzrag, which must be the commander for
    # 5881-5975, and Anara are in the 99. The combo is not live: no protection, no edge.
    store, i = sb
    ur, anzrag, anara = (i["The Ur-Dragon"], i["Anzrag, the Quake-Mole"],
                         i["Anara, Wolvid Familiar"])
    res = cut_to_100(store, ur, [anzrag, anara], target=2)
    assert {c["card_id"] for c in res["cuts"]} == {anzrag, anara}
    assert _combo_edges(graph.deck_graph(store, ur, [anzrag, anara])) == set()
    # Anzrag leading, or in the command zone beside the commander: live.
    led = cut_to_100(store, anzrag, [anara], target=1)
    assert led["cuts"] == [] and led["shortfall"] == 1
    beside = cut_to_100(store, ur, [anara], target=1, partner_ids=[anzrag])
    assert beside["cuts"] == [] and beside["shortfall"] == 1
    assert _combo_edges(graph.deck_graph(store, anzrag, [anara])) == {frozenset((anzrag, anara))}
    assert _combo_edges(graph.deck_graph(store, ur, [anara], partner_ids=[anzrag])) == {
        frozenset((anzrag, anara))}


def test_graph_endpoint_takes_the_commanders_zone(sb):
    _store, i = sb
    ur, anzrag, anara = (i["The Ur-Dragon"], i["Anzrag, the Quake-Mole"],
                         i["Anara, Wolvid Familiar"])
    pair = {"a": min(anzrag, anara), "b": max(anzrag, anara), "kind": "combo"}

    def combo_edges(body):
        r = client.post("/deck/graph", json=body)
        assert r.status_code == 200
        return [{k: e[k] for k in ("a", "b", "kind")} for e in r.json()["edges"]
                if e["kind"] == "combo"]

    assert combo_edges({"commander_id": ur, "cards": [{"id": anzrag}, {"id": anara}]}) == []
    assert combo_edges({"commander_id": ur, "cards": [{"id": anzrag, "zone": "Commanders"},
                                                      {"id": anara}]}) == [pair]


# ---- asserted engines rows in the cut guard and the graph ---------------------------
# Commander Spellbook 513-5034--46 as data/spellbook_raw.jsonl has it, and the
# data/scores.sqlite engines rows that name the same combo (asserted_combo = 1).
HULL_SLOT = "Permanent that can be cast using {C}"


@pytest.fixture
def sb_engines(tmp_path, monkeypatch):
    raw = RAW + [_raw("513-5034--46", [_use("Hullbreaker Horror"), _use("Sol Ring")],
                      templates=[HULL_SLOT], popularity=40)]
    hull = ["Hullbreaker Horror", "Sol Ring"]
    engines = [("513-5034--46", hull, True),              # same id as the Spellbook record
               ("hand-made", hull, True),                  # same cards, another id
               ("not-in-spellbook", ["Llanowar Elves", "Mana Vault"], True),
               ("mined", ["Counterspell", "Mana Vault"], False)]
    return _store_with(tmp_path, monkeypatch, raw, engines)


def test_asserted_rows_spellbook_has_follow_its_record_in_cuts(sb_engines):
    # Review input: The Ur-Dragon; Sol Ring, Hullbreaker Horror, Lightning Bolt. The
    # Spellbook record still needs a permanent cast with {C}: nothing is protected.
    store, i = sb_engines
    ur = i["The Ur-Dragon"]
    deck = [i["Sol Ring"], i["Hullbreaker Horror"], i["Lightning Bolt"]]
    assert {c["card_id"] for c in doctor.suggest_cuts(store, ur, deck, limit=10)} == set(deck)
    assert {c["card_id"] for c in cut_to_100(store, ur, deck, target=3)["cuts"]} == set(deck)
    assert _combo_edges(graph.deck_graph(store, ur, deck)) == set()


def test_asserted_rows_spellbook_lacks_still_protect_and_draw_edges(sb_engines):
    store, i = sb_engines
    ur = i["The Ur-Dragon"]
    elves, vault, spell = i["Llanowar Elves"], i["Mana Vault"], i["Counterspell"]
    deck = [elves, vault, spell]
    assert {c["card_id"] for c in doctor.suggest_cuts(store, ur, deck, limit=10)} == {spell}
    assert {c["card_id"] for c in cut_to_100(store, ur, deck, target=3)["cuts"]} == {spell}
    assert _combo_edges(graph.deck_graph(store, ur, deck)) == {frozenset((elves, vault))}


# ---- review of A2 (2026-12-22): asserted rows Spellbook covers, one-card rows --------
@pytest.fixture
def sb_one(tmp_path, monkeypatch):
    """sb_engines' rows plus a one-card asserted row, as data/scores.sqlite has for
    Persistent Petitioners and Skullclamp."""
    raw = RAW + [_raw("513-5034--46", [_use("Hullbreaker Horror"), _use("Sol Ring")],
                      templates=[HULL_SLOT], popularity=40)]
    hull = ["Hullbreaker Horror", "Sol Ring"]
    engines = [("513-5034--46", hull, True), ("hand-made", hull, True),
               ("not-in-spellbook", ["Llanowar Elves", "Mana Vault"], True),
               ("mined", ["Counterspell", "Mana Vault"], False),
               ("one-card", ["Counterspell"], True)]
    return _store_with(tmp_path, monkeypatch, raw, engines)


def _engine_ids(rows):
    return {r["engine_id"] for r in rows}


def test_card_combos_engines_leaves_out_rows_spellbook_covers_and_one_card_rows(sb_one):
    """The Explorer's Combos tab shows Spellbook's record (with its template slot) above
    this list; the asserted rows naming the same combo were shown again as bare combos."""
    _store, i = sb_one

    def rows(name):
        r = client.get(f"/cards/{i[name]}/combos-engines?limit=100")
        assert r.status_code == 200
        return _engine_ids(r.json())
    assert rows("Sol Ring") == set() and rows("Hullbreaker Horror") == set()
    assert rows("Mana Vault") == {"not-in-spellbook", "mined"}
    assert rows("Counterspell") == {"mined"}


def test_deck_engines_lists_no_covered_or_one_card_combo(sb_one):
    _store, i = sb_one
    names = ["Sol Ring", "Hullbreaker Horror", "Llanowar Elves", "Mana Vault", "Counterspell"]
    r = client.post("/deck/engines", json={"cards": [{"id": i[n]} for n in names]})
    assert r.status_code == 200
    assert _engine_ids(r.json()["combos"]) == {"not-in-spellbook"}
    assert _engine_ids(r.json()["engines"]) == {"mined"}


def test_a_one_card_asserted_row_protects_nothing(sb_one):
    store, i = sb_one
    # (Not Lightning Bolt: with Counterspell it is RAW's complete "pair" combo.)
    ur, spell, elves = i["The Ur-Dragon"], i["Counterspell"], i["Llanowar Elves"]
    assert store.deck_engines([spell, elves])["combos"] == []
    assert {c["card_id"] for c in doctor.suggest_cuts(store, ur, [spell, elves], limit=10)} \
        == {spell, elves}
    assert {c["card_id"] for c in cut_to_100(store, ur, [spell, elves], target=2)["cuts"]} \
        == {spell, elves}
