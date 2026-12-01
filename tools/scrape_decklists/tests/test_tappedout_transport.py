"""TappedOut transport (2026-11-25): the nodriver browser transport and the
1-request-per-30-seconds courtesy cap. No network, no Chrome, here."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRAPER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRAPER))

import runner  # noqa: E402


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """Never start Chrome or touch the network in this file."""
    monkeypatch.setattr(runner, "_ensure_tappedout_browser", lambda: None)
    monkeypatch.setattr(runner, "_host_last", {"tappedout.net": 0.0})
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)


def test_tappedout_interval_is_at_least_30s():
    assert runner._HOST_INTERVAL["tappedout.net"] >= 30.0


def test_tappedout_grant_caps_interval_at_30s():
    g = runner._grant_for("tappedout.net")
    assert g is not None
    assert float(g["min_interval_s"]) >= 30.0


def test_tappedout_throttle_enforces_30s(monkeypatch):
    slept = []
    clock = {"t": 100.0}

    def _fake_sleep(s):
        slept.append(s)
        clock["t"] += s

    monkeypatch.setattr(runner.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(runner.time, "sleep", _fake_sleep)
    monkeypatch.setattr(runner, "_host_last", {"tappedout.net": 100.0})
    # a grant faster than the per-host 30 s default: the default still wins
    monkeypatch.setattr(runner, "_GRANTS", {"tappedout.net": {
        "host": "tappedout.net", "granted_by": "x", "date": "2026-11-25", "evidence": "x",
        "min_interval_s": 6}})
    monkeypatch.setattr(runner.ratelimit, "acquire", lambda *a, **k: 0.0)
    runner._throttle("tappedout.net", "/mtg-decks/search/")
    assert slept == [30.0]


def test_tappedout_get_uses_browser_transport(monkeypatch):
    fake_html = "<html><div class='board-container'></div></html>"
    monkeypatch.setattr(runner, "_to_failed", False)
    monkeypatch.setattr(runner, "_tappedout_browser_html",
                        lambda url, marker, timeout=60: fake_html)
    r = runner._tappedout_get("https://tappedout.net/mtg-decks/x/", "board-container")
    assert r.status_code == 200
    assert r.text == fake_html


def test_tappedout_get_falls_back_when_browser_unavailable(monkeypatch):
    monkeypatch.setattr(runner, "_to_failed", True)
    calls = []

    class _Resp:
        status_code = 200
        text = "<html>real page</html>"

    class _Sess:
        def get(self, url, timeout=30, **kw):
            calls.append(url)
            return _Resp()

    monkeypatch.setattr(runner, "_cloudscraper", lambda: _Sess())
    r = runner._tappedout_get("https://tappedout.net/mtg-decks/x/", "board-container")
    assert r.status_code == 200 and r.text == "<html>real page</html>"
    assert calls == ["https://tappedout.net/mtg-decks/x/"]


def test_fallback_applies_throttle_exactly_once(monkeypatch):
    """The fallback must not double-throttle (it bypasses _cs_get's own throttle)."""
    monkeypatch.setattr(runner, "_to_failed", True)
    throttled = []
    monkeypatch.setattr(runner, "_throttle", lambda host, path=None: throttled.append(host))

    class _Resp:
        status_code = 200
        text = "ok"

    class _Sess:
        def get(self, url, timeout=30, **kw):
            return _Resp()

    monkeypatch.setattr(runner, "_cloudscraper", lambda: _Sess())
    runner._tappedout_get("https://tappedout.net/mtg-decks/x/", "board-container")
    assert throttled == ["tappedout.net"]


def test_fallback_detects_cloudflare_challenge(capsys, monkeypatch):
    monkeypatch.setattr(runner, "_to_failed", True)

    class _Resp:
        status_code = 403
        text = "<html><title>Just a moment...</title></html>"

    class _Sess:
        def get(self, url, timeout=30, **kw):
            return _Resp()

    monkeypatch.setattr(runner, "_cloudscraper", lambda: _Sess())
    with pytest.raises(RuntimeError, match="Cloudflare challenge"):
        runner._tappedout_get("https://tappedout.net/mtg-decks/x/", "board-container")
    assert "Cloudflare" in capsys.readouterr().err


def test_browser_failure_propagates_when_transport_up(monkeypatch):
    monkeypatch.setattr(runner, "_to_failed", False)

    def _boom(url, marker, timeout=60):
        raise TimeoutError("challenge not cleared")

    monkeypatch.setattr(runner, "_tappedout_browser_html", _boom)
    with pytest.raises(TimeoutError):
        runner._tappedout_get("https://tappedout.net/mtg-decks/x/", "board-container")


def test_tappedout_fetchers_route_through_browser_transport(monkeypatch):
    captured = []

    def _fake_get(url, marker, timeout=60):
        captured.append((url, marker))
        return runner._TappedOutResponse("<html></html>")

    monkeypatch.setattr(runner, "_tappedout_get", _fake_get)
    runner._fetch_tappedout("some-slug")
    runner._tappedout_recent_page(1)
    assert ("https://tappedout.net/mtg-decks/some-slug/", "board-container") in captured
    assert ("https://tappedout.net/mtg-decks/search/?q=&format=edh&order=-date_updated&p=1",
            runner._TAPPEDOUT_LISTING_MARKER) in captured


# ── "Verify you are human" checkbox automation (datacenter IPs) ───────────────
import asyncio  # noqa: E402


class _FakeLabelEl:
    def __init__(self, center=(100.1, 32.5)):
        self.center = center
        self.clicked = False

    async def get_position(self):
        return type("_Pos", (), {"center": self.center})()

    async def mouse_click(self):
        self.clicked = True


class _FakeTab:
    """Scripted tab: pages = HTML returned by get_content() on each poll (the last
    page repeats forever so loops bounded by a real deadline can't exhaust it);
    rects = {selector: rect-dict|None} served by evaluate(); labels =
    {text: element|None} served by find(). Records trusted mouse events from
    mouse_move/mouse_click."""

    def __init__(self, pages, rects=None, labels=None):
        self._pages = iter(pages)
        self.rects = rects or {}
        self.labels = labels or {}
        self.sleeps = 0
        self.clicks = []
        self.moves = 0
        self.got = None

    async def get(self, url):
        self.got = url

    async def get_content(self):
        try:
            self._last = next(self._pages)
        except StopIteration:
            pass
        return self._last

    async def sleep(self, t):
        self.sleeps += 1

    async def find(self, text, best_match=True, return_enclosing_element=True, timeout=10):
        return self.labels.get(text)

    async def evaluate(self, script, await_promise=False, return_by_value=False):
        for selector in self.rects:
            if json.dumps(selector) in script:
                return self.rects[selector]  # plain value, like return_by_value=True
        return None

    async def send(self, cdp_obj):
        """Fake CDP send: pull the expression out of the runtime.evaluate generator
        (it yields {method, params:{expression,...}}) and answer it from
        self.rects, like a real round-trip."""
        expression = None
        try:
            while True:
                d = next(cdp_obj)
                if isinstance(d, dict):
                    if "expression" in d:
                        expression = d["expression"]
                    elif isinstance(d.get("params"), dict) and "expression" in d["params"]:
                        expression = d["params"]["expression"]
        except Exception:  # noqa: BLE001 — the generator raises once the result isn't sent back
            pass
        for selector in self.rects:
            if expression and json.dumps(selector) in expression:
                return type("_RO", (), {"value": self.rects[selector]})(), None
        return type("_RO", (), {"value": None})(), None

    async def mouse_move(self, x, y, steps=10):
        self.moves += 1

    async def mouse_click(self, x, y, button="left", buttons=1, modifiers=0):
        self.clicks.append((x, y))


import json  # noqa: E402


CHALLENGE_HTML = ("<html><title>Just a moment...</title>"
                  "<iframe src='https://challenges.cloudflare.com/cdn-cgi/challenge-platform/x'></iframe></html>")
REAL_HTML = "<html><div class='board-container'></div></html>"
IFRAME_SEL = 'iframe[src*="challenges.cloudflare.com"]'


def test_click_checkbox_uses_first_matching_selector():
    tab = _FakeTab([], {IFRAME_SEL: {"x": 100, "y": 200, "w": 300, "h": 65}})
    assert asyncio.run(runner._click_cloudflare_checkbox(tab)) is True
    assert tab.clicks == [(250.0, 232.5)], "click at the iframe centre"
    assert tab.moves == 1


def test_click_checkbox_clicks_label_inside_frame():
    """The verified simtrack path: the 'Verify you are human' label inside the
    Turnstile iframe is found via frame traversal and clicked directly."""
    label = _FakeLabelEl()
    tab = _FakeTab([], {}, {"Verify you are human": label})
    assert asyncio.run(runner._click_cloudflare_checkbox(tab)) is True
    assert label.clicked
    assert tab.clicks == [], "no fallback container click needed"


def test_click_checkbox_tries_older_label_text():
    label = _FakeLabelEl()
    tab = _FakeTab([], {}, {"I am human": label})
    assert asyncio.run(runner._click_cloudflare_checkbox(tab)) is True
    assert label.clicked


def test_click_checkbox_falls_through_selectors():
    tab = _FakeTab([], {"#challenge-stage": {"x": 10, "y": 10, "w": 400, "h": 80}})
    assert asyncio.run(runner._click_cloudflare_checkbox(tab)) is True
    assert tab.clicks == [(210.0, 50.0)]


def test_click_checkbox_uses_turnstile_container():
    tab = _FakeTab([], {'div:has(input[name="cf-turnstile-response"])':
                        {"x": 60, "y": 40, "w": 300, "h": 65}})
    assert asyncio.run(runner._click_cloudflare_checkbox(tab)) is True
    assert tab.clicks == [(210.0, 72.5)]


def test_click_checkbox_returns_false_when_nothing_matches():
    tab = _FakeTab([], {})

    async def _broken_send(cdp_obj):
        raise RuntimeError("send failed")

    tab.send = _broken_send
    assert asyncio.run(runner._click_cloudflare_checkbox(tab)) is False


def test_click_checkbox_skips_zero_size_rects():
    tab = _FakeTab([], {IFRAME_SEL: {"x": 0, "y": 0, "w": 0, "h": 0}})
    assert asyncio.run(runner._click_cloudflare_checkbox(tab)) is False
    assert tab.clicks == []


def test_navigate_clicks_when_challenged(monkeypatch):
    monkeypatch.setattr(runner, "_TAPPEDOUT_FIRST_CLICK_DELAY", (0.0, 0.0))
    monkeypatch.setattr(runner, "_TAPPEDOUT_RETRY_CLICK_DELAY", (0.0, 0.0))
    tab = _FakeTab([CHALLENGE_HTML, CHALLENGE_HTML, REAL_HTML],
                   {IFRAME_SEL: {"x": 100, "y": 200, "w": 300, "h": 65}})
    html = asyncio.run(runner._navigate_tappedout(tab, "https://tappedout.net/x/",
                                                  "board-container", 60))
    assert html == REAL_HTML
    assert tab.clicks, "the challenge page should trigger the checkbox click"


def test_navigate_holds_off_before_first_click():
    """Human pacing: the first click may not happen for 6-10 s after navigation —
    a fast poll loop must NOT click immediately."""
    tab = _FakeTab([CHALLENGE_HTML, CHALLENGE_HTML, CHALLENGE_HTML],
                   {IFRAME_SEL: {"x": 100, "y": 200, "w": 300, "h": 65}})
    with pytest.raises(TimeoutError):
        asyncio.run(runner._navigate_tappedout(tab, "https://tappedout.net/x/",
                                               "board-container", 0.2))
    assert tab.clicks == [], "no click until the first-click delay has elapsed"


def test_navigate_does_not_click_when_clear():
    tab = _FakeTab([REAL_HTML], {})
    html = asyncio.run(runner._navigate_tappedout(tab, "https://tappedout.net/x/",
                                                  "board-container", 60))
    assert html == REAL_HTML
    assert tab.clicks == []
    assert tab.sleeps == 0


def test_navigate_times_out_after_challenge_with_hint():
    tab = _FakeTab([CHALLENGE_HTML] * 5, {})
    with pytest.raises(TimeoutError, match="image puzzle"):
        asyncio.run(runner._navigate_tappedout(tab, "https://tappedout.net/x/",
                                               "board-container", 0.1))


# ── cross-process courtesy slot: ONE always-on limiter (ratelimit.py) ──────────

def test_legacy_env_switched_throttle_is_gone():
    """The env-flag mtime lock (data/decklists/.throttle_*) was folded into ratelimit.py
    (review M10): there is one cross-process limiter and no switch to turn it off."""
    assert not hasattr(runner, "_cross_process_wait")
    assert not hasattr(runner, "_CROSS_PROCESS_THROTTLE")
    src = Path(runner.__file__).read_text(encoding="utf-8")
    assert "DECKDOCTOR_SCRAPE_CROSS_PROCESS_THROTTLE" not in src


def test_tappedout_page_claims_the_shared_limiter(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(runner.ratelimit, "acquire",
                        lambda key, interval, d, **kw: calls.append((key, interval)) or 0.0)
    monkeypatch.setattr(runner, "_to_failed", False)
    monkeypatch.setattr(runner, "_tappedout_browser_html", lambda url, marker, timeout=60: "x")
    runner._tappedout_get("https://tappedout.net/mtg-decks/x/", "board-container")
    assert calls == [("tappedout.net", 30.0)]


def test_tappedout_non_https_refused(monkeypatch):
    with pytest.raises(runner.SourceDisabled):
        runner._tappedout_get("http://tappedout.net/mtg-decks/x/", "board-container")


# ── proxy egress through Chrome (2026-12-01 regression) ─────────────────────────
# The egress roster gives socks5h:// URLs (remote DNS, what PySocks/requests need).
# Chrome's --proxy-server does not know that scheme: every navigation became the
# ERR_NO_SUPPORTED_PROXIES error page, which contains the requested URL (so the
# "/mtg-decks/" marker matched), parsed as zero decks, and the nightly walk logged
# "page 1 empty — exhausted" + OK for two nights.

FIXTURES = Path(__file__).resolve().parent / "fixtures"
# Real page captured on simtrack 2026-12-01 (nodriver + Chrome, --proxy-server=socks5h://...);
# only the inline CSS and the big inline scripts were stripped.
NETERROR_HTML = (FIXTURES / "chrome_neterror_no_supported_proxies.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("url, expected", [
    ("socks5h://127.0.0.1:1056", "socks5://127.0.0.1:1056"),
    ("SOCKS5H://127.0.0.1:1057", "socks5://127.0.0.1:1057"),
    ("socks5://127.0.0.1:1056", "socks5://127.0.0.1:1056"),
    ("http://10.0.0.1:3128", "http://10.0.0.1:3128"),
])
def test_chrome_proxy_server_uses_schemes_chrome_supports(url, expected):
    """Chrome's socks5 already resolves DNS on the proxy, so socks5h -> socks5 loses nothing."""
    assert runner._chrome_proxy_server(url) == expected


def test_browser_worker_passes_chrome_compatible_proxy(monkeypatch):
    import types
    import egress

    started = {}

    async def _fake_start(**kwargs):
        started.update(kwargs)
        raise RuntimeError("stop here")  # take the worker's could-not-start exit

    fake_nd = types.ModuleType("nodriver")
    fake_nd.start = _fake_start
    monkeypatch.setitem(sys.modules, "nodriver", fake_nd)
    monkeypatch.setattr(runner, "_patch_nodriver", lambda: None)
    eg = egress.Egress("internal-callisto", "socks5h://127.0.0.1:1056", kind="socks5", priority=2)
    monkeypatch.setattr(runner.egress, "pick", lambda *a, **k: eg)
    failures = []
    monkeypatch.setattr(runner.egress, "report_failure", lambda e, host=None: failures.append(e.name))

    runner._browser_worker()

    assert started["browser_args"] == ["--proxy-server=socks5://127.0.0.1:1056"]
    assert failures == ["internal-callisto"]
    assert runner._to_failed is True
    runner._restart_tappedout_browser()  # reset module state for later tests


def test_navigate_raises_on_chrome_error_page_immediately():
    """A Chrome network-error page must fail the fetch at once (naming the error),
    not be returned as page HTML and not be polled until the 60 s deadline."""
    tab = _FakeTab([NETERROR_HTML])
    with pytest.raises(runner.TappedOutNetError, match="ERR_NO_SUPPORTED_PROXIES"):
        asyncio.run(runner._navigate_tappedout(
            tab, "https://tappedout.net/mtg-decks/search/?q=&format=edh&p=1", "/mtg-decks/", 60))
    assert tab.sleeps == 0


def test_navigate_still_returns_a_real_page_mentioning_errors():
    """Only Chrome's own error document counts — a deck page that happens to contain
    an ERR_ string or the word neterror is a normal page."""
    html = "<html><a href='/mtg-decks/foo/'>ERR_NO_SUPPORTED_PROXIES neterror</a></html>"
    tab = _FakeTab([html])
    assert asyncio.run(runner._navigate_tappedout(
        tab, "https://tappedout.net/mtg-decks/search/", "/mtg-decks/", 60)) == html


def test_recent_listing_propagates_transport_errors(monkeypatch):
    """The listing pager must not turn a failed fetch into 'no decks' — that is what
    made the broken proxy look like an exhausted source."""
    def _boom(url, marker, timeout=60):
        raise runner.TappedOutNetError("ERR_NO_SUPPORTED_PROXIES")
    monkeypatch.setattr(runner, "_tappedout_get", _boom)
    with pytest.raises(runner.TappedOutNetError):
        runner._tappedout_recent_page(1)


class _FakeCorpus:
    def __init__(self):
        self._seen = set()
        self.added = []

    def add_deck(self, deck_id, source, cmdr, names, meta=None):
        self.added.append(deck_id)
        self._seen.add(deck_id)
        return True


def _fake_source(monkeypatch, tmp_path, pages):
    """pages: list of (ids, has_next) or an Exception to raise for that page."""
    calls = iter(pages)

    def pager(page, pagesize):
        item = next(calls)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path)
    monkeypatch.setitem(runner._RECENT_SOURCES, "fake",
                        (pager, lambda nid: ("Cmdr", ["Sol Ring"])))


