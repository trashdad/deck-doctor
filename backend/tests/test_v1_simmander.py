"""/v1/simmander serving API — fixture-schema tests (hand-checked numbers).

The fixture lives in its own schema (tests/fixtures/simmander_v1_fixture.py); the real
app's router is exercised through app.main with get_context overridden.
"""

import ast
import gzip
import json
import os
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg2  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.v1_simmander import auth, export, router as router_mod, settings  # noqa: E402
from app.v1_simmander.cardindex import CardIndex  # noqa: E402
from app.v1_simmander.repo import Repo  # noqa: E402
from app.v1_simmander.service import Context  # noqa: E402
from app.v1_simmander.stats import corpus_synergy, deck_summary, similarity  # noqa: E402
from tests.fixtures import simmander_v1_fixture as fx  # noqa: E402

TOKEN = "test-token-abc"
H = {"Authorization": f"Bearer {TOKEN}"}
P = "/v1/simmander"
K = fx.oid(1)          # Krenko's oracle id = its commander key


@pytest.fixture(scope="module")
def ctx():
    fx.seed()
    yield Context(Repo(schema=fx.SCHEMA), fx.card_index())
    fx.drop()


@pytest.fixture
def client(ctx, monkeypatch, tmp_path):
    monkeypatch.setenv(settings.TOKENS_ENV, f"other-token,{TOKEN}")
    monkeypatch.setenv(settings.MIN_DECKS_ENV, "3")
    monkeypatch.setenv(settings.EXPORT_DIR_ENV, str(tmp_path / "exports"))
    monkeypatch.delenv(settings.SERVE_EDHREC_ENV, raising=False)
    for env in (settings.RATE_ENV, settings.IP_RATE_ENV, settings.AUTH_FAIL_ENV,
                settings.PRECONS_ENV, settings.CARD_UPDATE_STATE_ENV):
        monkeypatch.delenv(env, raising=False)
    auth.reset_all()
    app.dependency_overrides[router_mod.get_context] = lambda: ctx
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(router_mod.get_context, None)


def get(client, path, **kw):
    return client.get(P + path, headers=kw.pop("headers", H), **kw)


# ---- auth (fail closed) ------------------------------------------------------------

def test_disabled_when_no_tokens(client, monkeypatch):
    monkeypatch.setenv(settings.TOKENS_ENV, " , ")
    r = get(client, "/freshness")
    assert r.status_code == 503 and "disabled" in r.json()["detail"]


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"},
                                     {"Authorization": f"Basic {TOKEN}"},
                                     {"Authorization": "Bearer "}])
def test_401_missing_or_invalid(client, headers):
    r = get(client, "/commanders", headers=headers)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert TOKEN not in r.text


def test_every_route_requires_token(client):
    for route in router_mod.router.routes:
        path = route.path.replace("{key:path}", K).replace("{name:path}", "Sol Ring") \
                         .replace("{deck_id:path}", "k1")
        assert client.get(path).status_code == 401, path


def test_rate_limit_per_token(client, monkeypatch):
    monkeypatch.setenv(settings.RATE_ENV, "2")
    assert get(client, "/freshness").status_code == 200
    assert get(client, "/freshness").status_code == 200
    r = get(client, "/freshness")
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1
    other = {"Authorization": "Bearer other-token"}
    assert get(client, "/freshness", headers=other).status_code == 200


def test_gen_token_prints_only_a_token(capsys):
    import runpy
    runpy.run_module("app.v1_simmander.gen_token", run_name="__main__")
    out = capsys.readouterr().out
    assert out.endswith("\n") and len(out.strip()) >= 40 and " " not in out.strip()


# ---- freshness -------------------------------------------------------------------

def test_freshness(client, monkeypatch, tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"scryfall_updated_at": "2026-11-26T10:06:21.722+00:00"}))
    monkeypatch.setenv(settings.CARD_UPDATE_STATE_ENV, str(state))
    b = get(client, "/freshness").json()
    assert b["schema_version"] == 1 and b["sources"]
    assert b["data_as_of"] == "2026-11-27"
    assert b["datasets"] == {"decklists": "2026-11-27", "corpus": "2026-11-27",
                             "edhrec_commanders": "2026-11-20", "edhrec_salt": "2026-11-21",
                             "combos": None, "cards": "2026-11-26",
                             "precons": b["datasets"]["precons"],
                             "commander_similarity": None}
    assert b["details"]["corpus"] == {"loaded_at": "2026-11-27T05:00:00Z",
                                      "newest_deck_date": "2026-11-01", "deck_count": 9}
    monkeypatch.setenv(settings.SERVE_EDHREC_ENV, "off")
    monkeypatch.delenv(settings.CARD_UPDATE_STATE_ENV)
    b = get(client, "/freshness").json()
    assert b["datasets"]["edhrec_salt"] is None and b["datasets"]["cards"] is None
    assert b["details"]["edhrec_serving"] is False and b["details"]["edhrec"] is None


# ---- commanders --------------------------------------------------------------------

def test_commanders_cover_corpus_and_edhrec(client):
    b = get(client, "/commanders").json()
    names = [c["name"] for c in b["commanders"]]
    assert names == ["Krenko, Mob Boss", "Thrasios, Triton Hero",
                     "Archangel Avacyn // Avacyn, the Purifier", "Totally Unknown Cmdr",
                     "Tymna the Weaver", "Alisaie Leveilleur"]
    assert [c["deck_count"] for c in b["commanders"]] == [3, 2, 1, 1, 1, 0]
    kr = b["commanders"][0]
    assert kr["key"] == K and kr["oracle_id"] == K and kr["color_identity"] == ["R"]
    assert kr["known_from"] == ["corpus", "edhrec"] and kr["partner_kind"] is None
    assert b["commanders"][1]["known_from"] == ["corpus"]
    unk = b["commanders"][3]
    assert unk["oracle_id"] is None and unk["oracle_id_reason"] and unk["key"] == unk["name"]
    al = b["commanders"][5]
    assert al["known_from"] == ["edhrec"] and al["partner_kind"] == "partner_with"
    assert al["partner_with"] == {"name": "Alphinaud Leveilleur", "oracle_id": fx.oid(10)}
    assert al["partner_pair_key"] == f"{fx.oid(9)}+{fx.oid(10)}"
    assert b["commanders"][1]["partner_kind"] == "partner"
    assert b["total"] == 6 and b["data_as_of"] == "2026-11-27" and "edhrec" not in kr


