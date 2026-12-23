"""SP8 — Deck Doctor: type-aware deck completion + cut suggestions.

`category_of` is the FINAL server-side mirror of frontend zones.ts::autoZone, shared
by SP6 import zoning and SP9 graph nodes. complete_deck() fills a deck to 100 with a
quota-aware greedy + pip-ratio basics; suggest_cuts() ranks the weakest cards by their
synergy contribution to the rest of the deck. Both are deterministic (no randomness).
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from . import brackets
from .land_fit import land_fits
from .store import Store
from .suggest import (BANLIST, NEIGHBOR_K, WEIGHTS, command_zone, edhrec_as_printed, edhrec_for_zone,
                      lift_to_norm, recommend, zone_identity)

CATEGORIES = ("commander", "land", "ramp", "card_draw", "removal",
              "board_wipe", "counters", "tokens", "synergy")

TEMPLATE = {
    "land": 37, "ramp": 10, "card_draw": 10, "removal": 9, "board_wipe": 3,
}
NONBASIC_LAND_CAP = 12
RESCORE_EVERY = 10
DECK_SIZE = 100
DEFICIT_BOOST = 1.5

ZONE_FOR_CATEGORY = {
    "land": "Lands", "ramp": "Ramp", "card_draw": "Card Draw", "removal": "Removal",
    "board_wipe": "Board Wipes", "counters": "Counters", "tokens": "Tokens",
    "synergy": "Utility",
}

BASIC_FOR_COLOR = {"W": "Plains", "U": "Island", "B": "Swamp",
                   "R": "Mountain", "G": "Forest"}
_WUBRG = ["W", "U", "B", "R", "G"]
_PIP = re.compile(r"\{([WUBRG])(?:/[WUBRGP])?\}")


# Mana-ability detection. The offline `ramp` tag (scoring/simmander_scoring/mechanics.py)
# only matches "add {X}", so "Add one mana of any color" (Birds of Paradise, Paradise
# Druid, Arcane Signet, Bloom Tender ...) was never ramp, and cards newer than
# scores.sqlite carry no tags at all. Reminder text is stripped so Treasure/Gold token
# makers ("(It's an artifact with ... Add one mana of any color.)") are not ramp.
_REMINDER = re.compile(r"\([^)]*\)")
_MANA_ABILITY = re.compile(
    r"\badds? (?:\{[wubrgcs0-9x]\}"
    r"|(?:one|two|three|four|five|six|seven|x|that much|that many|an amount of"
    r"|an additional|one additional|any amount of)\b[^.\n]*?\bmana\b)",
    re.IGNORECASE)


def produces_mana(card: dict) -> bool:
    """True if the card's own rules text (front face for DFCs) has a mana ability."""
    text = card.get("oracle_text") or ""
    if not text and card.get("card_faces"):
        text = card["card_faces"][0].get("oracle_text") or ""
    return bool(_MANA_ABILITY.search(_REMINDER.sub("", text)))


def category_of(card: dict) -> str:
    """Server-side mirror of frontend zones.ts::autoZone (tag priority order)."""
    tl = card.get("type_line") or ""
    tags = card.get("mechanic_tags") or []
    if "Land" in tl:
        return "land"
    if "board_wipe" in tags:
        return "board_wipe"
    if "removal" in tags:
        return "removal"
    if "ramp" in tags or produces_mana(card):
        return "ramp"
    if "card_draw" in tags:
        return "card_draw"
    if any(t.startswith("counter_") for t in tags):
        return "counters"
    if any(t.startswith("token_") for t in tags):
        return "tokens"
    return "synergy"


def _zone(category: str) -> str:
    return ZONE_FOR_CATEGORY.get(category, "Utility")


