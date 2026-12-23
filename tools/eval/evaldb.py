"""Train-only tables for the offline suggestion eval, served to the REAL backend Store.

The eval must measure the code that ships, on data that could not have seen the test
decks. So nothing here re-implements the ranking. Instead:

  * the corpus is split by fetch date (older decks = train, newer dated decks = test);
  * the product's own offline steps are re-run on the train side only: name resolution
    (scoring/cooccurrence/corpus.py), pair mining (same maths as mine.py::mine_pairs,
    proved equal in test_suggest_eval.py), the structural/co-occurrence fusion
    (fuse.py) and the Commander Spellbook import (tools/import_spellbook);
  * the real decks "Fits your deck" compares with are packed by the product's own step
    (scoring/build_similar_decks.py), again from the train decks alone;
  * the result is a set of SQLite files with the table names the backend reads from
    Postgres, and `SqliteBackend.query` stands in for `app.db.query`, so the real
    `app.store.Store` and `app.suggest.recommend` run unchanged on top of them.

Unlike `app.db.query`, the backend here RAISES on any SQL error: an eval that silently
reads an empty table reports a wrong number instead of failing.

Everything is cached under a content key (input file stats, split parameters, and the
source of every product module used to build), so a second run skips the build.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
from array import array
from bisect import bisect_left
from collections import Counter, defaultdict
from multiprocessing import get_context
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT / "backend", ROOT / "scoring", ROOT / "tools" / "import_spellbook"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import build_similar_decks as psimilar  # noqa: E402
from cooccurrence import corpus as pcorpus  # noqa: E402  (product name resolution)
from cooccurrence import edhrec as pedhrec  # noqa: E402
from cooccurrence import fuse as pfuse  # noqa: E402
from cooccurrence import mine as pmine  # noqa: E402

SEED = "suggest-eval-v1"
BUILD_VERSION = "2"         # bump when this file changes what the cached parts contain
MIN_SUPPORT = 20            # the product's build default (build_cooccurrence.py)
MIN_DISTINCT = 60           # basics are collapsed in the corpus; below this a list is partial
MAX_OFF_COLOR = 3           # the corpus stores one commander; a partner adds colors
PER_COMMANDER_CAP = 40
NEAR_COPY_JACCARD = 0.80
STAPLE_RATE = 0.10
PARALLEL_MIN_CARDS = 500   # below this the fork overhead outweighs the mining
COLOR_BIT = {"W": 1, "U": 2, "B": 4, "R": 8, "G": 16}
CORPUS_TABLES = ("card_cooccurrence", "edhrec_metrics", "corpus_decks", "eval_train_decks")
EMPTY_SCORE_TABLES = {
    "cards": "id TEXT PRIMARY KEY, ier REAL, mechanic_tags TEXT",
    "engines": "engine_id TEXT PRIMARY KEY, members TEXT, kind TEXT, resources TEXT, "
               "score REAL, asserted_combo INT, candidate INT",
    "card_relationships": "a TEXT, b TEXT, similarity REAL, synergy_ab REAL, synergy_ba REAL, "
                          "anti_synergy REAL, combo INT, combo_id TEXT, PRIMARY KEY (a, b)",
    "synergies": "card_a TEXT, card_b TEXT, css REAL, der REAL, lift INTEGER",
    "card_ability_tags": "card_id TEXT, ability_idx INTEGER, tags TEXT",
    "card_flat_tags": "card_id TEXT PRIMARY KEY, tags TEXT",
    "tag_inverted_index": "tag TEXT PRIMARY KEY, card_ids TEXT",
}


def log(msg: str) -> None:
    print(f"[eval {time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def h(*parts) -> bytes:
    return hashlib.sha256(":".join((SEED,) + tuple(str(p) for p in parts)).encode()).digest()


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


# --------------------------------------------------------------------------- SQL shim
_PLACEHOLDER = re.compile(r"(=\s*ANY\s*\(\s*%s\s*\))|(%s)|(%%)")
_LEAST = re.compile(r"\bLEAST\s*\(", re.I)
_GREATEST = re.compile(r"\bGREATEST\s*\(", re.I)


def translate(sql: str, params=()) -> tuple[str, tuple]:
    """psycopg2-style SQL -> SQLite. `%s` -> `?`; `= ANY(%s)` with a list parameter ->
    `IN (SELECT value FROM json_each(?))`; `%%` -> `%`; `LEAST(`/`GREATEST(` -> SQLite's
    scalar `min(`/`max(` (which return NULL if any argument is NULL, where Postgres skips
    NULLs: do not pass them NULLs). Anything else is passed through, so Postgres-only
    syntax fails loudly in SQLite instead of returning no rows."""
    params = tuple(params)
    out: list = []
    i = 0

    def repl(m: re.Match) -> str:
        nonlocal i
        if m.group(3):
            return "%"
        if i >= len(params):
            raise ValueError(f"more placeholders than parameters in: {sql}")
        p = params[i]
        i += 1
        if m.group(1):
            out.append(json.dumps(list(p)))
            return "IN (SELECT value FROM json_each(?))"
        if isinstance(p, (list, tuple, set, frozenset, dict)):
            raise TypeError(f"sequence parameter outside `= ANY(%s)` in: {sql}")
        out.append(p)
        return "?"

    new_sql = _GREATEST.sub("max(", _LEAST.sub("min(", _PLACEHOLDER.sub(repl, sql)))
    if i != len(params):
        raise ValueError(f"{len(params)} parameters for {i} placeholders in: {sql}")
    return new_sql, tuple(out)


class SqliteBackend:
    """Drop-in for `app.db.query` over the eval's SQLite parts (read-only, one connection
    per process so it survives fork)."""

    def __init__(self, parts: list[Path]):
        self.parts = [Path(p) for p in parts]
        self._con: sqlite3.Connection | None = None
        self._pid: int | None = None
        self.queries = 0

    def _connect(self) -> sqlite3.Connection:
        if self._con is None or self._pid != os.getpid():
            con = sqlite3.connect(f"file:{self.parts[0]}?mode=ro", uri=True,
                                  check_same_thread=False)
            for n, part in enumerate(self.parts[1:], 1):
                con.execute(f"ATTACH DATABASE 'file:{part}?mode=ro' AS part{n}")
            # Postgres functions a Store query may use that SQLite lacks or may lack.
            # EXP and LN are built into SQLite when it is compiled with its math
            # functions; a Python stand-in is called once per ROW, which made the full
            # co-occurrence read several times slower, so it is only a fallback.
            # LEAST and GREATEST are rewritten to SQLite's scalar min/max in translate().
            try:
                con.execute("SELECT exp(0), ln(1)").fetchone()
            except sqlite3.OperationalError:
                con.create_function("exp", 1, math.exp, deterministic=True)
                con.create_function("ln", 1, math.log, deterministic=True)
            con.execute("PRAGMA query_only = 1")
            con.execute("PRAGMA cache_size = -200000")
            self._con, self._pid = con, os.getpid()
        return self._con

    def tables(self) -> dict[str, str]:
        """table name -> schema holding it; a name in two parts is an error (the wrong
        one could silently shadow the train-only table)."""
        con = self._connect()
        seen: dict[str, str] = {}
        for _, schema, _ in con.execute("PRAGMA database_list").fetchall():
            for (name,) in con.execute(
                    f"SELECT name FROM {schema}.sqlite_master WHERE type='table'"):
                if name in seen:
                    raise RuntimeError(f"table {name} is in both {seen[name]} and {schema}")
                seen[name] = schema
        return seen

    def query(self, sql: str, params=()) -> list[tuple]:
        self.queries += 1
        s, p = translate(sql, params)
        return self._connect().execute(s, p).fetchall()

    def has_column(self, table: str, column: str) -> bool:
        """`app.db.has_column` over every part: does any part's `table` have `column`?"""
        con = self._connect()
        for _, schema, _ in con.execute("PRAGMA database_list").fetchall():
            if con.execute("SELECT 1 FROM pragma_table_info(?, ?) WHERE name = ?",
                           (table, schema, column)).fetchone():
                return True
        return False

    def install(self) -> None:
        """Point `app.db` at this backend and make every Postgres entry point raise."""
        from app import db

        def refuse(*_a, **_k):
            raise RuntimeError("the eval never touches Postgres")

        db.query = self.query
        db.has_column = self.has_column
        db.init_pool = refuse
        db.connection = refuse
        db.cursor = refuse


