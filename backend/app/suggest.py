"""SP5 — commander-based suggestion engine.

Online, read-time blend over the prebuilt tables (no offline build of its own):

    score(c) = w_edh    * edhrec_synergy(cmd, c)
             + w_cooc   * mean liftnorm(c, d) over deck members d
             + w_struct * mean synergy(c, d) over deck members d
             + w_engine * engine_completion(c, deck)

The means are computed by ACCUMULATION: one pass over each deck member's indexed
neighbor list adds that member's contribution to the candidate's running sum, and
the sum is divided by |deck| at the end. Missing pairs contribute 0 — identical
math to the spec's mean(), but O(|deck| * K) instead of O(|deck|^2 * K) queries.

Cold-start tiers when the commander has no EDHREC rows:
  1. "edhrec"        — full blend.
  2. "cooccurrence"  — w_edh dropped; candidates seeded from the commander's own
                       neighbors plus deck-card neighbors.
  3. "color_staple"  — too few candidates: fill from color-identity-filtered top
                       deck-frequency cards, clearly labeled as a generic fallback.
"""

from __future__ import annotations

import math
from collections import defaultdict

from . import brackets
from .commanders import is_commander  # noqa: F401  (re-exported: one rule everywhere)
from .store import Store

# Blend weights (hand-tuned vs. the golden tests; learned weights are a non-goal).
WEIGHTS = {"edh": 0.45, "cooc": 0.30, "struct": 0.15, "engine": 0.10}
# Final score = (1 - w) * blend + w * EDHREC inclusion (share of the commander's EDHREC
# decks that play the card). Measured on 88,626 decks (simmander-hub
# docs/research/2026-10-07-deckdoctor-blend-experiment): Recall@25 +0.033 on a random
# split, +0.029 on unseen commanders; w=0.3 chosen on the unseen-commander validation set.
# A commander without EDHREC rows has inclusion 0 for every card, so there the blend
# takes full weight (w = 0): scaling it by 1 - w made the bonus below 1.43 times too strong.
# The engine/combo-completion bonus is added outside the mix, so a missing combo piece is
# not pushed out by popular staples (same Recall@25 as mixing it, measured 2026-10-07).
INCLUSION_WEIGHT = 0.3
NEIGHBOR_K = 30          # neighbors pulled per deck member per signal
ENGINE_BONUS_ASSERTED = 1.0
ENGINE_BONUS_CANDIDATE = 0.3
SPELLBOOK_BONUS = 1.2    # curated Commander Spellbook combos outrank mined engines
# At most this many cards per list may be there on the Spellbook bonus alone (their rank
# without it is outside the requested limit); the rest compete on their no-bonus score.
SPELLBOOK_BONUS_ONLY_CAP = 3
STAPLE_SCORE = 0.05      # below any signal-driven score; staples are a last resort
# Interaction-record signal (app/interactions.py). OFF by default: weight 0 and no
# records unless INTERACTIONS_JSONL is set, so existing scores are unchanged.
INTERACTION_WEIGHT = 0.0

def _unit(x) -> float:
    """Clamp to [0, 1]; None, NaN and infinities count as 0 (min(1.0, nan) would be 1.0)."""
    if x is None or not math.isfinite(x):
        return 0.0
    return max(0.0, min(1.0, x))


# Mirror of scoring/cooccurrence/fuse.py::lift_to_norm (backend must not import scoring/).
LIFT_K = 0.25

# Commander banlist (cards.json carries no legalities). Extensible static set.
BANLIST = frozenset({
    "Ancestral Recall", "Balance", "Biorhythm", "Black Lotus", "Channel",
    "Chaos Orb", "Dockside Extortionist", "Emrakul, the Aeons Torn",
    "Erayo, Soratami Ascendant", "Falling Star", "Fastbond", "Flash",
    "Golos, Tireless Pilgrim", "Griselbrand", "Hullbreacher",
    "Iona, Shield of Emeria", "Jeweled Lotus", "Karakas", "Leovold, Emissary of Trest",
    "Library of Alexandria", "Limited Resources", "Lutri, the Spellchaser",
    "Mana Crypt", "Mox Emerald", "Mox Jet", "Mox Pearl", "Mox Ruby", "Mox Sapphire",
    "Nadu, Winged Wisdom", "Paradox Engine", "Primeval Titan", "Prophet of Kruphix",
    "Recurring Nightmare", "Rofellos, Llanowar Emissary", "Shahrazad",
    "Sundering Titan", "Sway of the Stars", "Sylvan Primordial", "Time Vault",
    "Time Walk", "Tinker", "Tolarian Academy", "Trade Secrets", "Upheaval",
    "Yawgmoth's Bargain",
})


