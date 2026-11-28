"""Weekly bulk exports for simmander: builder CLI + conditional/range file serving.

    python -m app.v1_simmander.export [--out-dir DIR] [--only commander-cards|decklists]

Builds, into DECKDOCTOR_EXPORT_DIR (default /var/lib/deck-doctor/exports/), ONE
consistent generation of:

  commander-cards.jsonl / .jsonl.gz   header line + one line per commander: the
                                      /commanders/{key}/cards payload for ALL cards
                                      (summary + similar neighbours included; the
                                      `edhrec` sub-objects only when
                                      DECKDOCTOR_SERVE_EDHREC is not off at build time)
  decklists.jsonl.gz                  header line + one line per corpus deck
  commander-similar.json              the similarity index /commanders/{key}/similar serves

Line 1 of each .jsonl is {"schema_version", "kind", "data_as_of", "count", ...}; `count`
is the number of lines that follow.

Publication protocol: every file of the generation is written into a private staging
directory inside the export dir (temp file + fsync + rename), then VERIFIED (each
header count against the lines actually present, the similarity index against the
commander file) and the tables the build read are checked unchanged (their oids:
tools/load_to_postgres.py recreates tables on reload). Only then is each file renamed
into place (same filesystem: atomic per file, the whole set within milliseconds). Any
failure leaves the previous generation untouched and exits non-zero (OnFailure alert);
a reload seen mid-build triggers one rebuild with a fresh Context.

Reads Postgres only (read-only transactions), never the network. Memory stays bounded:
commanders are processed one at a time (pass 1 spills the payloads to a temp file;
pass 2 adds neighbours), decklists stream from a server-side cursor ordered by deck_id.
Files are 0640 (the unit's UMask 0027 / StateDirectoryMode 0750 keep the dir private).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import email.utils
import gzip
import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path
from typing import IO, Iterator

from . import settings
from .service import (SCHEMA_VERSION, SIMILAR_FILE, SIMILAR_IN_PAYLOAD, SRC_CARDS, SRC_CORPUS,
                      Context, iter_commander_names)
from .stats import SIMILARITY_KEEP, SIMILARITY_TOP_CARDS, similarity, synergy_vector

log = logging.getLogger("deckdoctor.export")

COMMANDER_CARDS = "commander-cards.jsonl"
COMMANDER_CARDS_GZ = "commander-cards.jsonl.gz"
DECKLISTS_GZ = "decklists.jsonl.gz"
# Every table either builder reads; a reload of any of them mid-build is detected.
GUARD_TABLES = ["corpus_decks", "corpus_deck_cards", "corpus_meta", "edhrec_metrics",
                "edhrec_commander_stats", "edhrec_card_stats", "edhrec_meta"]
MIN_CARDS = 10000          # the live cards.json has ~32k; fewer means a broken card layer
FILE_MODE = 0o640
SIMILARITY_FORMULA = (f"cosine over v[card] = max(0, corpus_synergy) for each commander's top "
                      f"{SIMILARITY_TOP_CARDS} positive-synergy cards (commander cards excluded); "
                      f"commanders with deck_count >= min_decks only; top {SIMILARITY_KEEP} kept")


class ExportError(RuntimeError):
    pass


def _dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def _utcnow() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z")


# ---- atomic files ---------------------------------------------------------------

def _fsync_dir(d: Path) -> None:
    if os.name != "posix":
        return
    fd = os.open(str(d), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def atomic_file(path: Path) -> Iterator[IO[bytes]]:
    """Write to a sibling temp file; on success fsync + rename over `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    fh = tmp.open("wb")
    try:
        yield fh
        fh.flush()
        os.fsync(fh.fileno())
        fh.close()
        with contextlib.suppress(OSError):
            os.chmod(tmp, FILE_MODE)
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    except BaseException:
        fh.close()
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


@contextlib.contextmanager
def _gzip_writer(raw: IO[bytes]) -> Iterator[IO[bytes]]:
    gz = gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6)
    try:
        yield gz
    finally:
        gz.close()


# ---- builders (write into a staging dir) --------------------------------------------

def build_commander_cards(ctx: Context, out_dir: Path) -> dict:
    t0 = time.monotonic()
    names = iter_commander_names(ctx)
    min_decks = settings.synergy_min_decks()
    edhrec = settings.serve_edhrec()
    as_of = ctx.corpus_as_of()
    ctx.baseline()                                       # one global pass, timed separately
    t_base = time.monotonic() - t0
    pass1 = out_dir / f".commander-cards.pass1.tmp-{os.getpid()}"
    out_dir.mkdir(parents=True, exist_ok=True)
    vectors: dict[str, dict[str, float]] = {}
    deck_counts: dict[str, int] = {}
    n = rows = 0
    try:
        with pass1.open("w", encoding="utf-8") as fh:
            for i, name in enumerate(names, start=1):
                ck = ctx.make_key([name])
                p = ctx.commander_cards(ck, 0.0, None, 0, include_edhrec=True,
                                        with_similar=False, use_cache=False)
                deck_counts[name] = p["deck_count"]
                if p["deck_count"] >= min_decks:
                    vectors[name] = synergy_vector(p["cards"])
                rows += len(p["cards"])
                fh.write(_dumps({"schema_version": SCHEMA_VERSION, **p}) + "\n")
                n += 1
                if i % 500 == 0:
                    log.info("commander-cards pass 1: %d/%d commanders", i, len(names))
        t_pass1 = time.monotonic() - t0
        neighbours = similarity(vectors)
        t_sim = time.monotonic() - t0
        sim_refs = {}
        for a, nb in neighbours.items():
            sim_refs[a] = [{"key": ctx.cards.key_part(b), **ctx.cards.ref(b), "score": s,
                            "deck_count": deck_counts.get(b, 0)} for b, s in nb]
        sim_doc = {"schema_version": SCHEMA_VERSION, "kind": "commander-similar",
                   "data_as_of": as_of, "built_at": _utcnow(), "min_decks": min_decks,
                   "formula": SIMILARITY_FORMULA, "count": len(sim_refs),
                   "neighbours": sim_refs}
        with atomic_file(out_dir / SIMILAR_FILE) as fh:
            fh.write(_dumps(sim_doc).encode("utf-8"))
        header = {"schema_version": SCHEMA_VERSION, "kind": "commander-cards",
                  "data_as_of": as_of, "count": n, "built_at": _utcnow(),
                  "edhrec_included": edhrec,
                  "sources": f"{SRC_CORPUS} {SRC_CARDS}",
                  "similarity_formula": SIMILARITY_FORMULA}
        written = 0
        with atomic_file(out_dir / COMMANDER_CARDS) as plain, \
                atomic_file(out_dir / COMMANDER_CARDS_GZ) as raw_gz, \
                _gzip_writer(raw_gz) as gz, pass1.open(encoding="utf-8") as src:
            first = (_dumps(header) + "\n").encode("utf-8")
            plain.write(first)
            gz.write(first)
            for line in src:
                p = json.loads(line)
                name = p["commanders"][0]["name"]
                if name in sim_refs:
                    p["similar"], p["similar_reason"] = sim_refs[name][:SIMILAR_IN_PAYLOAD], None
                else:
                    p["similar"] = None
                    p["similar_reason"] = f"similarity needs at least {min_decks} decks"
                b = (_dumps(p) + "\n").encode("utf-8")
                plain.write(b)
                gz.write(b)
                written += 1
            if written != n:                              # raise BEFORE the files close
                raise ExportError(f"commander-cards: wrote {written} lines, header says {n}")
    finally:
        with contextlib.suppress(OSError):
            pass1.unlink()
    t_all = time.monotonic() - t0
    stats = {"commanders": n, "card_rows": rows, "similarity_commanders": len(vectors),
             "seconds_baseline": round(t_base, 1), "seconds_pass1": round(t_pass1, 1),
             "seconds_similarity": round(t_sim - t_pass1, 1), "seconds_total": round(t_all, 1),
             "bytes_jsonl": (out_dir / COMMANDER_CARDS).stat().st_size,
             "bytes_gz": (out_dir / COMMANDER_CARDS_GZ).stat().st_size}
    log.info("commander-cards: %s", stats)
    return stats


def build_decklists(ctx: Context, out_dir: Path) -> dict:
    t0 = time.monotonic()
    sel, extra = ctx.deck_select()
    qcol = ctx._qty_col()
    qsel = f", dc.{qcol}" if qcol else ""
    as_of = ctx.corpus_as_of()
    n = cards = 0
    # No other ctx.repo query may run inside this block: the CLI shares one
    # connection, and a Repo.cursor() would roll the snapshot back.
    with ctx.repo.snapshot() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(DISTINCT deck_id), COUNT(*) FILTER (WHERE deck_id IS NULL), "
                    "COUNT(deck_id) FROM corpus_decks")
        total, nulls, nonnull = (int(x) for x in cur.fetchone())
        cur.close()
        if nulls or nonnull != total:
            log.warning("decklists: corpus_decks has %d NULL deck_id rows (skipped) and %d "
                        "duplicated deck_id rows (merged)", nulls, nonnull - total)
        header = {"schema_version": SCHEMA_VERSION, "kind": "decklists",
                  "data_as_of": as_of, "count": total, "built_at": _utcnow(),
                  "sources": f"{SRC_CORPUS} {SRC_CARDS}"}
        named = conn.cursor(name="v1_simmander_export_decklists")
        named.itersize = 20000
        named.execute(f"SELECT {sel}, dc.card_name{qsel} FROM corpus_decks d "
                      "LEFT JOIN corpus_deck_cards dc ON dc.deck_id = d.deck_id "
                      "WHERE d.deck_id IS NOT NULL "
                      f"ORDER BY {sel}")
        width = 3 + len(extra)
        with atomic_file(out_dir / DECKLISTS_GZ) as raw, _gzip_writer(raw) as gz:
            gz.write((_dumps(header) + "\n").encode("utf-8"))
            have = False
            cur_id, cur_row, card_rows, seen = None, None, [], set()

            def flush() -> None:
                nonlocal n, cards
                deck = ctx.build_deck(cur_row, extra, card_rows, bool(qcol))
                gz.write((_dumps(deck) + "\n").encode("utf-8"))
                n += 1
                cards += len(deck["cards"])

            for row in named:
                if not have or row[0] != cur_id:
                    if have:
                        flush()
                    have = True
                    cur_id, cur_row, card_rows, seen = row[0], row[:width], [], set()
                cr = row[width:]
                if cr[0] is not None and cr not in seen:      # duplicate deck rows repeat cards
                    seen.add(cr)
                    card_rows.append(cr)
            if have:
                flush()
            if n != total:                                   # raise BEFORE the file closes
                raise ExportError(f"decklists: wrote {n} decks but the snapshot counted {total}")
        named.close()
    stats = {"decks": n, "card_rows": cards, "seconds_total": round(time.monotonic() - t0, 1),
             "bytes_gz": (out_dir / DECKLISTS_GZ).stat().st_size}
    log.info("decklists: %s", stats)
    return stats


# ---- verification + publication ---------------------------------------------------------

def _verify_lines(path: Path, kind: str) -> tuple[dict, list[str]]:
    """Re-read a staged .jsonl(.gz): header kind/count must match the body; returns the
    header and (for commander-cards) the commander names in order."""
    opener = gzip.open if path.suffix == ".gz" else open
    names: list[str] = []
    with opener(path, "rt", encoding="utf-8") as fh:
        header = json.loads(fh.readline())
        n = 0
        for line in fh:
            n += 1
            if kind == "commander-cards":
                names.append(json.loads(line)["commanders"][0]["name"])
    if header.get("kind") != kind or header.get("count") != n:
        raise ExportError(f"{path.name}: header {header.get('kind')}/{header.get('count')} "
                          f"but the file holds {n} {kind} lines")
    return header, names


def verify_generation(stage: Path, only: str | None) -> list[str]:
    """Check the staged set; return the file names to publish."""
    files: list[str] = []
    if only in (None, "commander-cards"):
        h1, names = _verify_lines(stage / COMMANDER_CARDS, "commander-cards")
        h2, names_gz = _verify_lines(stage / COMMANDER_CARDS_GZ, "commander-cards")
        if (h1, names) != (h2, names_gz):
            raise ExportError("commander-cards .jsonl and .jsonl.gz differ")
        sim = json.loads((stage / SIMILAR_FILE).read_text(encoding="utf-8"))
        if sim.get("count") != len(sim.get("neighbours") or {}) or \
                not set(sim["neighbours"]) <= set(names) or sim.get("data_as_of") != h1.get(
                    "data_as_of"):
            raise ExportError("commander-similar.json is inconsistent with commander-cards")
        files += [COMMANDER_CARDS_GZ, COMMANDER_CARDS, SIMILAR_FILE]
    if only in (None, "decklists"):
        _verify_lines(stage / DECKLISTS_GZ, "decklists")
        files.insert(0, DECKLISTS_GZ)
    return files


def publish(stage: Path, out_dir: Path, files: list[str]) -> None:
    for name in files:
        with contextlib.suppress(OSError):
            os.chmod(stage / name, FILE_MODE)
        os.replace(stage / name, out_dir / name)
    _fsync_dir(out_dir)


def check_cards(ctx: Context, min_cards: int) -> None:
    n = len(ctx.cards)
    log.info("card catalog: %d names", n)
    if n < min_cards:
        raise ExportError(f"card catalog has {n} names (< {min_cards}): cards.json missing, "
                          "empty or half-promoted — refusing to export")


def build(ctx_factory, out_dir: Path, only: str | None = None, min_cards: int = MIN_CARDS,
          before_publish=None) -> dict:
    """Build one generation into a staging dir, verify it, then publish it as a set.
    Redone once (fresh Context) if a table it read was reloaded mid-build."""
    out_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(out_dir, 0o750)
    for attempt in (1, 2):
        ctx = ctx_factory()
        check_cards(ctx, min_cards)
        stage = out_dir / f".staging-{os.getpid()}-{attempt}"
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir()
        try:
            before = ctx.repo.table_oids(GUARD_TABLES)
            stats: dict = {}
            if only in (None, "commander-cards"):
                stats["commander_cards"] = build_commander_cards(ctx, stage)
            if only in (None, "decklists"):
                stats["decklists"] = build_decklists(ctx, stage)
            files = verify_generation(stage, only)
            if ctx.repo.table_oids(GUARD_TABLES) != before:
                log.warning("tables were reloaded during export attempt %d; rebuilding", attempt)
                continue
            if before_publish is not None:
                before_publish(stage)
            publish(stage, out_dir, files)
            return stats
        finally:
            shutil.rmtree(stage, ignore_errors=True)
    raise ExportError("tables changed during two consecutive export builds; "
                      "previous exports left in place")


def _cli_context() -> Context:
    import psycopg2

    from .. import config
    from .cardindex import CardIndex
    from .repo import Repo

    @contextlib.contextmanager
    def connect():
        conn = psycopg2.connect(config.DATABASE_URL)
        try:
            yield conn
        finally:
            conn.close()

    # One shared connection for the builder's many small read-only queries; timeouts off.
    return Context(Repo(connect=_SharedConn(connect).get, statement_timeout_ms=0),
                   CardIndex.from_json(config.CARDS_PATH))


class _SharedConn:
    """Reuse one connection across the builder's many small read-only queries."""

    def __init__(self, connect):
        self._connect = connect
        self._cm = None
        self._conn = None

    @contextlib.contextmanager
    def get(self):
        if self._conn is None or self._conn.closed:
            self._cm = self._connect()
            self._conn = self._cm.__enter__()
        yield self._conn


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build the /v1/simmander bulk exports.")
    ap.add_argument("--out-dir", default=None, help=f"default ${settings.EXPORT_DIR_ENV} "
                                                     f"or {settings.DEFAULT_EXPORT_DIR}")
    ap.add_argument("--only", choices=["commander-cards", "decklists"], default=None)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")
    out_dir = Path(args.out_dir) if args.out_dir else settings.export_dir()
    try:
        stats = build(_cli_context, out_dir, args.only)
    except Exception as exc:  # noqa: BLE001 — log the cause, exit non-zero (OnFailure)
        log.error("export FAILED, previous files left in place: %s: %s",
                  type(exc).__name__, exc)
        return 1
    log.info("export done into %s: %s", out_dir, stats)
    return 0


# ---- serving helpers ---------------------------------------------------------------------

def read_header(fh: IO[bytes], gz: bool) -> dict:
    """Header object (line 1) read from an ALREADY OPEN file; rewinds it afterwards, so
    the header, the stat and the streamed body all come from the same inode."""
    try:
        if gz:
            with gzip.GzipFile(fileobj=fh, mode="rb") as g:
                line = g.readline(1 << 16)
        else:
            line = fh.readline(1 << 16)
        return json.loads(line or b"{}")
    except (OSError, ValueError, EOFError):
        return {}
    finally:
        fh.seek(0)


def etag_for(st: os.stat_result) -> str:
    return f'"{st.st_size:x}-{st.st_mtime_ns:x}"'


def _parse_http_date(value: str) -> _dt.datetime | None:
    try:
        d = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if d is None:
        return None
    return d if d.tzinfo else d.replace(tzinfo=_dt.timezone.utc)


def not_modified(headers, etag: str, mtime: float) -> bool:
    inm = headers.get("if-none-match")
    if inm is not None:
        tags = [t.strip() for t in inm.split(",")]
        return "*" in tags or any(t.removeprefix("W/") == etag for t in tags)
    ims = headers.get("if-modified-since")
    if ims:
        since = _parse_http_date(ims)
        return since is not None and int(mtime) <= int(since.timestamp())
    return False


def parse_range(headers, size: int, etag: str, mtime: float) -> tuple[int, int] | None | str:
    """(start, end) inclusive for a satisfiable single byte range; None = send the whole
    file (no/ignored Range, If-Range mismatch, multi-range, bad syntax); "unsatisfiable"
    -> 416."""
    rng = headers.get("range")
    if not rng:
        return None
    if_range = headers.get("if-range")
    if if_range:
        if_range = if_range.strip()
        if if_range.startswith(('"', 'W/"')):
            if if_range != etag:                 # strong comparison only
                return None
        else:
            d = _parse_http_date(if_range)
            if d is None or int(mtime) > int(d.timestamp()):
                return None
    unit, _, spec = rng.partition("=")
    if unit.strip().lower() != "bytes" or "," in spec:
        return None
    first, dash, last = spec.strip().partition("-")
    if not dash:
        return None
    try:
        if first == "":
            n = int(last)
            if n <= 0:
                return "unsatisfiable"
            start, end = max(0, size - n), size - 1
        else:
            start = int(first)
            end = int(last) if last else size - 1
            if start < 0 or (last and end < start):
                return None
            if start >= size:
                return "unsatisfiable"
            end = min(end, size - 1)
    except ValueError:
        return None
    if size == 0 or start >= size:
        return "unsatisfiable"
    return start, end


if __name__ == "__main__":
    raise SystemExit(main())
