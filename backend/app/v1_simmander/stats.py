"""Pure statistics over OUR corpus (no I/O): synergy, deck summaries, similarity.

Formulas (also in README 'Simmander data API'):

corpus_synergy(card | commander C) = decks_with_card(C)/deck_count(C) - decks_with_card(all)/all_decks
    clamped to [-1, 1]; null when deck_count(C) < min_decks.

Deck summary (per commander, over its corpus decks; null + reason below min_decks):
    land count per deck: exact when the corpus records quantities; otherwise basics are
    INFERRED from Commander's 100-card size: basics = 100 - distinct non-basic names
    (commanders included). The inference is used only when the list is plausibly a
    complete deck: with basics present, the inferred basics must lie between the
    number of distinct basic names and MAX_INFERRED_BASICS (40); with no basic, the
    list must have exactly 100 cards; and no multi-copy card ("any number" / "up to N
    cards named") may have an unknown quantity. Other decks are excluded and counted.
    Mean and population stdev over the included decks; land_count_method says
    exact / inferred / mixed.
    mana values: pooled over every COPY of every nonland card (front face not a land):
    qty when recorded, else 1 for singleton-rule cards; a deck with a multi-copy nonland
    card of unknown quantity is excluded from the curve (curve_excluded_decks). Mean and
    population stdev of `cmc`; cmc_histogram = mean number of nonland cards per deck at
    each mana value 0..6 and '7+'.

Commander similarity = cosine(v_A, v_B) where v_C[card] = max(0, corpus_synergy) for
    C's 200 highest-synergy cards (commander cards excluded), only for commanders with
    deck_count >= min_decks. Scores in [0, 1].
"""

from __future__ import annotations

import math
from typing import Iterable, Mapping

from .cardindex import CardIndex, is_basic_land, is_land, is_multi_copy

SIMILARITY_TOP_CARDS = 200
SIMILARITY_KEEP = 25
HIST_BUCKETS = ("0", "1", "2", "3", "4", "5", "6", "7+")
LAND_METHOD_EXACT = "quantities recorded by the corpus"
LAND_METHOD_INFERRED = ("basics inferred as 100 minus distinct non-basic names "
                        "(the corpus records card presence, not quantities)")
LAND_METHOD_MIXED = "mixed: some decks with recorded quantities, the rest inferred"
# A presence-only list is treated as a complete 100-card deck only if inferring its basics
# needs at most this many (a 4-name partial list containing a Mountain would need 97).
MAX_INFERRED_BASICS = 40


def corpus_synergy(decks_with: int, deck_count: int, base_with: int, base_total: int,
                   min_decks: int) -> float | None:
    if deck_count < min_decks or deck_count <= 0 or base_total <= 0:
        return None
    v = decks_with / deck_count - base_with / base_total
    return round(max(-1.0, min(1.0, v)), 4)


def _mean_sd(xs: list[float]) -> tuple[float | None, float | None]:
    if not xs:
        return None, None
    m = sum(xs) / len(xs)
    return round(m, 2), round(math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs)), 2)


def _bucket(cmc: float) -> str:
    v = int(cmc)
    return "7+" if v >= 7 else str(v)


def empty_summary(reason: str) -> dict:
    return {"land_count_mean": None, "land_count_stdev": None, "land_count_decks": 0,
            "land_count_excluded_decks": 0, "land_count_method": None,
            "nonbasic_land_count_mean": None,
            "nonland_mana_value_mean": None, "nonland_mana_value_stdev": None,
            "cmc_histogram": None, "curve_decks": 0, "curve_excluded_decks": 0,
            "reason": reason}


# per-card traits used by the summary: (is_land, is_basic, is_multi_copy, cmc); None = unresolved


def _traits(card: dict | None):
    if card is None:
        return None
    return (is_land(card), is_basic_land(card), is_multi_copy(card), float(card.get("cmc") or 0.0))


def _inferred_lands(resolved: list) -> float | None:
    """Land count of a presence-only deck via the 100-card rule, or None when the
    list is not plausibly a complete 100-card deck (partial list, too many
    inferred basics, or a multi-copy card whose copies are unknown).
    `resolved`: [(qty|None, traits)]."""
    n_basic_names = 0
    n_nonbasic = 0
    nb_lands = 0
    for q, t in resolved:
        if t is not None and t[1]:
            n_basic_names += 1
            continue
        if t is not None and q is None and t[2]:
            return None
        copies = q if q is not None else 1
        n_nonbasic += copies
        if t is not None and t[0]:
            nb_lands += copies
    if n_basic_names:
        basics = 100 - n_nonbasic
        if not (n_basic_names <= basics <= MAX_INFERRED_BASICS):
            return None
        return float(nb_lands + basics)
    return float(nb_lands) if n_nonbasic == 100 else None


