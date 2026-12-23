"""Similar decks: does what the most alike train decks play improve `fits`? (plan F8)

The benchmark the product's version was chosen by. The product (backend/app/similar.py,
scoring/build_similar_decks.py, built after this passed) has the same rules on packed
arrays; suggest_eval.py's `fits` and `split` run that. Here `fits` is always the list
WITHOUT similar decks, so that `fits+knn` does not count them twice.

    python tools/eval/suggest_eval.py --fold report --methods engine fits knn fits+knn
    python tools/eval/similar_decks.py record                 # fold fit, about a minute
    python tools/eval/similar_decks.py grid                   # every setting, about a minute
    python tools/eval/similar_decks.py gain LABEL ...         # the pass rule, from saved runs
    python tools/eval/similar_decks.py cost                   # seconds, memory, table size

What goes in, exactly. `knn`: the train decks most like the test deck's shown cards, by
cosine over non-land cards weighted with idf = ln(train decks / decks playing the card);
a candidate scores the likeness-weighted share of those neighbors that play it, over its
overall play rate to the power Q. Neighbors have the same commander; when fewer than
THRESHOLD do (counting those that share a card and are no near-copy), decks of the same
color identity join. `fits+knn`: (1 - w) * the `fits` score + w * that share, each divided by
the best in its list, with w = W * m / (m + SHRINK), m = how many neighbors have the same
commander; SHRINK 0 means w = W always, also when m is 0. EDHREC inclusion is not read. But a share among
decks of one commander IS a play rate for that commander, on fewer and closer decks: the
fusion brings back some of what `fits` leaves out on purpose.

Near-copies: a train deck that shares NEAR_COPY or more of the smaller of the two non-land
sets is dropped, judged on the whole test deck, hidden cards included. That is stricter than
a product could be, in the safe direction. `--near-copy 0.6` repeats it at 60%.

K, THRESHOLD, Q, W and SHRINK were chosen on --fold fit only (`grid`, 1,516 decks). Share of
non-staples found in the top 25 by the fusion, `fits` alone 0.350; each row varies one
number and keeps the others as below:

    K          3 .387   5 .391   7 .392   10 .391   15 .388   25 .385   (W .65: 50 .372, 200 .341)
    THRESHOLD  25 .389   50 .391   100 .391   200 .392            (W .65: 0 .376)
    Q          0.15 .388   0.25 .391   0.35 .391   0.5 .384       (W .65: 0 .372)
    W          0.4 .388   0.5 .389   0.6 .391   0.7 .389   0.8 .387
    SHRINK     0 .391   10 .377

The best of all 960 settings of the fusion is .3917 (K 7, THRESHOLD 200); the ones used here are .3913,
the middle of a flat top, and need the same-color decks for fewer commanders.

Result of 2026-12-22 on --fold report (1,704 decks), non-staples in the top 25, fusion minus
`fits` with a 95% interval: +0.052 [.043, .061] at the 80% near-copy rule, +0.022 [.013,
.032] at 60%, -0.015 [-.028, -.002] at 50%. It passes the rule fixed before the run (at least
+0.02 at 80%, +0.01 at 60%, not negative for commanders with 50 to 499 decks: +0.010). The
50% row says where the gain is: in decks that share half to four fifths of the list.

One small advantage over `fits`: the eval counts the 82 cards with a spell in front and a land
behind (Malakir Rebirth) as lands, so they are never hidden. `fits` still suggests them, 0.6%
of its slots; `knn` and the fusion do not. Without them `fits` finds 0.001 more (0.3489 to
0.3499 of the non-staples). A product has to decide whether they belong in its index.
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import itertools
import json
import math
import os
import pickle
import random
import resource
import sys
import time
from collections import Counter, defaultdict
from heapq import nlargest
from multiprocessing import get_context
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import evaldb  # noqa: E402
from evaldb import h, log  # noqa: E402

K = 10
THRESHOLD = 100
Q = 0.25
W = 0.6
SHRINK = 0.0
NEAR_COPY = 0.80
FITS_DEPTH = 400           # how much of `fits` the fusion reads; a card below it counts 0
RATE_FLOOR = 0.001         # Q: a card nobody played in train is not divided by zero


class Index:
    """The train decks as sets of non-land cards, by commander and by color identity."""

    def __init__(self, rows, cards, rate: dict[str, float] | None = None):
        self.cards = cards
        self.rate = [max((rate or {}).get(c, 0.0), RATE_FLOOR) for c in cards.ids]
        self.deck_ids: list[str] = []
        self.commander: list[int] = []
        self.decks: list[frozenset[int]] = []
        self.by_commander: dict[int, list[int]] = defaultdict(list)
        self.by_colors: dict[int, list[int]] = defaultdict(list)
        same = list(range(len(cards.ids)))           # one int object per card, shared by all sets
        df: Counter = Counter()
        for deck_id, commander, ids in rows:
            cmd = cards.index[commander]
            deck = frozenset(same[i] for i in (cards.index[c] for c in ids) if not cards.land[i])
            n = len(self.decks)
            self.deck_ids.append(deck_id)
            self.commander.append(cmd)
            self.decks.append(deck)
            self.by_commander[cmd].append(n)
            self.by_colors[cards.ci[cmd]].append(n)
            df.update(deck)
        total = max(1, len(self.decks))
        self.idf2 = [math.log(total / df[i]) ** 2 if df[i] else 0.0 for i in same]
        self.norm = [math.sqrt(sum(self.idf2[i] for i in d)) for d in self.decks]

    @classmethod
    def load(cls, backend, cards, test_ids: set[str], rate=None) -> "Index":
        rows = backend.query("SELECT deck_id, commander, cards FROM eval_train_decks "
                             "ORDER BY deck_id")
        assert not {r[0] for r in rows} & test_ids, "a test deck is among the train decks"
        return cls(((d, c, json.loads(raw)) for d, c, raw in rows), cards, rate)

    def _alike(self, pool, given: set[int], full: frozenset[int], near_copy: float):
        idf2, norm = self.idf2, self.norm
        mine = math.sqrt(sum(idf2[i] for i in given))
        for n in pool:
            deck = self.decks[n]
            if len(full & deck) >= near_copy * min(len(full), len(deck)):
                continue
            dot = sum(idf2[i] for i in given & deck)
            if dot > 0.0:
                yield dot / (mine * norm[n]), n

    def neighbors(self, given: set[int], full: frozenset[int], commander: int, k: int = K,
                  threshold: int = THRESHOLD, near_copy: float = NEAR_COPY
                  ) -> list[tuple[float, int]]:
        """[(likeness, deck number)], best first: `given` = the cards shown, `full` = the
        whole deck, which only decides what is a near-copy. Lands are ignored in both."""
        land = self.cards.land
        given = {i for i in given if not land[i]}
        full = frozenset(i for i in full if not land[i])
        pool = list(self._alike(self.by_commander.get(commander, ()), given, full, near_copy))
        if len(pool) < threshold:
            others = (n for n in self.by_colors.get(self.cards.ci[commander], ())
                      if self.commander[n] != commander)
            pool += self._alike(others, given, full, near_copy)
        return nlargest(k, pool, key=lambda t: (t[0], -t[1]))

    def shares(self, neighbors: list[tuple[float, int]], given: set[int], commander: int,
               q: float = 0.0) -> dict[int, float]:
        """{card: likeness-weighted share of the neighbors playing it, over rate ** q}, for
        the non-land cards outside the deck that its colors allow."""
        acc: dict[int, float] = defaultdict(float)
        total = 0.0
        for sim, n in neighbors:
            total += sim
            for i in self.decks[n]:
                acc[i] += sim
        off = ~self.cards.ci[commander]
        return {i: s / total / (self.rate[i] ** q if q else 1.0) for i, s in acc.items()
                if i not in given and i != commander and not self.cards.ci[i] & off}


def fuse(fits: list[tuple[str, float]], similar: dict[str, float], w: float
         ) -> list[tuple[str, float]]:
    """(1 - w) * fits + w * similar, each over its own best score; best first."""
    top_f = max((s for _c, s in fits), default=0.0) or 1.0
    top_s = max(similar.values(), default=0.0) or 1.0
    out = {c: (1.0 - w) * s / top_f for c, s in fits}
    for c, s in similar.items():
        out[c] = out.get(c, 0.0) + w * s / top_s
    return sorted(out.items(), key=lambda t: (-t[1], t[0]))


def _weight(ix: Index, neighbors, commander: int, w: float, shrink: float) -> float:
    m = sum(ix.commander[n] == commander for _s, n in neighbors)
    return w * m / (m + shrink) if shrink else w


# --------------------------------------------------------------- the eval's two methods
def _similar(ix: Index, commander: str, deck: list[str], full, near_copy: float):
    cmd = ix.cards.index[commander]
    given = {ix.cards.index[c] for c in deck if c in ix.cards.index}
    near = ix.neighbors(given, full, cmd, near_copy=near_copy)
    return cmd, near, {ix.cards.ids[i]: s for i, s in ix.shares(near, given, cmd, Q).items()}


def knn_list(g: dict, commander: str, deck: list[str], limit: int) -> list[str]:
    _cmd, _near, share = _similar(g["similar"], commander, deck, g["full"], g["near_copy"])
    return [c for c, _s in sorted(share.items(), key=lambda t: (-t[1], t[0]))[:limit]]


@contextlib.contextmanager
def without_similar():
    """The product's own switch, off for as long as this lasts."""
    from app.similar import SIMILAR_DECKS_ENV as name
    old = os.environ.get(name)
    os.environ[name] = "off"
    try:
        yield
    finally:
        if old is None:
            del os.environ[name]
        else:
            os.environ[name] = old


