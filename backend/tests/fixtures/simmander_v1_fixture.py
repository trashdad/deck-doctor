"""Tiny hand-checked dataset for the /v1/simmander tests.

Lives in its OWN Postgres schema (v1sim_fx) of the *_test database, so the real
public tables other tests read are never touched; dropped again at teardown.
Tables follow the shared collector<->API contract (new corpus/EDHREC columns
included). Card data is a synthetic CardIndex, not cards.json.

Corpus (9 decks; `commander` is the ONE stored name, cards include commanders):
  k1 Krenko, Mob Boss    : Krenko, Sol Ring, Goblin Matron, Mountain   2026-11-01 updated
  k2 Krenko, Mob Boss    : Krenko, Sol Ring, Goblin Matron             2026-10-01 created
  k3 krenko, mob boss    : Krenko, Lightning Bolt                      (no date)
  t1 Thrasios, Triton Hero: Thrasios, tymna the weaver (lower case), Sol Ring, Counterspell
  t2 Tymna the Weaver     : Tymna the Weaver, Thrasios, Sol Ring
  t3 Thrasios, Triton Hero: Thrasios, Counterspell
  a1 Archangel Avacyn     : Archangel Avacyn + its full DFC name (2 spellings), Sol Ring
  u1 Totally Unknown Cmdr : Totally Unknown Cmdr, Mystery Card, Sol Ring
  e1 ''                   : Sol Ring, Lightning Bolt
Baseline (decks containing): Sol Ring 7, Lightning Bolt 2, Goblin Matron 2, Counterspell 2,
  Mountain 1 — of 9 decks.
"""

from __future__ import annotations

from app import db
from app.v1_simmander.cardindex import CardIndex

SCHEMA = "v1sim_fx"


def oid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


CARDS = [
    {"name": "Krenko, Mob Boss", "oracle_id": oid(1), "color_identity": ["R"], "cmc": 4,
     "type_line": "Legendary Creature — Goblin Warrior", "keywords": [], "oracle_text": ""},
    {"name": "Sol Ring", "oracle_id": oid(2), "color_identity": [], "cmc": 1,
     "type_line": "Artifact", "keywords": [], "oracle_text": "{T}: Add {C}{C}."},
    {"name": "Goblin Matron", "oracle_id": oid(3), "color_identity": ["R"], "cmc": 3,
     "type_line": "Creature — Goblin", "keywords": [], "oracle_text": ""},
    {"name": "Lightning Bolt", "oracle_id": oid(4), "color_identity": ["R"], "cmc": 1,
     "type_line": "Instant", "keywords": [], "oracle_text": ""},
    {"name": "Counterspell", "oracle_id": oid(5), "color_identity": ["U"], "cmc": 2,
     "type_line": "Instant", "keywords": [], "oracle_text": ""},
    {"name": "Mountain", "oracle_id": oid(6), "color_identity": ["R"], "cmc": 0,
     "type_line": "Basic Land — Mountain", "keywords": [], "oracle_text": ""},
    {"name": "Thrasios, Triton Hero", "oracle_id": oid(7), "color_identity": ["G", "U"], "cmc": 2,
     "type_line": "Legendary Creature — Merfolk Wizard", "keywords": ["Partner"],
     "oracle_text": "Partner"},
    {"name": "Tymna the Weaver", "oracle_id": oid(8), "color_identity": ["W", "B"], "cmc": 3,
     "type_line": "Legendary Creature — Human Cleric", "keywords": ["Partner", "Lifelink"],
     "oracle_text": "Lifelink\nPartner"},
    {"name": "Alisaie Leveilleur", "oracle_id": oid(9), "color_identity": ["R"], "cmc": 2,
     "type_line": "Legendary Creature — Elf Wizard",
     "keywords": ["Partner with", "Partner", "First strike"],
     "oracle_text": "Partner with Alphinaud Leveilleur (When this creature enters...)\nFirst strike"},
    {"name": "Alphinaud Leveilleur", "oracle_id": oid(10), "color_identity": ["U"], "cmc": 4,
     "type_line": "Legendary Creature — Elf Wizard", "keywords": ["Partner with", "Partner"],
     "oracle_text": "Partner with Alisaie Leveilleur (When this creature enters...)"},
    {"name": "Archangel Avacyn // Avacyn, the Purifier", "oracle_id": oid(11),
     "color_identity": ["R", "W"], "cmc": 5,
     "type_line": "Legendary Creature — Angel // Legendary Creature — Angel",
     "keywords": ["Flash", "Flying"], "oracle_text": ""},
    {"name": "Relentless Rats", "oracle_id": oid(12), "color_identity": ["B"], "cmc": 3,
     "type_line": "Creature — Rat", "keywords": [],
     "oracle_text": "A deck can have any number of cards named Relentless Rats."},
    {"name": "Seven Dwarves", "oracle_id": oid(13), "color_identity": ["R"], "cmc": 2,
     "type_line": "Creature — Dwarf", "keywords": [],
     "oracle_text": "Seven Dwarves gets +1/+1 for each other creature named Seven Dwarves you "
                    "control.\nA deck can have up to seven cards named Seven Dwarves."},
    {"name": "Nazgûl", "oracle_id": oid(14), "color_identity": ["B"], "cmc": 3,
     "type_line": "Creature — Wraith Knight", "keywords": ["Deathtouch"],
     "oracle_text": "Deathtouch\nA deck can have up to nine cards named Nazgûl."},
]

