"""Card + score store.

Loads card metadata (sample JSON now, simmander DB later) into memory for O(1)
lookups and opens the generated SQLite synergy store read-only. All public
methods are pure lookups — no scoring happens at request time.
"""

from __future__ import annotations

import json
import logging
import math
import os
from functools import lru_cache
from pathlib import Path

import psycopg2.errors


def is_wincon(card: dict) -> bool:
    """Heuristic: can this card reasonably END the game on its own?

    Catches alternate win/lose conditions, mass drain/damage finishers, and
    overrun-style team pumps with trample. Intentionally a transparent oracle-text
    heuristic — false positives lean toward "win-adjacent" engine payoffs, which is
    fine for surfacing what belongs in the Win Conditions zone.
    """
    o = (card.get("oracle_text") or "").lower()
    mana = (card.get("mana_cost") or "").lower()
    # Alternate win / lose-the-game conditions.
    if "win the game" in o or "wins the game" in o or "loses the game" in o:
        return True
    # Mass life drain — each opponent loses life.
    if "each opponent loses" in o and "life" in o:
        return True
    # Scalable damage to every opponent (finishers, not 1-damage pingers).
    if "damage to each opponent" in o and ("equal to" in o or "{x}" in mana):
        return True
    # Overrun-style: pump the whole team and give it trample / evasion.
    if ("creatures you control get +" in o or "creatures you control gain" in o) and "trample" in o:
        return True
    return False

# Complement pairs: (producer_tag, consumer_tag).
# If card A has producer_tag and card B has consumer_tag, they synergize.
# Scored bidirectionally — if the target has the consumer, find producers.
_COMPLEMENT_PAIRS: list[tuple[str, str]] = [
    # Token production → token payoffs
    ("e:create_token", "t:etb"),
    ("e:create_token", "t:token_created"),
    ("e:create_token", "t:creature_dies"),
    ("e:create_token", "t:sacrifice"),
    ("e:create_token", "t:attacks"),
    ("e:populate",     "t:etb"),
    ("e:populate",     "t:token_created"),
    # Counter production → counter payoffs
    ("e:add_counter",  "t:counter_placed"),
    ("e:proliferate",  "t:counter_placed"),
    ("c:plus1",        "e:proliferate"),
    ("c:energy",       "e:proliferate"),
    ("c:poison",       "e:proliferate"),
    # Death / graveyard
    ("e:destroy",      "t:creature_dies"),
    ("e:exile",        "t:exiled"),
    ("e:sacrifice",    "t:creature_dies"),
    ("e:sacrifice",    "t:sacrifice"),
    ("e:mill",         "t:enters_graveyard"),
    ("e:discard",      "t:enters_graveyard"),
    ("e:discard",      "t:discard"),
    # Graveyard recursion
    ("e:mill",         "e:reanimate"),
    ("e:discard",      "e:reanimate"),
    ("e:reanimate",    "t:etb"),
    # Draw
    ("e:draw",         "t:draw"),
    # Land / ramp
    ("e:ramp",         "t:landfall"),
    ("perm:land",      "t:landfall"),
    # Artifact
    ("perm:artifact",  "t:etb"),
    # Bounce / blink
    ("e:bounce",       "t:etb"),
    # Combat
    ("e:pump",         "t:combat_damage"),
    # Lifegain
    ("e:gain_life",    "t:life_gained"),
    # Damage
    ("e:damage",       "t:damage_dealt"),
    # Copy / discover trigger cast
    ("e:copy",         "t:cast_spell"),
    ("e:discover",     "t:cast_spell"),
    # Tapping
    ("e:tap",          "t:tapped"),
]

from . import brackets, config, db, similar
from .commanders import WUBRG, commander_identity, is_commander, is_partner_pair, partner_tokens

# EDHREC kill switch (docs/plans/2026-11-24-edhrec-compliance.md).
# DECKDOCTOR_EDHREC_SIGNAL=on (default) | off. When off, edhrec_metrics is not
# loaded and edhrec_for() returns {} for every commander, so every caller falls
# through to its no-EDHREC path (suggest: co-occurrence / colour-staple tier).
# Read per call, so tests can flip it; in production set it in the service env
# and restart. Unrecognised values count as "on" so a typo never changes prod.
EDHREC_SIGNAL_ENV = "DECKDOCTOR_EDHREC_SIGNAL"
_EDHREC_OFF_VALUES = {"off", "0", "false", "no", "disabled"}


def edhrec_signal_enabled() -> bool:
    """True unless DECKDOCTOR_EDHREC_SIGNAL is set to off (default: on)."""
    raw = os.environ.get(EDHREC_SIGNAL_ENV, "on")
    return raw.strip().lower() not in _EDHREC_OFF_VALUES


# Land prices + produced_mana. In production SIMMANDER_LAND_META points at the untracked
# card-data/current/land_meta.json that tools/card_update promotes (next to SIMMANDER_CARDS);
# unset, the tracked backend/data/land_meta.json is used. Read per load so a reload or a
# test sees the current value.
LAND_META_ENV = "SIMMANDER_LAND_META"
DEFAULT_LAND_META_PATH = Path(__file__).resolve().parents[1] / "data" / "land_meta.json"


def land_meta_path() -> Path:
    raw = os.environ.get(LAND_META_ENV, "").strip()
    return Path(raw) if raw else DEFAULT_LAND_META_PATH


