"""Deck dates (capture + estimates), backfill selection, and the loader's new tables."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path

import pytest

SCRAPER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRAPER))

import crawl  # noqa: E402
import deck_dates  # noqa: E402
import load_corpus  # noqa: E402
import runner  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
TODAY = dt.date(2026, 11, 28)


def _fx(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


# ── capture ─────────────────────────────────────────────────────────────────────

def test_archidekt_deck_payload_dates():
    meta = runner._archidekt_meta(_fx("archidekt_deck_27077380.json"))
    assert meta == {"deck_date": "2026-10-04", "deck_date_kind": "updated",
                    "deck_created": "2026-10-04"}


def test_archidekt_listing_rows_dates():
    rows = _fx("archidekt_listing_v3_page1.json")["results"]
    assert deck_dates.archidekt_meta(rows[1]) == {
        "deck_date": "2026-11-28", "deck_date_kind": "updated", "deck_created": "2025-09-13"}


def test_archidekt_created_only_and_junk():
    assert deck_dates.archidekt_meta({"createdAt": "2020-01-02T00:00:00Z"}) == {
        "deck_date": "2020-01-02", "deck_date_kind": "created", "deck_created": "2020-01-02"}
    assert deck_dates.archidekt_meta({"updatedAt": "not a date"}) == {}


def test_deckpreview_savedate():
    assert deck_dates.deckpreview_meta(_fx("edhrec_deckpreview_27071260.json")) == {
        "deck_date": "2026-10-04", "deck_date_kind": "updated"}


def test_archidekt_companion_category():
    data = {"cards": [
        {"categories": ["Commander"], "card": {"oracleCard": {"name": "Lurrus of the Dream-Den"}}},
        {"categories": ["Companion"], "card": {"oracleCard": {"name": "Jegantha, the Wellspring"}}},
    ]}
    assert runner._archidekt_companion(data) == "Jegantha, the Wellspring"
    assert runner._archidekt_companion({"cards": []}) is None


def test_recent_walk_records_dates_and_listing_anchors(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "dl")
    monkeypatch.setattr(runner, "SEEN_FILE", tmp_path / "dl" / ".seen_deck_ids")
    (tmp_path / "dl").mkdir()
    (tmp_path / "dl" / ".seen_deck_ids").write_text("archidekt:15972841\n", encoding="utf-8")
    listing = dict(_fx("archidekt_listing_v3_page1.json"), next=None)  # one page
    deck = _fx("archidekt_deck_27077380.json")

    def fake_get(url, **kw):
        return listing if "/v3/" in url else deck

    monkeypatch.setattr(runner, "_get_json", fake_get)
    monkeypatch.setitem(runner._RECENT_SOURCES, "archidekt",
                        (runner._archidekt_recent_page, runner._fetch_archidekt_dated))
    corpus = runner.Corpus(batch="t")
    runner._run_recent(corpus, "archidekt", max_decks=10, resume=False, saturate_pages=1)
    recs = [json.loads(x) for f in sorted((tmp_path / "dl").glob("*.jsonl"))
            for x in f.read_text(encoding="utf-8").splitlines()]
    decks = [r for r in recs if r["kind"] == "deck"]
    dates = [r for r in recs if r["kind"] == "deck_date"]
    assert decks and all(r["deck_date"] == "2026-10-04" and r["deck_fetched_at"] for r in decks)
    # the already-held deck gets its createdAt from the listing row, no extra request
    assert [(r["deck_id"], r["deck_date"], r["deck_date_kind"]) for r in dates] == [
        ("archidekt:15972841", "2025-09-13", "created")]


# ── estimators ──────────────────────────────────────────────────────────────────

def test_interpolator_piecewise_linear_and_clamped():
    anchors = {100: "2020-01-01", 200: "2020-01-11", 300: "2020-03-01"}
    assert deck_dates.build_id_interpolator(anchors, 4, TODAY) is None
    f = deck_dates.build_id_interpolator(anchors, 3, TODAY)
    assert f.estimate(150) == "2020-01-06"
    assert f.estimate(200) == "2020-01-11"
    assert f.estimate(10**9) == TODAY.isoformat()        # never in the future
    assert f.estimate(1) >= deck_dates.ARCHIDEKT_EPOCH.isoformat()
    # a non-monotonic anchor cannot make time run backwards
    g = deck_dates.build_id_interpolator({1: "2021-01-01", 2: "2020-01-01", 3: "2021-02-01"},
                                         3, TODAY)
    assert g.estimate(2) == "2021-01-01"


def test_pick_backfill_oldest_first_then_biggest_gaps():
    assert crawl.pick_backfill([], [5, 1, 9, 3], 2) == [1, 9]
    assert crawl.pick_backfill([1, 100], [10, 50, 90], 1) == [50]
    assert crawl.pick_backfill([], [1, 2], 5, skip={1}) == [2]


# ── loader ──────────────────────────────────────────────────────────────────────

CARDS = [{"name": n, "released_at": r} for n, r in [
    ("Sol Ring", "2025-01-01"), ("Arcane Signet", "2024-06-01"), ("Krenko, Mob Boss", "2024-11-15"),
    ("Goblin Warchief", "2023-03-03"), ("Stasis", "1994-04-01"),
    ("Fable of the Mirror-Breaker // Reflection of Kiki-Jiki", "2022-02-18"),
    ("New Card", "2026-11-20")]]


def _setup(tmp_path, records):
    corpus = tmp_path / "corpus"
    corpus.mkdir(exist_ok=True)
    (corpus / "a.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records),
                                    encoding="utf-8")
    cards = tmp_path / "cards.json"
    cards.write_text(json.dumps(CARDS), encoding="utf-8")
    return corpus, cards


def _deck(deck_id, names=("Sol Ring", "Arcane Signet"), **kw):
    src = deck_id.split(":")[0]
    return {"kind": "deck", "deck_id": deck_id, "source": src, "commander": "Krenko, Mob Boss",
            "card_names": list(names), **kw}


def _rows(db, sql, *args):
    con = sqlite3.connect(db)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def test_migrates_an_old_schema_db_in_place(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    con = sqlite3.connect(out / "decks.sqlite")
    con.execute("CREATE TABLE decks (deck_id TEXT PRIMARY KEY, source TEXT NOT NULL, commander TEXT)")
    con.execute("INSERT INTO decks VALUES ('sample:1', 'sample', 'X')")
    con.commit()
    con.close()
    con = sqlite3.connect(out / "edhrec.sqlite")
    con.execute("CREATE TABLE edhrec_metrics (commander TEXT NOT NULL, card_name TEXT NOT NULL, "
                "synergy REAL, inclusion REAL, PRIMARY KEY (commander, card_name))")
    con.execute("INSERT INTO edhrec_metrics VALUES ('Krenko, Mob Boss', "
                "'Fable of the Mirror-Breaker', 0.1, 0.2)")
    con.commit()
    con.close()
    corpus, cards = _setup(tmp_path, [])
    load_corpus.load(corpus, out, scores_db=tmp_path / "none.sqlite", cards_path=cards,
                     today=TODAY)
    load_corpus.load(corpus, out, scores_db=tmp_path / "none.sqlite", cards_path=cards,
                     today=TODAY)  # idempotent
    cols = [r[1] for r in _rows(out / "decks.sqlite", "PRAGMA table_info(decks)")]
    assert cols == ["deck_id", "source", "commander", "deck_date", "deck_date_kind",
                    "deck_fetched_at", "deck_companion"]
    assert _rows(out / "decks.sqlite", "SELECT deck_id FROM decks") == [("sample:1",)]
    mcols = [r[1] for r in _rows(out / "edhrec.sqlite", "PRAGMA table_info(edhrec_metrics)")]
    assert mcols[4:] == ["category", "lift", "num_decks", "potential_decks", "trend_zscore"]
    tables = {r[0] for r in _rows(out / "edhrec.sqlite",
                                  "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"edhrec_commander_stats", "edhrec_card_stats", "edhrec_meta"} <= tables
    # stored front-face name renamed to the oracle name, value kept
    assert _rows(out / "edhrec.sqlite", "SELECT card_name, synergy FROM edhrec_metrics") == [
        ("Fable of the Mirror-Breaker // Reflection of Kiki-Jiki", 0.1)]


def test_real_dates_win_and_estimates_fill_the_rest(tmp_path):
    anchors = [_deck(f"archidekt:{i}", deck_created=d, deck_date=d, deck_date_kind="created",
                     deck_fetched_at="2026-11-28T00:00:00Z")
               for i, d in [(1000, "2020-01-01"), (2000, "2021-01-01"), (3000, "2022-01-01")]]
    recs = anchors + [
        _deck("archidekt:1500"),                                      # undated -> id estimate
        _deck("archidekt:2500", deck_date="2026-05-05", deck_date_kind="updated",
              deck_created="2021-07-01", deck_fetched_at="2026-11-01T00:00:00Z"),
        {"kind": "deck_date", "deck_id": "archidekt:2500", "source": "archidekt",
         "deck_date": "2021-07-01", "deck_date_kind": "created", "deck_created": "2021-07-01",
         "deck_fetched_at": "2026-11-28T00:00:00Z"},                  # 'created' never beats 'updated'
        _deck("moxfield:abc", names=["Sol Ring", "Stasis", "Goblin Warchief"]),
        _deck("moxfield:new", names=["Sol Ring", "New Card"],
              deck_fetched_at="2026-11-10T00:00:00Z"),               # capped at fetch date
        _deck("archidekt:2600"),
        {"kind": "deck_date", "deck_id": "archidekt:2600", "source": "archidekt",
         "deck_date": "2021-08-01", "deck_date_kind": "created", "deck_created": "2021-08-01",
         "deck_companion": "Jegantha, the Wellspring"},
    ]
    corpus, cards = _setup(tmp_path, recs)
    out = tmp_path / "out"
    stats = load_corpus.load(corpus, out, scores_db=tmp_path / "none.sqlite", cards_path=cards,
                             min_date_anchors=3, today=TODAY)
    got = dict((r[0], r[1:]) for r in _rows(
        out / "decks.sqlite", "SELECT deck_id, deck_date, deck_date_kind, deck_companion FROM decks"))
    assert got["archidekt:1000"] == ("2020-01-01", "created", None)
    assert got["archidekt:1500"][1] == "estimated_id"
    assert "2020-06-01" < got["archidekt:1500"][0] < "2020-08-01"
    assert got["archidekt:2500"] == ("2026-05-05", "updated", None)
    assert got["archidekt:2600"] == ("2021-08-01", "created", "Jegantha, the Wellspring")
    assert got["moxfield:abc"] == ("2025-01-01", "estimated_card_release", None)
    assert got["moxfield:new"] == ("2026-11-10", "estimated_card_release", None)
    meta = dict(_rows(out / "decks.sqlite", "SELECT key, value FROM corpus_meta"))
    assert meta["newest_deck_date"] == "2026-05-05"
    assert meta["deck_count"] == "8" and meta["loaded_at"]
    assert stats["date_anchors"] == 5  # 3 + 2500 + 2600

    # A real date arriving later replaces the estimate; reload is stable.
    with (corpus / "b.jsonl").open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": "deck_date", "deck_id": "archidekt:1500",
                             "source": "archidekt", "deck_date": "2020-07-04",
                             "deck_date_kind": "created", "deck_created": "2020-07-04"}) + "\n")
    load_corpus.load(corpus, out, scores_db=tmp_path / "none.sqlite", cards_path=cards,
                     min_date_anchors=3, today=TODAY)
    assert _rows(out / "decks.sqlite", "SELECT deck_date, deck_date_kind FROM decks "
                 "WHERE deck_id='archidekt:1500'") == [("2020-07-04", "created")]


def test_too_few_anchors_leaves_archidekt_null(tmp_path):
    corpus, cards = _setup(tmp_path, [
        _deck("archidekt:1", deck_created="2020-01-01", deck_date="2020-01-01",
              deck_date_kind="created"),
        _deck("archidekt:2")])
    out = tmp_path / "out"
    load_corpus.load(corpus, out, scores_db=tmp_path / "none.sqlite", cards_path=cards,
                     min_date_anchors=20, today=TODAY)
    assert _rows(out / "decks.sqlite", "SELECT deck_date FROM decks WHERE deck_id='archidekt:2'") \
        == [(None,)]


def test_edhrec_records_snapshots_stats_and_card_stats(tmp_path, capsys):
    krenko = _fx("edhrec_commander_krenko.json")
    display, cards = runner._fetch_edhrec_from_blob(krenko, "Krenko, Mob Boss")
    stats = runner._edhrec_commander_stats(krenko)
    legacy = {"kind": "edhrec", "commander": "Krenko, Mob Boss",
              "cards": [{"name": "Old Card", "synergy": 0.5, "inclusion": 0.1},
                        {"name": "Goblin Warchief", "synergy": 0.1, "inclusion": 0.2}]}
    snap = {"kind": "edhrec", "commander": display, "cards": cards, "stats": stats,
            "fetched_at": "2026-11-28T10:00:00Z"}
    older = dict(snap, fetched_at="2026-10-01T00:00:00Z", cards=[{"name": "Stale", "synergy": 1}])
    salt = {"kind": "edhrec_salt", "fetched_at": "2026-11-28T09:00:00Z",
            "cards": crawl.parse_salt_list(_fx("edhrec_salt_top5.json"))}
    page = {"kind": "edhrec_card", "card_name": "Stasis", "num_decks": 19000, "rank": None,
            "salt": 3.1, "fetched_at": "2026-11-28T11:00:00Z"}
    other = {"kind": "edhrec_card", "card_name": "Sol Ring", "num_decks": 5, "rank": 1,
             "salt": 0.5, "fetched_at": "2026-11-28T11:00:00Z"}
    # file order puts the newest snapshot BEFORE the legacy + older records
    corpus, cards_json = _setup(tmp_path, [snap, legacy, older, salt, page, other])
    out = tmp_path / "out"
    st = load_corpus.load(corpus, out, scores_db=tmp_path / "none.sqlite",
                          cards_path=cards_json, today=TODAY)
    db = out / "edhrec.sqlite"
    names = {r[0] for r in _rows(db, "SELECT card_name FROM edhrec_metrics "
                                     "WHERE commander='Krenko, Mob Boss'")}
    assert "Old Card" not in names and "Stale" not in names      # snapshot replaced them
    row = _rows(db, "SELECT synergy, category, lift, num_decks, potential_decks, trend_zscore "
                    "FROM edhrec_metrics WHERE card_name = 'Goblin Warchief'")[0]
    assert row[1] == "Top Cards" and row[2] == pytest.approx(5.931282774956832)
    assert row[3] is not None and row[4] is not None
    cs = _rows(db, "SELECT commander, num_decks, rank, salt, bracket_counts, similar, fetched_at "
                   "FROM edhrec_commander_stats")
    assert len(cs) == 1 and cs[0][:3] == ("Krenko, Mob Boss", 45351, 5)
    assert json.loads(cs[0][4])["5"] == 304
    assert json.loads(cs[0][5])[0] == "Krenko, Tin Street Kingpin"
    card = dict((r[0], r[1:]) for r in _rows(
        db, "SELECT card_name, num_decks, rank, salt, salt_rank, fetched_at FROM edhrec_card_stats"))
    assert card["Stasis"] == (19000, None, 3.1, 1, "2026-11-28T11:00:00Z")   # newer page wins
    assert card["Armageddon"][3] == 2 and card["Armageddon"][0] == 41829    # from the list
    assert card["Sol Ring"] == (5, 1, 0.5, None, "2026-11-28T11:00:00Z")
    meta = dict(_rows(db, "SELECT key, value FROM edhrec_meta"))
    assert meta["salt_list_fetched_at"] == "2026-11-28T09:00:00Z"
    assert meta["card_stats_count"] == str(len(card))
    assert meta["card_stats_fetched_at_max"] == "2026-11-28T11:00:00Z"
    assert meta["commander_count"] == "1" and meta["loaded_at"]
    # EDHREC names not in cards.json are kept and counted (never dropped)
    assert "Armageddon" in card and st["unmatched_names"]["edhrec_card_stats"] >= 1
    assert "unmatched EDHREC names kept as given" in capsys.readouterr().out

    # A newer salt list without Stasis clears its salt_rank.
    with (corpus / "z.jsonl").open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": "edhrec_salt", "fetched_at": "2026-12-01T00:00:00Z",
                             "cards": [{"name": "Armageddon", "salt": 3.0, "num_decks": 1,
                                        "salt_rank": 1}]}) + "\n")
    load_corpus.load(corpus, out, scores_db=tmp_path / "none.sqlite", cards_path=cards_json,
                     today=TODAY)
    card = dict((r[0], r[1]) for r in _rows(db, "SELECT card_name, salt_rank FROM edhrec_card_stats"))
    assert card["Stasis"] is None and card["Armageddon"] == 1


def test_without_cards_file_names_kept_and_no_card_estimates(tmp_path):
    corpus, _ = _setup(tmp_path, [_deck("moxfield:x")])
    out = tmp_path / "out"
    load_corpus.load(corpus, out, scores_db=tmp_path / "none.sqlite", today=TODAY)
    assert _rows(out / "decks.sqlite", "SELECT deck_date FROM decks") == [(None,)]


def test_backfill_dates_writes_created_and_records_gone(monkeypatch, tmp_path):
    import io
    import urllib.error
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "dl")
    monkeypatch.setattr(runner, "SEEN_FILE", tmp_path / "dl" / ".seen_deck_ids")
    db = tmp_path / "decks.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE decks (deck_id TEXT PRIMARY KEY, source TEXT, commander TEXT, "
                "deck_date TEXT, deck_date_kind TEXT)")
    con.executemany("INSERT INTO decks VALUES (?, 'archidekt', 'X', ?, ?)", [
        ("archidekt:10", None, None), ("archidekt:20", None, "estimated_id"),
        ("archidekt:30", "2021-01-01", "created")])
    con.commit()
    con.close()
    calls = []

    def fake(url, **kw):
        calls.append((url, kw.get("jitter")))
        if "/10/" in url:
            raise urllib.error.HTTPError(url, 404, "nf", {}, io.BytesIO(b""))
        return _fx("archidekt_deck_27077380.json")

    monkeypatch.setattr(runner, "_get_json", fake)
    state = tmp_path / "bf.json"
    assert crawl.run_backfill_dates(runner.Corpus(batch="t"), db, max_requests=5,
                                    state_file=state) == 0
    assert sorted(u for u, _ in calls) == ["https://archidekt.com/api/decks/10/",
                                           "https://archidekt.com/api/decks/20/"]
    assert all(j == crawl.CRAWL_JITTER for _, j in calls)   # random gap (20-60 after the grant)
    recs = [json.loads(x) for x in (tmp_path / "dl" / "archidekt-dates-t.jsonl")
            .read_text(encoding="utf-8").splitlines()]
    assert recs == [{"kind": "deck_date", "deck_id": "archidekt:20", "source": "archidekt",
                     "deck_date": "2026-10-04", "deck_date_kind": "created",
                     "deck_created": "2026-10-04", "deck_fetched_at": recs[0]["deck_fetched_at"]}]
    st = json.loads(state.read_text(encoding="utf-8"))["tried"]
    assert st["10"]["status"] == "not_found" and st["20"]["status"] == "ok"
    calls.clear()  # a second run does not retry either
    crawl.run_backfill_dates(runner.Corpus(batch="t"), db, max_requests=5, state_file=state)
    assert calls == []


def test_seeds_deckpreview_savedate_lands_on_deck(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "dl")
    monkeypatch.setattr(runner, "SEEN_FILE", tmp_path / "dl" / ".seen_deck_ids")
    preview = _fx("edhrec_deckpreview_27071260.json")

    def fake(url, **kw):
        if "/commanders/" in url:
            return _fx("edhrec_commander_krenko.json")
        if "/decks/" in url:
            return {"table": [{"urlhash": "h1"}]}
        return preview

    monkeypatch.setattr(runner, "_get_json", fake)
    runner._run_seeds(runner.Corpus(batch="t"), ["Krenko, Mob Boss"], decks_per=1,
                      expand_similar=False, max_commanders=1)
    deck = json.loads((tmp_path / "dl" / "archidekt-t.jsonl").read_text(encoding="utf-8"))
    assert deck["deck_date"] == "2026-10-04" and deck["deck_date_kind"] == "updated"
    ed = json.loads((tmp_path / "dl" / "edhrec-t.jsonl").read_text(encoding="utf-8"))
    assert ed["stats"]["rank"] == 5 and ed["fetched_at"]


def test_archidekt_multi_commander_list_kept_in_raw_meta():
    """Shape of real deck 23399234 (2026-11-28): both partners in 'Commander'."""
    data = {"categories": [{"name": "Commander", "includedInDeck": True}], "cards": [
        {"categories": ["Commander"], "card": {"oracleCard": {"name": "Bruse Tarl, Boorish Herder"}}},
        {"categories": ["Commander"], "card": {"oracleCard": {"name": "Kodama of the East Tree"}}},
        {"categories": ["Ramp"], "card": {"oracleCard": {"name": "Sol Ring"}}}]}
    cmdr, names = runner._parse_archidekt(data)
    assert cmdr == "Bruse Tarl, Boorish Herder"          # unchanged: first commander only
    assert "Kodama of the East Tree" in names
    assert runner._archidekt_meta(data)["deck_commanders"] == [
        "Bruse Tarl, Boorish Herder", "Kodama of the East Tree"]
    assert "deck_commanders" not in runner._archidekt_meta(_fx("archidekt_deck_27077380.json"))