def fits_scored(store, commander: str, deck: list[str]) -> list[tuple[str, float]]:
    from app.suggest import recommend
    with without_similar():
        return [(s["card"]["id"], s["score"]) for s in
                recommend(store, commander, deck, limit=FITS_DEPTH, core_limit=0)["fits"]]


def stricter(index, g: dict):
    """The product's index with the benchmark's near-copy rule added: a deck is also dropped
    when it shares g["near_copy"] of the smaller of the two lists, judged on g["full"], the
    whole test deck with its hidden cards, while g has one. The product cannot know those
    cards; an eval that let such decks in would count copies of the answer as a success."""
    import numpy as np
    from app.similar import SimilarDecks

    class Stricter(SimilarDecks):
        def __init__(self):
            self.__dict__.update(index.__dict__)

        def too_close(self, a, b, shared):
            out = super().too_close(a, b, shared)
            if not g.get("full"):
                return out
            cards = g["cards"]
            full = [cards.ids[i] for i in g["full"] if not cards.front_land[i]]
            has = np.zeros(len(self.cards), dtype=np.int32)
            has[[self._at[c] for c in full if c in self._at]] = 1
            both = np.add.reduceat(has[self.flat[self.off[a]:self.off[b]]],
                                   self.off[a:b] - self.off[a])
            return out | (both >= g["near_copy"] * np.minimum(len(full), self.size[a:b]))

        def own_decks(self, commanders):
            own = super().own_decks(commanders)
            if not own:
                return own
            a, b = min(n for _one, n in own), max(n for _one, n in own) + 1
            close = self.too_close(a, b, np.zeros(b - a, dtype=np.int32))    # nothing shared
            return [(one, n) for one, n in own if not close[n - a]]

    return Stricter()


