"""Offline test for card suggestions: the measure every engine change reports.

    python tools/eval/suggest_eval.py --label baseline
    python tools/eval/suggest_eval.py --label my-change --compare baseline

What it does (design: docs/plans/2026-12-22-suggest-fixes.md, section 2):

  * splits the dated corpus by fetch date: decks in hand before --split are TRAIN, decks
    with a real date on or after it are TEST (never a random split);
  * rebuilds every deck-derived table from the train side only (tools/eval/evaldb.py) and
    runs the product's own `app.store.Store` + `app.suggest.recommend` on top of it;
  * hides 10 non-land cards from each test deck and asks for 25, then reports how many
    hidden cards came back, beside two baselines (corpus popularity, the commander's
    EDHREC inclusion alone), split into staples / non-staples / new cards, by commander
    size and by EDHREC page state;
  * repeats with a harder partial deck (commander, lands, and the 30 most-played of its
    cards known), because random hiding flatters every method;
  * repeats with nothing known but the commander: how many cards of the real deck, lands
    apart, are among the first 25 shown (the measure for an empty deck, fixed on 2026-12-23
    before any result was looked at);
  * reports what the lists are made of: lands, staples, slots that would raise the deck's
    bracket floor, slots that complete a two-card combo.

It never touches Postgres or the network. One known leak cannot be removed locally:
EDHREC's own numbers were computed by EDHREC from public decks that include the test
decks. Every table therefore shows the inclusion-only baseline next to the engine.

To score a second list (for example a split into "core" and "fits your deck"), add an
adapter to METHODS; nothing else changes.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import random
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from multiprocessing import get_context
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import evaldb  # noqa: E402
import similar_decks  # noqa: E402
from evaldb import ROOT, h, log  # noqa: E402

HOLDOUT = 10
TOP = 25
DEEP = 200                 # list depth asked of every method (ranks beyond it count as misses)
KNOWN = 30                 # partial-deck scheme: non-land cards the method is shown
BOOT = 1000
BOOT_SEED = 20261222
RESULTS = Path(__file__).resolve().parent / "results" / "suggest_eval"
DATA_ROOT = Path(os.environ.get("DECKDOCTOR_EVAL_DATA_ROOT", ROOT / "data"))
G: dict = {}


# --------------------------------------------------------------------------- methods
def engine_list(store, commander: str, deck: list[str], limit: int) -> list[str]:
    """The shipped suggestion list, best first."""
    from app.suggest import recommend
    return [s["card"]["id"] for s in recommend(store, commander, deck, limit=limit)["suggestions"]]


def seen(store, commander: str, deck: list[str], limit: int) -> dict:
    """recommend() with as many core cards as a user sees in a list of TOP, however long
    `limit` is: 12, or 6 when core has nothing but generic staples."""
    from app.suggest import core_length, recommend
    res = recommend(store, commander, deck, limit=limit, core_limit=core_length(TOP, False))
    if res["core_source"] == "color_staple":
        res = recommend(store, commander, deck, limit=limit, core_limit=core_length(TOP, True))
    return res


def core_list(store, commander: str, deck: list[str], limit: int) -> list[str]:
    """`core` alone: EDHREC inclusion (a commander with no page: what similar decks play,
    then color staples)."""
    from app.suggest import recommend
    return [s["card"]["id"] for s in
            recommend(store, commander, deck, limit=limit, core_limit=limit)["core"]]


def fits_list(store, commander: str, deck: list[str], limit: int) -> list[str]:
    """`fits` ranked on its own (no core beside it, so nothing is left out for core)."""
    from app.suggest import recommend
    return [s["card"]["id"] for s in
            recommend(store, commander, deck, limit=limit, core_limit=0)["fits"]]


def split_list(store, commander: str, deck: list[str], limit: int) -> list[str]:
    """What a user sees, lands apart: core, then fits, which never repeats it."""
    res = seen(store, commander, deck, limit)
    return [s["card"]["id"] for s in res["core"] + res["fits"]]


# name -> callable(store, commander_id, deck_ids, limit) -> ordered card ids
METHODS = {"engine": engine_list, "core": core_list, "fits": fits_list, "split": split_list,
           "knn": lambda _store, *a: similar_decks.knn_list(G, *a),
           "fits+knn": lambda _store, *a: similar_decks.fused_list(G, *a)}
BASELINES = ("pop", "inc")
# The benchmark behind the product's similar decks (plan F8): scored only when named.
ONLY_NAMED = ("knn", "fits+knn")


def default_methods(named: list[str] | None) -> list[str]:
    return list(BASELINES) + [m for m in METHODS
                              if (m in named if named else m not in ONLY_NAMED)]


def _pop_order(mask: int) -> list[str]:
    """Legal candidates for a color identity, most-played first (train decks only)."""
    order = G["pop_order"].get(mask)
    if order is None:
        cards, rate = G["cards"], G["rate"]
        order = [cards.ids[i] for i in sorted(
            (i for i in range(len(cards.ids)) if not cards.basic[i] and cards.ci[i] & ~mask == 0),
            key=lambda i: (-rate.get(cards.ids[i], 0.0), cards.ids[i]))]
        G["pop_order"][mask] = order
    return order


def baseline_list(name: str, commander: str, deck_set: set[str], limit: int) -> list[str]:
    cards, store = G["cards"], G["store"]
    order = _pop_order(cards.ci[cards.index[commander]])
    if name == "pop":
        out = []
        for cid in order:
            if cid not in deck_set:
                out.append(cid)
                if len(out) >= limit:
                    break
        return out
    edh = store.edhrec_for(commander)
    pos = {cid: n for n, cid in enumerate(order)}
    head = sorted((c for c, (_s, inc) in edh.items() if inc > 0 and c in pos and c not in deck_set),
                  key=lambda c: (-edh[c][1], pos[c]))[:limit]
    seen = set(head)
    for cid in order:                       # tail: popularity, as for a commander with no page
        if len(head) >= limit:
            break
        if cid not in deck_set and cid not in seen:
            head.append(cid)
    return head


def ranked(name: str, commander: str, deck: list[str], limit: int) -> list[str]:
    deck_set = set(deck) | {commander}
    if name in BASELINES:
        out = baseline_list(name, commander, deck_set, limit)
    else:
        out = METHODS[name](G["store"], commander, deck, limit)
    assert not (set(out) & deck_set), f"{name} suggested a card that is already in the deck"
    return out


# --------------------------------------------------------------------------- one deck
def _list_props(commander: str, deck: list[str], top: list[str]) -> dict:
    from app import brackets
    cards, store = G["cards"], G["store"]
    facts = brackets.deck_facts(store, deck, [commander])
    raises = pairs = 0
    for cid in top:
        effect = brackets.add_effect(store, facts, cid)
        raises += effect.floor_after > facts.floor
        pairs += bool(effect.completes_two_card)
    idx = [cards.index[c] for c in top if c in cards.index]
    return {"n": len(top), "lands": sum(cards.land[i] for i in idx),
            "staples": sum(cards.ids[i] in G["staples"] for i in idx),
            "raise_floor": raises, "two_card": pairs}


def eval_deck(d: dict) -> dict:
    cards, store = G["cards"], G["store"]
    cmd = d["commander"]
    ids = d["cards"]
    nonland = [c for c in ids if not cards.land[cards.index[c]]]
    hidden = sorted(nonland, key=lambda c: h("hide", d["deck_id"], c))[:HOLDOUT]
    hidden_set = set(hidden)
    given = [c for c in ids if c not in hidden_set]
    assert not (hidden_set & set(given)) and cmd not in hidden_set
    G["full"] = frozenset(cards.index[c] for c in ids)     # similar_decks: near-copies only
    rec = {"deck_id": d["deck_id"], "commander": cmd, "hidden": hidden,
           "ranks": {}, "props": {}, "top": {}, "partial": {}, "empty": {}}
    for name in G["methods"]:
        lst = ranked(name, cmd, given, DEEP)
        pos = {c: n + 1 for n, c in enumerate(lst)}
        rec["ranks"][name] = [pos.get(c, 0) for c in hidden]
        rec["top"][name] = lst[:TOP]
        rec["props"][name] = _list_props(cmd, given, lst[:TOP])
        first = ranked(name, cmd, [], TOP)[:TOP]              # nothing chosen yet
        right = set(first) & set(nonland)
        staple = len(right & G["staples"])
        rec["empty"][name] = {"shown": len(first), "staple": staple,
                              "nonstaple": len(right) - staple}

    # Partial deck: the commander, every land, and the KNOWN most-played non-land cards.
    if G["partial"] and len(nonland) >= KNOWN + HOLDOUT:
        edh = store.edhrec_for(cmd)
        rate = G["rate"]
        if edh:
            def key(c):
                return edh.get(c, (0.0, 0.0))[1]
        else:
            def key(c):
                return rate.get(c, 0.0)
        by_play = sorted(nonland, key=lambda c: (-key(c), -rate.get(c, 0.0), c))
        known, rest = by_play[:KNOWN], set(by_play[KNOWN:])
        floor_key = key(known[-1])
        lands = [c for c in ids if cards.land[cards.index[c]]]
        given2 = lands + known
        for name in G["methods"]:
            lst = ranked(name, cmd, given2, DEEP + 100)
            # A card played more than the least-played known card cannot be in the deck
            # (it would have been among the known ones), and every land is known.
            fair = [c for c in lst if not cards.land[cards.index[c]] and key(c) <= floor_key]
            rec["partial"][name] = sum(c in rest for c in fair[:TOP])
    return rec


# --------------------------------------------------------------------------- aggregate
def _bucket_size(n: int) -> str:
    return "500+" if n >= 500 else "50-499" if n >= 50 else "under 50"


def _boot_ci(per_cmd: dict[str, tuple[float, float]], rng: random.Random) -> list[float]:
    keys = list(per_cmd)
    if not keys:
        return [0.0, 0.0]
    vals = []
    for _ in range(BOOT):
        num = den = 0.0
        for k in rng.choices(keys, k=len(keys)):
            a, b = per_cmd[k]
            num += a
            den += b
        vals.append(num / den if den else 0.0)
    vals.sort()
    return [round(vals[int(0.025 * BOOT)], 4), round(vals[int(0.975 * BOOT) - 1], 4)]


def subsets_of(card: str) -> list[str]:
    out = ["all", "staple" if card in G["staples"] else "nonstaple"]
    if G["new"] and card in G["new"]:
        out.append("new")
    return out


def _groups(cmd: str, testset: dict) -> list[str]:
    """The groups of the empty-deck table a commander is in."""
    if cmd in testset["fresh_page"]:
        return ["overall", "page fresh"]
    if cmd in testset["any_page"]:
        return ["overall", "page old"]
    own = cmd in testset["commanders_with_decks"]
    return ["overall", "page none", f"page none, {'own' if own else 'no'} decks"]


def _empty(records: list[dict], name: str, testset: dict) -> dict:
    """{group: means per deck}: cards shown, cards of the real deck among them (all, staples,
    non-staples) and `right`, the share of the shown cards the real deck plays."""
    sums: dict = defaultdict(lambda: [0, 0, 0, 0])
    for r in records:
        e = r["empty"][name]
        for g in _groups(r["commander"], testset):
            for i, v in enumerate((1, e["shown"], e["staple"], e["nonstaple"])):
                sums[g][i] += v
    return {g: {"decks": n, "shown": round(shown / n, 2), "all": round((st + non) / n, 4),
                "staple": round(st / n, 4), "nonstaple": round(non / n, 4),
                "right": round((st + non) / max(1, shown), 4)}
            for g, (n, shown, st, non) in sorted(sums.items())}


def aggregate(records: list[dict], testset: dict) -> dict:
    cmd_n = testset["commander_train_decks"]
    fresh, paged = set(testset["fresh_page"]), set(testset["any_page"])
    out: dict = {"methods": {}}
    rng = random.Random(BOOT_SEED)
    per_cmd_decks: dict[str, int] = defaultdict(int)
    for r in records:
        per_cmd_decks[r["commander"]] += 1
    for name in G["methods"]:
        hit: dict = defaultdict(lambda: [0, 0])          # (group, subset) -> [hits, n]
        hit100 = [0, 0]
        rr = 0.0
        all_ranks: list[int] = []
        per_cmd: dict = defaultdict(lambda: defaultdict(lambda: [0, 0]))
        props: dict = defaultdict(int)
        union: dict[str, set] = defaultdict(set)
        part = [0, 0]
        for r in records:
            cmd = r["commander"]
            groups = ["overall", "size " + _bucket_size(cmd_n.get(cmd, 0)),
                      "page " + ("fresh" if cmd in fresh else "old" if cmd in paged else "none")]
            for card, rank in zip(r["hidden"], r["ranks"][name]):
                found = 1 if 0 < rank <= TOP else 0
                for s in subsets_of(card):
                    for g in groups:
                        hit[(g, s)][0] += found
                        hit[(g, s)][1] += 1
                    per_cmd[s][cmd][0] += found
                    per_cmd[s][cmd][1] += 1
                hit100[0] += 1 if 0 < rank <= 100 else 0
                hit100[1] += 1
                rr += 1.0 / rank if rank else 0.0
                all_ranks.append(rank if rank else DEEP + 1)
            for k, v in r["props"][name].items():
                props[k] += v
            union[cmd].update(r["top"][name])
            if name in r["partial"]:
                part[0] += r["partial"][name]
                part[1] += TOP
        big = [c for c, n in per_cmd_decks.items() if n >= 10]
        distinct = (sum(len(union[c]) for c in big) / sum(TOP * per_cmd_decks[c] for c in big)
                    if big else None)
        n_slots = max(1, props["n"])
        out["methods"][name] = {
            "recall25": {f"{g}|{s}": {"hits": a, "n": b, "value": round(a / b, 4) if b else None}
                         for (g, s), (a, b) in sorted(hit.items())},
            "ci95": {s: _boot_ci({c: tuple(v) for c, v in per_cmd[s].items()}, rng)
                     for s in ("all", "nonstaple", "staple", "new") if s in per_cmd},
            "recall100": round(hit100[0] / max(1, hit100[1]), 4),
            "mrr": round(rr / max(1, hit100[1]), 4),
            "median_rank": statistics.median(all_ranks) if all_ranks else None,
            "lists": {"lands": round(props["lands"] / n_slots, 4),
                      "staples": round(props["staples"] / n_slots, 4),
                      "raise_bracket_floor": round(props["raise_floor"] / n_slots, 4),
                      "complete_two_card_combo": round(props["two_card"] / n_slots, 4),
                      "distinct_ratio_commanders_10plus": round(distinct, 4) if distinct else None},
            "partial_precision25": round(part[0] / part[1], 4) if part[1] else None,
            "partial_decks": part[1] // TOP,
            "empty": _empty(records, name, testset),
        }
    return out


def per_deck_compact(records: list[dict]) -> dict:
    return {r["deck_id"]: {"c": r["commander"], "h": r["hidden"],
                           "r": {m: r["ranks"][m] for m in r["ranks"]},
                           "e": r["empty"]} for r in records}


# --------------------------------------------------------------------------- report
def _v(summary: dict, method: str, group: str, subset: str) -> str:
    cell = summary["methods"][method]["recall25"].get(f"{group}|{subset}")
    return "n/a" if not cell or cell["value"] is None else f"{cell['value']:.3f}"


def render(result: dict) -> str:
    meta, summ = result["meta"], result["summary"]
    methods = list(summ["methods"])
    n_hidden = summ["methods"][methods[0]]["recall25"]["overall|all"]["n"]
    lines = [
        f"## Suggestion eval: {meta['label']}",
        "",
        f"Code {meta['git']} | split {meta['split']} | {meta['test_decks']:,} test decks, "
        f"{n_hidden:,} hidden cards | train: {meta['train_decks_mined']:,} decks, "
        f"{meta['pairs']:,} pairs | {meta['seconds']:.0f}s",
        "",
        f"Share of {HOLDOUT} hidden non-land cards found in the top {TOP} "
        "(95% interval over commanders):",
        "",
        "| Method | All | Non-staples | Staples | New cards | Top 100 | MRR | Median rank |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for m in methods:
        s = summ["methods"][m]
        ci = s["ci95"]

        def cell(sub):
            v = _v(summ, m, "overall", sub)
            return f"{v} [{ci[sub][0]:.3f}, {ci[sub][1]:.3f}]" if sub in ci and v != "n/a" else v
        lines.append(f"| {m} | {cell('all')} | {cell('nonstaple')} | {cell('staple')} | "
                     f"{cell('new')} | {s['recall100']:.3f} | {s['mrr']:.3f} | "
                     f"{s['median_rank']:.0f} |")
    groups = ["size 500+", "size 50-499", "size under 50", "page fresh", "page old", "page none"]
    lines += ["", "By commander (all hidden cards / non-staples; n = hidden cards):", "",
              "| Method | " + " | ".join(groups) + " |", "| --- |" + " --- |" * len(groups)]
    for m in methods:
        lines.append(f"| {m} | " + " | ".join(
            f"{_v(summ, m, g, 'all')} / {_v(summ, m, g, 'nonstaple')}" for g in groups) + " |")
    ns = summ["methods"][methods[0]]["recall25"]
    lines.append("| n | " + " | ".join(
        f"{(ns.get(g + '|all') or {'n': 0})['n']:,}" for g in groups) + " |")
    lines += ["", f"What the top {TOP} is made of, and the harder partial-deck test "
              f"(commander, lands and the {KNOWN} most-played cards known):", "",
              "| Method | Lands | Staples | Raises bracket floor | Completes a two-card combo "
              "| Distinct lists | Partial-deck precision |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
    for m in methods:
        s = summ["methods"][m]
        ls = s["lists"]
        d = ls["distinct_ratio_commanders_10plus"]
        p = s["partial_precision25"]
        lines.append(f"| {m} | {ls['lands']:.3f} | {ls['staples']:.3f} | "
                     f"{ls['raise_bracket_floor']:.4f} | {ls['complete_two_card_combo']:.4f} | "
                     f"{'n/a' if d is None else f'{d:.3f}'} | "
                     f"{'n/a' if p is None else f'{p:.3f}'} |")
    groups = [g for g in ("page fresh", "page old", "page none", "page none, own decks",
                          "page none, no decks") if g in summ["methods"][methods[0]]["empty"]]
    lines += ["", f"Empty deck, only the commander known: cards of the real deck, lands apart, "
              f"among the first {TOP} shown, per deck (all / non-staples; in brackets how many "
              "cards are shown, and the share of them the real deck plays; a land shown counts "
              "as wrong):", "",
              "| Method | " + " | ".join(groups) + " |", "| --- |" + " --- |" * len(groups)]
    for m in methods:
        e = summ["methods"][m]["empty"]
        lines.append(f"| {m} | " + " | ".join(
            f"{e[g]['all']:.2f} / {e[g]['nonstaple']:.2f} ({e[g]['shown']:.1f}, "
            f"{e[g]['right']:.2f})" for g in groups) + " |")
    lines.append("| decks | " + " | ".join(
        f"{summ['methods'][methods[0]]['empty'][g]['decks']:,}" for g in groups) + " |")
    lines += ["", "Staple: a non-land card in at least 10% of the train decks that could play it. "
              "New: absent from the supplied scores build. Distinct lists: distinct cards "
              "suggested across a commander's test decks over 25 times those decks "
              "(commanders with 10 or more).", ""]
    return "\n".join(lines)


def _paired(cells: dict, rng: random.Random) -> tuple[float, float, float, float]:
    """(before, after, low, high): `cells` is commander -> [sum before, sum after, how many];
    the 95% interval of the difference comes from resampling whole commanders."""
    n = sum(c[2] for c in cells.values())
    keys, diffs = list(cells), []
    for _ in range(BOOT):
        pick = rng.choices(keys, k=len(keys))
        den = sum(cells[k][2] for k in pick)
        diffs.append(sum(cells[k][1] - cells[k][0] for k in pick) / den if den else 0.0)
    diffs.sort()
    return (sum(c[0] for c in cells.values()) / n, sum(c[1] for c in cells.values()) / n,
            diffs[int(0.025 * BOOT)], diffs[int(0.975 * BOOT) - 1])


def compare(new: dict, old: dict, testset: dict | None = None) -> str:
    """Paired difference in recall at 25 for every method both runs have, with a 95%
    interval from resampling whole commanders; with `testset`, also of the empty deck."""
    if new["meta"]["testset"] != old["meta"]["testset"]:
        raise SystemExit("the two runs scored different test decks; "
                         f"not comparable ({new['meta']['testset']} vs {old['meta']['testset']})")
    lines = [f"### {new['meta']['label']} minus {old['meta']['label']} "
             f"({new['meta']['git']} vs {old['meta']['git']})", "",
             "| Method | Subset | Before | After | Change [95%] |", "| --- | --- | --- | --- | --- |"]
    rng = random.Random(BOOT_SEED)
    for m in new["summary"]["methods"]:
        if m not in old["summary"]["methods"]:
            continue
        per_cmd: dict = defaultdict(lambda: defaultdict(lambda: [0, 0, 0]))
        for deck_id, rec in new["per_deck"].items():
            before = old["per_deck"][deck_id]
            assert before["h"] == rec["h"], "hidden cards differ between runs"
            for card, r_new, r_old in zip(rec["h"], rec["r"][m], before["r"][m]):
                for s in subsets_of(card):
                    cell = per_cmd[s][rec["c"]]
                    cell[0] += 1 if 0 < r_old <= TOP else 0
                    cell[1] += 1 if 0 < r_new <= TOP else 0
                    cell[2] += 1
        for s in ("all", "nonstaple", "staple", "new"):
            cells = per_cmd.get(s)
            if not cells:
                continue
            a, b, low, high = _paired(cells, rng)
            lines.append(f"| {m} | {s} | {a:.4f} | {b:.4f} | {b - a:+.4f} "
                         f"[{low:+.4f}, {high:+.4f}] |")
    if testset is not None and all(
            "e" in rec for run_ in (old, new) for rec in run_["per_deck"].values()):
        lines += ["", "Empty deck: cards of the real deck among the first "
                  f"{TOP} shown, per deck", "",
                  "| Method | Commanders | Subset | Before | After | Change [95%] |",
                  "| --- | --- | --- | --- | --- | --- |"]
        lines += _compare_empty(new, old, testset, rng)
    lines.append("")
    return "\n".join(lines)


def _compare_empty(new: dict, old: dict, testset: dict, rng: random.Random) -> list[str]:
    lines = []
    for m in new["summary"]["methods"]:
        if m not in old["summary"]["methods"]:
            continue
        cells: dict = defaultdict(lambda: defaultdict(lambda: [0, 0, 0]))
        for deck_id, rec in new["per_deck"].items():
            pair = [r["e"][m] for r in (old["per_deck"][deck_id], rec)]
            for g in _groups(rec["c"], testset):
                for s in ("all", "nonstaple", "staple"):
                    cell = cells[(g, s)][rec["c"]]
                    for i, e in enumerate(pair):
                        cell[i] += e["staple"] + e["nonstaple"] if s == "all" else e[s]
                    cell[2] += 1
        for (g, s), per_cmd in sorted(cells.items()):
            a, b, low, high = _paired(per_cmd, rng)
            lines.append(f"| {m} | {g} | {s} | {a:.2f} | {b:.2f} | {b - a:+.2f} "
                         f"[{low:+.2f}, {high:+.2f}] |")
    return lines


# --------------------------------------------------------------------------- run
def git_rev() -> str:
    try:
        rev = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain", "--", "backend",
                                "scoring", "tools"], capture_output=True, text=True).stdout.strip()
        return rev + ("+changes" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def make_store(backend: evaldb.SqliteBackend, cards_path: Path):
    for switch in ("DECKDOCTOR_EDHREC_SIGNAL", "DECKDOCTOR_SIMILAR_DECKS"):
        os.environ.pop(switch, None)                      # neither may be off by accident
    backend.install()
    from app.store import Store
    with contextlib.redirect_stdout(sys.stderr):
        store = Store(cards_path)
    if store.similar_decks() is None:
        raise SystemExit(f"no similar decks: {store.similar_status()['status']}")
    G.setdefault("near_copy", similar_decks.NEAR_COPY)
    store._similar = similar_decks.stricter(store._similar, G)        # noqa: SLF001
    return store


def run(args) -> dict:
    t0 = time.time()
    git = git_rev()                                        # now: the code this run loaded
    with contextlib.suppress(OSError):
        os.nice(10)                                        # leave the machine responsive
    scores = Path(args.scores) if args.scores and Path(args.scores).exists() else None
    raw = (Path(args.spellbook_raw)
           if args.spellbook_raw and Path(args.spellbook_raw).exists() else None)
    for label, path in (("--scores", scores), ("--spellbook-raw", raw)):
        if path is None:
            log(f"WARNING: {label} not found; that signal is absent from this run")
    backend, testset, cards = evaldb.prepare(
        Path(args.cards), Path(args.decks), Path(args.edhrec), args.split, Path(args.cache),
        scores_db=scores, spellbook_raw=raw, workers=args.workers)
    G["near_copy"] = args.near_copy
    store = make_store(backend, Path(args.cards))
    if args.no_similar:
        os.environ["DECKDOCTOR_SIMILAR_DECKS"] = "off"     # the product's own switch
    if not store._cards or not store._staples:             # noqa: SLF001
        raise SystemExit("the Store loaded no cards or no co-occurrence; refusing to report")
    rate = testset["rate"]
    staples = {c for c, r in rate.items() if r >= evaldb.STAPLE_RATE
               and c in cards.index and not cards.land[cards.index[c]]}
    old = {r[0] for r in backend.query("SELECT id FROM cards")}
    new = {c for c in cards.ids if c not in old} if old else set()
    methods = default_methods(args.methods)
    if set(ONLY_NAMED) & set(methods):
        G["similar"] = similar_decks.Index.load(
            backend, cards, {d["deck_id"] for d in testset["decks"]}, rate)
    G.update(store=store, cards=cards, rate=rate, staples=staples, new=new, pop_order={},
             methods=methods, partial=not args.no_partial)
    decks = testset["decks"]
    if args.fold:      # commander-disjoint halves: tune anything on "fit", report on "report"
        want = 0 if args.fold == "fit" else 1
        decks = [d for d in decks if h("fold", d["commander"])[0] % 2 == want]
    if args.max_decks and len(decks) > args.max_decks:     # a fixed sample, for a quick look
        decks = sorted(sorted(decks, key=lambda d: h("sample", d["deck_id"]))[:args.max_decks],
                       key=lambda d: d["deck_id"])
    for d in decks:                                         # warm the per-identity orders pre-fork
        _pop_order(cards.ci[cards.index[d["commander"]]])
    log(f"scoring {len(decks):,} test decks with {args.workers} workers")
    if args.workers > 1:
        with get_context("fork").Pool(args.workers) as pool:
            records = pool.map(eval_deck, decks, chunksize=8)
    else:
        records = [eval_deck(d) for d in decks]
    summary = aggregate(records, testset)
    G["testset"] = testset
    return {
        "meta": {"label": args.label, "git": git, "split": args.split,
                 "testset": f"{testset['id']}:{args.fold or 'all'}:{len(decks)}",
                 "parts": testset["parts"], "test_decks": len(decks),
                 "train_decks_mined": testset["train_decks_mined"], "pairs": testset["pairs"],
                 "filter": testset["filter"], "seconds": round(time.time() - t0, 1),
                 "combos_loaded": len(store._spellbook),   # noqa: SLF001
                 "edhrec_pages": len(store._edhrec),       # noqa: SLF001
                 "similar_decks": store.similar_status()["decks"],     # 0: switched off
                 "near_copy": args.near_copy,
                 "new_cards_defined": len(new), "staples": len(staples),
                 "queries": backend.queries},
        "summary": summary,
        "per_deck": per_deck_compact(records),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--label", default="run", help="name of this run (results/<label>.json)")
    ap.add_argument("--compare", help="label of an earlier run to print paired differences against")
    ap.add_argument("--split", default="2026-11-28", help="decks fetched before this date train")
    ap.add_argument("--decks", default=str(DATA_ROOT / "workshop" / "corpus" / "decks.sqlite"))
    ap.add_argument("--edhrec", default=str(DATA_ROOT / "workshop" / "corpus" / "edhrec.sqlite"))
    ap.add_argument("--cards", default=str(ROOT / "data" / "cards.json"))
    ap.add_argument("--scores", default=str(DATA_ROOT / "scores.sqlite"))
    ap.add_argument("--spellbook-raw", default=str(DATA_ROOT / "spellbook_raw.jsonl"))
    ap.add_argument("--cache", default=os.environ.get(
        "DECKDOCTOR_EVAL_CACHE", str(Path.home() / ".cache" / "deckdoctor-eval")))
    ap.add_argument("--workers", type=int, default=max(1, min(12, (os.cpu_count() or 2) - 2)))
    ap.add_argument("--fold", choices=("fit", "report"),
                    help="score one half of the commanders: choose weights on 'fit', then "
                         "report them on 'report' (no commander is in both)")
    ap.add_argument("--max-decks", type=int, help="score a fixed sample of the test decks")
    ap.add_argument("--methods", nargs="*", help="engine lists to score (default: all)")
    ap.add_argument("--near-copy", type=float, default=similar_decks.NEAR_COPY,
                    help="drop similar train decks sharing this much of the smaller deck")
    ap.add_argument("--no-similar", action="store_true",
                    help="run the product with DECKDOCTOR_SIMILAR_DECKS=off")
    ap.add_argument("--no-partial", action="store_true", help="skip the partial-deck scheme")
    ap.add_argument("--no-save", action="store_true")
    args = ap.parse_args(argv)
    for flag in ("decks", "edhrec", "cards"):
        if not Path(getattr(args, flag)).exists():
            raise SystemExit(f"--{flag} not found: {getattr(args, flag)} "
                             "(set DECKDOCTOR_EVAL_DATA_ROOT or pass the path)")
    result = run(args)
    G["new"] = G.get("new") or set()
    text = render(result)
    if args.compare:
        text += "\n" + compare(result, json.loads(
            (RESULTS / f"{args.compare}.json").read_text(encoding="utf-8")), G["testset"])
    print(text)
    if not args.no_save:
        RESULTS.mkdir(parents=True, exist_ok=True)
        (RESULTS / f"{args.label}.json").write_text(json.dumps(result), encoding="utf-8")
        (RESULTS / f"{args.label}.md").write_text(text, encoding="utf-8")
        log(f"saved {RESULTS / (args.label + '.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
