"""Resumable decklist-corpus harness for the SP3 co-occurrence pipeline.

This is the *acquisition* layer. It does ONE thing: fetch raw decklists from
public sources and append them to the corpus as dumb JSON-lines. It computes
NO statistics — lift / synergy / anything numeric is the job of
`scoring/cooccurrence/` (deterministic, tested), never of this script and never
of the LLM driving it.

Corpus contract (see docs/superpowers/specs/2026-06-09-decklist-cooccurrence-design.md §3):

  Deck record:
    {"kind": "deck", "deck_id": "<source>:<nativeid>", "source": "...",
     "commander": "<name|null>", "card_names": ["...", ...]}

  EDHREC aggregate record:
    {"kind": "edhrec", "commander": "<name>",
     "cards": [{"name": "...", "synergy": <float>, "inclusion": <float>}, ...]}

Output: append-only to data/decklists/<source>-<batch>.jsonl. Dedup by deck_id
via data/decklists/.seen_deck_ids (one id per line). Re-running is safe: already
-seen decks are skipped, so the corpus only grows.

PERMISSION GATE (2026-11-25): requests to edhrec.com / archidekt.com /
moxfield.com (and their subdomains) raise SourceDisabled unless an individual
permission grant from that site is on file in permissions.json. We work with
each site individually instead of relying on robots.txt: for testing and
development only, robots.txt is ignored and it WILL be respected in the future
(docs/robots-policy-2026-11-25.md; background: docs/plans/2026-11-24-edhrec-compliance.md).
TappedOut IS permitted (2026-11-25): docs/permissions/tappedout-2026-11-25.md —
they allow scraping but said Cloudflare is our issue to solve (the nodriver
browser transport below handles that) and we cap it at 1 request / 30 s.
Deckstats, AetherHub and ManaStack have NOT been contacted yet (paused) — do
not run them until we have talked to them.

Usage (historical; the EDHREC / Archidekt / Moxfield commands below now exit 2):
    python tools/scrape_decklists/runner.py archidekt --ids 23059828,12345678   # DISABLED
    python tools/scrape_decklists/runner.py archidekt --id 23059828 --batch hand  # DISABLED
    # newest-first corpus growth (biases toward the current meta; resumable):
    python tools/scrape_decklists/runner.py recent --recent-source archidekt --max 1000  # DISABLED
    python tools/scrape_decklists/runner.py recent --recent-source tappedout --max 1000
    python tools/scrape_decklists/runner.py recent --recent-source deckstats --max 1000
    python tools/scrape_decklists/runner.py recent --recent-source aetherhub --max 1000
    python tools/scrape_decklists/runner.py recent --recent-source manastack --max 1000
    python tools/scrape_decklists/runner.py recent --resume --max 2000   # continue a deep walk
    # commander-breadth discovery (not date-ordered):
    python tools/scrape_decklists/runner.py seeds --top 200 --decks-per 40  # DISABLED (EDHREC)
    # moxfield / edhrec sources: DISABLED (see the compliance doc above).

New sources (2026-06-11):
  tappedout  — TappedOut.net EDH listing + ?fmt=txt text export per deck
               Listing: tappedout.net/mtg-decks/search/?q=&format=edh&order=-date_updated&p=N
               Deck:    tappedout.net/mtg-decks/<slug>/?fmt=txt
  deckstats  — Deckstats.net EDH/Commander listing (cloudscraper) + JSON API per deck
               Listing: deckstats.net/decks/f/edh-commander/?page=N  (HTML, cloudflare)
               Deck:    deckstats.net/api.php?action=get_deck&id_type=saved&owner_id=OID&id=DID&response_type=json
  aetherhub  — AetherHub.com featured Commander listing (POST DataTables API, cloudscraper)
               Listing: aetherhub.com/Meta/FetchMetaListAdv?formatId=3  (POST, 17 featured decks)
               Deck:    aetherhub.com/Deck/FetchMtgaDeckJson?deckId=N&langId=0&simple=False
               NOTE: AetherHub's public listing is a curated 17-deck meta showcase.  We page
               through it using popular card searches to widen coverage.
  manastack  — ManaStack.com (React SPA) random-sample of recent Commander decks
               Deck:    manastack.com/api/deck?id=N  (Commander formatId=4)
               Listing: no public listing API — we scan recent IDs in descending order with
               a stride that balances coverage vs. wasted requests (most IDs are Casual/private).
"""

from __future__ import annotations

import argparse
import atexit
import json
import math
import os
import queue
import random
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:  # sibling modules (ratelimit, deck_dates, ...)
    sys.path.insert(0, str(_HERE))

import deck_dates  # noqa: E402
import egress  # noqa: E402
import ratelimit  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
CORPUS_DIR = ROOT / "data" / "decklists"
SEEN_FILE = CORPUS_DIR / ".seen_deck_ids"
# Cross-process per-host limiter state (see ratelimit.py). Shared by every scraper
# process on the box, so two concurrent runs jointly keep each site's granted rate.
_RATELIMIT_DIR = Path(os.environ.get("DECKDOCTOR_RATELIMIT_DIR")
                      or (ROOT / "data" / ".ratelimit"))

# Politeness: public APIs, identify ourselves, throttle PER HOST so independent
# hosts proceed in parallel. Intervals reflect each host's tolerance: EDHREC's
# json endpoint is CDN-backed (lenient); edhrec.com/api and the deck sites are
# dynamic (more conservative). A worker pool overlaps network latency; the
# per-host limiter keeps us polite regardless of pool size.
_UA = "Simmander-SP3/0.1 (research; co-occurrence mining)"
_HOST_INTERVAL = {
    "json.edhrec.com": 0.3,   # static CDN JSON — tolerant
    "edhrec.com": 0.5,        # deckpreview API — moderate
    "archidekt.com": 0.7,
    "api2.moxfield.com": 1.2,  # Cloudflare-gated — gentle
    # New sources (2026-06-11) — conservative intervals per host tolerance
    "tappedout.net": 30.0,    # permitted (2026-11-25); courtesy cap 1 req / 30 s — Cloudflare is ours to solve
    "deckstats.net": 1.5,     # Cloudflare-lite; API is tolerant but be conservative
    "aetherhub.com": 2.0,     # Cloudflare-gated, DataTable POST API
    "manastack.com": 2.5,     # React SPA with no public listing; scan slowly
}
_DEFAULT_INTERVAL = 1.0
# Blanket politeness floor (2026-11-25): never more than one request per 6 seconds to ANY host,
# matching the rate EDHREC approved. Per-host values above and grants in permissions.json
# can only make it slower, never faster.
MIN_REQUEST_INTERVAL_S = 6.0

# ── Permission gate (2026-11-25; grant-based for EVERY host since 2026-11-28) ───
# A request goes out ONLY to a host covered by an individual written permission on
# file in tools/scrape_decklists/permissions.json. We do not rely on robots.txt: for
# testing and development only, robots.txt is ignored and it WILL be respected in the
# future. Instead we contact each website individually and work with them directly —
# see docs/robots-policy-2026-11-25.md and docs/plans/2026-11-24-edhrec-compliance.md.
# Sites we have not talked to (Deckstats, AetherHub, ManaStack, anything else) have no
# grant and are refused; their parse helpers are kept for the tests and for history.
# Enable a host only after talking to that site: add a grant (no code edit). A grant
# needs host, granted_by, date, evidence (a path to the saved permission) and
# min_interval_s (finite, > 0); it may narrow the scope with allowed_path_prefixes (a
# list of "/..." strings) and set user_agent (a string). A grant with a missing or
# malformed field is REJECTED with a loud error (fail closed): no grant, no access.
_BLOCKED_HOSTS = ("edhrec.com", "archidekt.com", "moxfield.com")  # historical; all hosts need a grant
_SOURCE_HOSTS = {"archidekt": "archidekt.com", "moxfield": "moxfield.com",
                 "edhrec": "edhrec.com", "seeds": "edhrec.com",  # seeds = EDHREC-driven
                 "tappedout": "tappedout.net", "deckstats": "deckstats.net",
                 "aetherhub": "aetherhub.com", "manastack": "manastack.com"}
_COMPLIANCE_DOC = "docs/plans/2026-11-24-edhrec-compliance.md"
_PERMISSIONS_FILE = Path(os.environ.get("DECKDOCTOR_SCRAPE_PERMISSIONS")
                         or Path(__file__).with_name("permissions.json"))
_GRANT_REQUIRED = ("host", "granted_by", "date", "evidence", "min_interval_s")
_MAX_GRANT_INTERVAL_S = 3600.0  # ratelimit.MAX_GAP_S


class SourceDisabled(RuntimeError):
    """Raised instead of making a request to a host disabled for compliance."""


def _grant_problem(g) -> str | None:
    """Why this grant must be rejected, or None when it is well-formed."""
    if not isinstance(g, dict):
        return "not an object"
    for k in _GRANT_REQUIRED:
        v = g.get(k)
        if v is None or (isinstance(v, str) and not v.strip()):
            return f"missing {k}"
    for k in ("host", "granted_by", "date", "evidence"):
        if not isinstance(g[k], str):
            return f"{k} is not a string"
    host = g["host"].lower().strip().rstrip(".")
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host):
        return f"host {g['host']!r} is not a plain domain"
    v = g["min_interval_s"]
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)             or not 0 < v <= _MAX_GRANT_INTERVAL_S:
        return f"min_interval_s {v!r} is not a finite number in (0, {_MAX_GRANT_INTERVAL_S:g}]"
    if "allowed_path_prefixes" in g:
        pre = g["allowed_path_prefixes"]
        if not isinstance(pre, list) or not pre or not all(
                isinstance(x, str) and x.startswith("/") and ".." not in x for x in pre):
            return "allowed_path_prefixes must be a non-empty list of '/...' strings"
    if "user_agent" in g and (not isinstance(g["user_agent"], str) or not g["user_agent"].strip()):
        return "user_agent must be a non-empty string"
    return None


def _load_grants(path: Path | None = None) -> dict[str, dict]:
    """host -> grant, from the permissions file. A missing/corrupt file yields no grants;
    a malformed grant is rejected loudly (fail closed)."""
    path = path or _PERMISSIONS_FILE
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8")).get("grants", [])
    except (OSError, ValueError, AttributeError) as e:
        print(f"[permissions] ERROR cannot read {path} ({e}) — NO host is permitted",
              file=sys.stderr)
        return {}
    out: dict[str, dict] = {}
    for g in raw if isinstance(raw, list) else []:
        why = _grant_problem(g)
        if why:
            print(f"[permissions] ERROR rejecting grant ({why}): {g!r}", file=sys.stderr)
            continue
        out[str(g["host"]).lower().strip().rstrip(".")] = g
    return out


_GRANTS: dict[str, dict] = _load_grants()


def _matches(host: str, base: str) -> bool:
    return host == base or host.endswith("." + base)


def _grant_for(host: str) -> dict | None:
    host = (host or "").lower().rstrip(".")
    for base, g in _GRANTS.items():
        if _matches(host, base):
            return g
    return None


def _host_disabled(host: str) -> bool:
    """True unless a well-formed grant covers this host. Every host, no exceptions."""
    return _grant_for(host) is None


def _source_disabled(source: str | None) -> bool:
    base = _SOURCE_HOSTS.get(source or "")
    return bool(base) and _host_disabled(base)


def _norm_path(path: str) -> str:
    """'/pages/../api/x/' -> '/api/x/' (dot segments resolved, trailing slash kept)."""
    import posixpath
    p = posixpath.normpath("/" + (path or "").lstrip("/"))
    if p.startswith("//"):
        p = "/" + p.lstrip("/")
    if (path or "").endswith("/") and not p.endswith("/"):
        p += "/"
    return p


def _check_path(host: str, path: str | None) -> None:
    g = _grant_for(host)
    prefixes = (g or {}).get("allowed_path_prefixes")
    if g and prefixes and path is not None and             not any(_norm_path(path).startswith(p) for p in prefixes):
        raise SourceDisabled(
            f"{host}{path} is outside the granted scope {prefixes}; see {_COMPLIANCE_DOC}")


_host_lock = threading.Lock()
_host_last: dict[str, float] = {}

# ── Cloudscraper session (shared, lazy-init) ──────────────────────────────────
# Used by Cloudflare-gated sites (Deckstats, AetherHub, ManaStack). TappedOut
# moved to the nodriver browser transport below (2026-11-25): its interactive
# challenge defeats cloudscraper. Falls back gracefully if cloudscraper is not
# installed (callers catch exceptions).
_cs_lock = threading.Lock()
_cs_session = None   # type: ignore[assignment]


def _cloudscraper() -> "cloudscraper.CloudScraper":  # noqa: F821
    global _cs_session
    if _cs_session is None:
        with _cs_lock:
            if _cs_session is None:
                import cloudscraper as _cs  # type: ignore[import]
                sess = _cs.create_scraper()
                sess.headers.update({"User-Agent": _UA})
                _cs_session = sess
    return _cs_session


