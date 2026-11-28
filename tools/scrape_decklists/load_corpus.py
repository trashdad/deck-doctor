"""Load the scraped JSONL corpus into two SQLite databases.

The scraper (runner.py) emits durable, append-only, parallel-safe JSON-lines.
This step folds all of it into the two query-ready databases the SP3 mining
package reads:

  data/decks.sqlite     decks(deck_id, source, commander,
                              deck_date, deck_date_kind, deck_fetched_at, deck_companion)
                        deck_cards(deck_id, card_name)        -- normalized presence
                        corpus_meta(key, value)               -- loaded_at, newest_deck_date, deck_count
  data/edhrec.sqlite    edhrec_metrics(commander, card_name, synergy, inclusion,
                                       category, lift, num_decks, potential_decks, trend_zscore)
                        edhrec_commander_stats(commander, num_decks, rank, salt,
                                       bracket_counts, budget_counts, tag_counts,
                                       savedate_counts, similar, fetched_at)   -- JSON strings
                        edhrec_card_stats(card_name, num_decks, rank, salt, salt_rank, fetched_at)
                        edhrec_meta(key, value)               -- loaded_at, salt_list_fetched_at,
                                       card_stats_fetched_at_max, card_stats_count, commander_count

Schema changes are idempotent migrations (CREATE TABLE IF NOT EXISTS; ALTER TABLE
ADD COLUMN guarded by PRAGMA table_info): an existing DB keeps every row, new
columns start NULL and fill as records arrive.

Record kinds read (runner.py / crawl.py):
  deck        a decklist (+ optional deck_date, deck_date_kind, deck_created,
              deck_fetched_at, deck_companion)
  deck_date   date-only facts for a deck we hold (backfill-dates, listing rows)
  edhrec      a commander aggregate; with `fetched_at` it is a full SNAPSHOT (the
              commander's rows are replaced by the newest snapshot), without it a
              legacy record (rows upserted, as before); optional `stats`
  edhrec_salt the Top-100 saltiest list
  edhrec_card one card page's num_decks / rank / salt

EDHREC names are mapped onto cards.json oracle names (oracle_names.py — the
backend's rule: full name, else front face) in every edhrec table; unmatched
names are kept as given and counted in a log line. Deck card names are NOT
rewritten (scoring resolves them itself).

Deck dates: a real date from the source always wins (a content date 'updated'
beats a creation date 'created'; then the newest fetch). Decks without one get a
deterministic estimate on every load (deck_dates.py): Archidekt by deck id
('estimated_id', only with enough anchors), others by the newest FIRST-printing
date among their cards ('estimated_card_release' — a LOWER bound: the deck cannot
be older, but may be much newer). Estimates never replace a real date.

Idempotent and re-runnable: run it any time (including while a scrape is in
progress) to refresh the DBs from the current corpus. Computes NO statistics —
it only transcribes raw records; lift/synergy fusion lives in scoring/cooccurrence/.

Decks whose card names are JSON field names, or that have fewer than 2
names resolving against the cards table, are rejected and counted. An
accepted deck replaces that deck's card rows so a later good parse does
not keep an earlier shell. A field-name record also deletes stored
field-name rows for its deck (never real cards), and the deck itself if
no cards remain, so reloading the corpus cleans shells already stored.

Usage:
    python tools/scrape_decklists/load_corpus.py
    python tools/scrape_decklists/load_corpus.py --corpus data/decklists --out data
"""

from __future__ import annotations

import argparse
import datetime as _dt
import glob
import json
import sqlite3
import sys
import unicodedata
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import deck_dates  # noqa: E402
import oracle_names  # noqa: E402
import ratelimit  # noqa: E402  (exclusive_lock)

ROOT = Path(__file__).resolve().parents[2]

# JSON object keys the deckpreview parser used to store as card names.
# None of these are printed Magic card names (checked against the cards table).
FIELD_NAME_CARDS = frozenset({"cards", "commander", "commander_v2"})
# Junk guard, not a deck-size policy: a commander plus at least one other
# real card. "Any number of copies" decks (Relentless Rats, Rat Colony, ...)
# store as few as 2 distinct names. Deck-size filtering belongs in scoring.
MIN_RESOLVABLE_CARDS = 2