# --------------------------------------------------------------------------- cards
def _card_file(path: Path) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return sorted(data["data"] if isinstance(data, dict) else data, key=lambda c: c["id"])


def card_rows(path: Path) -> list[tuple]:
    """cards.json as build_similar_decks.Cards takes it: (id, name, type line, colors)."""
    return [(c["id"], c["name"], c.get("type_line"), c.get("color_identity"))
            for c in _card_file(path)]


class Cards:
    """cards.json as arrays indexed by a stable integer (id order)."""

    def __init__(self, path: Path):
        data = _card_file(path)
        self.ids = [c["id"] for c in data]
        self.names = [c["name"] for c in data]
        self.index = {cid: i for i, cid in enumerate(self.ids)}
        self.ci = [sum(COLOR_BIT[x] for x in (c.get("color_identity") or [])) for c in data]
        self.land = ["Land" in (c.get("type_line") or "") for c in data]
        # As similar_deck_index and "Fits your deck" see it: "Sorcery // Land" is no land.
        self.front_land = [psimilar.front_is_land(c.get("type_line") or "") for c in data]
        self.basic = ["Basic" in (c.get("type_line") or "") for c in data]
        # Test-deck resolution is FIXED (full name, then front face) so the set of test
        # decks and hidden cards does not move when the product's miner changes.
        self.full: dict[str, int] = {}
        self.front: dict[str, int] = {}
        for i, name in enumerate(self.names):
            key = pcorpus.norm(name)
            self.full.setdefault(key, i)
            if " // " in name:
                self.front.setdefault(pcorpus.norm(name.split(" // ", 1)[0]), i)

    def resolve(self, name: str | None) -> int | None:
        if not name:
            return None
        key = pcorpus.norm(name)
        i = self.full.get(key)
        return i if i is not None else self.front.get(key)

    def miner_name_map(self) -> dict[str, str]:
        """norm(name) -> card id, built by the PRODUCT's resolver so a change to how the
        miner resolves names (e.g. front faces) is measured here."""
        return pcorpus.name_map_from_rows(zip(self.ids, self.names))


