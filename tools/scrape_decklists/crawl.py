"""EDHREC stats crawls + Archidekt date backfill (runner.py modes).

  edhrec-salt        json.edhrec.com/pages/top/salt.json — the Top-100 saltiest list
                     (ONE request) -> one `edhrec_salt` record.
  edhrec-cards       json.edhrec.com/pages/cards/<slug>.json per card -> `edhrec_card`
                     records {num_decks, rank, salt}. Priority = how many corpus decks
                     play the card (most-played first); cards fetched within the refresh
                     window (default 30 days) are skipped; resumable via a state file;
                     bounded by --max-minutes. RANDOM 6-60 s between requests (owner
                     rule 2026-11-28; see ratelimit.py).
  edhrec-commanders  json.edhrec.com/pages/commanders/<slug>.json per commander ->
                     `edhrec` records with the extended card fields + `stats`
                     (edhrec_commander_stats). Same window/state/minutes knobs; plain
                     6 s spacing (nightly, small).
  backfill-dates     archidekt.com/api/decks/<id>/ for undated Archidekt decks we
                     already hold -> `deck_date` records (createdAt, kind 'created';
                     also an id->date anchor). RANDOM 20-60 s between requests.

Permission: written grants in permissions.json (EDHREC 2026-11-24: whole site,
"plus whatever additional data your work calls for", 1 request / 6 s; Archidekt
2026-11-24, 1 request / 20 s). Every request goes through runner._get_json ->
runner._throttle (grant check, path scope, per-host interval, the 6 s floor, and
the cross-process limiter). Nothing here collects prices or personal data: the
EDHREC payloads carry a `prices` block, which is never copied.

Error classes (review H2/M11/M12): HTTP 404, and ONLY on json.edhrec.com card /
commander pages the exact S3 "AccessDenied" missing-object answer, mean "no such
page" (remembered for the refresh window). Any other 403, any 429, a refused
redirect, or MAX_CONSECUTIVE_MISSING "missing" answers in a row stop the step
(exit 1). A 200 answer without the expected block, or a commander page without
cards, is an error (counted; MAX_CONSECUTIVE_ERRORS in a row stop the step).

Exit codes: 0 ok (including "budget used up"); 1 the crawl stopped (see above).
"""

from __future__ import annotations

import bisect
import datetime as _dt
import http.client
import json
import os
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
from pathlib import Path

import deck_dates
import oracle_names
import ratelimit
import runner

EDHREC_JSON = "https://json.edhrec.com/pages"
SALT_URL = f"{EDHREC_JSON}/top/salt.json"
# Owner rule 2026-11-28: the large crawls wait a uniformly random 6-60 s between
# requests (never below the host grant minimum or the 6 s floor; ratelimit.gap_bounds).
CRAWL_MIN_INTERVAL_S = 6.0
CRAWL_MAX_INTERVAL_S = 60.0
CRAWL_JITTER = (CRAWL_MIN_INTERVAL_S, CRAWL_MAX_INTERVAL_S)
DEFAULT_REFRESH_DAYS = 30
MAX_CONSECUTIVE_ERRORS = 5
# A real block that happened to look exactly like S3's missing-object answer would
# make EVERY page "missing": stop after this many in a row instead of walking on.
MAX_CONSECUTIVE_MISSING = 25
PROGRESS_EVERY = 25
_REFUSED = (403, 429)
_NET_ERRORS = (urllib.error.URLError, OSError, ValueError, http.client.HTTPException)


class CrawlStop(RuntimeError):
    """The site refused us (403/429) or failures piled up: stop, exit non-zero."""