def _cs_request(method: str, url: str, timeout: int = 30, **kwargs) -> "requests.Response":  # noqa: F821
    """cloudscraper request through the same gate as _get_json: automatic redirects
    off, every hop re-gated (grant, scope, slot), same site only, capped."""
    kwargs["allow_redirects"] = False
    u = _gate_url(url)
    first_key = _limiter_key(u.hostname or "")
    cur, hops = url, 0
    while True:
        host = urllib.parse.urlparse(cur).hostname or ""
        eg = egress.pick(host)
        try:
            r = getattr(_cloudscraper(), method)(
                cur, timeout=timeout,
                proxies={"http": eg.url, "https": eg.url} if eg.url else None,
                **kwargs)
        except Exception:
            egress.report_failure(eg, host)
            print(f"[egress] {host} via {eg.name}: transport error", file=sys.stderr)
            raise
        if r.status_code in egress.COOL_CODES:
            egress.cool(eg, host, egress.COOL_SECONDS, f"HTTP {r.status_code}")
            print(f"[egress] {host} via {eg.name}: HTTP {r.status_code}", file=sys.stderr)
        else:
            egress.report_success(eg, host)
        if r.status_code not in _REDIRECT_CODES:
            return r
        hops += 1
        cur = _redirect_target(cur, r.headers.get("Location"), first_key, hops)
        _gate_url(cur)
        if method == "post" and r.status_code in (301, 302, 303):
            method = "get"
            kwargs.pop("json", None)
            kwargs.pop("data", None)


def _cs_get(url: str, timeout: int = 30, **kwargs) -> "requests.Response":  # noqa: F821
    """GET via cloudscraper (gated, see _cs_request). Returns the Response object."""
    return _cs_request("get", url, timeout=timeout, **kwargs)


def _cs_post(url: str, timeout: int = 30, **kwargs) -> "requests.Response":  # noqa: F821
    """POST via cloudscraper (gated, see _cs_request)."""
    return _cs_request("post", url, timeout=timeout, **kwargs)


# ── TappedOut transport (real Chrome via nodriver) ────────────────────────────
# TappedOut granted us permission to scrape (docs/permissions/tappedout-2026-11-25.md)
# but serves an interactive Cloudflare challenge that neither cloudscraper nor
# curl_cffi TLS impersonation can clear (both return HTTP 403 "Just a moment...").
# They told us Cloudflare is our issue to solve, so we use nodriver — a ready-made
# browser-automation utility — to drive the real installed Chrome over CDP. One
# shared browser session serves every TappedOut request in the run (cookies and
# fingerprint persist past the challenge), and the 1-request-per-30-seconds
# courtesy cap is enforced by _throttle() on top of this transport.
#
# If nodriver is missing or Chrome cannot start, _tappedout_get() falls back to
# cloudscraper (which TappedOut's current challenge rejects) so the harness still
# degrades to logged skips instead of crashing.
#
# nodriver 0.5.x also has a double-listener race in Connection.aopen (two CDP
# listener tasks on one websocket → concurrent recv() → websockets 15+ assertion
# storm) and its listener spins forever on any error; _patch_nodriver() fixes
# both before Chrome starts.
#
# On datacenter IPs (simtrack) the challenge is INTERACTIVE: it shows the
# "Verify you are human" checkbox and waits for a click. _navigate_tappedout()
# clicks it automatically via trusted CDP mouse events (see
# _click_cloudflare_checkbox); a persistent profile with a human-cleared
# cf_clearance cookie skips the checkbox entirely between runs.
#
# Env: DECKDOCTOR_TAPPEDOUT_HEADLESS=1        → run Chrome headless (server runs)
#      DECKDOCTOR_TAPPEDOUT_USER_DATA_DIR=…   → persist the browser profile so the
#                                               Cloudflare clearance cookie survives
#                                               between runs (default: fresh temp)
#      Egress: one STICKY pick per browser session from the IP-rotation roster
#              (egress.py); on transport failure the restart rotates the IP.
#              A fresh-IP-per-connection proxy would break the challenge, so
#              iproyal entries get a _session-…_lifetime-… sticky suffix.

_TAPPEDOUT_HEADLESS = os.environ.get("DECKDOCTOR_TAPPEDOUT_HEADLESS") == "1"
_TAPPEDOUT_USER_DATA_DIR = os.environ.get("DECKDOCTOR_TAPPEDOUT_USER_DATA_DIR") or None

_to_start_lock = threading.Lock()
_to_ready = threading.Event()
_to_failed: bool | None = None   # None = untried, False = browser up, True = unavailable
_to_queue: queue.Queue | None = None
_to_thread: threading.Thread | None = None
_to_egress: "egress.Egress | None" = None   # the browser session's sticky outbound path
_to_generation = 0          # bumped per browser session; a restart names the session it ends
_to_avoid: set[str] = set()  # egresses that already failed the page being retried
_to_stop: threading.Event | None = None   # set when the current session is closing
# A restart waits for the session's in-flight page (one 60 s navigation + challenge
# slack) before a new Chrome may start: two Chromes must never load pages at once.
_TAPPEDOUT_RESTART_JOIN = 90.0
_TAPPEDOUT_BRIDGE_POLL = 1.0   # how often a waiting fetch checks that its session lives
_to_browser = None             # the current session's nodriver Browser (force-stop on hang)
# One TappedOut page gets up to this many browser sessions, each on a different egress
# (each attempt claims its own courtesy-rate slot). Measured 2026-12-01: single
# attempts fail at random (Cloudflare never clears) even on lanes that work a minute
# earlier or later, so one retry on another IP is what keeps the nightly walk alive.
_TAPPEDOUT_ATTEMPTS = 3


_nodriver_patched = False
_nodriver_patch_lock = threading.Lock()


def _patch_nodriver() -> None:
    """Two nodriver 0.5.x fixes, applied once before Chrome starts:

    1. Connection.aopen() can be entered twice for the same connection — two
       concurrent send()s on a fresh connection, or a reconnect while the old
       listener is still alive — and each entry spawns a new CDP listener task
       without cancelling the previous one. Two listeners then call ws.recv()
       concurrently, which websockets 15+ rejects (its frame queue asserts a
       single waiter). Serialize aopen with a lock and cancel any previous
       listener before opening a replacement socket.

    2. Connection._listener() catches every exception and loops forever. When
       websockets' frame-queue waiter gets stuck (e.g. the loop is torn down
       while a recv is pending), the listener re-raises the same assertion in a
       tight loop and floods stderr without ever failing the connection. Our
       replacement exits the loop on the first unexpected error and fails all
       pending CDP commands, so callers see a clean failure (and the runner
       restarts the browser session) instead of a log flood."""
    global _nodriver_patched
    if _nodriver_patched:
        return
    with _nodriver_patch_lock:
        if _nodriver_patched:
            return
        import asyncio
        import contextlib
        import json as _json

        import nodriver.core.connection as _ndc
        import websockets.exceptions as _wse

        _orig_aopen = _ndc.Connection.aopen
        _aopen_lock: "asyncio.Lock | None" = None

        async def _aopen_safe(self):
            nonlocal _aopen_lock
            if _aopen_lock is None:
                _aopen_lock = asyncio.Lock()
            async with _aopen_lock:
                if not self.socket or bool(self.socket.close_code):
                    # A new socket is about to be opened: retire any listener that
                    # is still reading the old one before orig aopen spawns another.
                    if self._listener_task is not None and not self._listener_task.done():
                        self._listener_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await self._listener_task
                        self._listener_task = None
                return await _orig_aopen(self)

        _ndc.Connection.aopen = _aopen_safe

        async def _listener_safe(self):
            ws = self.socket
            if ws is None:
                raise RuntimeError("Listener started without an active socket connection.")
            while True:
                try:
                    raw = await ws.recv()
                    if not raw:
                        continue
                    message = _json.loads(raw)
                    if "id" in message:
                        future = self._mapper.pop(message["id"], None)
                        if future and not future.done():
                            future.set_result(message)
                    elif "method" in message:
                        await self.process_event(message, None)
                except _wse.ConnectionClosed:
                    self._fail_pending_futures(ConnectionError("Connection closed"))
                    break
                except asyncio.CancelledError as e:
                    self._fail_pending_futures(e)
                    break
                except Exception as e:  # noqa: BLE001
                    # Exit instead of spinning: the connection is dead either way.
                    print(f"[tappedout] CDP listener failed: {e}", file=sys.stderr)
                    self._fail_pending_futures(e)
                    break

        _ndc.Connection._listener = _listener_safe
        _nodriver_patched = True


def _restart_tappedout_browser(expected_generation: int | None = None,
                               avoid: "set[str] | None" = None) -> None:
    """Tear down a dead/failed browser session so the next fetch starts a fresh one
    (and, with IP rotation on, a different outbound IP). With expected_generation,
    only that session is torn down: up to six fetch threads share the browser, and a
    second thread failing on the same (already replaced) session must not kill the
    fresh one. `avoid` names egresses the next session must not use; sets from
    several threads that failed on the same session are merged."""
    global _to_egress, _to_failed, _to_queue, _to_thread, _to_stop, _to_avoid, _to_browser
    global _to_generation
    with _to_start_lock:
        if expected_generation is not None and expected_generation != _to_generation:
            if avoid:
                _to_avoid |= avoid   # same failed session; harmless if already replaced
            return
        _to_avoid = set(avoid or ())
        old_t, old_q, old_browser = _to_thread, _to_queue, _to_browser
        if _to_stop is not None:
            _to_stop.set()   # queued jobs now fail fast instead of navigating
        if old_q is not None and old_t is not None and old_t.is_alive():
            try:
                old_q.put(None)
                old_t.join(timeout=_TAPPEDOUT_RESTART_JOIN)
                if old_t.is_alive():
                    # A hung Chrome would keep the shared profile locked and the new
                    # session could not start: stop it from here.
                    print("[tappedout] WARNING: old browser session still running after "
                          f"{_TAPPEDOUT_RESTART_JOIN:g}s; force-stopping its Chrome",
                          file=sys.stderr)
                    if old_browser is not None:
                        try:
                            old_browser.stop()
                        except Exception:  # noqa: BLE001
                            pass
                    old_t.join(timeout=10)
            except Exception:  # noqa: BLE001
                pass
        _to_stop = None
        _to_browser = None
        _to_generation += 1   # this session is over: later restarts naming it are stale
        _to_thread = None
        _to_queue = None
        _to_failed = None
        _to_egress = None
        _to_ready.clear()


def _ensure_tappedout_browser() -> None:
    """Start the shared nodriver browser thread once per process."""
    global _to_failed, _to_queue, _to_thread, _to_generation, _to_stop
    if _to_failed is not None:
        return
    with _to_start_lock:
        if _to_thread is None:
            try:
                import nodriver  # noqa: F401,F811
            except ImportError:
                _to_failed = True
                print("[tappedout] nodriver is not installed; TappedOut fetches will "
                      "fall back to cloudscraper (install with: "
                      "pip install -r tools/scrape_decklists/requirements.txt)",
                      file=sys.stderr)
                return
            _to_queue = queue.Queue()
            _to_stop = threading.Event()
            t = threading.Thread(target=_browser_worker, args=(_to_queue, _to_stop),
                                 name="tappedout-browser", daemon=True)
            t.start()
            _to_thread = t
            _to_generation += 1
    _to_ready.wait(timeout=60)
    if _to_failed is None:  # Chrome never reported in — treat as unavailable
        _to_failed = True
        print("[tappedout] nodriver/Chrome did not start in time; falling back to "
              "cloudscraper", file=sys.stderr)


def _chrome_proxy_server(url: str) -> str:
    """An egress URL in the form Chrome's --proxy-server accepts. The roster uses
    socks5h:// (remote DNS — what PySocks/requests need); Chrome does not know that
    scheme and fails EVERY navigation with ERR_NO_SUPPORTED_PROXIES. Chrome's
    socks5:// already resolves hostnames on the proxy, so nothing is lost. socks4a is
    deliberately left alone: Chrome's socks4 resolves DNS locally, so a silent
    downgrade would leak lookups — Chrome rejects socks4a and the walk fails loudly."""
    scheme, sep, rest = url.partition("://")
    if not sep:
        return url
    mapped = "socks5" if scheme.lower() == "socks5h" else scheme
    return f"{mapped}://{rest}"


def _browser_worker(jobs: "queue.Queue | None" = None,
                    stop: "threading.Event | None" = None) -> None:
    """Single-threaded consumer: owns the asyncio loop, the Chrome browser and the tab.
    It reads ITS OWN queue (the module global is replaced on restart) and, once its
    session is closing, fails queued jobs at once instead of navigating them."""
    global _to_egress, _to_failed, _to_browser
    jobs = jobs if jobs is not None else _to_queue
    stop = stop if stop is not None else threading.Event()
    import asyncio
    import nodriver as uc

    _patch_nodriver()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        # One STICKY egress per browser session: a fresh-IP-per-connection proxy
        # would break Cloudflare's challenge. On session failure the restart
        # path rotates to the next healthy egress.
        _to_egress = egress.pick("tappedout.net", sticky=True, no_auth=True,
                                 avoid=set(_to_avoid),
                                 session=f"{int(time.time())}{random.randint(0, 9999):04d}")
        kwargs = {"headless": _TAPPEDOUT_HEADLESS,
                  "user_data_dir": _TAPPEDOUT_USER_DATA_DIR}
        if _to_egress.url:
            print(f"[tappedout] browser egress: {_to_egress.name}", file=sys.stderr)
            kwargs["browser_args"] = [f"--proxy-server={_chrome_proxy_server(_to_egress.url)}"]
        browser = loop.run_until_complete(uc.start(**kwargs))
        tab = loop.run_until_complete(browser.get("about:blank"))
    except Exception as e:  # noqa: BLE001
        print(f"[tappedout] nodriver could not start Chrome: {e}", file=sys.stderr)
        if _to_egress is not None:
            egress.report_failure(_to_egress, "tappedout.net")
        _to_failed = True
        _to_ready.set()
        return
    _to_browser = browser
    _to_ready.set()
    _to_failed = False  # a late-but-successful start still counts
    while True:
        job = jobs.get()
        if job is None:  # shutdown sentinel
            stop.set()
            while True:  # jobs queued behind the sentinel never reach the site
                try:
                    late = jobs.get_nowait()
                except queue.Empty:
                    break
                if late is not None:
                    late[3].append(TappedOutSessionClosed(
                        "TappedOut browser session closed before this fetch ran"))
                    late[4].set()
            try:
                browser.stop()  # sync in nodriver 0.5.x — do NOT wrap in run_until_complete
            except Exception:  # noqa: BLE001
                pass
            try:  # drain the loop's remaining tasks (listener, keepalive) quietly
                pending = asyncio.all_tasks(loop)
                for t in pending:
                    t.cancel()
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.close()
            except Exception:  # noqa: BLE001
                pass
            return
        url, marker, timeout, box, done = job
        if stop.is_set():
            box.append(TappedOutSessionClosed("TappedOut browser session is restarting"))
            done.set()
            continue
        try:
            box.append(loop.run_until_complete(
                _navigate_tappedout(tab, url, marker, timeout)))
        except Exception as e:  # noqa: BLE001
            box.append(e)
        finally:
            done.set()


