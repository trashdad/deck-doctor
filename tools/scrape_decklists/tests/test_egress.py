"""egress.py — outbound-IP rotation roster, health policy and runner wiring.
No network: every transport is faked."""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

SCRAPER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRAPER))

import egress  # noqa: E402
import runner  # noqa: E402

# captured at import, before the autouse no-network fixture swaps the attribute
_REAL_HTTP_OPEN_PROXIED = runner._http_open_proxied


@pytest.fixture(autouse=True)
def fresh_roster(monkeypatch):
    egress.reset_for_tests()
    monkeypatch.setattr(egress, "_roster", None)
    yield
    egress.reset_for_tests()


def _roster(*entries):
    return egress.Roster(list(entries))


# ── IPRoyal URL format (mirrors simmander-tracker) ───────────────────────────

def test_iproyal_url_rotating():
    url = egress.iproyal_url("user", "pass", country="us")
    assert url == "http://user:pass_country-us@geo.iproyal.com:12321"


def test_iproyal_url_sticky_appends_session_and_lifetime():
    url = egress.iproyal_url("user", "pass", session="abc123", lifetime_min=60)
    assert "pass_country-us_session-abc123_lifetime-60m@" in url


def test_iproyal_url_missing_creds_is_none():
    assert egress.iproyal_url("", "pass") is None
    assert egress.iproyal_url("user", "") is None


def test_iproyal_entry_accepts_host_equals_server_form(monkeypatch):
    monkeypatch.setenv("IPROYAL_EGRESS_USERNAME", "u")
    monkeypatch.setenv("IPROYAL_EGRESS_PASSWORD", "p")
    monkeypatch.setenv("IPROYAL_EGRESS_SERVER", "host=geo.iproyal.com:12321")
    e = egress._iproyal_entry("res", {}, "IPROYAL_EGRESS")
    assert e is not None and "@geo.iproyal.com:12321" in e.url
    assert e.creds == ("u", "p")


# ── roster build (env creds → config JSON → direct) ───────────────────────────

def test_roster_from_env_is_mobile_then_residential_ladder(monkeypatch):
    monkeypatch.setenv("IPROYAL_EGRESS_USERNAME", "u1")
    monkeypatch.setenv("IPROYAL_EGRESS_PASSWORD", "p1")
    monkeypatch.setenv("IPROYAL_MOBILE_USERNAME", "u2")
    monkeypatch.setenv("IPROYAL_MOBILE_PASSWORD", "p2")
    entries = egress._roster_from_env()
    assert [e.name for e in entries] == ["iproyal-mobile", "iproyal-residential"]
    assert entries[0].priority < entries[1].priority


def test_ladder_serves_only_the_best_healthy_tier(monkeypatch):
    r = _roster(egress.Egress("primary", "http://a:1@x", "http", priority=1),
                egress.Egress("secondary", "http://b:2@y", "http", priority=2))
    assert {r.pick().name for _ in range(30)} == {"primary"}


def test_ladder_falls_to_next_tier_when_primary_down(monkeypatch):
    r = _roster(egress.Egress("primary", "http://a:1@x", "http", priority=1),
                egress.Egress("secondary", "http://b:2@y", "http", priority=2),
                egress.Egress("tertiary", "http://c:3@z", "http", priority=3))
    for _ in range(3):
        r.report_failure(egress.Egress("primary", "http://a:1@x", "http", priority=1))
    assert {r.pick().name for _ in range(30)} == {"secondary"}


def test_equal_priority_entries_share_a_tier():
    r = _roster(egress.Egress("a", "http://a:1@x", "http", priority=2),
                egress.Egress("b", "http://b:2@y", "http", priority=2))
    assert {r.pick().name for _ in range(30)} == {"a", "b"}


def test_roster_from_config(tmp_path, monkeypatch):
    monkeypatch.setenv("IPROYAL_EGRESS_USERNAME", "u1")
    monkeypatch.setenv("IPROYAL_EGRESS_PASSWORD", "p1")
    cfg = tmp_path / "egress.json"
    cfg.write_text(json.dumps({"egresses": [
        {"name": "res", "type": "iproyal", "kind": "residential"},
        {"name": "legion", "type": "socks5", "url": "socks5h://100.64.0.1:1055"},
        {"name": "direct", "type": "direct"},
    ]}), encoding="utf-8")
    entries = egress._roster_from_config(cfg)
    assert [e.name for e in entries] == ["res", "legion", "direct"]
    assert entries[0].kind == "iproyal" and entries[0].url
    assert entries[1].kind == "socks5"


# ── pick / health / cooling ───────────────────────────────────────────────────

def test_pick_rotates_among_healthy_entries():
    r = _roster(egress.Egress("a", "http://a:1@x", "http"),
                egress.Egress("b", "http://b:2@y", "http"),
                egress.Egress("direct"))
    seen = {r.pick().name for _ in range(40)}
    assert seen == {"a", "b", "direct"}


