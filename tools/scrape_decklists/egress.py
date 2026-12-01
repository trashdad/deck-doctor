"""Outbound-IP rotation for the decklist scrapers — a FALLBACK LADDER.

Owner's priority order (2026-11-29), lowest `priority` first:
  1. Mullvad via Tailscale exit nodes      (primary)
  2. internal Tailscale endpoints          (secondary)
  3. IPRoyal Mobile                        (tertiary)
  4. IPRoyal Residential                   (quaternary)
  —  and "direct" (the host's own IP) as the picker's built-in last resort
     when every tier is unhealthy/cooling.

Only the best tier with any healthy, non-cooling entry serves traffic; deeper
tiers are fallbacks, so paid IPRoyal traffic only happens when the higher
tiers break. Entries sharing a tier rotate round-robin with jitter.

Rotation only CHANGES which outbound IP carries a scheduled request — it never
adds requests, retries, or speeds anything up. The granted per-host rate
(runner._throttle + ratelimit) is untouched.

Roster: built from the SCRAPE_EGRESS_CONFIG JSON if set, else from the
hub-style IPRoyal env credentials (tiers 3 and 4), else empty (direct only).
Config JSON (see egress.example.json):
  {"egresses": [
      {"name": "mullvad-exit-1",   "type": "socks5", "url": "socks5h://127.0.0.1:1055", "priority": 1},
      {"name": "tailnet-legion",   "type": "socks5", "url": "socks5h://<tailnet-ip>:1055", "priority": 2},
      {"name": "iproyal-mobile",   "type": "iproyal", "kind": "mobile", "priority": 3},
      {"name": "iproyal-residential", "type": "iproyal", "kind": "residential", "priority": 4}
  ]}

IPRoyal credentials come from the hub secret files' env names:
  IPROYAL_EGRESS_SERVER / IPROYAL_EGRESS_USERNAME / IPROYAL_EGRESS_PASSWORD
  IPROYAL_MOBILE_SERVER / IPROYAL_MOBILE_USERNAME / IPROYAL_MOBILE_PASSWORD
(SERVER may be the literal "host=geo.iproyal.com:12321" form; both pools share
the gateway geo.iproyal.com:12321, the credentials pick the pool.)

Health policy (mirrors simmander-tracker's proxy_pool, simplified):
  - every entry starts healthy;
  - N consecutive transport errors (default 3) mark it unhealthy for 60 s
    (the ladder then drops to the next tier);
  - a 403/429 parks it (cool) for that host for `cool_seconds` (default 600);
  - if every entry is unhealthy/cooling, "direct" is the last resort.

Browser transport: one STICKY pick per Chrome session — an IPRoyal
fresh-IP-per-connection proxy would break Cloudflare's challenge, so sticky
picks append `_session-<token>_lifetime-<n>m` to the password. On transport
failure the runner restarts the session and re-picks on the ladder.

Diagnostics: failures log `[egress] <host> via <name>: ...`; `summary()`
(also printed by an atexit hook once any proxied request happened) shows the
per-egress tally, so "banned IP" vs "other issue" shows up in the logs.
"""
from __future__ import annotations

import atexit
import json
import os
import random
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

DIRECT = "direct"
IPROYAL_GATEWAY = "geo.iproyal.com:12321"

MAX_CONSECUTIVE_FAILURES = 3
UNHEALTHY_FOR_SECS = 60.0
COOL_SECONDS = 600.0
COOL_CODES = (403, 429)


@dataclass
class Egress:
    """One outbound path. `url` None means the host's own IP (direct).

    `priority` puts the entry on a fallback ladder (lower = earlier). The
    picker uses ONLY the best (lowest-priority) tier that has any healthy,
    non-cooling entry; deeper tiers are fallbacks. Entries with equal
    priority share one tier and rotate round-robin.

    For iproyal entries, `creds`/`gateway`/`country`/`lifetime_min` are kept so
    a STICKY variant (same IP for a whole browser session) can be rebuilt."""

    name: str
    url: str | None = None
    kind: str = DIRECT  # direct | http | socks5 | iproyal
    priority: int = 0
    creds: tuple[str, str] | None = None
    gateway: str = IPROYAL_GATEWAY
    country: str = "us"
    lifetime_min: int = 60

    @property
    def direct(self) -> bool:
        return self.url is None

    @property
    def has_auth(self) -> bool:
        """True when using this egress means sending a username/password."""
        if self.creds:
            return True
        return bool(self.url) and "@" in self.url.partition("://")[2].split("/", 1)[0]


def _clean(v: str) -> str:
    return (v or "").strip().strip("\"'")


def _clean_host(host: str) -> str:
    host = _clean(host) or IPROYAL_GATEWAY
    return host[5:].strip() if host.lower().startswith("host=") else host


def iproyal_url(user: str, password: str, *, host: str = IPROYAL_GATEWAY,
                country: str = "us", session: str | None = None,
                lifetime_min: int = 60) -> str | None:
    """`http://user:pass[_country-X][_session-S_lifetime-Nm]@gateway` — the
    simmander-tracker format. session=None → rotating (fresh IP per request)."""
    user, password = _clean(user), _clean(password)
    if not (user and password):
        return None
    suffix = f"_country-{country}"
    if session:
        suffix += f"_session-{session}_lifetime-{lifetime_min}m"
    return f"http://{user}:{password}{suffix}@{_clean_host(host)}"