def fused_list(g: dict, commander: str, deck: list[str], limit: int) -> list[str]:
    ix = g["similar"]
    cmd, near, share = _similar(ix, commander, deck, g["full"], g["near_copy"])
    return [c for c, _s in fuse(fits_scored(g["store"], commander, deck), share,
                                _weight(ix, near, cmd, W, SHRINK))[:limit]]


# --------------------------------------------------------------- choosing the five numbers
OUT = Path(__file__).resolve().parent / "results" / "similar_decks"
DEPTH = 200                # neighbors kept per deck and kind: more than any K below
# The second, finer grid; the first had K up to 200, THRESHOLD 0 and Q 0.
GRID = {"k": (3, 5, 7, 10, 15, 25), "threshold": (25, 50, 100, 200), "q": (0.15, 0.25, 0.35, 0.5),
        "w": (0.4, 0.5, 0.6, 0.7, 0.8), "shrink": (0.0, 10.0)}
G: dict = {}


def _world(args):
    """suggest_eval.py's own world and the test decks of one fold."""
    import suggest_eval as se
    root = se.DATA_ROOT
    backend, testset, cards = evaldb.prepare(
        se.ROOT / "data" / "cards.json", root / "workshop" / "corpus" / "decks.sqlite",
        root / "workshop" / "corpus" / "edhrec.sqlite", args.split, Path(args.cache),
        scores_db=root / "scores.sqlite", spellbook_raw=root / "spellbook_raw.jsonl",
        workers=args.workers)
    store = se.make_store(backend, se.ROOT / "data" / "cards.json")
    rate = testset["rate"]
    want = 0 if args.fold == "fit" else 1
    decks = [d for d in testset["decks"] if h("fold", d["commander"])[0] % 2 == want]
    decks = sorted(decks, key=lambda d: h("sample", d["deck_id"]))[:args.max_decks]
    G.update(store=store, cards=cards, near_copy=args.near_copy, similar=Index.load(
        backend, cards, {d["deck_id"] for d in testset["decks"]}, rate),
        staples={c for c, r in rate.items() if r >= evaldb.STAPLE_RATE})
    return decks, testset


