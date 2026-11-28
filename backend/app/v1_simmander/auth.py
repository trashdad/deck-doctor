"""Bearer-token auth + rate limits for /v1/simmander (fail closed).

Order per request (cheapest first):
  1. per-client-IP limit (DECKDOCTOR_API_IP_RATE_PER_MIN, default 1200/min) -> 429
  2. DECKDOCTOR_API_TOKENS unset/empty -> 503 "disabled"
  3. missing / wrong token -> 401; more than DECKDOCTOR_API_AUTH_FAIL_PER_MIN (default 30)
     failures per IP per minute -> 429 instead
  4. per-token limit (DECKDOCTOR_API_RATE_PER_MIN, default 600/min) -> 429

Client IP = `request.client.host` as uvicorn sets it. Behind the prod nginx this is
trustworthy: nginx appends $remote_addr to X-Forwarded-For and uvicorn's proxy-headers
handling trusts that header only from 127.0.0.1 (its forwarded_allow_ips default),
taking the address nginx appended, never a client-supplied one. This module itself
reads no forwarding header. Tokens are compared with hmac.compare_digest against every
configured token (no early exit), never logged or echoed; limiters key on a SHA-256
fingerprint of the token, not the token.
"""

from __future__ import annotations

import hashlib
import hmac
import threading
import time

from fastapi import HTTPException, Request

from . import settings

_MAX_KEYS = 10000


class RateLimiter:
    """Fixed one-minute window per key. In-process (one uvicorn worker in prod)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._windows: dict[str, tuple[int, int]] = {}

    def hit(self, key: str, limit: int, now: float | None = None) -> int | None:
        """None if allowed (and counted), else seconds until the window resets."""
        t = time.time() if now is None else now
        window = int(t // 60)
        with self._lock:
            if len(self._windows) > _MAX_KEYS:          # bound memory: drop stale windows
                self._windows = {k: v for k, v in self._windows.items() if v[0] == window}
            start, count = self._windows.get(key, (window, 0))
            if start != window:
                start, count = window, 0
            if count >= limit:
                return max(1, int((window + 1) * 60 - t))
            self._windows[key] = (start, count + 1)
            return None

    def reset(self) -> None:
        with self._lock:
            self._windows.clear()


LIMITER = RateLimiter()          # per token
IP_LIMITER = RateLimiter()       # per client IP, before any token work
FAIL_LIMITER = RateLimiter()     # failed auth attempts per client IP


def reset_all() -> None:
    for lim in (LIMITER, IP_LIMITER, FAIL_LIMITER):
        lim.reset()


def _presented_token(request: Request) -> str | None:
    header = request.headers.get("authorization") or ""
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


def _too_many(retry: int) -> HTTPException:
    return HTTPException(429, "rate limit exceeded", headers={"Retry-After": str(retry)})


def _unauthorized(ip: str, detail: str) -> HTTPException:
    retry = FAIL_LIMITER.hit(ip, settings.auth_fail_per_min())
    if retry is not None:
        return _too_many(retry)
    return HTTPException(401, detail, headers={"WWW-Authenticate": "Bearer"})


def require_token(request: Request) -> None:
    ip = request.client.host if request.client else "unknown"
    retry = IP_LIMITER.hit(ip, settings.ip_rate_per_min())
    if retry is not None:
        raise _too_many(retry)
    tokens = settings.api_tokens()
    if not tokens:
        raise HTTPException(503, "the simmander data API is disabled on this deployment")
    presented = _presented_token(request)
    if presented is None:
        raise _unauthorized(ip, "missing bearer token")
    p = presented.encode("utf-8")
    ok = False
    for t in tokens:
        ok |= hmac.compare_digest(p, t.encode("utf-8"))
    if not ok:
        raise _unauthorized(ip, "invalid bearer token")
    retry = LIMITER.hit(hashlib.sha256(p).hexdigest(), settings.rate_per_min())
    if retry is not None:
        raise _too_many(retry)