# --------------------------------------------------------------------------- mining
_MINE: dict = {}


def _mine_chunk(k: int):
    rows, occ, elig_df, n, step = (_MINE[x] for x in ("rows", "occ", "df", "n", "step"))
    ea, eb, ec = array("i"), array("i"), array("i")
    for a in range(k, len(occ), step):
        cnt: Counter = Counter()
        upd = cnt.update
        for ri in occ[a]:
            r = rows[ri]
            upd(r[bisect_left(r, a) + 1:])
        for b, c in cnt.items():
            if c >= _MINE["min_support"]:
                ea.append(a)
                eb.append(b)
                ec.append(c)
    return ea, eb, ec


def mine_pairs_fast(decks, min_support: int = MIN_SUPPORT, workers: int = 1):
    """Same output as scoring/cooccurrence/mine.py::mine_pairs, as an iterator of
    (a, b, co_count, lift, jaccard), a < b. Counts pairs per anchor card over an
    inverted index instead of one dict over every pair of every deck, so the full
    corpus fits in memory and the work splits across processes."""
    decks = list(decks)
    n = len(decks)
    df = pmine.deck_frequencies(decks)
    elig = sorted(c for c, f in df.items() if f >= min_support)
    ix = {c: i for i, c in enumerate(elig)}
    rows = [array("i", sorted(ix[c] for c in d if c in ix)) for d in decks]
    occ = [array("i") for _ in elig]
    for ri, r in enumerate(rows):
        for a in r:
            occ[a].append(ri)
    step = max(1, min(240, len(elig)))
    _MINE.update(rows=rows, occ=occ, df=df, n=n, step=step, min_support=min_support)
    try:
        if workers > 1 and len(elig) > PARALLEL_MIN_CARDS:
            with get_context("fork").Pool(workers) as pool:
                chunks = pool.map(_mine_chunk, range(step))
        else:
            chunks = [_mine_chunk(k) for k in range(step)]
    finally:
        _MINE.clear()
    for ea, eb, ec in chunks:
        for a, b, c in zip(ea, eb, ec):
            ca, cb = elig[a], elig[b]
            lift = (c * n) / (df[ca] * df[cb])
            jaccard = c / (df[ca] + df[cb] - c)
            yield ca, cb, c, round(lift, 6), round(jaccard, 6)


