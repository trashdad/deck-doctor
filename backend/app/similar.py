"""Similar decks (plan F8): the real decks most like the one being built, and what they play.

An example: a Krenko deck with 60 cards. The 10 public Krenko decks that share the most
telling cards with it are looked up; 7 of them play Impact Tremors and this deck does not,
so "Fits your deck" moves Impact Tremors up and says why. Telling: a card weighs
ln(decks / decks that play it), so sharing Sol Ring says little and sharing Goblin Lackey a
lot. Likeness is the cosine of the two decks under those weights.

The decks come from the table similar_deck_index (scoring/build_similar_decks.py has its
layout), which is OPTIONAL: without it, without numpy, or with DECKDOCTOR_SIMILAR_DECKS=off
the back end does what it did before this existed. suggest.recommend() mixes the result
into `fits`, and fills `core` from it for a commander without an EDHREC page.

The numbers below were chosen by tools/eval/similar_decks.py on the fit half of the test
decks; its docstring has the grid and the result on the other half. One rule is not the
benchmark's: which decks are too close to be of use (NEAR_COPY). The benchmark drops a deck
that shares 80% of the SMALLER of the two lists and could judge that on the finished deck.
Here the deck may have ten cards, and then that rule would drop every deck that plays eight
of them, the very decks to look at. So the share is taken of the corpus deck: one is
dropped when this deck already holds 80% of it, which is mostly the person's own published
list and has little left to suggest.

Core asks differently (CORE_*), because it answers another question: what do decks like
this one play, popular cards included? 20 decks, always of the commander and of its colors,
the commander's own counting double, and a plain share that no popularity divides. Measured
on 217 decks of commanders without a page: 12 such cards beat the 6 staples shown before
(0.310 of the hidden cards found, against 0.284).

With no card chosen there is nothing to compare. For a commander without an EDHREC page
both lists then ask all of the commander's own decks (own_decks), each counting the same.
"""

from __future__ import annotations

import os

try:
    import numpy as np
except ImportError:              # an optional feature must not keep the API from starting
    np = None

TABLE = "similar_deck_index"
COLUMNS = ("name", "dtype", "data")
SIMILAR_DECKS_ENV = "DECKDOCTOR_SIMILAR_DECKS"
_OFF_VALUES = {"off", "0", "false", "no", "disabled"}

K = 10                  # neighbors looked at
THRESHOLD = 100         # fewer decks of the commander than this: its colors' decks join
Q = 0.25                # a pick's share is divided by its overall play rate to this power
WEIGHT = 0.6            # the picks' part of a `fits` score; the rest is what it was
NEAR_COPY = 0.80
RATE_FLOOR = 0.001      # Q: a card hardly anybody plays is not divided by zero
CORE_K = 20             # the same for `core` without an EDHREC page
CORE_OWN_BOOST = 2.0    # there, a deck of the same commander counts this many times

COLOR_BIT = {"W": 1, "U": 2, "B": 4, "R": 8, "G": 16}
_DTYPES = {"flat": "<u2", "off": "<u4", "cmd": "<u2", "ci": "u1",
           "idf2": "<f4", "norm": "<f4", "rate": "<f4"}


def enabled() -> bool:
    """True unless DECKDOCTOR_SIMILAR_DECKS is off (default: on). Read per call; as with
    DECKDOCTOR_EDHREC_SIGNAL, a value nobody recognises counts as on."""
    return os.environ.get(SIMILAR_DECKS_ENV, "on").strip().lower() not in _OFF_VALUES


