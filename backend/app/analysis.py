"""Deck analysis — the visualization/scoring layer from Doc B.

Combines, in one pass over a decklist:
  * mana curve, color-pip and type distributions (Deckstats/ManaBox style)
  * a hypergeometric "playability" probability (Deckstats style)
  * DeckCheck-style gauges: Efficiency (0-10), Impact (0-10), Average Playability
    (%), and a Score out of 1000
  * the bracket floor of app/brackets.py: the lowest bracket whose card limits (Game
    Changers, Permanent Fast Mana, two-card combos) the deck fits, with its reasons and
    what it did not check
  * cards to check by hand for what the floor does not count (extra turns, mass land
    denial), found by their wording and kept apart from the floor
All inputs come from the precomputed store, so this stays cheap and deterministic.
"""

from __future__ import annotations

import math
import re
from collections import Counter

from . import brackets
from .store import Store

# Cards to check by hand. brackets.deck_facts counts card limits only and names extra
# turns and mass land denial in `not_checked`. These patterns are NOT bracket inputs:
# they point a person at cards whose rules text reads like one of those two, and never
# move the floor. Matched on the lower-cased rules text of every face; cards worded
# otherwise are missed.
_HAND_CHECK_PATTERNS = {
    "extra turns": (
        # "Take an extra turn" / "takes two extra turns", but not when only an opponent
        # takes it ("target opponent takes", Perch Protection's "they take", Emrakul's
        # "that player takes").
        re.compile(r"(?<!opponent )(?<!they )(?<!that player )"
                   r"\btakes? (?:an|two) extra turns?\b"),
    ),
    "mass land denial": (
        # "Destroy all lands." / "Destroy all artifacts, creatures, and lands." /
        # "Return all lands to their owners' hands."
        re.compile(r"\b(?:destroy|exile|return) all (?:[a-z]+, )*(?:[a-z]+,? (?:and|or) )?"
                   r"(?:nonbasic )?lands\b"),
        re.compile(r"\beach player sacrifices (?:all|x|half|two|three|four|five|six|seven)"
                   r" lands\b"),
        # Every player, not "you" (Mungha Wurm's drawback): Winter Orb, Winter Moon.
        re.compile(r"\bplayers can't untap more than (?:one|two) (?:nonbasic )?lands?\b"),
        # Every player's lands stay tapped: Back to Basics, Hokori, Rising Waters.
        re.compile(r"\b(?:nonbasic )?lands don't untap during their controllers' untap steps\b"),
        re.compile(r"\bnonbasic lands are [a-z]+s\b"),
    ),
}
HAND_CHECK_NOTES = {
    "extra turns": "Rules text says a player takes an extra turn. The floor does not count "
                   "extra turns; check these by hand. Cards worded otherwise are not listed.",
    "mass land denial": "Rules text reads like mass land denial. The floor does not count "
                        "it; check these by hand: some hit one player only, and some let "
                        "each player put a basic land onto the battlefield for each of their "
                        "lands destroyed. Cards worded otherwise are not listed.",
}


def _hypergeometric_at_least_one(successes: int, deck_size: int, draws: int) -> float:
    """P(>=1 success) drawing `draws` from a `deck_size` deck with `successes` hits."""
    if successes <= 0 or deck_size <= 0 or draws <= 0:
        return 0.0
    draws = min(draws, deck_size)
    # P(0 successes) = C(N-K, n) / C(N, n)
    miss = deck_size - successes
    if miss < draws:
        return 1.0
    p_zero = (
        math.comb(miss, draws) / math.comb(deck_size, draws)
        if math.comb(deck_size, draws)
        else 0.0
    )
    return round((1.0 - p_zero) * 100, 1)


