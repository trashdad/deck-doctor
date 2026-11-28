"""Environment-driven settings for the /v1/simmander serving API.

Every value is read per call (not at import) so tests can flip it and so a
service restart is the only thing production needs after changing its env.
Nothing here is ever logged or echoed: DECKDOCTOR_API_TOKENS holds secrets.
"""

from __future__ import annotations

import os
from pathlib import Path

TOKENS_ENV = "DECKDOCTOR_API_TOKENS"            # comma-separated bearer tokens (secret)
SERVE_EDHREC_ENV = "DECKDOCTOR_SERVE_EDHREC"    # on (default) | off
RATE_ENV = "DECKDOCTOR_API_RATE_PER_MIN"        # requests per token per minute
MIN_DECKS_ENV = "DECKDOCTOR_SYNERGY_MIN_DECKS"  # corpus_synergy needs >= this many decks
STATEMENT_TIMEOUT_ENV = "DECKDOCTOR_API_STATEMENT_TIMEOUT_MS"
EXPORT_DIR_ENV = "DECKDOCTOR_EXPORT_DIR"
PRECONS_ENV = "DECKDOCTOR_PRECONS_PATH"
CARD_UPDATE_STATE_ENV = "CARD_UPDATE_STATE"

IP_RATE_ENV = "DECKDOCTOR_API_IP_RATE_PER_MIN"   # all requests per client IP per minute
AUTH_FAIL_ENV = "DECKDOCTOR_API_AUTH_FAIL_PER_MIN"  # failed auths per client IP per minute

DEFAULT_RATE_PER_MIN = 600
DEFAULT_IP_RATE_PER_MIN = 1200
DEFAULT_AUTH_FAIL_PER_MIN = 30
DEFAULT_MIN_DECKS = 10
DEFAULT_STATEMENT_TIMEOUT_MS = 15000
DEFAULT_EXPORT_DIR = "/var/lib/deck-doctor/exports/"

_REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_PRECONS_PATH = _REPO_ROOT / "data" / "precons" / "precons.json"

# Same vocabulary as the DECKDOCTOR_EDHREC_SIGNAL switch in app/store.py:
# only an explicit "off" value disables; a typo keeps the default.
_OFF_VALUES = {"off", "0", "false", "no", "disabled"}


def api_tokens() -> list[str]:
    raw = os.environ.get(TOKENS_ENV, "")
    return [t.strip() for t in raw.split(",") if t.strip()]


def serve_edhrec() -> bool:
    return os.environ.get(SERVE_EDHREC_ENV, "on").strip().lower() not in _OFF_VALUES


def _int_env(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.environ.get(name, "").strip()))
    except ValueError:
        return default


def rate_per_min() -> int:
    return _int_env(RATE_ENV, DEFAULT_RATE_PER_MIN, minimum=1)


def ip_rate_per_min() -> int:
    return _int_env(IP_RATE_ENV, DEFAULT_IP_RATE_PER_MIN, minimum=1)


def auth_fail_per_min() -> int:
    return _int_env(AUTH_FAIL_ENV, DEFAULT_AUTH_FAIL_PER_MIN, minimum=1)


def synergy_min_decks() -> int:
    return _int_env(MIN_DECKS_ENV, DEFAULT_MIN_DECKS, minimum=1)


def statement_timeout_ms() -> int:
    return _int_env(STATEMENT_TIMEOUT_ENV, DEFAULT_STATEMENT_TIMEOUT_MS, minimum=0)


def export_dir() -> Path:
    return Path(os.environ.get(EXPORT_DIR_ENV, "").strip() or DEFAULT_EXPORT_DIR)


def precons_path() -> Path:
    raw = os.environ.get(PRECONS_ENV, "").strip()
    return Path(raw) if raw else DEFAULT_PRECONS_PATH


def card_update_state_path() -> Path | None:
    raw = os.environ.get(CARD_UPDATE_STATE_ENV, "").strip()
    return Path(raw) if raw else None