class TappedOutNetError(RuntimeError):
    """Chrome showed its own network-error page (proxy refused, DNS, connection reset…)."""


class TappedOutSessionClosed(RuntimeError):
    """The browser session was being replaced; the job never reached TappedOut."""


class TappedOutChallengeTimeout(TimeoutError):
    """The page never became a TappedOut page (Cloudflare not cleared, blank, stuck):
    a transport-level failure — another egress may succeed."""


class TappedOutPageTimeout(TimeoutError):
    """TappedOut answered, but the page lacks the expected marker (e.g. a deleted
    deck): another egress would get the same page, and the egress is not at fault."""


# Present on every real TappedOut page (title "… — TappedOut.net" and the footer);
# Cloudflare's challenge page names the site by its lowercase host instead.
_TAPPEDOUT_SITE_MARKER = "TappedOut.net"


def _page_title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    return re.sub(r"\s+", " ", m.group(1)).strip()[:120] if m else ""


# Chrome's error document (chrome-error://chromewebdata/) — both markers are on it,
# and they are not on ordinary pages. It also contains the requested URL, so the
# page marker alone would accept it as a real page.
_CHROME_NETERROR_MARKERS = ('id="main-frame-error"', 'class="neterror"')
_CHROME_NETERROR_CODE = re.compile(r"(?<![A-Za-z0-9_])(?:net::)?(ERR_[A-Z0-9_]+)")


def _chrome_neterror(html: str) -> str | None:
    """The ERR_* code when `html` is Chrome's network-error page, else None."""
    if not all(m in html for m in _CHROME_NETERROR_MARKERS):
        return None
    m = _CHROME_NETERROR_CODE.search(html)
    return m.group(1) if m else "ERR_UNKNOWN"


# A listing page is ready only once it holds at least one deck link. The bare text
# "/mtg-decks/" is NOT enough: the site menu ("Deck search"), the requested URL inside
# Chrome's error page, and the half-loaded page right after the Cloudflare click all
# contain it — accepting those read as "0 decks, exhausted".
_TAPPEDOUT_LISTING_MARKER = re.compile(r'href="/mtg-decks/(?!search/)[\w-]+/"')


def _marker_found(marker, html: str) -> bool:
    """`marker` is a substring or a compiled regex."""
    if isinstance(marker, re.Pattern):
        return marker.search(html) is not None
    return marker in html


_TAPPEDOUT_CHALLENGE_MARKERS = ("Just a moment", "cf-browser-verification",
                                "challenge-platform", "cf-turnstile")
# Cloudflare challenge elements to click, most specific first. The managed
# challenge ("Verify you are human") renders a Turnstile widget — an iframe from
# challenges.cloudflare.com — into a hashed container div that holds a hidden
# <input name="cf-turnstile-response">; clicking the widget's centre toggles its
# checkbox. The later entries cover older inline challenge forms.
_TAPPEDOUT_CLICK_SELECTORS = (
    'iframe[src*="challenges.cloudflare.com"]',
    'div:has(input[name="cf-turnstile-response"])',
    "#challenge-stage",
    "div.cf-turnstile",
    'input[type="checkbox"]',
)


async def _challenge_element_rect(tab, selector: str) -> dict | None:
    """Viewport rect of the first element matching `selector`, or None.

    Uses CDP Runtime.evaluate directly (return_by_value=True): nodriver's
    Tab.evaluate forces deep serialization, which ignores return_by_value and
    would hand back a RemoteObject instead of the plain value."""
    script = ("(() => { const el = document.querySelector(%s);"
              " if (!el) return null;"
              " const r = el.getBoundingClientRect();"
              " if (!r.width || !r.height) return null;"
              " return {x: r.x, y: r.y, w: r.width, h: r.height}; })()")
    try:
        from nodriver import cdp as _cdp

        remote, errors = await tab.send(_cdp.runtime.evaluate(
            expression=script % json.dumps(selector),
            return_by_value=True,
            user_gesture=True,
        ))
    except Exception:  # noqa: BLE001
        return None
    if errors or remote is None:
        return None
    value = remote.value
    if isinstance(value, dict) and value.get("w") and value.get("h"):
        return value
    return None


async def _click_cloudflare_checkbox(tab, started: float | None = None) -> bool:
    """Click Cloudflare's "Verify you are human" checkbox.

    On datacenter IPs (simtrack) the challenge is interactive: it shows the
    checkbox and waits for a real click instead of self-solving. The click is
    dispatched as trusted CDP mouse events — the same browser input pipeline a
    human mouse uses. nodriver's Element.click() would be a JS `el.click()`
    (isTrusted=false), which Turnstile ignores.

    Verified on simtrack (2026-11-28): the checkbox lives INSIDE the Turnstile
    iframe and must be clicked at the label's own position (nodriver's find()
    traverses frames); a click at the container div's centre lands on empty
    page space and does nothing. This clears the challenge in a HEADED Chrome
    under xvfb; headless Chrome's click is ignored, so the production scripts
    run this transport under xvfb-run.

    Returns True when a click was dispatched."""
    # 1. The checkbox label inside the challenge iframe — the layout the managed
    #    challenge actually uses.
    for text in ("Verify you are human", "I am human"):
        try:
            el = await tab.find(text, best_match=False, timeout=4)
            if el is not None:
                await tab.sleep(random.uniform(0.4, 1.2))  # human-ish pause
                await el.mouse_click()
                since = "" if started is None else f", {time.monotonic() - started:.1f}s after load"
                print(f"[tappedout] clicked Cloudflare checkbox label {text!r}{since}",
                      file=sys.stderr)
                return True
        except Exception as e:  # noqa: BLE001
            print(f"[tappedout] Cloudflare label find/click {text!r} failed: {e}",
                  file=sys.stderr)
    # 2. Fallback for older inline challenge layouts: click a known container.
    for selector in _TAPPEDOUT_CLICK_SELECTORS:
        try:
            rect = await _challenge_element_rect(tab, selector)
            if rect is None:
                continue
            cx, cy = rect["x"] + rect["w"] / 2, rect["y"] + rect["h"] / 2
            await tab.sleep(random.uniform(0.4, 1.2))  # human-ish pause before click
            await tab.mouse_move(cx, cy, steps=random.randint(5, 12))
            await tab.sleep(random.uniform(0.1, 0.3))
            await tab.mouse_click(cx, cy)
            since = "" if started is None else f", {time.monotonic() - started:.1f}s after load"
            print(f"[tappedout] clicked Cloudflare challenge element {selector!r} "
                  f"at ({cx:.0f}, {cy:.0f}){since}", file=sys.stderr)
            return True
        except Exception as e:  # noqa: BLE001 — one selector failing is not fatal
            print(f"[tappedout] Cloudflare click on {selector!r} failed: {e}",
                  file=sys.stderr)
            continue
    return False


# Click pacing (human-like; rapid clicking makes Turnstile suspicious and it
# then ignores further clicks for a while):
#   first click:  6-10 s after the challenge page starts loading (let the
#                 widget render first)
#   retries:      12-18 s apart, at most a handful per fetch window
_TAPPEDOUT_FIRST_CLICK_DELAY = (6.0, 10.0)
_TAPPEDOUT_RETRY_CLICK_DELAY = (12.0, 18.0)
_TAPPEDOUT_MAX_CLICKS = 6


async def _navigate_tappedout(tab, url: str, marker, timeout: float) -> str:
    """Load `url` in the shared tab and wait until the Cloudflare challenge clears
    (the page HTML contains `marker` AND no challenge markers remain — the
    challenge page itself can contain deck links, so the marker alone is not
    proof). While challenged, click the "Verify you are human" checkbox when it
    appears (see _click_cloudflare_checkbox), paced like a human: first click
    after a few seconds, then 12-18 s between retries. Raises TimeoutError if
    it never clears."""
    deadline = time.monotonic() + timeout
    await tab.get(url)
    started = time.monotonic()
    next_click = started + random.uniform(*_TAPPEDOUT_FIRST_CLICK_DELAY)
    clicks = 0
    while True:
        html = await tab.get_content()
        neterr = _chrome_neterror(html)
        if neterr:
            raise TappedOutNetError(f"Chrome could not load {url}: {neterr}")
        challenged = any(m in html for m in _TAPPEDOUT_CHALLENGE_MARKERS)
        if _marker_found(marker, html) and not challenged:
            return html
        if challenged and clicks < _TAPPEDOUT_MAX_CLICKS and time.monotonic() >= next_click:
            if await _click_cloudflare_checkbox(tab, started):
                clicks += 1
                next_click = time.monotonic() + random.uniform(*_TAPPEDOUT_RETRY_CLICK_DELAY)
        if time.monotonic() >= deadline:
            want = getattr(marker, "pattern", marker)
            title = _page_title(html)
            if not challenged and _TAPPEDOUT_SITE_MARKER in html:
                raise TappedOutPageTimeout(
                    f"TappedOut answered {url} but the page has no {want!r} "
                    f"(title {title!r}) after {timeout:g}s")
            raise TappedOutChallengeTimeout(
                f"TappedOut page did not clear Cloudflare within {timeout:g}s "
                f"(page marker {want!r} not found; title {title!r}; "
                f"challenge {'present' if challenged else 'absent'}; {clicks} click(s)). "
                f"If the challenge escalated to an "
                f"image puzzle, the automated checkbox click cannot solve it — "
                f"point DECKDOCTOR_TAPPEDOUT_USER_DATA_DIR at a profile a human "
                f"has cleared once (its cf_clearance cookie then skips the puzzle)")
        await tab.sleep(2)


def _tappedout_browser_html(url: str, marker, timeout: float = 60) -> str:
    """Sync bridge: hand the fetch to the browser thread and wait for its result."""
    q, stop, worker = _to_queue, _to_stop, _to_thread
    if q is None or (stop is not None and stop.is_set()):
        raise TappedOutSessionClosed("TappedOut browser session is restarting")
    box: list = []
    done = threading.Event()
    q.put((url, marker, timeout, box, done))
    deadline = time.monotonic() + timeout + 15
    while not done.wait(_TAPPEDOUT_BRIDGE_POLL):
        if (stop is not None and stop.is_set()
                and (worker is None or not worker.is_alive()) and not done.is_set()):
            raise TappedOutSessionClosed(
                "TappedOut browser session closed before this fetch ran")
        if time.monotonic() >= deadline:
            raise TimeoutError("tappedout browser worker did not respond")
    result = box[0]
    if isinstance(result, Exception):
        raise result
    return result


class _TappedOutResponse:
    """Minimal requests.Response duck-type for the browser transport (status 200)."""

    status_code = 200

    def __init__(self, text: str):
        self.text = text


def _tappedout_get(url: str, marker, timeout: int = 60):
    """GET one TappedOut page. Browser transport first (clears Cloudflare); falls
    back to cloudscraper only when the browser transport is unavailable. The
    courtesy throttle is applied exactly once here (the fallback bypasses
    _cs_get's own throttle so the interval is never double-counted).

    Rate unit (review M13): the TappedOut cap is enforced PER PAGE — one gate claim
    (grant, https, path scope, cross-process slot) per top-level navigation. The page's
    own subresources (scripts, styles, images, the Cloudflare challenge assets) are
    loaded by Chrome as part of that one page view and are NOT individually gated; we
    do not intercept or alter them (that could interfere with the site's bot check).
    Whether the grant means pages or individual HTTP requests is UNKNOWN — recorded in
    the permission evidence follow-up. The cloudscraper fallback follows no redirects."""
    last: Exception | None = None
    failed_here: set[str] = set()   # lanes that failed THIS page (not the whole run)
    for attempt in range(1, _TAPPEDOUT_ATTEMPTS + 1):
        _gate_url(url)  # every attempt is a page view: its own courtesy-rate slot
        _ensure_tappedout_browser()
        if _to_failed is not False:
            break  # browser unavailable: cloudscraper fallback below
        eg, gen = _to_egress, _to_generation   # the session THIS attempt uses
        name = eg.name if eg is not None else "direct"
        try:
            html = _tappedout_browser_html(url, marker, timeout)
        except TappedOutPageTimeout:
            raise  # the site answered; another IP gets the same page
        except TappedOutSessionClosed as e:
            last = e  # never reached the site: no egress to blame, restart in progress
            continue
        except Exception as e:  # noqa: BLE001 — transport-level: retry elsewhere
            last = e
            print(f"[tappedout] attempt {attempt}/{_TAPPEDOUT_ATTEMPTS} via {name} "
                  f"failed: {e}", file=sys.stderr)
            if eg is not None:
                egress.report_failure(eg, "tappedout.net")
                failed_here.add(eg.name)
            # The next session avoids only the lanes that failed this page; lanes that
            # keep failing are benched by egress health (3 in a row -> 60 s).
            _restart_tappedout_browser(expected_generation=gen, avoid=set(failed_here))
            continue
        if eg is not None:
            egress.report_success(eg, "tappedout.net")
        return _TappedOutResponse(html)
    if last is not None:
        raise last
    r = _cloudscraper().get(url, timeout=30, allow_redirects=False)  # hop = new request
    if "Just a moment" in r.text or "cf-chl-" in r.text:
        print("[tappedout] fallback transport hit the Cloudflare challenge — "
              "cloudscraper cannot clear it (nodriver + Chrome required)",
              file=sys.stderr)
        # A challenge page is a failed fetch whatever its status (it can be a 200).
        raise RuntimeError(f"TappedOut fallback got the Cloudflare challenge for {url} "
                           f"(HTTP {r.status_code}); nodriver + Chrome required")
    return r