_DECK_COLUMNS = (("deck_date", "TEXT"), ("deck_date_kind", "TEXT"),
                 ("deck_fetched_at", "TEXT"), ("deck_companion", "TEXT"))
_METRIC_COLUMNS = (("category", "TEXT"), ("lift", "REAL"), ("num_decks", "INTEGER"),
                   ("potential_decks", "INTEGER"), ("trend_zscore", "REAL"))
_EST_KINDS = (deck_dates.KIND_EST_ID, deck_dates.KIND_EST_CARD)
_KIND_RANK_SQL = ("CASE deck_date_kind WHEN 'updated' THEN 2 WHEN 'created' THEN 1 "
                  "ELSE 0 END")


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=120)  # busy_timeout: wait for a concurrent writer
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def _add_columns(con: sqlite3.Connection, table: str, columns) -> None:
    have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    for name, decl in columns:
        if name not in have:
            try:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            except sqlite3.OperationalError as e:  # added meanwhile by another loader
                if "duplicate column" not in str(e).lower():
                    raise


# Every column of the tables this loader created (2026-11-28), so an older copy of
# any of them gains the missing ones instead of failing on insert (review M4).
_COMMANDER_STATS_COLUMNS = (("num_decks", "INTEGER"), ("rank", "INTEGER"), ("salt", "REAL"),
                            ("bracket_counts", "TEXT"), ("budget_counts", "TEXT"),
                            ("tag_counts", "TEXT"), ("savedate_counts", "TEXT"),
                            ("similar", "TEXT"), ("fetched_at", "TEXT"))
_CARD_STATS_COLUMNS = (("num_decks", "INTEGER"), ("rank", "INTEGER"), ("salt", "REAL"),
                       ("salt_rank", "INTEGER"), ("fetched_at", "TEXT"))


def _init_decks(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS decks (
            deck_id   TEXT PRIMARY KEY,
            source    TEXT NOT NULL,
            commander TEXT
        );
        CREATE TABLE IF NOT EXISTS deck_cards (
            deck_id   TEXT NOT NULL,
            card_name TEXT NOT NULL,
            PRIMARY KEY (deck_id, card_name)
        );
        CREATE INDEX IF NOT EXISTS idx_deck_cards_card ON deck_cards(card_name);
        CREATE TABLE IF NOT EXISTS corpus_meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )
    _add_columns(con, "decks", _DECK_COLUMNS)


def _init_edhrec(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS edhrec_metrics (
            commander TEXT NOT NULL,
            card_name TEXT NOT NULL,
            synergy   REAL,
            inclusion REAL,
            PRIMARY KEY (commander, card_name)
        );
        CREATE INDEX IF NOT EXISTS idx_edhrec_commander ON edhrec_metrics(commander);
        CREATE TABLE IF NOT EXISTS edhrec_commander_stats (
            commander       TEXT PRIMARY KEY,
            num_decks       INTEGER,
            rank            INTEGER,
            salt            REAL,
            bracket_counts  TEXT,
            budget_counts   TEXT,
            tag_counts      TEXT,
            savedate_counts TEXT,
            similar         TEXT,
            fetched_at      TEXT
        );
        CREATE TABLE IF NOT EXISTS edhrec_card_stats (
            card_name  TEXT PRIMARY KEY,
            num_decks  INTEGER,
            rank       INTEGER,
            salt       REAL,
            salt_rank  INTEGER,
            fetched_at TEXT
        );
        CREATE TABLE IF NOT EXISTS edhrec_meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )
    _add_columns(con, "edhrec_metrics", _METRIC_COLUMNS)
    _add_columns(con, "edhrec_commander_stats", _COMMANDER_STATS_COLUMNS)
    _add_columns(con, "edhrec_card_stats", _CARD_STATS_COLUMNS)


