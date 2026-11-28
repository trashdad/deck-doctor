"""/v1/simmander against the real tables of the *_test database (public schema).

Read-only: exercises the production get_context (real Store + cards.json) so the
queries are checked against the actual corpus_* / edhrec_* / combos table shapes,
including tables the collector has not added yet (corpus_meta etc. -> nulls).
"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import store as store_module  # noqa: E402
from app.main import app  # noqa: E402
from app.v1_simmander import auth, router as _unused, settings  # noqa: E402,F401
from app.v1_simmander.router import get_context  # noqa: E402

H = {"Authorization": "Bearer real-data-token"}
P = "/v1/simmander"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv(settings.TOKENS_ENV, "real-data-token")
    monkeypatch.delenv(settings.SERVE_EDHREC_ENV, raising=False)
    monkeypatch.delenv(settings.MIN_DECKS_ENV, raising=False)
    auth.LIMITER.reset()
    return TestClient(app)


def _top_commander(client) -> dict:
    b = client.get(P + "/commanders", params={"limit": 5}, headers=H).json()
    if not b["commanders"] or b["commanders"][0]["deck_count"] == 0:
        pytest.skip("test DB has no corpus decks")
    return b["commanders"][0]


def test_real_commanders_and_cards(client):
    top = _top_commander(client)
    assert top["oracle_id"] and top["key"] == top["oracle_id"]
    client.get(P + f"/commanders/{top['key']}/cards", headers=H)     # warm the baseline
    t0 = time.perf_counter()
    r = client.get(P + f"/commanders/{top['key']}/cards", params={"include": "edhrec"},
                   headers=H)
    dt = time.perf_counter() - t0
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["deck_count"] == top["deck_count"] and b["cards"]
    assert b["cards"][0]["decks_with_card"] <= b["deck_count"]
    assert -1 <= (b["cards"][0]["corpus_synergy"] or 0) <= 1
    assert "data_as_of" in b and b["schema_version"] == 1
    assert dt < 2.0, f"per-commander request took {dt:.2f}s"


def test_real_decklists_popularity_combos(client):
    top = _top_commander(client)
    d = client.get(P + "/decklists", params={"commander": top["key"], "limit": 3},
                   headers=H).json()
    assert d["total"] == top["deck_count"] and len(d["decklists"]) == min(3, d["total"])
    one = client.get(P + f"/decklists/{d['decklists'][0]['id']}", headers=H)
    assert one.status_code == 200 and one.json()["cards"]
    pop = client.get(P + "/cards/popularity", params={"limit": 5}, headers=H).json()
    assert [c["rank"] for c in pop["cards"]] == [1, 2, 3, 4, 5]
    c = client.get(P + "/combos", params={"card": "Sol Ring", "limit": 3}, headers=H)
    assert c.status_code == 200
    assert client.get(P + "/freshness", headers=H).status_code == 200


def test_context_follows_store_reload():
    a = get_context()
    assert get_context() is a
    store_module.get_store.cache_clear()          # what POST /admin/reload does
    b = get_context()
    assert b is not a and get_context() is b
