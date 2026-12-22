"""SP10 eval harness tests."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scoring"))

import psycopg2  # noqa: E402
import pytest  # noqa: E402

import eval_suggest as ev  # noqa: E402


def test_split_stable():
    ids = ["archidekt:123", "moxfield:abc", "edhrec:foo", "x:y:z"]
    for did in ids:
        assert ev.split_of(did) == ev.split_of(did)        # stable
    # crc32-based, not salted hash — value is reproducible across processes
    assert ev.split_of("archidekt:123") in ("train", "test")


def test_holdout_deterministic():
    cands = [f"c{i}" for i in range(40)]
    a = ev.pick_holdout("deck-7", cands, 10)
    b = ev.pick_holdout("deck-7", cands, 10)
    assert a == b and len(a) == 10
    assert ev.pick_holdout("deck-8", cands, 10) != a or len(cands) < 10


def test_metrics_math():
    ranked = ["a", "b", "c", "d", "e"]
    # hit at rank 1 and rank 3
    H = {"a", "c"}
    assert ev.recall_at_k(ranked, H, 1) == 0.5          # only 'a' in top1
    assert ev.recall_at_k(ranked, H, 3) == 1.0          # both in top3
    assert ev.recall_at_k(ranked, H, 5) == 1.0
    # MRR = mean(1/1, 1/3) = (1 + 0.3333)/2
    assert abs(ev.mrr(ranked, H) - (1.0 + 1.0 / 3) / 2) < 1e-9
    # total miss
    assert ev.recall_at_k(ranked, {"z"}, 5) == 0.0
    assert ev.mrr(ranked, {"z"}) == 0.0


def test_runs_end_to_end_small():
    # The old harness runs the Store, which reads Postgres. This suite runs with no
    # DATABASE_URL; the Store no longer loads empty when it cannot reach its database
    # (db.has_column raises), so there is nothing to score here: skip, and say so.
    try:
        store = ev.get_store()
    except psycopg2.OperationalError:
        pytest.skip("needs the Store's Postgres database, which is unreachable here")
    decks = ev.load_decks(ROOT / "data" / "decks.sqlite")
    agg = ev.run_eval(store, decks, "all", holdout=10, limit=50, max_decks=5)
    assert agg["n_decks"] == 5
    for k in ("r10", "r25", "r50", "mrr"):
        assert 0.0 <= agg[k] <= 1.0


# ---- it refuses to report numbers it could not measure (review of 2026-12-22) ----
# With its data missing it printed near-zero recall and overwrote the saved result.
# Now it exits non-zero with a sentence, leaves data/eval_results.json alone, and
# points at tools/eval/suggest_eval.py, the measure to use.

class _Store:
    def __init__(self, cards=True, staples=True):
        self._cards = {"c": {"name": "C"}} if cards else {}
        self._staples = [("c", 1)] if staples else []
        self._name_to_id = {}


@pytest.fixture
def saved(tmp_path, monkeypatch):
    out = tmp_path / "eval_results.json"
    out.write_text("the saved result")
    monkeypatch.setattr(ev, "RESULTS_PATH", out)
    return out


def _decks_db(path, rows=(("d1", "Krenko, Mob Boss"),)):
    import sqlite3
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE decks (deck_id TEXT, commander TEXT)")
    con.execute("CREATE TABLE deck_cards (deck_id TEXT, card_name TEXT)")
    con.executemany("INSERT INTO decks VALUES (?,?)", rows)
    con.commit()
    con.close()
    return path


def _refused(capsys, code, *words):
    err = capsys.readouterr().err
    assert code != 0
    assert "tools/eval/suggest_eval.py" in err
    for w in words:
        assert w in err
    return err


def test_refuses_a_missing_decks_file(tmp_path, saved, capsys, monkeypatch):
    monkeypatch.setattr(ev, "get_store", lambda: pytest.fail("the Store is not needed"))
    missing = tmp_path / "no-decks.sqlite"
    _refused(capsys, ev.main(["--decks", str(missing)]), str(missing))
    assert saved.read_text() == "the saved result"


def test_refuses_when_the_database_cannot_be_read(tmp_path, saved, capsys, monkeypatch):
    def down():
        raise psycopg2.OperationalError("could not connect to server")
    monkeypatch.setattr(ev, "get_store", down)
    _refused(capsys, ev.main(["--decks", str(_decks_db(tmp_path / "d.sqlite"))]),
             "database")
    assert saved.read_text() == "the saved result"


@pytest.mark.parametrize("store", [_Store(cards=False), _Store(staples=False)])
def test_refuses_an_empty_store(tmp_path, saved, capsys, monkeypatch, store):
    monkeypatch.setattr(ev, "get_store", lambda: store)
    _refused(capsys, ev.main(["--decks", str(_decks_db(tmp_path / "d.sqlite"))]))
    assert saved.read_text() == "the saved result"


def test_refuses_when_no_deck_is_scored(tmp_path, saved, capsys, monkeypatch):
    monkeypatch.setattr(ev, "get_store", lambda: _Store())
    _refused(capsys, ev.main(["--decks", str(_decks_db(tmp_path / "d.sqlite"))]),
             "no deck")
    assert saved.read_text() == "the saved result"


@pytest.mark.parametrize("extra", [[], ["--grid"]])
def test_refuses_when_the_database_fails_while_scoring(tmp_path, saved, capsys, monkeypatch, extra):
    """The Store loads, then a read fails half way: a refusal, not a traceback."""
    def dropped(*_a):
        raise psycopg2.OperationalError("server closed the connection unexpectedly")
    monkeypatch.setattr(ev, "get_store", lambda: _Store())
    monkeypatch.setattr(ev, "run_eval", dropped)
    err = _refused(capsys, ev.main(["--decks", str(_decks_db(tmp_path / "d.sqlite")), *extra]),
                   "database")
    assert "server closed" not in err
    assert saved.read_text() == "the saved result"


def test_grid_refuses_without_a_train_deck(tmp_path, saved, capsys, monkeypatch):
    """With no deck on the train side the first weights of the grid "won" by default."""
    scored = {"n_decks": 3, "r10": 0.1, "r25": 0.2, "r50": 0.3, "mrr": 0.1}
    monkeypatch.setattr(ev, "get_store", lambda: _Store())
    monkeypatch.setattr(ev, "run_eval", lambda _s, _d, split, *_a:
                        scored if split == "test" else {"n_decks": 0})
    _refused(capsys, ev.main(["--decks", str(_decks_db(tmp_path / "d.sqlite")), "--grid"]),
             "train")
    assert saved.read_text() == "the saved result"


def test_docstring_points_at_the_measure_to_use():
    assert "tools/eval/suggest_eval.py" in ev.__doc__
