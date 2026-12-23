"""Similar decks (plan F8): the real decks most like the one being built, and what they play.

An example: a Krenko deck with 60 cards. The 10 public Krenko decks that share the most
telling cards with it are looked up; 7 of them play Impact Tremors and this deck does not,
so "Fits your deck" moves Impact Tremors up and says why. Telling: a card counts by
ln(decks / decks that play it) squared, so sharing Sol Ring says little and sharing Goblin
Lackey a lot. Likeness is the cosine of the two decks under those weights.

The decks come from the table similar_deck_index (scoring/build_similar_decks.py has its
layout), which is OPTIONAL: without it, without numpy, or with DECKDOCTOR_SIMILAR_DECKS=off
the back end does what it did before this existed. suggest.recommend() mixes the result
into `fits`, and into nothing else.

The numbers below were chosen by tools/eval/similar_decks.py on the fit half of the test
decks; its docstring has the grid and the result on the other half. One rule is not the
benchmark's: which decks are too close to be of use (NEAR_COPY). The benchmark drops a deck
that shares 80% of the SMALLER of the two lists and could judge that on the finished deck.
Here the deck may have ten cards, and then that rule would drop every deck that plays eight
of them, the very decks to look at. So the share is taken of the corpus deck: one is
dropped when this deck already holds 80% of it, which is mostly the person's own published
list and has little left to suggest.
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
        if any(data is None for _dtype, data in raw.values()):
            raise ValueError("an array is NULL")
        wrong = [n for n, dtype in _DTYPES.items() if raw[n][0] != dtype]
        if wrong:
            raise ValueError(f"unexpected type of {', '.join(wrong)}")
        self.cards = bytes(raw["cards"][1]).decode().split("\n")
        self.flat, self.off, self.cmd, self.ci, self.idf2, self.norm, rate = (
            np.frombuffer(raw[n][1], dtype=dtype) for n, dtype in _DTYPES.items())
        self._check(len(rate))
        self.off = self.off.astype(np.int64)
        self.size = np.diff(self.off)
        self._discount = np.maximum(rate, RATE_FLOOR).astype(np.float64) ** -Q
        self._at = {cid: i for i, cid in enumerate(self.cards)}
        # Decks are sorted by colors, then commander: each commander's are one slice.
        starts = np.flatnonzero(np.diff(self.cmd.astype(np.int64), prepend=-1))
        ends = np.append(starts[1:], len(self.cmd))
        self._of_commander = {self.cards[self.cmd[a]]: (int(a), int(b))
                              for a, b in zip(starts, ends)}

    def _check(self, n_rate: int) -> None:
        n, n_cards, off = len(self.cmd), len(self.cards), self.off.astype(np.int64)
        if not n or not (len(self.ci) == len(self.norm) == len(off) - 1 == n
                         and len(self.idf2) == n_rate == n_cards):
            raise ValueError("arrays of different lengths")
        if off[0] != 0 or off[-1] != len(self.flat) or (np.diff(off) <= 0).any():
            raise ValueError("deck limits that do not follow each other")
        if max(self.flat.max(), self.cmd.max()) >= n_cards:
            raise ValueError("a card number without a card")
        if (np.diff(self.ci.astype(np.int64)) < 0).any():
            raise ValueError("decks not sorted by colors")

    def __len__(self) -> int:
        return len(self.cmd)

    def cards_of(self, deck: int) -> set[str]:
        return {self.cards[i] for i in self.flat[self.off[deck]:self.off[deck + 1]]}

    def neighbors(self, given, commanders, colors: int) -> list[tuple[float, int]]:
        """[(likeness, deck)], most alike first, at most K: of the decks led by one of
        `commanders`, and, when fewer than THRESHOLD of those share a card with `given`, of
        every deck whose commander has exactly `colors` (bits of COLOR_BIT)."""
        has = np.zeros(len(self.cards), dtype=np.int32)
        has[[self._at[c] for c in given if c in self._at]] = 1
        weight = np.where(has, self.idf2, 0.0).astype(np.float64)
        mine = float(np.sqrt(weight.sum()))
        if not mine:
            return []
        own = [self._of_commander[c] for c in dict.fromkeys(commanders)
               if c in self._of_commander]
        found = [self._alike(a, b, has, weight) for a, b in own]
        if sum(len(decks) for decks, _dot in found) < THRESHOLD:
            a, b = (int(np.searchsorted(self.ci, colors, side)) for side in ("left", "right"))
            decks, dot = self._alike(a, b, has, weight)
            others = np.ones(len(decks), dtype=bool)
            for x, y in own:
                others &= (decks < x) | (decks >= y)
            found.append((decks[others], dot[others]))
        decks = np.concatenate([d for d, _dot in found])
        likeness = np.concatenate([dot for _d, dot in found]) / (mine * self.norm[decks])
        if len(decks) > K:                              # sort only what can be among the K
            keep = likeness >= np.partition(likeness, -K)[-K]
            decks, likeness = decks[keep], likeness[keep]
        order = np.lexsort((decks, -likeness))[:K]      # a tie goes to the lower number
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
        """{card id: (score, how many of the neighbors play it)}: the share of the neighbors
        that play it, each counted by its likeness, over its overall play rate to the power
        Q, so that a card everybody plays does not win by that alone."""
        total = sum(likeness for likeness, _deck in neighbors)
        score: dict[int, float] = {}
        count: dict[int, int] = {}
        for likeness, deck in neighbors:
            for i in self.flat[self.off[deck]:self.off[deck + 1]].tolist():
                score[i] = score.get(i, 0.0) + likeness
                count[i] = count.get(i, 0) + 1
        return {self.cards[i]: (s / total * float(self._discount[i]), count[i])
                for i, s in score.items()}