def complete_deck(store: Store, commander_id: str, deck_ids: list[str],
                  template: dict = TEMPLATE, partner_ids: list[str] | None = None) -> dict:
    """Deterministically fill the deck toward a 100-card template. See module docstring.

    `partner_ids`: the other command-zone card. It takes one of the 100 slots, widens
    the colors to the union and is never added. `deck_ids` has one id per copy (30
    Mountains are 30 ids), so the land quota and the final size count every copy.

    Never fills past DECK_SIZE. Lands the deck holds beyond the template's come out of the
    other cards, and other cards beyond those that fit beside the template's lands come
    out of the lands; `lands_over` and `nonlands_over` say how many there are."""
    command = command_zone(store, commander_id, partner_ids)
    partners = command[1:]
    ci = zone_identity(store, command)
    deck_ids = [c for c in deck_ids if c not in command]
    present: set[str] = set(deck_ids) | set(command)
    counts: Counter[str] = Counter()
    for cid in deck_ids:
        c = store.get(cid)
        counts[category_of(c) if c else "unknown"] += 1    # an unknown id still takes a slot

    def nonland_count() -> int:
        return sum(v for k, v in counts.items() if k != "land")

    added: list[dict] = []
    slots = DECK_SIZE - len(command)                       # 99 with one commander
    land_quota = min(template["land"], slots)              # a person may type any number
    lands_over = max(counts["land"] - land_quota, 0)
    nonlands_over = max(nonland_count() - (slots - land_quota), 0)
    nonland_target = slots - max(land_quota, counts["land"])   # 62 with 37 lands

    def capped(cat: str) -> bool:
        # Quota categories are capped at their template; "synergy" is the uncapped overflow.
        return cat in template and counts[cat] >= template[cat]

    pool: list[tuple[float, dict]] = []

    def refresh_pool() -> None:
        nonlocal pool
        cur = [c for c in present if c not in command]
        recs = recommend(store, commander_id, cur, limit=120, explain=False,
                         partner_ids=partners)["suggestions"]
        pool = [(r["score"], r["card"]) for r in recs
                if r["card"]["id"] not in present and category_of(r["card"]) != "land"]

    if nonland_count() < nonland_target:
        refresh_pool()
    since_refresh = 0
    staple_iter = None

    while nonland_count() < nonland_target:
        pool = [(s, c) for (s, c) in pool
                if c["id"] not in present and not capped(category_of(c))]
        chosen: dict | None = None
        from_staple = False
        if pool:
            def boosted(item: tuple[float, dict]) -> float:
                s, c = item
                cat = category_of(c)
                deficit = max(template.get(cat, 0) - counts[cat], 0)
                return s * (DEFICIT_BOOST if deficit > 0 else 1.0)

            pool.sort(key=lambda it: (-boosted(it), it[1]["id"]))
            chosen = pool[0][1]
        else:
            if staple_iter is None:
                staple_iter = iter(store.staples_for_colors(ci, limit=400, exclude=present))
            while chosen is None:
                nxt = next(staple_iter, None)
                if nxt is None:
                    break
                cid, _freq = nxt
                card = store.get(cid)
                if (card is None or cid in present or category_of(card) == "land"
                        or card["name"] in BANLIST or capped(category_of(card))):
                    continue
                chosen = card
                from_staple = True
            if chosen is None:
                break   # nothing left to add

        cat = category_of(chosen)
        deficit_before = max(template.get(cat, 0) - counts[cat], 0)
        if from_staple:
            reason = "staple fill"
        elif deficit_before > 0:
            reason = f"{cat.replace('_', ' ')} (deficit fill)"
        else:
            reason = "best blend score"
        added.append({"card_id": chosen["id"], "zone": _zone(cat),
                      "quantity": 1, "reason": reason})
        present.add(chosen["id"])
        counts[cat] += 1
        since_refresh += 1
        if since_refresh >= RESCORE_EVERY:
            refresh_pool()
            since_refresh = 0

    land_deficit = min(land_quota, slots - nonland_count()) - counts["land"]
    _add_lands(store, ci, present, added, land_deficit)

    final_size = len(command) + len(deck_ids) + sum(a["quantity"] for a in added)
    return {"added": added, "final_size": final_size,
            "lands_over": lands_over, "nonlands_over": nonlands_over}


def _add_lands(store: Store, ci: set[str], present: set[str], added: list[dict],
               land_deficit: int) -> None:
    if land_deficit <= 0:
        return

    # (a) nonbasic land staples in colour identity.
    nonbasic_added = 0
    for cid, _freq in store.staples_for_colors(ci, limit=600, exclude=present):
        if nonbasic_added >= min(NONBASIC_LAND_CAP, land_deficit):
            break
        card = store.get(cid)
        if card is None or "Land" not in (card.get("type_line") or ""):
            continue
        if card["name"] in BANLIST:
            continue
        if not land_fits(card, ci, store.land_meta.get(cid)):     # as Fill in my lands does
            continue
        added.append({"card_id": cid, "zone": "Lands", "quantity": 1,
                      "reason": "land staple"})
        present.add(cid)
        nonbasic_added += 1

    # (b) basics by coloured-pip ratio of every nonland card now in the deck.
    basic_slots = land_deficit - nonbasic_added
    if basic_slots <= 0:
        return
    pips: Counter[str] = Counter()
    for cid in present:
        card = store.get(cid)
        if card is None or category_of(card) == "land":
            continue
        for sym in _PIP.findall(card.get("mana_cost") or ""):
            if sym in ci or not ci:
                pips[sym] += 1

    colorless = not ci or sum(pips.values()) == 0
    if colorless and not ci:
        _emit_basic(store, added, "Wastes", basic_slots)
        return

    if sum(pips.values()) == 0:
        # colored CI but no colored pips: split evenly across CI colors.
        colors = [c for c in _WUBRG if c in ci]
        for i, c in enumerate(colors):
            n = basic_slots // len(colors) + (1 if i < basic_slots % len(colors) else 0)
            if n:
                _emit_basic(store, added, BASIC_FOR_COLOR[c], n)
        return

    total = sum(pips.values())
    floors: dict[str, int] = {}
    fracs: list[tuple[float, str]] = []
    for c in _WUBRG:
        if pips.get(c, 0) == 0:
            continue
        exact = basic_slots * pips[c] / total
        floors[c] = int(exact)
        fracs.append((exact - int(exact), c))
    remainder = basic_slots - sum(floors.values())
    # distribute remainder by largest fractional part; ties broken by WUBRG order.
    fracs.sort(key=lambda t: (-t[0], _WUBRG.index(t[1])))
    for i in range(remainder):
        floors[fracs[i % len(fracs)][1]] = floors.get(fracs[i % len(fracs)][1], 0) + 1
    for c in _WUBRG:
        n = floors.get(c, 0)
        if n:
            _emit_basic(store, added, BASIC_FOR_COLOR[c], n)


