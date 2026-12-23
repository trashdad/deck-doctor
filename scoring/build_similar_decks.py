"""Build similar_deck_index: the real decks the back end compares a deck with (plan F8).

"Fits your deck" looks up the public decks that share the most telling cards with the deck
being built, and suggests what they play (backend/app/similar.py). This step writes those
decks as a few packed arrays into one small table, which tools/load_to_postgres.py copies
like every other table. Core shows them too for a commander without an EDHREC page. The table
is optional: without it both do without.

Kept: decks with a known commander, at least MIN_DISTINCT different cards that are no basic
lands, at most MAX_OFF_COLOR cards outside the commander's colors, any card that is no land,
no exact copy of a deck already kept. These are the rules of the benchmark (tools/eval/evaldb.py quality_problem),
and test_similar_decks.py holds the two together. The commander is not one of the cards.
Lands are left out; as in "Fits your deck", a card is a land when its FRONT face is one, so
a spell with a land on its back stays in. (The benchmark left those 82 cards out.)

One row per array: (name, dtype, data), little-endian. n decks, c cards:

    cards   text  the c card ids, one a line, sorted; every number below is a place in it
    flat    <u2   the cards of deck 0, then of deck 1, ...
    off     <u4   n + 1 places in `flat`: deck i is flat[off[i]:off[i + 1]]
    cmd     <u2   each deck's commander
    ci      u1    its colors, W 1, U 2, B 4, R 8, G 16. Decks are sorted by ci, then cmd,
                  then deck id, so one commander's and one identity's decks are one slice
    idf2    <f4   per card: ln(n / decks playing it) squared, how telling the card is
    norm    <f4   per deck: root of the sum of its cards' idf2
    rate    <f4   per card: of the decks whose colors allow it, the share that play it, over
                  every deck with a known commander, kept or not

Run it after build_cooccurrence.py (it reads only the `cards` table of --scores):

    python scoring/build_similar_decks.py --scores data/scores.sqlite --decks data/decks.sqlite
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from itertools import groupby
from operator import itemgetter
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cooccurrence.corpus import name_map_from_rows, norm  # noqa: E402

TABLE = "similar_deck_index"
MIN_DISTINCT = 60
MAX_OFF_COLOR = 3
MAX_CARDS = 1 << 16          # a card number is two bytes
COLOR_BIT = {"W": 1, "U": 2, "B": 4, "R": 8, "G": 16}


class Cards:
    """The card file as lists, in the order of the card ids."""

    def __init__(self, rows):
        """rows: (id, name, type line, color identity as a list of letters)."""
        rows = sorted(rows, key=itemgetter(0))
        self.ids = [r[0] for r in rows]
        self.index = {cid: i for i, cid in enumerate(self.ids)}
        self.colors = [sum(COLOR_BIT.get(x, 0) for x in r[3] or ()) for r in rows]
        self.land = [front_is_land(r[2] or "") for r in rows]
        self.basic = ["Basic" in (r[2] or "") for r in rows]
        self._by_name = {n: self.index[cid] for n, cid in
                         name_map_from_rows((r[0], r[1]) for r in rows).items()}
        self._seen: dict[str, int | None] = {}

    @classmethod
    def from_scores(cls, scores_db: str) -> "Cards":
        con = _read_only(scores_db)
        try:
            return cls([(i, n, t, json.loads(ci or "[]")) for i, n, t, ci in con.execute(
                "SELECT id, name, type_line, color_identity FROM cards")])
        finally:
            con.close()

    def find(self, name: str | None) -> int | None:
        """The card a decklist names, by the co-occurrence step's rule; None if unknown."""
        if name not in self._seen:                     # some 30,000 names, millions of rows
            self._seen[name] = self._by_name.get(norm(name)) if name else None
        return self._seen[name]


def front_is_land(type_line: str) -> bool:
    """As backend/app/suggest.py _front_is_land: "Sorcery // Land" is no land."""
    return "Land" in type_line.split(" // ", 1)[0].partition("—")[0].split()