def _stop_tappedout_browser() -> None:
    q, t = _to_queue, _to_thread
    if q is not None and t is not None and t.is_alive():
        try:
            q.put(None)
            t.join(timeout=8)
        except Exception:  # noqa: BLE001
            pass


atexit.register(_stop_tappedout_browser)

try:  # verified TLS where certifi is present (matches sim/edhrec_fetcher.py)
    import certifi as _certifi
    _SSL_CTX = ssl.create_default_context(cafile=_certifi.where())
except ImportError:  # pragma: no cover
    _SSL_CTX = ssl.create_default_context()


def _host_interval(host: str) -> float:
    """Seconds between requests to `host`: the per-host default, the blanket 6 s floor
    and the grant's min_interval_s (validated at load), whichever is largest."""
    interval = max(_HOST_INTERVAL.get(host, _DEFAULT_INTERVAL), MIN_REQUEST_INTERVAL_S)
    g = _grant_for(host)
    if g is not None:
        interval = max(interval, float(g["min_interval_s"]))
    return interval


def _throttle(host: str, path: str | None = None,
              jitter: tuple[float, float] | None = None) -> None:
    """THE gate for one outbound request (one hop): refuse hosts without a grant and
    paths outside the grant's scope, then wait for and CLAIM this host's next slot —
    in-process (threads) and across processes (ratelimit.acquire, always on). The
    caller must send right after this returns. `jitter=(lo, hi)` makes the gap after
    this request uniformly random in [lo, hi], never below the host interval.

    Every request in this package goes through here: _get_json (and each redirect hop
    it follows), _cs_request (each hop), and the TappedOut browser transport (one claim
    per page navigation — see _tappedout_get)."""
    host = (host or "").lower().rstrip(".")
    if _host_disabled(host):
        raise SourceDisabled(
            f"requests to {host or '(no host)'} are refused: no permission grant on file; "
            f"see {_COMPLIANCE_DOC}")
    _check_path(host, path)
    interval = _host_interval(host)
    while True:
        with _host_lock:
            now = time.monotonic()
            wait = interval - (now - _host_last.get(host, 0.0))
            if wait <= 0:
                _host_last[host] = now
                break
        time.sleep(wait)
    ratelimit.acquire(_limiter_key(host), interval, _RATELIMIT_DIR, jitter=jitter)
    with _host_lock:
        _host_last[host] = max(_host_last.get(host, 0.0), time.monotonic())


def _limiter_key(host: str) -> str:
    """Shared-limiter key: the grant's base host (one budget per granted site, so
    json.edhrec.com and edhrec.com share EDHREC's 1 request / 6 s), else the host."""
    host = (host or "").lower().rstrip(".")
    g = _grant_for(host)
    return str(g["host"]).lower().strip().rstrip(".") if g else host


def _gate_url(url: str, jitter: tuple[float, float] | None = None) -> urllib.parse.ParseResult:
    """Validate an absolute https URL and pass it through _throttle()."""
    u = urllib.parse.urlparse(url)
    if u.scheme != "https" or not u.hostname:
        raise SourceDisabled(f"refusing non-https or host-less URL {url!r}")
    if jitter:
        _throttle(u.hostname, u.path, jitter=jitter)
    else:  # plain call keeps test doubles with the old (host, path) signature working
        _throttle(u.hostname, u.path)
    return u


_MAX_REDIRECTS = 3
_REDIRECT_CODES = (301, 302, 303, 307, 308)
MAX_RESPONSE_BYTES = 16 * 1024 * 1024   # EDHREC commander pages are ~0.2 MB
RESPONSE_DEADLINE_S = 120.0             # whole-body deadline on top of the socket timeout


def _redirect_target(cur: str, location: str | None, first_key: str, hops: int) -> str:
    """Next hop for a redirect, or SourceDisabled. A hop must stay https and on the SAME
    granted site; its path scope and slot are checked when it is gated; capped chain."""
    if not location:
        raise SourceDisabled(f"redirect from {cur} without a Location header")
    if hops > _MAX_REDIRECTS:
        raise SourceDisabled(f"more than {_MAX_REDIRECTS} redirects from {cur}")
    nxt = urllib.parse.urljoin(cur, location)
    u = urllib.parse.urlparse(nxt)
    if u.scheme != "https" or not u.hostname:
        raise SourceDisabled(f"redirect from {cur} to non-https {nxt!r} refused")
    if _host_disabled(u.hostname) or _limiter_key(u.hostname) != first_key:
        raise SourceDisabled(f"cross-site redirect from {cur} to {nxt!r} refused")
    return nxt


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect inside urllib: _get_json re-gates every hop itself."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect(),
                                      urllib.request.HTTPSHandler(context=_SSL_CTX))


def _http_open(req: urllib.request.Request, timeout: float):
    """The only place a urllib request leaves this process (tests replace it)."""
    return _OPENER.open(req, timeout=timeout)


def _http_open_proxied(req: urllib.request.Request, timeout: float, eg: "egress.Egress"):
    """The proxied exit for urllib requests: http(s) egresses (IPRoyal) go through
    a ProxyHandler; socks5(h) egresses (Tailscale endpoints) get a per-request
    PySocks connection with http.client on top, preserving urllib's HTTPError
    semantics (4xx/5xx raise; 3xx return as-is — _NoRedirect applies)."""
    import email.message
    import http.client

    if eg.kind != "socks5":
        assert eg.url
        opener = urllib.request.build_opener(
            _NoRedirect(),
            urllib.request.ProxyHandler({"http": eg.url, "https": eg.url}),
            urllib.request.HTTPSHandler(context=_SSL_CTX))
        return opener.open(req, timeout=timeout)

    import socks as _socks

    parts = urllib.parse.urlsplit(eg.url or "")
    p_host, p_port = parts.hostname, parts.port or 1080
    t_hostport = req.host or ""
    if ":" in t_hostport:  # req.host carries host:port
        t_host, _, port_s = t_hostport.rpartition(":")
        t_port = int(port_s)
    else:
        t_host = t_hostport
        t_port = 443 if req.type == "https" else 80
    sock = _socks.create_connection(
        (t_host, t_port), timeout=timeout,
        proxy_type=_socks.SOCKS5, proxy_addr=p_host, proxy_port=p_port,
        proxy_rdns=(parts.scheme == "socks5h"))
    conn_cls = http.client.HTTPSConnection if req.type == "https" else http.client.HTTPConnection
    conn = conn_cls(t_host, t_port, timeout=timeout)
    conn.sock = (_SSL_CTX.wrap_socket(sock, server_hostname=t_host)
                 if req.type == "https" else sock)
    conn.request(req.get_method(), req.selector, body=req.data,
                 headers=dict(req.header_items()))
    resp = conn.getresponse()
    if resp.status >= 400:
        hdrs = email.message.Message()
        for k, v in resp.getheaders():
            hdrs[k] = v
        raise urllib.error.HTTPError(req.full_url, resp.status, resp.reason, hdrs, resp)
    return resp


def _read_capped(r, limit: int = MAX_RESPONSE_BYTES,
                 deadline_s: float = RESPONSE_DEADLINE_S) -> bytes:
    hdrs = getattr(r, "headers", None)
    length = hdrs.get("Content-Length") if hdrs is not None else None
    if length and str(length).isdigit() and int(length) > limit:
        raise ValueError(f"response of {int(length):,} bytes exceeds {limit:,}")
    end = time.monotonic() + deadline_s
    chunks, total = [], 0
    while True:
        chunk = r.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ValueError(f"response exceeds {limit:,} bytes")
        if time.monotonic() > end:
            raise TimeoutError(f"response body not complete within {deadline_s:g}s")
        chunks.append(chunk)
    return b"".join(chunks)


def _get_json(url: str, timeout: int = 60, headers: dict | None = None,
              jitter: tuple[float, float] | None = None) -> dict:
    u = _gate_url(url, jitter)
    first_key = _limiter_key(u.hostname or "")
    cur, hops = url, 0
    while True:
        hdr = {"User-Agent": _UA}
        _g = _grant_for(urllib.parse.urlparse(cur).hostname or "")
        if _g and _g.get("user_agent"):
            hdr["User-Agent"] = str(_g["user_agent"])
        if headers:
            hdr.update(headers)
        req = urllib.request.Request(cur, headers=hdr)
        host = urllib.parse.urlparse(cur).hostname or ""
        eg = egress.pick(host)
        try:
            if eg.url:
                with _http_open_proxied(req, timeout, eg) as r:
                    body = _read_capped(r)
            else:
                with _http_open(req, timeout) as r:
                    body = _read_capped(r)
            egress.report_success(eg, host)
        except urllib.error.HTTPError as e:
            if e.code not in _REDIRECT_CODES:
                if e.code in egress.COOL_CODES:
                    egress.cool(eg, host, egress.COOL_SECONDS, f"HTTP {e.code}")
                else:
                    egress.report_failure(eg, host)
                print(f"[egress] {host} via {eg.name}: HTTP {e.code}", file=sys.stderr)
                raise
            location = e.headers.get("Location") if e.headers else None
            e.close()
            hops += 1
            cur = _redirect_target(cur, location, first_key, hops)
            _gate_url(cur, jitter)  # each hop: grant, path scope and its own slot
            continue
        except Exception:
            egress.report_failure(eg, host)
            print(f"[egress] {host} via {eg.name}: transport error", file=sys.stderr)
            raise
        try:
            return json.loads(body)
        except RecursionError:
            raise ValueError(f"JSON from {cur} is nested too deeply") from None


# ── EDHREC slug (mirrors simmander/sim/edhrec_fetcher.commander_to_slug) ───────

def commander_to_slug(name: str) -> str:
    """'Atraxa, Praetors' Voice' -> 'atraxa-praetors-voice'."""
    slug = name.lower().replace("'", "").replace(",", "")
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    slug = re.sub(r"-{2,}", "-", slug)
    return slug.strip("-")


# ── Corpus writer (append-only, deduped) ─────────────────────────────────────

# Optional per-deck fields (deck_dates.py; companion when the source marks one).
_DECK_META_KEYS = ("deck_date", "deck_date_kind", "deck_created", "deck_fetched_at",
                   "deck_companion", "deck_commanders")

class Corpus:
    def __init__(self, batch: str = "auto"):
        CORPUS_DIR.mkdir(parents=True, exist_ok=True)
        self._seen: set[str] = set()
        if SEEN_FILE.exists():
            self._seen = {ln.strip() for ln in SEEN_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()}
        self.batch = batch
        self._written = 0
        self._skipped = 0

    def _path(self, source: str) -> Path:
        return CORPUS_DIR / f"{source}-{self.batch}.jsonl"

    def add_deck(self, deck_id: str, source: str, commander: str | None, card_names: list[str],
                 meta: dict | None = None) -> bool:
        """Append a deck. `meta` may carry deck_date / deck_date_kind / deck_created
        (deck_dates.py); deck_fetched_at (UTC now) is always recorded."""
        if deck_id in self._seen:
            self._skipped += 1
            return False
        if not card_names:
            self._skipped += 1
            return False
        rec = {"kind": "deck", "deck_id": deck_id, "source": source,
               "commander": commander, "card_names": card_names}
        for k, v in (meta or {}).items():
            if k in _DECK_META_KEYS and v is not None:
                rec[k] = v
        rec.setdefault("deck_fetched_at", deck_dates.utc_now_iso())
        self._append(source, rec)
        self._mark(deck_id)
        self._written += 1
        return True

    def add_deck_date(self, deck_id: str, source: str, meta: dict,
                      fetched_at: str | None = None) -> bool:
        """Append a date-only record for a deck we already hold (backfill-dates, or a
        listing row for an already-held deck). Card lists are never touched."""
        meta = {k: v for k, v in (meta or {}).items() if k in _DECK_META_KEYS and v}
        if not meta:
            return False
        rec = {"kind": "deck_date", "deck_id": deck_id, "source": source, **meta,
               "deck_fetched_at": fetched_at or deck_dates.utc_now_iso()}
        self._append(f"{source}-dates", rec)
        self._written += 1
        return True

    def add_edhrec(self, commander: str, cards: list[dict], stats: dict | None = None,
                   fetched_at: str | None = None, force: bool = False) -> bool:
        """Append an EDHREC commander aggregate. Deduped per commander unless `force`
        (the edhrec-commanders refresh, which re-fetches on its own schedule)."""
        key = f"edhrec:{commander.lower()}"
        if (key in self._seen and not force) or not cards:
            self._skipped += 1
            return False
        rec = {"kind": "edhrec", "commander": commander, "cards": cards,
               "fetched_at": fetched_at or deck_dates.utc_now_iso()}
        if stats:
            rec["stats"] = stats
        self._append("edhrec", rec)
        if key not in self._seen:
            self._mark(key)
        self._written += 1
        return True

    def add_record(self, stream: str, rec: dict) -> None:
        """Append any other record kind (edhrec_salt, edhrec_card, ...) to <stream>-<batch>."""
        self._append(stream, rec)
        self._written += 1

    def _append(self, stream: str, rec: dict) -> None:
        """Append one JSON line under a corpus-wide lock shared by every scraper process.
        If an earlier writer was killed mid-line (no trailing newline), start a new line
        first, so the partial record is the only casualty (the loader skips it) instead
        of swallowing this record too (review M8)."""
        line = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
        path = self._path(stream)
        with ratelimit.exclusive_lock(CORPUS_DIR / ".append.lock"):
            with path.open("ab") as fh:
                if fh.tell() > 0:
                    with path.open("rb") as rd:
                        rd.seek(-1, os.SEEK_END)
                        if rd.read(1) != b"\n":
                            fh.write(b"\n")
                fh.write(line)

    def _mark(self, deck_id: str) -> None:
        self._seen.add(deck_id)
        with SEEN_FILE.open("a", encoding="utf-8") as fh:
            fh.write(deck_id + "\n")

    def report(self) -> str:
        return f"wrote {self._written}, skipped {self._skipped} (already-seen/empty)"


