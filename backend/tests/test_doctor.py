"""SP8 Deck Doctor tests (completion + cuts)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app.doctor import TEMPLATE, category_of, complete_deck, suggest_cuts  # noqa: E402
from app.store import get_store  # noqa: E402
from app.suggest import BANLIST  # noqa: E402

store = get_store()
VALID_ZONES = {"Commanders", "Lands", "Ramp", "Card Draw", "Removal",
               "Board Wipes", "Counters", "Tokens", "Utility"}


def _id(name: str) -> str:
    cid = store._name_to_id.get(name.lower())
    assert cid, f"card not found: {name!r}"
    return cid


def _dragons(n: int) -> list[str]:
    """n real dragons inside Ur-Dragon's identity, by scanning the store."""
    out = []
    for cid, card in store._cards.items():
        tl = card.get("type_line") or ""
        if "Dragon" in tl and "Creature" in tl and "Legendary" not in tl:
            out.append(cid)
        if len(out) >= n:
            break
    return out


def test_complete_reaches_100_deterministic():
    ur = _id("The Ur-Dragon")
    deck = _dragons(5)
    r1 = complete_deck(store, ur, deck)
    r2 = complete_deck(store, ur, deck)
    assert r1["final_size"] == 100
    assert r1 == r2                                   # deterministic
    for a in r1["added"]:
        assert a["zone"] in VALID_ZONES


def test_complete_color_identity_and_banlist():
    # A mono-white EDHREC commander.
    cmd = next(
        (cid for cid in store._edhrec
         if store.get(cid) and set(store.get(cid)["color_identity"]) == {"W"}),
        None,
    )
    assert cmd, "no mono-white EDHREC commander found"
    r = complete_deck(store, cmd, [])
    basics = set()
    for a in r["added"]:
        card = store.get(a["card_id"])
        assert set(card["color_identity"]) <= {"W"}, card["name"]
        assert card["name"] not in BANLIST
        if "Basic" in (card.get("type_line") or ""):
            basics.add(card["name"])
    assert basics <= {"Plains"}


def test_complete_respects_existing_surplus():
    ur = _id("The Ur-Dragon")
    ramp = [cid for cid, c in store._cards.items()
            if category_of(store.get(cid)) == "ramp"
            and set(c.get("color_identity") or []) <= {"W", "U", "B", "R", "G"}][:12]
    r = complete_deck(store, ur, ramp)
    added_ramp = sum(1 for a in r["added"] if category_of(store.get(a["card_id"])) == "ramp")
    assert added_ramp == 0                            # quota already met (deficit 0)
    assert r["final_size"] == 100


def test_basics_follow_pips():
    ur = _id("The Ur-Dragon")
    # Heavy-red nonland seed: red cards with red pips.
    red = [cid for cid, c in store._cards.items()
           if "R" in (c.get("color_identity") or []) and "Land" not in (c.get("type_line") or "")
           and "{R}" in (c.get("mana_cost") or "")][:8]
    r = complete_deck(store, ur, red)
    basic_qty = {}
    for a in r["added"]:
        card = store.get(a["card_id"])
        if "Basic" in (card.get("type_line") or ""):
            basic_qty[card["name"]] = a["quantity"]
    assert basic_qty.get("Mountain", 0) == max(basic_qty.values())


def test_cuts_orders_low_contribution_first():
    ur = _id("The Ur-Dragon")
    # ON-plan dragons = the ones Ur-Dragon players actually run (EDHREC synergy).
    # (`_dragons(10)` picks store-order dragons, mostly unplayed ones with zero
    # signal, so "off-plan among the worst" used to hold only by id tie-break.)
    edh = store.edhrec_for(ur)
    dragons = sorted((cid for cid in edh
                      if "Dragon" in (store.get(cid) or {}).get("type_line", "")
                      and "Legendary" not in store.get(cid)["type_line"]),
                     key=lambda cid: -edh[cid][0])[:10]
    assert len(dragons) == 10
    # 2 off-plan mono-white creatures inside CI, absent from Ur-Dragon's EDHREC list.
    offplan = [cid for cid, c in store._cards.items()
               if set(c.get("color_identity") or []) == {"W"}
               and "Creature" in (c.get("type_line") or "")
               and cid not in edh
               and category_of(store.get(cid)) == "synergy"][:2]
    deck = dragons + offplan
    cuts = suggest_cuts(store, ur, deck, limit=10)
    contribs = [c["contribution"] for c in cuts]
    assert contribs == sorted(contribs)               # ascending (worst first)
    cut_ids = [c["card_id"] for c in cuts]
    assert ur not in cut_ids
    assert all(category_of(store.get(c)) != "land" for c in cut_ids)
    # the off-plan cards should be among the worst few
    assert any(o in cut_ids[:3] for o in offplan)


def test_cuts_protects_complete_combos():
    from app import store as store_module
    from tests.fixtures.spellbook_fixture import restore_spellbook_pg, seed_spellbook_pg
    members = seed_spellbook_pg(store)
    store_module.get_store.cache_clear()
    try:
        s = get_store()
        ur = s._name_to_id["the ur-dragon"]
        a = members["a_members"]                       # complete combo A in-deck
        deck = a + _dragons(5)
        cuts = suggest_cuts(s, ur, deck, limit=30)
        cut_ids = {c["card_id"] for c in cuts}
        assert not (set(a) & cut_ids)                  # combo members protected
    finally:
        restore_spellbook_pg()
        store_module.get_store.cache_clear()