def _norm(name: str) -> str:
    """Accent/case-folded key. Same fold as scoring/cooccurrence/corpus.py:norm."""
    nfkd = unicodedata.normalize("NFKD", name or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower().strip()


def _resolvable_names(scores_db: Path | None) -> set[str] | None:
    """norm(card name) set from the SP2 cards table, or None if it cannot be read."""
    if scores_db is None or not scores_db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{scores_db.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        rows = con.execute("SELECT name FROM cards").fetchall()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    return {_norm(r[0]) for r in rows if r and r[0]}


def _clean_names(names) -> list[str]:
    if not isinstance(names, list):
        return []
    out: list[str] = []
    for n in names:
        if isinstance(n, str) and n.strip():
            out.append(n.strip())
    return list(dict.fromkeys(out))


def deck_rejection(names, resolvable: set[str] | None) -> str | None:
    """Why this deck must not be stored, or None if it is safe to load.

    Rejects a card_names dict (its keys are field names), any list that
    contains the field-name tokens, and any list with fewer than
    MIN_RESOLVABLE_CARDS names that resolve in `resolvable`. When the card
    table is unavailable, the size check uses distinct raw names so a
    3-token shell is still rejected.
    """
    if isinstance(names, dict):
        return "field_names"
    cleaned = _clean_names(names)
    if not cleaned:
        return "empty"
    if {n.casefold() for n in cleaned} & FIELD_NAME_CARDS:
        return "field_names"
    if resolvable is None:
        n_res = len(cleaned)
    else:
        n_res = len({n for n in cleaned if _norm(n) in resolvable})
    if n_res < MIN_RESOLVABLE_CARDS:
        return "too_few_resolvable"
    return None


# ── names ───────────────────────────────────────────────────────────────────────

class _Namer:
    """EDHREC name -> oracle name, counting distinct unmatched names per table."""

    def __init__(self, oracle: oracle_names.OracleNames | None):
        self.oracle = oracle
        self.unmatched: dict[str, set[str]] = {}

    def __call__(self, name: str, table: str) -> str:
        if self.oracle is None or not isinstance(name, str):
            return name
        canon, ok = self.oracle.canonical(name)
        if not ok:
            self.unmatched.setdefault(table, set()).add(name)
        return canon

    def report(self) -> str:
        if self.oracle is None:
            return "names: cards file unavailable — EDHREC names kept as given (not matched)"
        parts = [f"{t}={len(s):,}" for t, s in sorted(self.unmatched.items())] or ["none"]
        return "unmatched EDHREC names kept as given: " + ", ".join(parts)


def _canonicalise_existing(con: sqlite3.Connection, oracle) -> int:
    """One-shot migration of rows stored before names were matched (front-face names
    such as 'Fable of the Mirror-Breaker' -> the oracle name). Idempotent."""
    if oracle is None:
        return 0
    changed = 0
    other = {"card_name": "commander", "commander": "card_name"}
    for col in ("card_name", "commander"):
        for (name,) in con.execute(f"SELECT DISTINCT {col} FROM edhrec_metrics").fetchall():
            canon, ok = oracle.canonical(name)
            if ok and canon != name:
                # A row already stored under the canonical name was written by the
                # name-matching loader, i.e. later: keep it, drop the old-name twin.
                # (UPDATE OR REPLACE would delete the canonical row instead — review M3.)
                o = other[col]
                changed += con.execute(
                    f"DELETE FROM edhrec_metrics WHERE {col} = ? AND EXISTS (SELECT 1 FROM "
                    f"edhrec_metrics m WHERE m.{col} = ? AND m.{o} = edhrec_metrics.{o})",
                    (name, canon)).rowcount
                changed += con.execute(
                    f"UPDATE edhrec_metrics SET {col} = ? WHERE {col} = ?",
                    (canon, name)).rowcount
    return changed


def _json_text(v) -> str | None:
    return None if v is None else json.dumps(v, ensure_ascii=False, sort_keys=True)


# ── deck dates ──────────────────────────────────────────────────────────────────

class _DeckFacts:
    """Per-deck date/companion facts gathered from deck + deck_date records."""

    def __init__(self):
        self.real: dict[str, tuple] = {}       # deck_id -> (rank, fetched, date, kind)
        self.fetched: dict[str, str] = {}      # deck_id -> newest deck_fetched_at
        self.companion: dict[str, tuple] = {}  # deck_id -> (fetched, name)
        self.anchors: dict[int, str] = {}      # archidekt id -> createdAt date

    def add(self, deck_id: str, source: str, rec: dict) -> None:
        fetched = rec.get("deck_fetched_at") if isinstance(rec.get("deck_fetched_at"), str) else ""
        if fetched and fetched > self.fetched.get(deck_id, ""):
            self.fetched[deck_id] = fetched
        date = deck_dates.iso_date(rec.get("deck_date"))
        kind = rec.get("deck_date_kind")
        if date and kind in deck_dates.REAL_KINDS:
            cand = (deck_dates.KIND_RANK[kind], fetched, date, kind)
            if cand > self.real.get(deck_id, (-1, "", "", "")):
                self.real[deck_id] = cand
        created = deck_dates.iso_date(rec.get("deck_created"))
        if created and source == "archidekt":
            try:
                self.anchors[int(deck_id.split(":", 1)[1])] = created
            except (IndexError, ValueError):
                pass
        comp = rec.get("deck_companion")
        if isinstance(comp, str) and comp.strip():
            cand = (fetched, comp.strip())
            if cand >= self.companion.get(deck_id, ("", "")):
                self.companion[deck_id] = cand


def _apply_deck_dates(con: sqlite3.Connection, facts: _DeckFacts,
                      oracle: oracle_names.OracleNames | None, min_anchors: int,
                      today: _dt.date) -> dict:
    con.execute("UPDATE decks SET deck_date = NULL, deck_date_kind = NULL "
                f"WHERE deck_date_kind IN ({','.join('?' * len(_EST_KINDS))})", _EST_KINDS)
    con.executemany(
        "UPDATE decks SET deck_fetched_at = ? WHERE deck_id = ? "
        "AND (deck_fetched_at IS NULL OR deck_fetched_at < ?)",
        [(f, d, f) for d, f in facts.fetched.items()])
    # A real date replaces NULL or a real date of the same or lower rank.
    con.executemany(
        f"UPDATE decks SET deck_date = ?, deck_date_kind = ? WHERE deck_id = ? "
        f"AND {_KIND_RANK_SQL} <= ?",
        [(date, kind, d, rank) for d, (rank, _f, date, kind) in facts.real.items()])
    con.executemany("UPDATE decks SET deck_companion = ? WHERE deck_id = ?",
                    [(name, d) for d, (_f, name) in facts.companion.items()])

    # Anchors: JSONL createdAt facts plus stored 'created' dates (survive a pruned JSONL).
    anchors = dict(facts.anchors)
    for deck_id, date in con.execute(
            "SELECT deck_id, deck_date FROM decks WHERE source = 'archidekt' "
            "AND deck_date_kind = 'created'"):
        try:
            anchors.setdefault(int(deck_id.split(":", 1)[1]), date)
        except (IndexError, ValueError):
            continue
    interp = deck_dates.build_id_interpolator(anchors, min_anchors, today)
    n_id = n_card = n_left = 0
    if interp is None:
        n_left += con.execute("SELECT COUNT(*) FROM decks WHERE source = 'archidekt' "
                              "AND deck_date IS NULL").fetchone()[0]
        print(f"deck dates: {len(anchors):,} Archidekt anchors < minimum {min_anchors} — "
              f"no id estimates (undated Archidekt decks stay NULL)")
    else:
        rows = []
        for deck_id, fetched in con.execute(
                "SELECT deck_id, deck_fetched_at FROM decks WHERE source = 'archidekt' "
                "AND deck_date IS NULL").fetchall():
            try:
                nid = int(deck_id.split(":", 1)[1])
            except (IndexError, ValueError):
                n_left += 1
                continue
            est = interp.estimate(nid)
            cap = deck_dates.iso_date(fetched)
            rows.append((min(est, cap) if cap else est, deck_dates.KIND_EST_ID, deck_id))
        con.executemany("UPDATE decks SET deck_date = ?, deck_date_kind = ? WHERE deck_id = ?",
                        rows)
        n_id = len(rows)

    if oracle is None:
        n_left += con.execute("SELECT COUNT(*) FROM decks WHERE source <> 'archidekt' "
                              "AND deck_date IS NULL").fetchone()[0]
        print("deck dates: cards file unavailable — no card-release estimates")
    else:
        # deck -> its cards' oracle names; deck_dates.newest_card_release picks the date
        # (first printing when cards.json has first_released_at: a LOWER bound).
        canon: dict[str, str | None] = {}  # deck card name -> oracle name, once per name
        by_deck: dict[str, list[str]] = {}
        cur = con.execute(
            "SELECT dc.deck_id, dc.card_name FROM deck_cards dc JOIN decks d "
            "ON d.deck_id = dc.deck_id WHERE d.source <> 'archidekt' AND d.deck_date IS NULL")
        for deck_id, name in cur:
            if name not in canon:
                canon[name] = oracle.match(name)
            if canon[name]:
                by_deck.setdefault(deck_id, []).append(canon[name])
        newest: dict[str, str] = {}
        for deck_id, names in by_deck.items():
            d = deck_dates.newest_card_release(names, oracle.released)
            if d:
                newest[deck_id] = d
        fetched_by = dict(con.execute(
            "SELECT deck_id, deck_fetched_at FROM decks WHERE source <> 'archidekt' "
            "AND deck_date IS NULL").fetchall())
        rows = []
        for deck_id, d in newest.items():
            cap = min(x for x in (deck_dates.iso_date(fetched_by.get(deck_id)),
                                  today.isoformat()) if x)
            rows.append((min(d, cap), deck_dates.KIND_EST_CARD, deck_id))
        con.executemany("UPDATE decks SET deck_date = ?, deck_date_kind = ? WHERE deck_id = ?",
                        rows)
        n_card = len(rows)
        n_left += len(fetched_by) - len(newest)
    counts = dict(con.execute(
        "SELECT COALESCE(deck_date_kind, 'none'), COUNT(*) FROM decks GROUP BY 1").fetchall())
    print(f"deck dates: {counts} (anchors {len(anchors):,}; estimated now: id={n_id:,}, "
          f"card_release={n_card:,}; still undated {n_left:,})")
    return {"date_kinds": counts, "date_anchors": len(anchors)}


# ── load ────────────────────────────────────────────────────────────────────────

def load(corpus_dir: Path, out_dir: Path, scores_db: Path | None = None,
         cards_path: Path | None = None,
         min_date_anchors: int = deck_dates.DEFAULT_MIN_ANCHORS,
         today: _dt.date | None = None) -> dict:
    """`cards_path` (cards.json) enables EDHREC name matching and card-release date
    estimates; None skips both (main() passes the default path)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    decks_con = _connect(out_dir / "decks.sqlite")
    edhrec_con = _connect(out_dir / "edhrec.sqlite")
    _init_decks(decks_con)
    _init_edhrec(edhrec_con)
    today = today or _dt.datetime.now(_dt.timezone.utc).date()
    loaded_at = deck_dates.utc_now_iso()

    if scores_db is None:
        scores_db = ROOT / "data" / "scores.sqlite"
    resolvable = _resolvable_names(scores_db)
    if resolvable is None:
        print("resolver: cards table unavailable; "
              "too-few guard counts distinct names")
    else:
        print(f"resolver: {len(resolvable):,} card names")
    oracle = oracle_names.load_or_none(cards_path)
    if oracle is not None:
        print(f"names: {len(oracle):,} oracle names from {cards_path}")
    namer = _Namer(oracle)
    renamed = _canonicalise_existing(edhrec_con, oracle)
    if renamed:
        print(f"names: {renamed:,} stored edhrec_metrics rows renamed to oracle names")

    n_decks = n_cards = n_edhrec_rows = n_edhrec_cmdrs = skipped = 0
    rejected = n_field = n_few = 0
    purged_decks = purged_rows = 0
    n_date_recs = n_stale_edhrec = 0
    facts = _DeckFacts()
    applied: dict[str, str] = {}             # commander -> fetched_at of applied snapshot
    cmd_stats: dict[str, tuple] = {}         # commander -> (fetched_at, stats)
    salt_list: tuple[str, list] | None = None
    card_pages: dict[str, dict] = {}         # oracle name -> newest edhrec_card record
    field_marks = ",".join("?" * len(FIELD_NAME_CARDS))
    files = sorted(glob.glob(str(corpus_dir / "*.jsonl")))
    for fp in files:
        with open(fp, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    skipped += 1
                    continue
                if not isinstance(rec, dict):
                    skipped += 1
                    continue
                kind = rec.get("kind")
                if kind == "deck":
                    deck_id = rec.get("deck_id")
                    raw_names = rec.get("card_names")
                    if not deck_id or raw_names is None:
                        skipped += 1
                        continue
                    reason = deck_rejection(raw_names, resolvable)
                    if reason == "empty":
                        skipped += 1
                        continue
                    if reason:
                        rejected += 1
                        if reason == "field_names":
                            n_field += 1
                            # Clean a shell stored by the pre-fix loader: drop
                            # only field-name rows, then the deck if it is empty.
                            purged_rows += decks_con.execute(
                                f"DELETE FROM deck_cards WHERE deck_id = ? "
                                f"AND lower(card_name) IN ({field_marks})",
                                (deck_id, *sorted(FIELD_NAME_CARDS)),
                            ).rowcount
                            purged_decks += decks_con.execute(
                                "DELETE FROM decks WHERE deck_id = ? AND NOT EXISTS "
                                "(SELECT 1 FROM deck_cards WHERE deck_id = ?)",
                                (deck_id, deck_id),
                            ).rowcount
                        else:
                            n_few += 1
                        continue
                    names = _clean_names(raw_names)
                    # Upsert, not INSERT OR REPLACE: a replace would wipe the date
                    # columns a previous load (or a deck_date record) filled in.
                    decks_con.execute(
                        "INSERT INTO decks (deck_id, source, commander) VALUES (?,?,?) "
                        "ON CONFLICT(deck_id) DO UPDATE SET source = excluded.source, "
                        "commander = excluded.commander",
                        (deck_id, rec.get("source", ""), rec.get("commander")),
                    )
                    # Replace the card set. INSERT OR IGNORE alone kept field-name
                    # rows forever after a later good parse (and the reverse).
                    decks_con.execute("DELETE FROM deck_cards WHERE deck_id = ?", (deck_id,))
                    decks_con.executemany(
                        "INSERT OR IGNORE INTO deck_cards (deck_id, card_name) VALUES (?,?)",
                        [(deck_id, name) for name in names],
                    )
                    facts.add(deck_id, rec.get("source", ""), rec)
                    n_decks += 1
                    n_cards += len(names)
                elif kind == "deck_date":
                    deck_id = rec.get("deck_id")
                    if not isinstance(deck_id, str) or not deck_id:
                        skipped += 1
                        continue
                    facts.add(deck_id, rec.get("source") or deck_id.split(":", 1)[0], rec)
                    n_date_recs += 1
                elif kind == "edhrec":
                    commander = rec.get("commander")
                    cards = rec.get("cards") or []
                    if not commander or not cards:
                        skipped += 1
                        continue
                    commander = namer(commander, "commander")
                    fetched = rec.get("fetched_at") if isinstance(rec.get("fetched_at"), str) else ""
                    if fetched < applied.get(commander, ""):
                        n_stale_edhrec += 1  # an older snapshot than one already applied
                        continue
                    if fetched:  # a dated record is a full snapshot of the page
                        edhrec_con.execute("DELETE FROM edhrec_metrics WHERE commander = ?",
                                           (commander,))
                    applied[commander] = fetched
                    rows = [(commander, namer(c.get("name"), "edhrec_metrics"),
                             c.get("synergy"), c.get("inclusion"), c.get("category"),
                             c.get("lift"), c.get("num_decks"), c.get("potential_decks"),
                             c.get("trend_zscore"))
                            for c in cards if isinstance(c, dict) and c.get("name")]
                    edhrec_con.executemany(
                        "INSERT OR REPLACE INTO edhrec_metrics (commander, card_name, synergy, "
                        "inclusion, category, lift, num_decks, potential_decks, trend_zscore) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", rows)
                    n_edhrec_rows += len(rows)
                    n_edhrec_cmdrs += 1
                    stats = rec.get("stats")
                    if isinstance(stats, dict) and stats and \
                            fetched >= cmd_stats.get(commander, ("",))[0]:
                        cmd_stats[commander] = (fetched, stats)
                elif kind == "edhrec_salt":
                    fetched = rec.get("fetched_at") or ""
                    if isinstance(rec.get("cards"), list) and \
                            (salt_list is None or fetched >= salt_list[0]):
                        salt_list = (fetched, rec["cards"])
                elif kind == "edhrec_card":
                    name = rec.get("card_name")
                    if not isinstance(name, str) or not name:
                        skipped += 1
                        continue
                    name = namer(name, "edhrec_card_stats")
                    if (rec.get("fetched_at") or "") >= (card_pages.get(name) or {}).get(
                            "fetched_at", ""):
                        card_pages[name] = rec
                else:
                    skipped += 1

    date_stats = _apply_deck_dates(decks_con, facts, oracle, min_date_anchors, today)
    newest = decks_con.execute(
        "SELECT MAX(deck_date) FROM decks WHERE deck_date_kind IN ('updated', 'created')"
    ).fetchone()[0]
    uniq_decks = decks_con.execute("SELECT COUNT(*) FROM decks").fetchone()[0]
    decks_con.executemany("INSERT OR REPLACE INTO corpus_meta (key, value) VALUES (?, ?)", [
        ("loaded_at", loaded_at), ("newest_deck_date", newest), ("deck_count", str(uniq_decks))])

    edhrec_con.executemany(
        "INSERT OR REPLACE INTO edhrec_commander_stats (commander, num_decks, rank, salt, "
        "bracket_counts, budget_counts, tag_counts, savedate_counts, similar, fetched_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(c, s.get("num_decks"), s.get("rank"), s.get("salt"),
          _json_text(s.get("bracket_counts")), _json_text(s.get("budget_counts")),
          _json_text(s.get("tag_counts")), _json_text(s.get("savedate_counts")),
          _json_text(s.get("similar")), f or None)
         for c, (f, s) in cmd_stats.items()])
    n_card_stats = _load_card_stats(edhrec_con, salt_list, card_pages, namer)

    meta = {
        "loaded_at": loaded_at,
        "salt_list_fetched_at": salt_list[0] if salt_list else _meta(edhrec_con, "salt_list_fetched_at"),
        "card_stats_fetched_at_max": edhrec_con.execute(
            "SELECT MAX(fetched_at) FROM edhrec_card_stats").fetchone()[0],
        "card_stats_count": str(edhrec_con.execute(
            "SELECT COUNT(*) FROM edhrec_card_stats").fetchone()[0]),
        "commander_count": str(edhrec_con.execute(
            "SELECT COUNT(DISTINCT commander) FROM edhrec_metrics").fetchone()[0]),
    }
    edhrec_con.executemany("INSERT OR REPLACE INTO edhrec_meta (key, value) VALUES (?, ?)",
                           list(meta.items()))

    decks_con.commit()
    edhrec_con.commit()
    print(f"rejected decks: {rejected:,} "
          f"(field_names={n_field:,}, too_few_resolvable={n_few:,})")
    print(f"purged shells: {purged_decks:,} decks, {purged_rows:,} field-name rows")
    print(f"edhrec: {len(cmd_stats):,} commander stats, {n_card_stats:,} card stats rows "
          f"written, salt list {'from ' + salt_list[0] if salt_list else 'none in corpus'}; "
          f"{n_stale_edhrec:,} older commander snapshots skipped")
    print(namer.report())
    # de-duplicated totals from the DB (the corpus may carry repeat deck_ids
    # across batches; INSERT OR REPLACE collapses them)
    uniq_cmdrs = int(meta["commander_count"])
    decks_con.close()
    edhrec_con.close()
    return {
        "files": len(files),
        "deck_records_read": n_decks, "unique_decks": uniq_decks,
        "edhrec_records_read": n_edhrec_cmdrs, "unique_commanders": uniq_cmdrs,
        "edhrec_metric_rows": n_edhrec_rows, "skipped": skipped,
        "rejected_decks": rejected,
        "rejected_field_names": n_field,
        "rejected_too_few_resolvable": n_few,
        "purged_shell_decks": purged_decks,
        "purged_field_name_rows": purged_rows,
        "deck_date_records_read": n_date_recs,
        "commander_stats": len(cmd_stats),
        "card_stats_rows": n_card_stats,
        "unmatched_names": {t: len(s) for t, s in namer.unmatched.items()},
        "newest_deck_date": newest,
        **date_stats,
    }


def _meta(con: sqlite3.Connection, key: str) -> str | None:
    row = con.execute("SELECT value FROM edhrec_meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _load_card_stats(con: sqlite3.Connection, salt_list, card_pages: dict, namer) -> int:
    """edhrec_card_stats from the newest salt list + the newest page per card.

    salt_rank comes ONLY from the newest Top-100 list (cleared for every other card);
    num_decks / salt come from whichever of (card page, salt list) is newer; rank
    from the card page (EDHREC card pages carry no rank for most cards: NULL)."""
    salt_by: dict[str, dict] = {}
    salt_at = ""
    if salt_list:
        salt_at = salt_list[0]
        for e in salt_list[1]:
            if isinstance(e, dict) and e.get("name"):
                salt_by.setdefault(namer(e["name"], "edhrec_card_stats"), e)
        con.execute("UPDATE edhrec_card_stats SET salt_rank = NULL")
    rows = []
    for name in set(salt_by) | set(card_pages):
        page, s = card_pages.get(name), salt_by.get(name)
        page_at = (page or {}).get("fetched_at") or ""
        use_page = page is not None and (s is None or page_at >= salt_at)
        src = page if use_page else s
        fetched = max(page_at if page else "", salt_at if s else "") or None
        rows.append((name, src.get("num_decks"), (page or {}).get("rank"), src.get("salt"),
                     s.get("salt_rank") if s else None, fetched))
    con.executemany(
        "INSERT INTO edhrec_card_stats (card_name, num_decks, rank, salt, salt_rank, fetched_at) "
        "VALUES (?,?,?,?,?,?) ON CONFLICT(card_name) DO UPDATE SET "
        "num_decks = excluded.num_decks, rank = COALESCE(excluded.rank, edhrec_card_stats.rank), "
        "salt = excluded.salt, salt_rank = excluded.salt_rank, fetched_at = excluded.fetched_at",
        rows)
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser(description="Load JSONL corpus into decks.sqlite + edhrec.sqlite")
    ap.add_argument("--corpus", default=str(ROOT / "data" / "decklists"))
    ap.add_argument("--out", default=str(ROOT / "data"))
    ap.add_argument("--scores", default=str(ROOT / "data" / "scores.sqlite"),
                    help="scores sqlite whose cards.name column resolves card names")
    ap.add_argument("--cards", default=str(oracle_names.default_cards_path()),
                    help="cards.json: EDHREC name matching + card-release date estimates "
                         "(default $SIMMANDER_CARDS or data/cards.json); must exist")
    ap.add_argument("--min-date-anchors", type=int, default=deck_dates.DEFAULT_MIN_ANCHORS,
                    help="Archidekt decks with a known createdAt needed before ids are "
                         "turned into estimated dates")
    args = ap.parse_args()
    cards = Path(args.cards)
    if not cards.is_file():  # a configured live card file that is missing must not be
        print(f"load_corpus: cards file {cards} not found "  # silently replaced (H4)
              f"(set SIMMANDER_CARDS or --cards)", file=sys.stderr)
        return 2
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    # One loader at a time per output dir (review M4): migrations and the two DBs.
    with ratelimit.exclusive_lock(out / ".load_corpus.lock", timeout=3600):
        stats = load(Path(args.corpus), out, scores_db=Path(args.scores),
                     cards_path=cards, min_date_anchors=args.min_date_anchors)
    print(f"decks.sqlite:  {stats['unique_decks']:,} unique decks "
          f"({stats['deck_records_read']:,} records read)")
    print(f"edhrec.sqlite: {stats['unique_commanders']:,} commanders, "
          f"{stats['edhrec_metric_rows']:,} metric rows")
    print(f"files: {stats['files']}  |  skipped lines: {stats['skipped']:,}  |  "
          f"rejected decks: {stats['rejected_decks']:,}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
