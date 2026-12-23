"""Fit the weights of the `fits` list (app/suggest.py FITS_WEIGHTS, FITS_POP_POWER; plan F7).

    python tools/eval/fit_two_lists.py record --fold fit       # once, about a minute
    python tools/eval/fit_two_lists.py grid --fold fit         # every grid setting, minutes
    python tools/eval/fit_two_lists.py score --fold report --setting 0.5,0.3,0.2,0

One eval run takes minutes, so the grid is not searched with tools/eval/suggest_eval.py.
`record` builds the eval's own world (same date split, train-only tables and product
Store as suggest_eval.py, same --fold halves, same hidden cards) and keeps, for every
test deck, the signals app.suggest._signals gives each candidate of `fits`: commander
synergy, co-occurrence sum, text-pair sum, engine and combo bonus, corpus frequency.
`grid` and `score` then rank `fits` for any setting from that file, with the product's own
_rank_with_cap (combo cap included), and report what suggest_eval.py would for the
adapters `fits` and `split`, and for `beside`: the first 25 of fits without the core cards
a user sees, which it never repeats (a screen shows fewer than 25). `grid` picks by `fits` non-staple recall at 25.
Confirm a winner with one real suggest_eval.py --no-similar run per fold: the similar decks
(app/similar.py) are mixed in after these weights and are not part of this file. When the
weights change, tools/eval/similar_decks.py's grid has to run again too.

A setting is c,e,s,p: the shares of co-occurrence, commander synergy (EDHREC) and text
pairs in the 0.90 the three share (the combo/engine bonus keeps its 0.10, as in WEIGHTS),
and the power p of the popularity discount, cooc / (freq / top) ** p. Candidates are
pruned to the union of the KEEP best by each signal (and every bonus card); `check`
measures how often that pruning changes a top 25 against the full candidate list.
"""

from __future__ import annotations

import argparse
import gzip
import itertools
import os
import pickle
import sys
import time
from heapq import nlargest
from multiprocessing import get_context
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import evaldb  # noqa: E402
import suggest_eval as se  # noqa: E402
from evaldb import h, log  # noqa: E402

OUT = se.RESULTS / "fit_two_lists"
CORE_SHOWN = 12           # core cards a user sees beside fits (suggest_eval's `split`)
KEEP = 200                # per signal, candidates kept for the offline ranking
BONUS_SHARE = 0.10        # FITS_WEIGHTS["engine"]: the bonus keeps WEIGHTS' share
SPREAD = 1.0 - BONUS_SHARE
STEP = 0.1                # grid step of the shares c, e, s (which sum to 1)
POWERS = (-0.5, -0.25, 0.0, 0.25, 0.5)
G: dict = {}


# --------------------------------------------------------------------------- record
def _world(args):
    scores = Path(args.scores) if Path(args.scores).exists() else None
    raw = Path(args.spellbook_raw) if Path(args.spellbook_raw).exists() else None
    backend, testset, cards = evaldb.prepare(
        Path(args.cards), Path(args.decks), Path(args.edhrec), args.split, Path(args.cache),
        scores_db=scores, spellbook_raw=raw, workers=args.workers)
    store = se.make_store(backend, Path(args.cards))
    rate = testset["rate"]
    staples = {c for c, r in rate.items() if r >= evaldb.STAPLE_RATE
               and c in cards.index and not cards.land[cards.index[c]]}
    decks = testset["decks"]
    if args.fold:                         # suggest_eval.py's commander-disjoint halves
        want = 0 if args.fold == "fit" else 1
        decks = [d for d in decks if h("fold", d["commander"])[0] % 2 == want]
    return store, cards, staples, decks, testset


def record_deck(d: dict) -> dict:
    """One test deck: hidden cards as suggest_eval.eval_deck hides them, the core cards
    recommend() shows first, and every `fits` candidate's signals (pruned)."""
    from app import suggest
    store, cards = G["store"], G["cards"]
    cmd, ids = d["commander"], d["cards"]
    nonland = [c for c in ids if not cards.land[cards.index[c]]]
    hidden = sorted(nonland, key=lambda c: h("hide", d["deck_id"], c))[:se.HOLDOUT]
    hidden_set = set(hidden)
    given = [c for c in ids if c not in hidden_set]
    sig = suggest._signals(store, cmd, given)
    deck_set, ci, n, acc = sig["deck_set"], sig["ci"], sig["n"], sig["acc"]
    freq = store._deck_freq                                   # noqa: SLF001
    rows, core = [], []
    for cid, a in acc.items():
        if cid in deck_set:
            continue
        card = store._cards.get(cid)                          # noqa: SLF001
        if card is None or not suggest._suggestable(card, ci) or suggest._front_is_land(card):
            continue
        if sig["edh"] and a["inc"] > 0.0:
            core.append((a["inc"], cid))
        rows.append((cid, a["edh"], a["cooc"], a["struct"], a["engine"], a["combo"],
                     freq.get(cid, 0)))
    core.sort(key=lambda t: (-t[0], -freq.get(t[1], 0), t[1]))
    core_ids = [cid for _inc, cid in core]
    if not sig["edh"]:              # no page: recommend's core is the color staples
        core_ids = [cid for _s, cid, _a in suggest._staple_fill(
            store, ci, deck_set, CORE_SHOWN, suggest.STAPLE_SCORE,
            keep=lambda c: not suggest._front_is_land(c))]
    keep = _prune(rows, n, G["top_freq"]) if G["prune"] else rows
    return {"deck_id": d["deck_id"], "commander": cmd, "n": n, "page": bool(sig["edh"]),
            "hidden": hidden, "staple": [c in G["staples"] for c in hidden],
            "core": core_ids[:max(se.TOP, CORE_SHOWN)], "rows": keep}