# ── Sources ──────────────────────────────────────────────────────────────────

# Archidekt: public JSON API, proven in simmander/scripts/ingest_archidekt_deck.py.
# Excludes any category the deck owner flagged includedInDeck=false (Maybeboard,
# Sideboard, Considering, ...). Returns (commander, qty-expanded-excluded card_names).
_ARCHIDEKT_EXCLUDE = {"Maybeboard", "Sideboard"}


def _parse_archidekt(data: dict) -> tuple[str | None, list[str]]:
    """Card names from an Archidekt deck payload.

    `cards` is a list of entries with categories + card.oracleCard.name.
    A non-list `cards` value is refused: iterating a dict would store its
    keys ('cards', ...) as card names. Returns (commander, card_names).
    """
    not_included = {c["name"] for c in data.get("categories", [])
                    if isinstance(c, dict) and not c.get("includedInDeck", True)} | _ARCHIDEKT_EXCLUDE
    cards = data.get("cards", [])
    if not isinstance(cards, list):
        return None, []
    commander: str | None = None
    names: list[str] = []
    for c in cards:
        if not isinstance(c, dict):
            continue
        cats = set(c.get("categories") or [])
        if not_included & cats:
            continue
        name = ((c.get("card", {}) or {}).get("oracleCard", {}) or {}).get("name", "")
        if not name:
            continue
        if "Commander" in cats and commander is None:
            commander = name
        names.append(name)  # unique-card mining wants presence; mining dedups per deck
    return commander, names


def _fetch_archidekt(native_id: str) -> tuple[str | None, list[str]]:
    data = _get_json(f"https://archidekt.com/api/decks/{native_id}/")
    return _parse_archidekt(data)


def _archidekt_companion(data: dict) -> str | None:
    """The card in a category named 'Companion' (any includedInDeck), if exactly one."""
    found: list[str] = []
    for c in data.get("cards", []) if isinstance(data.get("cards"), list) else []:
        if not isinstance(c, dict):
            continue
        cats = {str(x).strip().lower() for x in (c.get("categories") or [])}
        if "companion" in cats:
            name = ((c.get("card", {}) or {}).get("oracleCard", {}) or {}).get("name", "")
            if name and name not in found:
                found.append(name)
    return found[0] if len(found) == 1 else None


def _archidekt_commanders(data: dict) -> list[str]:
    """Every card in the 'Commander' category, in payload order (partners, backgrounds,
    friends forever: verified 2026-11-28 that Archidekt puts both in 'Commander')."""
    out: list[str] = []
    for c in data.get("cards", []) if isinstance(data.get("cards"), list) else []:
        if isinstance(c, dict) and "Commander" in (c.get("categories") or []):
            name = ((c.get("card", {}) or {}).get("oracleCard", {}) or {}).get("name", "")
            if name and name not in out:
                out.append(name)
    return out


def _archidekt_meta(data: dict) -> dict:
    meta = deck_dates.archidekt_meta(data)
    comp = _archidekt_companion(data)
    if comp:
        meta["deck_companion"] = comp
    cmdrs = _archidekt_commanders(data)
    if len(cmdrs) > 1:  # raw JSONL only: `commander` keeps the first, as before
        meta["deck_commanders"] = cmdrs
    return meta


def _fetch_archidekt_dated(native_id: str) -> tuple[str | None, list[str], dict]:
    """Like _fetch_archidekt, plus the deck's dates (createdAt / updatedAt) and companion."""
    data = _get_json(f"https://archidekt.com/api/decks/{native_id}/")
    cmdr, names = _parse_archidekt(data)
    return cmdr, names, _archidekt_meta(data)


def _fetch_moxfield(native_id: str) -> tuple[str | None, list[str]]:
    """Moxfield public deck JSON: https://api2.moxfield.com/v3/decks/all/<publicId>.

    Pulls boards.mainboard (+ boards.commanders), skips sideboard / maybeboard /
    other boards. Returns (commander, card_names) in the same shape as Archidekt:
    the commander is included in card_names; names are as printed.

    Each board has shape {"cards": {<id>: {"card": {"name": ...}, "quantity": N}}}.
    We record card *presence* (one name per distinct card) — the downstream
    mining dedups per deck and only cares about which cards co-occur.

    NOTE: api2.moxfield.com sits behind Cloudflare and returns HTTP 403 to
    non-browser clients from many IPs. When that happens this raises and the
    caller logs a skip; the EDHREC deckpreview path (below) recovers most
    Moxfield-originated decklists without touching Moxfield directly.
    """
    data = _get_json(
        f"https://api2.moxfield.com/v3/decks/all/{native_id}",
        headers={"Accept": "application/json"},
    )
    boards = data.get("boards", {}) or {}

    def _board_names(board_key: str) -> list[str]:
        cards = ((boards.get(board_key) or {}).get("cards") or {})
        out: list[str] = []
        for entry in cards.values():
            name = ((entry or {}).get("card") or {}).get("name", "")
            if name:
                out.append(name)
        return out

    commander = None
    cmdr_names = _board_names("commanders")
    if cmdr_names:
        commander = cmdr_names[0]

    # mainboard + commanders only; explicitly ignore sideboard/maybeboard/etc.
    names = cmdr_names + _board_names("mainboard")
    return commander, names


# ── TappedOut ─────────────────────────────────────────────────────────────────
#
# Deck export: GET tappedout.net/mtg-decks/<slug>/?fmt=txt
# Returns a plain-text "N CardName" list.  The Commander zone is labelled with
# a leading "*CMDR* " prefix in the text export OR can be found by checking the
# HTML board-container (section heading "Commander").  The ?fmt=txt endpoint
# returns the plain-text list without any zone labels, but the page HTML does
# mark the commander clearly.  We use the HTML route because ?fmt=txt omits
# zone information; the board-container HTML is simple to parse.
#
# Listing: tappedout.net/mtg-decks/search/?q=&format=edh&order=-date_updated&p=N
# Pagination via p= query param.  Each page shows ~20 decks as slug links.
#
# Transport: TappedOut serves an interactive Cloudflare challenge that neither
# cloudscraper nor curl_cffi can clear, and they have told us Cloudflare is our
# issue to solve — so every request goes through _tappedout_get() (nodriver +
# real Chrome; cloudscraper only as a last-resort fallback). Courtesy cap:
# 1 request / 30 s, enforced by _throttle().

def _fetch_tappedout(native_id: str) -> tuple[str | None, list[str]]:
    """Fetch one TappedOut deck by slug.  native_id is the URL slug, e.g.
    'mana-flooding-is-a-good-thing'.  Returns (commander|None, card_names)."""
    from bs4 import BeautifulSoup  # type: ignore[import]
    # Fetch failures propagate (they are not "an empty deck"): _run_recent counts them.
    try:
        r = _tappedout_get(f"https://tappedout.net/mtg-decks/{native_id}/", "board-container")
    except TappedOutPageTimeout as e:  # TappedOut answered without a deck (deleted/private)
        print(f"[tappedout] deck {native_id} unavailable: {e}", file=sys.stderr)
        return None, []
    if r.status_code != 200:
        raise RuntimeError(f"[tappedout] deck {native_id}: HTTP {r.status_code}")
    try:
        soup = BeautifulSoup(r.text, "html.parser")
        board = soup.find("div", class_="board-container")
        if not board:
            return None, []

        # Quantities: <a class="qty board" data-name="..." data-qty="N">
        quantities: dict[str, int] = {}
        for tag in board.find_all("a", class_="qty", attrs={"data-name": True, "data-qty": True}):
            try:
                quantities[tag["data-name"]] = int(tag["data-qty"])
            except (ValueError, KeyError):
                pass

        # Zone tags: walk card-hover links and check the preceding h3 section header
        commander: str | None = None
        in_commander_section = False
        for node in board.find_all(True):
            if node.name == "h3":
                raw = re.sub(r"\s*\(\d+\)$", "", node.get_text()).strip().lower()
                in_commander_section = (raw in ("commander", "commanders"))
            elif node.name == "a" and "card-hover" in (node.get("class") or []):
                cname = node.get("data-name", "").strip()
                if cname and in_commander_section and commander is None:
                    commander = cname

        names = list(quantities.keys())
        return commander, names
    except Exception as e:  # noqa: BLE001 — a page we cannot parse is an empty deck
        print(f"[tappedout] parse {native_id} error: {e}", file=sys.stderr)
        return None, []


def _tappedout_recent_page(page: int, pagesize: int = 20) -> tuple[list[str], bool]:
    """List TappedOut EDH deck slugs, newest-updated first.
    Returns (slugs, has_next). pagesize is unused (site returns ~20/page).
    Fetch failures (and a missing bs4/cloudscraper) propagate: _run_recent reports
    them — a failed fetch is not an empty listing."""
    from bs4 import BeautifulSoup  # type: ignore[import]
    url = (f"https://tappedout.net/mtg-decks/search/"
           f"?q=&format=edh&order=-date_updated&p={page}")
    r = _tappedout_get(url, _TAPPEDOUT_LISTING_MARKER)
    if r.status_code != 200:
        raise RuntimeError(f"[tappedout] listing page {page}: HTTP {r.status_code}")
    soup = BeautifulSoup(r.text, "html.parser")
    slugs: list[str] = []
    seen: set[str] = set()
    for a in soup.find_all("a", href=True):
        m = re.match(r"^/mtg-decks/([\w-]+)/$", a["href"])
        if m:
            slug = m.group(1)
            if slug not in seen and slug != "search":
                slugs.append(slug)
                seen.add(slug)
    # Detect next page: if we got any results and p=N+1 link exists
    next_link = soup.find("a", href=re.compile(rf"p={page + 1}"))
    has_next = bool(next_link) or len(slugs) >= 15
    return slugs, has_next


# ── Deckstats ─────────────────────────────────────────────────────────────────
#
# Listing: deckstats.net/decks/f/edh-commander/?page=N   (HTML, CF-lite)
# Each page lists ~20 decks; deck URLs are /decks/<owner_id>/<deck_id>-<slug>/.
# Deck: deckstats.net/api.php?action=get_deck&id_type=saved&owner_id=OID&id=DID&response_type=json
# Response has sections[].cards[]{name, amount, isCommander}.

def _fetch_deckstats(native_id: str) -> tuple[str | None, list[str]]:
    """Fetch one Deckstats deck.  native_id = '<owner_id>:<deck_id>' where
    deck_id is the bare integer (prefix before the slug hyphen).
    Returns (commander|None, card_names)."""
    try:
        parts = native_id.split(":", 1)
        if len(parts) != 2:
            return None, []
        owner_id, deck_id = parts
        url = (f"https://deckstats.net/api.php"
               f"?action=get_deck&id_type=saved&owner_id={owner_id}&id={deck_id}&response_type=json")
        r = _cs_get(url, timeout=30)
        if r.status_code != 200:
            print(f"[deckstats] deck {native_id}: HTTP {r.status_code}", file=sys.stderr)
            return None, []
        data = r.json()
        commander: str | None = None
        names: list[str] = []
        for section in data.get("sections", []) or []:
            for card in section.get("cards", []) or []:
                cname = (card.get("name") or "").strip()
                if not cname:
                    continue
                if card.get("isCommander") and commander is None:
                    commander = cname
                names.append(cname)
        # Also include sideboard/tokens only if they contain commander marker
        # (rare, but some users put companion in sideboard with isCommander)
        for extra_key in ("sideboard",):
            for card in (data.get(extra_key) or []):
                cname = (card.get("name") or "").strip()
                if cname and card.get("isCommander") and commander is None:
                    commander = cname
        return commander, names
    except Exception as e:  # noqa: BLE001
        print(f"[deckstats] fetch {native_id} error: {e}", file=sys.stderr)
        return None, []