def _read_only(path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def read_decks(decks_db: str, cards: Cards):
    """(deck id, commander or None, set of its other cards), by deck id; unknown names are
    dropped."""
    con = _read_only(decks_db)
    try:
        commander = dict(con.execute("SELECT deck_id, commander FROM decks"))
        rows = con.execute("SELECT deck_id, card_name FROM deck_cards ORDER BY deck_id")
        for deck_id, group in groupby(rows, key=itemgetter(0)):
            cmd = cards.find(commander.get(deck_id))
            yield deck_id, cmd, {i for i in (cards.find(n) for _d, n in group)
                                 if i is not None and i != cmd}
    finally:
        con.close()


def problem(cards: Cards, cmd: int, deck: set[int]) -> str | None:
    """Why this deck is no complete list in its commander's colors, or None."""
    if sum(not cards.basic[i] for i in deck) < MIN_DISTINCT:
        return "under_60_cards"
    if sum(1 for i in deck if cards.colors[i] & ~cards.colors[cmd]) > MAX_OFF_COLOR:
        return "off_color"
    if all(cards.land[i] for i in deck):
        return "no_nonland_card"
    return None


def choose(decks, cards: Cards) -> tuple[list[tuple[int, list[int]]], np.ndarray, Counter]:
    """([(commander, non-land cards)] of the kept decks, the play rate of every card,
    {reason: decks dropped})."""
    kept, seen, dropped = [], set(), Counter()
    count = np.zeros((32, len(cards.ids)), dtype=np.int64)        # by the commander's colors
    decks_of = np.zeros(32, dtype=np.int64)
    for _deck_id, cmd, deck in decks:
        if cmd is None:
            dropped["commander_unknown"] += 1
            continue
        ids = np.fromiter(sorted(deck), dtype=np.int32, count=len(deck))
        decks_of[cards.colors[cmd]] += 1
        count[cards.colors[cmd], ids] += 1
        count[cards.colors[cmd], cmd] += 1
        why = problem(cards, cmd, deck)
        same = (cmd, ids.tobytes())
        if why is None and same in seen:
            why = "exact_duplicate"
        if why is not None:
            dropped[why] += 1
            continue
        seen.add(same)
        kept.append((cmd, [i for i in ids.tolist() if not cards.land[i]]))
    return kept, _play_rate(count, decks_of, np.array(cards.colors, dtype=np.int64)), dropped


def _play_rate(count: np.ndarray, decks_of: np.ndarray, colors: np.ndarray) -> np.ndarray:
    played, could = np.zeros(count.shape[1]), np.zeros(count.shape[1])
    for mask in range(32):
        allowed = (colors & ~mask) == 0
        played[allowed] += count[mask, allowed]
        could[allowed] += decks_of[mask]
    return np.divide(played, could, out=np.zeros_like(played), where=could > 0)


def index_arrays(kept: list[tuple[int, list[int]]], cards: Cards, rate) -> dict:
    """The arrays of the module docstring. `kept`: (commander, its non-land cards), in the
    order of the deck ids; `rate`: the play rate of every card of `cards`."""
    used = sorted({i for _cmd, deck in kept for i in deck} | {cmd for cmd, _deck in kept})
    if len(used) > MAX_CARDS:
        raise SystemExit(f"{len(used):,} different cards; the index can number {MAX_CARDS:,}")
    place = np.zeros(len(cards.ids), dtype="<u2")
    place[used] = np.arange(len(used))
    kept = sorted(kept, key=lambda d: (cards.colors[d[0]], d[0]))     # stable: by deck id last
    off = np.zeros(len(kept) + 1, dtype="<u4")
    off[1:] = np.cumsum([len(deck) for _cmd, deck in kept])
    flat = place[np.fromiter((i for _cmd, deck in kept for i in deck), dtype=np.int64,
                             count=int(off[-1]))]
    playing = np.bincount(flat, minlength=len(used))
    idf2 = np.where(playing > 0, np.log(len(kept) / np.maximum(playing, 1)) ** 2, 0.0)
    return {
        "cards": [cards.ids[i] for i in used],
        "flat": flat, "off": off,
        "cmd": place[[cmd for cmd, _deck in kept]],
        "ci": np.array([cards.colors[cmd] for cmd, _deck in kept], dtype="u1"),
        "idf2": idf2.astype("<f4"),
        "norm": np.sqrt(np.add.reduceat(idf2[flat], off[:-1].astype(np.int64))).astype("<f4"),
        "rate": np.asarray(rate, dtype=np.float64)[used].astype("<f4"),
    }


def write_table(con: sqlite3.Connection, arrays: dict) -> None:
    """Replace the table in one transaction: a reader sees the old one or the new one."""
    rows = [(name, "text", "\n".join(a).encode()) if name == "cards"
            else (name, a.dtype.str.lstrip("|"), a.tobytes()) for name, a in arrays.items()]
    con.commit()
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute(f"DROP TABLE IF EXISTS {TABLE}")
        con.execute(f"CREATE TABLE {TABLE} (name TEXT PRIMARY KEY, dtype TEXT, data BLOB)")
        con.executemany(f"INSERT INTO {TABLE} VALUES (?,?,?)", rows)
        con.commit()
    except BaseException:
        con.rollback()
        raise


def build(scores_db: str, decks_db: str) -> dict:
    cards = Cards.from_scores(scores_db)
    kept, rate, dropped = choose(read_decks(decks_db, cards), cards)
    if not kept:
        raise SystemExit(f"no deck of {decks_db} passes the filter ({dict(dropped)}); "
                         f"{TABLE} is left as it was")
    arrays = index_arrays(kept, cards, rate)
    con = sqlite3.connect(scores_db)
    try:
        write_table(con, arrays)
    finally:
        con.close()
    return {"decks": len(kept), "cards": len(arrays["cards"]), "dropped": dict(dropped),
            "commanders": len(np.unique(arrays["cmd"])),
            "bytes": sum(a.nbytes for name, a in arrays.items() if name != "cards")}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    p.add_argument("--scores", default="data/scores.sqlite",
                   help="card names, types and colors are read here; the table is written here")
    p.add_argument("--decks", default="data/decks.sqlite")
    a = p.parse_args()
    s = build(a.scores, a.decks)
    dropped = ", ".join(f"{k} {n:,}" for k, n in sorted(s["dropped"].items())) or "none"
    print(f"similar decks: {s['decks']:,} decks of {s['commanders']:,} commanders | "
          f"{s['cards']:,} cards | {s['bytes'] / 2 ** 20:.1f} MB | dropped: {dropped}")


if __name__ == "__main__":
    main()