def lift_to_norm(lift: float) -> float:
    """Map raw lift in [0, inf) to [0, 1): 0 when lift <= 1 (no positive association)."""
    if lift <= 1.0:
        return 0.0
    return min(1.0 - math.exp(-LIFT_K * (lift - 1.0)), 0.999999)


def command_zone(store: Store, commander_id: str,
                 partner_ids: list[str] | None = None) -> list[str]:
    """[commander_id, *partners]: the partner ids the Store knows, once each."""
    zone = [commander_id]
    for pid in partner_ids or []:
        if pid and pid not in zone and store.get(pid) is not None:
            zone.append(pid)
    return zone


def zone_identity(store: Store, command: list[str]) -> set[str]:
    """Union of the command zone's color identities (702.124c)."""
    ci: set[str] = set()
    for cid in command:
        ci |= set((store.get(cid) or {}).get("color_identity") or [])
    return ci


def edhrec_for_zone(store: Store, command_ids) -> dict[str, tuple[float, float]]:
    """{card_id: (synergy, inclusion)} for the command zone. One commander: its page.
    Two: the pair's own page when the Store has one (Store.edhrec_pair), else per card
    the larger synergy and the larger inclusion of the two pages."""
    ids = [cid for cid in dict.fromkeys(command_ids) if cid]
    if not ids:
        return {}
    if len(ids) == 1:
        return store.edhrec_for(ids[0])
    pair = getattr(store, "edhrec_pair", None)
    if pair is not None and len(ids) == 2:
        rows = pair(ids[0], ids[1])
        if rows:
            return rows
    merged: dict[str, tuple[float, float]] = {}
    for cid in ids:
        for card, (syn, inc) in store.edhrec_for(cid).items():
            if card in merged:
                s0, i0 = merged[card]
                merged[card] = (max(s0, syn), max(i0, inc))
            else:
                merged[card] = (syn, inc)
    return merged


def _zone_label(store: Store, command: list[str]) -> str:
    names = [(store.get(c) or {}).get("name", c) for c in command]
    if len(names) == 1:
        return names[0]
    pair = getattr(store, "edhrec_pair", None)
    joined = " + " if pair is not None and len(command) == 2 and pair(*command) else " or "
    return joined.join(names)


def _suggestable(card: dict, ci: set[str]) -> bool:
    if card["name"] in BANLIST:
        return False
    if "Basic" in (card.get("type_line") or ""):
        return False
    return set(card.get("color_identity") or []) <= ci


