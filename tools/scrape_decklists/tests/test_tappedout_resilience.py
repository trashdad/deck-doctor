"""TappedOut resilience (2026-12-01): retry a failed page on a different egress, tell
transport failures apart from "the page loaded but is not what we asked for", report
the egress that actually failed, and make whole-walk failures loud. Plus the nightly
refresh's per-source failure streak that turns a repeatedly failing source into an
alert. No network, no Chrome."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRAPER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRAPER))

import egress  # noqa: E402
import runner  # noqa: E402

LANE_A = egress.Egress("mullvad-chi", "socks5h://127.0.0.1:1058", kind="socks5", priority=1)
LANE_B = egress.Egress("mullvad-dal", "socks5h://127.0.0.1:1061", kind="socks5", priority=1)
LISTING_HTML = ("<html><title>MTG Deck Builder</title>TappedOut.net"
                "<a href=\"/mtg-decks/esix-repicate/\">x</a></html>")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(runner, "_ensure_tappedout_browser", lambda: None)
    monkeypatch.setattr(runner, "_gate_url", lambda url, *a, **k: None)
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    monkeypatch.setattr(runner, "_to_failed", False)
    monkeypatch.setattr(runner, "_to_avoid", set())
    yield


class _Lanes:
    """Fake browser sessions: each restart moves to the next lane (as a real restart
    re-picks an egress); records what the transport reported."""

    def __init__(self, monkeypatch, lanes, outcomes):
        self.lanes = list(lanes)
        self.outcomes = list(outcomes)   # per attempt: html str or Exception
        self.restarts = []
        self.failures = []
        self.successes = []
        monkeypatch.setattr(runner, "_to_egress", self.lanes[0])
        monkeypatch.setattr(runner, "_to_generation", 1)
        monkeypatch.setattr(runner, "_restart_tappedout_browser", self._restart)
        monkeypatch.setattr(runner, "_tappedout_browser_html", self._html)
        monkeypatch.setattr(runner.egress, "report_failure",
                            lambda e, host=None: self.failures.append(e.name))
        monkeypatch.setattr(runner.egress, "report_success",
                            lambda e, host=None: self.successes.append(e.name))

    def _restart(self, expected_generation=None, avoid=None):
        self.restarts.append(expected_generation)
        runner._to_avoid = set(avoid or ())
        i = self.lanes.index(runner._to_egress)
        runner._to_egress = self.lanes[min(i + 1, len(self.lanes) - 1)]
        runner._to_generation += 1

    def _html(self, url, marker, timeout=60):
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


# ── retry on another egress ──────────────────────────────────────────────────────

def test_transport_failure_retries_on_a_different_egress(monkeypatch):
    lanes = _Lanes(monkeypatch, [LANE_A, LANE_B],
                   [runner.TappedOutNetError("ERR_PROXY_CONNECTION_FAILED"), LISTING_HTML])
    r = runner._tappedout_get("https://tappedout.net/mtg-decks/search/?p=1",
                              runner._TAPPEDOUT_LISTING_MARKER)
    assert r.text == LISTING_HTML
    assert lanes.failures == ["mullvad-chi"]          # the lane that failed is blamed
    assert lanes.successes == ["mullvad-dal"]
    assert lanes.restarts == [1]                      # restarted the session it used
    assert "mullvad-chi" in runner._to_avoid          # next session avoids it


def test_each_attempt_takes_its_own_rate_slot(monkeypatch):
    gated = []
    monkeypatch.setattr(runner, "_gate_url", lambda url, *a, **k: gated.append(url))
    _Lanes(monkeypatch, [LANE_A, LANE_B],
           [runner.TappedOutChallengeTimeout("challenge"), LISTING_HTML])
    runner._tappedout_get("https://tappedout.net/mtg-decks/search/?p=1",
                          runner._TAPPEDOUT_LISTING_MARKER)
    assert len(gated) == 2


def test_gives_up_after_max_attempts_with_the_last_error(monkeypatch):
    monkeypatch.setattr(runner, "_TAPPEDOUT_ATTEMPTS", 3)
    lanes = _Lanes(monkeypatch, [LANE_A, LANE_B],
                   [TimeoutError("worker"), TimeoutError("worker"), TimeoutError("last one")])
    with pytest.raises(TimeoutError, match="last one"):
        runner._tappedout_get("https://tappedout.net/mtg-decks/x/", "board-container")
    assert len(lanes.failures) == 3


def test_page_level_timeout_is_not_retried_and_blames_no_egress(monkeypatch):
    """The site answered (a TappedOut page without the marker — e.g. a deleted deck):
    another IP would get the same page, and the egress did nothing wrong."""
    lanes = _Lanes(monkeypatch, [LANE_A, LANE_B],
                   [runner.TappedOutPageTimeout("no board-container"), LISTING_HTML])
    with pytest.raises(runner.TappedOutPageTimeout):
        runner._tappedout_get("https://tappedout.net/mtg-decks/gone/", "board-container")
    assert lanes.failures == [] and lanes.restarts == []


def test_restart_for_a_stale_session_is_a_noop(monkeypatch):
    """Six fetch threads share one browser: when two of them fail on the same session,
    only the first restarts it — the second must not tear down the fresh session."""
    stopped = []
    monkeypatch.setattr(runner, "_to_generation", 5)
    monkeypatch.setattr(runner, "_to_thread", None)
    monkeypatch.setattr(runner, "_to_queue", None)
    monkeypatch.setattr(runner, "_to_egress", LANE_B)
    runner._restart_tappedout_browser(expected_generation=4)
    assert runner._to_egress is LANE_B and runner._to_failed is False and not stopped


# ── classifying timeouts in the browser ──────────────────────────────────────────

class _Tab:
    def __init__(self, html):
        self.html = html
        self.clicks = []

    async def get(self, url):
        pass

    async def get_content(self):
        return self.html

    async def sleep(self, t):
        pass

    async def send(self, cdp_obj):
        return type("_RO", (), {"value": None})(), None

    async def find(self, *a, **k):
        return None


def test_timeout_on_a_loaded_site_page_is_page_level():
    tab = _Tab("<html><title>Page not found</title>TappedOut.net</html>")
    with pytest.raises(runner.TappedOutPageTimeout, match="Page not found"):
        asyncio.run(runner._navigate_tappedout(tab, "https://tappedout.net/mtg-decks/x/",
                                               "board-container", 0.05))


def test_timeout_on_a_challenge_is_transport_level_and_keeps_the_hint():
    tab = _Tab("<html><title>Just a moment...</title>challenge-platform</html>")
    with pytest.raises(runner.TappedOutChallengeTimeout, match="image puzzle"):
        asyncio.run(runner._navigate_tappedout(tab, "https://tappedout.net/x/",
                                               "board-container", 0.05))
    assert issubclass(runner.TappedOutChallengeTimeout, TimeoutError)


def test_timeout_on_a_blank_page_is_transport_level():
    tab = _Tab("<html><head></head><body></body></html>")
    with pytest.raises(runner.TappedOutChallengeTimeout):
        asyncio.run(runner._navigate_tappedout(tab, "https://tappedout.net/x/",
                                               "board-container", 0.05))


# ── egress.pick(avoid=…) ─────────────────────────────────────────────────────────

def test_pick_avoid_skips_named_entries_then_falls_a_tier():
    tower = egress.Egress("internal-tower", "socks5h://127.0.0.1:1057", kind="socks5", priority=2)
    r = egress.Roster([LANE_A, LANE_B, tower])
    for _ in range(10):
        assert r.pick("tappedout.net", avoid={"mullvad-chi"}).name == "mullvad-dal"
    assert r.pick("tappedout.net", avoid={"mullvad-chi", "mullvad-dal"}).name == "internal-tower"
    assert r.pick("tappedout.net", avoid={"mullvad-chi", "mullvad-dal", "internal-tower"}).direct


def test_browser_worker_passes_the_avoid_set(monkeypatch):
    import types
    seen = {}

    def _pick(host=None, **kw):
        seen.update(kw)
        return LANE_A

    async def _fake_start(**kwargs):
        raise RuntimeError("stop here")

    fake_nd = types.ModuleType("nodriver")
    fake_nd.start = _fake_start
    monkeypatch.setitem(sys.modules, "nodriver", fake_nd)
    monkeypatch.setattr(runner, "_patch_nodriver", lambda: None)
    monkeypatch.setattr(runner.egress, "pick", _pick)
    monkeypatch.setattr(runner.egress, "report_failure", lambda e, host=None: None)
    monkeypatch.setattr(runner, "_to_avoid", {"mullvad-dal"})
    runner._browser_worker()
    assert seen.get("avoid") == {"mullvad-dal"} and seen.get("no_auth") is True


# ── loud failures one level down (review 2026-12-01) ─────────────────────────────

def test_deck_fetch_propagates_transport_errors(monkeypatch):
    def _boom(url, marker, timeout=60):
        raise runner.TappedOutNetError("ERR_PROXY_CONNECTION_FAILED")
    monkeypatch.setattr(runner, "_tappedout_get", _boom)
    with pytest.raises(runner.TappedOutNetError):
        runner._fetch_tappedout("some-slug")


def test_listing_propagates_import_errors(monkeypatch):
    """A missing cloudscraper (fallback transport) is a failure, not an empty listing."""
    def _boom(url, marker, timeout=60):
        raise ImportError("No module named 'cloudscraper'")
    monkeypatch.setattr(runner, "_tappedout_get", _boom)
    with pytest.raises(ImportError):
        runner._tappedout_recent_page(1)


class _FakeCorpus:
    def __init__(self):
        self._seen = set()
        self.added = []

    def add_deck(self, deck_id, source, cmdr, names, meta=None):
        if not names:
            return False
        self.added.append(deck_id)
        self._seen.add(deck_id)
        return True


def _source(monkeypatch, tmp_path, pages, fetch):
    it = iter(pages)
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path)
    monkeypatch.setitem(runner._RECENT_SOURCES, "fake", (lambda p, s: next(it), fetch))


def _boom_fetch(nid):
    raise runner.TappedOutChallengeTimeout("challenge never cleared")


def test_walk_fails_when_every_deck_fetch_fails_and_nothing_was_fetched(monkeypatch, tmp_path):
    _source(monkeypatch, tmp_path, [(["a", "b", "c"], True)] * 9, _boom_fetch)
    with pytest.raises(runner.RecentWalkError, match="every deck fetch"):
        runner._run_recent(_FakeCorpus(), "fake", max_decks=10, resume=False, saturate_pages=5)


def test_walk_keeps_earlier_decks_when_a_later_page_fails_entirely(monkeypatch, tmp_path):
    calls = {"n": 0}

    def fetch(nid):
        calls["n"] += 1
        if nid.startswith("late"):
            raise runner.TappedOutNetError("ERR_CONNECTION_RESET")
        return "Cmdr", ["Sol Ring"]

    _source(monkeypatch, tmp_path, [(["a", "b"], True), (["late1", "late2"], True)], fetch)
    corpus = _FakeCorpus()
    runner._run_recent(corpus, "fake", max_decks=10, resume=False, saturate_pages=5)
    assert corpus.added == ["fake:a", "fake:b"]


def test_empty_decks_are_still_dry_not_failures(monkeypatch, tmp_path):
    """A deck that loads but has no cards is a normal outcome (shells), not an error."""
    _source(monkeypatch, tmp_path, [(["a"], True)] * 9, lambda nid: (None, []))
    runner._run_recent(_FakeCorpus(), "fake", max_decks=10, resume=False, saturate_pages=3)


def test_chrome_proxy_server_leaves_socks4a_alone():
    """Chrome's socks4 resolves DNS locally — never silently downgrade socks4a; Chrome
    rejects the scheme and the error page makes it loud."""
    assert runner._chrome_proxy_server("socks4a://10.0.0.1:1080") == "socks4a://10.0.0.1:1080"


# ── refresh_corpus.sh: per-source failure streak -> alert ────────────────────────

REFRESH = Path(__file__).resolve().parents[3] / "deploy" / "refresh_corpus.sh"
BASH = shutil.which("bash")


def _health_snippet() -> str:
    text = REFRESH.read_text(encoding="utf-8")
    return text[text.index("# >>> source-health"):text.index("# <<< source-health")]


@pytest.mark.skipif(BASH is None, reason="bash not available")
def test_source_failure_streak_alerts_after_threshold(tmp_path):
    script = tmp_path / "run.sh"
    script.write_text(
        'log() { echo "LOG: $*"; }\n'
        f'HEALTH_DIR="{tmp_path.as_posix()}/health"\nALERT_AFTER=2\n'
        + _health_snippet() +
        'source_result tappedout "$1"\nsource_result archidekt ok\n'
        'echo "ALERTS=${ALERT_SOURCES[*]:-}"\n',
        encoding="utf-8", newline="\n")

    def run(result):
        out = subprocess.run([BASH, str(script), result], capture_output=True, text=True,
                             timeout=60, env=os.environ.copy())
        assert out.returncode == 0, out.stdout + out.stderr
        return out.stdout

    assert "ALERTS=\n" in run("fail")                    # 1st failure: logged, no alert
    out = run("fail")                                      # 2nd in a row: alert
    assert "ALERTS=tappedout(2 runs)" in out and "failed 2 run(s) in a row" in out
    assert "ALERTS=\n" in run("ok")                       # success resets the streak
    assert "ALERTS=\n" in run("fail")


# ── review round 2 (Grok, 2026-12-01) ───────────────────────────────────────────

def test_avoid_list_is_per_page_not_for_the_whole_run(monkeypatch):
    """A lane that missed once on one page must be usable again for the next page —
    otherwise a few random misses push the whole night onto the host IP."""
    lanes = _Lanes(monkeypatch, [LANE_A, LANE_B, LANE_A],
                   [runner.TappedOutNetError("x"), LISTING_HTML,     # page 1: A fails, B ok
                    runner.TappedOutNetError("y"), LISTING_HTML])    # page 2: B fails, A ok
    runner._tappedout_get("https://tappedout.net/mtg-decks/search/?p=1",
                          runner._TAPPEDOUT_LISTING_MARKER)
    runner._tappedout_get("https://tappedout.net/mtg-decks/search/?p=2",
                          runner._TAPPEDOUT_LISTING_MARKER)
    assert lanes.failures == ["mullvad-chi", "mullvad-dal"]
    assert runner._to_avoid == {"mullvad-dal"}   # only page 2's failure


def test_session_closed_is_retried_without_blaming_the_egress(monkeypatch):
    lanes = _Lanes(monkeypatch, [LANE_A, LANE_B],
                   [runner.TappedOutSessionClosed("restarting"), LISTING_HTML])
    r = runner._tappedout_get("https://tappedout.net/mtg-decks/x/", "board-container")
    assert r.text == LISTING_HTML
    assert lanes.failures == [] and lanes.restarts == []


class _FakeBrowser:
    def __init__(self):
        self.stopped = False

    async def get(self, url):
        return object()

    def stop(self):
        self.stopped = True


def _fake_nodriver(monkeypatch, browser):
    import types

    async def _start(**kwargs):
        return browser

    nd = types.ModuleType("nodriver")
    nd.start = _start
    monkeypatch.setitem(sys.modules, "nodriver", nd)
    monkeypatch.setattr(runner, "_patch_nodriver", lambda: None)
    monkeypatch.setattr(runner.egress, "pick", lambda *a, **k: LANE_A)


def test_worker_owns_its_queue_and_fails_queued_jobs_once_stopping(monkeypatch):
    """A closing session must not navigate queued jobs (that would load pages in two
    Chromes at once) and must read ITS queue, not whatever the module global is now."""
    import queue
    import threading
    browser = _FakeBrowser()
    _fake_nodriver(monkeypatch, browser)
    navigated = []

    async def _nav(tab, url, marker, timeout):
        navigated.append(url)
        return "<html/>"
    monkeypatch.setattr(runner, "_navigate_tappedout", _nav)
    monkeypatch.setattr(runner, "_to_queue", None)        # global already replaced/cleared
    q, stop = queue.Queue(), threading.Event()
    stop.set()
    box, done = [], threading.Event()
    q.put(("https://tappedout.net/mtg-decks/x/", "board-container", 60, box, done))
    q.put(None)
    runner._browser_worker(q, stop)
    assert done.is_set() and isinstance(box[0], runner.TappedOutSessionClosed)
    assert navigated == [] and browser.stopped


def test_restart_signals_stop_and_waits_for_the_page_in_flight(monkeypatch):
    import threading
    joined = []

    class _T:
        def is_alive(self):
            return True

        def join(self, timeout=None):
            joined.append(timeout)

    class _Q:
        def put(self, item):
            pass

    stop = threading.Event()
    monkeypatch.setattr(runner, "_to_thread", _T())
    monkeypatch.setattr(runner, "_to_queue", _Q())
    monkeypatch.setattr(runner, "_to_stop", stop)
    monkeypatch.setattr(runner, "_to_generation", 3)
    runner._restart_tappedout_browser(expected_generation=3)
    assert stop.is_set()
    assert joined and joined[0] >= 75    # one 60 s navigation + challenge slack


def test_fallback_challenge_page_is_a_failure_even_with_http_200(monkeypatch):
    monkeypatch.setattr(runner, "_to_failed", True)

    class _Resp:
        status_code = 200
        text = "<html><title>Just a moment...</title><div class='cf-chl-x'></div></html>"

    class _Sess:
        def get(self, url, timeout=30, **kw):
            return _Resp()

    monkeypatch.setattr(runner, "_cloudscraper", lambda: _Sess())
    with pytest.raises(RuntimeError, match="Cloudflare"):
        runner._tappedout_get("https://tappedout.net/mtg-decks/search/?p=1",
                              runner._TAPPEDOUT_LISTING_MARKER)


# ── review round 3 (Opus, 2026-12-01) ───────────────────────────────────────────

def test_worker_fails_jobs_left_behind_the_shutdown_sentinel(monkeypatch):
    import queue
    import threading
    browser = _FakeBrowser()
    _fake_nodriver(monkeypatch, browser)
    q, stop = queue.Queue(), threading.Event()
    q.put(None)                                   # sentinel first …
    box, done = [], threading.Event()
    q.put(("https://tappedout.net/mtg-decks/x/", "board-container", 60, box, done))
    runner._browser_worker(q, stop)               # … a job queued behind it
    assert done.is_set() and isinstance(box[0], runner.TappedOutSessionClosed)


def test_bridge_refuses_a_closing_session_and_notices_a_dead_worker(monkeypatch):
    import queue
    import threading
    stop = threading.Event()
    stop.set()
    monkeypatch.setattr(runner, "_to_queue", queue.Queue())
    monkeypatch.setattr(runner, "_to_stop", stop)
    with pytest.raises(runner.TappedOutSessionClosed):
        runner._tappedout_browser_html("https://tappedout.net/x/", "m", 60)

    class _Dead:
        def is_alive(self):
            return False

    stop2 = threading.Event()
    monkeypatch.setattr(runner, "_to_stop", stop2)
    monkeypatch.setattr(runner, "_to_thread", _Dead())
    monkeypatch.setattr(runner, "_TAPPEDOUT_BRIDGE_POLL", 0.01)
    threading.Timer(0.05, stop2.set).start()       # session closes after the put
    t0 = runner.time.monotonic()
    with pytest.raises(runner.TappedOutSessionClosed):
        runner._tappedout_browser_html("https://tappedout.net/x/", "m", 60)
    assert runner.time.monotonic() - t0 < 5        # not the 75 s worker timeout


def test_restart_force_stops_a_chrome_that_outlives_the_join(monkeypatch):
    import threading

    class _T:
        def is_alive(self):
            return True

        def join(self, timeout=None):
            pass

    class _Q:
        def put(self, item):
            pass

    browser = _FakeBrowser()
    monkeypatch.setattr(runner, "_to_thread", _T())
    monkeypatch.setattr(runner, "_to_queue", _Q())
    monkeypatch.setattr(runner, "_to_stop", threading.Event())
    monkeypatch.setattr(runner, "_to_browser", browser)
    monkeypatch.setattr(runner, "_to_generation", 7)
    runner._restart_tappedout_browser(expected_generation=7)
    assert browser.stopped


def test_avoid_sets_from_threads_failing_the_same_session_are_merged(monkeypatch):
    monkeypatch.setattr(runner, "_to_generation", 2)
    monkeypatch.setattr(runner, "_to_thread", None)
    monkeypatch.setattr(runner, "_to_queue", None)
    monkeypatch.setattr(runner, "_to_avoid", set())
    runner._restart_tappedout_browser(expected_generation=2, avoid={"mullvad-chi"})
    runner._restart_tappedout_browser(expected_generation=2, avoid={"mullvad-dal"})  # stale
    assert runner._to_avoid == {"mullvad-chi", "mullvad-dal"}


def test_deleted_deck_is_an_empty_deck_not_a_fetch_error(monkeypatch):
    def _gone(url, marker, timeout=60):
        raise runner.TappedOutPageTimeout("no 'board-container' (title 'Page not found')")
    monkeypatch.setattr(runner, "_tappedout_get", _gone)
    assert runner._fetch_tappedout("deleted-deck") == (None, [])
