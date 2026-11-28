"""EDHREC stats crawl (crawl.py) + extended commander parse. Network is blocked:
payloads are trimmed real responses captured 2026-11-28 (tests/fixtures)."""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

SCRAPER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRAPER))

import crawl  # noqa: E402
import oracle_names  # noqa: E402
import runner  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"


def _fx(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


CARDS = [
    {"name": "Kodama's Reach", "type_line": "Sorcery — Arcane", "released_at": "2024-08-02"},
    {"name": "Krenko, Mob Boss", "type_line": "Legendary Creature — Goblin Warrior",
     "released_at": "2024-11-15"},
    {"name": "Fire // Ice", "type_line": "Instant // Instant", "released_at": "2023-11-17"},
    {"name": "Fable of the Mirror-Breaker // Reflection of Kiki-Jiki",
     "type_line": "Enchantment — Saga // Enchantment Creature — Goblin Shaman",
     "released_at": "2022-02-18"},
    {"name": "Valakut Awakening // Valakut Stoneforge", "type_line": "Instant // Land",
     "released_at": "2020-09-25"},
    {"name": "Stasis", "type_line": "Enchantment", "released_at": "1994-04-01"},
    {"name": "Island", "type_line": "Basic Land — Island", "released_at": "2025-01-01"},
    {"name": "Lim-Dûl's Vault", "type_line": "Instant", "released_at": "1996-06-10"},
]


@pytest.fixture
def oracle():
    return oracle_names.OracleNames(CARDS)


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def _boom(*_a, **_k):
        raise AssertionError("network request attempted")
    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "decklists")
    monkeypatch.setattr(runner, "SEEN_FILE", tmp_path / "decklists" / ".seen_deck_ids")


def _http_error(code):
    return urllib.error.HTTPError("https://x", code, "err", {}, io.BytesIO(b""))


def _records(tmp_path):
    out = []
    for f in sorted((tmp_path / "decklists").glob("*.jsonl")):
        out += [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x]
    return out


# ── commander page parse ────────────────────────────────────────────────────────

def test_commander_blob_extended_fields_and_stats():
    data = _fx("edhrec_commander_krenko.json")
    display, cards = runner._fetch_edhrec_from_blob(data, runner._edhrec_display_name(data, "x"))
    assert display == "Krenko, Mob Boss"
    samut = next(c for c in cards if c["name"] == "Samut, Hazoret's Champion")
    assert samut["category"] == "New Cards"
    assert samut["lift"] == pytest.approx(1.2316656602684413)
    assert samut["num_decks"] == 391 and samut["potential_decks"] == 6197
    assert samut["trend_zscore"] == pytest.approx(8.09317243761184)
    assert samut["synergy"] == pytest.approx(0.011867632556836996)
    assert samut["inclusion"] == pytest.approx(round(391 / 6197, 6))
    assert {c["category"] for c in cards} == {"New Cards", "Top Cards", "Creatures", "Lands"}

    stats = runner._edhrec_commander_stats(data)
    assert stats["num_decks"] == 45351 and stats["rank"] == 5
    assert stats["salt"] == pytest.approx(1.5035605289928788)
    assert stats["bracket_counts"]["3"] == 3198
    assert stats["budget_counts"] == {"budget": 4535, "middle": 36281, "expensive": 4535}
    assert stats["tag_counts"][0] == {"count": 3675, "slug": "goblins", "value": "Goblins"}
    assert stats["savedate_counts"] == {"2026-11-26": 150, "2026-11-27": 129, "2026-11-28": 72}
    assert stats["similar"][0] == "Krenko, Tin Street Kingpin"
    assert "prices" not in json.dumps(stats)


def test_card_in_two_sections_keeps_first_category_and_lists_all():
    data = {"container": {"json_dict": {"cardlists": [
        {"header": "Instants", "cardviews": [{"name": "Valakut Awakening", "synergy": 0.1}]},
        {"header": "Lands", "cardviews": [{"name": "Valakut Awakening", "synergy": 0.1}]},
    ]}}}
    _, cards = runner._fetch_edhrec_from_blob(data, "x")
    assert len(cards) == 1
    assert cards[0]["category"] == "Instants"
    assert cards[0]["categories"] == ["Instants", "Lands"]