def _prune(rows: list, n: int, top: int) -> list:
    """The KEEP best by each signal, by the popularity-discounted co-occurrence of every
    power in POWERS, and every card with an engine or combo bonus."""
    from app.suggest import pop_discount
    keys = [lambda r: r[1], lambda r: r[3], lambda r: r[2]]
    keys += [lambda r, p=p: r[2] * pop_discount(r[6], top, p) for p in POWERS if p]
    keep = {r[0]: r for r in rows if r[4] > 0.0 or r[5] > 0.0}
    for key in keys:
        for r in nlargest(KEEP, rows, key=key):
            keep[r[0]] = r
    return list(keep.values())


def cmd_record(args) -> None:
    t0 = time.time()
    with_contextlib_nice()
    store, cards, staples, decks, testset = _world(args)
    if args.max_decks:
        decks = sorted(decks, key=lambda d: h("sample", d["deck_id"]))[:args.max_decks]
    staples_rows = getattr(store, "_staples", None) or []
    G.update(store=store, cards=cards, staples=staples, prune=not args.full,
             top_freq=staples_rows[0][1] if staples_rows else 0)
    log(f"recording {len(decks):,} test decks with {args.workers} workers")
    if args.workers > 1:
        with get_context("fork").Pool(args.workers) as pool:
            recs = pool.map(record_deck, decks, chunksize=8)
    else:
        recs = [record_deck(d) for d in decks]
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"{args.fold or 'all'}{'-full' if args.full else ''}.pkl.gz"
    meta = {"fold": args.fold, "testset": testset["id"], "decks": len(recs),
            "git": se.git_rev(), "top_freq": G["top_freq"], "keep": None if args.full else KEEP}
    with gzip.open(path, "wb") as fh:
        pickle.dump({"meta": meta, "decks": recs}, fh, protocol=pickle.HIGHEST_PROTOCOL)
    log(f"saved {path} ({sum(len(r['rows']) for r in recs):,} candidate rows, "
        f"{time.time() - t0:.0f}s)")


def with_contextlib_nice() -> None:
    try:
        os.nice(10)                                       # leave the machine responsive
    except OSError:
        pass


# --------------------------------------------------------------------------- score
def load(fold: str, full: bool = False) -> dict:
    with gzip.open(OUT / f"{fold}{'-full' if full else ''}.pkl.gz", "rb") as fh:
        return pickle.load(fh)


def fits_list(rec: dict, setting: tuple, top_freq: int, limit: int,
              shown: set[str]) -> list[str]:
    """`fits` as recommend() ranks it for this setting, without the cards in `shown`."""
    from app.suggest import _rank_with_cap, pop_discount
    c, e, s, p = setting
    w_edh = e * SPREAD if rec["page"] else 0.0
    w_cooc, w_struct = c * SPREAD, s * SPREAD
    total = w_edh + w_cooc + w_struct + BONUS_SHARE
    n = rec["n"]
    stub = {"combo": 0.0, "combo_with": None}
    rows = []
    for cid, edh, cooc, struct, engine, combo, freq in rec["rows"]:
        if cid in shown:
            continue
        terms = (w_edh * edh + w_cooc * cooc / n * pop_discount(freq, top_freq, p)
                 + w_struct * struct / n)
        score = (terms + BONUS_SHARE * max(engine, combo)) / total
        if score > 0.0:
            rows.append((score, cid, stub, (terms + BONUS_SHARE * engine) / total))
    return [cid for _s, cid, _a in _rank_with_cap(rows, limit)]


def measure(data: dict, setting: tuple) -> dict:
    """Recall at 25 as suggest_eval.py counts it, for its adapters `fits` (ranked on its
    own) and `split` (the CORE_SHOWN core cards, then fits without them), and for
    `beside`: the top 25 of fits without those core cards."""
    top_freq = data["meta"]["top_freq"]
    count = {f"{m}|{sub}": [0, 0] for m in ("fits", "split", "beside")
             for sub in ("all", "nonstaple", "staple")}
    for rec in data["decks"]:
        core = rec["core"][:CORE_SHOWN]
        beside = fits_list(rec, setting, top_freq, se.TOP, set(core))
        lists = {"fits": set(fits_list(rec, setting, top_freq, se.TOP, set())),
                 "split": set(core + beside[:se.TOP - len(core)]),
                 "beside": set(beside)}
        for card, staple in zip(rec["hidden"], rec["staple"]):
            sub = "staple" if staple else "nonstaple"
            for name, found in lists.items():
                for k in (f"{name}|all", f"{name}|{sub}"):
                    count[k][0] += card in found
                    count[k][1] += 1
    return {k: round(a / b, 4) if b else None for k, (a, b) in count.items()}