def _hide(d: dict) -> tuple[list[str], list[str], frozenset[int]]:
    """(hidden, shown, whole deck) as suggest_eval.eval_deck hides them."""
    import suggest_eval as se
    cards = G["cards"]
    nonland = [c for c in d["cards"] if not cards.land[cards.index[c]]]
    hidden = sorted(nonland, key=lambda c: h("hide", d["deck_id"], c))[:se.HOLDOUT]
    return (hidden, [c for c in d["cards"] if c not in set(hidden)],
            frozenset(cards.index[c] for c in d["cards"]))


def _record_deck(d: dict) -> dict:
    ix, index = G["similar"], G["cards"].index
    hidden, shown, full = _hide(d)
    cmd, given = index[d["commander"]], {index[c] for c in shown}
    same = ix.neighbors(given, full, cmd, k=DEPTH, threshold=0, near_copy=G["near_copy"])
    n_same = sum(1 for _ in ix._alike(ix.by_commander.get(cmd, ()),   # as neighbors() counts
                                      {i for i in given if not ix.cards.land[i]},
                                      frozenset(i for i in full if not ix.cards.land[i]),
                                      G["near_copy"]))
    both = same
    if n_same < max(GRID["threshold"]):
        both = ix.neighbors(given, full, cmd, k=DEPTH, threshold=10 ** 9,
                            near_copy=G["near_copy"])
    return {"cmd": cmd, "given": given, "hidden": [index[c] for c in hidden],
            "nonstaple": [c not in G["staples"] for c in hidden],
            "size": len(ix.by_commander.get(cmd, ())), "n_same": n_same, "same": same,
            "both": both, "fits": [(index[c], s) for c, s in
                                   fits_scored(G["store"], d["commander"], shown)]}


def cmd_record(args) -> None:
    decks, testset = _world(args)
    t0 = time.time()
    with get_context("fork").Pool(args.workers) as pool:
        recs = pool.map(_record_deck, decks, chunksize=4)
    OUT.mkdir(parents=True, exist_ok=True)
    with gzip.open(OUT / f"{args.fold}.pkl.gz", "wb", compresslevel=1) as fh:
        pickle.dump({"testset": testset["id"], "near_copy": args.near_copy, "decks": recs}, fh)
    log(f"recorded {len(recs):,} decks in {time.time() - t0:.0f}s")