def _iproyal_entry(name: str, cfg: dict, env_prefix: str,
                   priority: int = 0, session: str | None = None) -> Egress | None:
    user = os.environ.get(f"{env_prefix}_USERNAME") or cfg.get("username")
    password = os.environ.get(f"{env_prefix}_PASSWORD") or cfg.get("password")
    server = os.environ.get(f"{env_prefix}_SERVER") or cfg.get("server") or IPROYAL_GATEWAY
    country = str(cfg.get("country") or "us")
    lifetime = int(cfg.get("lifetime_min") or 60)
    user, password = _clean(user or ""), _clean(password or "")
    if not (user and password):
        return None
    url = iproyal_url(user, password, host=server, country=country,
                      session=session, lifetime_min=lifetime)
    return Egress(name, url, kind="iproyal", priority=priority,
                  creds=(user, password),
                  gateway=_clean_host(server), country=country,
                  lifetime_min=lifetime)


class Roster:
    """Round-robin (with jitter) rotation with per-entry health + cooling."""

    def __init__(self, entries: list[Egress]):
        self._entries = list(entries)
        self._lock = threading.Lock()
        self._cursor = random.randint(0, max(0, len(self._entries) - 1))
        self._failures: dict[str, int] = {e.name: 0 for e in self._entries}
        self._unhealthy_since: dict[str, float] = {}
        self._cooling: dict[tuple[str, str | None], tuple[float, str]] = {}
        self._used: dict[tuple[str, str | None], int] = {}
        self._ok: dict[tuple[str, str | None], int] = {}

    @property
    def size(self) -> int:
        return len(self._entries)

    def _direct(self) -> Egress:
        return Egress(DIRECT, None, kind=DIRECT)

    def pick(self, host: str | None = None, *, sticky: bool = False,
             session: str | None = None, no_auth: bool = False,
             avoid=()) -> Egress:
        """Next available egress for `host`, on the fallback ladder: only the best
        (lowest `priority`) tier with any healthy, non-cooling entry serves
        traffic; deeper tiers are fallbacks. Entries sharing a tier rotate
        round-robin with jitter. When every entry is unhealthy or cooling,
        falls back to direct so a dead pool never deadlocks the walk.

        no_auth=True (the Chrome transport) skips every entry that needs a
        username/password: Chrome's --proxy-server cannot send them, and a
        password on Chrome's command line is readable by every user via `ps`.
        avoid: names to skip (the TappedOut browser avoids egresses that already
        failed in this run, so a retry really uses a different IP)."""
        with self._lock:
            self._maybe_recheck()
            now = time.time()
            tiers: dict[int, list[int]] = {}
            for i, e in enumerate(self._entries):
                if e.name in self._unhealthy_since:
                    continue
                if no_auth and e.has_auth:
                    continue
                if e.name in avoid:
                    continue
                until = self._cooling.get((e.name, host)) or self._cooling.get((e.name, None))
                if until and until[0] > now:
                    continue
                tiers.setdefault(e.priority, []).append(i)
            if not tiers:
                return self._direct()
            avail = tiers[min(tiers)]
            self._cursor = (self._cursor + random.randint(1, max(1, len(avail)))) % len(avail)
            e = self._entries[avail[self._cursor]]
        if e.kind == "iproyal" and sticky and session and e.creds:
            # Chrome needs ONE IP for a whole session, not a fresh IP per
            # connection: rebuild the URL with the sticky routing suffix.
            url = iproyal_url(*e.creds, host=e.gateway, country=e.country,
                              session=session, lifetime_min=e.lifetime_min)
            e = Egress(e.name, url, kind="iproyal", creds=e.creds,
                       gateway=e.gateway, country=e.country,
                       lifetime_min=e.lifetime_min)
        key = (e.name, host)
        with self._lock:
            self._used[key] = self._used.get(key, 0) + 1
        return e

    def report_success(self, e: Egress, host: str | None = None) -> None:
        with self._lock:
            self._failures[e.name] = 0
            key = (e.name, host)
            self._ok[key] = self._ok.get(key, 0) + 1

    def report_failure(self, e: Egress, host: str | None = None) -> None:
        with self._lock:
            self._failures[e.name] = self._failures.get(e.name, 0) + 1
            if (self._failures[e.name] >= MAX_CONSECUTIVE_FAILURES
                    and e.name not in self._unhealthy_since):
                self._unhealthy_since[e.name] = time.time()
                print(f"[egress] marking {e.name!r} unhealthy after "
                      f"{self._failures[e.name]} consecutive failures",
                      file=sys.stderr)

    def cool(self, e: Egress, host: str | None, seconds: float, reason: str) -> None:
        with self._lock:
            self._cooling[(e.name, host)] = (time.time() + seconds, reason)
        print(f"[egress] cooling {e.name!r} for {host or 'all sites'} "
              f"{seconds:.0f}s ({reason})", file=sys.stderr)

    def summary(self) -> str:
        with self._lock:
            lines = ["[egress] rotation summary:"]
            for e in self._entries:
                keys = [k for k in self._used if k[0] == e.name]
                used = sum(self._used.get(k, 0) for k in keys)
                ok = sum(self._ok.get(k, 0) for k in keys)
                fails = self._failures.get(e.name, 0)
                unhealthy = e.name in self._unhealthy_since
                lines.append(
                    f"[egress]   {e.name:26s} used={used:5d} ok={ok:5d} "
                    f"fails={fails} {'UNHEALTHY' if unhealthy else 'healthy'}")
            return "\n".join(lines)

    def _maybe_recheck(self) -> None:
        now = time.time()
        for name, since in list(self._unhealthy_since.items()):
            if now - since >= UNHEALTHY_FOR_SECS:
                del self._unhealthy_since[name]
                self._failures[name] = 0
                print(f"[egress] retrying previously-unhealthy {name!r}",
                      file=sys.stderr)


