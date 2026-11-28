"""THE per-site request limiter, shared by every scraper process on this machine.

There is exactly one cross-process limiter (this module); runner._request_gate()
calls it for every outbound request, every redirect hop included. It is always on.

Layout under the limiter directory (default <repo>/data/.ratelimit/, override with
DECKDOCTOR_RATELIMIT_DIR):

    <key>.lock   exclusive lock (fcntl.flock on Linux, msvcrt.locking on Windows)
    <key>.last   JSON {"v": 2, "boot": <boot id>, "mono_next": s, "wall_next": s}:
                 the earliest moment the NEXT request to this site may start

Claim at send time (not a reservation made before a sleep): a caller takes the
lock, and only if now >= next_allowed does it claim the slot — writing
next_allowed = now + gap — and return to send immediately. Otherwise it releases
the lock, sleeps until next_allowed and tries again. A process that oversleeps or
is descheduled therefore re-checks under the lock before it sends, so two starts can
never be closer than the gap because one caller woke late (review H6).

Clocks (review H5): `mono_next` is on time.monotonic(), which on Linux is the
system-wide CLOCK_MONOTONIC — the same for every process and immune to wall-clock
steps — tagged with the kernel boot id (/proc/sys/kernel/random/boot_id). After a
reboot, or where no boot id exists (Windows dev box), `wall_next` is used instead.

Fail closed: an unreadable, non-finite or impossible (> MAX_GAP_S ahead) state is
logged as an ERROR and replaced by "next request one full gap from now" — never by
"send now". Invalid intervals / jitter raise ValueError.

Gap after a request: `interval` (the larger of the per-host default, the grant's
min_interval_s and the blanket 6 s floor) — or, for the large crawls (owner rule
2026-11-28), a uniformly RANDOM gap in [max(lo, interval), max(hi, lo, interval)]
drawn from random.SystemRandom (os.urandom-backed). The key is the permission
grant's base host (edhrec.com covers json.edhrec.com AND edhrec.com).
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import random
import re
import threading
import time
from pathlib import Path

if os.name == "nt":  # pragma: no cover - exercised on the Windows dev box
    import msvcrt
else:
    import fcntl

log = logging.getLogger("ratelimit")

# No gap (grant, floor or jitter bound) may exceed this; a stored next_allowed further
# ahead than this is impossible and therefore corrupt or a clock jump.
MAX_GAP_S = 3600.0
LOCK_TIMEOUT_S = 600.0

_RNG = random.SystemRandom()

_stats_lock = threading.Lock()
_stats: dict[str, list[float]] = {}  # key -> [count, sum of gaps] for jittered calls


def _safe_key(key: str) -> str:
    key = re.sub(r"[^a-z0-9._-]+", "_", (key or "").lower()).strip("._")
    if not key:
        raise ValueError("rate-limit key is empty")
    return key


def _finite(x, what: str) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        raise ValueError(f"{what} must be a number, got {x!r}") from None
    if not math.isfinite(v) or v < 0 or v > MAX_GAP_S:
        raise ValueError(f"{what} must be finite and within [0, {MAX_GAP_S:g}] s, got {x!r}")
    return v


def boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip() or None
    except OSError:
        return None


# ── file locks ──────────────────────────────────────────────────────────────────

def _real_wait(seconds: float) -> None:
    """A wait that does not go through time.sleep (tests stub time.sleep to a no-op;
    the lock retry wait must stay real)."""
    threading.Event().wait(seconds)


def _lock_fd(fd: int, timeout: float | None, blocking: bool = True) -> bool:
    if os.name != "nt":
        if blocking and timeout is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return True
        deadline = time.monotonic() + (timeout or 0.0)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if not blocking or time.monotonic() >= deadline:
                    return False
                _real_wait(0.05)
    deadline = time.monotonic() + (timeout if timeout is not None else 1e9)  # pragma: no cover
    while True:  # pragma: no cover - Windows branch
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            if not blocking or time.monotonic() >= deadline:
                return False
            _real_wait(0.01)


def _unlock_fd(fd: int) -> None:
    if os.name != "nt":
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    os.lseek(fd, 0, os.SEEK_SET)  # pragma: no cover
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # pragma: no cover


@contextlib.contextmanager
def exclusive_lock(path: Path, timeout: float | None = LOCK_TIMEOUT_S, blocking: bool = True):
    """Cross-process exclusive lock on `path` (created if missing). Raises TimeoutError
    when it cannot be taken (non-blocking: immediately)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o664)
    try:
        if not _lock_fd(fd, timeout, blocking):
            raise TimeoutError(f"lock {path} is held by another process")
        try:
            yield
        finally:
            _unlock_fd(fd)
    finally:
        os.close(fd)


# ── the limiter ─────────────────────────────────────────────────────────────────