def recommend(store: Store, commander_id: str, deck_ids: list[str],
              limit: int = 12, explain: bool = False,
              interactions: list | None = None,
              interaction_weight: float = INTERACTION_WEIGHT,
              partner_ids: list[str] | None = None) -> dict:
    """Rank the best next cards for the commander + partial deck. See module docstring.

    `partner_ids`: the other command-zone card (partner or Background). The zone's
    colors are the union, its EDHREC rows come from edhrec_for_zone, and it is part of
    the deck: never suggested."""
    from .interactions import lookup as _ix_lookup
    command = command_zone(store, commander_id, partner_ids)
    ci = zone_identity(store, command)
    cmd_name = _zone_label(store, command)
    deck_set = set(deck_ids) | set(command)
    members = sorted(deck_set)            # commander counts as a deck member
    n = len(members)

    acc: dict[str, dict] = defaultdict(lambda: {
        "edh": 0.0, "inc": 0.0, "cooc": 0.0, "struct": 0.0, "engine": 0.0,
        "cooc_hits": 0, "struct_hits": 0, "engine_with": None,
        "spellbook": 0.0, "spellbook_with": None,
    })
    # Spellbook bonus rules (plan F1), judged once per request by app/brackets.py: only a
    # combo one named card short with no template slot, and a card that would complete
    # a two-card combo only in a deck that already fits Bracket 4 or higher. Tables that
    # predate template slots (store.spellbook_templates_known false) list none, so there
    # a combo is judged on its named cards alone, as app/brackets.py does.
    facts = brackets.deck_facts(store, deck_ids, command)
    pairs_allowed = facts.floor >= 4
    closes_pair: dict[str, bool] = {}
    seen_combos: set[str] = set()

    edh = edhrec_for_zone(store, command)
    tier = "edhrec" if edh else "cooccurrence"
    for cid, (synergy, inclusion) in edh.items():
        acc[cid]["edh"] = _unit(synergy)
        acc[cid]["inc"] = _unit(inclusion)

    for d in members:
        for other, lift, _jac in store.cooccurrence_neighbors(d, NEIGHBOR_K):
            a = acc[other]
            a["cooc"] += lift_to_norm(lift)
            a["cooc_hits"] += 1
        for other, synergy in store.synergy_neighbors(d, NEIGHBOR_K):
            a = acc[other]
            a["struct"] += synergy
            a["struct_hits"] += 1
        # Mined engines keep their bonus unchanged; only the Spellbook bonus has rules.
        for eng in store.engines_with(d):
            missing = [m for m in eng["members"] if m not in deck_set]
            if len(missing) != 1:
                continue
            a = acc[missing[0]]
            bonus = ENGINE_BONUS_ASSERTED if eng["asserted"] else ENGINE_BONUS_CANDIDATE
            if bonus > a["engine"]:
                a["engine"] = bonus
                a["engine_with"] = eng
        for combo in store.spellbook_with(d):
            if combo["combo_id"] in seen_combos:
                continue
            seen_combos.add(combo["combo_id"])
            status = brackets.combo_status(combo, deck_set, (commander_id,))
            if status["state"] != "one_short" or status["templates"]:
                continue
            piece = status["missing"][0]
            if not pairs_allowed:
                if piece not in closes_pair:       # this combo, or another pair it closes
                    closes_pair[piece] = bool(
                        brackets.add_effect(store, facts, piece).completes_two_card)
                if closes_pair[piece]:
                    continue
            a = acc[piece]
            if SPELLBOOK_BONUS > a["spellbook"]:
                a["spellbook"] = SPELLBOOK_BONUS
                a["spellbook_with"] = {"asserted": True, "kind": "spellbook",
                                       "members": combo["members"],
                                       "produces": combo["produces"],
                                       "engine_id": combo["combo_id"]}

    weights = dict(WEIGHTS)
    if not edh:
        weights["edh"] = 0.0
    total_w = sum(weights.values())
    inclusion_w = INCLUSION_WEIGHT if edh else 0.0

    scored: list[tuple[float, str, dict, float]] = []   # (score, id, signals, no-bonus score)
    for cid, a in acc.items():
        if cid in deck_set:
            continue
        card = store.get(cid)
        if card is None or not _suggestable(card, ci):
            continue
        blend = (weights["edh"] * a["edh"]
                 + weights["cooc"] * (a["cooc"] / n)
                 + weights["struct"] * (a["struct"] / n)) / total_w
        mixed = (1.0 - inclusion_w) * blend + inclusion_w * a["inc"]
        base = mixed + weights["engine"] * a["engine"] / total_w
        score = mixed + weights["engine"] * max(a["engine"], a["spellbook"]) / total_w
        if interactions:
            hits = _ix_lookup(interactions, deck_set, cid)
            if hits:
                # plan §3: sum over deck members of max(confidence x kind_weight).
                # The max is over SIGNED weights with no 0.0 floor, so a member whose
                # only records are anti-synergy (kind_weight < 0) lowers the score.
                per_member: dict[str, float] = {}
                for r in hits:
                    w = r.weight()
                    for m in r.cards:
                        if m in deck_set:
                            per_member[m] = max(per_member[m], w) if m in per_member else w
                a["interaction"] = sum(per_member.values())
                a["interaction_with"] = hits
                score += interaction_weight * a["interaction"]
                base += interaction_weight * a["interaction"]
        if score <= 0.0:
            continue
        scored.append((score, cid, a, base))
    scored = _cap_bonus_only(scored, limit)

    # Tier 3: not enough signal-driven candidates — fill with format staples in-colors.
    staple_fill: list[tuple[float, str, dict]] = []
    if len(scored) < limit:
        if not scored:
            tier = "color_staple"
        have = {cid for _, cid, _ in scored}
        top_freq = None
        # Staples are a last resort: keep every one below the weakest signal-driven pick.
        ceiling = min(STAPLE_SCORE, scored[-1][0] / 2) if scored else STAPLE_SCORE
        for cid, freq in store.staples_for_colors(ci, limit=limit * 3, exclude=deck_set | have):
            card = store.get(cid)
            if card is None or card["name"] in BANLIST:
                continue
            top_freq = top_freq or max(freq, 1)
            staple_fill.append((ceiling * freq / top_freq, cid,
                                {"staple_freq": freq}))
            if len(scored) + len(staple_fill) >= limit:
                break

    suggestions = []
    for score, cid, a in scored:
        entry = {"card": store.get(cid), "score": round(score, 6), "reasons": []}
        if explain:
            entry["reasons"] = _reasons(store, a, n, cmd_name)
        suggestions.append(entry)
    for score, cid, a in staple_fill:
        entry = {"card": store.get(cid), "score": round(score, 6), "reasons": []}
        if explain:
            entry["reasons"] = [{
                "signal": "staple", "value": round(score, 6),
                "detail": "format staple in your colors (generic fallback)",
            }]
        suggestions.append(entry)

    return {"tier": tier, "suggestions": suggestions}


