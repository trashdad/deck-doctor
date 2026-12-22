"""suggest.recommend: when a Commander Spellbook combo earns its bonus (plan F1).

A stand-in store with hand-set EDHREC numbers, so every score is known exactly:
with an EDHREC page, score = 0.7 * 0.45 * synergy + 0.3 * inclusion + 0.1 * bonus.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app import brackets, suggest  # noqa: E402
from app.suggest import (INCLUSION_WEIGHT, SPELLBOOK_BONUS, WEIGHTS, _rank_with_cap,  # noqa: E402
                         recommend)

CMD = "Cmd"
FAST_MANA = "Chrome Mox"          # on the rules file's Permanent Fast Mana list


def combo(cid, members, templates=(), commander_only=()):
    return {"combo_id": cid, "members": list(members), "templates": list(templates),
            "commander_only": list(commander_only), "extra_copies": 0,
            "produces": ["Infinite mana"], "popularity": 1}


class FakeStore:
    """What recommend() and app/brackets.py read from a Store."""

    def __init__(self, edh, combos=(), engines=(), cooc=None, extra=()):
        names = {CMD, FAST_MANA} | set(edh) | {m for c in combos for m in c["members"]}
        names |= set(extra)
        names |= {m for e in engines for m in e["members"]}
        names |= {other for pairs in (cooc or {}).values() for other, _lift, _jac in pairs}
        self._cards = {n: {"id": n, "name": n, "type_line": "Artifact",
                           "color_identity": []} for n in names}
        self._cards[CMD]["type_line"] = "Legendary Creature"
        self._name_to_id = {n.lower(): n for n in names}
        self._spellbook = [dict(c) for c in combos]
        self._engines = list(engines)
        self.spellbook_templates_known = True
        self._edh = dict(edh)
        self._cooc = cooc or {}

    def get(self, cid):
        return self._cards.get(cid)

    def edhrec_for(self, _cmd):
        return self._edh

    def cooccurrence_neighbors(self, d, _k):
        return self._cooc.get(d, [])

    def cooccurrence_totals(self, ids, _lift_k, _cap):
        """Store.cooccurrence_totals over the hand-set pairs: every pair, lift > 1."""
        out: dict[str, tuple[float, int]] = {}
        for d in dict.fromkeys(ids):
            for other, lift, _jac in self._cooc.get(d, []):
                if lift > 1.0:
                    total, hits = out.get(other, (0.0, 0))
                    out[other] = (total + suggest.lift_to_norm(lift), hits + 1)
        return out

    def synergy_neighbors(self, _d, _k):
        return []

    def engines_with(self, d):
        return [e for e in self._engines if d in e["members"]]

    def spellbook_with(self, d):
        return [c for c in self._spellbook if d in c["members"]]

    def staples_for_colors(self, _ci, limit=50, exclude=(), keep=None):
        return []


def run(store, deck, limit=10, commander=CMD, partners=None):
    res = recommend(store, commander, deck, limit=limit, explain=True, partner_ids=partners)
    return {s["card"]["id"]: s for s in res["suggestions"]}


def asserted(eid, members):
    """An `engines` row with asserted_combo = 1: a combo someone named (kind "combo")."""
    return {"engine_id": eid, "members": list(members), "asserted": True, "kind": "combo",
            "candidate": False, "score": 1.0}


def mined(eid, members, kind="cycle"):
    """An `engines` row mined from card text (asserted_combo = 0)."""
    return {"engine_id": eid, "members": list(members), "asserted": False, "kind": kind,
            "candidate": True, "score": 0.5}


def combo_reason(entry):
    """The reason line of a combo bonus, from Spellbook or from an asserted engines row."""
    return next((r for r in entry["reasons"]
                 if r["signal"] == "engine" and r["detail"].startswith("completes combo")), None)


FILL = {f"Fill {i}": (0.5, 0.0) for i in range(4)}


# ---- which combos earn the bonus ---------------------------------------------------
def test_two_card_completion_gets_no_bonus_below_bracket_4():
    store = FakeStore({**FILL, "Piece": (0.1, 0.0)}, combos=[combo("pair", ["Have", "Piece"])])
    got = run(store, ["Have"], limit=20)
    assert "Piece" in got and combo_reason(got["Piece"]) is None
    assert got["Piece"]["score"] == pytest.approx((1 - INCLUSION_WEIGHT) * WEIGHTS["edh"] * 0.1)


def test_two_card_completion_gets_the_bonus_in_a_bracket_4_deck():
    store = FakeStore({**FILL, "Piece": (0.1, 0.0)}, combos=[combo("pair", ["Have", "Piece"])])
    got = run(store, ["Have", FAST_MANA], limit=20)       # fast mana: floor already 4
    assert combo_reason(got["Piece"])["value"] == SPELLBOOK_BONUS


def test_three_card_completion_gets_the_bonus_below_bracket_4():
    store = FakeStore({**FILL, "Piece": (0.1, 0.0)},
                      combos=[combo("trio", ["Have", "Also", "Piece"])])
    got = run(store, ["Have", "Also"], limit=20)
    assert combo_reason(got["Piece"])["value"] == SPELLBOOK_BONUS


def test_a_card_that_also_closes_a_two_card_combo_gets_no_bonus_below_bracket_4():
    store = FakeStore({**FILL, "Piece": (0.1, 0.0)},
                      combos=[combo("trio", ["Have", "Also", "Piece"]),
                              combo("pair", ["Also", "Piece"])])
    got = run(store, ["Have", "Also"], limit=20)
    assert combo_reason(got["Piece"]) is None


def test_a_template_slot_gets_no_bonus():
    store = FakeStore({**FILL, "Piece": (0.1, 0.0)},
                      combos=[combo("slot", ["Have", "Also", "Piece"],
                                    templates=["Creature with haste"])])
    got = run(store, ["Have", "Also"], limit=20)
    assert combo_reason(got["Piece"]) is None


def test_a_must_be_commander_card_in_the_99_gets_no_bonus():
    store = FakeStore({**FILL, "Piece": (0.1, 0.0)},
                      combos=[combo("cmd", ["Other Cmd", "Also", "Piece"],
                                    commander_only=["Other Cmd"])])
    got = run(store, ["Other Cmd", "Also"], limit=20)
    assert combo_reason(got["Piece"]) is None
    with_cmd = FakeStore({**FILL, "Piece": (0.1, 0.0)},
                         combos=[combo("cmd", [CMD, "Also", "Piece"], commander_only=[CMD])])
    assert combo_reason(run(with_cmd, ["Also"], limit=20)["Piece"])["value"] == SPELLBOOK_BONUS


def test_mined_engines_keep_their_bonus():
    # Rows mined from card text (asserted_combo = 0) are not combos: their bonus has no
    # bracket rule, so a two-card one keeps it in a Bracket 1 deck.
    store = FakeStore({**FILL, "Piece": (0.1, 0.0)}, engines=[mined("e1", ["Have", "Piece"])])
    reasons = run(store, ["Have"], limit=20)["Piece"]["reasons"]
    assert {"signal": "engine", "value": suggest.ENGINE_BONUS_CANDIDATE,
            "detail": "completes cycle engine: Have + Piece"} in reasons


def test_an_empty_deck_is_fine():
    store = FakeStore({**FILL, "Piece": (0.1, 0.0)}, combos=[combo("pair", ["Have", "Piece"])])
    assert set(run(store, [], limit=20)) == set(FILL) | {"Piece"}


def test_deck_facts_is_computed_once_per_request(monkeypatch):
    calls = []
    real = brackets.deck_facts
    monkeypatch.setattr(brackets, "deck_facts", lambda *a, **k: calls.append(1) or real(*a, **k))
    pieces = {f"Piece {i}": (0.1, 0.0) for i in range(5)}
    store = FakeStore({**FILL, **pieces},
                      combos=[combo(f"t{i}", ["Have", "Also", p]) for i, p in enumerate(pieces)])
    run(store, ["Have", "Also"], limit=20)
    assert len(calls) == 1


# ---- asserted engines rows are combos ----------------------------------------------
# Rows below mirror data/scores.sqlite `engines` rows with asserted_combo = 1 and the
# Commander Spellbook records of the same id (templates as the importer stores them).
HULL_SLOT = "Permanent that can be cast using {C}"


def test_asserted_two_card_row_gets_no_bonus_below_bracket_4():
    # Review input 1: Exquisite Blood in a Bracket 1 deck, then Sanguine Bond. Spellbook
    # 690-3966 and the hand-made row with the same two cards both name the pair.
    pair = ["Exquisite Blood", "Sanguine Bond"]
    store = FakeStore({**FILL, "Sanguine Bond": (0.1, 0.0)},
                      combos=[combo("690-3966", pair)],
                      engines=[asserted("690-3966", pair),
                               asserted("2cba9d69+48a3356c", pair)],
                      extra=["Kenrith, the Returned King"])
    got = run(store, ["Exquisite Blood"], limit=20, commander="Kenrith, the Returned King")
    assert combo_reason(got["Sanguine Bond"]) is None
    assert got["Sanguine Bond"]["score"] == pytest.approx(
        (1 - INCLUSION_WEIGHT) * WEIGHTS["edh"] * 0.1)


def test_asserted_row_with_the_commander_gets_no_bonus_below_bracket_4():
    # Review input 2: Niv-Mizzet, Parun leads; the deck has Sol Ring; Curiosity would
    # make the two-card combo 1089-2353.
    pair = ["Niv-Mizzet, Parun", "Curiosity"]
    store = FakeStore({**FILL, "Curiosity": (0.1, 0.0)}, combos=[combo("1089-2353", pair)],
                      engines=[asserted("1089-2353", pair)], extra=["Sol Ring"])
    got = run(store, ["Sol Ring"], limit=20, commander="Niv-Mizzet, Parun")
    assert combo_reason(got["Curiosity"]) is None


def test_asserted_row_whose_spellbook_record_has_a_template_slot_adds_nothing():
    # Review input 3: Sol Ring, then Hullbreaker Horror. Spellbook 513-5034--46 still
    # needs a permanent that can be cast using {C}: no bonus even at Bracket 4.
    pair = ["Hullbreaker Horror", "Sol Ring"]
    for deck in (["Sol Ring"], ["Sol Ring", FAST_MANA]):
        store = FakeStore({**FILL, "Hullbreaker Horror": (0.1, 0.0)},
                          combos=[combo("513-5034--46", pair, templates=[HULL_SLOT])],
                          engines=[asserted("513-5034--46", pair),
                                   asserted("hand-made", pair)],   # same cards, other id
                          extra=["Atogatog"])
        got = run(store, deck, limit=20, commander="Atogatog")
        assert combo_reason(got["Hullbreaker Horror"]) is None, deck


def test_when_spellbook_has_the_combo_its_record_decides():
    trio = ["Have", "Also", "Piece"]
    store = FakeStore({**FILL, "Piece": (0.1, 0.0)}, combos=[combo("trio", trio)],
                      engines=[asserted("trio", trio)])
    assert combo_reason(run(store, ["Have", "Also"], limit=20)["Piece"])["value"] \
        == SPELLBOOK_BONUS


def test_asserted_row_spellbook_lacks_follows_the_same_rules():
    pair = asserted("pair", ["Have", "Piece"])
    store = FakeStore({**FILL, "Piece": (0.1, 0.0)}, engines=[pair])
    assert combo_reason(run(store, ["Have"], limit=20)["Piece"]) is None
    at_4 = run(store, ["Have", FAST_MANA], limit=20)
    assert combo_reason(at_4["Piece"])["value"] == suggest.ENGINE_BONUS_ASSERTED
    trio = FakeStore({**FILL, "Piece": (0.1, 0.0)},
                     engines=[asserted("trio", ["Have", "Also", "Piece"])])
    reason = combo_reason(run(trio, ["Have", "Also"], limit=20)["Piece"])
    assert reason == {"signal": "engine", "value": suggest.ENGINE_BONUS_ASSERTED,
                      "detail": "completes combo: Have + Also + Piece"}


def test_a_card_that_also_closes_an_asserted_pair_gets_no_bonus_below_bracket_4():
    store = FakeStore({**FILL, "Piece": (0.1, 0.0)},
                      combos=[combo("trio", ["Have", "Also", "Piece"])],
                      engines=[asserted("pair", ["Also", "Piece"])])
    assert combo_reason(run(store, ["Have", "Also"], limit=20)["Piece"]) is None


def test_an_asserted_bonus_counts_toward_the_cap():
    fill = {f"Fill {i}": (0.3 - 0.01 * i, 0.0) for i in range(6)}
    pieces = {f"Piece {i}": (0.10 - 0.01 * i, 0.0) for i in range(5)}
    store = FakeStore({**fill, **pieces},
                      engines=[asserted(f"t{i}", ["Have", "Also", p])
                               for i, p in enumerate(pieces)])
    got = run(store, ["Have", "Also"], limit=6)
    assert [c for c in got if c.startswith("Piece")] == ["Piece 0", "Piece 1", "Piece 2"]


def test_a_partners_must_be_commander_combo_is_live():
    store = FakeStore({**FILL, "Piece": (0.1, 0.0)},
                      combos=[combo("cmd", ["Partner", "Also", "Piece"],
                                    commander_only=["Partner"])])
    got = run(store, ["Also"], limit=20, partners=["Partner"])
    assert combo_reason(got["Piece"])["value"] == SPELLBOOK_BONUS


# ---- the cap on bonus-only entries -------------------------------------------------
def test_at_most_three_cards_make_the_list_on_the_bonus_alone():
    # Five three-card completions score 0.139 to 0.152 with the bonus and 0.019 to 0.032
    # without it; the fillers score 0.079 to 0.095. Without the cap all five would make
    # the list of six; none would without the bonus.
    fill = {f"Fill {i}": (0.3 - 0.01 * i, 0.0) for i in range(6)}
    pieces = {f"Piece {i}": (0.10 - 0.01 * i, 0.0) for i in range(5)}
    store = FakeStore({**fill, **pieces},
                      combos=[combo(f"t{i}", ["Have", "Also", p]) for i, p in enumerate(pieces)])
    got = run(store, ["Have", "Also"], limit=6)
    assert [c for c in got if c.startswith("Piece")] == ["Piece 0", "Piece 1", "Piece 2"]
    # the other two compete on their no-bonus score and lose; the list stays full
    assert [c for c in got if c.startswith("Fill")] == ["Fill 0", "Fill 1", "Fill 2"]


def test_a_card_that_makes_the_list_anyway_does_not_count_against_the_cap():
    fill = {f"Fill {i}": (0.3 - 0.01 * i, 0.0) for i in range(6)}
    pieces = {f"Piece {i}": (0.10 - 0.01 * i, 0.0) for i in range(4)}
    strong = {"Strong": (0.9, 0.0)}                     # top of the list without its bonus
    trio = [combo(f"t{i}", ["Have", "Also", p]) for i, p in enumerate(pieces)]
    store = FakeStore({**fill, **pieces, **strong},
                      combos=trio + [combo("ts", ["Have", "Also", "Strong"])])
    got = run(store, ["Have", "Also"], limit=6)
    assert combo_reason(got["Strong"])
    assert [c for c in got if c.startswith("Piece")] == ["Piece 0", "Piece 1", "Piece 2"]


def test_the_no_bonus_rank_keeps_the_mined_engine_bonus():
    # Piece 4 also completes a mined engine (0.3 of the 0.10 weight): its no-bonus score
    # is 0.126 + 0.030 = 0.156, above Piece 0's 0.152 with the Spellbook bonus, so it wins
    # the first position without the bonus and is not a promotion. (Without the mined
    # bonus in its no-bonus score it would be one, and Piece 2 would miss the list.)
    fill = {f"Fill {i}": (0.3 - 0.01 * i, 0.0) for i in range(6)}
    pieces = {f"Piece {i}": (0.10 - 0.01 * i, 0.0) for i in range(4)} | {"Piece 4": (0.4, 0.0)}
    store = FakeStore({**fill, **pieces},
                      combos=[combo(f"t{i}", ["Have", "Also", p]) for i, p in enumerate(pieces)],
                      engines=[mined("e4", ["Have", "Piece 4"])])
    got = run(store, ["Have", "Also"], limit=6)
    assert list(got) == ["Piece 4", "Piece 0", "Piece 1", "Piece 2", "Fill 0", "Fill 1"]


# ---- the cap does not depend on the requested length --------------------------------
# 25 fillers with no-bonus scores 0.101 down to 0.051, and ten three-card completions
# scoring 0.019 to 0.016 without the Spellbook bonus and 0.139 to 0.136 with it.
LONG_FILL = {f"Fill {i:02d}": (0.32 - 0.0066 * i, 0.0) for i in range(25)}
LONG_PIECES = {f"Piece {i}": (0.06 - 0.001 * i, 0.0) for i in range(10)}


def long_store():
    return FakeStore({**LONG_FILL, **LONG_PIECES},
                     combos=[combo(f"t{i}", ["Have", "Also", p])
                             for i, p in enumerate(LONG_PIECES)])


def ranked(store, limit):
    res = recommend(store, CMD, ["Have", "Also"], limit=limit, explain=True)
    return [(s["card"]["id"], s["score"], combo_reason(s) is not None)
            for s in res["suggestions"]]


def test_a_longer_list_starts_with_the_shorter_one():
    store = long_store()
    deep = ranked(store, 200)
    assert len(deep) == 35                                 # every candidate, once
    for limit in (1, 3, 4, 12, 25, 34, 35):
        assert ranked(store, limit) == deep[:limit], limit


def test_never_more_than_three_promotions_at_any_depth():
    deep = ranked(long_store(), 200)
    with_bonus = [cid for cid, _, bonus in deep if bonus]
    assert with_bonus == ["Piece 0", "Piece 1", "Piece 2"]
    assert [cid for cid, _, _ in deep[:3]] == with_bonus
    # the other seven compete on their no-bonus score: below every filler, no bonus shown
    assert [cid for cid, _, _ in deep[3:28]] == list(LONG_FILL)
    assert [cid for cid, _, _ in deep[28:]] == [f"Piece {i}" for i in range(3, 10)]
    scores = [score for _, score, _ in deep]
    assert scores == sorted(scores, reverse=True)


def test_a_bonus_card_that_wins_its_place_anyway_is_not_a_promotion():
    store = FakeStore({**LONG_FILL, **LONG_PIECES, "Strong": (0.9, 0.0)},
                      combos=[combo(f"t{i}", ["Have", "Also", p])
                              for i, p in enumerate([*LONG_PIECES, "Strong"])])
    deep = ranked(store, 200)
    assert [cid for cid, _, bonus in deep if bonus] == ["Strong", "Piece 0", "Piece 1",
                                                        "Piece 2"]
    assert [cid for cid, _, _ in deep[:4]] == ["Strong", "Piece 0", "Piece 1", "Piece 2"]


def test_limit_zero_and_a_limit_past_the_candidates():
    store = long_store()
    assert ranked(store, 0) == []
    assert ranked(store, 500) == ranked(store, 35)


# ---- commanders without an EDHREC page ---------------------------------------------
def test_without_an_edhrec_page_the_blend_takes_full_weight():
    cooc = {"Have": [("Plain", 5.0, 0.1), ("Piece", 5.0, 0.1)]}
    store = FakeStore({}, combos=[combo("trio", ["Have", "Also", "Piece"])], cooc=cooc)
    got = run(store, ["Have", "Also"], limit=20)
    weights = dict(WEIGHTS, edh=0.0)
    total = sum(weights.values())
    blend = weights["cooc"] * suggest.lift_to_norm(5.0) / 3 / total     # 3 members
    bonus = weights["engine"] * SPELLBOOK_BONUS / total
    assert got["Plain"]["score"] == pytest.approx(blend, abs=1e-6)
    assert got["Piece"]["score"] == pytest.approx(blend + bonus, abs=1e-6)


def test_with_an_edhrec_page_inclusion_still_takes_its_share():
    store = FakeStore({"Plain": (0.4, 0.5)})
    got = run(store, [], limit=5)
    expected = (1 - INCLUSION_WEIGHT) * WEIGHTS["edh"] * 0.4 + INCLUSION_WEIGHT * 0.5
    assert got["Plain"]["score"] == pytest.approx(expected, abs=1e-6)


def test_a_bonus_card_that_beats_every_plain_card_on_base_is_not_a_promotion():
    """Review of A2: X beats every card without a bonus on its no-bonus score alone, but
    a second bonus card's boosted score is above X's base. That used to count X as a
    promotion and leave one fewer for cards that need one. Only the plain rivals decide."""
    def card(cid, score, base):
        return (score, cid, {"combo": 1.0 if score > base else 0.0, "combo_with": "w"}, base)
    scored = [card("X", 0.55, 0.43), card("Y", 0.51, 0.39), card("P", 0.42, 0.42),
              card("Z1", 0.50, 0.01), card("Z2", 0.49, 0.01), card("Z3", 0.48, 0.01),
              card("F1", 0.30, 0.30), card("F2", 0.29, 0.29), card("F3", 0.28, 0.28)]
    out = _rank_with_cap(scored, 20)
    assert [cid for _s, cid, _a in out] == ["X", "Y", "Z1", "Z2", "P", "F1", "F2", "F3", "Z3"]
    shown = {cid: s for s, cid, _a in out}
    assert shown["X"] == 0.55 and shown["Z2"] == 0.49 and shown["Z3"] == 0.01
    for k in range(len(out) + 1):
        assert _rank_with_cap(scored, k) == out[:k]