def _score_setting(setting: tuple) -> list[dict]:
    """Every fusion of one (k, threshold, q): non-staples found in the top 25."""
    k, threshold, q = setting
    ix, recs = G["similar"], G["recs"]
    combos = [(w, s) for w in GRID["w"] for s in GRID["shrink"]]
    found: dict = {c: Counter() for c in [*combos, "knn", "fits"]}
    for r in recs:
        near = (r["same"] if r["n_same"] >= threshold else r["both"])[:k]
        share = ix.shares(near, r["given"], r["cmd"], q)
        wanted = {c: ns for c, ns in zip(r["hidden"], r["nonstaple"])}
        mid = 50 <= r["size"] < 500
        lists = {"knn": nlargest(25, share, key=lambda i: (share[i], -i)),
                 "fits": [i for i, _s in r["fits"][:25]]}
        for w, s in combos:
            lists[(w, s)] = [i for i, _v in fuse(
                r["fits"], share, _weight(ix, near, r["cmd"], w, s))[:25]]
        for name, top in lists.items():
            got = [i for i in top if i in wanted]
            found[name].update(all=len(got), nonstaple=sum(wanted[i] for i in got),
                               mid=mid * sum(wanted[i] for i in got))
    n = Counter(all=sum(len(r["hidden"]) for r in recs),
                nonstaple=sum(sum(r["nonstaple"]) for r in recs),
                mid=sum(sum(r["nonstaple"]) for r in recs if 50 <= r["size"] < 500))
    return [{"k": k, "threshold": threshold, "q": q, "list": name,
             **{m: round(c[m] / max(1, n[m]), 4) for m in ("nonstaple", "all", "mid")}}
            for name, c in found.items()]


def cmd_grid(args) -> None:
    _world(args)
    with gzip.open(OUT / f"{args.fold}.pkl.gz", "rb") as fh:
        G["recs"] = pickle.load(fh)["decks"]
    t0 = time.time()
    settings = list(itertools.product(GRID["k"], GRID["threshold"], GRID["q"]))
    with get_context("fork").Pool(args.workers) as pool:
        rows = [r for chunk in pool.imap_unordered(_score_setting, settings) for r in chunk]
    rows.sort(key=lambda r: (-r["nonstaple"], str(r)))
    (OUT / f"grid-{args.fold}.json").write_text(json.dumps(rows, indent=0), encoding="utf-8")
    log(f"{len(rows):,} rows from {len(G['recs']):,} decks in {time.time() - t0:.0f}s")
    print("| k | threshold | Q | list (W, SHRINK) | Non-staples | All | Non-staples, size 50-499 |")
    print("| --- | --- | --- | --- | --- | --- | --- |")
    fits = next(r for r in rows if r["list"] == "fits")
    for r in [*rows[:12], next(r for r in rows if r["list"] == "knn"), fits]:
        print(f"| {r['k']} | {r['threshold']} | {r['q']} | {r['list']} | {r['nonstaple']:.4f} | "
              f"{r['all']:.4f} | {r['mid']:.4f} |")


def paired_gain(per_deck: dict, new: str, old: str, keep) -> tuple | None:
    """(share the `old` list finds in its top 25, share `new` finds, 95% interval of the
    difference) over the hidden cards with keep(commander, card), of one saved run; None
    without such a card. The interval resamples whole commanders, as suggest_eval.py does."""
    import suggest_eval as se
    cells: dict = defaultdict(lambda: [0, 0, 0])
    for rec in per_deck.values():
        for card, a, b in zip(rec["h"], rec["r"][old], rec["r"][new]):
            if keep(rec["c"], card):
                cell = cells[rec["c"]]
                cell[0] += 0 < a <= se.TOP
                cell[1] += 0 < b <= se.TOP
                cell[2] += 1
    n = sum(c[2] for c in cells.values())
    if not n:
        return None
    rng, keys, diffs = random.Random(se.BOOT_SEED), list(cells), []
    for _ in range(se.BOOT):
        pick = [cells[k] for k in rng.choices(keys, k=len(keys))]
        diffs.append(sum(c[1] - c[0] for c in pick) / sum(c[2] for c in pick))
    diffs.sort()
    before, after = (sum(c[i] for c in cells.values()) / n for i in (0, 1))
    return (before, after, diffs[int(0.025 * se.BOOT)], diffs[int(0.975 * se.BOOT) - 1])