def test_commanders_pagination_min_decks_and_edhrec_gate(client, monkeypatch):
    b = get(client, "/commanders", params={"limit": 2, "offset": 1}).json()
    assert [c["name"] for c in b["commanders"]] == [
        "Thrasios, Triton Hero", "Archangel Avacyn // Avacyn, the Purifier"]
    assert get(client, "/commanders", params={"min_decks": 2}).json()["total"] == 2
    e = get(client, "/commanders", params={"include": "edhrec", "limit": 1}).json()
    assert e["commanders"][0]["edhrec"] == {"num_decks": 12000, "rank": 5, "salt": 1.1}
    monkeypatch.setenv(settings.SERVE_EDHREC_ENV, "off")
    off = get(client, "/commanders", params={"include": "edhrec"}).json()
    assert "Alisaie Leveilleur" not in [c["name"] for c in off["commanders"]]
    assert all("edhrec" not in c for c in off["commanders"]) and off["edhrec_note"]


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 1001}, {"offset": -1},
                                    {"min_decks": -1}, {"include": "everything"}])
def test_commanders_validation(client, params):
    assert get(client, "/commanders", params=params).status_code == 422


# ---- per-commander cards (hand-checked) ------------------------------------------------

def test_commander_cards_math(client):
    b = get(client, f"/commanders/{K}/cards").json()
    assert b["key"] == K and b["deck_count"] == 3          # k3's lower-case spelling counts
    assert b["commanders"] == [{"name": "Krenko, Mob Boss", "oracle_id": K}]
    assert b["corpus_synergy_reason"] is None and b["data_as_of"] == "2026-11-27"
    rows = {c["name"]: c for c in b["cards"]}
    assert [c["name"] for c in b["cards"]] == ["Goblin Matron", "Sol Ring",
                                              "Lightning Bolt", "Mountain"]
    assert "Krenko, Mob Boss" not in rows                  # the commander itself is excluded
    sr = rows["Sol Ring"]
    assert sr["decks_with_card"] == 2 and sr["corpus_inclusion_pct"] == 66.67
    assert sr["corpus_baseline_pct"] == 77.78
    assert sr["corpus_synergy"] == round(2 / 3 - 7 / 9, 4) == -0.1111
    assert rows["Goblin Matron"]["corpus_synergy"] == round(2 / 3 - 2 / 9, 4)
    assert rows["Lightning Bolt"]["corpus_synergy"] == round(1 / 3 - 2 / 9, 4)
    assert rows["Mountain"]["corpus_synergy"] == round(1 / 3 - 1 / 9, 4)
    assert sr["oracle_id"] == fx.oid(2) and "edhrec" not in sr


def test_corpus_synergy_pure():
    assert corpus_synergy(2, 3, 7, 9, 3) == -0.1111
    assert corpus_synergy(2, 2, 7, 9, 3) is None
    assert corpus_synergy(5, 5, 0, 9, 1) == 1.0            # clamped


def test_commander_cards_summary(client):
    s = get(client, f"/commanders/{K}/cards").json()["summary"]
    # k1 (4 names incl. a Mountain) is a partial list, NOT a 100-card deck with 97 basics
    assert s["land_count_decks"] == 0 and s["land_count_excluded_decks"] == 3
    assert s["land_count_mean"] is None and s["land_count_method"] is None
    assert "partial" in s["reason"]
    assert s["nonland_mana_value_mean"] == round(21 / 8, 2)
    assert s["nonland_mana_value_stdev"] == 1.32
    assert s["cmc_histogram"] == {"0": 0.0, "1": 1.0, "2": 0.0, "3": 0.67, "4": 1.0,
                                  "5": 0.0, "6": 0.0, "7+": 0.0}
    assert s["curve_decks"] == 3 and s["curve_excluded_decks"] == 0


def _deck_cards(n_spells=60, n_duals=9):
    cards = [{"name": "Cmdr", "type_line": "Legendary Creature", "cmc": 3, "oracle_text": ""}]
    cards += [{"name": f"Spell {i}", "type_line": "Instant", "cmc": i % 8, "oracle_text": ""}
              for i in range(n_spells)]
    cards += [{"name": f"Dual {i}", "type_line": "Land", "cmc": 0, "oracle_text": ""}
              for i in range(n_duals)]
    cards += [{"name": n, "type_line": f"Basic Land — {n}", "cmc": 0, "oracle_text": ""}
              for n in ("Forest", "Island")]
    return cards


def test_summary_partial_list_with_basic_is_excluded():
    cards = _deck_cards()
    idx = CardIndex(cards)
    partial = {c["name"]: None for c in cards[:20]} | {"Forest": None}   # 20 names + a basic
    s = deck_summary([partial], idx, deck_count=1, min_decks=1)
    assert s["land_count_mean"] is None and s["land_count_excluded_decks"] == 1


def test_summary_multi_copy_cards():
    from tests.fixtures.simmander_v1_fixture import CARDS
    dwarves = next(c for c in CARDS if c["name"] == "Seven Dwarves")
    cards = _deck_cards(n_spells=53) + [dwarves]
    idx = CardIndex(cards)
    presence = {c["name"]: None for c in cards}
    s = deck_summary([presence], idx, 1, 1)          # 7 Dwarves of unknown qty: no inference
    assert s["land_count_mean"] is None and s["land_count_excluded_decks"] == 1
    assert s["curve_decks"] == 0 and s["curve_excluded_decks"] == 1
    exact = {c["name"]: 1 for c in cards} | {"Seven Dwarves": 7, "Forest": 15, "Island": 15}
    e = deck_summary([exact], idx, 1, 1)
    assert e["land_count_mean"] == 39.0
    assert e["cmc_histogram"]["2"] == sum(1 for i in range(53) if i % 8 == 2) + 7
    assert e["curve_decks"] == 1


def test_summary_quantity_weighted_curve_and_mixed_method():
    cards = _deck_cards()
    idx = CardIndex(cards)
    exact = {c["name"]: 1 for c in cards} | {"Spell 1": 4, "Forest": 15, "Island": 11}
    inferred = {c["name"]: None for c in cards}
    s = deck_summary([exact], idx, 1, 1)
    mvs = [i % 8 for i in range(60)] + [3, 1, 1, 1]          # commander 3, three extra Spell 1
    assert s["nonland_mana_value_mean"] == round(sum(mvs) / len(mvs), 2)
    assert s["cmc_histogram"]["1"] == mvs.count(1)
    m = deck_summary([exact, inferred], idx, 2, 1)
    assert m["land_count_method"].startswith("mixed") and m["land_count_decks"] == 2