def test_cuts_never_lead_with_format_staples():
    """Real-data regression: the Tune-up told a deck to cut Sol Ring first. Staples
    have ~0 commander *synergy* (everyone plays them) but very high EDHREC
    *inclusion*, so they must not rank among the weakest cards."""
    ur = _id("The Ur-Dragon")
    sol = _id("Sol Ring")
    offplan = [cid for cid, c in store._cards.items()
               if set(c.get("color_identity") or []) == {"W"}
               and "Creature" in (c.get("type_line") or "")
               and category_of(store.get(cid)) == "synergy"][:2]
    deck = _dragons(10) + offplan + [sol]
    cut_ids = [c["card_id"] for c in suggest_cuts(store, ur, deck, limit=5)]
    assert sol not in cut_ids


def test_why_a_cut_is_weak_counts_the_real_deck():
    """On real cards: the counts in every sentence are the ranks of the lead signal, and a
    card is never said to be below average on something it is above average on."""
    import re
    ur, dragons = _id("The Ur-Dragon"), _dragons(14)
    deck = dragons + [_id("Sol Ring"), _id("Llanowar Elves"), _id("Counterspell")]
    cuts = suggest_cuts(store, ur, deck, limit=30)
    assert len(cuts) == len(deck)                 # no combo here: every card is listed
    value = {c["card_id"]: {r["signal"]: r["value"] for r in c["reasons"]} for c in cuts}
    for v in value.values():                      # popularity is the better of its two reasons
        v["popularity"] = max(v.get("edhrec", 0.0), v.get("staple", 0.0))
    measures = {"popularity": "popularity", "being played with your cards": "cooccurrence",
                "mechanical synergy with your deck": "synergy"}
    weak = 0
    for c in cuts:
        m = re.match(r"below your deck's average on (.+?) \(.*; (\d+) of your (\d+) other nonland "
                     r"cards rate higher\)$", c["reason"])
        if not m:
            assert c["reason"].startswith("no weaker than your deck's average card")
            continue
        weak += 1
        signal = measures[m[1]]
        lead = c["reasons"][0]
        assert lead["signal"] == signal or signal == "popularity" and lead["signal"] in (
            "edhrec", "staple")
        assert lead["value"] == value[c["card_id"]][signal]
        mine, all_ = value[c["card_id"]][signal], [v[signal] for v in value.values()]
        assert mine < sum(all_) / len(all_)
        assert (int(m[2]), int(m[3])) == (sum(v > mine for v in all_), len(deck) - 1)
    assert weak >= len(deck) // 2


def test_cuts_spare_staples_for_a_commander_without_edhrec_data():
    """Review #2: no EDHREC page for the commander -> the corpus staple signal alone
    must still keep Sol Ring off the top of the cut list."""
    from app.suggest import is_commander
    sol = _id("Sol Ring")
    cmd = next(cid for cid, c in store._cards.items()
               if is_commander(c) and not store.edhrec_for(cid)
               and set(c.get("color_identity") or []) == {"W"})
    offplan = [cid for cid, c in store._cards.items()
               if set(c.get("color_identity") or []) == {"W"}
               and "Creature" in (c.get("type_line") or "") and cid != cmd
               and category_of(c) == "synergy"][:8]
    cut_ids = [c["card_id"] for c in suggest_cuts(store, cmd, offplan + [sol], limit=5)]
    assert sol not in cut_ids


# Mana dorks / rocks whose oracle text says "Add one mana of any color" (or similar) were
# missed by the offline `ramp` regex (scoring/simmander_scoring/mechanics.py matches only
# "add {X}"), so Birds of Paradise landed in "synergy" (bug 2026-11-24).
@pytest.mark.parametrize("name", [
    "Birds of Paradise",      # {T}: Add one mana of any color.
    "Llanowar Elves",         # {T}: Add {G}.
    "Noble Hierarch",         # {T}: Add {G}, {W}, or {U}.
    "Bloom Tender",           # ... add one mana of that color.
    "Paradise Druid",         # {T}: Add one mana of any color.
    "Arcane Signet",          # {T}: Add one mana of any color in your commander's ...
    "Twitching Doll",         # {T}: Add one mana of any color. Put a nest counter ...
])
def test_category_of_mana_producers_are_ramp(name):
    assert category_of(store.get(_id(name))) == "ramp"


@pytest.mark.parametrize("name,expected", [
    ("Grizzly Bears", "synergy"),
    ("Smothering Tithe", "tokens"),   # Treasure reminder text is not a mana ability
    ("Forest", "land"),
])
def test_category_of_non_mana_producers_unchanged(name, expected):
    assert category_of(store.get(_id(name))) == expected


def test_category_of_tagless_card_reads_oracle_text():
    """A card missing from scores.sqlite (no mechanic_tags) is still classified as ramp
    from its oracle text, and a double-faced card's front-face text is used."""
    plain = {"type_line": "Creature — Elf", "mechanic_tags": [],
             "oracle_text": "{T}: Add one mana of any color."}
    dfc = {"type_line": "Creature — Elf // Creature — Elf", "mechanic_tags": [],
           "oracle_text": "", "card_faces": [
               {"oracle_text": "{T}: Add two mana in any combination of colors."},
               {"oracle_text": "Flying"}]}
    assert category_of(plain) == "ramp"
    assert category_of(dfc) == "ramp"