def _log(tag: str, msg: str) -> None:
    print(f"[{tag} {time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


# ── state files (small JSON, atomic replace) ────────────────────────────────────

def state_path(name: str) -> Path:
    return runner.CORPUS_DIR / f".{name}_state.json"


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as e:
        raise SystemExit(f"state file {path} is corrupt ({e}); fix or remove it")
    if not isinstance(data, dict):
        _log("state", f"WARNING {path} is not an object — starting from an empty state")
        return {}
    return data


def state_section(state: dict, key: str, path: Path | None = None) -> dict:
    """state[key] as {item: entry-dict}; malformed parts are dropped with a warning
    (an entry that is dropped simply counts as not fetched)."""
    sec = state.get(key)
    if not isinstance(sec, dict):
        if sec is not None:
            _log("state", f"WARNING {path or ''} [{key}] is not an object — reset")
        sec = {}
    bad = [k for k, v in sec.items() if not isinstance(k, str) or not isinstance(v, dict)]
    for k in bad:
        sec.pop(k, None)
    if bad:
        _log("state", f"WARNING {path or ''} [{key}]: dropped {len(bad)} malformed entries")
    state[key] = sec
    return sec


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _parse_iso(ts) -> _dt.datetime | None:
    """Aware UTC datetime, or None. Naive timestamps are taken as UTC; fractional
    seconds beyond microseconds are truncated (Python 3.10 fromisoformat rejects them)."""
    if not isinstance(ts, str) or not ts:
        return None
    t = re.sub(r"(\.\d{6})\d+", r"\1", ts.strip().replace("Z", "+00:00"))
    try:
        d = _dt.datetime.fromisoformat(t)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=_dt.timezone.utc)


def is_fresh(entry: dict | None, refresh_days: float, now: _dt.datetime) -> bool:
    if not isinstance(entry, dict):
        return False
    at = _parse_iso(entry.get("at"))
    if at is None:
        return False
    age = now - at
    return _dt.timedelta(0) <= age < _dt.timedelta(days=refresh_days)


# ── slugs ───────────────────────────────────────────────────────────────────────

def edhrec_slug(name: str) -> str:
    """EDHREC slug: accents folded, then runner.commander_to_slug
    ("Lim-Dûl's Vault" -> 'lim-duls-vault', "Kodama's Reach" -> 'kodamas-reach')."""
    folded = "".join(c for c in unicodedata.normalize("NFKD", name or "")
                     if not unicodedata.combining(c))
    return runner.commander_to_slug(folded)


def card_slug_candidates(name: str) -> list[str]:
    """Slugs to try, best first. EDHREC names transforming / modal DFCs and
    adventures by the FRONT face ('fable-of-the-mirror-breaker') and split cards by
    both halves ('fire-ice'); cards.json has no layout field, so for an `A // B`
    name we try the front face first and fall back to the joined slug (the response's
    card name is verified either way)."""
    if " // " in name:
        front = name.split(" // ", 1)[0]
        cands = [edhrec_slug(front), edhrec_slug(name)]
    else:
        cands = [edhrec_slug(name)]
    return list(dict.fromkeys(c for c in cands if c))


def _name_ok(requested: str, got: str | None, names: list | None = None) -> bool:
    """The page must be the requested card: its name (or its joined face names) equals
    the full requested name or its FRONT face — never just a back face / other half."""
    want = {oracle_names.norm(requested)}
    if " // " in requested:
        want.add(oracle_names.norm(requested.split(" // ", 1)[0]))
    faces = [n for n in (names or []) if isinstance(n, str) and n.strip()]
    have = {oracle_names.norm(got or "")}
    if faces:
        have.add(oracle_names.norm(" // ".join(faces)))
    have.discard("")
    return bool(want & have)


# ── fetch with error classification ─────────────────────────────────────────────

class _Errors:
    def __init__(self, tag: str):
        self.tag, self.consecutive, self.total = tag, 0, 0

    def ok(self) -> None:
        self.consecutive = 0

    def fail(self, what: str, e: BaseException) -> None:
        self.consecutive += 1
        self.total += 1
        _log(self.tag, f"ERROR {what}: {type(e).__name__}: {e} "
                       f"({self.consecutive} consecutive)")
        if self.consecutive >= MAX_CONSECUTIVE_ERRORS:
            raise CrawlStop(f"{self.consecutive} consecutive failures — stopping")


