"""Deck dates: parse the real dates sources publish, and estimate the rest.

Real dates (written by runner.py into deck / deck_date JSONL records):
  * Archidekt deck JSON and the v3 listing rows carry `createdAt` and `updatedAt`
    (ISO-8601 UTC, verified on live payloads 2026-11-28). deck_date = updatedAt
    (kind 'updated' — the card list we store is the list as of that update);
    createdAt is kept as `deck_created` and is the anchor for the id estimator.
  * EDHREC deckpreview carries `savedate` ('YYYY-MM-DD', the day EDHREC saved that
    version of the list) -> kind 'updated'.

Estimates (computed by load_corpus on every load, never stored in the JSONL, and
never written over a real date):
  * 'estimated_id'  — Archidekt deck ids are a database sequence, so creation time
    is monotonic in id. A piecewise-linear map id -> createdAt through the decks
    whose createdAt we know gives an estimated CREATION date. Used only when at
    least `min_anchors` anchors exist; otherwise the date stays NULL.
  * 'estimated_card_release' — other sources: the newest FIRST-printing date
    (`first_released_at`, else `released_at`) among the deck's cards in cards.json. A
    deck cannot predate its newest card, so this is a LOWER bound: biased EARLY — a
    2026 deck whose newest card first appeared in 2014 is dated 2014.
"""

from __future__ import annotations

import bisect
import datetime as _dt

KIND_UPDATED = "updated"
KIND_CREATED = "created"
KIND_EST_ID = "estimated_id"
KIND_EST_CARD = "estimated_card_release"
REAL_KINDS = (KIND_UPDATED, KIND_CREATED)
# When two real dates compete for one deck: a content date beats a creation date.
KIND_RANK = {KIND_UPDATED: 2, KIND_CREATED: 1}

# Archidekt opened to the public in 2016; never extrapolate an id earlier than this.
ARCHIDEKT_EPOCH = _dt.date(2016, 1, 1)
DEFAULT_MIN_ANCHORS = 20


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z")


def iso_date(value) -> str | None:
    """'2026-10-04T10:43:06.893030Z' / '2026-10-04' -> '2026-10-04'; junk -> None."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    head = value[:10]
    try:
        return _dt.date.fromisoformat(head).isoformat()
    except ValueError:
        return None


def archidekt_meta(obj: dict) -> dict:
    """Date fields from an Archidekt deck payload or v3 listing row."""
    if not isinstance(obj, dict):
        return {}
    updated = iso_date(obj.get("updatedAt"))
    created = iso_date(obj.get("createdAt"))
    meta: dict = {}
    if updated:
        meta.update(deck_date=updated, deck_date_kind=KIND_UPDATED)
    elif created:
        meta.update(deck_date=created, deck_date_kind=KIND_CREATED)
    if created:
        meta["deck_created"] = created
    return meta


def deckpreview_meta(obj: dict) -> dict:
    """Date fields from an EDHREC deckpreview payload (`savedate`)."""
    d = iso_date((obj or {}).get("savedate")) if isinstance(obj, dict) else None
    return {"deck_date": d, "deck_date_kind": KIND_UPDATED} if d else {}


# ── estimators ────────────────────────────────────────────────────────────────

class IdDateInterpolator:
    """Piecewise-linear archidekt id -> creation date through known anchors.

    Anchors are (id, 'YYYY-MM-DD'). They are sorted by id and made non-decreasing
    in date (a running max), so a single odd anchor cannot make time run backwards.
    Inside the anchor range: linear between the two neighbouring anchors. Outside:
    extrapolated with the end-to-end slope, clamped to [ARCHIDEKT_EPOCH, ceiling]."""

    def __init__(self, anchors: dict[int, str], ceiling: _dt.date):
        pts = sorted((int(i), _dt.date.fromisoformat(d).toordinal())
                     for i, d in anchors.items())
        ids: list[int] = []
        days: list[float] = []
        running = None
        for i, d in pts:
            running = d if running is None else max(running, d)
            if ids and ids[-1] == i:
                days[-1] = running
                continue
            ids.append(i)
            days.append(float(running))
        self.ids, self.days = ids, days
        self.ceiling = ceiling.toordinal()
        self.floor = ARCHIDEKT_EPOCH.toordinal()
        span = (ids[-1] - ids[0]) if len(ids) > 1 else 0
        self.slope = (days[-1] - days[0]) / span if span else 0.0

    def __len__(self) -> int:
        return len(self.ids)

    def estimate(self, deck_id: int) -> str:
        ids, days = self.ids, self.days
        if deck_id <= ids[0]:
            day = days[0] - (ids[0] - deck_id) * self.slope
        elif deck_id >= ids[-1]:
            day = days[-1] + (deck_id - ids[-1]) * self.slope
        else:
            k = bisect.bisect_right(ids, deck_id)
            i0, i1, d0, d1 = ids[k - 1], ids[k], days[k - 1], days[k]
            day = d0 + (d1 - d0) * (deck_id - i0) / (i1 - i0)
        day = min(max(round(day), self.floor), self.ceiling)
        return _dt.date.fromordinal(int(day)).isoformat()


def build_id_interpolator(anchors: dict[int, str], min_anchors: int,
                          ceiling: _dt.date) -> IdDateInterpolator | None:
    """None (no estimates at all) when there are fewer than `min_anchors` anchors."""
    distinct = {int(i) for i in anchors}
    if len(distinct) < max(2, int(min_anchors)):
        return None
    return IdDateInterpolator(anchors, ceiling)


def newest_card_release(names, released: dict[str, str]) -> str | None:
    """Newest released_at among `names` (keys already normalised by the caller).

    `released` maps card name -> FIRST-printing date when cards.json carries
    `first_released_at` (scoring/prep_cards, added 2026-11-28): the result is then a LOWER
    bound on the deck's date (biased early), never a real date. A cards.json built before
    that field only has the kept print's date — for a staple its newest reprint — which can
    push the value later than the deck's real date; rebuild cards.json to avoid that.
    """
    best = None
    for n in names:
        d = released.get(n)
        if d and (best is None or d > best):
            best = d
    return best