def test_summary_shape_is_stable_below_min_decks():
    full = deck_summary([{"Cmdr": None}], CardIndex(_deck_cards()), 1, 1)
    empty = deck_summary([], CardIndex([]), 0, 10)
    assert set(full) == set(empty)


def test_singleton_rule_recognises_up_to_n():
    from app.v1_simmander.cardindex import is_multi_copy, singleton_exact
    from tests.fixtures.simmander_v1_fixture import CARDS
    by = {c["name"]: c for c in CARDS}
    for n in ("Seven Dwarves", "Nazgûl", "Relentless Rats"):
        assert is_multi_copy(by[n]) and not singleton_exact(by[n])
    assert singleton_exact(by["Sol Ring"]) and not singleton_exact(by["Mountain"])


def test_decklist_qty_for_multi_copy(ctx):
    deck = ctx.build_deck(("x1", "moxfield", "Krenko, Mob Boss"), [],
                          [("Krenko, Mob Boss",), ("Seven Dwarves",), ("Nazgûl",)], False)
    q = {c["name"]: c for c in deck["cards"]}
    assert q["Krenko, Mob Boss"]["qty"] == 1
    assert q["Seven Dwarves"]["qty"] is None and q["Seven Dwarves"]["qty_reason"]
    assert q["Nazgûl"]["qty"] is None and deck["qty_complete"] is False


def test_deck_summary_realistic_100_card_deck():
    cards = [{"name": "Cmdr", "type_line": "Legendary Creature", "cmc": 3}]
    cards += [{"name": f"Spell {i}", "type_line": "Instant", "cmc": i % 8} for i in range(60)]
    cards += [{"name": f"Dual {i}", "type_line": "Land", "cmc": 0} for i in range(9)]
    cards += [{"name": n, "type_line": f"Basic Land — {n}", "cmc": 0} for n in ("Forest", "Island")]
    idx = CardIndex(cards)
    deck = {c["name"]: None for c in cards}                 # 70 non-basic names + 2 basics
    s = deck_summary([deck], idx, deck_count=1, min_decks=1)
    assert s["land_count_mean"] == 9 + 30 and s["nonbasic_land_count_mean"] == 9.0
    exact = deck_summary([{**{c["name"]: 1 for c in cards[:70]}, "Forest": 15, "Island": 15}],
                         idx, 1, 1)
    assert exact["land_count_mean"] == 39.0 and "recorded" in exact["land_count_method"]
    few = deck_summary([deck], idx, deck_count=1, min_decks=10)
    assert few["land_count_mean"] is None and "10 decks" in few["reason"]


def test_commander_key_by_name_case_and_front_face(client):
    a = get(client, "/commanders/krenko, mob boss/cards").json()
    assert a["key"] == K and a["deck_count"] == 3
    av = get(client, "/commanders/Archangel Avacyn/cards").json()
    assert av["commanders"][0]["name"] == "Archangel Avacyn // Avacyn, the Purifier"
    assert av["deck_count"] == 1 and av["key"] == fx.oid(11)
    sl = get(client, "/commanders/Archangel Avacyn %2F%2F Avacyn, the Purifier/cards")
    assert sl.status_code == 200 and sl.json()["deck_count"] == 1


def test_commander_below_min_decks_has_null_synergy_and_summary(client):
    b = get(client, f"/commanders/{fx.oid(7)}/cards").json()     # Thrasios: t1, t3
    assert b["deck_count"] == 2
    assert all(c["corpus_synergy"] is None for c in b["cards"])
    assert "at least 3 decks" in b["corpus_synergy_reason"]
    assert b["summary"]["land_count_mean"] is None and b["summary"]["reason"]
    assert {c["name"] for c in b["cards"]} == {"Counterspell", "Tymna the Weaver", "Sol Ring"}


def test_partner_pair_key(client):
    key = f"{fx.oid(8)}+{fx.oid(7)}"                        # unsorted on purpose
    b = get(client, f"/commanders/{key}/cards").json()
    assert b["key"] == f"{fx.oid(7)}+{fx.oid(8)}"
    assert [c["name"] for c in b["commanders"]] == ["Thrasios, Triton Hero", "Tymna the Weaver"]
    assert b["deck_count"] == 2                             # t1 + t2; t3 lacks Tymna
    assert [(c["name"], c["decks_with_card"]) for c in b["cards"]] == [
        ("Sol Ring", 2), ("Counterspell", 1)]
    by_name = get(client, "/commanders/Tymna the Weaver+Thrasios, Triton Hero/cards").json()
    assert by_name["key"] == b["key"] and by_name["deck_count"] == 2
    e = get(client, f"/commanders/{key}/cards", params={"include": "edhrec"}).json()
    assert "partner pairs" in e["edhrec_note"]


@pytest.mark.parametrize("key,code", [("Nobody At All", 404), (f"{fx.oid(1)}+{fx.oid(1)}", 400),
                                      ("a+b+c", 400), ("Sol Ring+Nobody", 404)])
def test_commander_cards_errors(client, key, code):
    assert get(client, f"/commanders/{key}/cards").status_code == code


def test_commander_cards_pagination_and_min_inclusion(client):
    b = get(client, f"/commanders/{K}/cards", params={"limit": 2, "offset": 1}).json()
    assert [c["name"] for c in b["cards"]] == ["Sol Ring", "Lightning Bolt"]
    assert b["total_cards"] == 4
    m = get(client, f"/commanders/{K}/cards", params={"min_inclusion": 50}).json()
    assert [c["name"] for c in m["cards"]] == ["Goblin Matron", "Sol Ring"]
    for p in ({"min_inclusion": 101}, {"limit": 2001}, {"include": "x"}):
        assert get(client, f"/commanders/{K}/cards", params=p).status_code == 422


