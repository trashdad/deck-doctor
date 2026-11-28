"""Regression tests for the 2026-11-28 independent review of the collector
(B2 redirects, H2 missing-page rule, H4 live cards, M1-M12). Network is blocked."""
from __future__ import annotations

import email.message
import io
import json
import sqlite3
import sys
import urllib.error
from pathlib import Path

import pytest

SCRAPER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRAPER))

import crawl  # noqa: E402
import deck_dates  # noqa: E402
import load_corpus  # noqa: E402
import oracle_names  # noqa: E402
import runner  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
FIX = Path(__file__).resolve().parent / "fixtures"
GRANT = {"granted_by": "x", "date": "2026-11-24", "evidence": "x", "min_interval_s": 6}


def _fx(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


@pytest.fixture
def grants(monkeypatch):
    g = {h: {"host": h, **GRANT} for h in ("edhrec.com", "archidekt.com")}
    g["edhrec.com"]["allowed_path_prefixes"] = ["/pages/", "/api/deckpreview/"]
    monkeypatch.setattr(runner, "_GRANTS", g)
    monkeypatch.setattr(runner.ratelimit, "acquire", lambda *a, **k: 0.0)
    monkeypatch.setattr(runner, "_host_last", {})
    return g


def _hdrs(**kv):
    m = email.message.Message()
    for k, v in kv.items():
        m[k.replace("_", "-")] = v
    return m


class _Resp(io.BytesIO):
    def __init__(self, body: bytes, **headers):
        super().__init__(body)
        self.headers = _hdrs(**headers)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _redirect(url, location, code=302):
    return urllib.error.HTTPError(url, code, "Found", _hdrs(Location=location), io.BytesIO(b""))


def _opener(script):
    """Fake _http_open: script maps URL -> response or exception; records the calls."""
    calls = []

    def open_(req, timeout):
        calls.append(req.full_url)
        out = script[req.full_url]
        if isinstance(out, BaseException):
            raise out
        return out
    return open_, calls


# ── B2: redirects are re-gated hop by hop ───────────────────────────────────────

def test_same_site_redirect_is_followed_through_the_gate(grants, monkeypatch):
    gated = []
    real = runner._throttle
    monkeypatch.setattr(runner, "_throttle", lambda h, p=None, jitter=None: (
        gated.append((h, p)), real(h, p, jitter=jitter))[1])
    a = "https://json.edhrec.com/pages/cards/old.json"
    b = "https://json.edhrec.com/pages/cards/new.json"
    open_, calls = _opener({a: _redirect(a, "/pages/cards/new.json"), b: _Resp(b'{"ok": 1}')})
    monkeypatch.setattr(runner, "_http_open", open_)
    assert runner._get_json(a) == {"ok": 1}
    assert calls == [a, b]
    assert gated == [("json.edhrec.com", "/pages/cards/old.json"),
                     ("json.edhrec.com", "/pages/cards/new.json")]   # one slot per hop


@pytest.mark.parametrize("location", [
    "https://moxfield.com/decks/x",                # site without a grant
    "https://archidekt.com/api/decks/1/",          # granted, but a DIFFERENT site
    "http://json.edhrec.com/pages/cards/x.json",   # downgrade to http
    "ftp://json.edhrec.com/x",
    "",                                            # no Location
])
def test_cross_site_or_insecure_redirect_refused(grants, monkeypatch, location):
    a = "https://json.edhrec.com/pages/cards/old.json"
    open_, calls = _opener({a: _redirect(a, location)})
    monkeypatch.setattr(runner, "_http_open", open_)
    with pytest.raises(runner.SourceDisabled):
        runner._get_json(a)
    assert calls == [a]


def test_redirect_out_of_path_scope_refused(grants, monkeypatch):
    a = "https://json.edhrec.com/pages/cards/old.json"
    open_, calls = _opener({a: _redirect(a, "https://edhrec.com/admin/secret")})
    monkeypatch.setattr(runner, "_http_open", open_)
    with pytest.raises(runner.SourceDisabled, match="outside the granted scope"):
        runner._get_json(a)
    assert calls == [a]


def test_redirect_chain_capped(grants, monkeypatch):
    urls = [f"https://json.edhrec.com/pages/cards/{i}.json" for i in range(6)]
    script = {u: _redirect(u, urls[i + 1]) for i, u in enumerate(urls[:-1])}
    open_, calls = _opener(script)
    monkeypatch.setattr(runner, "_http_open", open_)
    with pytest.raises(runner.SourceDisabled, match="redirects"):
        runner._get_json(urls[0])
    assert len(calls) == runner._MAX_REDIRECTS + 1


def test_urllib_never_follows_redirects_itself():
    assert isinstance(runner._NoRedirect().redirect_request(None, None, 302, "", {}, "x"),
                      type(None))
    handlers = [type(h) for h in runner._OPENER.handlers]
    assert runner._NoRedirect in handlers
    assert runner.urllib.request.HTTPRedirectHandler not in handlers


def test_non_https_url_refused(grants):
    with pytest.raises(runner.SourceDisabled):
        runner._get_json("http://json.edhrec.com/pages/top/salt.json")


def test_cloudscraper_redirects_are_regated(grants, monkeypatch):
    class _R:
        def __init__(self, code, loc=None):
            self.status_code, self.headers = code, {"Location": loc} if loc else {}

    calls = []

    class _S:
        def get(self, url, timeout=30, **kw):
            calls.append((url, kw.get("allow_redirects")))
            return _R(302, "https://moxfield.com/x")

    monkeypatch.setattr(runner, "_cloudscraper", lambda: _S())
    with pytest.raises(runner.SourceDisabled):
        runner._cs_get("https://json.edhrec.com/pages/x.json")
    assert calls == [("https://json.edhrec.com/pages/x.json", False)]


# ── M5: bounded reads ───────────────────────────────────────────────────────────

def test_oversized_response_rejected(grants, monkeypatch):
    with pytest.raises(ValueError):
        runner._read_capped(_Resp(b"x" * 500), limit=100)
    with pytest.raises(ValueError):
        runner._read_capped(_Resp(b"x", Content_Length="999999"), limit=100)
    assert runner._read_capped(_Resp(b'{"a": 1}'), limit=100) == b'{"a": 1}'
    with pytest.raises(TimeoutError):
        runner._read_capped(_Resp(b"x" * 300000), deadline_s=-1)
    a = "https://json.edhrec.com/pages/cards/x.json"
    open_, _ = _opener({a: _Resp(b"[" * 100000 + b"]" * 100000)})
    monkeypatch.setattr(runner, "_http_open", open_)
    with pytest.raises(ValueError):                 # deeply nested JSON -> ValueError
        runner._get_json(a)


def test_incomplete_read_is_a_counted_error_not_a_crash(monkeypatch, tmp_path):
    import http.client
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "dl")
    monkeypatch.setattr(runner, "_get_json", lambda url, **kw: (_ for _ in ()).throw(
        http.client.IncompleteRead(b"")))
    o = oracle_names.OracleNames([{"name": "Stasis"}])
    assert crawl.run_cards(runner.Corpus(batch="t"), o, tmp_path / "x.sqlite", 10,
                           state_file=tmp_path / "s.json") == 0  # 1 card, 1 error, no crash