# The exact answer json.edhrec.com (S3 behind CloudFront) gives for a page that does
# not exist (captured 2026-11-28 for commanders/esika-queen-of-the-wild-the-prismatic-
# bridge.json: HTTP 403, Server: AmazonS3, Content-Type: application/xml).
_S3_MISSING_BODY = (b'<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>AccessDenied'
                    b'</Code><Message>Access Denied</Message></Error>')
_MISSING_OK_PATH = re.compile(r"^/pages/(cards|commanders)/[a-z0-9-]+\.json$")


def _is_missing_object(e: urllib.error.HTTPError, url: str) -> bool:
    """True ONLY for that exact S3 missing-object 403 on a json.edhrec.com card or
    commander page. Never for Archidekt, never for any other host/path/403 shape."""
    if e.code != 403:
        return False
    u = urllib.parse.urlparse(url)
    if (u.hostname or "").lower() != "json.edhrec.com" or not _MISSING_OK_PATH.match(u.path):
        return False
    hdrs = e.headers
    if hdrs is None or (hdrs.get("Server") or "") != "AmazonS3" or \
            "application/xml" not in (hdrs.get("Content-Type") or "").lower():
        return False
    try:
        body = e.read(4096) or b""
    except (OSError, ValueError, http.client.HTTPException):
        return False
    return body.strip() == _S3_MISSING_BODY


def _get(url: str, jitter=None):
    """runner._get_json; HTTP 404 or the exact S3 missing-object 403 -> None; any
    other 403, any 429, or a request refused by the permission gate -> CrawlStop;
    other errors raise (callers count them)."""
    try:
        return runner._get_json(url, jitter=jitter) if jitter else runner._get_json(url)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        if _is_missing_object(e, url):
            return None
        if e.code in _REFUSED:
            raise CrawlStop(f"HTTP {e.code} from {url} — the site is refusing us; stopping")
        raise
    except runner.SourceDisabled as e:
        raise CrawlStop(f"refused by the permission gate: {e}")


def _redirect_slug(data, section: str) -> str | None:
    """EDHREC aliases answer 200 {"redirect": "/<section>/<slug>"} (e.g. cards/fire ->
    /cards/fire-ice, verified 2026-11-28)."""
    r = data.get("redirect") if isinstance(data, dict) else None
    if isinstance(r, str) and r.startswith(f"/{section}/"):
        return r.rstrip("/").rsplit("/", 1)[-1] or None
    return None


def _card_block(data: dict) -> dict:
    try:
        card = data["container"]["json_dict"].get("card")
    except (KeyError, TypeError, AttributeError):
        return {}
    return card if isinstance(card, dict) else {}


# ── edhrec-salt ─────────────────────────────────────────────────────────────────

def parse_salt_list(data: dict) -> list[dict]:
    """Top-100 saltiest -> [{name, salt, num_decks, salt_rank}] in EDHREC's order
    (verified 2026-11-28: one cardlist of 100 cardviews, sorted by salt desc)."""
    try:
        cardlists = data["container"]["json_dict"]["cardlists"]
    except (KeyError, TypeError):
        raise ValueError("salt payload has no container.json_dict.cardlists")
    out: list[dict] = []
    for cl in cardlists if isinstance(cardlists, list) else []:
        for cv in (cl or {}).get("cardviews") or []:
            if isinstance(cv, dict) and cv.get("name"):
                out.append({"name": cv["name"], "salt": runner._num(cv.get("salt")),
                            "num_decks": runner._int(cv.get("num_decks")),
                            "salt_rank": len(out) + 1})
    if not out:
        raise ValueError("salt payload lists no cards")
    return out


def run_salt(corpus: "runner.Corpus") -> int:
    data = _get(SALT_URL)
    if data is None:
        raise CrawlStop(f"{SALT_URL} returned 404")
    cards = parse_salt_list(data)
    corpus.add_record("edhrec-stats", {"kind": "edhrec_salt",
                                       "fetched_at": deck_dates.utc_now_iso(),
                                       "cards": cards})
    _log("edhrec-salt", f"{len(cards)} cards (#1 {cards[0]['name']} salt {cards[0]['salt']})")
    return 0


# ── edhrec-cards ────────────────────────────────────────────────────────────────