def test_commander_cards_edhrec_on_and_off(client, monkeypatch):
    b = get(client, f"/commanders/{K}/cards", params={"include": "edhrec"}).json()
    rows = {c["name"]: c for c in b["cards"]}
    assert rows["Goblin Matron"]["edhrec"] == {
        "inclusion_pct": 80.0, "synergy": 0.5, "category": "High Synergy Cards", "lift": 1.2,
        "num_decks": 800, "potential_decks": 1000, "trend_zscore": 0.3, "salt": None}
    assert rows["Sol Ring"]["edhrec"]["salt"] == 0.5 and rows["Sol Ring"]["edhrec"]["synergy"] is None
    sg = rows["Siege-Gang Commander"]                       # EDHREC-only card, unresolved name
    assert sg["decks_with_card"] == 0 and sg["oracle_id"] is None and sg["oracle_id_reason"]
    assert "EDHREC" in b["sources"]
    monkeypatch.setenv(settings.SERVE_EDHREC_ENV, "off")
    off = get(client, f"/commanders/{K}/cards", params={"include": "edhrec"}).json()
    assert all("edhrec" not in c for c in off["cards"]) and off["edhrec_note"]
    assert "Siege-Gang Commander" not in {c["name"] for c in off["cards"]}
    assert "EDHREC" not in off["sources"]


def test_edhrec_only_commander_gated(client, monkeypatch):
    on = get(client, "/commanders/Alisaie Leveilleur/cards", params={"include": "edhrec"})
    assert on.status_code == 200 and on.json()["deck_count"] == 0
    assert [c["name"] for c in on.json()["cards"]] == ["Sol Ring"]
    monkeypatch.setenv(settings.SERVE_EDHREC_ENV, "off")
    assert get(client, "/commanders/Alisaie Leveilleur/cards").status_code == 404


# ---- popularity ------------------------------------------------------------------------

def test_card_popularity(client):
    b = get(client, "/cards/popularity", params={"limit": 3}).json()
    assert b["all_decks"] == 9 and b["total"] > 3
    top = b["cards"][0]
    assert top == {"name": "Sol Ring", "oracle_id": fx.oid(2), "color_identity": [],
                   "decks_with_card": 7, "pct_of_all_decks": 77.78, "rank": 1, "identity_rank": 1}
    # competition ranks: Krenko and Thrasios both in 3 decks -> both rank 2, next is 4
    assert [(c["name"], c["rank"]) for c in b["cards"][1:3]] == [
        ("Krenko, Mob Boss", 2), ("Thrasios, Triton Hero", 2)]
    full = get(client, "/cards/popularity", params={"limit": 50}).json()["cards"]
    assert full[3]["rank"] == 4 and full[3]["decks_with_card"] == 2
    red = get(client, "/cards/popularity", params={"color_identity": "r"}).json()
    assert [(c["name"], c["identity_rank"]) for c in red["cards"]] == [
        ("Krenko, Mob Boss", 1), ("Goblin Matron", 2), ("Lightning Bolt", 2), ("Mountain", 4)]
    av = next(c for c in full if c["name"].startswith("Archangel Avacyn"))
    assert av["decks_with_card"] == 1          # two spellings in deck a1 count once (MED 7)
    ty = next(c for c in full if c["name"] == "Tymna the Weaver")
    assert ty["decks_with_card"] == 2          # 'Tymna the Weaver' + 'tymna the weaver'
    assert red["color_identity"] == ["R"]
    c = get(client, "/cards/popularity", params={"color_identity": "C"}).json()
    assert [x["name"] for x in c["cards"]] == ["Sol Ring"]
    assert get(client, "/cards/popularity", params={"color_identity": "RX"}).status_code == 400


# ---- salt (EDHREC-gated) ------------------------------------------------------------------

def test_salt(client, monkeypatch):
    b = get(client, "/salt").json()
    assert b["salt"] == {"Counterspell": 1.2, "Lightning Bolt": 0.3, "Sol Ring": 0.5}
    assert list(b["salt"]) == ["Counterspell", "Lightning Bolt", "Sol Ring"]
    assert b["data_as_of"] == "2026-11-21" and b["count"] == 3
    one = get(client, "/cards/counterspell/salt").json()
    assert one["name"] == "Counterspell" and one["salt"] == 1.2 and one["salt_rank"] == 50
    assert one["oracle_id"] == fx.oid(5)
    assert get(client, "/cards/Goblin Matron/salt").status_code == 404
    monkeypatch.setenv(settings.SERVE_EDHREC_ENV, "off")
    for path in ("/salt", "/cards/Counterspell/salt"):
        r = get(client, path)
        assert r.status_code == 404 and "DECKDOCTOR_SERVE_EDHREC" in r.json()["detail"]


# ---- decklists --------------------------------------------------------------------------

def test_decklists_listing(client):
    b = get(client, "/decklists").json()
    assert b["total"] == 9 and [d["id"] for d in b["decklists"]] == sorted(
        d[0] for d in fx.DECKS)
    k1 = next(d for d in b["decklists"] if d["id"] == "k1")
    assert k1["commanders"] == [{"name": "Krenko, Mob Boss", "oracle_id": K}]
    assert k1["date"] == "2026-11-01" and k1["date_kind"] == "updated"
    assert k1["source"] == "moxfield" and k1["companion"] is None
    cards = {c["name"]: c for c in k1["cards"]}
    assert cards["Sol Ring"]["qty"] == 1 and cards["Mountain"]["qty"] is None
    assert cards["Mountain"]["qty_reason"] and k1["qty_complete"] is False
    assert k1["size"] == 4 and k1["size_kind"] == "distinct_names"
    k2 = next(d for d in b["decklists"] if d["id"] == "k2")
    assert k2["qty_complete"] is True and k2["size_kind"] == "cards" and k2["size"] == 3


def test_decklists_filters_and_pagination(client):
    k = get(client, "/decklists", params={"commander": K}).json()
    assert [d["id"] for d in k["decklists"]] == ["k1", "k2", "k3"]
    s = get(client, "/decklists", params={"commander": K, "since": "2026-10-15"}).json()
    assert [d["id"] for d in s["decklists"]] == ["k1"]       # undated k3 never matches 'since'
    p = get(client, "/decklists", params={"limit": 2, "offset": 2}).json()
    assert [d["id"] for d in p["decklists"]] == ["k1", "k2"]   # a1 e1 | k1 k2 | k3 ...
    assert p["total"] == 9
    pair = get(client, "/decklists",
               params={"commander": f"{fx.oid(7)}+{fx.oid(8)}"}).json()
    assert [d["id"] for d in pair["decklists"]] == ["t1", "t2"]
    assert [c["name"] for c in pair["decklists"][0]["commanders"]] == [
        "Thrasios, Triton Hero", "Tymna the Weaver"]
    for prm in ({"since": "2026-13-01"}, {"since": "yesterday"}, {"limit": 101}):
        assert get(client, "/decklists", params=prm).status_code in (400, 422)