def test_recent_walk_fails_loudly_when_no_listing_page_loads(monkeypatch, tmp_path):
    _fake_source(monkeypatch, tmp_path, [RuntimeError("ERR_NO_SUPPORTED_PROXIES")])
    with pytest.raises(runner.RecentWalkError, match="ERR_NO_SUPPORTED_PROXIES"):
        runner._run_recent(_FakeCorpus(), "fake", max_decks=10, resume=False, saturate_pages=5)


def test_recent_walk_keeps_what_it_got_when_a_later_page_fails(monkeypatch, tmp_path):
    _fake_source(monkeypatch, tmp_path, [(["a", "b"], True), RuntimeError("blip")])
    corpus = _FakeCorpus()
    runner._run_recent(corpus, "fake", max_decks=10, resume=False, saturate_pages=5)
    assert corpus.added == ["fake:a", "fake:b"]


def test_recent_command_exits_nonzero_when_walk_fails(monkeypatch, tmp_path):
    """refresh_corpus.sh logs 'scrape recent: <src> FAILED' only on a non-zero exit."""
    def _fail(*a, **k):
        raise runner.RecentWalkError("tappedout: could not read listing page 1")
    monkeypatch.setattr(runner, "_run_recent", _fail)
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path)
    monkeypatch.setattr(runner, "_source_disabled", lambda s: False)
    monkeypatch.setattr(runner, "Corpus", lambda batch=None: type("_C", (), {"report": lambda self: ""})())
    assert runner.main(["recent", "--recent-source", "tappedout", "--max", "5"]) == 1