def corpus_card_frequency(decks_db: Path, oracle: oracle_names.OracleNames) -> dict[str, int]:
    """oracle name -> number of corpus decks that play it (deck_cards presence)."""
    freq: dict[str, int] = {}
    if not Path(decks_db).exists():
        _log("edhrec-cards", f"WARNING {decks_db} missing — priority falls back to name order")
        return freq
    con = sqlite3.connect(f"file:{Path(decks_db).as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT card_name, COUNT(*) FROM deck_cards GROUP BY card_name")
        for name, n in rows:
            hit = oracle.match(name)
            if hit:
                freq[hit] = freq.get(hit, 0) + int(n)
    finally:
        con.close()
    return freq


def card_priority(oracle: oracle_names.OracleNames, freq: dict[str, int]) -> list[str]:
    """Most-played first, then by name. Basic lands are skipped (no useful stats)."""
    names = [n for n in oracle.names()
             if not oracle.type_line.get(n, "").startswith("Basic Land")]
    return sorted(names, key=lambda n: (-freq.get(n, 0), n))


def fetch_card(name: str, jitter=CRAWL_JITTER) -> tuple[dict | None, int]:
    """(edhrec_card record or None if EDHREC has no page, requests made).

    Raises ValueError for a 200 answer that is neither a card page nor an alias
    redirect (a challenge / error JSON must not be recorded as "no page")."""
    tried: list[str] = []
    queue = card_slug_candidates(name)
    requests = 0
    while queue and requests < 3:
        slug = queue.pop(0)
        if slug in tried:
            continue
        tried.append(slug)
        data = _get(f"{EDHREC_JSON}/cards/{slug}.json", jitter=jitter)
        requests += 1
        if data is None:
            continue
        card = _card_block(data)
        redirect = _redirect_slug(data, "cards")
        if not card and redirect:
            queue.insert(0, redirect)
            continue
        if not card:
            raise ValueError(f"cards/{slug}.json answered 200 without a card block "
                             f"(keys {sorted(data)[:6] if isinstance(data, dict) else type(data).__name__})")
        if not _name_ok(name, card.get("name"), card.get("names")):
            _log("edhrec-cards", f"slug {slug!r} answered {card.get('name')!r}, "
                                 f"not {name!r} — trying the next slug")
            continue
        return {"kind": "edhrec_card", "card_name": name, "edhrec_name": card.get("name"),
                "slug": slug, "num_decks": runner._int(card.get("num_decks")),
                "potential_decks": runner._int(card.get("potential_decks")),
                "rank": runner._int(card.get("rank")), "salt": runner._num(card.get("salt")),
                "fetched_at": deck_dates.utc_now_iso()}, requests
    return None, requests