def _emit_basic(store: Store, added: list[dict], name: str, qty: int) -> None:
    cid = store._name_to_id.get(name.lower())
    if cid is None or qty <= 0:
        return
    added.append({"card_id": cid, "zone": "Lands", "quantity": qty,
                  "reason": "basic land (pip ratio)"})


def suggest_cuts(store: Store, commander_id: str, deck_ids: list[str],
                 limit: int = 10, partner_ids: list[str] | None = None) -> list[dict]:
    """Rank the weakest nonland cards by synergy contribution to the rest of the deck.

    `partner_ids`: the other command-zone card. It is part of the deck (its co-play
    counts, a combo that needs it as commander is complete) but never a cut, and its
    EDHREC page is read with the commander's (suggest.edhrec_for_zone).

    Each cut says why it is weak in this deck: `reasons` start with the signal on which
    it falls furthest below the deck's average, and `reason` is that as a sentence
    (_why_weak). A high EDHREC number is a reason to keep a card, so it never leads.
    `deck_ids` has one id per copy: each card is listed once, the average counts copies."""
    command = command_zone(store, commander_id, partner_ids)
    copies = Counter(c for c in deck_ids if c not in command)
    deck = list(copies)
    deckset = set(deck) | set(command)
    members = sorted(deckset)
    n = len(members)
    denom = max(n - 1, 1)

    edh = edhrec_for_zone(store, command)
    printed = edhrec_as_printed(store, command)
    whose, page, lead = "this commander's", "this commander's EDHREC page", "this commander"
    if len(command) == 2:           # without a page of the pair, the better of the two pages
        pair = getattr(store, "edhrec_pair", None)
        whose = ("your two commanders'" if pair is not None and pair(*command)
                 else "one of your commanders'")
        page, lead = "your commanders' EDHREC pages", "your commanders"
    cooc: dict[str, float] = defaultdict(float)
    cooc_hits: dict[str, int] = defaultdict(int)
    struct: dict[str, float] = defaultdict(float)
    struct_hits: dict[str, int] = defaultdict(int)
    for d in members:
        for other, lift, _jac in store.cooccurrence_neighbors(d, NEIGHBOR_K):
            norm = lift_to_norm(lift)
            if other in deckset and other != d and norm > 0.0:   # above chance only
                cooc[d] += norm
                cooc_hits[d] += 1
        for other, synergy in store.synergy_neighbors(d, NEIGHBOR_K):
            if other in deckset and other != d and synergy > 0.0:
                struct[d] += synergy
                struct_hits[d] += 1

    # Protect every member of a complete combo / asserted engine within the deck. A
    # Spellbook combo is complete only when nothing else is needed (no template slot)
    # and a must-be-commander card is the commander (Store.deck_spellbook). An asserted
    # engines row whose combo Spellbook has adds nothing: that record decides.
    protected: set[str] = set()
    sb = store.deck_spellbook(list(deckset), commander_ids=command)
    for combo in sb["complete"]:
        protected.update(combo["members"])
    eng = store.deck_engines(list(deckset))
    for e in eng["combos"]:
        if not brackets.in_spellbook(store, e):
            protected.update(e["members"])

    total_w = sum(WEIGHTS.values())
    cuts: list[dict] = []
    # Every nonland card's three ratings, combo pieces included: what a cut is compared with.
    rated: dict[str, dict[str, float]] = {}
    facts: dict[str, dict[str, str]] = {}
    popularity: dict[str, str] = {}
    for cid in deck:
        card = store.get(cid)
        if card is None or category_of(card) == "land":
            continue
        # "Do players keep this card?" = the strongest of commander *synergy*, EDHREC
        # *inclusion* and corpus-wide *staple* popularity. Synergy alone scores format
        # staples (Sol Ring, Arcane Signet) ~0 because everyone plays them, which made
        # them the "weakest" cards; inclusion fixes that only when the commander HAS
        # EDHREC data listing the card, so the corpus staple score is the floor.
        raw_syn, raw_incl = edh.get(cid, (0.0, 0.0)) if edh else (0.0, 0.0)
        syn = max(0.0, min(1.0, raw_syn))        # clamped copies are for SCORING only;
        incl = max(0.0, min(1.0, raw_incl))      # the explanation shows the page's values
        staple = max(0.0, min(1.0, store.staple_score(cid)))
        edh_v = max(syn, incl, staple)
        contrib = (WEIGHTS["edh"] * edh_v
                   + WEIGHTS["cooc"] * (cooc[cid] / denom)
                   + WEIGHTS["struct"] * (struct[cid] / denom)) / total_w
        rated[cid] = {"edh": round(edh_v, 4), "cooc": round(cooc[cid] / denom, 4),
                      "struct": round(struct[cid] / denom, 4)}
        if cid in protected:
            continue
        # One popularity rating, two sources: each reason shows its own number, and the one
        # that gave the rating stands for it in the order below.
        on_page = cid in edh
        page_syn, page_incl = printed.get(cid, (0.0, 0.0))
        by_staple = not on_page or staple > max(syn, incl)
        popularity[cid] = "staple" if by_staple else "edhrec"
        reasons = []
        if on_page:
            reasons.append({"signal": "edhrec", "value": round(max(syn, incl), 4),
                            "detail": f"EDHREC: in {page_incl:.0%} of {whose} decks"
                                      f" (synergy {page_syn:+.2f})"})
        if by_staple or staple >= 0.05:
            reasons.append({"signal": "staple", "value": round(staple, 4),
                            "detail": "corpus staple (1.0 = the most-played card)"})
        reasons.append({"signal": "cooccurrence", "value": round(cooc[cid] / denom, 4),
                        "detail": f"played with {cooc_hits[cid]} of your other cards"})
        reasons.append({"signal": "synergy", "value": round(struct[cid] / denom, 4),
                        "detail": f"mechanical synergy with {struct_hits[cid]} of your cards"})
        popular = (f"in {page_incl:.0%} of {whose} decks on EDHREC, synergy {page_syn:+.2f}"
                   if on_page else f"not on {page}" if edh
                   else f"no EDHREC data for {lead}")
        if by_staple:
            popular += f", overall popularity {staple:.2f} of 1"
        facts[cid] = {"edh": popular,
                      "cooc": f"real decks run it with {cooc_hits[cid]} of your other cards",
                      "struct": f"it matches {struct_hits[cid]} of your other cards"}
        cuts.append({"card_id": cid, "contribution": round(contrib, 6), "reasons": reasons})

    cuts.sort(key=lambda x: (x["contribution"], x["card_id"]))
    cuts = cuts[:limit]
    for cut in cuts:
        cid = cut["card_id"]
        below = _below_average(cid, rated, copies)
        signals = {"edh": popularity[cid], "cooc": "cooccurrence", "struct": "synergy"}
        rank = {signals[k]: gap for k, gap in below.items()}
        cut["reasons"].sort(key=lambda r: -rank.get(r["signal"], float("-inf")))
        cut["reason"] = _why_weak(cid, rated, copies, below, facts[cid])
    return cuts