# ── H2: the missing-page rule is exact ──────────────────────────────────────────

_S3 = crawl._S3_MISSING_BODY


def _e403(body=_S3, server="AmazonS3", ctype="application/xml"):
    return urllib.error.HTTPError("x", 403, "Forbidden",
                                  _hdrs(Server=server, Content_Type=ctype), io.BytesIO(body))


@pytest.mark.parametrize("url,err,missing", [
    ("https://json.edhrec.com/pages/cards/x.json", _e403(), True),
    ("https://json.edhrec.com/pages/commanders/x-y.json", _e403(), True),
    ("https://json.edhrec.com/pages/top/salt.json", _e403(), False),      # not a card page
    ("https://archidekt.com/api/decks/1/", _e403(), False),               # never Archidekt
    ("https://edhrec.com/pages/cards/x.json", _e403(), False),            # other host
    ("https://json.edhrec.com/pages/cards/x.json", _e403(server="CloudFront"), False),
    ("https://json.edhrec.com/pages/cards/x.json", _e403(ctype="text/html"), False),
    ("https://json.edhrec.com/pages/cards/x.json",
     _e403(body=_S3.replace(b"Access Denied", b"Request blocked")), False),  # block-like XML
    ("https://json.edhrec.com/pages/cards/x.json", _e403(body=b"<html>denied</html>"), False),
])
def test_missing_object_rule_is_exact(url, err, missing):
    assert crawl._is_missing_object(err, url) is missing


def test_archidekt_403_xml_stops_the_backfill(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "dl")
    monkeypatch.setattr(runner, "_get_json", lambda url, **kw: (_ for _ in ()).throw(_e403()))
    assert crawl.run_backfill_dates(runner.Corpus(batch="t"), tmp_path / "none.sqlite", 3,
                                    state_file=tmp_path / "s.json", ids=[1, 2, 3]) == 1