# ── salt list ───────────────────────────────────────────────────────────────────

def test_parse_salt_list_ranks_in_page_order():
    cards = crawl.parse_salt_list(_fx("edhrec_salt_top5.json"))
    assert [c["salt_rank"] for c in cards] == [1, 2, 3, 4, 5]
    assert cards[0] == {"name": "Stasis", "salt": pytest.approx(3.0530035335689045),
                        "num_decks": 18704, "salt_rank": 1}


def test_run_salt_writes_one_record_with_one_request(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(runner, "_get_json", lambda url, **k: calls.append(url) or
                        _fx("edhrec_salt_top5.json"))
    assert crawl.run_salt(runner.Corpus(batch="t")) == 0
    assert calls == [crawl.SALT_URL]
    (rec,) = _records(tmp_path)
    assert rec["kind"] == "edhrec_salt" and len(rec["cards"]) == 5 and rec["fetched_at"]


# ── slugs ───────────────────────────────────────────────────────────────────────

def test_slugs():
    assert crawl.card_slug_candidates("Kodama's Reach") == ["kodamas-reach"]
    assert crawl.card_slug_candidates("Fire // Ice") == ["fire", "fire-ice"]
    assert crawl.card_slug_candidates(
        "Fable of the Mirror-Breaker // Reflection of Kiki-Jiki")[0] == "fable-of-the-mirror-breaker"
    assert crawl.card_slug_candidates("Lim-Dûl's Vault") == ["lim-duls-vault"]


def test_commander_slug_dfc_front_face_partner_pair_joined():
    o = oracle_names.OracleNames([{"name": "Esika, Queen of the Wild // The Prismatic Bridge"}])
    assert crawl.commander_slug_candidates("Esika, Queen of the Wild // The Prismatic Bridge", o)[0] \
        == "esika-queen-of-the-wild"
    assert crawl.commander_slug_candidates("Frodo, Adventurous Hobbit // Sam, Loyal Attendant", o) \
        == ["frodo-adventurous-hobbit-sam-loyal-attendant"]


# ── card pages ──────────────────────────────────────────────────────────────────

def test_fetch_card_parses_real_page(monkeypatch):
    seen = []

    def fake(url, **kw):
        seen.append((url, kw.get("jitter")))
        return _fx("edhrec_card_kodamas_reach.json")

    monkeypatch.setattr(runner, "_get_json", fake)
    rec, n = crawl.fetch_card("Kodama's Reach")
    assert n == 1
    assert seen == [("https://json.edhrec.com/pages/cards/kodamas-reach.json", (6.0, 60.0))]
    assert rec["num_decks"] == 1197656 and rec["potential_decks"] == 4878939
    assert rec["salt"] == pytest.approx(0.1216887417218543) and rec["rank"] is None
    assert "prices" not in json.dumps(rec)


def test_fetch_card_split_falls_back_after_404_and_verifies_name(monkeypatch):
    def fake(url, **kw):
        if url.endswith("/fire.json"):
            raise _http_error(404)
        return {"container": {"json_dict": {"card": {"name": "Fire // Ice", "salt": 0.2,
                                                     "num_decks": 10}}}}
    monkeypatch.setattr(runner, "_get_json", fake)
    rec, n = crawl.fetch_card("Fire // Ice")
    assert n == 2 and rec["slug"] == "fire-ice" and rec["edhrec_name"] == "Fire // Ice"


def test_fetch_card_wrong_card_answer_is_rejected(monkeypatch):
    monkeypatch.setattr(runner, "_get_json", lambda url, **kw: {
        "container": {"json_dict": {"card": {"name": "Something Else"}}}})
    rec, n = crawl.fetch_card("Stasis")
    assert rec is None and n == 1


def test_refusal_stops_crawl_nonzero(monkeypatch, oracle, tmp_path):
    def fake(url, **kw):
        raise _http_error(429)
    monkeypatch.setattr(runner, "_get_json", fake)
    rc = crawl.run_cards(runner.Corpus(batch="t"), oracle, tmp_path / "none.sqlite",
                         max_minutes=10, state_file=tmp_path / "s.json")
    assert rc == 1


def _decks_db(path, rows):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE decks (deck_id TEXT PRIMARY KEY, source TEXT, commander TEXT)")
    con.execute("CREATE TABLE deck_cards (deck_id TEXT, card_name TEXT)")
    con.executemany("INSERT INTO deck_cards VALUES (?, ?)", rows)
    con.commit()
    con.close()


def test_priority_most_played_first_skips_basics(oracle, tmp_path):
    db = tmp_path / "decks.sqlite"
    _decks_db(db, [("a", "Stasis"), ("b", "Stasis"), ("c", "Stasis"), ("a", "Island"),
                   ("b", "Island"), ("c", "Island"), ("d", "Island"),
                   ("a", "Fable of the Mirror-Breaker"), ("b", "Fable of the Mirror-Breaker")])
    freq = crawl.corpus_card_frequency(db, oracle)
    assert freq["Fable of the Mirror-Breaker // Reflection of Kiki-Jiki"] == 2
    order = crawl.card_priority(oracle, freq)
    assert order[:2] == ["Stasis", "Fable of the Mirror-Breaker // Reflection of Kiki-Jiki"]
    assert "Island" not in order


def test_run_cards_refresh_window_state_and_budget(monkeypatch, oracle, tmp_path):
    db = tmp_path / "decks.sqlite"
    _decks_db(db, [("a", "Stasis"), ("b", "Stasis"), ("a", "Kodama's Reach")])
    urls = []

    def fake(url, **kw):
        urls.append(url)
        if "kodamas-reach" in url:
            return _fx("edhrec_card_kodamas_reach.json")
        if "stasis" in url:
            return {"container": {"json_dict": {"card": {"name": "Stasis", "salt": 3.05,
                                                         "num_decks": 18704}}}}
        raise _http_error(404)

    monkeypatch.setattr(runner, "_get_json", fake)
    state = tmp_path / "state.json"
    assert crawl.run_cards(runner.Corpus(batch="t"), oracle, db, max_minutes=10,
                           max_cards=2, state_file=state) == 0
    assert [u.rsplit("/", 1)[-1] for u in urls] == ["stasis.json", "kodamas-reach.json"]
    recs = [r for r in _records(tmp_path) if r["kind"] == "edhrec_card"]
    assert [r["card_name"] for r in recs] == ["Stasis", "Kodama's Reach"]
    st = json.loads(state.read_text(encoding="utf-8"))["cards"]
    assert st["Stasis"]["status"] == "ok"

    # Resume: the two fresh cards are skipped; the next ones are tried; misses recorded.
    urls.clear()
    crawl.run_cards(runner.Corpus(batch="t"), oracle, db, max_minutes=10, max_cards=1,
                    state_file=state)
    assert urls and not any("stasis" in u or "kodamas" in u for u in urls)
    # A zero-minute budget makes no request at all.
    urls.clear()
    crawl.run_cards(runner.Corpus(batch="t"), oracle, db, max_minutes=0, state_file=state)
    assert urls == []


def test_consecutive_errors_stop(monkeypatch, oracle, tmp_path):
    monkeypatch.setattr(runner, "_get_json",
                        lambda url, **kw: (_ for _ in ()).throw(urllib.error.URLError("down")))
    rc = crawl.run_cards(runner.Corpus(batch="t"), oracle, tmp_path / "x.sqlite",
                         max_minutes=10, state_file=tmp_path / "s.json")
    assert rc == 1


# ── commanders ──────────────────────────────────────────────────────────────────

def test_run_commanders_writes_snapshot_with_stats(monkeypatch, oracle, tmp_path):
    monkeypatch.setattr(runner, "_get_json", lambda url, **kw: _fx("edhrec_commander_krenko.json"))
    corpus = runner.Corpus(batch="t")
    corpus.add_edhrec("Krenko, Mob Boss", [{"name": "x"}])  # legacy record already seen
    assert crawl.run_commanders(corpus, oracle, ["Krenko, Mob Boss"], max_minutes=5,
                                state_file=tmp_path / "c.json") == 0
    recs = [r for r in _records(tmp_path) if r["kind"] == "edhrec"]
    assert len(recs) == 2          # forced refresh despite the seen key
    snap = recs[-1]
    assert snap["fetched_at"] and snap["stats"]["rank"] == 5
    assert snap["cards"][0]["category"] == "New Cards"


# ── CLI compliance for the new modes ────────────────────────────────────────────

@pytest.mark.parametrize("argv", [["edhrec-salt"], ["edhrec-cards"], ["edhrec-commanders"],
                                  ["backfill-dates"]])
def test_new_modes_refused_without_grant(argv, monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "_GRANTS", {})
    assert runner.main(argv) == 2
    assert not (tmp_path / "decklists").exists()


def _s3_403():
    body = (b'<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>AccessDenied</Code>'
            b'<Message>Access Denied</Message></Error>')
    hdrs = {"Content-Type": "application/xml", "Server": "AmazonS3"}
    import email.message
    m = email.message.Message()
    for k, v in hdrs.items():
        m[k] = v
    return urllib.error.HTTPError("https://json.edhrec.com/x", 403, "Forbidden", m, io.BytesIO(body))


def test_s3_missing_object_403_is_not_found_not_a_refusal(monkeypatch, oracle, tmp_path):
    """Real behaviour 2026-11-28: a missing json.edhrec.com page answers 403 + S3 XML."""
    def fake(url, **kw):
        raise _s3_403()
    monkeypatch.setattr(runner, "_get_json", fake)
    rec, n = crawl.fetch_card("Stasis")
    assert rec is None and n == 1
    rc = crawl.run_cards(runner.Corpus(batch="t"), oracle, tmp_path / "none.sqlite",
                         max_minutes=10, max_cards=2, state_file=tmp_path / "s.json")
    assert rc == 0
    st = json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))["cards"]
    assert {v["status"] for v in st.values()} == {"not_found"}