_MEASURE = {"edh": "popularity", "cooc": "being played with your cards",
            "struct": "mechanical synergy with your deck"}


def _below_average(cid: str, rated: dict[str, dict[str, float]],
                   copies: Counter[str]) -> dict[str, float]:
    """Per rating: how far the card is below the average of the deck's nonland cards, every
    copy counted, in points of `contribution` (weighted, so the three can be compared).
    Negative: above."""
    total = sum(copies[c] for c in rated)
    return {k: WEIGHTS[k] * (sum(copies[c] * r[k] for c, r in rated.items()) / total
                             - rated[cid][k])
            for k in _MEASURE}


def _why_weak(cid: str, rated: dict, copies: Counter[str], below: dict[str, float],
              facts: dict[str, str]) -> str:
    """One sentence, without its capital and full stop (cut_to_100 puts it after the card's
    name): the rating the card falls furthest below average on, its fact, and how many of
    the deck's other nonland cards rate higher."""
    worst = max(below, key=below.get)
    if below[worst] <= 1e-9:
        return f"no weaker than your deck's average card ({facts['edh']}; {facts['cooc']})"
    higher = sum(copies[c] for c, r in rated.items() if r[worst] > rated[cid][worst])
    return (f"below your deck's average on {_MEASURE[worst]} ({facts[worst]}; {higher} of your "
            f"{sum(copies[c] for c in rated) - 1} other nonland cards rate higher)")