# --------------------------------------------------------------------------- build
def _stat(path: Path) -> str:
    st = Path(path).stat()
    return f"{Path(path).name}:{st.st_size}:{int(st.st_mtime)}"


def _src(*modules) -> str:
    digest = hashlib.sha256()
    for m in modules:
        digest.update(Path(m.__file__).read_bytes())
    return digest.hexdigest()[:16]


def _key(*parts) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


def _atomic(path: Path):
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    if tmp.exists():
        tmp.unlink()
    return tmp


def corpus_columns(decks_db: Path) -> set[str]:
    con = _ro(decks_db)
    try:
        return {r[1] for r in con.execute("PRAGMA table_info(decks)")}
    finally:
        con.close()


def quality_problem(cards: Cards, cmd: int | None, ids: set[int]) -> str | None:
    """Why a deck is not a complete list of its commander's colors, or None. One filter for
    the test decks and for the train decks they are compared with (eval_train_decks)."""
    if cmd is None:
        return "drop_commander_unresolved"
    if sum(1 for c in ids if not cards.basic[c]) < MIN_DISTINCT:
        return "drop_under_60_cards"
    if sum(1 for c in ids if cards.ci[c] & ~cards.ci[cmd]) > MAX_OFF_COLOR:
        return "drop_off_color"
    return None


