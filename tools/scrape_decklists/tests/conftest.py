"""Shared test isolation for the scraper tests."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRAPER = Path(__file__).resolve().parents[1]
if str(SCRAPER) not in sys.path:
    sys.path.insert(0, str(SCRAPER))

import runner  # noqa: E402


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """runner._http_open / _http_open_proxied are the only exits for urllib requests:
    a test that reaches either without replacing it fails instead of touching a real site."""
    def _boom(*_a, **_k):
        raise AssertionError("network request attempted (runner._http_open)")
    monkeypatch.setattr(runner, "_http_open", _boom)
    monkeypatch.setattr(runner, "_http_open_proxied", _boom)


@pytest.fixture(autouse=True)
def _isolated_ratelimit_dir(tmp_path, monkeypatch):
    """Never let a test write reservations into the real data/.ratelimit/ — a stubbed
    time.sleep would otherwise leave future slots there that a real run must wait out."""
    d = tmp_path / ".ratelimit"
    monkeypatch.setattr(runner, "_RATELIMIT_DIR", d)
    monkeypatch.setenv("DECKDOCTOR_RATELIMIT_DIR", str(d))
    return d