def test_decklist_by_id_partner_candidates_companion(client):
    t1 = get(client, "/decklists/t1").json()
    assert t1["data_as_of"] == "2026-11-27" and t1["schema_version"] == 1
    assert t1["commanders"] == [{"name": "Thrasios, Triton Hero", "oracle_id": fx.oid(7)}]
    assert t1["partner_candidates"] == [{"name": "Tymna the Weaver", "oracle_id": fx.oid(8)}]
    assert t1["companion"]["name"] == "Lurrus of the Dream-Den"
    assert t1["companion"]["oracle_id"] is None and t1["companion"]["oracle_id_reason"]
    u1 = get(client, "/decklists/u1").json()
    mc = next(c for c in u1["cards"] if c["name"] == "Mystery Card")
    assert mc["oracle_id"] is None and mc["oracle_id_reason"]
    assert get(client, "/decklists/nope").status_code == 404


# ---- combos / precons ------------------------------------------------------------------

def test_combos(client):
    b = get(client, "/combos", params={"card": "sol ring"}).json()
    assert b["card"] == {"name": "Sol Ring", "oracle_id": fx.oid(2)}
    assert [c["combo_id"] for c in b["combos"]] == ["fxA", "fxB"]     # popularity desc, null last
    assert b["combos"][0]["produces"] == ["Infinite mana"]
    assert {c["name"] for c in b["combos"][0]["cards"]} == {"Sol Ring", "Lightning Bolt"}
    assert b["total"] == 2 and b["data_as_of"] is None
    assert get(client, "/combos", params={"card": "Sol Ring", "offset": 1}).json()[
        "combos"][0]["combo_id"] == "fxB"
    assert get(client, "/combos", params={"card": "Mountain"}).json()["total"] == 0
    assert get(client, "/combos", params={"card": "No Such Card"}).status_code == 404
    assert get(client, "/combos").status_code == 422


def test_precons(client, monkeypatch, tmp_path):
    p = tmp_path / "precons.json"
    p.write_text(json.dumps({
        "_meta": {"fetched": "2026-11-06"},
        "Deck B [ZZZ]": {"commanders": ["Krenko, Mob Boss"], "set_code": "ZZZ",
                         "release_date": "2024-01-01", "mtgjson_file": "DeckB_ZZZ",
                         "cards": ["Sol Ring", "Mountain", "Relentless Rats", "Weird Card"]},
        "Deck A [YYY]": {"commanders": ["Thrasios, Triton Hero"], "set_code": "YYY",
                         "release_date": "2020-01-01", "cards": ["Counterspell"]},
    }), encoding="utf-8")
    monkeypatch.setenv(settings.PRECONS_ENV, str(p))
    b = get(client, "/precons").json()
    assert b["data_as_of"] == "2026-11-06" and b["total"] == 2
    assert [x["id"] for x in b["precons"]] == ["Deck A [YYY]", "DeckB_ZZZ"]
    cards = {c["name"]: c for c in b["precons"][1]["cards"]}
    assert cards["Sol Ring"]["qty"] == 1
    assert cards["Mountain"]["qty"] is None and cards["Relentless Rats"]["qty"] is None
    assert cards["Weird Card"]["oracle_id"] is None
    assert b["precons"][1]["commanders"] == [{"name": "Krenko, Mob Boss", "oracle_id": K}]
    assert get(client, "/precons", params={"limit": 1, "offset": 1}).json()["precons"][0][
        "name"] == "Deck B [ZZZ]"


def test_real_precons_file_parses():
    from app.v1_simmander.service import load_precons
    meta, decks = load_precons()
    if not decks:
        pytest.skip("data/precons/precons.json not present")
    assert meta.get("fetched") and all(d["id"] and d["name"] and "cards" in d for d in decks)


# ---- size cap / methods / no network / no writes ---------------------------------------------

def test_response_size_cap(client, monkeypatch):
    monkeypatch.setattr(router_mod, "MAX_RESPONSE_BYTES", 200)
    r = get(client, "/decklists")
    assert r.status_code == 413 and "smaller limit" in r.json()["detail"]


def test_only_get_routes():
    for route in router_mod.router.routes:
        assert route.methods <= {"GET", "HEAD"}, route.path


def test_no_network_or_collector_imports():
    banned = ("requests", "httpx", "urllib", "http", "socket", "aiohttp", "ftplib", "smtplib",
              "scrape_decklists", "card_update", "import_spellbook", "tools")
    pkg = Path(router_mod.__file__).parent
    allowed_relative = {"", "settings", "cardindex", "repo", "stats", "service", "auth",
                        "export", "router", "gen_token", "store", "db", "config"}
    for f in pkg.glob("*.py"):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:                       # relative: only known app modules
                    mod = node.module or ""
                    assert mod in allowed_relative, f"{f.name} imports {'.' * node.level}{mod}"
                    if not mod:
                        for a in node.names:
                            assert a.name in allowed_relative, f"{f.name} imports .{a.name}"
                    continue
                mods = [node.module or ""]
            for m in mods:
                assert not set(m.split(".")) & set(banned), f"{f.name} imports {m}"


def test_v1_routes_hidden_from_public_openapi(client):
    spec = client.get("/openapi.json").json()
    assert not [p for p in spec["paths"] if p.startswith("/v1/simmander")]
    r = client.head(P + "/freshness")                      # HEAD without a token
    assert r.status_code in (401, 405) and r.status_code != 200


def test_no_socket_use_during_requests(client, monkeypatch):
    # The event loop's own self-pipe connects to loopback (Windows socketpair); anything
    # else from Python code is a network fetch. Postgres goes through libpq (C), not here.
    real_connect = socket.socket.connect
    seen = []

    def guarded(self, address, *a, **k):
        host = address[0] if isinstance(address, tuple) else address
        if host not in ("127.0.0.1", "::1", "localhost"):
            seen.append(address)
            raise AssertionError(f"the serving API must not open network connections ({host})")
        return real_connect(self, address, *a, **k)

    def boom(*a, **k):
        seen.append(a)
        raise AssertionError("the serving API must not open network connections")
    monkeypatch.setattr(socket.socket, "connect", guarded)
    monkeypatch.setattr(socket, "create_connection", boom)
    for path, params in [("/freshness", {}), ("/commanders", {"include": "edhrec"}),
                         (f"/commanders/{K}/cards", {"include": "edhrec"}),
                         ("/cards/popularity", {}), ("/salt", {}), ("/decklists", {}),
                         ("/combos", {"card": "Sol Ring"}), ("/precons", {}),
                         ("/export/decklists.jsonl.gz", {})]:
        assert get(client, path, params=params).status_code in (200, 404), path
    assert seen == []