def test_many_missing_in_a_row_stops(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "dl")
    monkeypatch.setattr(crawl, "MAX_CONSECUTIVE_MISSING", 3)
    monkeypatch.setattr(runner, "_get_json", lambda url, **kw: (_ for _ in ()).throw(_e403()))
    o = oracle_names.OracleNames([{"name": f"Card {i}"} for i in range(10)])
    urls = []
    real = crawl._get
    monkeypatch.setattr(crawl, "_get", lambda u, jitter=None: (urls.append(u), real(u, jitter))[1])
    assert crawl.run_cards(runner.Corpus(batch="t"), o, tmp_path / "x.sqlite", 10,
                           state_file=tmp_path / "s.json") == 1
    assert len(urls) == 3


def test_permission_gate_refusal_stops_the_crawl(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "dl")
    monkeypatch.setattr(runner, "_GRANTS", {})
    o = oracle_names.OracleNames([{"name": "Stasis"}])
    assert crawl.run_cards(runner.Corpus(batch="t"), o, tmp_path / "x.sqlite", 10,
                           state_file=tmp_path / "s.json") == 1


# ── M12 / M11 / M2 ──────────────────────────────────────────────────────────────

def test_200_without_card_block_is_an_error_not_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "dl")
    monkeypatch.setattr(runner, "_get_json", lambda url, **kw: {"challenge": "please wait"})
    with pytest.raises(ValueError):
        crawl.fetch_card("Stasis")
    o = oracle_names.OracleNames([{"name": f"Card {i}"} for i in range(9)])
    assert crawl.run_cards(runner.Corpus(batch="t"), o, tmp_path / "x.sqlite", 10,
                           state_file=tmp_path / "s.json") == 1       # 5 in a row -> stop
    st = json.loads((tmp_path / "s.json").read_text()) if (tmp_path / "s.json").exists() else {}
    assert not st.get("cards")                                         # nothing marked


def test_split_card_back_half_page_is_rejected():
    assert crawl._name_ok("Fire // Ice", "Fire // Ice")
    assert crawl._name_ok("Fire // Ice", "Fire")            # front face
    assert not crawl._name_ok("Fire // Ice", "Ice")         # back half only
    assert crawl._name_ok("Fable of the Mirror-Breaker // Reflection of Kiki-Jiki",
                          "Fable of the Mirror-Breaker")
    assert not crawl._name_ok("Fable of the Mirror-Breaker // Reflection of Kiki-Jiki",
                              "Reflection of Kiki-Jiki")


def test_commander_page_for_another_commander_is_not_stored(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "dl")
    monkeypatch.setattr(runner, "_get_json",
                        lambda url, **kw: _fx("edhrec_commander_krenko.json"))
    o = oracle_names.OracleNames([{"name": "Muxus, Goblin Grandee"}])
    rc = crawl.run_commanders(runner.Corpus(batch="t"), o, ["Muxus, Goblin Grandee"], 5,
                              state_file=tmp_path / "c.json")
    assert rc == 0
    assert not list((tmp_path / "dl").glob("edhrec-*.jsonl"))
    assert "Muxus, Goblin Grandee" not in json.loads(
        (tmp_path / "c.json").read_text()).get("commanders", {}) if (tmp_path / "c.json").exists() \
        else True


def test_commander_page_without_cards_is_an_error(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "dl")
    page = _fx("edhrec_commander_krenko.json")
    page["container"]["json_dict"]["cardlists"] = []
    monkeypatch.setattr(runner, "_get_json", lambda url, **kw: page)
    o = oracle_names.OracleNames([{"name": "Krenko, Mob Boss"}])
    crawl.run_commanders(runner.Corpus(batch="t"), o, ["Krenko, Mob Boss"], 5,
                         state_file=tmp_path / "c.json")
    st = json.loads((tmp_path / "c.json").read_text()) if (tmp_path / "c.json").exists() else {}
    assert "Krenko, Mob Boss" not in st.get("commanders", {})


# ── M1 / M7: state ──────────────────────────────────────────────────────────────