class SimilarDecks:
    """The index in memory. Read-only after __init__, so requests can share it."""

    def __init__(self, rows):
        """rows of the table: (name, dtype, data). ValueError when they do not fit together,
        so that a half-written or foreign table is noticed here and not in a request."""
        raw = {name: (dtype, data) for name, dtype, data in rows}
        missing = sorted({"cards", *_DTYPES} - set(raw))
        if missing:
            raise ValueError(f"no {', '.join(missing)}")
        if not all(isinstance(data, (bytes, bytearray, memoryview))
                   for _dtype, data in raw.values()):
            raise ValueError("an array that is not bytes")
        wrong = [n for n, dtype in {"cards": "text", **_DTYPES}.items() if raw[n][0] != dtype]
        if wrong:
            raise ValueError(f"unexpected type of {', '.join(wrong)}")
        self.cards = bytes(raw["cards"][1]).decode().split("\n")
        self.flat, self.off, self.cmd, self.ci, self.idf2, self.norm, rate = (
            np.frombuffer(raw[n][1], dtype=dtype) for n, dtype in _DTYPES.items())
        self._check(rate)
        self.off = self.off.astype(np.int64)
        self.norm = self.norm.astype(np.float64)        # products of two may pass float32
        self.size = np.diff(self.off)
        self._discount = np.maximum(rate, RATE_FLOOR).astype(np.float64) ** -Q
        self._at = {cid: i for i, cid in enumerate(self.cards)}
        # Decks are sorted by colors, then commander: each commander's are one slice (_check).
        starts = np.flatnonzero(np.diff(self.cmd.astype(np.int64), prepend=-1))
        ends = np.append(starts[1:], len(self.cmd))
        self._of_commander = {self.cards[self.cmd[a]]: (int(a), int(b))
                              for a, b in zip(starts, ends)}

    def _check(self, rate) -> None:
        n, n_cards, off = len(self.cmd), len(self.cards), self.off.astype(np.int64)
        if not n or not (len(self.ci) == len(self.norm) == len(off) - 1 == n
                         and len(self.idf2) == len(rate) == n_cards == len(set(self.cards))):
            raise ValueError("arrays of different lengths")
        if off[0] != 0 or off[-1] != len(self.flat) or (np.diff(off) <= 0).any():
            raise ValueError("deck limits that do not follow each other")
        if max(self.flat.max(), self.cmd.max()) >= n_cards:
            raise ValueError("a card number without a card")
        if not all(np.isfinite(x).all() and (x >= 0).all()
                   for x in (self.idf2, rate, self.norm)):
            raise ValueError("a number that is no weight")
        # In a small corpus every deck may play all of a deck's cards: they and it weigh 0.
        weightless = np.add.reduceat(self.idf2[self.flat] > 0, off[:-1]) == 0
        if ((self.norm > 0) == weightless).any():
            raise ValueError("a deck without the weight of its cards")
        place = self.ci.astype(np.int64) * 65536 + self.cmd
        if (np.diff(place) < 0).any() or len(np.unique(place)) != len(np.unique(self.cmd)):
            raise ValueError("decks not sorted by colors and commander")
        rising = self.flat[1:] > self.flat[:-1]
        rising[off[1:-1] - 1] = True                    # from one deck to the next it may fall
        if not rising.all():
            raise ValueError("a deck's cards not sorted, or one twice")

    def __len__(self) -> int:
        return len(self.cmd)

    def cards_of(self, deck: int) -> set[str]:
        return {self.cards[i] for i in self.flat[self.off[deck]:self.off[deck + 1]]}

    def neighbors(self, given, commanders, colors: int) -> list[tuple[float, int]]:
        """[(likeness, deck)], most alike first, at most K: of the decks led by one of
        `commanders`, and, when fewer than THRESHOLD of those share a card with `given`, of
        every deck whose commander has exactly `colors` (bits of COLOR_BIT)."""
        return self._nearest(given, commanders, colors, K, THRESHOLD, 1.0)

    def core_neighbors(self, given, commanders, colors: int) -> list[tuple[float, int]]:
        """The same for `core`: at most CORE_K, of the commanders' decks and the colors'
        alike, the likeness of the commanders' own times CORE_OWN_BOOST."""
        return self._nearest(given, commanders, colors, CORE_K, None, CORE_OWN_BOOST)

    def own_decks(self, commanders) -> list[tuple[float, int]]:
        """Every deck of the commander in the form of neighbors(), each counting 1: what
        `core` and `fits` ask while there is no card to compare. Of two commanders the decks
        that play both: the corpus names one as the commander, the other is a card there."""
        ids = list(dict.fromkeys(commanders))
        out = []
        if len(ids) > 1 and not all(cid in self._at for cid in ids):
            return out                                  # one of them is in no deck at all
        for cid in ids:
            others = {self._at[c] for c in ids if c != cid}
            for deck in range(*self._of_commander.get(cid, (0, 0))):
                if not others or others <= set(
                        self.flat[self.off[deck]:self.off[deck + 1]].tolist()):
                    out.append((1.0, deck))
        return out

    def _nearest(self, given, commanders, colors: int, k: int, threshold: int | None,
                 own_boost: float) -> list[tuple[float, int]]:
        """At most `k` decks. threshold None: the colors' decks always join."""
        has = np.zeros(len(self.cards), dtype=np.int32)
        has[[self._at[c] for c in given if c in self._at]] = 1
        weight = np.where(has, self.idf2, 0.0).astype(np.float64)
        mine = float(np.sqrt(weight.sum()))
        if not mine:
            return []
        own = [self._of_commander[c] for c in dict.fromkeys(commanders)
               if c in self._of_commander]
        found = [self._alike(a, b, has, weight) for a, b in own]
        found = [(decks, dot * own_boost) for decks, dot in found]
        if threshold is None or sum(len(decks) for decks, _dot in found) < threshold:
            a, b = (int(np.searchsorted(self.ci, colors, side)) for side in ("left", "right"))
            decks, dot = self._alike(a, b, has, weight)
            others = np.ones(len(decks), dtype=bool)
            for x, y in own:
                others &= (decks < x) | (decks >= y)
            found.append((decks[others], dot[others]))
        decks = np.concatenate([d for d, _dot in found])
        likeness = np.concatenate([dot for _d, dot in found]) / (mine * self.norm[decks])
        if len(decks) > k:                              # sort only what can be among the k
            keep = likeness >= np.partition(likeness, -k)[-k]
            decks, likeness = decks[keep], likeness[keep]
        order = np.lexsort((decks, -likeness))[:k]      # a tie goes to the lower number
        return [(float(likeness[i]), int(decks[i])) for i in order]

    def _alike(self, a: int, b: int, has, weight):
        """(decks, dot products) of the decks a to b - 1 that share a telling card and are
        not too close."""
        if a >= b:
            return np.empty(0, dtype=np.int64), np.empty(0)
        cards = self.flat[self.off[a]:self.off[b]]
        starts = self.off[a:b] - self.off[a]            # no deck is empty (_check)
        dot = np.add.reduceat(weight[cards], starts)
        shared = np.add.reduceat(has[cards], starts)
        ok = np.flatnonzero((dot > 0.0) & ~self.too_close(a, b, shared))
        return ok + a, dot[ok]

    def too_close(self, a: int, b: int, shared):
        """Which of the decks a to b - 1 this deck already holds NEAR_COPY of."""
        return shared >= NEAR_COPY * self.size[a:b]

    def played_by(self, neighbors) -> dict[str, tuple[float, int]]:
        """{card id: (score, how many of the neighbors play it)}: its share (`shares`) over
        its overall play rate to the power Q, so that a card everybody plays does not win
        by that alone."""
        return {self.cards[i]: (share * float(self._discount[i]), n)
                for i, (share, n) in self._shares(neighbors).items()}

    def shares(self, neighbors) -> dict[str, tuple[float, int]]:
        """{card id: (share, how many of the neighbors play it)}: the share of the neighbors
        that play it, each counted by its likeness."""
        return {self.cards[i]: pick for i, pick in self._shares(neighbors).items()}

    def _shares(self, neighbors) -> dict[int, tuple[float, int]]:
        # Counted by numpy: a commander's own decks can be hundreds.
        likeness = np.array([one for one, _deck in neighbors], dtype=np.float64)
        cards = [self.flat[self.off[deck]:self.off[deck + 1]] for _one, deck in neighbors]
        if not cards:
            return {}
        flat = np.concatenate(cards)
        score = np.bincount(flat, np.repeat(likeness, [len(x) for x in cards]))
        count = np.bincount(flat)
        total = float(sum(likeness.tolist()))
        played = np.flatnonzero(count)
        return {i: (s / total, n) for i, s, n in zip(
            played.tolist(), score[played].tolist(), count[played].tolist())}