def test_recent_listing_raises_on_http_error(monkeypatch):
    """The cloudscraper fallback gets HTTP 403 from the Cloudflare challenge: that is a
    failed fetch, not an empty listing (it must not end the walk as 'exhausted' + OK)."""
    class _R:
        status_code = 403
        text = "<html><title>Just a moment...</title></html>"
    monkeypatch.setattr(runner, "_tappedout_get", lambda url, marker, timeout=60: _R())
    with pytest.raises(RuntimeError, match="HTTP 403"):
        runner._tappedout_recent_page(1)


# ── listing readiness (2026-12-01, seen live through a Mullvad lane) ─────────────
# Right after the Cloudflare click the tab briefly holds a page with no challenge
# markers that already contains "/mtg-decks/" (the site menu's Deck search link /
# the requested URL) but no deck links yet. The old bare "/mtg-decks/" marker
# accepted it: 0 decks, walk "exhausted", OK.

NAV_ONLY_HTML = ("<html><title>MTG Deck Builder</title>"
                 "<a href=\"/mtg-decks/search/\">Deck search</a></html>")
LISTING_HTML = (NAV_ONLY_HTML[:-7] +
                "<a href=\"/mtg-decks/esix-repicate/\">x</a>"
                "<a href=\"/mtg-decks/divine-life-1/\">y</a></html>")