def analyze(store: Store, entries: list[dict], commander_ids=()) -> dict:
    """`commander_ids`: the command zone (a commander and any partner or Background)."""
    cards = []
    for e in entries:
        card = store.get(e["id"])
        if card:
            for _ in range(max(1, e.get("quantity", 1))):
                cards.append(card)

    card_count = len(cards)
    ids = [c["id"] for c in cards]

    # --- distributions ---
    curve = Counter()
    pips = Counter()
    types = Counter()
    iers: list[float] = []
    ramp_count = draw_count = 0

    for c in cards:
        cmc = int(c.get("cmc") or 0)
        if "land" not in (c.get("type_line") or "").lower():
            curve[cmc] += 1
        for sym in c.get("color_identity") or []:
            pips[sym] += 1
        primary = (c.get("type_line") or "Other").split("—")[0].strip().split()
        types[primary[-1] if primary else "Other"] += 1
        if c.get("ier") is not None:
            iers.append(c["ier"])
        tags = c.get("mechanic_tags") or []
        if "ramp" in tags:
            ramp_count += 1
        if "card_draw" in tags:
            draw_count += 1

    mana_curve = [{"cmc": k, "count": curve[k]} for k in sorted(curve)]

    # --- synergy edges within the deck ---
    edges = store.synergies_among(ids, limit=20)
    lift_hits = sum(1 for e in edges if e["lift"])

    # --- DeckCheck-style gauges ---
    mean_ier = sum(iers) / len(iers) if iers else 6.0
    efficiency = round(min(10.0, mean_ier / 2.0), 1)  # IER 0-20 -> 0-10
    # Impact = synergy density: how much realized value the engine produces.
    impact_raw = sum(e["der"] for e in edges[:10])
    impact = round(min(10.0, impact_raw / 40.0), 1)
    # Playability: chance to have a ramp/draw enabler in the opening 7.
    enablers = ramp_count + draw_count
    average_playability = _hypergeometric_at_least_one(enablers, max(card_count, 1), 7)
    score = int(min(1000, round(efficiency * 40 + impact * 50 + average_playability * 1.0 + lift_hits * 10)))

    # --- bracket floor: card limits only (app/brackets.py) ---
    floor = brackets.deck_facts(store, ids, commander_ids).as_dict(store)

    # --- keepable-hand proxy: P(>=3 lands in opening 7) ---
    land_count = sum(1 for c in cards if "land" in (c.get("type_line") or "").lower())
    keepable = _p_at_least_k(land_count, max(card_count, 1), 7, 3)

    return {
        "card_count": card_count,
        "mana_curve": mana_curve,
        "color_pips": dict(pips),
        "type_counts": dict(types),
        "efficiency": efficiency,
        "impact": impact,
        "average_playability": average_playability,
        "score": score,
        # `bracket` and `bracket_reasons` stay for old clients: the floor and the limits it
        # triggered ([] when none, as before the floor; old clients draw each as a flag).
        "bracket": floor["floor"],
        "bracket_reasons": floor["reasons"] if _triggered(floor) else [],
        "bracket_floor": floor,
        "bracket_check_by_hand": bracket_hand_checks(
            cards + [c for c in (store.get(cid) for cid in commander_ids if cid not in ids) if c]),
        "top_synergies": edges,
        "keepable_hand_pct": keepable,
    }


def _triggered(floor: dict) -> bool:
    """Did the deck trigger a card limit? Old clients draw every `bracket_reasons` entry as
    a red flag, so the "none found" sentence stays in `bracket_floor.reasons` only."""
    return bool(floor["game_changers"] or floor["fast_mana"] or floor["two_card_combos"])


def _rules_text(card: dict) -> str:
    """Rules text of every face, lower-cased. A multi-face card's own oracle_text is empty."""
    faces = [card.get("oracle_text")] + [f.get("oracle_text") for f in card.get("card_faces") or []]
    return "\n".join(t for t in faces if t).lower()


def bracket_hand_checks(cards: list[dict]) -> list[dict]:
    """[{topic, cards, note}] for each topic in _HAND_CHECK_PATTERNS with a matching card:
    names once each, in deck order. Not a bracket input (see _HAND_CHECK_PATTERNS)."""
    found: dict[str, list[str]] = {}
    for c in cards:
        text = _rules_text(c)
        for topic, patterns in _HAND_CHECK_PATTERNS.items():
            names = found.setdefault(topic, [])
            if c.get("name") not in names and any(p.search(text) for p in patterns):
                names.append(c.get("name"))
    return [{"topic": t, "cards": found[t], "note": HAND_CHECK_NOTES[t]}
            for t in _HAND_CHECK_PATTERNS if found.get(t)]


def _p_at_least_k(successes: int, deck: int, draws: int, k: int) -> float:
    if successes <= 0 or deck <= 0:
        return 0.0
    draws = min(draws, deck)
    total = math.comb(deck, draws)
    if not total:
        return 0.0
    p = 0.0
    for i in range(k, draws + 1):
        if i > successes or (draws - i) > (deck - successes):
            continue
        p += math.comb(successes, i) * math.comb(deck - successes, draws - i) / total
    return round(p * 100, 1)