def run_cards(corpus: "runner.Corpus", oracle: oracle_names.OracleNames, decks_db: Path,
              max_minutes: float, refresh_days: float = DEFAULT_REFRESH_DAYS,
              only: list[str] | None = None, max_cards: int | None = None,
              jitter=CRAWL_JITTER, state_file: Path | None = None,
              clock=time.monotonic) -> int:
    tag = "edhrec-cards"
    state_file = state_file or state_path("edhrec_cards")
    state = load_state(state_file)
    seen = state_section(state, "cards", state_file)
    now = _dt.datetime.now(_dt.timezone.utc)
    if only:
        todo, unmatched = [], 0
        for n in only:
            hit = oracle.match(n)
            if hit is None:
                unmatched += 1
                _log(tag, f"WARNING {n!r} is not a cards.json oracle name — skipped")
            else:
                todo.append(hit)
    else:
        todo = card_priority(oracle, corpus_card_frequency(decks_db, oracle))
    eligible = [n for n in todo if not is_fresh(seen.get(n), refresh_days, now)]
    _log(tag, f"{len(todo):,} cards in priority list, {len(todo) - len(eligible):,} fetched "
              f"within {refresh_days:g} days, {len(eligible):,} eligible; budget "
              f"{max_minutes:g} min, gap {jitter[0]:g}-{jitter[1]:g} s")
    start = clock()
    done = missing = requests = missing_run = 0
    errors = _Errors(tag)
    rc = 0
    try:
        for name in eligible:
            if (clock() - start) / 60.0 >= max_minutes:
                _log(tag, "minute budget used up")
                break
            if max_cards is not None and done + missing >= max_cards:
                break
            try:
                rec, n = fetch_card(name, jitter=jitter)
            except CrawlStop:
                raise
            except _NET_ERRORS as e:
                errors.fail(name, e)
                continue
            errors.ok()
            requests += n
            if rec is None:
                missing += 1
                missing_run += 1
                if missing_run >= MAX_CONSECUTIVE_MISSING:
                    raise CrawlStop(f"{missing_run} cards in a row had no page — treating "
                                    f"this as a block, not as missing pages")
                seen[name] = {"at": deck_dates.utc_now_iso(), "status": "not_found"}
                _log(tag, f"no EDHREC card page for {name!r} (slugs "
                          f"{card_slug_candidates(name)})")
            else:
                done += 1
                missing_run = 0
                corpus.add_record("edhrec-stats", rec)
                seen[name] = {"at": rec["fetched_at"], "status": "ok"}
            save_state(state_file, state)
            if (done + missing) % PROGRESS_EVERY == 0:
                _log(tag, f"progress: {done} fetched, {missing} not found, "
                          f"{errors.total} errors, {requests} requests, "
                          f"{(clock() - start) / 60:.1f} min")
    except CrawlStop as e:
        _log(tag, f"STOPPED: {e}")
        rc = 1
    _log(tag, f"done: {done} fetched, {missing} not found, {errors.total} errors, "
              f"{requests} requests in {(clock() - start) / 60:.1f} min; "
              f"{len(eligible) - done - missing:,} eligible cards left")
    ratelimit.log_jitter_summary()
    return rc


# ── edhrec-commanders ───────────────────────────────────────────────────────────

def corpus_commanders(decks_db: Path, top: int) -> list[str]:
    if not Path(decks_db).exists():
        return []
    con = sqlite3.connect(f"file:{Path(decks_db).as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT commander, COUNT(*) AS n FROM decks WHERE commander IS NOT NULL "
            "AND commander <> '' GROUP BY commander ORDER BY n DESC, commander LIMIT ?",
            (int(top),)).fetchall()
    finally:
        con.close()
    return [r[0] for r in rows]


def commander_slug_candidates(name: str, oracle: oracle_names.OracleNames | None) -> list[str]:
    """A single DFC commander ('Esika, Queen of the Wild // The Prismatic Bridge') is
    paged under its front face; anything else (incl. partner pairs 'A // B' that are
    not one card) keeps the existing runner slug."""
    hit = oracle.match(name) if oracle else None
    if hit and " // " in hit:
        return list(dict.fromkeys([edhrec_slug(hit.split(" // ", 1)[0]), edhrec_slug(hit)]))
    if "-" in name and " " not in name:  # already a slug (runner._edhrec_commander_url)
        return [name.lower()]  # json.edhrec.com is S3-backed and case-sensitive
    return [edhrec_slug(name)]


def _commander_ok(requested: str, slug: str, card: dict,
                  oracle: oracle_names.OracleNames | None) -> bool:
    """The page is the requested commander: its card name equals the requested name,
    the oracle name it resolves to, or that name's front face; a slug request must
    match the page's own slug."""
    got = card.get("name") if isinstance(card.get("name"), str) else ""
    if "-" in requested and " " not in requested:  # requested by slug
        return (slug == requested.lower()
                or card.get("slug") == requested.lower()
                or card.get("sanitized") == requested.lower())
    names = {requested}
    hit = oracle.match(requested) if oracle else None
    if hit:
        names.add(hit)
    return any(_name_ok(n, got, card.get("names")) for n in names)