def test_listing_marker_requires_a_deck_link():
    m = runner._TAPPEDOUT_LISTING_MARKER
    assert not runner._marker_found(m, NAV_ONLY_HTML)
    assert not runner._marker_found(m, NETERROR_HTML)
    assert runner._marker_found(m, LISTING_HTML)
    assert runner._marker_found("board-container", "<div class='board-container'>")


def test_navigate_waits_past_a_page_without_deck_links():
    tab = _FakeTab([NAV_ONLY_HTML, NAV_ONLY_HTML, LISTING_HTML])
    html = asyncio.run(runner._navigate_tappedout(
        tab, "https://tappedout.net/mtg-decks/search/?p=1", runner._TAPPEDOUT_LISTING_MARKER, 60))
    assert html == LISTING_HTML


def test_recent_listing_uses_the_deck_link_marker(monkeypatch):
    seen = {}

    def _get(url, marker, timeout=60):
        seen["marker"] = marker
        return runner._TappedOutResponse(LISTING_HTML)
    monkeypatch.setattr(runner, "_tappedout_get", _get)
    slugs, _ = runner._tappedout_recent_page(1)
    assert seen["marker"] is runner._TAPPEDOUT_LISTING_MARKER
    assert slugs == ["esix-repicate", "divine-life-1"]