def test_repo_is_read_only(ctx):
    with pytest.raises(psycopg2.errors.ReadOnlySqlTransaction):
        ctx.repo.rows("CREATE TABLE v1sim_fx.should_not_exist (x int)")
    with pytest.raises(psycopg2.errors.ReadOnlySqlTransaction):
        ctx.repo.rows("DELETE FROM corpus_decks")
    assert ctx.repo.one("SELECT COUNT(*) FROM corpus_decks")[0] == 9


# ---- similarity + exports ------------------------------------------------------------------

def test_similarity_pure():
    out = similarity({"a": {"x": 1.0, "y": 1.0}, "b": {"x": 1.0, "y": 1.0}, "c": {"z": 1.0},
                      "d": {"x": 1.0}})
    assert out["a"][0] == ("b", 1.0) and out["a"][1] == ("d", round(1 / 2 ** 0.5, 4))
    assert out["c"] == []


def _build(ctx, d: Path, **kw):
    return export.build(lambda: ctx, d, min_cards=1, **kw)


def _lines(path: Path) -> list[dict]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as fh:
        return [json.loads(x) for x in fh]


def test_export_builder_files(client, ctx, tmp_path, monkeypatch):
    out = tmp_path / "exports"
    stats = _build(ctx, out)
    assert stats["commander_cards"]["commanders"] == 6 and stats["decklists"]["decks"] == 9
    plain, gz = _lines(out / export.COMMANDER_CARDS), _lines(out / export.COMMANDER_CARDS_GZ)
    assert plain == gz
    head = plain[0]
    assert head["kind"] == "commander-cards" and head["count"] == len(plain) - 1 == 6
    assert head["schema_version"] == 1 and head["data_as_of"] == "2026-11-27"
    assert head["edhrec_included"] is True
    kr = next(p for p in plain[1:] if p["key"] == K)
    api = get(client, f"/commanders/{K}/cards", params={"include": "edhrec", "limit": 2000}).json()
    assert kr["cards"] == api["cards"] and kr["summary"] == api["summary"]
    assert kr["limit"] is None and "similar" in kr
    dl = _lines(out / export.DECKLISTS_GZ)
    assert dl[0]["kind"] == "decklists" and dl[0]["count"] == 9 == len(dl) - 1
    assert [d["id"] for d in dl[1:]] == sorted(d[0] for d in fx.DECKS)
    assert dl[1:] == get(client, "/decklists", params={"limit": 100}).json()["decklists"]
    assert not [p for p in out.iterdir() if p.name.startswith(".")]   # no temp files left
    sim = json.loads((out / "commander-similar.json").read_text(encoding="utf-8"))
    assert sim["kind"] == "commander-similar" and list(sim["neighbours"]) == ["Krenko, Mob Boss"]


def test_similar_endpoint(client, ctx, tmp_path, monkeypatch):
    assert get(client, f"/commanders/{K}/similar").status_code == 503    # not built yet
    out = tmp_path / "exports"
    _build(ctx, out)
    b = get(client, f"/commanders/{K}/similar").json()
    assert b["key"] == K and b["formula"] and b["min_decks"] == 3
    assert b["similar"] == [] and b["similar_reason"] is None   # Krenko is the only >=3-deck cmdr
    t = get(client, f"/commanders/{fx.oid(7)}/similar").json()
    assert t["similar"] == [] and "at least 3" in t["similar_reason"]
    assert get(client, "/commanders/Nobody/similar").status_code == 404
    card = get(client, f"/commanders/{K}/cards").json()
    assert card["similar"] == [] and card["similar_reason"] is None


def test_similarity_neighbours_with_low_min_decks(client, ctx, tmp_path, monkeypatch):
    monkeypatch.setenv(settings.MIN_DECKS_ENV, "1")
    out = tmp_path / "exports"
    _build(ctx, out)
    # Tymna's positive-synergy vector {Thrasios, Sol Ring} overlaps Avacyn's {Sol Ring}
    # and the unknown commander's {Mystery Card, Sol Ring}.
    b = get(client, f"/commanders/{fx.oid(8)}/similar").json()
    assert {x["name"] for x in b["similar"]} == {"Archangel Avacyn // Avacyn, the Purifier",
                                                 "Totally Unknown Cmdr"}
    first = b["similar"][0]
    assert set(first) == {"key", "name", "oracle_id", "score", "deck_count"}
    assert 0 < first["score"] <= 1
    scores = [x["score"] for x in b["similar"]]
    assert scores == sorted(scores, reverse=True)


def test_export_serving_conditional(client, ctx, tmp_path, monkeypatch):
    path = P + "/export/commander-cards.jsonl"
    assert client.get(path, headers=H).status_code == 404                # not built
    _build(ctx, tmp_path / "exports")
    r = client.get(path, headers=H)
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    etag, lm = r.headers["etag"], r.headers["last-modified"]
    assert r.headers["x-data-as-of"] == "2026-11-27"
    assert json.loads(r.text.splitlines()[0])["kind"] == "commander-cards"
    assert client.get(path, headers={**H, "If-None-Match": etag}).status_code == 304
    assert client.get(path, headers={**H, "If-None-Match": f"W/{etag}"}).status_code == 304
    assert client.get(path, headers={**H, "If-None-Match": '"other"'}).status_code == 200
    assert client.get(path, headers={**H, "If-Modified-Since": lm}).status_code == 304
    old = "Mon, 01 Jan 2001 00:00:00 GMT"
    assert client.get(path, headers={**H, "If-Modified-Since": old}).status_code == 200
    gz = client.get(P + "/export/decklists.jsonl.gz", headers=H)
    assert gz.status_code == 200
    assert json.loads(gzip.decompress(gz.content).splitlines()[0])["kind"] == "decklists"
    assert client.get(P + "/export/commander-cards.jsonl.gz", headers=H).status_code == 200
    assert client.get(path).status_code == 401
    monkeypatch.setenv(settings.SERVE_EDHREC_ENV, "off")      # file was built WITH edhrec
    assert client.get(path, headers=H).status_code == 404
    assert client.get(P + "/export/decklists.jsonl.gz", headers=H).status_code == 200


