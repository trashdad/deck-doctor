"""SP5 — commander-based suggestion engine.

Online, read-time blend over the prebuilt tables (no offline build of its own):

    score(c) = w_edh    * edhrec_synergy(cmd, c)
             + w_cooc   * mean liftnorm(c, d) over deck members d
             + w_struct * mean synergy(c, d) over deck members d
             + w_engine * engine_completion(c, deck)

Co-occurrence is read in ONE aggregate query (Store.cooccurrence_totals): for every
card stored as a partner of any deck member with lift > 1, the sum of liftnorm over
those members and how many there are. Every stored partner counts, not a top K per
member: a card played with many of the deck's cards adds up even when it is no single
card's strongest partner. The text-pair mean is still an accumulation over each
member's top NEIGHBOR_K neighbors. Both sums are divided by |deck| at the end; missing
pairs contribute 0.

Two lists, each scored for its own job (plan F7), returned beside `suggestions` (above,
unchanged for old clients):
  core  - what most decks of this commander play that this deck lacks: EDHREC inclusion
          alone. For a commander with no EDHREC page: what the 20 decks most like this
          one play (core_source "similar_decks", app/similar.py), or, while no card but
          lands is chosen, what the commander's own decks play ("commander_decks").
          Without an index of real decks, or such a deck in it: the color staples,
          labelled "color_staple" (a generic fallback), and half as many of them.
  fits  - what goes with THIS deck: co-occurrence with its cards, commander-specific
          EDHREC synergy, the text pairs and the combo bonus (same rules and cap); no
          inclusion term (FITS_WEIGHTS, fitted, not chosen by hand). Nothing core shows.
          With an index of real decks (app/similar.py, optional) that score is 0.4 of the
          total, and what the 10 decks most like this one play is 0.6 (_with_similar);
          the commander's own decks take their place where `core` asks those.
  lands - non-basic lands by the front face, out of the other two, ranked as
          `suggestions` ranks them.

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

from . import brackets, similar
from .commanders import front_face
from .commanders import commander_identity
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
NEIGHBOR_K = 30          # per-member top K: recommend's text pairs, doctor.py's cuts
ENGINE_BONUS_ASSERTED = 1.0    # an asserted engines row: a combo, under the combo rules
ENGINE_BONUS_CANDIDATE = 0.3   # a mined engines row (from card text): not a combo
SPELLBOOK_BONUS = 1.2    # curated Commander Spellbook combos outrank both
# At most this many cards per list win their position on a combo bonus alone (with
# their no-bonus score they would not have won it); after that every card competes on
# its no-bonus score. Does not depend on the requested length (_rank_with_cap).
SPELLBOOK_BONUS_ONLY_CAP = 3
STAPLE_SCORE = 0.05      # below any signal-driven score; staples are a last resort
# The `fits` list (plan F7): the deck-specific terms of WEIGHTS without inclusion, and a
# popularity power on the co-occurrence sum: cooc / (freq / top) ** FITS_POP_POWER, freq
# the card's corpus frequency (Store._deck_freq) and top the most-played card's. The
# combo/engine bonus keeps its 0.10 share of the total, as in WEIGHTS.
# FITTED, not set by hand (2026-12-22, tools/eval/fit_two_lists.py). Grid: the shares
# c, e, s of co-occurrence, EDHREC synergy and text pairs in the other 0.90 (steps of 0.1,
# 66 points) times the power p in {-0.5, -0.25, 0, 0.25, 0.5}: 330 settings scored on
# `suggest_eval.py --fold fit`, picked by `fits` non-staple recall at 25. Winner c 0.5,
# e 0.3, s 0.2, p 0 (the weights below): 0.351 on the fit half and 0.349 on the report
# half (real eval runs e-f7-fit / e-f7-report, code 1cd67cf plus the commit that sets
# these weights; the offline scorer gave 0.3509 / 0.3489), engine 0.318 / 0.313.
# Today's ratio without inclusion (0.45 / 0.30 / 0.15) gives 0.345 / 0.342 offline: the
# fitted ratio is only slightly better (+0.007), the grid is flat near its top, and most
# of the gain over the engine comes from dropping inclusion and lands, not from the ratio.
# Every popularity power lost non-staples (best with p = -0.25: 0.342; p = 0.25: 0.322):
# lift already divides by the candidate's frequency.
FITS_WEIGHTS = {"edh": 0.27, "cooc": 0.45, "struct": 0.18, "engine": 0.10}
FITS_POP_POWER = 0.0
SIMILAR_SIGNAL = "similar_decks"        # the reason of a card the similar decks play
OWN_SIGNAL = "commander_decks"          # and of one the commander's own decks play
# Interaction-record signal (app/interactions.py). OFF by default: weight 0 and no
# records unless INTERACTIONS_JSONL is set, so existing scores are unchanged.
INTERACTION_WEIGHT = 0.0

def _unit(x) -> float:
    """Clamp to [0, 1]; None, NaN and infinities count as 0 (min(1.0, nan) would be 1.0)."""
    if x is None or not math.isfinite(x):
        return 0.0
    return max(0.0, min(1.0, x))


# Mirror of scoring/cooccurrence/fuse.py::lift_to_norm (backend must not import scoring/).
# Stated once: lift_to_norm below and the SQL of Store.cooccurrence_totals use these two.
LIFT_K = 0.25
LIFT_NORM_CAP = 0.999999

# Commander bans now update themselves: scoring/prep_cards.py keeps only cards Scryfall
# marks legal in Commander, and the card_update job (deckdoctor-cardupdate.timer, nightly)
# rebuilds cards.json from Scryfall, so a newly banned card drops out of the pool and an
# unbanned one comes back with no code change. BANLIST is only a manual override: add a
# name here to block a card at once (e.g. a ban announced before the next nightly run),
# and empty it again once Scryfall reflects the ban. Last hand-maintained list retired
# 2026-12-22 after the early-December 2026 change.
BANLIST: frozenset[str] = frozenset()


def lift_to_norm(lift: float) -> float:
    """Map raw lift in [0, inf) to [0, 1): 0 when lift <= 1 (no positive association) and
    when it is not a finite number (NaN, infinity), as in Store.cooccurrence_totals."""
    if not math.isfinite(lift) or lift <= 1.0:
        return 0.0
    return min(1.0 - math.exp(-LIFT_K * (lift - 1.0)), LIFT_NORM_CAP)


def command_zone(store: Store, commander_id: str,
                 partner_ids: list[str] | None = None) -> list[str]:
    """[commander_id, *partners]: the partner ids the Store knows, once each."""
    zone = [commander_id]
    for pid in partner_ids or []:
        if pid and pid not in zone and store.get(pid) is not None:
            zone.append(pid)
    return zone


def zone_identity(store: Store, command: list[str]) -> set[str]:
    """Union of the command zone's color identities (702.124c), each card's as
    commanders.commander_identity gives it (all five for Faceless One)."""
    ci: set[str] = set()
    for cid in command:
        ci |= commander_identity(store.get(cid))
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


def edhrec_as_printed(store: Store, command_ids) -> dict[str, tuple[float, float]]:
    """edhrec_for_zone for a sentence that shows both numbers of a card. Of two commanders
    without a page of the pair, both come from one commander's page: the page that has the
    larger of all four, which is the one that gave the rating."""
    ids = [cid for cid in dict.fromkeys(command_ids) if cid]
    pair = getattr(store, "edhrec_pair", None)
    if len(ids) < 2 or (pair is not None and len(ids) == 2 and pair(ids[0], ids[1])):
        return edhrec_for_zone(store, ids)
    out: dict[str, tuple[float, float]] = {}
    for cid in ids:
        for card, row in store.edhrec_for(cid).items():
            if card not in out or (max(row), row[1]) > (max(out[card]), out[card][1]):
                out[card] = row
    return out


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


def _front_is_land(card: dict) -> bool:
    """A land by its front face: a modal spell with a land on its back stays a spell."""
    if "Land" not in (card.get("type_line") or "") and not card.get("card_faces"):
        return False                      # most candidates: no need to read the face
    return "Land" in front_face(card)["type_line"].partition("—")[0].split()


def _signals(store: Store, commander_id: str, deck_ids: list[str],
             partner_ids: list[str] | None = None) -> dict:
    """Every per-card signal recommend() ranks by, before any weight: {command, ci,
    deck_set, n, edh, acc}, acc[card] = {edh, inc, cooc, cooc_hits, struct, struct_hits,
    engine, engine_with, combo, combo_with}. tools/eval/fit_two_lists.py reads it too."""
    command = command_zone(store, commander_id, partner_ids)
    ci = zone_identity(store, command)
    deck_set = set(deck_ids) | set(command)
    members = sorted(deck_set)            # commander counts as a deck member

    acc: dict[str, dict] = defaultdict(lambda: {
        "edh": 0.0, "inc": 0.0, "cooc": 0.0, "struct": 0.0, "engine": 0.0,
        "cooc_hits": 0, "struct_hits": 0, "engine_with": None,
        "combo": 0.0, "combo_with": None,
    })
    # Combo bonus rules (plan F1), judged once per request by app/brackets.py. A combo is
    # a Commander Spellbook record or an asserted engines row (asserted_combo = 1); when
    # Spellbook has the row's combo (same id or same named cards), its record decides and
    # the row adds nothing (brackets.in_spellbook). A combo earns the bonus only when one
    # named card short with no template slot, and a card that would complete a two-card
    # combo only in a deck that already fits Bracket 4 or higher. Tables that predate
    # template slots (store.spellbook_templates_known false) list none, so there a combo
    # is judged on its named cards alone, as app/brackets.py does.
    facts = brackets.deck_facts(store, deck_ids, command)
    seen_combos: set[tuple[str, str]] = set()
    # missing piece -> [(bonus, completes a two-card combo, kind, combo or engines row)]
    completions: dict[str, list[tuple]] = defaultdict(list)

    def consider(kind: str, combo: dict, bonus: float, source: dict) -> None:
        status = brackets.combo_status(combo, deck_set, command)
        if status["state"] == "one_short" and not status["templates"]:
            completions[status["missing"][0]].append(
                (bonus, brackets.is_two_card(combo), kind, source))

    edh = edhrec_for_zone(store, command)
    for cid, (synergy, inclusion) in edh.items():
        acc[cid]["edh"] = _unit(synergy)
        acc[cid]["inc"] = _unit(inclusion)

    # Every stored partner of every member, summed in the database (plan F6).
    for other, (total, hits) in store.cooccurrence_totals(
            members, LIFT_K, LIFT_NORM_CAP).items():
        a = acc[other]
        a["cooc"] = total
        a["cooc_hits"] = hits
    for d in members:
        for other, synergy in store.synergy_neighbors(d, NEIGHBOR_K):
            a = acc[other]
            a["struct"] += synergy
            a["struct_hits"] += 1
        for eng in store.engines_with(d):
            if eng["asserted"]:
                key = ("engine", eng["engine_id"])
                if key not in seen_combos:
                    seen_combos.add(key)
                    if not brackets.in_spellbook(store, eng):
                        consider("engine", brackets.engine_combo(eng),
                                 ENGINE_BONUS_ASSERTED, eng)
                continue
            # Mined engines (asserted_combo = 0) are not combos: their bonus is unchanged.
            missing = [m for m in eng["members"] if m not in deck_set]
            if len(missing) != 1:
                continue
            a = acc[missing[0]]
            if ENGINE_BONUS_CANDIDATE > a["engine"]:
                a["engine"] = ENGINE_BONUS_CANDIDATE
                a["engine_with"] = eng
        for combo in store.spellbook_with(d):
            key = ("spellbook", combo["combo_id"])
            if key not in seen_combos:
                seen_combos.add(key)
                consider("spellbook", combo, SPELLBOOK_BONUS, combo)

    # Below Bracket 4, no bonus for a card that would make a two-card combo: the one it
    # completes here, or any other pair it would close (Spellbook's, by add_effect).
    pairs_allowed = facts.floor >= 4
    for piece, found in completions.items():
        if not pairs_allowed and (any(two for _, two, _, _ in found)
                                  or brackets.add_effect(store, facts, piece).completes_two_card):
            continue
        bonus, _two, kind, source = max(found, key=lambda t: t[0])   # Spellbook outranks
        a = acc[piece]
        a["combo"] = bonus
        a["combo_with"] = source if kind == "engine" else {
            "asserted": True, "kind": "spellbook", "members": source["members"],
            "produces": source["produces"], "engine_id": source["combo_id"]}
    return {"command": command, "ci": ci, "deck_set": deck_set, "n": len(members),
            "edh": edh, "acc": acc, "facts": facts}


def core_length(limit: int, generic: bool) -> int:
    """How many of a list of `limit` cards `core` shows by default: half (12 of the 24 the
    page asks for), or a quarter when all it has is `generic` staples. Measured on 217 decks
    of commanders without an EDHREC page: of staples 6 beat 12, and 12 cards that similar
    decks play beat both (owner's decisions, 2026-12-23)."""
    return limit // 4 if generic else limit // 2


def pop_discount(freq: int | float, top: int | float, power: float = FITS_POP_POWER) -> float:
    """Factor on a card's co-occurrence sum in `fits`: 1 / (freq / top) ** power. 1 when
    the power is 0 or the Store has no corpus frequency (top 0); a card with no stored
    frequency counts as frequency 1."""
    if not power or not top:
        return 1.0
    return (max(freq, 1) / top) ** -power


def fits_terms(a: dict, n: int, weights: dict, discount: float = 1.0) -> dict[str, float]:
    """The deck-specific terms of a card's `fits` score, by reason signal, before the
    division by the weights' total; its combo/engine term is weights["engine"] times
    max(engine, combo), or times engine alone for the no-bonus score."""
    return {"edhrec": weights["edh"] * a["edh"],
            "cooccurrence": weights["cooc"] * a["cooc"] / n * discount,
            "synergy": weights["struct"] * a["struct"] / n}


def _own_decks(index, command: list[str], deck_set: set[str], record) -> list:
    """The commander's own decks (SimilarDecks.own_decks) for a deck in which nothing is
    chosen yet: no card but lands, which the index leaves out and which so say nothing about
    likeness. [] from the first other card on: then similar decks decide."""
    if index is None:
        return []
    cards = map(record, deck_set.difference(command))
    if any(card is None or not _front_is_land(card) for card in cards):
        return []
    return index.own_decks(command)


def _similar_picks(index, command: list[str], ci: set[str], deck_set: set[str], record,
                   own: list, core: bool = False
                   ) -> tuple[dict[str, tuple[float, int]], int]:
    """({card id: (score, how many of the similar decks play it)}, how many decks were
    found) for the cards `fits` may show, or with `core` those `core` may, which asks other
    decks and scores by the plain share; ({}, 0) without an index (Store.similar_decks).
    `own` (_own_decks), unless empty, are the decks asked instead."""
    if index is None:
        return {}, 0
    # An indexed deck does not list its own commander. Of two commanders the corpus names
    # one, and the other is among the cards: there it is a card like any other.
    given = deck_set if len(command) > 1 else deck_set - set(command)
    search, count = ((index.core_neighbors, index.shares) if core
                     else (index.neighbors, index.played_by))
    near = own or search(given, command, sum(similar.COLOR_BIT.get(x, 0) for x in ci))
    if not near:
        return {}, 0
    picks = {}
    for cid, pick in count(near).items():
        card = record(cid) if cid not in deck_set else None
        if card is not None and _suggestable(card, ci) and not _front_is_land(card):
            picks[cid] = pick
    return picks, len(near)


def _with_similar(fits: list[tuple], picks: dict[str, tuple[float, int]], signals
                  ) -> tuple[list[tuple], float]:
    """`fits` as (score, id, signals, no-bonus score) with the similar decks' picks mixed in:
    (1 - WEIGHT) * the score + WEIGHT * the pick's, the best pick counting as much as the
    best score. So a mixed score stays on the scale of `fits`. Second: what a pick's score
    was multiplied with. `signals`: card id -> its signals, for picks nothing else named."""
    top = max((t[0] for t in fits), default=0.0)
    unit = similar.WEIGHT * (top if top > 0.0 else 1.0) / max(s for s, _n in picks.values())
    keep = 1.0 - similar.WEIGHT
    known = {t[1] for t in fits}
    fits = fits + [(0.0, cid, signals(cid), 0.0) for cid in picks if cid not in known]
    out = []
    for score, cid, a, base in fits:
        add = unit * picks[cid][0] if cid in picks else 0.0
        if keep * score + add > 0.0:
            out.append((keep * score + add, cid, a, keep * base + add))
    return out, unit


def _similar_reason(playing: int, found: int) -> dict:
    """In words: how many of the `found` similar decks play the card."""
    if found == 1:
        detail = "the deck most like yours plays it"
    elif playing == found:
        detail = f"{'both' if found == 2 else f'all {found}'} decks most like yours play it"
    else:
        detail = (f"{playing} of the {found} decks most like yours "
                  f"{'plays' if playing == 1 else 'play'} it")
    return {"signal": SIMILAR_SIGNAL, "value": round(playing / found, 4), "detail": detail}


def _own_reason(playing: int, found: int, commanders: int = 1) -> dict:
    """In words: how many of the commander's own `found` decks play the card. "We have":
    the index holds the complete public lists our corpus found, not all there are."""
    decks = f"we have for {'this commander' if commanders == 1 else 'these commanders'}"
    if found == 1:
        detail = f"the one public deck {decks} plays it"
    elif playing == found:
        detail = f"{'both' if found == 2 else f'all {found}'} public decks {decks} play it"
    else:
        detail = (f"{playing} of the {found} public decks {decks} "
                  f"{'plays' if playing == 1 else 'play'} it")
    return {"signal": OWN_SIGNAL, "value": round(playing / found, 4), "detail": detail}


def recommend(store: Store, commander_id: str, deck_ids: list[str],
              limit: int = 12, explain: bool = False,
              interactions: list | None = None,
              interaction_weight: float = INTERACTION_WEIGHT,
              partner_ids: list[str] | None = None,
              core_limit: int | None = None) -> dict:
    """Rank the best next cards for the commander + partial deck. See module docstring.

    `partner_ids`: the other command-zone card (partner or Background). The zone's
    colors are the union, its EDHREC rows come from edhrec_for_zone, and it is part of
    the deck: never suggested.

    Lengths: `suggestions` and `lands` hold at most `limit` cards; `core` holds
    `core_limit` (default core_length(), never more than `limit`) and `fits` the rest of
    `limit`, so core and fits together are the list of `limit` a user sees."""
    from .interactions import lookup as _ix_lookup
    sig = _signals(store, commander_id, deck_ids, partner_ids)
    command, ci, deck_set, n, edh, acc = (
        sig[k] for k in ("command", "ci", "deck_set", "n", "edh", "acc"))
    cmd_name = _zone_label(store, command)
    tier = "edhrec" if edh else "cooccurrence"

    weights = dict(WEIGHTS)
    if not edh:
        weights["edh"] = 0.0
    total_w = sum(weights.values())
    inclusion_w = INCLUSION_WEIGHT if edh else 0.0
    fits_w = dict(FITS_WEIGHTS)
    if not edh:
        fits_w["edh"] = 0.0
    fits_total = sum(fits_w.values())
    freq = getattr(store, "_deck_freq", None) or {}
    staples = getattr(store, "_staples", None)
    top_freq = staples[0][1] if staples else 0

    # The full co-occurrence read gives a 99-card deck some 15,000 candidates: filter them
    # on the card file's record (name, type line, colors), not on Store.get, which copies
    # and enriches every card (about 15 us each: 311 -> 194 ms median a request in the eval).
    records = getattr(store, "_cards", None)
    record = records.get if records is not None else store.get
    get_index = getattr(store, "similar_decks", None)
    index = get_index() if get_index is not None else None
    own_decks = [] if edh else _own_decks(index, command, deck_set, record)
    picks, similar_found = _similar_picks(index, command, ci, deck_set, record, own_decks)
    core_picks, core_found = ({}, 0) if edh else _similar_picks(
        index, command, ci, deck_set, record, own_decks, core=True)
    decks_signal = OWN_SIGNAL if own_decks else SIMILAR_SIGNAL

    def decks_reason(playing: int, found: int) -> dict:
        return (_own_reason(playing, found, len(command)) if own_decks
                else _similar_reason(playing, found))
    scored: list[tuple[float, str, dict, float]] = []   # (score, id, signals, no-bonus score)
    fits: list[tuple[float, str, dict, float]] = []     # the same, scored for `fits`
    lands: list[tuple[float, str, dict, float]] = []    # `scored`'s lands
    core_ids: list[tuple[float, str, dict]] = []        # (inclusion or share, id, signals)
    for cid, a in acc.items():
        if cid in deck_set:
            continue
        card = record(cid)
        if card is None or not _suggestable(card, ci):
            continue
        blend = (weights["edh"] * a["edh"]
                 + weights["cooc"] * (a["cooc"] / n)
                 + weights["struct"] * (a["struct"] / n)) / total_w
        mixed = (1.0 - inclusion_w) * blend + inclusion_w * a["inc"]
        base = mixed + weights["engine"] * a["engine"] / total_w
        score = mixed + weights["engine"] * max(a["engine"], a["combo"]) / total_w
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
        # _rank_with_cap clears the combo bonus of a card it ranks without it: every
        # section ranks its own copy of such a card's signals.
        own = dict if a["combo"] > 0.0 else (lambda x: x)
        if _front_is_land(card):
            if score > 0.0:
                lands.append((score, cid, own(a), base))
        else:
            mine = own(a)                 # core and fits share it: fits never ranks core's
            if a["inc"] > 0.0 and edh:
                core_ids.append((a["inc"], cid, mine))
            elif cid in core_picks:
                core_ids.append((core_picks[cid][0], cid, mine))
            terms = sum(fits_terms(a, n, fits_w, pop_discount(
                freq.get(cid, 0), top_freq)).values())
            ix = interaction_weight * a.get("interaction", 0.0)
            f_base = (terms + fits_w["engine"] * a["engine"]) / fits_total + ix
            f_score = (terms + fits_w["engine"] * max(a["engine"], a["combo"])) / fits_total + ix
            if f_score > 0.0 or cid in picks:
                fits.append((f_score, cid, mine, f_base))
        if score <= 0.0:
            continue
        scored.append((score, cid, a, base))
    scored = _rank_with_cap(scored, limit)

    # Tier 3: not enough signal-driven candidates — fill with format staples in-colors.
    staple_fill: list[tuple[float, str, dict]] = []
    if len(scored) < limit:
        if not scored:
            tier = "color_staple"
        have = {cid for _, cid, _ in scored}
        # Staples are a last resort: keep every one below the weakest signal-driven pick.
        ceiling = min(STAPLE_SCORE, scored[-1][0] / 2) if scored else STAPLE_SCORE
        staple_fill = _staple_fill(store, ci, deck_set | have, limit - len(scored), ceiling)

    # Disclosure, not ranking: an entry that would raise the deck's bracket floor says to
    # what and why (brackets.add_effect on the facts _signals computed, once per card).
    facts, floor_notes = sig["facts"], {}

    def floor_note(cid: str) -> dict:
        if cid not in floor_notes:
            effect = brackets.add_effect(store, facts, cid)
            raises = effect.floor_after > facts.floor
            floor_notes[cid] = {
                "raises_floor_to": effect.floor_after if raises else None,
                "floor_reason": brackets.raise_note(store, facts, effect) if raises else None}
        return floor_notes[cid]

    def entry(score: float, cid: str, reasons: list) -> dict:
        return {"card": store.get(cid), "score": round(score, 6), "reasons": reasons,
                **floor_note(cid)}

    suggestions = [entry(score, cid, _reasons(store, a, n, cmd_name) if explain else [])
                   for score, cid, a in scored]
    suggestions += [entry(score, cid, _staple_reasons(score) if explain else [])
                    for score, cid, _a in staple_fill]

    # ---- core: inclusion alone (plan F7); no page -> what similar decks play, or, nothing
    # chosen yet, the commander's own, filled up with color staples; no such decks either ->
    # fewer cards, all staples, labelled ----
    core_source = "edhrec" if edh else decks_signal if core_picks else "color_staple"
    k_core = max(0, min(core_length(limit, core_source == "color_staple")
                        if core_limit is None else core_limit, limit))
    core_ids += [(share, cid, acc[cid]) for cid, (share, _n) in core_picks.items()
                 if cid not in acc]                     # nothing but similar decks names these
    core_ids.sort(key=lambda t: (-t[0], -freq.get(t[1], 0), t[1]))
    core = []
    for score, cid, a in core_ids[:k_core]:
        reasons = _reasons(store, a, n, cmd_name) if explain else []
        if explain and not edh:
            reasons.append(decks_reason(core_picks[cid][1], core_found))
        core.append(entry(score, cid, _lead(
            reasons, {"edhrec_inclusion" if edh else decks_signal: score})))
    if not edh and len(core) < k_core:
        # As in `suggestions`, a staple stays below every card something speaks for.
        ceiling = min(STAPLE_SCORE, core[-1]["score"] / 2) if core else STAPLE_SCORE
        core += [entry(score, cid, _staple_reasons(score) if explain else [])
                 for score, cid, _a in _staple_fill(
                     store, ci, deck_set | {e["card"]["id"] for e in core},
                     k_core - len(core), ceiling, keep=lambda c: not _front_is_land(c))]

    # ---- fits: the deck's own signals and what similar decks play, nothing core shows ----
    shown = {e["card"]["id"] for e in core}
    if picks:
        fits, similar_unit = _with_similar(fits, picks, acc.__getitem__)
    fits_ranked = _rank_with_cap([t for t in fits if t[1] not in shown], limit - len(core))
    fits_out = []
    for score, cid, a in fits_ranked:
        reasons = []
        if explain:
            parts = fits_terms(a, n, fits_w, pop_discount(freq.get(cid, 0), top_freq))
            parts["engine"] = fits_w["engine"] * max(a["engine"], a["combo"])
            parts["interaction"] = interaction_weight * a.get("interaction", 0.0) * fits_total
            reasons = _reasons(store, a, n, cmd_name)
            if cid in picks:
                # In the units of `parts`, which leave out the division by fits_total.
                parts = {signal: (1.0 - similar.WEIGHT) * v for signal, v in parts.items()}
                parts[decks_signal] = similar_unit * picks[cid][0] * fits_total
                reasons.append(decks_reason(picks[cid][1], similar_found))
            reasons = _lead(reasons, parts)
        fits_out.append(entry(score, cid, reasons))

    # ---- lands: ranked as `suggestions` ranks them, filled from land staples ----
    lands_ranked = _rank_with_cap(lands, limit)
    lands_out = []
    for score, cid, a in lands_ranked:
        reasons = []
        if explain:
            keep = 1.0 - inclusion_w
            parts = {"edhrec": keep * weights["edh"] * a["edh"] / total_w,
                     "edhrec_inclusion": inclusion_w * a["inc"],
                     "cooccurrence": keep * weights["cooc"] * a["cooc"] / n / total_w,
                     "synergy": keep * weights["struct"] * a["struct"] / n / total_w,
                     "engine": weights["engine"] * max(a["engine"], a["combo"]) / total_w,
                     "interaction": interaction_weight * a.get("interaction", 0.0)}
            reasons = _lead(_reasons(store, a, n, cmd_name), parts)
        lands_out.append(entry(score, cid, reasons))
    if len(lands_ranked) < limit:
        have = {cid for _, cid, _ in lands_ranked}
        ceiling = (min(STAPLE_SCORE, lands_ranked[-1][0] / 2) if lands_ranked
                   else STAPLE_SCORE)
        lands_out += [entry(score, cid, _staple_reasons(score) if explain else [])
                      for score, cid, _a in _staple_fill(
                          store, ci, deck_set | have, limit - len(lands_ranked), ceiling,
                          keep=_front_is_land)]

    return {"tier": tier, "suggestions": suggestions, "core": core,
            "core_source": core_source, "fits": fits_out, "lands": lands_out}


def _staple_fill(store: Store, ci: set[str], exclude: set[str], want: int, ceiling: float,
                 keep=None) -> list[tuple[float, str, dict]]:
    """The first `want` format staples in the colors that are legal and pass `keep`
    (Store.staples_for_colors), scored at most `ceiling` in proportion to the first one's
    frequency."""
    if want <= 0:
        return []
    rows = store.staples_for_colors(
        ci, limit=want, exclude=exclude,
        keep=lambda c: c["name"] not in BANLIST and (keep is None or keep(c)))
    top_freq = max(rows[0][1], 1) if rows else 1
    return [(ceiling * freq / top_freq, cid, {"staple_freq": freq}) for cid, freq in rows]


def _staple_reasons(score: float) -> list[dict]:
    return [{"signal": "staple", "value": round(score, 6),
             "detail": "format staple in your colors (generic fallback)"}]


def _lead(reasons: list[dict], parts: dict[str, float]) -> list[dict]:
    """The same reasons, the one whose term added most to the section's score first: a
    stable sort by `parts` (signal -> contribution), so reasons that added nothing keep
    their order after those that did."""
    return sorted(reasons, key=lambda r: -parts.get(r["signal"], 0.0))


def _rank_with_cap(scored: list, limit: int) -> list[tuple[float, str, dict]]:
    """The top `limit` of one ranking that does not depend on `limit`, so a longer list
    always starts with the shorter one.

    Built greedily from the top: each position goes to the best remaining card. A card
    with a combo bonus (score > its no-bonus score `base`) competes with its score while
    fewer than SPELLBOOK_BONUS_ONLY_CAP promotions are used, and with `base` after that.
    A pick is a promotion when the card won the position with its bonus and some card
    not yet placed has a higher no-bonus score than its `base`. A card ranked on `base` shows that score and no combo bonus;
    one whose `base` is not positive is left out, like any other card without a signal.

    A merge of two sorted lists: the bonus cards by score, every card by `base`."""
    limit = max(limit, 0)
    bonus = sorted((t for t in scored if t[0] > t[3]), key=lambda t: (-t[0], t[1]))
    plain = sorted((t for t in scored if t[3] > 0.0), key=lambda t: (-t[3], t[1]))
    taken: set[str] = set()
    out: list[tuple[float, str, dict]] = []
    i = j = promotions = 0

    def next_free(lst: list, k: int, skip: str | None = None) -> int:
        while k < len(lst) and (lst[k][1] in taken or lst[k][1] == skip):
            k += 1
        return k

    while len(out) < limit:
        i, j = next_free(bonus, i), next_free(plain, j)
        if promotions < SPELLBOOK_BONUS_ONLY_CAP and i < len(bonus):
            score, cid, a, base = bonus[i]
            if j >= len(plain) or (-score, cid) < (-plain[j][3], plain[j][1]):
                # Won with the bonus. Would `base` have won it too? It is a promotion
                # only when some other card beats `base` on its own no-bonus score: the
                # best remaining card on base. Another bonus card's boosted score does
                # not count, so a card that leads on base alone keeps the slot free.
                k = next_free(plain, j, skip=cid)
                if base <= 0.0 or (k < len(plain) and (-plain[k][3], plain[k][1]) < (-base, cid)):
                    promotions += 1
                taken.add(cid)
                out.append((score, cid, a))
                continue
        if j >= len(plain):
            break
        score, cid, a, base = plain[j]
        if score > base:                                   # ranked without its bonus
            a["combo"], a["combo_with"] = 0.0, None
        taken.add(cid)
        out.append((base, cid, a))
    return out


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
    value, eng = ((a["combo"], a["combo_with"]) if a["combo"] > a["engine"]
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