def grid() -> list[tuple]:
    k = round(1 / STEP)
    shares = [(i / k, j / k, (k - i - j) / k) for i in range(k + 1) for j in range(k + 1 - i)]
    return [(c, e, s, p) for (c, e, s), p in itertools.product(shares, POWERS)]


def _measure_one(setting: tuple) -> tuple:
    return setting, measure(G["data"], setting)


def cmd_grid(args) -> None:
    with_contextlib_nice()
    G["data"] = load(args.fold)
    settings = grid()
    log(f"{len(settings)} settings on {G['data']['meta']['decks']:,} decks "
        f"({args.fold}, recorded at {G['data']['meta']['git']})")
    t0 = time.time()
    with get_context("fork").Pool(args.workers) as pool:
        results = pool.map(_measure_one, settings, chunksize=4)
    # the pick: `fits` non-staple recall at 25 (plan F7); ties to the better `split`
    results.sort(key=lambda t: (-t[1]["fits|nonstaple"], -t[1]["split|all"], t[0]))
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"grid-{args.fold}.tsv"
    head = ["c", "e", "s", "p", "fits|nonstaple", "fits|all", "fits|staple", "split|all",
            "split|nonstaple", "split|staple", "beside|nonstaple", "beside|all"]
    with path.open("w", encoding="utf-8") as fh:
        fh.write("\t".join(head) + "\n")
        for setting, m in results:
            fh.write("\t".join([f"{x:g}" for x in setting] + [str(m[k]) for k in head[4:]])
                     + "\n")
    log(f"saved {path} ({time.time() - t0:.0f}s)")
    print("\t".join(head))
    for setting, m in results[:args.show]:
        print("\t".join([f"{x:g}" for x in setting] + [str(m[k]) for k in head[4:]]))


def cmd_score(args) -> None:
    data = load(args.fold)
    for text in args.setting:
        setting = tuple(float(x) for x in text.split(","))
        print(args.fold, text, measure(data, setting))


def cmd_check(args) -> None:
    """How often the pruning changes a top 25: the pruned file against an unpruned one
    (`record --full --max-decks N`), on the same decks, for every grid setting, with the
    core cards left out (`split`, `beside`) and with none left out (`fits`)."""
    full = load(args.fold, full=True)
    pruned = {r["deck_id"]: r for r in load(args.fold)["decks"]}
    top_freq = full["meta"]["top_freq"]
    differ = total = 0
    for rec in full["decks"]:
        small = pruned[rec["deck_id"]]
        for shown, setting in itertools.product((set(), set(rec["core"][:CORE_SHOWN])), grid()):
            total += 1
            differ += (fits_list(rec, setting, top_freq, se.TOP, shown)
                       != fits_list(small, setting, top_freq, se.TOP, shown))
    print(f"pruned top 25 differs in {differ} of {total} (deck, core shown or not, setting) lists")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record")
    rec.add_argument("--fold", choices=("fit", "report"))
    rec.add_argument("--full", action="store_true", help="keep every candidate (for check)")
    rec.add_argument("--max-decks", type=int)
    for flag, default in (("--split", "2026-11-28"),
                          ("--decks", se.DATA_ROOT / "workshop" / "corpus" / "decks.sqlite"),
                          ("--edhrec", se.DATA_ROOT / "workshop" / "corpus" / "edhrec.sqlite"),
                          ("--cards", se.ROOT / "data" / "cards.json"),
                          ("--scores", se.DATA_ROOT / "scores.sqlite"),
                          ("--spellbook-raw", se.DATA_ROOT / "spellbook_raw.jsonl"),
                          ("--cache", os.environ.get("DECKDOCTOR_EVAL_CACHE", str(
                              Path.home() / ".cache" / "deckdoctor-eval")))):
        rec.add_argument(flag, default=str(default))
    for p in (sub.add_parser("grid"), sub.add_parser("score"), sub.add_parser("check")):
        p.add_argument("--fold", choices=("fit", "report"), required=True)
    sub.choices["grid"].add_argument("--show", type=int, default=15)
    sub.choices["score"].add_argument("--setting", nargs="+", required=True,
                                      help="c,e,s,p (shares of co-occurrence, synergy, "
                                           "text pairs; popularity power)")
    for p in (rec, sub.choices["grid"]):
        p.add_argument("--workers", type=int, default=max(1, min(10, (os.cpu_count() or 2) - 2)))
    args = ap.parse_args(argv)
    {"record": cmd_record, "grid": cmd_grid, "score": cmd_score, "check": cmd_check}[args.cmd](args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