def _deckstats_recent_page(page: int, pagesize: int = 20) -> tuple[list[str], bool]:
    """List Deckstats EDH Commander deck IDs, newest first.
    Returns (native_ids_as_'owner:deck_id', has_next)."""
    try:
        from bs4 import BeautifulSoup  # type: ignore[import]
        url = f"https://deckstats.net/decks/f/edh-commander/?lng=en&page={page}"
        r = _cs_get(url, timeout=30)
        if r.status_code != 200:
            print(f"[deckstats] listing page {page}: HTTP {r.status_code}", file=sys.stderr)
            return [], False
        soup = BeautifulSoup(r.text, "html.parser")
        ids: list[str] = []
        seen: set[str] = set()
        for a in soup.find_all("a", href=True):
            m = re.match(r"https://deckstats\.net/decks/(\d+)/(\d+)[-\w]*/", a["href"])
            if m:
                owner_id, deck_id = m.group(1), m.group(2)
                nid = f"{owner_id}:{deck_id}"
                if nid not in seen:
                    ids.append(nid)
                    seen.add(nid)
        # Check for next page: site has up to 500 pages
        has_next = bool(soup.find("a", href=re.compile(rf"page={page + 1}"))) or len(ids) >= 15
        return ids, has_next
    except Exception as e:  # noqa: BLE001
        print(f"[deckstats] listing page {page} error: {e}", file=sys.stderr)
        return [], False


# ── AetherHub ─────────────────────────────────────────────────────────────────
#
# AetherHub's public Commander "meta" listing is a curated showcase of ~17 decks
# served via POST /Meta/FetchMetaListAdv?formatId=3 (DataTables server-side).
# There is no paginated public listing of all user Commander decks accessible
# without login.  We compensate by:
#   (a) fetching the 17-deck meta list,
#   (b) using card-name search strings (popular Commander staples) to retrieve
#       additional distinct community decks — each search yields up to 17 decks
#       with different results depending on the card filter.
# This approach yields hundreds of real Commander decks per crawl pass without
# requiring authentication or hammering any single endpoint.
#
# Per-deck: POST FetchMetaListAdv gives the numeric deckId; then
#   GET /Deck/FetchMtgaDeckJson?deckId=N&langId=0&simple=False
# returns convertedDeck[]{quantity, name} with category labels (Commander, etc.).

_AETHERHUB_FORMAT_COMMANDER = 3
_AETHERHUB_STAPLES = [
    # Common Commander staples — each yields a different subset of ~17 decks
    "Sol Ring", "Command Tower", "Arcane Signet", "Counterspell", "Swords to Plowshares",
    "Path to Exile", "Brainstorm", "Rhystic Study", "Cyclonic Rift", "Nature's Lore",
    "Demonic Tutor", "Cultivate", "Kodama's Reach", "Lightning Greaves", "Swiftfoot Boots",
    "Reliquary Tower", "Fellwar Stone", "Mind's Eye", "Teferi's Protection", "Smothering Tithe",
]


def _aetherhub_dt_payload(draw: int = 1, search_card: str = "") -> dict:
    """Build the DataTables POST payload for /Meta/FetchMetaListAdv."""
    cols = [
        {"data": "name",         "name": "name",         "searchable": True,  "orderable": False, "search": {"value": "", "regex": False}},
        {"data": "color",        "name": "color",        "searchable": True,  "orderable": False, "search": {"value": "", "regex": False}},
        {"data": "tags",         "name": "tags",         "searchable": True,  "orderable": False, "search": {"value": "", "regex": False}},
        {"data": "rarity",       "name": "rarity",       "searchable": False, "orderable": False, "search": {"value": "", "regex": False}},
        {"data": "price",        "name": "price",        "searchable": False, "orderable": False, "search": {"value": "", "regex": False}},
        {"data": "views",        "name": "views",        "searchable": False, "orderable": True,  "search": {"value": "", "regex": False}},
        {"data": "exports",      "name": "exports",      "searchable": False, "orderable": True,  "search": {"value": "", "regex": False}},
        {"data": "updated",      "name": "updated",      "searchable": False, "orderable": True,  "search": {"value": "", "regex": False}},
        {"data": "updatedhidden","name": "updatedhidden","searchable": False, "orderable": False, "search": {"value": "", "regex": False}},
        {"data": "popularity",   "name": "popularity",   "searchable": False, "orderable": True,  "search": {"value": "", "regex": False}},
    ]
    return {
        "draw": draw,
        "start": 0,
        "length": 40,
        "order": [{"column": 9, "dir": "desc"}],
        "columns": cols,
        "search": {"value": search_card, "regex": False},
    }


def _fetch_aetherhub(native_id: str) -> tuple[str | None, list[str]]:
    """Fetch one AetherHub deck by numeric deckId.
    Returns (commander|None, card_names)."""
    try:
        url = (f"https://aetherhub.com/Deck/FetchMtgaDeckJson"
               f"?deckId={native_id}&langId=0&simple=False")
        r = _cs_get(url, timeout=30)
        if r.status_code != 200:
            print(f"[aetherhub] deck {native_id}: HTTP {r.status_code}", file=sys.stderr)
            return None, []
        data = r.json()
        converted = data.get("convertedDeck") or []
        commander: str | None = None
        names: list[str] = []
        last_category: str | None = None
        for entry in converted:
            qty = entry.get("quantity")
            name = (entry.get("name") or "").strip()
            if not qty:
                # Zero-quantity rows are section headers
                last_category = name
                continue
            if name and qty:
                if last_category == "Commander" and commander is None:
                    commander = name
                names.append(name)
        return commander, names
    except Exception as e:  # noqa: BLE001
        print(f"[aetherhub] fetch {native_id} error: {e}", file=sys.stderr)
        return None, []


def _aetherhub_recent_page(page: int, pagesize: int = 20) -> tuple[list[str], bool]:
    """List AetherHub Commander deck IDs via the DataTables meta list endpoint.
    Uses card-name search rotation to widen coverage beyond the base 17 decks.
    'page' here maps to the staple search index (not a true offset-pagination).
    Returns (native_ids[str], has_next)."""
    try:
        # page 1 = empty search (17 featured); pages 2..N+1 = staple-N search
        card_query = "" if page == 1 else _AETHERHUB_STAPLES[(page - 2) % len(_AETHERHUB_STAPLES)]
        payload = _aetherhub_dt_payload(draw=page, search_card=card_query)
        r = _cs_post(
            f"https://aetherhub.com/Meta/FetchMetaListAdv?formatId={_AETHERHUB_FORMAT_COMMANDER}",
            json=payload,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            timeout=30,
        )
        if r.status_code != 200:
            print(f"[aetherhub] listing page {page}: HTTP {r.status_code}", file=sys.stderr)
            return [], False
        data = r.json()
        decks = data.get("metadecks") or []
        ids = [str(d["id"]) for d in decks if d.get("id")]
        # We have 20 staples + the empty pass = 21 virtual pages
        has_next = page <= len(_AETHERHUB_STAPLES)
        return ids, has_next
    except Exception as e:  # noqa: BLE001
        print(f"[aetherhub] listing page {page} error: {e}", file=sys.stderr)
        return [], False


# ── ManaStack ─────────────────────────────────────────────────────────────────
#
# ManaStack is a React SPA with no public deck-listing endpoint (the tables/saves
# API requires authentication).  Deck IDs are sequential integers; as of 2026-06
# the max is ~1.26M.  We exploit this by walking backward from the current ceiling
# with a stride (to avoid hitting every single ID) and filtering to:
#   - format.id == 4 (Commander)
#   - private == False
# The stride is calibrated so we sample broadly without hammering the API.
# When the current ceiling is unknown we probe to find it dynamically.
#
# Per-deck: GET manastack.com/api/deck?id=N  (Commander formatId=4)
# Returns {id, name, format:{id,name}, private, cards:[{card:{name},commander,
# sideboard,maybeboard}]}.

_MANASTACK_FORMAT_COMMANDER = 4
_MANASTACK_SCAN_STRIDE = 7       # step between probed IDs; prime to reduce clustering
_MANASTACK_MAX_ID_CACHE: list[int] = []   # mutable cache so workers share state


def _manastack_probe_max_id() -> int:
    """Binary-search for the current highest ManaStack deck ID."""
    if _MANASTACK_MAX_ID_CACHE:
        return _MANASTACK_MAX_ID_CACHE[0]
    lo, hi = 1_000_000, 2_000_000
    # Quick high-bound check
    try:
        r = _cs_get(f"https://manastack.com/api/deck?id={hi}", timeout=15)
        if r.status_code == 200:
            lo = hi
            hi = 3_000_000
    except Exception:  # noqa: BLE001
        pass
    while lo < hi - 100:
        mid = (lo + hi) // 2
        try:
            r = _cs_get(f"https://manastack.com/api/deck?id={mid}", timeout=15)
            if r.status_code == 200:
                lo = mid
            else:
                hi = mid
        except Exception:  # noqa: BLE001
            hi = mid
    _MANASTACK_MAX_ID_CACHE.append(lo)
    return lo


def _fetch_manastack(native_id: str) -> tuple[str | None, list[str]]:
    """Fetch one ManaStack deck by numeric ID string.
    Returns (commander|None, card_names); skips non-Commander / private decks."""
    try:
        r = _cs_get(f"https://manastack.com/api/deck?id={native_id}", timeout=30)
        if r.status_code == 404:
            return None, []
        if r.status_code != 200:
            print(f"[manastack] deck {native_id}: HTTP {r.status_code}", file=sys.stderr)
            return None, []
        data = r.json()
        # Skip non-Commander or private decks
        fmt_id = (data.get("format") or {}).get("id")
        if fmt_id != _MANASTACK_FORMAT_COMMANDER:
            return None, []
        if data.get("private", True):
            return None, []
        commander: str | None = None
        names: list[str] = []
        for entry in (data.get("cards") or []):
            if entry.get("sideboard") or entry.get("maybeboard"):
                continue
            cname = ((entry.get("card") or {}).get("name") or "").strip()
            if not cname:
                continue
            if entry.get("commander") and commander is None:
                commander = cname
            names.append(cname)
        return commander, names
    except Exception as e:  # noqa: BLE001
        print(f"[manastack] fetch {native_id} error: {e}", file=sys.stderr)
        return None, []


def _manastack_recent_page(page: int, pagesize: int = 20) -> tuple[list[str], bool]:
    """'List' ManaStack Commander decks by scanning recent IDs in descending order.
    page=1 starts from the current max ID; each subsequent page steps backward by
    pagesize * _MANASTACK_SCAN_STRIDE IDs.  Returns (candidate_ids, has_next).
    NOTE: many IDs will be Casual/private; _fetch_manastack filters those out.
    The _run_recent loop sees them as empty fetches and does not count them."""
    try:
        max_id = _manastack_probe_max_id()
        step = pagesize * _MANASTACK_SCAN_STRIDE
        start = max_id - (page - 1) * step
        if start <= 0:
            return [], False
        end = max(1, start - step)
        # Sample IDs in [end, start] with stride
        ids = [str(i) for i in range(start, end, -_MANASTACK_SCAN_STRIDE) if i > 0]
        has_next = end > 1
        return ids, has_next
    except Exception as e:  # noqa: BLE001
        print(f"[manastack] listing page {page} error: {e}", file=sys.stderr)
        return [], False


def _edhrec_commander_url(commander: str) -> str:
    slug = commander if "-" in commander and " " not in commander else commander_to_slug(commander)
    slug = slug.lower()  # json.edhrec.com is S3-backed and case-sensitive: mixed case 403s
    return f"https://json.edhrec.com/pages/commanders/{slug}.json"


def _fetch_edhrec(commander: str) -> tuple[str, list[dict]]:
    """EDHREC commander page → (display_name, [{name, synergy, inclusion}]).

    GET json.edhrec.com/pages/commanders/<slug>.json (slug via commander_to_slug,
    mirroring simmander/sim/edhrec_fetcher.py). Records EDHREC's *own* published
    numbers verbatim — we do NOT recompute or renormalize synergy:

      * synergy   = cardview["synergy"] as published (raw float, may be negative).
      * inclusion = EDHREC's inclusion rate = num_decks / potential_decks, i.e.
                    the "X% of N decks" figure EDHREC itself displays. (The raw
                    `inclusion` field on the JSON is a deck *count*, not a rate;
                    the rate is what the contract example shows, and it is
                    EDHREC's own number — no statistics are computed here.)

    `commander` may be a display name or an already-formed slug. The returned
    display name is the commander page's own `header` (clean printed name).
    """
    data = _get_json(_edhrec_commander_url(commander))
    return _fetch_edhrec_from_blob(data, _edhrec_display_name(data, commander))


def _edhrec_display_name(data: dict, fallback: str) -> str:
    """Clean printed commander name from an EDHREC blob.

    EDHREC's page `header` carries a trailing role tag, e.g.
    'Krenko, Mob Boss (Commander)' / '... (Background)' — strip it so the name
    matches the `commander` field on deck records for downstream joins.
    """
    header = str(data.get("header") or fallback).strip()
    return re.sub(r"\s*\((?:Commander|Background|Partner)[^)]*\)\s*$", "", header).strip() or fallback


# ── EDHREC deckpreview discovery (real decklists, source-attributed) ──────────
#
# EDHREC's commander "decks" page lists real public decklists by urlhash; each
# deckpreview returns the full mainboard plus the canonical source URL
# (archidekt.com/decks/<id> or moxfield.com/decks/<publicId>). This is the
# breadth engine: it yields thousands of diverse, source-attributed decklists
# WITHOUT hammering Moxfield's Cloudflare-gated API.

def _edhrec_deck_hashes(commander: str, limit: int = 80) -> list[str]:
    slug = commander if "-" in commander and " " not in commander else commander_to_slug(commander)
    slug = slug.lower()  # S3-backed: mixed case 403s
    data = _get_json(f"https://json.edhrec.com/pages/decks/{slug}.json")
    table = data.get("table") or []
    out = [r.get("urlhash") for r in table if isinstance(r, dict) and r.get("urlhash")]
    return out[:limit]