def test_backfill_retries_a_miss_after_the_refresh_window(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "dl")
    db = tmp_path / "decks.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE decks (deck_id TEXT, source TEXT, deck_date_kind TEXT)")
    con.execute("INSERT INTO decks VALUES ('archidekt:10', 'archidekt', NULL)")
    con.commit()
    con.close()
    state = tmp_path / "bf.json"
    state.write_text(json.dumps({"tried": {"10": {"at": "2020-01-01T00:00:00Z",
                                                  "status": "not_found"}}}))
    calls = []
    monkeypatch.setattr(runner, "_get_json",
                        lambda url, **kw: calls.append(url) or _fx("archidekt_deck_27077380.json"))
    crawl.run_backfill_dates(runner.Corpus(batch="t"), db, 5, state_file=state)
    assert calls == ["https://archidekt.com/api/decks/10/"]      # old miss retried
    calls.clear()
    crawl.run_backfill_dates(runner.Corpus(batch="t"), db, 5, state_file=state)
    assert calls == []                                            # fresh entry skipped


@pytest.mark.parametrize("state", [
    {"cards": ["x"]}, {"cards": {"Stasis": "ok"}}, {"cards": {"Stasis": {"at": 5}}},
    {"cards": {"Stasis": {"at": "2026-11-28T00:00:00"}}},              # naive timestamp
    {"cards": {"Stasis": {"at": "2026-11-28T00:00:00.123456789Z"}}},   # 9 fractional digits
    {"tried": {"abc": {"at": "x"}}},
])
def test_malformed_state_does_not_crash(monkeypatch, tmp_path, state):
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "dl")
    f = tmp_path / "s.json"
    f.write_text(json.dumps(state))
    monkeypatch.setattr(runner, "_get_json", lambda url, **kw: {
        "container": {"json_dict": {"card": {"name": "Stasis", "salt": 1}}}})
    o = oracle_names.OracleNames([{"name": "Stasis"}])
    assert crawl.run_cards(runner.Corpus(batch="t"), o, tmp_path / "x.sqlite", 10,
                           state_file=f) == 0
    assert crawl.run_backfill_dates(runner.Corpus(batch="t"), tmp_path / "x.sqlite", 1,
                                    state_file=f) == 0


def test_parse_iso_variants():
    assert crawl._parse_iso("2026-11-28T00:00:00").tzinfo is not None
    assert crawl._parse_iso("2026-11-28T00:00:00.123456789Z") is not None
    assert crawl._parse_iso(None) is None and crawl._parse_iso("junk") is None


def test_one_run_per_crawl_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "dl")
    with runner.ratelimit.exclusive_lock(tmp_path / "dl" / ".crawl_edhrec-salt.lock"):
        assert runner.main(["edhrec-salt"]) == 3


# ── M8: partial line ────────────────────────────────────────────────────────────