def cmd_gain(args) -> None:
    """The pass rule's numbers from saved runs of suggest_eval.py."""
    import suggest_eval as se
    cards = evaldb.Cards(se.ROOT / "data" / "cards.json")
    print("| Run | List | Hidden cards | `fits` | List | Gain [95%] |\n" + "| --- " * 6 + "|")
    for label in args.labels:
        run = json.loads((se.RESULTS / f"{label}.json").read_text(encoding="utf-8"))
        part = run["meta"]["parts"][0].replace("corpus-", "testset-").replace(".sqlite", ".json")
        testset = json.loads((Path(args.cache) / part).read_text(encoding="utf-8"))
        size, rate = testset["commander_train_decks"], testset["rate"]
        plain = {c for c in cards.ids if rate.get(c, 0.0) < evaldb.STAPLE_RATE}
        groups = {"all": lambda c, x: True, "non-staples": lambda c, x: x in plain,
                  "non-staples, size 500+": lambda c, x: x in plain and size.get(c, 0) >= 500,
                  "non-staples, size 50-499":
                      lambda c, x: x in plain and 50 <= size.get(c, 0) < 500,
                  "non-staples, size under 50": lambda c, x: x in plain and size.get(c, 0) < 50}
        for new in ("knn", "fits+knn"):
            for name, keep in groups.items():
                got = paired_gain(run["per_deck"], new, "fits", keep)
                if got:
                    a, b, low, high = got
                    print(f"| {label} | {new} | {name} | {a:.4f} | {b:.4f} | {b - a:+.4f} "
                          f"[{low:+.4f}, {high:+.4f}] |")


def _cost_deck(d: dict) -> float:
    _hidden, shown, full = _hide(d)
    t0 = time.perf_counter()
    knn_list({**G, "full": full}, d["commander"], shown, 200)
    return time.perf_counter() - t0


def cmd_cost(args) -> None:
    decks, _testset = _world(args)
    with get_context("fork").Pool(args.workers) as pool:
        secs = pool.map(_cost_deck, decks, chunksize=4)
    ix = G["similar"]
    rows = sum(len(json.dumps([ix.cards.ids[i] for i in d])) for d in ix.decks)
    print(json.dumps({
        "decks_timed": len(secs), "train_decks": len(ix.decks),
        "knn_seconds_per_1000_decks_one_process": round(1000 * sum(secs) / len(secs), 1),
        "knn_ms_median": round(1000 * sorted(secs)[len(secs) // 2], 1),
        "knn_ms_max": round(1000 * max(secs), 1),
        "worker_peak_rss_mb_shared_pages_included": round(
            resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024),
        "main_peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024),
        "nonland_ids_as_json_mb": round(rows / 2 ** 20)}, indent=1))


def main(argv=None) -> int:
    import suggest_eval as se
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=("record", "grid", "cost", "gain"))
    ap.add_argument("labels", nargs="*", help="gain: saved runs of suggest_eval.py")
    ap.add_argument("--fold", choices=("fit", "report"), default="fit")
    ap.add_argument("--near-copy", type=float, default=NEAR_COPY)
    ap.add_argument("--max-decks", type=int, default=10 ** 9)
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--split", default="2026-11-28")
    ap.add_argument("--cache", default=str(se.os.environ.get(
        "DECKDOCTOR_EVAL_CACHE", str(Path.home() / ".cache" / "deckdoctor-eval"))))
    args = ap.parse_args(argv)
    {"record": cmd_record, "grid": cmd_grid, "cost": cmd_cost, "gain": cmd_gain}[args.command](args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
