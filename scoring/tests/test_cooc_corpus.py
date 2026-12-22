import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cooccurrence.corpus import norm, decks_from_jsonl, edhrec_from_jsonl  # noqa: E402

SAMPLE = Path(__file__).resolve().parents[2] / "data" / "decklists" / "sample.jsonl"


def test_norm_folds_accents_and_case():
    assert norm("Atraxa, Praetors' Voice") == norm("atraxa, praetors' voice")
    assert norm("Lim-Dûl") == norm("Lim-Dul")


def test_decks_from_jsonl_returns_id_sets_dropping_unknowns():
    name_to_id = {norm(n): n.lower().replace(" ", "_") for n in
                  ["Sol Ring", "Arcane Signet", "Command Tower", "Lightning Bolt",
                   "Counterspell", "Doubling Season", "Goblin Chieftain",
                   "Evolution Sage", "Swords to Plowshares", "Cultivate"]}
    decks = decks_from_jsonl(SAMPLE, name_to_id)
    assert len(decks) == 10
    assert all(isinstance(d, frozenset) for d in decks)
    assert "sol_ring" in decks[0]
    assert all(cid in set(name_to_id.values()) for d in decks for cid in d)


def test_edhrec_from_jsonl_returns_commander_card_synergy():
    name_to_id = {norm(n): n.lower().replace(" ", "_") for n in
                  ["Atraxa, Praetors' Voice", "Doubling Season", "Evolution Sage",
                   "Sol Ring", "Krenko, Mob Boss", "Goblin Chieftain", "Lightning Bolt"]}
    rows = edhrec_from_jsonl(SAMPLE, name_to_id)
    assert ("atraxa,_praetors'_voice", "doubling_season", 0.62) in rows
    assert any(c == "krenko,_mob_boss" for c, _, _ in rows)


def test_name_map_from_rows_is_what_name_to_id_map_uses(tmp_path):
    import sqlite3
    from cooccurrence.corpus import name_map_from_rows, name_to_id_map
    rows = [("id1", "Lim-Dûl's Vault"), ("id2", "Sol Ring")]
    db = tmp_path / "scores.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE cards (id TEXT, name TEXT)")
    con.executemany("INSERT INTO cards VALUES (?,?)", rows)
    con.commit()
    con.close()
    assert name_map_from_rows(rows) == {"lim-dul's vault": "id1", "sol ring": "id2"}
    assert name_to_id_map(str(db)) == name_map_from_rows(rows)


def test_name_map_resolves_a_double_faced_card_by_its_front_face():
    """Review item Q12 of 2026-12-22: a deck list often names an "A // B" card by its front
    face alone; the miner dropped those rows. The front face now resolves too."""
    from cooccurrence.corpus import name_map_from_rows
    rows = [("esika", "Esika, God of the Tree // The Prismatic Bridge"),
            ("ring", "Sol Ring")]
    m = name_map_from_rows(rows)
    assert m["esika, god of the tree // the prismatic bridge"] == "esika"
    assert m["esika, god of the tree"] == "esika"
    assert m["sol ring"] == "ring"


def test_a_front_face_key_never_overrides_a_full_name():
    """Synthetic names: if a card's full name equals another card's front face, the full
    name wins whichever row comes first; two cards with one front face keep the first."""
    from cooccurrence.corpus import name_map_from_rows
    m = name_map_from_rows([("dfc", "Alpha // Beta"), ("plain", "Alpha"),
                            ("dfc2", "Gamma // Delta"), ("dfc3", "Gamma // Epsilon")])
    assert m["alpha"] == "plain" and m["alpha // beta"] == "dfc"
    assert m["gamma"] == "dfc2"
    assert name_map_from_rows([("plain", "Alpha"), ("dfc", "Alpha // Beta")])["alpha"] == "plain"


def test_decks_from_db_keeps_front_face_rows(tmp_path):
    import sqlite3
    from cooccurrence.corpus import decks_from_db, name_map_from_rows
    db = tmp_path / "decks.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE deck_cards (deck_id TEXT, card_name TEXT)")
    con.executemany("INSERT INTO deck_cards VALUES (?,?)",
                    [("d1", "Esika, God of the Tree"), ("d1", "Sol Ring")])
    con.commit()
    con.close()
    m = name_map_from_rows([("esika", "Esika, God of the Tree // The Prismatic Bridge"),
                            ("ring", "Sol Ring")])
    assert decks_from_db(str(db), m) == [frozenset({"esika", "ring"})]