def _fetch_commander_page(name: str, oracle, jitter) -> tuple[dict | None, str | None]:
    """(commander page, slug) or (None, None) when EDHREC has no page. Follows alias
    redirects; raises ValueError for a 200 that is neither a page nor a redirect, and
    for a page that is a different commander."""
    slugs = commander_slug_candidates(name, oracle)
    tried: list[str] = []
    while slugs and len(tried) < 3:
        slug = slugs.pop(0)
        if slug in tried:
            continue
        tried.append(slug)
        data = _get(f"{EDHREC_JSON}/commanders/{slug}.json", jitter=jitter)
        if data is None:
            continue
        card = _card_block(data)
        if card:
            if not _commander_ok(name, slug, card, oracle):
                raise ValueError(f"commanders/{slug}.json is {card.get('name')!r}, not {name!r}")
            return data, slug
        redirect = _redirect_slug(data, "commanders")
        if redirect:
            slugs.insert(0, redirect)
            if "-" in name and " " not in name:
                name = redirect  # a slug request follows its alias
            continue
        raise ValueError(f"commanders/{slug}.json answered 200 without a card block")
    return None, None


def run_commanders(corpus: "runner.Corpus", oracle: oracle_names.OracleNames | None,
                   names: list[str], max_minutes: float,
                   refresh_days: float = DEFAULT_REFRESH_DAYS, jitter=None,
                   state_file: Path | None = None, clock=time.monotonic) -> int:
    tag = "edhrec-commanders"
    state_file = state_file or state_path("edhrec_commanders")
    state = load_state(state_file)
    seen = state_section(state, "commanders", state_file)
    now = _dt.datetime.now(_dt.timezone.utc)
    eligible = [n for n in dict.fromkeys(names) if not is_fresh(seen.get(n), refresh_days, now)]
    _log(tag, f"{len(names):,} commanders, {len(eligible):,} eligible "
              f"(refresh window {refresh_days:g} days, budget {max_minutes:g} min)")
    start = clock()
    done = missing = 0
    errors = _Errors(tag)
    rc = 0
    try:
        for name in eligible:
            if (clock() - start) / 60.0 >= max_minutes:
                _log(tag, "minute budget used up")
                break
            try:
                data, slug = _fetch_commander_page(name, oracle, jitter)
                if data is not None:
                    display = runner._edhrec_display_name(data, name)
                    _, cards = runner._fetch_edhrec_from_blob(data, display)
                    stats = runner._edhrec_commander_stats(data)
                    if not cards:
                        raise ValueError(f"commanders/{slug}.json has a card block but no "
                                         f"cardlists")
            except CrawlStop:
                raise
            except _NET_ERRORS as e:
                errors.fail(name, e)
                continue
            if data is None:
                errors.ok()
                missing += 1
                seen[name] = {"at": deck_dates.utc_now_iso(), "status": "not_found"}
                _log(tag, f"no EDHREC commander page for {name!r}")
            else:
                fetched = deck_dates.utc_now_iso()
                if not corpus.add_edhrec(display, cards, stats=stats, fetched_at=fetched,
                                         force=True):
                    errors.fail(name, ValueError("commander record not written"))
                    continue
                errors.ok()
                seen[name] = {"at": fetched, "status": "ok"}
                done += 1
                _log(tag, f"{display}: {len(cards)} cards, num_decks {stats.get('num_decks')}, "
                          f"rank {stats.get('rank')}, salt {stats.get('salt')}")
            save_state(state_file, state)
    except CrawlStop as e:
        _log(tag, f"STOPPED: {e}")
        rc = 1
    _log(tag, f"done: {done} fetched, {missing} not found, {errors.total} errors in "
              f"{(clock() - start) / 60:.1f} min")
    ratelimit.log_jitter_summary()
    return rc


# ── backfill-dates (Archidekt) ──────────────────────────────────────────────────