def build_corpus_part(cards: Cards, decks_db: Path, edhrec_db: Path, split: str,
                      cache: Path, workers: int) -> tuple[Path, Path]:
    """Mine the train side and choose the test decks. Returns (sqlite part, testset json)."""
    key = _key("corpus", BUILD_VERSION, _stat(decks_db), _stat(edhrec_db), len(cards.ids),
               split, MIN_SUPPORT, PER_COMMANDER_CAP, _src(pcorpus, pmine))
    part, tjson = cache / f"corpus-{key}.sqlite", cache / f"testset-{key}.json"
    if part.exists() and tjson.exists():
        return part, tjson

    need = {"deck_date", "deck_date_kind", "deck_fetched_at"}
    missing = need - corpus_columns(decks_db)
    if missing:
        raise SystemExit(f"{decks_db} has no {sorted(missing)}: a time split needs the dated "
                         "corpus (tools/scrape_decklists/load_corpus.py output with dates)")

    t0 = time.time()
    con = _ro(decks_db)
    meta = con.execute("SELECT deck_id, source, commander, deck_date, deck_date_kind, "
                       "deck_fetched_at FROM decks").fetchall()
    train_ids, test_meta, skipped = set(), {}, 0
    for deck_id, source, commander, date, kind, fetched in meta:
        if fetched is None or fetched[:10] < split:
            train_ids.add(deck_id)                    # in hand before the split date
        elif kind == "updated" and date and date >= split:
            test_meta[deck_id] = (commander, date)    # a real date on or after the split
        else:
            skipped += 1                              # fetched late, date unknown: neither side
    assert not (train_ids & set(test_meta)), "a deck is on both sides of the split"

    name_map = cards.miner_name_map()
    train_names: dict[str, list[str]] = defaultdict(list)
    test_names: dict[str, list[str]] = defaultdict(list)
    for deck_id, name in con.execute("SELECT deck_id, card_name FROM deck_cards"):
        if deck_id in train_ids:
            train_names[deck_id].append(name)
        elif deck_id in test_meta:
            test_names[deck_id].append(name)
    con.close()
    log(f"corpus read: {len(train_ids):,} train decks, {len(test_meta):,} dated test "
        f"candidates, {skipped:,} on neither side ({time.time() - t0:.0f}s)")

    # --- mine the train side exactly as build_cooccurrence.py would ---------------
    mined = [d for d in (pcorpus._resolve(names, name_map)       # noqa: SLF001
                         for names in train_names.values()) if d]
    tmp = _atomic(part)
    out = sqlite3.connect(tmp)
    out.executescript("""
        CREATE TABLE card_cooccurrence (a TEXT, b TEXT, co_count INT, lift REAL,
            jaccard REAL, support INT, PRIMARY KEY (a, b)) WITHOUT ROWID;
        CREATE TABLE corpus_decks (deck_id TEXT PRIMARY KEY, source TEXT, commander TEXT);
        CREATE TABLE eval_meta (key TEXT PRIMARY KEY, value TEXT);
        -- For build_similar_part and tools/eval/similar_decks.py; the Store never reads it.
        CREATE TABLE eval_train_decks (deck_id TEXT PRIMARY KEY, commander TEXT, cards TEXT);
    """)
    n_pairs = 0
    batch: list[tuple] = []
    for a, b, c, lift, jac in mine_pairs_fast(mined, MIN_SUPPORT, workers):
        batch.append((a, b, c, lift, jac, c))
        if len(batch) >= 200_000:
            out.executemany("INSERT INTO card_cooccurrence VALUES (?,?,?,?,?,?)", batch)
            n_pairs += len(batch)
            batch = []
    out.executemany("INSERT INTO card_cooccurrence VALUES (?,?,?,?,?,?)", batch)
    n_pairs += len(batch)
    out.execute("CREATE INDEX idx_cooc_a ON card_cooccurrence(a, lift DESC)")
    out.execute("CREATE INDEX idx_cooc_b ON card_cooccurrence(b, lift DESC)")
    out.executemany("INSERT INTO corpus_decks VALUES (?,?,?)",
                    [(d, s, c) for d, s, c, *_ in meta if d in train_ids])
    out.execute("CREATE INDEX idx_corpus_decks_cmd ON corpus_decks(commander)")
    log(f"mined {n_pairs:,} pairs from {len(mined):,} train decks ({time.time() - t0:.0f}s)")

    # --- EDHREC snapshot (cannot be rebuilt from train decks; see the report) ------
    edh = _ro(edhrec_db)
    cols = {r[1] for r in edh.execute("PRAGMA table_info(edhrec_metrics)")}
    out.execute("CREATE TABLE edhrec_metrics (commander TEXT, card_name TEXT, synergy REAL, "
                "inclusion REAL)")
    out.executemany("INSERT INTO edhrec_metrics VALUES (?,?,?,?)", edh.execute(
        "SELECT commander, card_name, synergy, inclusion FROM edhrec_metrics"))
    out.execute("CREATE INDEX idx_edhrec_cmd ON edhrec_metrics(commander)")
    fresh_names = ([r[0] for r in edh.execute(
        "SELECT DISTINCT commander FROM edhrec_metrics WHERE lift IS NOT NULL")]
        if "lift" in cols else [])
    page_names = [r[0] for r in edh.execute("SELECT DISTINCT commander FROM edhrec_metrics")]
    edh.close()

    # --- train statistics used by the baselines and the breakdowns -----------------
    ci, land = cards.ci, cards.land
    by_mask: dict[int, Counter] = defaultdict(Counter)
    n_mask: Counter = Counter()
    cmd_n: Counter = Counter()
    train_by_cmd: dict[int, list[frozenset]] = defaultdict(list)
    cmd_name = {d: c for d, _s, c, *_ in meta}
    like: list[tuple[str, str, str]] = []
    like_seen: set[tuple] = set()
    for deck_id, names in sorted(train_names.items()):
        cmd = cards.resolve(cmd_name.get(deck_id))
        if cmd is None:
            continue
        ids = {i for i in (cards.resolve(n) for n in names) if i is not None}
        same = (cmd, tuple(sorted(ids - {cmd})))
        if same not in like_seen and quality_problem(cards, cmd, ids - {cmd}) is None:
            like_seen.add(same)
            like.append((deck_id, cards.ids[cmd], json.dumps([cards.ids[i] for i in same[1]])))
        ids.add(cmd)
        m = ci[cmd]
        n_mask[m] += 1
        by_mask[m].update(ids)
        cmd_n[cmd] += 1
        train_by_cmd[cmd].append(frozenset(i for i in ids if not land[i] and i != cmd))
    rate = [0.0] * len(cards.ids)
    for c in range(len(cards.ids)):
        num = den = 0
        for m, n in n_mask.items():
            if ci[c] & ~m == 0:
                den += n
                num += by_mask[m].get(c, 0)
        rate[c] = num / den if den else 0.0

    # --- test decks -----------------------------------------------------------------
    st: Counter = Counter()
    kept = []
    for deck_id in sorted(test_meta):
        commander, date = test_meta[deck_id]
        st["dated_candidates"] += 1
        cmd = cards.resolve(commander)
        ids = {i for i in (cards.resolve(n) for n in test_names.get(deck_id, ())) if i is not None}
        ids.discard(cmd)
        problem = quality_problem(cards, cmd, ids)
        if problem:
            st[problem] += 1
            continue
        kept.append((deck_id, cmd, tuple(sorted(ids)), date))
    seen, uniq = set(), []
    for d in sorted(kept, key=lambda d: (d[3], d[0])):
        if (d[1], d[2]) in seen:
            st["drop_exact_duplicate"] += 1
            continue
        seen.add((d[1], d[2]))
        uniq.append(d)
    by_cmd: dict[int, list] = defaultdict(list)
    for d in uniq:
        by_cmd[d[1]].append(d)
    capped = []
    for cmd, ds in by_cmd.items():
        ds.sort(key=lambda d: h("cap", d[0]))
        st["drop_over_commander_cap"] += max(0, len(ds) - PER_COMMANDER_CAP)
        capped.extend(ds[:PER_COMMANDER_CAP])
    final = []
    for deck_id, cmd, ids, date in capped:
        nonland = frozenset(i for i in ids if not land[i])
        near = any(len(nonland & t) / max(1, len(nonland | t)) >= NEAR_COPY_JACCARD
                   for t in train_by_cmd.get(cmd, ()))
        if near:
            st["drop_near_copy_of_train_deck"] += 1
            continue
        final.append((deck_id, cmd, ids, date))
    final.sort()
    st["test_decks"] = len(final)
    assert not ({d[0] for d in final} & train_ids), "test deck in the mining input"
    assert not ({d[0] for d in final} & {d[0] for d in like}), "test deck among the train decks"
    out.executemany("INSERT INTO eval_train_decks VALUES (?,?,?)", like)
    log(f"{len(like):,} train decks kept for the similar-decks method")

    fresh = {i for i in (cards.resolve(n) for n in fresh_names) if i is not None}
    paged = {i for i in (cards.resolve(n) for n in page_names) if i is not None}
    decks_out = [{"deck_id": d, "commander": cards.ids[cmd], "date": date,
                  "cards": [cards.ids[i] for i in ids]} for d, cmd, ids, date in final]
    testset = {
        # Identity of the TEST decks alone: two runs are comparable when it matches, even
        # if the train tables differ (that difference is what a miner change is tested by).
        "id": hashlib.sha256(json.dumps(decks_out, sort_keys=True).encode()).hexdigest()[:12],
        "split": split, "filter": dict(st), "train_decks_mined": len(mined),
        "pairs": n_pairs, "skipped_undated": skipped,
        "rate": {cards.ids[c]: round(r, 6) for c, r in enumerate(rate) if r > 0},
        "commander_train_decks": {cards.ids[c]: n for c, n in cmd_n.items()},
        "fresh_page": sorted(cards.ids[i] for i in fresh),
        "any_page": sorted(cards.ids[i] for i in paged),
        "decks": decks_out,
    }
    out.executemany("INSERT INTO eval_meta VALUES (?,?)", [
        ("split", split), ("train_decks_mined", str(len(mined))), ("pairs", str(n_pairs)),
        ("built_at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))])
    out.commit()
    out.close()
    ttmp = _atomic(tjson)
    ttmp.write_text(json.dumps(testset), encoding="utf-8")
    os.replace(tmp, part)
    os.replace(ttmp, tjson)
    log(f"test set: {dict(st)} ({time.time() - t0:.0f}s)")
    return part, tjson


def build_scores_part(scores_db: Path | None, corpus_part: Path, edhrec_db: Path,
                      cards: Cards, cache: Path) -> Path:
    """Card enrichment, mined engines and the text-pair table. The text-pair score is
    re-fused with the TRAIN co-occurrence (fuse.py), never the stored fused value, which
    was built from the whole corpus."""
    key = _key("scores", BUILD_VERSION, _stat(scores_db) if scores_db else "none", corpus_part.name,
               _src(pfuse, pedhrec, pcorpus))
    part = cache / f"scores-{key}.sqlite"
    if part.exists():
        return part
    tmp = _atomic(part)
    out = sqlite3.connect(tmp)
    for table, cols in EMPTY_SCORE_TABLES.items():
        out.execute(f"CREATE TABLE {table} ({cols})")
    if scores_db:
        src = _ro(scores_db)
        out.executemany("INSERT INTO cards VALUES (?,?,?)",
                        src.execute("SELECT id, ier, mechanic_tags FROM cards"))
        out.executemany("INSERT INTO engines VALUES (?,?,?,?,?,?,?)", src.execute(
            "SELECT engine_id, members, kind, resources, score, asserted_combo, candidate "
            "FROM engines"))
        rcols = {r[1] for r in src.execute("PRAGMA table_info(card_relationships)")}
        s_ab = "structural_synergy_ab" if "structural_synergy_ab" in rcols else "synergy_ab"
        s_ba = "structural_synergy_ba" if "structural_synergy_ba" in rcols else "synergy_ba"
        edh = pedhrec.directional_synergy(
            pcorpus.edhrec_from_db(str(edhrec_db), cards.miner_name_map()))
        cooc = _ro(corpus_part)
        rows = []
        for a, b, sim, ab, ba, anti, combo, combo_id in src.execute(
                f"SELECT a, b, similarity, {s_ab}, {s_ba}, anti_synergy, combo, combo_id "
                "FROM card_relationships"):
            hit = cooc.execute("SELECT lift FROM card_cooccurrence WHERE a=? AND b=?",
                               (a, b)).fetchone()
            ln = pfuse.lift_to_norm(hit[0]) if hit else 0.0
            rows.append((a, b, sim, pfuse.fuse(ab or 0.0, ln, edh.get((a, b), 0.0)),
                         pfuse.fuse(ba or 0.0, ln, edh.get((b, a), 0.0)), anti, combo, combo_id))
        out.executemany("INSERT INTO card_relationships VALUES (?,?,?,?,?,?,?,?)", rows)
        cooc.close()
        src.close()
    out.execute("CREATE INDEX idx_rel_a ON card_relationships(a)")
    out.execute("CREATE INDEX idx_rel_b ON card_relationships(b)")
    out.commit()
    out.close()
    os.replace(tmp, part)
    return part


def build_combo_part(spellbook_raw: Path | None, cache: Path) -> Path:
    """Commander Spellbook combos through the product's own importer."""
    import load_spellbook
    key = _key("combos", BUILD_VERSION, _stat(spellbook_raw) if spellbook_raw else "none",
               _src(load_spellbook))
    part = cache / f"combos-{key}.sqlite"
    if part.exists():
        return part
    tmp = _atomic(part)
    if spellbook_raw:
        stats = load_spellbook.load(Path(spellbook_raw), tmp)
        log(f"combos imported: {stats}")
    else:
        out = sqlite3.connect(tmp)
        out.executescript(load_spellbook._SCHEMA)     # noqa: SLF001  (same tables, no rows)
        out.commit()
        out.close()
    os.replace(tmp, part)
    return part


def build_similar_part(cards_path: Path, corpus_part: Path, testset: dict,
                       cache: Path) -> Path:
    """similar_deck_index from eval_train_decks: the product's own arrays and table. The
    decks and the play rates were chosen by this file's fixed filter, which
    test_similar_decks.py holds equal to the product's."""
    key = _key("similar", BUILD_VERSION, corpus_part.name, _src(psimilar))
    part = cache / f"similar-{key}.sqlite"
    if part.exists():
        return part
    cards = psimilar.Cards(card_rows(cards_path))
    con = _ro(corpus_part)
    rows = con.execute("SELECT deck_id, commander, cards FROM eval_train_decks "
                       "ORDER BY deck_id").fetchall()
    con.close()
    assert not {r[0] for r in rows} & {d["deck_id"] for d in testset["decks"]}, \
        "a test deck is among the train decks"
    decks = [(cards.index[cmd], [i for i in map(cards.index.get, json.loads(ids))
                                 if not cards.land[i]]) for _deck_id, cmd, ids in rows]
    decks = [d for d in decks if d[1]]                     # not the ones of lands alone
    tmp = _atomic(part)
    out = sqlite3.connect(tmp)
    psimilar.write_table(out, psimilar.index_arrays(
        decks, cards, [testset["rate"].get(c, 0.0) for c in cards.ids]))
    out.close()
    os.replace(tmp, part)
    log(f"similar decks: {len(decks):,} train decks packed")
    return part


def prepare(cards_path: Path, decks_db: Path, edhrec_db: Path, split: str, cache: Path,
            scores_db: Path | None = None, spellbook_raw: Path | None = None,
            workers: int = 1) -> tuple[SqliteBackend, dict, Cards]:
    """Build (or reuse) every part. Returns the backend, the test set and the card arrays."""
    cache.mkdir(parents=True, exist_ok=True)
    cards = Cards(cards_path)
    corpus_part, tjson = build_corpus_part(cards, decks_db, edhrec_db, split, cache, workers)
    scores_part = build_scores_part(scores_db, corpus_part, edhrec_db, cards, cache)
    combo_part = build_combo_part(spellbook_raw, cache)
    testset = json.loads(tjson.read_text(encoding="utf-8"))
    similar_part = build_similar_part(cards_path, corpus_part, testset, cache)
    backend = SqliteBackend([corpus_part, scores_part, combo_part, similar_part])
    where = backend.tables()
    for table in CORPUS_TABLES:        # the leak-prone tables must be the train-only ones
        assert where.get(table) == "main", f"{table} is not served from the train-only part"
    testset["parts"] = [p.name for p in backend.parts]
    # Those with a complete train deck, as similar_deck_index has them; commander_train_decks
    # counts the decks cut short, too.
    testset["commanders_with_decks"] = {
        r[0] for r in backend.query("SELECT DISTINCT commander FROM eval_train_decks")}
    return backend, testset, cards