def test_export_without_edhrec_when_switch_off(client, ctx, tmp_path, monkeypatch):
    monkeypatch.setenv(settings.SERVE_EDHREC_ENV, "off")
    out = tmp_path / "exports"
    _build(ctx, out)
    lines = _lines(out / export.COMMANDER_CARDS)
    assert lines[0]["edhrec_included"] is False and lines[0]["count"] == 5   # no Alisaie
    assert all("edhrec" not in c for p in lines[1:] for c in p["cards"])
    assert client.get(P + "/export/commander-cards.jsonl", headers=H).status_code == 200


def test_atomic_file_keeps_old_content_on_failure(tmp_path):
    target = tmp_path / "f.jsonl"
    target.write_bytes(b"old\n")
    with pytest.raises(RuntimeError):
        with export.atomic_file(target) as fh:
            fh.write(b"half")
            raise RuntimeError("boom")
    assert target.read_bytes() == b"old\n"
    assert [p.name for p in tmp_path.iterdir()] == ["f.jsonl"]
    with export.atomic_file(target) as fh:
        fh.write(b"new\n")
    assert target.read_bytes() == b"new\n"


def _snapshot(d: Path) -> dict:
    return {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}


def test_export_rebuilds_once_then_publishes(ctx, tmp_path, monkeypatch):
    """A reload seen in attempt 1 -> nothing from attempt 1 is published; attempt 2
    runs with a FRESH Context and is published."""
    out = tmp_path / "exports"
    _build(ctx, out)
    good = _snapshot(out)
    real = Repo.table_oids
    calls = {"n": 0}
    seen_during_attempt1 = {}

    def once_changed(self, tables):
        calls["n"] += 1
        if calls["n"] == 2:                                   # end of attempt 1
            seen_during_attempt1.update(_snapshot(out))
            return ("reloaded",)
        return real(self, tables)
    monkeypatch.setattr(Repo, "table_oids", once_changed)
    made = []

    def factory():
        made.append(Context(Repo(schema=fx.SCHEMA), fx.card_index()))
        return made[-1]
    export.build(factory, out, min_cards=1)
    assert len(made) == 2 and made[0] is not made[1]
    assert seen_during_attempt1 == good                       # attempt 1 never published
    assert calls["n"] == 4
    assert not [p for p in out.iterdir() if p.name.startswith(".")]


def test_export_fails_twice_leaves_previous_generation(ctx, tmp_path, monkeypatch):
    out = tmp_path / "exports"
    _build(ctx, out)
    good = _snapshot(out)
    calls = {"n": 0}

    def flapping(self, tables):
        calls["n"] += 1
        return (calls["n"],)                                 # always "changed"
    monkeypatch.setattr(Repo, "table_oids", flapping)
    with pytest.raises(export.ExportError, match="two consecutive"):
        _build(ctx, out)
    assert _snapshot(out) == good
    assert not [p for p in out.iterdir() if p.name.startswith(".")]


def test_export_failure_mid_build_keeps_old_files_and_exits_nonzero(ctx, tmp_path, monkeypatch):
    out = tmp_path / "exports"
    _build(ctx, out)
    good = _snapshot(out)
    real = Context.build_deck
    n = {"i": 0}

    def flaky(self, *a, **k):
        n["i"] += 1
        if n["i"] == 5:
            raise RuntimeError("boom in deck 5")
        return real(self, *a, **k)
    monkeypatch.setattr(Context, "build_deck", flaky)
    monkeypatch.setattr(export, "_cli_context", lambda: ctx)
    monkeypatch.setattr(export.build, "__defaults__", (None, 1, None))
    assert export.main(["--out-dir", str(out)]) == 1
    assert _snapshot(out) == good                              # incl. commander-cards + index


def test_null_and_duplicate_deck_ids(ctx, tmp_path, client):
    from app import db
    with db.cursor(commit=True) as cur:
        cur.execute(f"INSERT INTO {fx.SCHEMA}.corpus_decks (deck_id, source, commander) "
                    "VALUES (NULL, 'moxfield', 'Krenko, Mob Boss'), "
                    "('k1', 'moxfield', 'Krenko, Mob Boss')")
    try:
        out = tmp_path / "exports"
        stats = _build(ctx, out, only="decklists")
        dl = _lines(out / export.DECKLISTS_GZ)
        assert dl[0]["count"] == stats["decklists"]["decks"] == 9 == len(dl) - 1
        k1 = next(d for d in dl[1:] if d["id"] == "k1")
        assert len(k1["cards"]) == 4                         # duplicate row did not double it
        ctx._cache.pop("lru:count", None)
        b = get(client, "/decklists", params={"limit": 100}).json()
        assert b["total"] == 9 and [d["id"] for d in b["decklists"]].count("k1") == 1
    finally:
        with db.cursor(commit=True) as cur:
            cur.execute(f"DELETE FROM {fx.SCHEMA}.corpus_decks WHERE deck_id IS NULL OR "
                        "(deck_id = 'k1' AND deck_date IS NULL)")
        ctx._cache.pop("lru:count", None)


