"""scoring/build_similar_decks.py: which decks go into similar_deck_index, and the arrays."""

import json
import math
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_similar_decks as bsd  # noqa: E402

BLUE = [f"Blue {i:03d}" for i in range(120)]
RED = [f"Red {i:03d}" for i in range(80)]


def _scores(path) -> str:
    """A scores.sqlite with a `cards` table: ids are the names in lower case with a dash."""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE cards (id TEXT PRIMARY KEY, name TEXT, type_line TEXT, "
                "color_identity TEXT)")
    rows = [(n, "Creature — Fish", ["U"]) for n in BLUE] + [(n, "Instant", ["R"]) for n in RED]
    rows += [("Alda", "Legendary Creature", ["U"]), ("Bora", "Legendary Creature", ["U"]),
             ("Rana", "Legendary Creature", ["R"]),
             ("Reef", "Land", ["U"]), ("Island", "Basic Land — Island", ["U"]),
             ("Dive // Sea Cave", "Sorcery // Land", ["U"]),
             ("Tidal Grove", "Land Creature — Dryad", ["U"])]
    con.executemany("INSERT INTO cards VALUES (?,?,?,?)",
                    [(_id(n), n, t, json.dumps(ci)) for n, t, ci in rows])
    con.commit()
    con.close()
    return str(path)


def _id(name: str) -> str:
    return name.lower().replace(" ", "-")


def _decks(path, decks) -> str:
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE decks (deck_id TEXT PRIMARY KEY, source TEXT NOT NULL, commander TEXT);
        CREATE TABLE deck_cards (deck_id TEXT NOT NULL, card_name TEXT NOT NULL,
            PRIMARY KEY (deck_id, card_name));""")
    for deck_id, commander, names in decks:
        con.execute("INSERT INTO decks VALUES (?,?,?)", (deck_id, "test", commander))
        con.executemany("INSERT INTO deck_cards VALUES (?,?)", [(deck_id, n) for n in names])
    con.commit()
    con.close()
    return str(path)


def _build(tmp_path, decks):
    scores = _scores(tmp_path / "scores.sqlite")
    stats = bsd.build(scores, _decks(tmp_path / "decks.sqlite", decks))
    return stats, _read(scores)


def _read(scores) -> dict:
    con = sqlite3.connect(scores)
    rows = con.execute("SELECT name, dtype, data FROM similar_deck_index").fetchall()
    con.close()
    return {name: (bytes(data).decode().split("\n") if dtype == "text"
                   else np.frombuffer(data, dtype=dtype)) for name, dtype, data in rows}


def _lists(ix) -> list[tuple[str, set[str]]]:
    """[(commander id, non-land card ids)], deck by deck, as the arrays hold them."""
    ids, off = ix["cards"], ix["off"]
    return [(ids[c], {ids[i] for i in ix["flat"][off[n]:off[n + 1]]})
            for n, c in enumerate(ix["cmd"])]


def test_the_arrays_hold_each_decks_nonland_cards_under_its_commander(tmp_path):
    names = BLUE[:62] + ["Reef", "Island", "Tidal Grove", "Dive // Sea Cave", "Alda"]
    stats, ix = _build(tmp_path, [("d1", "Alda", names)])
    assert stats["decks"] == 1
    # No commander and no land; a spell with a land on its back is a spell, as in "Fits".
    assert _lists(ix) == [("alda", {_id(n) for n in BLUE[:62]} | {"dive-//-sea-cave"})]
    assert (ix["flat"].dtype, ix["off"].dtype, ix["cmd"].dtype) == ("<u2", "<u4", "<u2")
    assert (ix["idf2"].dtype, ix["norm"].dtype, ix["rate"].dtype) == ("<f4", "<f4", "<f4")
    assert ix["cards"] == sorted(ix["cards"])


def test_decks_are_sorted_by_colors_then_commander_so_that_a_pool_is_one_slice(tmp_path):
    _stats, ix = _build(tmp_path, [
        ("d1", "Rana", RED[:60]), ("d2", "Bora", BLUE[:60]), ("d3", "Alda", BLUE[1:61]),
        ("d4", "Bora", BLUE[2:62]), ("d5", "Alda", BLUE[3:63])])
    ids = ix["cards"]
    assert [ids[c] for c in ix["cmd"]] == ["alda", "alda", "bora", "bora", "rana"]
    assert ix["ci"].tolist() == [2, 2, 2, 2, 8] and ix["ci"].dtype == "u1"
    # Within a commander, by deck id: d3 before d5.
    assert "blue-001" in _lists(ix)[0][1] and "blue-062" in _lists(ix)[1][1]


@pytest.mark.parametrize("deck,why", [
    (("x", "Nobody Known", BLUE[:60]), "commander_unknown"),
    (("x", None, BLUE[:60]), "commander_unknown"),
    (("x", "Alda", BLUE[:59] + ["Island", "Alda", "Not A Card"]), "under_60_cards"),
    (("x", "Alda", BLUE[:60] + RED[:4]), "off_color"),
    (("a-copy", "Alda", BLUE[10:75] + ["Alda"]), "exact_duplicate"),
])
def test_a_deck_the_benchmark_would_drop_is_dropped(tmp_path, deck, why):
    stats, ix = _build(tmp_path, [("a", "Alda", BLUE[10:75]), deck])
    assert (stats["decks"], stats["dropped"]) == (1, {why: 1})
    assert len(ix["cmd"]) == 1


def test_three_off_color_cards_and_exactly_sixty_cards_are_enough(tmp_path):
    stats, ix = _build(tmp_path, [("a", "Alda", BLUE[:57] + RED[:3])])
    assert stats["decks"] == 1 and stats["dropped"] == {}
    assert {"red-000", "red-001", "red-002"} <= _lists(ix)[0][1]


def test_a_deck_of_nothing_but_lands_is_left_out(tmp_path):
    """np.add.reduceat gives an empty deck its neighbor's first card: none may be stored."""
    scores = _scores(tmp_path / "scores.sqlite")
    con = sqlite3.connect(scores)
    con.executemany("INSERT INTO cards VALUES (?,?,?,?)",
                    [(f"land-{i}", f"Land {i}", "Land", '["U"]') for i in range(61)])
    con.commit()
    con.close()
    stats = bsd.build(scores, _decks(tmp_path / "decks.sqlite", [
        ("a", "Alda", [f"Land {i}" for i in range(61)]), ("b", "Alda", BLUE[:60])]))
    assert (stats["decks"], stats["dropped"]) == (1, {"no_nonland_card": 1})
    assert len(_lists(_read(scores))[0][1]) == 60