def undated_archidekt(decks_db: Path) -> tuple[list[int], list[int]]:
    """(anchor ids with a real date, undated ids) among Archidekt decks we hold."""
    if not Path(decks_db).exists():
        return [], []
    con = sqlite3.connect(f"file:{Path(decks_db).as_posix()}?mode=ro", uri=True)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(decks)")}
        kind = "deck_date_kind" if "deck_date_kind" in cols else "NULL"
        rows = con.execute(f"SELECT deck_id, {kind} FROM decks WHERE source = 'archidekt'")
        anchors, undated = [], []
        for deck_id, k in rows:
            try:
                nid = int(str(deck_id).split(":", 1)[1])
            except (IndexError, ValueError):
                continue
            (anchors if k in deck_dates.REAL_KINDS else undated).append(nid)
    finally:
        con.close()
    return sorted(anchors), sorted(undated)


def pick_backfill(anchors: list[int], undated: list[int], budget: int,
                  skip: set[int] = frozenset()) -> list[int]:
    """Greedy: repeatedly take the undated id FARTHEST from any known anchor (ties ->
    lowest id), so with no anchors the OLDEST deck comes first, then the newest, then
    the biggest gaps — each request improves the id->date interpolation the most."""
    known = sorted(anchors)
    cands = sorted(i for i in set(undated) if i not in skip)
    picks: list[int] = []
    for _ in range(max(0, budget)):
        best, best_d = None, -1.0
        for i in cands:
            if not known:
                d = float("inf")
            else:
                k = bisect.bisect_left(known, i)
                d = min(abs(i - known[j]) for j in (k - 1, k) if 0 <= j < len(known))
            if d > best_d:
                best, best_d = i, d
        if best is None or best_d == 0:
            break
        picks.append(best)
        cands.remove(best)
        bisect.insort(known, best)
    return picks


def run_backfill_dates(corpus: "runner.Corpus", decks_db: Path, max_requests: int,
                       jitter=CRAWL_JITTER, state_file: Path | None = None,
                       ids: list[int] | None = None,
                       refresh_days: float = DEFAULT_REFRESH_DAYS) -> int:
    tag = "backfill-dates"
    state_file = state_file or state_path("backfill_dates")
    state = load_state(state_file)
    tried = state_section(state, "tried", state_file)
    anchors, undated = undated_archidekt(decks_db)
    now_dt = _dt.datetime.now(_dt.timezone.utc)
    skip = set()
    for k, v in tried.items():  # a miss is retried once the refresh window has passed
        if k.isdigit() and is_fresh(v, refresh_days, now_dt):
            skip.add(int(k))
    picks = ids if ids else pick_backfill(anchors, undated, max_requests, skip)
    _log(tag, f"{len(anchors):,} Archidekt decks dated, {len(undated):,} undated, "
              f"{len(skip):,} tried within {refresh_days:g} days; fetching {len(picks)} (budget {max_requests})")
    got = gone = 0
    errors = _Errors(tag)
    rc = 0
    try:
        for nid in picks[:max_requests]:
            try:
                data = _get(f"https://archidekt.com/api/decks/{nid}/", jitter=jitter)
            except CrawlStop:
                raise
            except _NET_ERRORS as e:
                errors.fail(f"archidekt:{nid}", e)
                continue
            errors.ok()
            now = deck_dates.utc_now_iso()
            meta = runner._archidekt_meta(data) if data else {}
            created = meta.get("deck_created")
            if not created:
                gone += 1
                tried[str(nid)] = {"at": now, "status": "not_found" if data is None
                                   else "no_created_at"}
            else:
                # createdAt only (kind 'created'): the card list we hold may predate
                # the deck's latest update, so updatedAt would misdate our content.
                out = {"deck_date": created, "deck_date_kind": deck_dates.KIND_CREATED,
                       "deck_created": created}
                if meta.get("deck_companion"):
                    out["deck_companion"] = meta["deck_companion"]
                corpus.add_deck_date(f"archidekt:{nid}", "archidekt", out, fetched_at=now)
                tried[str(nid)] = {"at": now, "status": "ok", "created": created}
                got += 1
                _log(tag, f"archidekt:{nid} created {created}")
            save_state(state_file, state)
    except CrawlStop as e:
        _log(tag, f"STOPPED: {e}")
        rc = 1
    _log(tag, f"done: {got} dated, {gone} gone/private, {errors.total} errors")
    ratelimit.log_jitter_summary()
    return rc