def test_plain_403_still_stops(monkeypatch):
    monkeypatch.setattr(runner, "_get_json", lambda url, **kw: (_ for _ in ()).throw(
        _http_error(403)))
    with pytest.raises(crawl.CrawlStop):
        crawl.fetch_card("Stasis")


def test_card_redirect_followed(monkeypatch):
    """Real behaviour 2026-11-28: cards/fire.json -> 200 {"redirect": "/cards/fire-ice"}."""
    calls = []

    def fake(url, **kw):
        calls.append(url.rsplit("/", 1)[-1])
        if url.endswith("/fire.json"):
            return {"redirect": "/cards/fire-ice"}
        return {"container": {"json_dict": {"card": {"name": "Fire // Ice", "salt": 0.3}}}}
    monkeypatch.setattr(runner, "_get_json", fake)
    rec, n = crawl.fetch_card("Fire // Ice")
    assert calls == ["fire.json", "fire-ice.json"] and rec["slug"] == "fire-ice"


def test_commander_redirect_followed(monkeypatch, oracle, tmp_path):
    def fake(url, **kw):
        if "old-name" in url:
            return {"redirect": "/commanders/krenko-mob-boss"}
        return _fx("edhrec_commander_krenko.json")
    monkeypatch.setattr(runner, "_get_json", fake)
    assert crawl.run_commanders(runner.Corpus(batch="t"), oracle, ["old-name"], max_minutes=5,
                                state_file=tmp_path / "c.json") == 0
    assert any(r["kind"] == "edhrec" for r in _records(tmp_path))