# ── singleton ─────────────────────────────────────────────────────────────────

_roster: Roster | None = None
_roster_lock = threading.Lock()


def _roster_from_env() -> list[Egress]:
    """Env-cred roster: the owner's fallback ladder — IPRoyal Mobile (tier 3)
    before IPRoyal Residential (tier 4). No 'direct' entry: direct remains the
    picker's built-in last resort when every tier is down. Mullvad/internal
    Tailscale tiers (1-2) come from the config JSON."""
    entries: list[Egress] = []
    if os.environ.get("IPROYAL_MOBILE_USERNAME") and os.environ.get("IPROYAL_MOBILE_PASSWORD"):
        e = _iproyal_entry("iproyal-mobile", {}, "IPROYAL_MOBILE", priority=3)
        if e:
            entries.append(e)
    if os.environ.get("IPROYAL_EGRESS_USERNAME") and os.environ.get("IPROYAL_EGRESS_PASSWORD"):
        e = _iproyal_entry("iproyal-residential", {}, "IPROYAL_EGRESS", priority=4)
        if e:
            entries.append(e)
    entries.sort(key=lambda e: e.priority)
    return entries


def _roster_from_config(path: Path) -> list[Egress]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries: list[Egress] = []
    for cfg in raw.get("egresses", []):
        if not isinstance(cfg, dict):
            continue
        name = str(cfg.get("name") or "").strip()
        typ = str(cfg.get("type") or "").strip()
        if not name:
            continue
        if typ == DIRECT:
            try:
                prio = int(cfg.get("priority") or 0)
            except (TypeError, ValueError):
                prio = 0
            entries.append(Egress(name, None, kind=DIRECT, priority=prio))
        elif typ in ("http", "socks5"):
            url = str(cfg.get("url") or "").strip()
            if url:
                try:
                    prio = int(cfg.get("priority") or 0)
                except (TypeError, ValueError):
                    prio = 0
                entries.append(Egress(name, url, kind=typ, priority=prio))
        elif typ == "iproyal":
            prefix = ("IPROYAL_MOBILE" if cfg.get("kind") == "mobile"
                      else "IPROYAL_EGRESS")
            try:
                prio = int(cfg.get("priority") or 0)
            except (TypeError, ValueError):
                prio = 0
            e = _iproyal_entry(name, cfg, prefix, priority=prio)
            if e:
                entries.append(e)
    if not entries:
        entries.append(Egress(DIRECT, None, kind=DIRECT))
    return entries


def get_roster() -> Roster:
    """Lazy singleton: config JSON → env creds → [direct]."""
    global _roster
    if _roster is not None:
        return _roster
    with _roster_lock:
        if _roster is None:
            path = os.environ.get("SCRAPE_EGRESS_CONFIG")
            entries: list[Egress]
            if path:
                try:
                    entries = _roster_from_config(Path(path))
                except (OSError, ValueError) as exc:
                    print(f"[egress] cannot read {path}: {exc} — using env creds/direct",
                          file=sys.stderr)
                    entries = _roster_from_env()
            else:
                entries = _roster_from_env()
            _roster = Roster(entries)
            names = ", ".join(e.name for e in entries)
            print(f"[egress] roster: {names}", file=sys.stderr)
        return _roster


def reset_for_tests() -> None:
    global _roster
    with _roster_lock:
        _roster = None


def pick(host: str | None = None, *, sticky: bool = False,
         session: str | None = None, no_auth: bool = False, avoid=()) -> Egress:
    return get_roster().pick(host, sticky=sticky, session=session, no_auth=no_auth,
                             avoid=avoid)


def report_success(e: Egress, host: str | None = None) -> None:
    get_roster().report_success(e, host)


def report_failure(e: Egress, host: str | None = None) -> None:
    get_roster().report_failure(e, host)


def cool(e: Egress, host: str | None, seconds: float, reason: str) -> None:
    get_roster().cool(e, host, seconds, reason)


def _atexit_summary() -> None:
    try:
        if _roster is not None:
            print(_roster.summary(), file=sys.stderr)
    except Exception:  # noqa: BLE001 — never break exit for a summary
        pass


atexit.register(_atexit_summary)