def test_a_name_is_read_as_the_co_occurrence_step_reads_it(tmp_path):
    """Accents, capitals, and a double-faced card named by its front face."""
    _stats, ix = _build(tmp_path, [("a", "ÁLDA", [n.upper() for n in BLUE[:61]] + ["Dive"])])
    assert _lists(ix) == [("alda", {_id(n) for n in BLUE[:61]} | {"dive-//-sea-cave"})]


def test_weights_are_the_benchmarks(tmp_path):
    """idf2 = ln(decks / decks with the card) squared; norm = root of a deck's sum of them."""
    _stats, ix = _build(tmp_path, [
        ("a", "Alda", BLUE[:60]), ("b", "Alda", BLUE[30:90]), ("r", "Rana", RED[:60])])
    at = {c: i for i, c in enumerate(ix["cards"])}
    assert ix["idf2"][at["blue-000"]] == pytest.approx(math.log(3 / 1) ** 2)
    assert ix["idf2"][at["blue-040"]] == pytest.approx(math.log(3 / 2) ** 2)
    # A card of no deck (a commander outside every list) weighs nothing.
    assert ix["idf2"][at["alda"]] == 0.0
    want = math.sqrt(30 * math.log(3) ** 2 + 30 * math.log(3 / 2) ** 2)
    assert ix["norm"][:2].tolist() == pytest.approx([want, want])


def test_the_play_rate_counts_only_decks_whose_colors_allow_the_card(tmp_path):
    """Over every deck with a known commander, also those too short to be a neighbor."""
    _stats, ix = _build(tmp_path, [
        ("a", "Alda", BLUE[:60]), ("b", "Alda", BLUE[30:90]), ("short", "Bora", BLUE[:10]),
        ("r", "Rana", RED[:60])])
    at = {c: i for i, c in enumerate(ix["cards"])}
    assert ix["rate"][at["blue-005"]] == pytest.approx(2 / 3)
    assert ix["rate"][at["blue-040"]] == pytest.approx(2 / 3)
    assert ix["rate"][at["blue-080"]] == pytest.approx(1 / 3)
    assert ix["rate"][at["red-000"]] == pytest.approx(1.0)
    assert ix["rate"][at["alda"]] == pytest.approx(2 / 3)          # leading a deck counts


def test_the_same_corpus_gives_the_same_bytes(tmp_path):
    decks = [("a", "Alda", BLUE[:60]), ("b", "Bora", BLUE[30:90]), ("r", "Rana", RED[:60])]
    (tmp_path / "1").mkdir()
    (tmp_path / "2").mkdir()
    _build(tmp_path / "1", decks)
    _build(tmp_path / "2", decks[::-1])
    one, two = (sqlite3.connect(tmp_path / d / "scores.sqlite").execute(
        "SELECT * FROM similar_deck_index ORDER BY name").fetchall() for d in "12")
    assert one == two


def test_a_run_that_fails_leaves_the_last_index_in_place(tmp_path):
    """The nightly job goes on without this step, so what is there must stay usable."""
    _stats, before = _build(tmp_path, [("a", "Alda", BLUE[:60])])
    scores = str(tmp_path / "scores.sqlite")
    empty = _decks(tmp_path / "empty.sqlite", [("x", "Alda", BLUE[:5])])
    with pytest.raises(SystemExit, match="no deck"):
        bsd.build(scores, empty)
    with pytest.raises(sqlite3.Error):
        bsd.build(scores, str(tmp_path / "not-there.sqlite"))
    assert _lists(_read(scores)) == _lists(before)


def test_a_second_run_replaces_the_first(tmp_path):
    _build(tmp_path, [("a", "Alda", BLUE[:60])])
    scores = str(tmp_path / "scores.sqlite")
    bsd.build(scores, _decks(tmp_path / "new.sqlite", [("b", "Rana", RED[:61])]))
    assert [c for c, _cards in _lists(_read(scores))] == ["rana"]


def test_more_cards_than_two_bytes_can_number_is_an_error(monkeypatch, tmp_path):
    monkeypatch.setattr(bsd, "MAX_CARDS", 50)
    with pytest.raises(SystemExit, match="50"):
        _build(tmp_path, [("a", "Alda", BLUE[:60])])