def test_consecutive_failures_bench_an_entry(monkeypatch):
    r = _roster(egress.Egress("a", "http://a:1@x", "http"),
                egress.Egress("b", "http://b:2@y", "http"),
                egress.Egress("direct"))
    for _ in range(3):
        r.report_failure(egress.Egress("a", "http://a:1@x", "http"))
    picks = {r.pick().name for _ in range(40)}
    assert "a" not in picks, "a is unhealthy after 3 consecutive failures"


def test_unhealthy_rechecks_after_window(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(egress.time, "time", lambda: clock["t"])
    r = _roster(egress.Egress("a", "http://a:1@x", "http"),
                egress.Egress("b", "http://b:2@y", "http"),
                egress.Egress("direct"))
    for _ in range(3):
        r.report_failure(egress.Egress("a", "http://a:1@x", "http"))
    assert "a" not in {r.pick().name for _ in range(10)}
    clock["t"] += egress.UNHEALTHY_FOR_SECS + 1
    assert "a" in {r.pick().name for _ in range(40)}


def test_cooling_skips_entry_for_host_only(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(egress.time, "time", lambda: clock["t"])
    r = _roster(egress.Egress("a", "http://a:1@x", "http"),
                egress.Egress("b", "http://b:2@y", "http"))
    r.cool(egress.Egress("a", "http://a:1@x", "http"), "edhrec.com", 600, "HTTP 403")
    assert {r.pick("edhrec.com").name for _ in range(30)} == {"b"}
    assert "a" in {r.pick("other.net").name for _ in range(30)}


def test_pick_falls_back_to_direct_when_all_down(monkeypatch):
    r = _roster(egress.Egress("a", "http://a:1@x", "http"),
                egress.Egress("b", "http://b:2@y", "http"),
                egress.Egress("direct"))
    for _ in range(3):
        r.report_failure(egress.Egress("a", "http://a:1@x", "http"))
        r.report_failure(egress.Egress("b", "http://b:2@y", "http"))
    assert r.pick().direct


def test_sticky_pick_appends_session_suffix():
    e = egress.Egress("res", egress.iproyal_url("u", "p"), "iproyal",
                      creds=("u", "p"), country="us")
    r = _roster(e)  # single entry: always picked
    picked = r.pick("tappedout.net", sticky=True, session="tok123")
    assert "_session-tok123_lifetime-60m" in picked.url


def test_summary_reports_tally(capsys):
    r = _roster(egress.Egress("a", "http://a:1@x", "http"))
    r.pick("edhrec.com")  # single entry → "a" is picked
    r.report_success(egress.Egress("a", "http://a:1@x", "http"), "edhrec.com")
    s = r.summary()
    assert "a" in s and f"used={1:5d}" in s


# ── runner wiring ─────────────────────────────────────────────────────────────

class _FakeResp:
    def __init__(self, body: bytes):
        self._body = body
        self.headers = {"Content-Length": str(len(body))}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def read(self, n=-1):
        if n == -1 or n >= len(self._body):
            out, self._body = self._body, b""
            return out
        out, self._body = self._body[:n], self._body[n:]
        return out


@pytest.fixture(autouse=True)
def direct_by_default(monkeypatch):
    monkeypatch.setattr(egress, "pick",
                        lambda host=None, **kw: egress.Egress("direct"))


def test_get_json_uses_proxied_open_for_proxied_egress(monkeypatch):
    seen = {}
    monkeypatch.setattr(egress, "pick",
                        lambda host=None, **kw: egress.Egress("px", "http://u:p@h:1", "http"))
    monkeypatch.setattr(runner, "_http_open_proxied",
                        lambda req, timeout, eg: seen.update(req=req, eg=eg) or _FakeResp(b'{"ok": 1}'))
    data = runner._get_json("https://json.edhrec.com/pages/commanders/year.json")
    assert data == {"ok": 1}
    assert seen["eg"].name == "px"


def test_get_json_uses_plain_open_for_direct_egress(monkeypatch):
    seen = {}
    monkeypatch.setattr(runner, "_http_open",
                        lambda req, timeout: seen.update(req=req) or _FakeResp(b'{"ok": 2}'))
    data = runner._get_json("https://json.edhrec.com/pages/commanders/year.json")
    assert data == {"ok": 2}


def test_get_json_cools_egress_on_403(monkeypatch):
    cooled = []
    monkeypatch.setattr(egress, "pick",
                        lambda host=None, **kw: egress.Egress("px", "http://u:p@h:1", "http"))
    monkeypatch.setattr(egress, "cool",
                        lambda eg, host, secs, reason: cooled.append((eg.name, host, reason)))

    def _raise(req, timeout, eg):
        raise urllib.error.HTTPError("https://x/", 403, "Forbidden", {}, None)

    monkeypatch.setattr(runner, "_http_open_proxied", _raise)
    with pytest.raises(urllib.error.HTTPError):
        runner._get_json("https://json.edhrec.com/pages/commanders/year.json")
    assert cooled and cooled[0][0] == "px" and "403" in cooled[0][2]


def test_cs_request_passes_proxies_for_proxied_egress(monkeypatch):
    seen = {}

    class _Sess:
        def get(self, url, timeout=30, **kw):
            seen.update(kw)
            return type("R", (), {"status_code": 200, "headers": {"x": "y"}})()

    monkeypatch.setattr(runner, "_cloudscraper", lambda: _Sess())
    monkeypatch.setattr(egress, "pick",
                        lambda host=None, **kw: egress.Egress("px", "http://u:p@h:1", "http"))
    r = runner._cs_get("https://tappedout.net/mtg-decks/x/")
    assert seen["proxies"] == {"http": "http://u:p@h:1", "https": "http://u:p@h:1"}
    assert r.status_code == 200


def test_cs_request_direct_passes_no_proxies(monkeypatch):
    seen = {}

    class _Sess:
        def get(self, url, timeout=30, **kw):
            seen.update(kw)
            return type("R", (), {"status_code": 200, "headers": {}})()

    monkeypatch.setattr(runner, "_cloudscraper", lambda: _Sess())
    r = runner._cs_get("https://tappedout.net/mtg-decks/x/")
    assert seen["proxies"] is None


def test_http_open_proxied_socks5_parses_host_port(monkeypatch):
    """The socks5 branch must split host/port from req.host (Request has no .port)."""
    import http.client as _hc
    import types as _types

    captured = {}

    class _FakeSock:
        pass

    fake_socks = _types.ModuleType("socks")
    fake_socks.SOCKS5 = 2

    def _create_connection(addr, timeout=None, **kw):
        captured.update(addr=addr, timeout=timeout, kw=kw)
        return _FakeSock()

    fake_socks.create_connection = _create_connection
    monkeypatch.setitem(sys.modules, "socks", fake_socks)

    class _FakeResp:
        status = 200
        reason = "OK"

        def getheaders(self):
            return [("Content-Length", "2")]

        def read(self, n=-1):
            return b"{}"

    class _FakeConn:
        def __init__(self, host, port, timeout=None):
            captured.update(conn_host=host, conn_port=port)
            self.sock = None

        def request(self, method, selector, body=None, headers=None):
            captured.update(method=method, selector=selector)

        def getresponse(self):
            return _FakeResp()

    monkeypatch.setattr(_hc, "HTTPSConnection", _FakeConn)
    monkeypatch.setattr(runner._SSL_CTX, "wrap_socket",
                        lambda sock, server_hostname: sock)
    monkeypatch.setattr(runner, "_http_open_proxied", _REAL_HTTP_OPEN_PROXIED)

    eg = egress.Egress("legion", "socks5h://100.64.0.1:1055", "socks5")
    req = urllib.request.Request("https://api.ipify.org/?format=json")
    resp = runner._http_open_proxied(req, 30, eg)
    assert captured["conn_host"] == "api.ipify.org"
    assert captured["conn_port"] == 443
    assert captured["addr"] == ("api.ipify.org", 443)
    assert captured["kw"]["proxy_addr"] == "100.64.0.1"
    assert captured["kw"]["proxy_port"] == 1055
    assert captured["kw"]["proxy_rdns"] is True
    assert resp.read() == b"{}"


# ── browser-safe picks (2026-12-01) ──────────────────────────────────────────────
# Chrome's --proxy-server cannot carry a username/password (it drops them, so the
# proxy refuses), and anything on Chrome's command line is visible in `ps` to every
# user on the box. The browser therefore only ever gets credential-free lanes.

def test_pick_no_auth_skips_credentialed_entries():
    r = egress.Roster([
        egress.Egress("iproyal-mobile", "http://u:p_country-us@geo.iproyal.com:12321",
                      kind="iproyal", priority=1, creds=("u", "p")),
        egress.Egress("http-with-auth", "http://user:secret@10.0.0.1:3128", kind="http", priority=1),
        egress.Egress("mullvad-chi", "socks5h://127.0.0.1:1058", kind="socks5", priority=2),
    ])
    for _ in range(20):
        assert r.pick("tappedout.net", no_auth=True).name == "mullvad-chi"
    # requests-based callers still get the best tier, credentials and all
    assert r.pick("archidekt.com").name in ("iproyal-mobile", "http-with-auth")


def test_pick_no_auth_falls_back_to_direct_when_only_credentialed_entries():
    r = egress.Roster([egress.Egress("iproyal-mobile", "http://u:p@gw:1", kind="iproyal",
                                     priority=1, creds=("u", "p"))])
    assert r.pick("tappedout.net", no_auth=True).direct


def test_browser_worker_asks_for_a_no_auth_egress(monkeypatch):
    import types
    seen = {}

    def _pick(host=None, **kw):
        seen.update(kw)
        return egress.Egress("mullvad-chi", "socks5h://127.0.0.1:1058", kind="socks5")

    async def _fake_start(**kwargs):
        raise RuntimeError("stop here")

    fake_nd = types.ModuleType("nodriver")
    fake_nd.start = _fake_start
    monkeypatch.setitem(sys.modules, "nodriver", fake_nd)
    monkeypatch.setattr(runner, "_patch_nodriver", lambda: None)
    monkeypatch.setattr(runner.egress, "pick", _pick)
    monkeypatch.setattr(runner.egress, "report_failure", lambda e, host=None: None)
    runner._browser_worker()
    runner._restart_tappedout_browser()
    assert seen.get("no_auth") is True