CK, CT, CY, CA = "Krenko, Mob Boss", "Thrasios, Triton Hero", "Tymna the Weaver", "Archangel Avacyn"
DECKS = [  # deck_id, source, commander, date, kind, fetched, companion, cards
    ("k1", "moxfield", CK, "2026-11-01", "updated", "2026-11-26T10:00:00Z", None,
     [CK, "Sol Ring", "Goblin Matron", "Mountain"]),
    ("k2", "archidekt", CK, "2026-10-01", "created", "2026-11-26T10:00:00Z", None,
     [CK, "Sol Ring", "Goblin Matron"]),
    ("k3", "moxfield", "krenko, mob boss", None, None, None, None, [CK, "Lightning Bolt"]),
    ("t1", "moxfield", CT, "2026-09-01", "updated", None, "Lurrus of the Dream-Den",
     [CT, "tymna the weaver", "Sol Ring", "Counterspell"]),        # lower-case spelling
    ("t2", "moxfield", CY, "2026-09-02", "updated", None, None, [CY, CT, "Sol Ring"]),
    ("t3", "archidekt", CT, None, None, None, None, [CT, "Counterspell"]),
    ("a1", "moxfield", CA, "2026-08-01", "estimated_id", None, None,
     [CA, "Archangel Avacyn // Avacyn, the Purifier", "Sol Ring"]),  # two spellings, 1 card
    ("u1", "moxfield", "Totally Unknown Cmdr", None, None, None, None,
     ["Totally Unknown Cmdr", "Mystery Card", "Sol Ring"]),
    ("e1", "moxfield", "", None, None, None, None, ["Sol Ring", "Lightning Bolt"]),
]

EDHREC_METRICS = [  # commander, card, synergy, inclusion, category, lift, num, potential, trend
    (CK, "Goblin Matron", 0.5, 0.8, "High Synergy Cards", 1.2, 800, 1000, 0.3),
    (CK, "Siege-Gang Commander", 0.4, 0.6, "Creatures", 1.1, 600, 1000, None),
    ("Alisaie Leveilleur", "Sol Ring", 0.0, 0.9, "Top Cards", 1.0, 90, 100, None),
]
EDHREC_CARD_STATS = [  # card, num_decks, rank, salt, salt_rank, fetched_at
    ("Sol Ring", 1000, 1, 0.5, None, "2026-11-21T08:00:00Z"),
    ("Lightning Bolt", 500, 9, 0.3, None, "2026-11-21T08:00:00Z"),
    ("Counterspell", 400, 12, 1.2, 50, "2026-11-21T08:00:00Z"),
]
EDHREC_COMMANDER_STATS = [(CK, 12000, 5, 1.1, "2026-11-20T08:00:00Z")]
COMBOS = [  # combo_id, identity, popularity, produces, members
    ("fxA", "R", 100, '["Infinite mana"]', ["Sol Ring", "Lightning Bolt"]),
    ("fxB", "U", None, '["Infinite draw"]', ["Sol Ring", "Counterspell"]),
]