def _cap_bonus_only(scored: list, limit: int) -> list[tuple[float, str, dict]]:
    """The top `limit`, with at most SPELLBOOK_BONUS_ONLY_CAP cards whose rank without
    the Spellbook bonus is outside the top `limit`; the others fall back to that score."""
    limit = max(limit, 0)
    by_base = sorted((t for t in scored if t[3] > 0.0), key=lambda t: (-t[3], t[1]))
    makes_it = {t[1] for t in by_base[:limit]}
    bonus_only = sorted((t for t in scored if t[0] > t[3] and t[1] not in makes_it),
                        key=lambda t: (-t[0], t[1]))
    demoted = {t[1] for t in bonus_only[SPELLBOOK_BONUS_ONLY_CAP:]}
    out: list[tuple[float, str, dict]] = []
    for score, cid, a, base in scored:
        if cid in demoted:
            a["spellbook"], a["spellbook_with"] = 0.0, None
            score = base
            if score <= 0.0:
                continue
        out.append((score, cid, a))
    out.sort(key=lambda t: (-t[0], t[1]))
    return out[:limit]


def _reasons(store: Store, a: dict, n: int, cmd_name: str) -> list[dict]:
    out: list[dict] = []
    if a["edh"] > 0:
        out.append({"signal": "edhrec", "value": round(a["edh"], 4),
                    "detail": f"EDHREC synergy with {cmd_name}"})
    if a["inc"] > 0:
        out.append({"signal": "edhrec_inclusion", "value": round(a["inc"], 4),
                    "detail": f"in {a['inc']:.0%} of {cmd_name} decks on EDHREC"})
    if a["cooc"] > 0:
        out.append({"signal": "cooccurrence", "value": round(a["cooc"] / n, 4),
                    "detail": f"played alongside {a['cooc_hits']} of your cards"})
    if a["struct"] > 0:
        out.append({"signal": "synergy", "value": round(a["struct"] / n, 4),
                    "detail": f"mechanical synergy with {a['struct_hits']} of your cards"})
    value, eng = ((a["spellbook"], a["spellbook_with"]) if a["spellbook"] > a["engine"]
                  else (a["engine"], a["engine_with"]))
    if value > 0 and eng is not None:
        names = [(store.get(m) or {}).get("name", m) for m in eng["members"]]
        if eng.get("kind") == "spellbook":
            produces = eng.get("produces") or []
            head = f" → {', '.join(produces[:2])}" if produces else ""
            detail = f"completes combo{head}: {' + '.join(names)}"
        else:
            kind = "combo" if eng["asserted"] else f"{eng['kind']} engine"
            detail = f"completes {kind}: {' + '.join(names)}"
        out.append({"signal": "engine", "value": round(value, 4),
                    "detail": detail})
    # Interaction receipts: only verified records may state a confident sentence.
    for r in a.get("interaction_with") or []:
        if r.verified and r.receipt:
            out.append({"signal": "interaction", "value": round(r.weight(), 4),
                        "detail": r.receipt})
    return out