def _parse_source_url(url: str) -> tuple[str, str] | None:
    """('moxfield.com/decks/AbC' | 'archidekt.com/decks/123') -> (source, id)."""
    if not url:
        return None
    m = re.search(r"archidekt\.com/decks/(\d+)", url)
    if m:
        return "archidekt", m.group(1)
    m = re.search(r"moxfield\.com/decks/([A-Za-z0-9_\-]+)", url)
    if m:
        return "moxfield", m.group(1)
    return None


# EDHREC deckpreview `deck` is either a list of "N Card Name" lines (the
# shape this parser originally read) or a zone object. Captured 2026-10-05:
#   commander:     ["Name", ...]
#   commander_v2:  [["Name", qty], ...]
#   cards:         {"Creature": [["Name", qty], ...], "Land": [...], ...}
# Iterating the object yields the keys cards/commander/commander_v2, which
# were stored as the deck's entire card list.
_PREVIEW_LINE = re.compile(r"^\s*\d+\s+(.*\S)\s*$")


def _names_from_entries(entries) -> list[str]:
    """Names from a zone: 'N Name' lines, bare name strings, or [name, qty] pairs."""
    if isinstance(entries, str):
        entries = [entries]
    if not isinstance(entries, list):
        return []
    names: list[str] = []
    for item in entries:
        name = ""
        if isinstance(item, str):
            m = _PREVIEW_LINE.match(item)
            name = (m.group(1) if m else item).strip()
        elif isinstance(item, (list, tuple)) and item and isinstance(item[0], str):
            name = item[0].strip()
        elif isinstance(item, dict):
            raw = item.get("name") or ""
            name = raw.strip() if isinstance(raw, str) else ""
        if name:
            names.append(name)
    return names


def _card_names_from_preview_deck(deck) -> list[str]:
    """Presence-only card names from a deckpreview `deck` field.

    Accepts the historical line list and the zone object. Does not iterate
    a dict's keys. Commander zones are included; quantity is ignored.
    """
    if isinstance(deck, list):
        names = _names_from_entries(deck)
    elif isinstance(deck, dict):
        names = []
        names.extend(_names_from_entries(deck.get("commander")))
        names.extend(_names_from_entries(deck.get("commander_v2")))
        cards = deck.get("cards")
        if isinstance(cards, dict):
            for group in cards.values():
                names.extend(_names_from_entries(group))
        else:
            names.extend(_names_from_entries(cards))
    else:
        return []
    return list(dict.fromkeys(names))


def _parse_edhrec_deckpreview(data: dict) -> tuple[str, str, str | None, list[str]] | None:
    """deckpreview JSON -> (source, native_id, commander, card_names)."""
    src = _parse_source_url(data.get("url") or "")
    if not src:
        return None
    source, native_id = src
    cmdrs = data.get("commanders") or []
    commander = cmdrs[0] if cmdrs and isinstance(cmdrs[0], str) else None
    names = _card_names_from_preview_deck(data.get("deck"))
    if commander is None and isinstance(data.get("deck"), dict):
        for key in ("commander", "commander_v2"):
            found = _names_from_entries(data["deck"].get(key))
            if found:
                commander = found[0]
                break
    return source, native_id, commander, names


def _fetch_edhrec_deckpreview(urlhash: str) -> tuple[str, str, str | None, list[str]] | None:
    """deckpreview/<urlhash> -> (source, native_id, commander, card_names)."""
    data = _get_json(f"https://edhrec.com/api/deckpreview/{urlhash}")
    return _parse_edhrec_deckpreview(data)


def _fetch_edhrec_deckpreview_dated(urlhash: str):
    """(parsed deckpreview or None, date meta from its `savedate`)."""
    data = _get_json(f"https://edhrec.com/api/deckpreview/{urlhash}")
    return _parse_edhrec_deckpreview(data), deck_dates.deckpreview_meta(data)


# ── Recency-driven discovery (newest-first; bias the corpus to the live meta) ─
#
# Archidekt's deck-search API supports recency ordering and is NOT Cloudflare-
# gated, so it is the primary newest-first source. We walk
#   archidekt.com/api/decks/v3/?orderBy=-updatedAt&formats=3
# from most-recently-updated backward, fetch each deck via _fetch_archidekt, and
# append. Dedup-by-deck_id makes this incremental + resumable: a plain re-run
# starts at page 1 and stops once it hits a run of already-seen pages (only decks
# updated since last time sort to the top), while --resume continues a deep walk
# from a saved page cursor. Archidekt caps a search at ~1000 results (the `next`
# link goes null), so one pass ingests up to the freshest ~1000 Commander decks.
#
# Moxfield's search sits behind the same Cloudflare gate as its deck API (HTTP
# 403 to non-browser clients), so its recency walk degrades to a logged skip and
# Archidekt carries the growth — exactly the fallback the design calls for.

ARCHIDEKT_FORMAT_COMMANDER = 3   # archidekt deckFormat id for Commander / EDH
_RECENT_PAGESIZE = 50


def _archidekt_recent_page(page: int, pagesize: int = _RECENT_PAGESIZE) -> tuple[list[str], bool]:
    """One page of Commander deck ids, most-recently-updated first; (ids, has_next)."""
    url = (f"https://archidekt.com/api/decks/v3/?orderBy=-updatedAt"
           f"&formats={ARCHIDEKT_FORMAT_COMMANDER}&pageSize={pagesize}&page={page}")
    data = _get_json(url)
    rows = [r for r in (data.get("results") or []) if isinstance(r, dict) and r.get("id")]
    ids = [str(r["id"]) for r in rows]
    # Listing rows carry createdAt/updatedAt (verified 2026-11-28): remember them so
    # already-held decks on this page get a free creation-date anchor (_run_recent).
    with _listing_dates_lock:
        for r in rows:
            meta = deck_dates.archidekt_meta(r)
            if meta:
                _ARCHIDEKT_LISTING_DATES[str(r["id"])] = meta
    return ids, bool(data.get("next"))


_listing_dates_lock = threading.Lock()
_ARCHIDEKT_LISTING_DATES: dict[str, dict] = {}


def _moxfield_recent_page(page: int, pagesize: int = _RECENT_PAGESIZE) -> tuple[list[str], bool]:
    """One page of Commander public-ids, newest first. Cloudflare-gated → usually raises."""
    url = (f"https://api2.moxfield.com/v2/decks/search?pageNumber={page}&pageSize={pagesize}"
           f"&sortType=updated&sortDirection=Descending&fmt=commander")
    data = _get_json(url, headers={"Accept": "application/json"})
    res = data.get("data") or []
    ids = [r["publicId"] for r in res if r.get("publicId")]
    return ids, page < int(data.get("totalPages") or 0)


# source -> (page lister, single-deck fetcher). Both fetchers return (commander, names).
# NOTE: "moxfield" is intentionally NOT in this registry.  Moxfield's API sits behind
# Cloudflare and their ToS discourages bulk scraping.  We collect Moxfield decklists
# indirectly via the EDHREC deckpreview path (_fetch_edhrec_deckpreview), which returns
# fully attributed Moxfield deck content without hitting Moxfield's servers directly.
_RECENT_SOURCES = {
    "archidekt": (_archidekt_recent_page, _fetch_archidekt_dated),  # + date meta
    "tappedout": (_tappedout_recent_page, _fetch_tappedout),
    "deckstats": (_deckstats_recent_page, _fetch_deckstats),
    "aetherhub": (_aetherhub_recent_page, _fetch_aetherhub),
    "manastack": (_manastack_recent_page, _fetch_manastack),
}


def _recent_cursor(source: str) -> Path:
    return CORPUS_DIR / f".recent_cursor_{source}"


def _record_listing_creation_dates(corpus: "Corpus", held_ids: list[str]) -> int:
    """Already-held Archidekt decks seen on a listing page: write their createdAt (no
    extra request) as kind 'created' + an id->date anchor. Their updatedAt is NOT
    used — the card list we hold may predate that update. Once per deck (seen key)."""
    n = 0
    for nid in held_ids:
        meta = _ARCHIDEKT_LISTING_DATES.get(str(nid)) or {}
        created = meta.get("deck_created")
        key = f"date:archidekt:{nid}"
        if not created or key in corpus._seen:
            continue
        if corpus.add_deck_date(f"archidekt:{nid}", "archidekt",
                                {"deck_date": created, "deck_date_kind": deck_dates.KIND_CREATED,
                                 "deck_created": created}):
            corpus._mark(key)
            n += 1
    return n


class RecentWalkError(RuntimeError):
    """A newest-first walk could not read a single listing page."""


def _run_recent(corpus: "Corpus", source: str, max_decks: int, resume: bool,
                saturate_pages: int, pagesize: int = _RECENT_PAGESIZE) -> None:
    """Walk a source newest-first, appending decks until `max_decks` new ones are
    written, the source is exhausted, or `saturate_pages` consecutive pages add
    nothing new (the corpus has caught up to the live meta). Resumable via a saved
    page cursor; writes the cursor after every page so an interrupted walk continues."""
    pager, fetch = _RECENT_SOURCES[source]
    cursor = _recent_cursor(source)
    page = 1
    if resume and cursor.exists():
        try:
            page = max(1, int(cursor.read_text(encoding="utf-8").strip()))
        except (ValueError, OSError):
            page = 1
    fetched = 0
    dry_streak = 0
    pages_ok = 0

    while fetched < max_decks:
        try:
            ids, has_next = pager(page, pagesize)
        except Exception as e:  # noqa: BLE001
            print(f"[recent] {source} page {page} failed: {e}", file=sys.stderr)
            if pages_ok == 0:  # nothing read at all: the source is down, not exhausted
                raise RecentWalkError(
                    f"{source}: could not read listing page {page}: {e}") from e
            break  # later page: keep what we got (best-effort)
        pages_ok += 1
        if not ids:
            print(f"[recent] {source}: page {page} empty — exhausted", file=sys.stderr)
            break

        # Skip decks we already hold BEFORE fetching (saves requests + drives the
        # saturation signal); fetch the rest concurrently (network-bound).
        todo = [nid for nid in ids if f"{source}:{nid}" not in corpus._seen]

        def _grab(nid: str):
            try:
                return nid, fetch(nid), None
            except Exception as e:  # noqa: BLE001
                print(f"[recent] {source}:{nid} fetch failed: {e}", file=sys.stderr)
                return nid, None, e

        page_new = 0
        page_done = page_errors = 0
        last_err: Exception | None = None
        if todo:
            with ThreadPoolExecutor(max_workers=6) as ex:
                # Submit lazily-consumable futures so hitting `max_decks` CANCELS the
                # not-yet-started fetches instead of making courtesy-limited requests
                # for decks we would discard. (At most the already-running fetches
                # still complete.)
                futures = [ex.submit(_grab, nid) for nid in todo]
                for fut in futures:
                    if fetched >= max_decks:
                        for f in futures:
                            f.cancel()
                        break
                    try:
                        nid, res, err = fut.result()
                    except Exception:  # noqa: BLE001 — cancelled or worker raised
                        continue
                    page_done += 1
                    if err is not None:
                        page_errors += 1
                        last_err = err
                        continue
                    if res is None:
                        continue
                    cmdr, names, *rest = res  # 3rd item (dated fetchers) = date meta
                    meta = rest[0] if rest else None
                    if corpus.add_deck(f"{source}:{nid}", source, cmdr, names, meta=meta):
                        page_new += 1
                        fetched += 1

        if page_done and page_errors == page_done:
            # Every deck fetch on this page failed: the source is down, not "dry".
            msg = (f"{source}: every deck fetch on page {page} failed "
                   f"({page_errors}); last error: {last_err}")
            if fetched == 0:
                raise RecentWalkError(msg)
            print(f"[recent] {msg} — stopping, keeping {fetched} deck(s)", file=sys.stderr)
            break

        if source == "archidekt":
            _record_listing_creation_dates(corpus, [n for n in ids if n not in todo])
        cursor.write_text(str(page + 1), encoding="utf-8")
        print(f"[recent] {source} page {page}: +{page_new} new "
              f"({fetched} total, {len(ids) - len(todo)} already held)", file=sys.stderr)

        dry_streak = dry_streak + 1 if page_new == 0 else 0
        if dry_streak >= saturate_pages:
            print(f"[recent] {source}: {saturate_pages} dry pages — corpus is current; stopping",
                  file=sys.stderr)
            break
        if not has_next:
            print(f"[recent] {source}: no further pages (reached the search cap)", file=sys.stderr)
            break
        page += 1


# ── Seed commanders (top + diverse archetypes) ────────────────────────────────

def _edhrec_top_commanders(limit: int = 200) -> list[str]:
    """Names from EDHREC's 'Past 2 Years' top-commanders list (year.json)."""
    try:
        data = _get_json("https://json.edhrec.com/pages/commanders/year.json")
        cls = data["container"]["json_dict"]["cardlists"]
    except Exception:  # noqa: BLE001
        return []
    names: list[str] = []
    for cl in cls:
        for cv in cl.get("cardviews", []) or []:
            n = cv.get("name")
            if n:
                names.append(n)
    return names[:limit]