def gap_bounds(interval: float, jitter: tuple[float, float] | None) -> tuple[float, float]:
    """(lo, hi) of the gap after a request. Never below `interval` (grant + floor)."""
    interval = _finite(interval, "interval")
    if not jitter:
        return interval, interval
    if len(jitter) != 2:
        raise ValueError(f"jitter must be (lo, hi), got {jitter!r}")
    j_lo, j_hi = _finite(jitter[0], "jitter lo"), _finite(jitter[1], "jitter hi")
    if j_lo > j_hi:
        raise ValueError(f"jitter lo {j_lo:g} > hi {j_hi:g}")
    lo = max(j_lo, interval)
    hi = max(j_hi, lo)
    return lo, hi


def _read_next(path: Path, key: str, now_mono: float, now_wall: float, boot: str | None,
               conservative: float) -> tuple[float, bool]:
    """(next_allowed on the monotonic clock, repaired?). Fails closed on anything odd:
    next_allowed becomes one full gap from now and the caller rewrites the file."""
    try:
        raw = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return now_mono, False  # first request to this site
    except (OSError, UnicodeDecodeError) as e:
        log.error("%s: cannot read %s (%s) — waiting one full gap", key, path, e)
        return now_mono + conservative, True
    try:
        st = json.loads(raw)
        if isinstance(st, (int, float)):  # v1 file: a bare wall-clock float
            st = {"wall_next": float(st)}
        if not isinstance(st, dict):
            raise ValueError("not an object")
        wall_next = float(st["wall_next"])
        mono_next = float(st["mono_next"]) if "mono_next" in st else None
        if not math.isfinite(wall_next) or (mono_next is not None and not math.isfinite(mono_next)):
            raise ValueError("non-finite timestamp")
    except (ValueError, KeyError, TypeError) as e:
        log.error("%s: %s is corrupt (%s) — waiting one full gap", key, path, e)
        return now_mono + conservative, True
    if boot is not None and st.get("boot") == boot and mono_next is not None:
        nxt = mono_next
    else:  # other boot, or no boot id: only the wall clock relates the two
        nxt = now_mono + (wall_next - now_wall)
    if nxt - now_mono > MAX_GAP_S:
        log.error("%s: next request %.0fs ahead (> %.0fs max gap) — clock jump or corrupt "
                  "state; waiting one full gap", key, nxt - now_mono, MAX_GAP_S)
        return now_mono + conservative, True
    return nxt, False


def _write_state(path: Path, bid: str | None, mono_next: float, wall_next: float) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps({"v": 2, "boot": bid, "mono_next": mono_next,
                               "wall_next": wall_next}), encoding="ascii")
    os.replace(tmp, path)


def acquire(key: str, interval: float, directory: Path, *,
            jitter: tuple[float, float] | None = None, rng=None,
            clock=None, wall=None, sleep=None, boot: str | None | bool = True) -> float:
    """Block until this caller may send a request to `key`, claim that slot, return the
    seconds waited. The caller must send immediately after this returns.

    Raises OSError / TimeoutError when the limiter directory or lock is unusable (a
    scraper that cannot coordinate must not send) and ValueError for bad parameters."""
    lo, hi = gap_bounds(interval, jitter)
    if hi <= 0:
        return 0.0
    clock = clock or time.monotonic
    wall = wall or time.time
    sleep = sleep or time.sleep
    bid = boot_id() if boot is True else (boot or None)
    directory = Path(directory)
    key = _safe_key(key)
    lock_path = directory / f"{key}.lock"
    last_path = directory / f"{key}.last"
    waited = 0.0
    while True:
        with exclusive_lock(lock_path):
            now_m, now_w = float(clock()), float(wall())
            nxt, repaired = _read_next(last_path, key, now_m, now_w, bid, hi)
            if repaired:
                _write_state(last_path, bid, nxt, now_w + (nxt - now_m))
            if now_m >= nxt:
                gap = lo if hi <= lo else (rng or _RNG).uniform(lo, hi)
                gap = min(max(float(gap), lo), hi)
                _write_state(last_path, bid, now_m + gap, now_w + gap)
                break
            wait = nxt - now_m  # in (0, MAX_GAP_S]: _read_next fails closed beyond that
        # Sleep OUTSIDE the lock, then re-check (claim at send time).
        sleep(wait)
        waited += wait
    if jitter:
        log.debug("%s: claimed after %.1fs; next gap %.1fs (random in [%.0f, %.0f])",
                  key, waited, gap, lo, hi)
        with _stats_lock:
            s = _stats.setdefault(key, [0, 0.0])
            s[0] += 1
            s[1] += gap
    return waited


def jitter_summary(key: str | None = None) -> dict[str, tuple[int, float]]:
    """key -> (jittered requests, mean random gap in s) for this process."""
    with _stats_lock:
        items = {k: v for k, v in _stats.items() if key is None or k == _safe_key(key)}
        return {k: (int(c), (t / c) if c else 0.0) for k, (c, t) in items.items()}


def log_jitter_summary() -> None:
    for k, (n, mean) in sorted(jitter_summary().items()):
        log.info("%s: %d randomized requests, mean gap %.1fs", k, n, mean)