def card_index() -> CardIndex:
    return CardIndex(CARDS)


def seed() -> None:
    from tests.conftest import assert_safe_destructive_db
    assert_safe_destructive_db()
    with db.cursor(commit=True) as cur:
        cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        cur.execute(f"CREATE SCHEMA {SCHEMA}")
        s = SCHEMA
        cur.execute(f"CREATE TABLE {s}.corpus_decks (deck_id TEXT, source TEXT, commander TEXT, "
                    "deck_date TEXT, deck_date_kind TEXT, deck_fetched_at TEXT, deck_companion TEXT)")
        cur.execute(f"CREATE TABLE {s}.corpus_deck_cards (deck_id TEXT, card_name TEXT)")
        cur.execute(f"CREATE TABLE {s}.corpus_meta (key TEXT PRIMARY KEY, value TEXT)")
        cur.execute(f"CREATE TABLE {s}.edhrec_metrics (commander TEXT, card_name TEXT, "
                    "synergy DOUBLE PRECISION, inclusion DOUBLE PRECISION, category TEXT, "
                    "lift DOUBLE PRECISION, num_decks BIGINT, potential_decks BIGINT, "
                    "trend_zscore DOUBLE PRECISION)")
        cur.execute(f"CREATE TABLE {s}.edhrec_card_stats (card_name TEXT, num_decks BIGINT, "
                    "rank BIGINT, salt DOUBLE PRECISION, salt_rank BIGINT, fetched_at TEXT)")
        cur.execute(f"CREATE TABLE {s}.edhrec_commander_stats (commander TEXT, num_decks BIGINT, "
                    "rank BIGINT, salt DOUBLE PRECISION, fetched_at TEXT)")
        cur.execute(f"CREATE TABLE {s}.edhrec_meta (key TEXT PRIMARY KEY, value TEXT)")
        cur.execute(f"CREATE TABLE {s}.combos (combo_id TEXT, identity TEXT, popularity BIGINT, "
                    "bracket_tag TEXT, description TEXT, mana_needed TEXT, produces TEXT)")
        cur.execute(f"CREATE TABLE {s}.combo_cards (combo_id TEXT, card_name TEXT)")
        for d in DECKS:
            cur.execute(f"INSERT INTO {s}.corpus_decks VALUES (%s,%s,%s,%s,%s,%s,%s)", d[:7])
            cur.executemany(f"INSERT INTO {s}.corpus_deck_cards VALUES (%s,%s)",
                            [(d[0], c) for c in d[7]])
        cur.executemany(f"INSERT INTO {s}.corpus_meta VALUES (%s,%s)", [
            ("loaded_at", "2026-11-27T05:00:00Z"), ("newest_deck_date", "2026-11-01"),
            ("deck_count", "9")])
        cur.executemany(f"INSERT INTO {s}.edhrec_metrics VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        EDHREC_METRICS)
        cur.executemany(f"INSERT INTO {s}.edhrec_card_stats VALUES (%s,%s,%s,%s,%s,%s)",
                        EDHREC_CARD_STATS)
        cur.executemany(f"INSERT INTO {s}.edhrec_commander_stats VALUES (%s,%s,%s,%s,%s)",
                        EDHREC_COMMANDER_STATS)
        cur.executemany(f"INSERT INTO {s}.edhrec_meta VALUES (%s,%s)", [
            ("loaded_at", "2026-11-20T09:00:00Z"), ("salt_list_fetched_at", "2026-11-21T08:00:00Z")])
        for cid, ident, pop, produces, members in COMBOS:
            cur.execute(f"INSERT INTO {s}.combos VALUES (%s,%s,%s,%s,%s,%s,%s)",
                        (cid, ident, pop, "", f"{cid} desc", "", produces))
            cur.executemany(f"INSERT INTO {s}.combo_cards VALUES (%s,%s)",
                            [(cid, m) for m in members])


def drop() -> None:
    from tests.conftest import assert_safe_destructive_db
    assert_safe_destructive_db()
    with db.cursor(commit=True) as cur:
        cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