def deck_summary(decks: Iterable[Mapping[str, int | None]], cards: CardIndex,
                 deck_count: int, min_decks: int) -> dict:
    """`decks`: one {canonical name: qty or None} per deck, commanders included."""
    if deck_count < min_decks:
        return empty_summary(f"needs at least {min_decks} decks; this commander has {deck_count}")
    lands: list[float] = []
    nonbasic_lands: list[float] = []
    mvs: list[float] = []
    hist = {b: 0 for b in HIST_BUCKETS}
    curve_decks = curve_excluded = excluded = exact = inferred = 0
    memo: dict[str, object] = {}                 # traits computed once per distinct name
    for deck in decks:
        resolved = []
        for n, q in deck.items():
            t = memo.get(n, memo)
            if t is memo:
                t = memo[n] = _traits(cards.resolve(n))
            resolved.append((q, t))
        nb = float(sum((q if q is not None else 1) for q, t in resolved
                       if t is not None and t[0] and not t[1]))
        if all(q is not None for q, _ in resolved):
            exact += 1
            lands.append(float(sum(q for q, t in resolved if t is not None and t[0])))
            nonbasic_lands.append(nb)
        else:
            got = _inferred_lands(resolved)
            if got is None:
                excluded += 1
            else:
                inferred += 1
                lands.append(got)
                nonbasic_lands.append(nb)
        # curve: every copy of every nonland card; a multi-copy card without a known
        # quantity makes the deck's curve unknowable -> excluded and counted
        deck_mvs: list[float] = []
        ok = True
        for q, t in resolved:
            if t is None or t[0]:
                continue
            copies = q if q is not None else (None if t[2] else 1)   # nonland: never basic
            if copies is None:
                ok = False
                break
            deck_mvs.extend([t[3]] * copies)
        if not ok:
            curve_excluded += 1
        elif deck_mvs:
            curve_decks += 1
            mvs.extend(deck_mvs)
            for v in deck_mvs:
                hist[_bucket(v)] += 1
    lm, ls = _mean_sd(lands)
    mm, ms = _mean_sd(mvs)
    reason = None
    if not lands:
        reason = (f"no deck allowed a land count ({excluded} excluded: partial lists, "
                  "non-100-card lists or multi-copy cards without quantities)")
    method = None
    if lands:
        method = (LAND_METHOD_EXACT if not inferred else
                  LAND_METHOD_INFERRED if not exact else LAND_METHOD_MIXED)
    return {
        "land_count_mean": lm, "land_count_stdev": ls, "land_count_decks": len(lands),
        "land_count_excluded_decks": excluded,
        "land_count_method": method,
        "nonbasic_land_count_mean": _mean_sd(nonbasic_lands)[0],
        "nonland_mana_value_mean": mm, "nonland_mana_value_stdev": ms,
        "cmc_histogram": ({b: round(n / curve_decks, 2) for b, n in hist.items()}
                          if curve_decks else None),
        "curve_decks": curve_decks,
        "curve_excluded_decks": curve_excluded,
        "reason": reason,
    }


def synergy_vector(cards: Iterable[dict], top: int = SIMILARITY_TOP_CARDS) -> dict[str, float]:
    pos = [(c["name"], c["corpus_synergy"]) for c in cards
           if c.get("corpus_synergy") is not None and c["corpus_synergy"] > 0]
    pos.sort(key=lambda t: (-t[1], t[0]))
    return dict(pos[:top])


def similarity(vectors: Mapping[str, Mapping[str, float]],
               keep: int = SIMILARITY_KEEP) -> dict[str, list[tuple[str, float]]]:
    """{commander: [(neighbour, cosine)]} — top `keep`, score desc then name.

    Row-at-a-time over an inverted index, so memory stays O(commanders) per row."""
    names = sorted(vectors, key=lambda s: (s.casefold(), s))
    norms = {n: math.sqrt(sum(w * w for w in vectors[n].values())) for n in names}
    postings: dict[str, list[tuple[str, float]]] = {}
    for n in names:
        for card, w in vectors[n].items():
            postings.setdefault(card, []).append((n, w))
    out: dict[str, list[tuple[str, float]]] = {}
    for a in names:
        if not norms[a]:
            out[a] = []
            continue
        acc: dict[str, float] = {}
        for card, wa in vectors[a].items():
            for b, wb in postings[card]:
                if b != a:
                    acc[b] = acc.get(b, 0.0) + wa * wb
        scored = [(b, round(d / (norms[a] * norms[b]), 4)) for b, d in acc.items() if norms[b]]
        scored = [t for t in scored if t[1] > 0]
        scored.sort(key=lambda t: (-t[1], t[0].casefold(), t[0]))
        out[a] = scored[:keep]
    return out