def test_verify_rejects_wrong_count(tmp_path):
    stage = tmp_path
    with gzip.open(stage / export.DECKLISTS_GZ, "wt", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": "decklists", "count": 3}) + "\n" + "{}\n")
    with pytest.raises(export.ExportError, match="holds 1"):
        export.verify_generation(stage, "decklists")


def test_export_refuses_empty_card_catalog(ctx, tmp_path):
    empty = Context(Repo(schema=fx.SCHEMA), CardIndex([]))
    with pytest.raises(export.ExportError, match="card catalog"):
        export.build(lambda: empty, tmp_path)
    with pytest.raises(export.ExportError, match="card catalog"):
        export.build(lambda: ctx, tmp_path)                    # 14 < MIN_CARDS (10,000)
    assert not (tmp_path / export.DECKLISTS_GZ).exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_export_file_modes(ctx, tmp_path):
    out = tmp_path / "exports"
    _build(ctx, out)
    assert (out.stat().st_mode & 0o777) == 0o750
    for p in out.iterdir():
        assert (p.stat().st_mode & 0o777) == 0o640, p.name


def test_read_header_rewinds(tmp_path):
    plain = tmp_path / "a.jsonl"
    plain.write_bytes(b'{"kind":"x","count":1}\n{}\n')
    gzp = tmp_path / "a.jsonl.gz"
    gzp.write_bytes(gzip.compress(plain.read_bytes()))
    for path, is_gz in ((plain, False), (gzp, True)):
        with open(path, "rb") as fh:
            assert export.read_header(fh, is_gz)["kind"] == "x"
            assert fh.tell() == 0 and fh.read() == path.read_bytes()


def test_export_range_requests(client, ctx, tmp_path):
    _build(ctx, tmp_path / "exports")
    path = P + "/export/decklists.jsonl.gz"
    full = client.get(path, headers=H)
    body, etag = full.content, full.headers["etag"]
    assert full.headers["accept-ranges"] == "bytes"
    size = len(body)
    r = client.get(path, headers={**H, "Range": "bytes=0-9"})
    assert r.status_code == 206 and r.content == body[:10]
    assert r.headers["content-range"] == f"bytes 0-9/{size}"
    r = client.get(path, headers={**H, "Range": "bytes=10-"})
    assert r.status_code == 206 and r.content == body[10:]
    r = client.get(path, headers={**H, "Range": "bytes=-5"})
    assert r.status_code == 206 and r.content == body[-5:]
    r = client.get(path, headers={**H, "Range": f"bytes={size}-"})
    assert r.status_code == 416 and r.headers["content-range"] == f"bytes */{size}"
    r = client.get(path, headers={**H, "Range": "bytes=0-3", "If-Range": etag})
    assert r.status_code == 206 and r.content == body[:4]
    r = client.get(path, headers={**H, "Range": "bytes=0-3", "If-Range": '"stale"'})
    assert r.status_code == 200 and r.content == body
    r = client.get(path, headers={**H, "Range": "bytes=0-1,5-6"})
    assert r.status_code == 200 and r.content == body
    r = client.get(path, headers={**H, "Range": "bytes=0-3",
                                  "If-Range": full.headers["last-modified"]})
    assert r.status_code == 206


# ---- auth limits / DB errors / caching / pagination -------------------------------------

def test_ip_limit_runs_before_token_check(client, monkeypatch):
    monkeypatch.setenv(settings.IP_RATE_ENV, "3")
    bad = {"Authorization": "Bearer nope"}
    assert [get(client, "/freshness", headers=bad).status_code for _ in range(3)] == [401] * 3
    r = get(client, "/freshness", headers=bad)
    assert r.status_code == 429 and r.headers["retry-after"]
    assert get(client, "/freshness").status_code == 429       # same IP, even with a good token


def test_failed_auth_budget_per_ip(client, monkeypatch):
    monkeypatch.setenv(settings.AUTH_FAIL_ENV, "2")
    bad = {"Authorization": "Bearer nope"}
    codes = [get(client, "/freshness", headers=bad).status_code for _ in range(4)]
    assert codes == [401, 401, 429, 429]
    assert get(client, "/freshness").status_code == 200       # valid token still works


@pytest.mark.parametrize("exc", ["QueryCanceled", "UndefinedTable", "OperationalError"])
def test_db_errors_become_503(client, ctx, monkeypatch, exc):
    err = getattr(psycopg2.errors, exc, None) or getattr(psycopg2, exc)

    def boom(*a, **k):
        raise err("simulated")
    monkeypatch.setattr(ctx, "freshness", boom)
    r = get(client, "/freshness")
    assert r.status_code == 503 and r.headers["retry-after"] == "30"
    assert "simulated" not in r.text


def test_commander_aggregate_cached_for_small_pages(client, ctx, monkeypatch):
    ctx._cache.pop("lru:agg", None)
    calls = {"n": 0}
    real = Context._corpus_decks_for

    def counting(self, ck):
        calls["n"] += 1
        return real(self, ck)
    monkeypatch.setattr(Context, "_corpus_decks_for", counting)
    a = get(client, f"/commanders/{K}/cards", params={"limit": 1}).json()
    b = get(client, f"/commanders/{K}/cards", params={"limit": 1, "offset": 1}).json()
    assert calls["n"] == 1
    assert [c["name"] for c in a["cards"] + b["cards"]] == ["Goblin Matron", "Sol Ring"]
    assert a["total_cards"] == 4


def test_offset_cap_and_salt_paging(client):
    assert get(client, "/decklists", params={"offset": 1_000_001}).status_code == 422
    b = get(client, "/salt", params={"limit": 2, "offset": 1}).json()
    assert b["salt"] == {"Lightning Bolt": 0.3, "Sol Ring": 0.5}
    assert b["total"] == 3 and b["count"] == 2


def test_decklists_unknown_commander_404(client):
    assert get(client, "/decklists", params={"commander": "Nobody"}).status_code == 404
    assert get(client, "/decklists",
               params={"commander": "Sol Ring+Nobody"}).status_code == 404
    pair = get(client, "/decklists", params={"commander": f"{fx.oid(9)}+{fx.oid(10)}"})
    assert pair.status_code == 200 and pair.json()["total"] == 0   # known cards, no decks


def test_pair_matches_any_card_list_spelling(client):
    # t1 spells its partner 'tymna the weaver' (lower case) in the card list
    b = get(client, f"/commanders/{fx.oid(7)}+{fx.oid(8)}/cards").json()
    assert b["deck_count"] == 2
    d = get(client, "/decklists", params={"commander": f"{fx.oid(7)}+{fx.oid(8)}"}).json()
    assert [x["id"] for x in d["decklists"]] == ["t1", "t2"]


def test_export_head_matches_get_headers_without_body(client, ctx, tmp_path):
    _build(ctx, tmp_path / "exports")
    path = P + "/export/decklists.jsonl.gz"
    g = client.get(path, headers=H)
    h = client.head(path, headers=H)
    assert h.status_code == 200 and h.content == b""
    assert h.headers["etag"] == g.headers["etag"] and h.headers["last-modified"] == g.headers["last-modified"]
    assert int(h.headers["content-length"]) == len(g.content)
    assert client.head(path).status_code == 401  # auth still required
    assert client.head(path, headers={**H, "If-None-Match": g.headers["etag"]}).status_code == 304