# What the Store cannot work without, with every column its SQL reads: the staples and every
# suggestion, the typed pairs (/deck/recommend, /deck/complete, /deck/cuts, /deck/graph) and
# the pair scores (/deck/analyze). Everything else may be absent: its loader asks first.
REQUIRED_TABLES = {
    "card_cooccurrence": ("a", "b", "co_count", "lift", "jaccard", "support"),
    "card_relationships": ("a", "b", "similarity", "synergy_ab", "synergy_ba",
                           "anti_synergy", "combo", "combo_id"),
    "synergies": ("card_a", "card_b", "css", "der", "lift"),
}


class MissingTables(psycopg2.errors.UndefinedTable):
    """The database lacks tables in REQUIRED_TABLES (or columns of theirs). An
    UndefinedTable, so it is handled as the failing read it stands in for: a 503, and the
    next request builds the Store again. /health names `tables`."""

    def __init__(self, tables: list[str]):
        super().__init__("missing required tables: " + ", ".join(tables))
        self.tables = tables


# A positive, finite lift: the rows Store.cooccurrence_totals adds up (see there).
_LIFT_OK = "lift > 1 AND lift <= 1.7976931348623157e308"


class Store:
    def __init__(self, cards_path: Path):
        self._cards: dict[str, dict] = {}
        self._ier: dict[str, float] = {}
        self._tags: dict[str, list[str]] = {}
        self.scores_loaded = False
        self._require_tables()
        self._load_cards(cards_path)
        self._load_score_enrichment()
        self._load_semantics()
        self._load_name_index()
        self._load_edhrec()
        self._load_engines()
        self._load_staples()
        self._load_spellbook()
        self._load_commander_decks()
        self._load_land_meta(cards_path)
        self._load_similar_decks()

    def _require_tables(self) -> None:
        missing = sorted(t for t, columns in REQUIRED_TABLES.items()
                         if not db.has_table(t, *columns))
        if missing:
            raise MissingTables(missing)

    def _load_cards(self, path: Path) -> None:
        if not path.exists():
            return
        with path.open(encoding="utf-8") as fh:
            data = json.load(fh)
        cards = data["data"] if isinstance(data, dict) and "data" in data else data
        for c in cards:
            self._cards[c["id"]] = c

    def _load_score_enrichment(self) -> None:
        """IER and mechanic tags from the scores build's `cards` table, which may be absent
        (then scores_loaded stays False). A database error raises."""
        if not db.has_table("cards", "id", "ier", "mechanic_tags"):
            return
        rows = db.query("SELECT id, ier, mechanic_tags FROM cards")
        for cid, ier, tags in rows:
            self._ier[cid] = ier
            self._tags[cid] = json.loads(tags or "[]")
        self.scores_loaded = bool(rows)

    # ---- card access -----------------------------------------------------
    def get(self, card_id: str) -> dict | None:
        card = self._cards.get(card_id)
        if card is None:
            return None
        enriched = dict(card)
        enriched["ier"] = self._ier.get(card_id)
        enriched["mechanic_tags"] = self._tags.get(card_id, [])
        enriched["semantic_tags"] = self._flat_tags_sem.get(card_id, [])
        enriched["wincon"] = is_wincon(card)
        enriched["game_changer"] = brackets.is_game_changer(self, card_id)
        enriched["is_commander"] = is_commander(card)
        gives = commander_identity(card)
        enriched["commander_identity"] = [c for c in WUBRG if c in gives]
        seeks, fills = partner_tokens(card)
        enriched["partner_seeks"], enriched["partner_fills"] = sorted(seeks), sorted(fills)
        return enriched

    def search(self, q: str = "", colors: str = "", type_q: str = "",
               max_cmc: float | None = None, limit: int = 60,
               commander_id: str | None = None, oracle: str = "") -> list[dict]:
        """Filtered card search, ranked MOST-POPULAR first.

        Ranking: when a `commander_id` is given, by that commander's EDHREC
        inclusion rate (the cards its decks actually run), then global corpus
        deck-frequency; otherwise by global deck-frequency. So the empty-query
        default surfaces the most-played cards, contextualised to the commander.
        """
        q = q.lower().strip()
        oracle = oracle.lower().strip()
        color_set = {c.upper() for c in colors if c.strip()}
        type_q = type_q.lower().strip()
        matches: list[str] = []
        for cid, card in self._cards.items():
            if q and q not in card.get("name", "").lower():
                continue
            if oracle and oracle not in (card.get("oracle_text", "") or "").lower():
                continue
            if type_q and type_q not in card.get("type_line", "").lower():
                continue
            if max_cmc is not None and (card.get("cmc") or 0) > max_cmc:
                continue
            if color_set and not color_set.issubset(set(card.get("color_identity") or [])):
                continue
            matches.append(cid)

        edh = self.edhrec_for(commander_id) if commander_id else {}
        if edh:
            matches.sort(key=lambda cid: (
                -edh.get(cid, (0.0, 0.0))[1],          # commander inclusion rate
                -self._deck_freq.get(cid, 0),           # global popularity
                self._cards[cid].get("name", "")))
        else:
            matches.sort(key=lambda cid: (
                -self._deck_freq.get(cid, 0),
                self._cards[cid].get("name", "")))
        return [self.get(cid) for cid in matches[:limit]]  # type: ignore[misc]

    def ier(self, card_id: str) -> float | None:
        return self._ier.get(card_id)

    # ---- synergy access (O(1) indexed reads against Postgres) ------------
    def pair(self, a: str, b: str) -> dict | None:
        key = tuple(sorted((a, b)))
        row = db.query_one(
            "SELECT card_a, card_b, css, der, lift FROM synergies "
            "WHERE card_a=%s AND card_b=%s", key)
        if not row:
            return None
        return {"card_a": row[0], "card_b": row[1], "css": row[2],
                "der": row[3], "lift": bool(row[4])}

    def relationship(self, a: str, b: str) -> dict | None:
        """Return the typed relationship edge from card_relationships, or None."""
        lo, hi = sorted([a, b])
        row = db.query_one(
            "SELECT similarity, synergy_ab, synergy_ba, anti_synergy, combo, combo_id "
            "FROM card_relationships WHERE a=%s AND b=%s", (lo, hi))
        if row is None:
            return None
        sim, ab, ba, anti, combo, combo_id = row
        # Orient synergy to the caller's (a, b) order
        syn_ab, syn_ba = (ab, ba) if a == lo else (ba, ab)
        return {
            "similarity": sim,
            "synergy_ab": syn_ab,
            "synergy_ba": syn_ba,
            "anti_synergy": anti,
            "combo": bool(combo),
            "combo_id": combo_id,
        }

    def cooccurrence(self, a: str, b: str) -> dict | None:
        """Co-occurrence block from card_cooccurrence, or None."""
        lo, hi = sorted([a, b])
        row = db.query_one(
            "SELECT co_count, lift, jaccard, support FROM card_cooccurrence "
            "WHERE a=%s AND b=%s", (lo, hi))
        if row is None:
            return None
        return {"co_count": row[0], "lift": row[1], "jaccard": row[2], "support": row[3]}

    def deck_engines(self, ids: list[str]) -> dict:
        """Return engines and combos (from the in-memory index) fully contained in ids.
        An asserted row with fewer than two distinct cards (data/scores.sqlite has two:
        Persistent Petitioners, Skullclamp) is not a combo and is left out."""
        idset = set(ids)
        engines: list[dict] = []
        combos: list[dict] = []
        seen: set[str] = set()
        for cid in idset:
            for idx in self._engines_by_member.get(cid, ()):
                eng = self._engines[idx]
                if eng["engine_id"] in seen:
                    continue
                if eng["asserted"] and len(set(eng["members"])) < 2:
                    continue        # a one-card row is no combo: it protects nothing
                if set(eng["members"]) <= idset:
                    seen.add(eng["engine_id"])
                    entry = {
                        "engine_id": eng["engine_id"],
                        "members": eng["members"],
                        "kind": eng["kind"],
                        "candidate": eng["candidate"],
                    }
                    (combos if eng["asserted"] else engines).append(entry)
        return {"engines": engines, "combos": combos}

    def neighbours(self, card_id: str, limit: int = 12) -> list[dict]:
        rows = db.query(
            "SELECT card_a, card_b, css, der, lift FROM synergies "
            "WHERE card_a=%s OR card_b=%s ORDER BY der DESC LIMIT %s",
            (card_id, card_id, limit))
        return [{"card_a": r[0], "card_b": r[1], "css": r[2],
                 "der": r[3], "lift": bool(r[4])} for r in rows]

    # ---- SP5/SP4 startup loads -------------------------------------------
    def _load_name_index(self) -> None:
        """name (lowercased; full + front face of `A // B`) -> card id."""
        self._name_to_id: dict[str, str] = {}
        for cid, card in self._cards.items():
            name = (card.get("name") or "").lower()
            if not name:
                continue
            self._name_to_id.setdefault(name, cid)
            if " // " in name:
                self._name_to_id.setdefault(name.split(" // ", 1)[0], cid)

    def _load_edhrec(self) -> None:
        """commander_id -> {card_id: (synergy, inclusion)}; empty when table absent
        or when the DECKDOCTOR_EDHREC_SIGNAL kill switch is off at startup (the
        rows are then never read into memory, and /health reports 0 commanders).

        A pair page is named "A // B" by EDHREC (data/edhrec.sqlite has "Frodo,
        Adventurous Hobbit // Sam, Loyal Attendant"). When the whole name is no card
        (a double-faced card's full name is one) and both halves are two different
        cards, its rows go to `_edhrec_pairs` under both ids (see edhrec_pair)."""
        self._edhrec: dict[str, dict[str, tuple[float, float]]] = {}
        self._edhrec_pairs: dict[frozenset, dict[str, tuple[float, float]]] = {}
        if not edhrec_signal_enabled():
            return
        if not db.has_table("edhrec_metrics", "commander", "card_name", "synergy", "inclusion"):
            return
        rows = db.query(
            "SELECT commander, card_name, synergy, inclusion FROM edhrec_metrics")
        for commander, card_name, synergy, inclusion in rows:
            card_id = self._name_to_id.get((card_name or "").lower())
            if card_id is None:
                continue
            row = (synergy or 0.0, inclusion or 0.0)
            cmd_id = self._name_to_id.get((commander or "").lower())
            if cmd_id is not None:
                self._edhrec.setdefault(cmd_id, {})[card_id] = row
                continue
            pair = self._pair_key(commander)
            if pair is not None:
                self._edhrec_pairs.setdefault(pair, {})[card_id] = row

    def _pair_key(self, page_name: str | None) -> frozenset | None:
        """frozenset of the two card ids an "A // B" page name names, else None."""
        halves = (page_name or "").lower().split(" // ")
        if len(halves) != 2:
            return None
        ids = {self._name_to_id.get(h.strip()) for h in halves}
        return frozenset(ids) if None not in ids and len(ids) == 2 else None

    def _load_engines(self) -> None:
        """All engines rows in memory + inverted member -> engine indices; none when the
        table (or a column it needs) is absent."""
        self._engines: list[dict] = []
        self._engines_by_member: dict[str, list[int]] = {}
        if not db.has_table("engines", "engine_id", "members", "kind", "asserted_combo",
                            "candidate", "score"):
            return
        rows = db.query(
            "SELECT engine_id, members, kind, asserted_combo, candidate, score FROM engines")
        for engine_id, members_json, kind, asserted, candidate, score in rows:
            members = json.loads(members_json)
            idx = len(self._engines)
            self._engines.append({
                "engine_id": engine_id, "members": members, "kind": kind,
                "asserted": bool(asserted), "candidate": bool(candidate),
                "score": score or 0.0,
            })
            for m in members:
                self._engines_by_member.setdefault(m, []).append(idx)

    def _load_staples(self) -> None:
        """Per-card deck-frequency proxy (max co_count over its pairs), sorted desc.
        card_cooccurrence is required: every suggestion reads it, so its absence raises."""
        freq: dict[str, int] = {}
        for side in ("a", "b"):
            for cid, mx in db.query(
                    f"SELECT {side}, MAX(co_count) FROM card_cooccurrence GROUP BY {side}"):
                if mx and mx > freq.get(cid, 0):
                    freq[cid] = mx
        self._deck_freq = freq
        self._staples: list[tuple[str, int]] = sorted(
            freq.items(), key=lambda kv: (-kv[1], kv[0]))

    def edhrec_for(self, commander_id: str) -> dict[str, tuple[float, float]]:
        """{card_id: (synergy, inclusion)} for the commander; {} when it has no
        rows OR the EDHREC kill switch is off (checked on every call)."""
        if not edhrec_signal_enabled():
            return {}
        return self._edhrec.get(commander_id, {})

    def edhrec_pair(self, a: str, b: str) -> dict[str, tuple[float, float]]:
        """The pair page of commanders a and b, in either order; {} when there is none,
        the kill switch is off, or the Store predates pair pages."""
        if not edhrec_signal_enabled():
            return {}
        return getattr(self, "_edhrec_pairs", {}).get(frozenset((a, b)), {})

    # ---- commander popularity (corpus deck count) ------------------------
    def _load_commander_decks(self) -> None:
        """commander card_id -> number of corpus decks led by it (popularity proxy).

        corpus_decks carries one row per scraped deck with a `commander` NAME; we
        count rows per name and resolve each name to a card id via the name index.
        Absent/empty ⇒ all zero (the commander list still renders, just without a
        popularity signal). Partner/pair commanders are keyed on the single stored
        name in v1 — multi-commander attribution is a later refinement.
        """
        self._commander_decks: dict[str, int] = {}
        if not db.has_table("corpus_decks", "commander"):
            return
        rows = db.query(
            "SELECT commander, COUNT(*) FROM corpus_decks "
            "WHERE commander IS NOT NULL AND commander != '' "
            "GROUP BY commander")
        for name, count in rows:
            cid = self._name_to_id.get((name or "").lower())
            if cid is not None:  # several names (e.g. `A // B`) may map to one id
                self._commander_decks[cid] = self._commander_decks.get(cid, 0) + count

    def commander_deck_count(self, card_id: str) -> int:
        return self._commander_decks.get(card_id, 0)

    # ---- similar decks (app/similar.py) -----------------------------------
    def _load_similar_decks(self) -> None:
        """The index of real decks, if there is one. Nothing about the table itself (absent,
        other columns, contents that do not fit together) stops the Store: "Fits your deck",
        and Core without an EDHREC page, then do without. A database that fails to answer raises, as in every loader."""
        self._similar: similar.SimilarDecks | None = None
        if not similar.enabled():
            self._similar_status = "off"
        elif similar.np is None:
            self._similar_status = "numpy missing"
        elif not db.has_table(similar.TABLE, *similar.COLUMNS):
            self._similar_status = "no table"
        else:
            rows = db.query(f"SELECT name, dtype, data FROM {similar.TABLE}")
            try:
                self._similar = similar.SimilarDecks(rows)
                self._similar_status = "on"
            except ValueError as exc:
                self._similar_status = "unreadable"
                logging.getLogger("deckdoctor").warning(
                    "%s cannot be used (%s): no similar decks", similar.TABLE, exc)

    def similar_decks(self) -> similar.SimilarDecks | None:
        """The index, or None when there is none or the switch is off (read on every call;
        switched on again, an index that was never loaded needs a reload)."""
        return self._similar if similar.enabled() else None

    def similar_status(self) -> dict:
        """For /health: {optional: True, status, decks}. Status is "on", "off" (the switch),
        "no table", "unreadable" or "numpy missing"; only "on" uses similar decks."""
        index = self.similar_decks()
        return {"optional": True, "decks": len(index) if index else 0,
                "status": self._similar_status if similar.enabled() else "off"}

    # ---- SP12: land meta (prices + produced_mana) -------------------------
    def _load_land_meta(self, cards_path: Path) -> None:
        """Load land_meta.json (see land_meta_path()) into memory.

        Maps card id -> {"name": str, "produced_mana": list[str], "usd": float|None}.
        Missing file ⇒ empty dict (engine degrades gracefully — lands are still
        recommended, just without price filtering).
        """
        self.land_meta: dict[str, dict] = {}
        meta_path = land_meta_path()
        if not meta_path.exists():
            return
        with meta_path.open(encoding="utf-8") as fh:
            self.land_meta = json.load(fh)
        print(f"land_meta: {len(self.land_meta)} entries loaded")

    def commanders(self, q: str = "", colors: str = "", sort: str = "popularity",
                   limit: int = 0, partner_for: str = "") -> list[dict]:
        """Cards that may lead a deck (app/commanders.is_commander), with `deck_count`.
        With `partner_for` (a card id): the cards that may stand beside that commander
        instead (commanders.is_partner_pair), Backgrounds included.

        q = case-insensitive name substring; colors = WUBRG subset the colors the
        commander gives its zone must contain (commanders.commander_identity: all five
        for Faceless One); sort = popularity (deck_count desc) | name |
        ier (efficiency desc). limit<=0 ⇒ no cap. Name is the stable tiebreak.
        """
        q = q.lower().strip()
        color_set = {c.upper() for c in colors if c.strip()}
        lead = self._cards.get(partner_for)
        out: list[dict] = []
        for cid, card in self._cards.items():
            if not (is_partner_pair(card, lead) if partner_for else is_commander(card)):
                continue
            if q and q not in (card.get("name") or "").lower():
                continue
            if color_set and not color_set.issubset(commander_identity(card)):
                continue
            enriched = self.get(cid)
            if not enriched:
                continue
            enriched["deck_count"] = self._commander_decks.get(cid, 0)
            out.append(enriched)
        if sort == "name":
            out.sort(key=lambda c: c.get("name", ""))
        elif sort == "ier":
            out.sort(key=lambda c: (-(c.get("ier") or 0.0), c.get("name", "")))
        else:  # popularity (default)
            out.sort(key=lambda c: (-c["deck_count"], c.get("name", "")))
        return out[:limit] if limit and limit > 0 else out

    # ---- SP7: Commander Spellbook combos (roadmap §7.3) -------------------
    def _load_spellbook(self) -> None:
        """Load the spellbook combos into memory; resolve card names to ids.

        Combos with any unresolvable member are skipped (counted + logged once).
        Empty tables ⇒ both structures stay empty (engine degrades, never breaks).

        Each combo also carries what app/brackets.py needs to judge it:
          templates       names of template slots still to be filled, one entry per piece
                          (a combo with any is never "complete" on named cards alone)
          commander_only  member ids that must be the commander
          extra_copies    named copies beyond one of each card
        `spellbook_templates_known` is True exactly when combos.template_count exists. On
        tables that predate the template import it is False: then `templates` is empty
        because it is UNKNOWN, not because the combo needs none, and callers must say so.
        A combo counted with template slots but without template rows gets that many
        "unnamed template slot" entries, so it is never taken for complete.

        The queries are picked by the columns that exist (db.has_column): production's
        tables are older than this code. A database error raises.
        """
        self._spellbook: list[dict] = []
        self._spellbook_by_member: dict[str, list[int]] = {}
        self.spellbook_templates_known = False
        if not (db.has_column("combos", "combo_id") and db.has_column("combo_cards", "card_name")):
            print("spellbook: no combo tables, 0 combos loaded")
            return
        self.spellbook_templates_known = db.has_column("combos", "template_count")
        combos = db.query(
            "SELECT combo_id, identity, popularity, bracket_tag, description, mana_needed, "
            "produces, " + ("template_count" if self.spellbook_templates_known else "0")
            + " FROM combos")
        members_by_combo: dict[str, list[tuple]] = {}
        must = "must_be_commander" if db.has_column("combo_cards", "must_be_commander") else "0"
        qty = "quantity" if db.has_column("combo_cards", "quantity") else "1"
        for combo_id, card_name, must_be_commander, quantity in db.query(
                f"SELECT combo_id, card_name, {must}, {qty} FROM combo_cards"):
            members_by_combo.setdefault(combo_id, []).append(
                (card_name, bool(must_be_commander), int(quantity or 1)))
        templates_by_combo: dict[str, list[str]] = {}
        if self.spellbook_templates_known and db.has_column("combo_templates", "template_name"):
            t_qty = "quantity" if db.has_column("combo_templates", "quantity") else "1"
            for combo_id, template_name, quantity in db.query(
                    f"SELECT combo_id, template_name, {t_qty} FROM combo_templates"):
                templates_by_combo.setdefault(combo_id, []).extend(
                    [template_name] * max(1, int(quantity or 1)))

        skipped = 0
        for (combo_id, identity, popularity, bracket_tag, description, mana_needed,
             produces, template_count) in combos:
            rows = members_by_combo.get(combo_id, [])
            member_ids = [self._name_to_id.get((n or "").lower()) for n, _, _ in rows]
            if not member_ids or any(m is None for m in member_ids):
                skipped += 1
                continue
            idx = len(self._spellbook)
            self._spellbook.append({
                "combo_id": combo_id,
                "members": member_ids,
                "identity": identity or "",
                "popularity": popularity,
                "bracket_tag": bracket_tag or "",
                "description": description or "",
                "produces": json.loads(produces or "[]"),
                "mana_needed": mana_needed or "",
                "templates": (templates_by_combo.get(combo_id)
                              or ["unnamed template slot"] * int(template_count or 0)),
                "commander_only": [m for m, (_, cmd_only, _) in zip(member_ids, rows)
                                   if cmd_only],
                "extra_copies": sum(q - 1 for _, _, q in rows if q > 1),
            })
            for m in member_ids:
                self._spellbook_by_member.setdefault(m, []).append(idx)
        print(f"spellbook: {len(self._spellbook)} combos loaded, "
              f"{skipped} skipped (unresolved cards)")

    def spellbook_with(self, card_id: str) -> list[dict]:
        """Combos containing card_id, popularity DESC (None last)."""
        combos = [self._spellbook[i] for i in self._spellbook_by_member.get(card_id, ())]
        combos.sort(key=lambda c: (c["popularity"] is None, -(c["popularity"] or 0),
                                   c["combo_id"]))
        return combos

    def deck_spellbook(self, ids: list[str], near_ok=None, commander_ids=None) -> dict:
        """{"complete": [combo], "near": [{"combo":…, "missing": card_id}],
        "needs_template": [combo], "templates_known": bool}.

        Each combo with a member in `ids` (which must include the commanders) is judged
        by app/brackets.combo_status:
          complete        every named card is in and nothing else is needed
          near            one named card is missing; the combo's own `templates` say
                          what else it needs
          needs_template  every named card is in, but a template slot (or a further
                          copy of a card) is still needed: never complete
        `commander_ids` is the command zone: a combo whose must-be-commander card is not
        there is left out. None means the command zone is unknown (older callers), and
        that check is skipped. `templates_known` is False when the tables predate
        template slots: then no combo lists any, and callers must say they are unknown.
        Each list popularity DESC; near and needs_template capped at 50.
        `near_ok(missing_card_id) -> bool` (optional) drops near combos whose missing
        piece the deck can't legally add (off-identity / banned) BEFORE the cap.
        """
        idset = set(ids)
        commanders = None if commander_ids is None else set(commander_ids)
        seen: set[str] = set()
        complete: list[dict] = []
        near: list[tuple[dict, str]] = []
        needs: list[dict] = []
        for cid in idset:
            for i in self._spellbook_by_member.get(cid, ()):
                combo = self._spellbook[i]
                if combo["combo_id"] in seen:
                    continue
                seen.add(combo["combo_id"])
                judged = combo
                if commanders is None and combo.get("commander_only"):
                    judged = {**combo, "commander_only": []}      # zone unknown: unchecked
                status = brackets.combo_status(judged, idset, commanders or ())
                if status["state"] == "complete":
                    complete.append(combo)
                elif status["state"] == "needs_template":
                    needs.append(combo)
                elif status["state"] == "one_short" and (
                        near_ok is None or near_ok(status["missing"][0])):
                    near.append((combo, status["missing"][0]))

        def _pop(c: dict) -> tuple:
            return (c["popularity"] is None, -(c["popularity"] or 0), c["combo_id"])

        complete.sort(key=_pop)
        near.sort(key=lambda t: _pop(t[0]))
        needs.sort(key=_pop)
        return {
            "complete": complete,
            "near": [{"combo": c, "missing": m} for c, m in near[:50]],
            "needs_template": needs[:50],
            "templates_known": bool(getattr(self, "spellbook_templates_known", False)),
        }

    def staple_score(self, card_id: str) -> float:
        """0..1 corpus popularity, independent of EDHREC: the card's deck-frequency
        proxy (max co_count) over the most-played card's. Sol Ring ~1, filler ~0."""
        top = self._staples[0][1] if self._staples else 0
        return min(1.0, self._deck_freq.get(card_id, 0) / top) if top else 0.0

    def staples_for_colors(self, color_identity: set[str], limit: int = 50,
                           exclude: set[str] | None = None,
                           keep=None) -> list[tuple[str, int]]:
        """Top deck-frequency cards whose color identity fits, basics excluded. `keep`
        (card -> bool) filters before `limit` counts, so a filter never shortens the list
        while there are cards left."""
        exclude = exclude or set()
        out: list[tuple[str, int]] = []
        for cid, fq in self._staples:
            if cid in exclude:
                continue
            card = self._cards.get(cid)
            if card is None:
                continue
            if "Basic" in (card.get("type_line") or ""):
                continue
            if not set(card.get("color_identity") or []) <= color_identity:
                continue
            if keep is not None and not keep(card):
                continue
            out.append((cid, fq))
            if len(out) >= limit:
                break
        return out

    # ---- SP5/SP4 neighbor reads (indexed, O(neighbors)) -------------------
    def cooccurrence_neighbors(self, card_id: str, limit: int = 30) -> list[tuple[str, float, float]]:
        """[(other_id, lift, jaccard)] ordered by lift desc."""
        rows = db.query(
            "SELECT b, lift, jaccard FROM card_cooccurrence WHERE a=%s "
            "ORDER BY lift DESC LIMIT %s", (card_id, limit))
        rows += db.query(
            "SELECT a, lift, jaccard FROM card_cooccurrence WHERE b=%s "
            "ORDER BY lift DESC LIMIT %s", (card_id, limit))
        rows.sort(key=lambda r: -(r[1] or 0.0))
        return [(r[0], r[1] or 0.0, r[2] or 0.0) for r in rows[:limit]]

    def cooccurrence_totals(self, card_ids, lift_k: float,
                            cap: float) -> dict[str, tuple[float, int]]:
        """{other_id: (sum, hits)} over EVERY stored pair of `other` with a card of
        `card_ids` whose lift is above 1: sum of min(1 - exp(-lift_k * (lift - 1)), cap),
        hits = how many of `card_ids` it is paired with. One query for the whole deck.
        `lift_k` and `cap` are suggest.LIFT_K and suggest.LIFT_NORM_CAP (suggest imports
        this module, so the caller passes them). A card of `card_ids` that pairs with
        another one appears too; empty or unknown ids give {}.

        Written as k * (1 - lift), not -k * (lift - 1): psycopg2 pastes a parameter in as
        text, and a minus sign before a negative one would start an SQL comment. The
        exponent is floored at -700 because Postgres RAISES on exp() underflow (below
        about -745; the eval's production-size table has lifts up to about 4,750), and
        that error would fail the request. The floor changes no value: any exponent
        below ln(1 - cap), about -13.8, already gives the cap, in SQL as in Python.

        A lift that is not a finite number adds nothing, as in suggest.lift_to_norm: in
        Postgres 'NaN' is above every number, so `lift > 1` alone would let it through
        and LEAST would turn it into the cap. `lift <= <largest double>` keeps NaN and
        infinity out on Postgres and on the eval's SQLite (which stores NaN as NULL)."""
        ids = sorted({c for c in card_ids if c})
        if not ids:
            return {}
        rows = db.query(
            "SELECT other, SUM(LEAST(1 - EXP(GREATEST(%s * (1 - lift), -700)), %s)), "
            "COUNT(*) FROM ("
            f"SELECT b AS other, lift FROM card_cooccurrence WHERE a = ANY(%s) AND {_LIFT_OK} "
            "UNION ALL "
            f"SELECT a AS other, lift FROM card_cooccurrence WHERE b = ANY(%s) AND {_LIFT_OK}"
            ") AS pairs GROUP BY other",
            (float(lift_k), float(cap), ids, ids))
        return {other: (float(total), int(hits)) for other, total, hits in rows}

    def synergy_neighbors(self, card_id: str, limit: int = 30) -> list[tuple[str, float]]:
        """[(other_id, max(synergy_ab, synergy_ba))] ordered desc."""
        rows = db.query(
            "SELECT b, synergy_ab, synergy_ba FROM card_relationships WHERE a=%s "
            "ORDER BY synergy_ab DESC LIMIT %s", (card_id, limit))
        rows += db.query(
            "SELECT a, synergy_ab, synergy_ba FROM card_relationships WHERE b=%s "
            "ORDER BY synergy_ba DESC LIMIT %s", (card_id, limit))
        best: dict[str, float] = {}
        for other, ab, ba in rows:
            v = max(ab or 0.0, ba or 0.0)
            if v > best.get(other, -1.0):
                best[other] = v
        return sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]

    def similarity_neighbors(self, card_id: str, limit: int = 30) -> list[tuple[str, float]]:
        """[(other_id, similarity)] ordered desc (per-card rows fetched via index, sorted here)."""
        rows = db.query(
            "SELECT b, similarity FROM card_relationships WHERE a=%s AND similarity > 0",
            (card_id,))
        rows += db.query(
            "SELECT a, similarity FROM card_relationships WHERE b=%s AND similarity > 0",
            (card_id,))
        rows.sort(key=lambda r: (-(r[1] or 0.0), r[0]))
        return [(r[0], r[1] or 0.0) for r in rows[:limit]]

    def engines_with(self, card_id: str) -> list[dict]:
        """Engines/combos containing card_id, asserted first then score desc."""
        engines = [self._engines[i] for i in self._engines_by_member.get(card_id, ())]
        engines.sort(key=lambda e: (not e["asserted"], -e["score"], e["engine_id"]))
        return engines

    # ---- semantic tag access -----------------------------------------------
    def _load_semantics(self) -> None:
        """Load per-ability and flat semantic tags from Postgres. Each of the three tables
        may be absent (then its part stays empty); a database error raises."""
        self._ability_tags: dict[str, list[list[str]]] = {}  # card_id -> [[tags per ability]]
        self._flat_tags_sem: dict[str, list[str]] = {}        # card_id -> flat union
        self._tag_inverted: dict[str, list[str]] = {}         # tag -> [card_ids]
        self._idf: dict[str, float] = {}                      # tag -> IDF weight
        # ability tags
        if db.has_table("card_ability_tags", "card_id", "ability_idx", "tags"):
            for card_id, _, tags_json in db.query(
                    "SELECT card_id, ability_idx, tags FROM card_ability_tags "
                    "ORDER BY card_id, ability_idx"):
                self._ability_tags.setdefault(card_id, []).append(json.loads(tags_json))
        # flat tags
        if db.has_table("card_flat_tags", "card_id", "tags"):
            for card_id, tags_json in db.query("SELECT card_id, tags FROM card_flat_tags"):
                self._flat_tags_sem[card_id] = json.loads(tags_json)
        # inverted index
        if db.has_table("tag_inverted_index", "tag", "card_ids"):
            for tag, ids_json in db.query("SELECT tag, card_ids FROM tag_inverted_index"):
                self._tag_inverted[tag] = json.loads(ids_json)
        # IDF weights: log(N / df)
        N = max(len(self._flat_tags_sem), 1)
        for tag, ids in self._tag_inverted.items():
            self._idf[tag] = math.log(N / max(len(ids), 1))

    def card_semantics(self, card_id: str) -> dict:
        """Return {flat_tags, ability_tags} for a card."""
        return {
            "flat_tags": self._flat_tags_sem.get(card_id, []),
            "ability_tags": self._ability_tags.get(card_id, []),
        }

    def search_by_semantics_mixed(
        self,
        linked_tags: list[str],
        flat_tags: list[str],
        limit: int = 50,
    ) -> list[dict]:
        """
        linked_tags: must all co-appear on at least one ability line.
        flat_tags: must each appear anywhere on the card.
        Returns the intersection, sorted by IER.
        """
        # Start with the most restrictive set (linked), then filter
        if linked_tags:
            tag_set = set(linked_tags)
            linked_ids = set()
            for card_id, ability_list in self._ability_tags.items():
                for ability_tags in ability_list:
                    if tag_set.issubset(set(ability_tags)):
                        linked_ids.add(card_id)
                        break
        else:
            linked_ids = set(self._flat_tags_sem.keys())

        # Filter for flat tags
        if flat_tags:
            flat_sets = [set(self._tag_inverted.get(t, [])) for t in flat_tags]
            flat_ids = flat_sets[0]
            for s in flat_sets[1:]:
                flat_ids &= s
            candidate_ids = linked_ids & flat_ids
        else:
            candidate_ids = linked_ids

        out = []
        for cid in list(candidate_ids)[:limit * 2]:
            card = self.get(cid)
            if card:
                out.append(card)
        out.sort(key=lambda c: c.get("ier") or 0, reverse=True)
        return out[:limit]

    def search_by_semantics(
        self, tags: list[str], linked: bool = False, limit: int = 50
    ) -> list[dict]:
        """
        Find cards that have all of `tags`.

        linked=False: each tag can appear anywhere on the card (flat union).
        linked=True: all tags must co-appear on at least ONE ability line.
        """
        if not tags:
            return []

        if not linked:
            # intersect per-tag candidate sets
            candidate_sets = [
                set(self._tag_inverted.get(t, [])) for t in tags
            ]
            ids = candidate_sets[0]
            for s in candidate_sets[1:]:
                ids &= s
        else:
            # find cards where at least one ability contains ALL requested tags
            tag_set = set(tags)
            ids = set()
            for card_id, ability_list in self._ability_tags.items():
                for ability_tags in ability_list:
                    if tag_set.issubset(set(ability_tags)):
                        ids.add(card_id)
                        break

        out = []
        for cid in list(ids)[:limit]:
            card = self.get(cid)
            if card:
                out.append(card)
        # Sort by IER descending
        out.sort(key=lambda c: c.get("ier") or 0, reverse=True)
        return out

    def similar_cards(self, card_id: str, limit: int = 20) -> list[dict]:
        """TF-IDF cosine similarity on flat semantic tags."""
        target_tags = set(self._flat_tags_sem.get(card_id, []))
        if not target_tags:
            return []
        target_vec = {t: self._idf.get(t, 0.0) for t in target_tags}
        target_norm = math.sqrt(sum(v * v for v in target_vec.values()))
        if target_norm == 0:
            return []
        candidates: set[str] = set()
        for t in target_tags:
            candidates.update(self._tag_inverted.get(t, []))
        candidates.discard(card_id)
        scores: list[tuple[float, str]] = []
        for cid in candidates:
            cand_tags = set(self._flat_tags_sem.get(cid, []))
            shared = target_tags & cand_tags
            dot = sum(target_vec[t] * self._idf.get(t, 0.0) for t in shared)
            cand_norm = math.sqrt(sum(self._idf.get(t, 0.0) ** 2 for t in cand_tags))
            if cand_norm == 0:
                continue
            scores.append((dot / (target_norm * cand_norm), cid))
        scores.sort(reverse=True)
        out: list[dict] = []
        for _, cid in scores[:limit * 2]:
            card = self.get(cid)
            if card:
                out.append(card)
            if len(out) >= limit:
                break
        return out

    def combo_cards(self, card_id: str, limit: int = 20) -> list[dict]:
        """Semantic complement score: find cards whose tags pair with this card's tags."""
        target_tags = set(self._flat_tags_sem.get(card_id, []))
        if not target_tags:
            return []
        scores: dict[str, float] = {}
        for prod_tag, cons_tag in _COMPLEMENT_PAIRS:
            weight = self._idf.get(prod_tag, 0.0) + self._idf.get(cons_tag, 0.0)
            if prod_tag in target_tags:
                for cid in self._tag_inverted.get(cons_tag, []):
                    if cid != card_id:
                        scores[cid] = scores.get(cid, 0.0) + weight
            if cons_tag in target_tags:
                for cid in self._tag_inverted.get(prod_tag, []):
                    if cid != card_id:
                        scores[cid] = scores.get(cid, 0.0) + weight
        top = sorted(scores.items(), key=lambda x: -x[1])
        out: list[dict] = []
        for cid, _ in top:
            card = self.get(cid)
            if card:
                out.append(card)
            if len(out) >= limit:
                break
        return out

    def oracle_search(self, pattern: str, limit: int = 50) -> list[dict]:
        """Full-text substring search across oracle_text, case-insensitive."""
        pat = pattern.lower()
        out: list[dict] = []
        for cid, card in self._cards.items():
            if pat in (card.get("oracle_text") or "").lower():
                out.append(self.get(cid))  # type: ignore[arg-type]
                if len(out) >= limit:
                    break
        return out

    def synergies_among(self, ids: list[str], limit: int = 20) -> list[dict]:
        """Top synergy edges whose both endpoints are in the deck."""
        idset = set(ids)
        edges: list[dict] = []
        for cid in ids:
            for edge in self.neighbours(cid, limit=50):
                other = edge["card_b"] if edge["card_a"] == cid else edge["card_a"]
                if other in idset:
                    edges.append(edge)
        # dedupe by sorted pair
        seen = set()
        uniq = []
        for e in sorted(edges, key=lambda x: x["der"], reverse=True):
            k = tuple(sorted((e["card_a"], e["card_b"])))
            if k in seen:
                continue
            seen.add(k)
            uniq.append(e)
        return uniq[:limit]


@lru_cache(maxsize=1)
def get_store() -> Store:
    return Store(config.CARDS_PATH)