def _run_seeds(corpus: "Corpus", seeds: list[str], decks_per: int,
               expand_similar: bool, max_commanders: int) -> None:
    """Breadth driver: for each commander, write its EDHREC aggregate and pull
    up to `decks_per` real decklists via EDHREC deckpreview. Optionally widen the
    frontier with each commander's `similar` list."""
    queue = list(dict.fromkeys(seeds))
    visited: set[str] = set()
    while queue and len(visited) < max_commanders:
        commander = queue.pop(0)
        key = commander.lower()
        if key in visited:
            continue
        visited.add(key)
        display = commander

        # EDHREC aggregate + similar-commander expansion (one commander fetch).
        try:
            data = _get_json(_edhrec_commander_url(commander))
            display = _edhrec_display_name(data, commander)
            _, cards = _fetch_edhrec_from_blob(data, display)
            corpus.add_edhrec(display, cards, stats=_edhrec_commander_stats(data))
            if expand_similar:
                for s in data.get("similar", []) or []:
                    if isinstance(s, str) and s.lower() not in visited:
                        queue.append(s)
        except Exception as e:  # noqa: BLE001
            print(f"[skip] edhrec-commander:{commander}: {e}", file=sys.stderr)

        # Real decklists for this commander.
        try:
            hashes = _edhrec_deck_hashes(commander, limit=decks_per)
        except Exception as e:  # noqa: BLE001
            print(f"[skip] edhrec-decks:{commander}: {e}", file=sys.stderr)
            hashes = []
        # Fetch deckpreviews concurrently (network-bound); the per-host limiter
        # keeps edhrec.com polite. Results are consumed serially on this thread,
        # so corpus writes need no lock.
        def _grab(h: str):
            try:
                return _fetch_edhrec_deckpreview_dated(h)
            except Exception as e:  # noqa: BLE001
                print(f"[skip] deckpreview:{h}: {e}", file=sys.stderr)
                return None

        if hashes:
            with ThreadPoolExecutor(max_workers=6) as ex:
                for got in ex.map(_grab, hashes):
                    if got is None or got[0] is None:
                        continue
                    (source, nid, cmdr, names), meta = got
                    corpus.add_deck(f"{source}:{nid}", source, cmdr, names, meta=meta)
        print(f"[seeds] {display}: {corpus._written} written so far "
              f"({len(visited)} commanders, {len(queue)} queued)",
              file=sys.stderr)


def _fetch_edhrec_from_blob(data: dict, display: str) -> tuple[str, list[dict]]:
    """Same parse as _fetch_edhrec but on an already-fetched commander blob
    (avoids a duplicate request in the seeds driver)."""
    try:
        cardlists = data["container"]["json_dict"]["cardlists"]
    except (KeyError, TypeError):
        cardlists = data.get("cardlists", []) or []
    by_name: dict[str, dict] = {}
    cards: list[dict] = []
    for cl in cardlists:
        if not isinstance(cl, dict):
            continue
        header = cl.get("header") if isinstance(cl.get("header"), str) else None
        for cv in cl.get("cardviews", cl.get("cards", []) or []):
            if not isinstance(cv, dict):
                continue
            name = cv.get("name") or cv.get("sanitized") or ""
            if not name:
                continue
            if name in by_name:
                # A card listed in several sections (e.g. 'Instants' and 'Lands' for an
                # MDFC): `category` keeps the FIRST section in EDHREC's page order, the
                # full list is kept in `categories`.
                if header and header not in by_name[name]["categories"]:
                    by_name[name]["categories"].append(header)
                continue
            num, pot = cv.get("num_decks"), cv.get("potential_decks")
            inclusion = round(num / pot, 6) if isinstance(num, (int, float)) and isinstance(pot, (int, float)) and pot else None
            entry = {"name": name, "synergy": cv.get("synergy"), "inclusion": inclusion,
                     "category": header, "categories": [header] if header else [],
                     "lift": _num(cv.get("lift")), "num_decks": _int(num),
                     "potential_decks": _int(pot), "trend_zscore": _num(cv.get("trend_zscore"))}
            by_name[name] = entry
            cards.append(entry)
    return display, cards


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _int(v) -> int | None:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _edhrec_commander_stats(data: dict) -> dict:
    """Per-commander stats from the SAME commander page fetch (no extra request):
    container.json_dict.card {num_decks, rank, salt} + top-level bracket_counts,
    budget_counts, tag_counts, savedate_counts, similar (kept as given)."""
    try:
        card = data["container"]["json_dict"].get("card") or {}
    except (KeyError, TypeError, AttributeError):
        card = {}
    if not isinstance(card, dict):
        card = {}
    stats = {"num_decks": _int(card.get("num_decks")), "rank": _int(card.get("rank")),
             "salt": _num(card.get("salt"))}
    for k in ("bracket_counts", "budget_counts", "tag_counts", "savedate_counts", "similar"):
        v = data.get(k)
        stats[k] = v if isinstance(v, (dict, list)) else None
    if card.get("name"):
        stats["edhrec_name"] = card["name"]
    return stats if any(v is not None for v in stats.values()) else {}


# ── CLI ──────────────────────────────────────────────────────────────────────

# Stats crawls + date backfill (crawl.py). Each maps to the granted site it reads.
_CRAWL_MODES = ("edhrec-salt", "edhrec-cards", "edhrec-commanders", "backfill-dates")
_SOURCE_HOSTS.update({"edhrec-salt": "edhrec.com", "edhrec-cards": "edhrec.com",
                      "edhrec-commanders": "edhrec.com", "backfill-dates": "archidekt.com"})


def _run_crawl_mode(args) -> int:
    import logging

    import crawl
    import oracle_names

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        stream=sys.stderr, format="[%(name)s %(asctime)s] %(message)s",
                        datefmt="%H:%M:%S")
    jitter = (crawl.CRAWL_MIN_INTERVAL_S if args.min_delay is None else args.min_delay,
              crawl.CRAWL_MAX_INTERVAL_S if args.max_delay is None else args.max_delay)
    try:  # finite, 0 <= lo <= hi <= ratelimit.MAX_GAP_S (no NaN / inf ever reaches the limiter)
        ratelimit.gap_bounds(MIN_REQUEST_INTERVAL_S, jitter)
    except ValueError as e:
        print(f"invalid --min-delay/--max-delay: {e}", file=sys.stderr)
        return 2
    for knob in ("max_minutes", "refresh_days"):
        v = getattr(args, knob)
        if not math.isfinite(v) or v < 0:
            print(f"invalid --{knob.replace('_', '-')}: {v!r}", file=sys.stderr)
            return 2
    # One run per crawl mode at a time: they share a resumable state file (review M8).
    try:
        with ratelimit.exclusive_lock(CORPUS_DIR / f".crawl_{args.source}.lock", blocking=False):
            return _run_crawl_mode_locked(args, crawl, oracle_names, jitter)
    except TimeoutError:
        print(f"[{args.source}] another {args.source} run holds its lock — not starting",
              file=sys.stderr)
        return 3


def _run_crawl_mode_locked(args, crawl, oracle_names, jitter) -> int:
    corpus = Corpus(batch=args.batch)
    decks_db = Path(args.decks_db)
    if args.source == "edhrec-salt":
        rc = crawl.run_salt(corpus)
    elif args.source == "backfill-dates":
        ids = [int(x) for x in (args.ids or "").split(",") if x.strip()] or None
        rc = crawl.run_backfill_dates(corpus, decks_db, args.max_requests,
                                      jitter=jitter, ids=ids, refresh_days=args.refresh_days)
    else:
        cards_path = Path(args.cards) if args.cards else oracle_names.default_cards_path()
        oracle = oracle_names.OracleNames.from_file(cards_path)  # fail loudly if unreadable
        print(f"[names] {len(oracle):,} oracle names from {cards_path}", file=sys.stderr)
        if args.source == "edhrec-cards":
            rc = crawl.run_cards(corpus, oracle, decks_db, args.max_minutes,
                                 refresh_days=args.refresh_days, only=args.name or None,
                                 max_cards=args.max_cards, jitter=jitter)
        else:
            names = args.name or crawl.corpus_commanders(decks_db, args.from_corpus)
            rc = crawl.run_commanders(corpus, oracle, names, args.max_minutes,
                                      refresh_days=args.refresh_days)
    print(corpus.report(), file=sys.stderr)
    return rc

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Append raw decklists to the SP3 corpus.")
    ap.add_argument("source", choices=["archidekt", "moxfield", "edhrec", "seeds", "recent",
                                       *_CRAWL_MODES])
    ap.add_argument("--max-minutes", type=float, default=60.0,
                    help="[edhrec-cards/edhrec-commanders] stop starting requests after this")
    ap.add_argument("--refresh-days", type=float, default=30.0,
                    help="[edhrec-cards/edhrec-commanders] skip items fetched more recently")
    ap.add_argument("--name", action="append", default=[],
                    help="[edhrec-cards/edhrec-commanders] explicit card/commander (repeatable)")
    ap.add_argument("--max-cards", type=int, default=None,
                    help="[edhrec-cards] stop after this many cards (rehearsals)")
    ap.add_argument("--from-corpus", type=int, default=300,
                    help="[edhrec-commanders] the N most-played corpus commanders")
    ap.add_argument("--max-requests", type=int, default=10,
                    help="[backfill-dates] request budget for this run")
    ap.add_argument("--min-delay", type=float, default=None,
                    help="[edhrec-cards/backfill-dates] random gap lower bound, s (default 6)")
    ap.add_argument("--max-delay", type=float, default=None,
                    help="[edhrec-cards/backfill-dates] random gap upper bound, s (default 60)")
    ap.add_argument("--cards", default=None,
                    help="cards.json for oracle names (default $SIMMANDER_CARDS or data/cards.json)")
    ap.add_argument("--decks-db", default=str(ROOT / "data" / "decks.sqlite"),
                    help="[crawl modes] corpus decks.sqlite (read-only: priorities, undated decks)")
    ap.add_argument("--verbose", action="store_true", help="DEBUG logging (chosen delays)")
    ap.add_argument("--id", help="single native deck id / commander name")
    ap.add_argument("--ids", help="comma-separated native ids / commander names")
    ap.add_argument("--batch", default="auto", help="batch label for the output filename")
    ap.add_argument("--recent-source", default=None,
                    choices=["archidekt", "tappedout", "deckstats", "aetherhub", "manastack"],
                    help="[recent] which site to walk newest-first")
    ap.add_argument("--max", type=int, default=1000,
                    help="[recent] stop after writing this many new decks")
    ap.add_argument("--saturate-pages", type=int, default=5,
                    help="[recent] stop after this many consecutive all-already-seen pages")
    ap.add_argument("--resume", action="store_true",
                    help="[recent] continue from the saved page cursor instead of page 1")
    ap.add_argument("--decks-per", type=int, default=60,
                    help="[seeds] max real decklists to pull per commander")
    ap.add_argument("--max-commanders", type=int, default=120,
                    help="[seeds] stop after visiting this many commanders")
    ap.add_argument("--no-expand", action="store_true",
                    help="[seeds] do NOT widen via each commander's 'similar' list")
    ap.add_argument("--top", type=int, default=0,
                    help="[seeds] also seed from EDHREC's top-N commanders (year.json)")
    args = ap.parse_args(argv)

    # Compliance block: refuse before creating any corpus file (see _BLOCKED_HOSTS).
    if _source_disabled(args.source) or (
            args.source == "recent" and _source_disabled(args.recent_source)):
        which = args.recent_source if args.source == "recent" else args.source
        print(f"[disabled] source '{which}' is not permitted yet "
              f"(no permission grant from that site is on file; we contact each site "
              f"individually — add a grant to permissions.json once we have talked to "
              f"them); see {_COMPLIANCE_DOC}",
              file=sys.stderr)
        return 2
    if args.source == "recent" and not args.recent_source:
        ap.error("recent: pass --recent-source explicitly (and check that site's terms first)")

    if args.source in _CRAWL_MODES:
        return _run_crawl_mode(args)

    corpus = Corpus(batch=args.batch)

    if args.source == "recent":
        try:
            _run_recent(corpus, args.recent_source, max_decks=args.max,
                        resume=args.resume, saturate_pages=args.saturate_pages)
        except RecentWalkError as e:
            print(f"[recent] FAILED — {e}", file=sys.stderr)
            print(corpus.report(), file=sys.stderr)
            return 1
        print(corpus.report(), file=sys.stderr)
        return 0

    if args.source == "seeds":
        seeds: list[str] = []
        if args.id:
            seeds.append(args.id)
        if args.ids:
            seeds += [x.strip() for x in args.ids.split(",") if x.strip()]
        if args.top:
            seeds += _edhrec_top_commanders(limit=args.top)
        if not seeds:
            ap.error("seeds: provide --id/--ids commander name(s) and/or --top N")
        _run_seeds(corpus, seeds, decks_per=args.decks_per,
                   expand_similar=not args.no_expand,
                   max_commanders=args.max_commanders)
        print(corpus.report(), file=sys.stderr)
        return 0

    ids = [args.id] if args.id else []
    if args.ids:
        ids += [x.strip() for x in args.ids.split(",") if x.strip()]
    if not ids:
        ap.error("provide --id or --ids")

    for nid in ids:
        try:
            if args.source == "archidekt":
                cmdr, names, meta = _fetch_archidekt_dated(nid)
                corpus.add_deck(f"archidekt:{nid}", "archidekt", cmdr, names, meta=meta)
            elif args.source == "moxfield":
                cmdr, names = _fetch_moxfield(nid)
                corpus.add_deck(f"moxfield:{nid}", "moxfield", cmdr, names)
            elif args.source == "edhrec":
                data = _get_json(_edhrec_commander_url(nid))
                display, cards = _fetch_edhrec_from_blob(data, _edhrec_display_name(data, nid))
                corpus.add_edhrec(display, cards, stats=_edhrec_commander_stats(data))
        except Exception as e:  # noqa: BLE001 — keep going; report at end
            print(f"[skip] {args.source}:{nid}: {e}", file=sys.stderr)
    print(corpus.report(), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