def test_append_after_a_partial_line_starts_a_new_line(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path)
    monkeypatch.setattr(runner, "SEEN_FILE", tmp_path / ".seen_deck_ids")
    c = runner.Corpus(batch="t")
    (tmp_path / "edhrec-stats-t.jsonl").write_bytes(b'{"kind": "edhrec_card", "card_na')
    c.add_record("edhrec-stats", {"kind": "edhrec_salt", "cards": []})
    lines = (tmp_path / "edhrec-stats-t.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and json.loads(lines[1])["kind"] == "edhrec_salt"


# ── M3 / M4 / M6: loader ────────────────────────────────────────────────────────

def test_canonicalise_keeps_the_canonical_row(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    con = sqlite3.connect(out / "edhrec.sqlite")
    load_corpus._init_edhrec(con)
    con.executemany("INSERT INTO edhrec_metrics (commander, card_name, synergy, inclusion) "
                    "VALUES (?,?,?,?)", [
                        ("Krenko, Mob Boss", "Fable of the Mirror-Breaker", 0.1, 0.1),  # old
                        ("Krenko, Mob Boss", "Fable of the Mirror-Breaker // Reflection of "
                         "Kiki-Jiki", 0.9, 0.9),                                       # new
                        ("Other", "Fable of the Mirror-Breaker", 0.5, 0.5)])
    con.commit()
    o = oracle_names.OracleNames([{"name": "Fable of the Mirror-Breaker // Reflection of "
                                           "Kiki-Jiki"}])
    load_corpus._canonicalise_existing(con, o)
    rows = sorted(con.execute("SELECT commander, card_name, synergy FROM edhrec_metrics"))
    assert rows == [("Krenko, Mob Boss",
                     "Fable of the Mirror-Breaker // Reflection of Kiki-Jiki", 0.9),
                    ("Other", "Fable of the Mirror-Breaker // Reflection of Kiki-Jiki", 0.5)]


def test_old_copies_of_new_tables_gain_missing_columns(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    con = sqlite3.connect(out / "edhrec.sqlite")
    con.execute("CREATE TABLE edhrec_card_stats (card_name TEXT PRIMARY KEY, salt REAL)")
    con.execute("CREATE TABLE edhrec_commander_stats (commander TEXT PRIMARY KEY)")
    con.commit()
    load_corpus._init_edhrec(con)
    load_corpus._init_edhrec(con)  # idempotent; duplicate-column safe
    cols = {r[1] for r in con.execute("PRAGMA table_info(edhrec_card_stats)")}
    assert {"num_decks", "rank", "salt_rank", "fetched_at"} <= cols
    cols = {r[1] for r in con.execute("PRAGMA table_info(edhrec_commander_stats)")}
    assert {"bracket_counts", "similar", "fetched_at"} <= cols


def test_card_release_estimate_uses_first_printing(tmp_path):
    """M6/coordinator: prep_cards' first_released_at is preferred over the kept print."""
    o = oracle_names.OracleNames([
        {"name": "Sol Ring", "released_at": "2025-08-01", "first_released_at": "1993-08-05"},
        {"name": "Fable of the Mirror-Breaker // Reflection of Kiki-Jiki",
         "released_at": "2024-01-01", "first_released_at": "2022-02-18"},
        {"name": "Old Seed Card", "released_at": "2019-05-05"}])     # pre-field cards.json
    assert o.released["Sol Ring"] == "1993-08-05"
    assert deck_dates.newest_card_release(
        ["Sol Ring", "Fable of the Mirror-Breaker // Reflection of Kiki-Jiki"], o.released) \
        == "2022-02-18"
    assert deck_dates.newest_card_release(["Old Seed Card"], o.released) == "2019-05-05"
    corpus = tmp_path / "c"
    corpus.mkdir()
    (corpus / "a.jsonl").write_text(json.dumps({
        "kind": "deck", "deck_id": "moxfield:x", "source": "moxfield", "commander": "x",
        "card_names": ["Sol Ring", "Fable of the Mirror-Breaker"]}) + "\n", encoding="utf-8")
    cards = tmp_path / "cards.json"
    cards.write_text(json.dumps([
        {"name": "Sol Ring", "released_at": "2025-08-01", "first_released_at": "1993-08-05"},
        {"name": "Fable of the Mirror-Breaker // Reflection of Kiki-Jiki",
         "released_at": "2024-01-01", "first_released_at": "2022-02-18"}]), encoding="utf-8")
    load_corpus.load(corpus, tmp_path / "o", scores_db=tmp_path / "none", cards_path=cards)
    con = sqlite3.connect(tmp_path / "o" / "decks.sqlite")
    assert con.execute("SELECT deck_date, deck_date_kind FROM decks").fetchone() == (
        "2022-02-18", "estimated_card_release")


def test_load_corpus_main_fails_when_cards_file_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["load_corpus.py", "--corpus", str(tmp_path),
                                      "--out", str(tmp_path / "o"),
                                      "--cards", str(tmp_path / "missing.json")])
    assert load_corpus.main() == 2
    assert not (tmp_path / "o").exists()


# ── H4 / M9: units ──────────────────────────────────────────────────────────────

LIVE = "Environment=SIMMANDER_CARDS=/opt/deck-doctor/card-data/current/cards.json"


@pytest.mark.parametrize("unit", ["deckdoctor-refresh.service",
                                  "deckdoctor-edhrec-crawl.service"])
def test_units_use_the_live_card_file(unit):
    assert LIVE in (REPO / "deploy" / "systemd" / unit).read_text(encoding="utf-8").splitlines()


def test_crawl_timer_not_persistent_and_steps_take_the_data_lock():
    timer = (REPO / "deploy/systemd/deckdoctor-edhrec-crawl.timer").read_text(encoding="utf-8")
    assert not [ln for ln in timer.splitlines() if ln.strip().startswith("Persistent=")]
    svc = (REPO / "deploy/systemd/deckdoctor-edhrec-crawl.service").read_text(encoding="utf-8")
    steps = [ln for ln in svc.splitlines() if ln.startswith("ExecStart=")]
    assert len(steps) == 4 and all(
        "/usr/bin/flock -w 900 /opt/deck-doctor/data/.pipeline.lock " in s for s in steps)
    for f in (timer, svc):  # systemd: no inline comments after values
        assert not [ln for ln in f.splitlines() if "=" in ln and " #" in ln.split("=", 1)[1]]
