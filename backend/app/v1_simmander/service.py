"""Payload builders for /v1/simmander — pure serving over Postgres + local files.

Nothing in this module collects data or opens a network connection: it reads the
tables tools/load_to_postgres.py mirrored (corpus_*, edhrec_*, combos) through a
read-only Repo, data/cards.json (via CardIndex), data/precons/precons.json and the
files the weekly export job pre-built (commander-similar.json). Formulas: stats.py.

EDHREC-derived values only ever appear under an `edhrec` sub-object, and only when
the caller asked (include=edhrec) and DECKDOCTOR_SERVE_EDHREC is not off.
"""

from __future__ import annotations

import datetime as _dt
import json
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from . import settings
from .cardindex import CardIndex, is_basic_land, singleton_exact
from .repo import Repo
from .stats import corpus_synergy, deck_summary

SCHEMA_VERSION = 1
SRC_CORPUS = ("Deck Doctor corpus: public Commander decklists collected and stored by Deck "
              "Doctor; deck_count / decks_with_card / corpus_* / summary fields are computed "
              "from it.")
SRC_CARDS = "Card names and oracle_id: Scryfall oracle data (Deck Doctor cards.json)."
SRC_EDHREC = "edhrec.* fields: statistics derived from EDHREC (edhrec.com)."
SRC_SPELLBOOK = "Combos: Commander Spellbook (commanderspellbook.com) data mirrored by Deck Doctor."
EDHREC_OFF = "EDHREC-derived data is not served by this deployment (DECKDOCTOR_SERVE_EDHREC=off)."
QTY_UNKNOWN = ("the corpus records card presence, not quantities; only singleton-rule cards "
               "have an exact qty of 1")
COMPANION_UNKNOWN = "the corpus does not record companions"
SIMILAR_FILE = "commander-similar.json"
SIMILAR_IN_PAYLOAD = 10
AGG_CACHE_SIZE = 128     # per-commander aggregates kept per Context
COUNT_CACHE_SIZE = 512

EDHREC_METRIC_EXTRA = ("category", "lift", "num_decks", "potential_decks", "trend_zscore")


class NotFound(Exception):
    pass


class BadRequest(Exception):
    pass


class Unavailable(Exception):
    pass


def iso_date(value: Any) -> str | None:
    """'YYYY-MM-DD' from an ISO date/datetime string, else None (never guessed)."""
    if value is None:
        return None
    s = str(value).strip()[:10]
    try:
        return _dt.date.fromisoformat(s).isoformat()
    except ValueError:
        return None


def _name_key(s: str) -> tuple[str, str]:
    return (s.casefold(), s)


@dataclass(frozen=True)
class CommanderKey:
    names: tuple[str, ...]          # canonical names, in key order
    key: str                        # oracle_id, or two oracle_ids sorted and joined by '+'

    @property
    def is_pair(self) -> bool:
        return len(self.names) == 2


class Context:
    """Serving context: a read-only Repo + a CardIndex + per-process caches.

    Caches (commander map, global baseline, popularity, salt, table columns) live as
    long as this object. The API builds a new Context whenever the Store singleton is
    rebuilt, i.e. after POST /admin/reload, so a corpus reload is picked up there.
    """

    def __init__(self, repo: Repo, cards: CardIndex):
        self.repo = repo
        self.cards = cards
        self._cache: dict[str, Any] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    # ---- caching ------------------------------------------------------------
    def _cached(self, key: str, fn: Callable[[], Any]) -> Any:
        if key in self._cache:
            return self._cache[key]
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            if key not in self._cache:
                self._cache[key] = fn()
            return self._cache[key]

    def _lru_get(self, name: str, key) -> Any:
        with self._guard:
            lru = self._cache.get(f"lru:{name}")
            if lru is None or key not in lru:
                return None
            lru.move_to_end(key)
            return lru[key]

    def _lru_put(self, name: str, key, value, size: int) -> None:
        with self._guard:
            lru = self._cache.setdefault(f"lru:{name}", OrderedDict())
            lru[key] = value
            lru.move_to_end(key)
            while len(lru) > size:
                lru.popitem(last=False)

    def cols(self, table: str) -> set[str]:
        return self._cached(f"cols:{table}", lambda: self.repo.columns(table))

    def has(self, table: str) -> bool:
        return bool(self.cols(table))

    def meta(self, table: str) -> dict[str, str]:
        def load() -> dict[str, str]:
            if not {"key", "value"} <= self.cols(table):
                return {}
            return {k: v for k, v in self.repo.rows(f'SELECT key, value FROM "{table}"')}
        return self._cached(f"meta:{table}", load)

    # ---- dataset dates ------------------------------------------------------
    def corpus_as_of(self) -> str | None:
        return iso_date(self.meta("corpus_meta").get("loaded_at"))

    def edhrec_commanders_as_of(self) -> str | None:
        return iso_date(self.meta("edhrec_meta").get("loaded_at"))

    def edhrec_salt_as_of(self) -> str | None:
        m = self.meta("edhrec_meta")
        d = iso_date(m.get("salt_list_fetched_at")) or iso_date(m.get("card_stats_fetched_at_max"))
        if d is None and "fetched_at" in self.cols("edhrec_card_stats"):
            d = self._cached("salt_max_fetched", lambda: iso_date(
                (self.repo.one("SELECT MAX(fetched_at) FROM edhrec_card_stats") or (None,))[0]))
        return d

    # ---- commander maps -----------------------------------------------------
    def commander_map(self) -> dict[str, dict]:
        """canonical commander -> {"raw": set of stored spellings, "deck_count": n}."""
        def load() -> dict[str, dict]:
            out: dict[str, dict] = {}
            if not {"commander", "deck_id"} <= self.cols("corpus_decks"):
                return out
            for raw, n in self.repo.rows(
                    "SELECT commander, COUNT(DISTINCT deck_id) FROM corpus_decks "
                    "WHERE commander IS NOT NULL AND commander <> '' GROUP BY commander"):
                canon = self.cards.canon_name(raw)
                e = out.setdefault(canon, {"raw": set(), "deck_count": 0})
                e["raw"].add(raw)
                e["deck_count"] += int(n)
            return out
        return self._cached("commander_map", load)

    def edhrec_commander_map(self) -> dict[str, set[str]]:
        """canonical commander -> stored spellings in edhrec_metrics / edhrec_commander_stats."""
        def load() -> dict[str, set[str]]:
            out: dict[str, set[str]] = {}
            for table in ("edhrec_metrics", "edhrec_commander_stats"):
                if "commander" not in self.cols(table):
                    continue
                for (raw,) in self.repo.rows(
                        f'SELECT DISTINCT commander FROM "{table}" WHERE commander IS NOT NULL'):
                    out.setdefault(self.cards.canon_name(raw), set()).add(raw)
            return out
        return self._cached("edhrec_commander_map", load)

    def edhrec_commander_stats(self) -> dict[str, dict]:
        def load() -> dict[str, dict]:
            cols = self.cols("edhrec_commander_stats")
            want = [c for c in ("num_decks", "rank", "salt") if c in cols]
            if "commander" not in cols:
                return {}
            sel = ", ".join(["commander"] + want)
            out: dict[str, dict] = {}
            for row in self.repo.rows(f"SELECT {sel} FROM edhrec_commander_stats ORDER BY commander"):
                out.setdefault(self.cards.canon_name(row[0]),
                               {k: row[i + 1] for i, k in enumerate(want)})
            return out
        return self._cached("edhrec_commander_stats", load)

    def _baseline_full(self) -> tuple[int, dict[str, int], dict[str, set[str]]]:
        """(all corpus decks, {canonical card: DISTINCT decks containing it},
        {canonical card: raw spellings stored in corpus_deck_cards}) — computed ONCE per
        Context (i.e. per Store reload), never per request.

        One GROUP BY over the raw names (each (deck_id, card_name) pair is unique: the
        SQLite primary key the mirror copies). Canonical cards stored under several
        spellings (front face vs full DFC name, case, accents) get a second, exact
        COUNT(DISTINCT deck_id), so a deck holding two spellings counts once."""
        def load() -> tuple[int, dict[str, int], dict[str, set[str]]]:
            if not self.has("corpus_decks") or not self.has("corpus_deck_cards"):
                return 0, {}, {}
            total = int(self.repo.one(
                "SELECT COUNT(DISTINCT deck_id) FROM corpus_decks")[0])
            counts: dict[str, int] = {}
            spell: dict[str, set[str]] = {}
            for raw, n in self.repo.rows(
                    "SELECT card_name, COUNT(*) FROM corpus_deck_cards "
                    "WHERE card_name IS NOT NULL GROUP BY card_name"):
                canon = self.cards.canon_name(raw)
                counts[canon] = counts.get(canon, 0) + int(n)
                spell.setdefault(canon, set()).add(raw)
            multi = [(r, c) for c, raws in spell.items() if len(raws) > 1 for r in sorted(raws)]
            if multi:
                for canon, n in self.repo.rows(
                        "SELECT m.canon, COUNT(DISTINCT dc.deck_id) FROM corpus_deck_cards dc "
                        "JOIN unnest(%s::text[], %s::text[]) AS m(raw, canon) "
                        "ON dc.card_name = m.raw GROUP BY m.canon",
                        ([r for r, _ in multi], [c for _, c in multi])):
                    counts[canon] = int(n)
            return total, counts, spell
        return self._cached("baseline", load)

    def baseline(self) -> tuple[int, dict[str, int]]:
        total, counts, _ = self._baseline_full()
        return total, counts

    def card_spellings(self, canon: str) -> set[str]:
        return self._baseline_full()[2].get(canon, set())

    def popularity_table(self) -> list[dict]:
        """Every corpus card, count desc then name, with global + identity-group rank."""
        def load() -> list[dict]:
            total, counts = self.baseline()
            rows = sorted(counts.items(), key=lambda kv: (-kv[1], *_name_key(kv[0])))
            # competition ranking ("1224"): rank = 1 + cards with a strictly larger count
            per_identity: dict[str, list] = {}       # ci -> [position, last count, rank]
            out = []
            rank = 0
            prev = None
            for pos, (name, n) in enumerate(rows, start=1):
                if n != prev:
                    rank, prev = pos, n
                card = self.cards.resolve(name)
                ci = _ci_key(card.get("color_identity") or []) if card else None
                irank = None
                if ci is not None:
                    st = per_identity.setdefault(ci, [0, None, 0])
                    st[0] += 1
                    if n != st[1]:
                        st[1], st[2] = n, st[0]
                    irank = st[2]
                out.append({**self.cards.ref(name),
                            "color_identity": list(ci) if ci is not None else None,
                            "decks_with_card": n,
                            "pct_of_all_decks": round(100.0 * n / total, 2) if total else 0.0,
                            "rank": rank, "identity_rank": irank, "_ci": ci})
            return out
        return self._cached("popularity", load)

    def salt_map(self) -> dict[str, dict]:
        """canonical card -> {salt, salt_rank, num_decks, rank} from edhrec_card_stats."""
        def load() -> dict[str, dict]:
            cols = self.cols("edhrec_card_stats")
            if not {"card_name", "salt"} <= cols:
                return {}
            want = [c for c in ("salt", "salt_rank", "num_decks", "rank") if c in cols]
            out: dict[str, dict] = {}
            for row in self.repo.rows(
                    f"SELECT card_name, {', '.join(want)} FROM edhrec_card_stats "
                    "ORDER BY card_name"):
                out.setdefault(self.cards.canon_name(row[0]),
                               {k: row[i + 1] for i, k in enumerate(want)})
            return out
        return self._cached("salt_map", load)

    # ---- name resolution ----------------------------------------------------
    def _known_name(self, name: str) -> str | None:
        card = self.cards.resolve(name)
        if card is not None:
            return card["name"]
        low = name.lower()
        for pool in (self.commander_map(), self.edhrec_commander_map()):
            for canon in pool:
                if canon.lower() == low:
                    return canon
        return None

    def make_key(self, names: Iterable[str]) -> CommanderKey:
        ordered = sorted(names, key=lambda n: (self.cards.key_part(n), n))
        return CommanderKey(tuple(ordered), "+".join(self.cards.key_part(n) for n in ordered))

    def resolve_commander(self, raw: str) -> CommanderKey:
        """Accepts an oracle_id, a name, or a pair 'a+b' of oracle_ids and/or names."""
        name = (raw or "").strip()
        if not name or len(name) > 300:
            raise BadRequest("commander key must be 1-300 characters")
        known = self._known_name(name)
        if known is not None:
            return self.make_key([known])
        if "+" in name:
            parts = [p.strip() for p in name.split("+")]
            if len(parts) != 2 or not all(parts):
                raise BadRequest("a partner key is exactly two oracle_ids or names joined by '+'")
            a, b = (self._known_name(p) or p for p in parts)
            if a.lower() == b.lower():
                raise BadRequest("a partner key needs two different commanders")
            return self.make_key([a, b])
        return self.make_key([name])

    def _commander_spellings(self, canon: str) -> list[str]:
        """Spellings of a commander in corpus_decks.commander."""
        return sorted(set(self.cards.variants(canon))
                      | self.commander_map().get(canon, {}).get("raw", set()))

    def _spellings(self, canon: str, include_commander_raw: bool = True) -> list[str]:
        """Every stored spelling of a card in card lists: canonical + front face plus
        the raw names corpus_deck_cards actually holds for it (resolved by CardIndex,
        like every other path), and optionally its raw stored-commander names."""
        out = set(self.cards.variants(canon))
        if include_commander_raw:
            out |= self.commander_map().get(canon, {}).get("raw", set())
            out |= self.card_spellings(canon)
        return sorted(out)

    def deck_where(self, ck: CommanderKey) -> tuple[str, list]:
        """SQL predicate on corpus_decks alias `d` selecting the commander's decks.

        Single name: the deck's stored commander is that card. Pair a+b: the stored
        commander is one of them AND the deck's card list contains the other (the
        corpus stores ONE commander name per deck; the partner is in the card list
        without a zone, see README 'Simmander data API')."""
        if not ck.is_pair:
            return "d.commander = ANY(%s)", [self._commander_spellings(ck.names[0])]
        parts, params = [], []
        a, b = ck.names
        for x, y in ((a, b), (b, a)):
            parts.append("(d.commander = ANY(%s) AND EXISTS (SELECT 1 FROM corpus_deck_cards c2 "
                         "WHERE c2.deck_id = d.deck_id AND c2.card_name = ANY(%s)))")
            params += [self._commander_spellings(x), self._spellings(y)]
        return "(" + " OR ".join(parts) + ")", params

    def commander_known(self, ck: CommanderKey) -> bool:
        if ck.is_pair:
            return False
        n = ck.names[0]
        return n in self.commander_map() or (settings.serve_edhrec()
                                              and n in self.edhrec_commander_map())

    # ---- freshness ----------------------------------------------------------
    def freshness(self) -> dict:
        serve = settings.serve_edhrec()
        cm = self.meta("corpus_meta")
        em = self.meta("edhrec_meta")
        cards = card_update_as_of()
        corpus = self.corpus_as_of()
        sim = load_similarity()
        datasets = {
            "decklists": corpus,
            "corpus": corpus,
            "edhrec_commanders": self.edhrec_commanders_as_of() if serve else None,
            "edhrec_salt": self.edhrec_salt_as_of() if serve else None,
            "combos": None,
            "cards": cards,
            "precons": iso_date(load_precons()[0].get("fetched")),
            "commander_similarity": sim.get("data_as_of") if sim else None,
        }
        return {
            "data_as_of": corpus,
            "sources": ("Dates of each dataset this API serves; null = no date is recorded "
                        "for that dataset (never estimated)."),
            "datasets": datasets,
            "details": {
                "corpus": {"loaded_at": cm.get("loaded_at"),
                           "newest_deck_date": iso_date(cm.get("newest_deck_date")),
                           "deck_count": _int_or_none(cm.get("deck_count"))},
                "edhrec_serving": serve,
                "edhrec": ({k: em.get(k) for k in ("loaded_at", "salt_list_fetched_at",
                                                   "card_stats_fetched_at_max",
                                                   "card_stats_count", "commander_count")}
                           if serve else None),
                "combos": "Commander Spellbook tables record no import date.",
                "cards": ("card-update state file (CARD_UPDATE_STATE)" if cards
                          else "CARD_UPDATE_STATE unset or no Scryfall date recorded"),
                "commander_similarity": (f"built {sim.get('built_at')}" if sim
                                         else "not built yet (weekly export job)"),
            },
        }

    # ---- commanders ---------------------------------------------------------
    def commanders(self, min_decks: int, limit: int, offset: int, include_edhrec: bool) -> dict:
        serve = settings.serve_edhrec()
        entries: dict[str, dict] = {}
        for canon, e in self.commander_map().items():
            entries[canon] = {"deck_count": e["deck_count"], "known_from": ["corpus"]}
        if serve:
            for canon in self.edhrec_commander_map():
                entries.setdefault(canon, {"deck_count": 0, "known_from": []})
                entries[canon]["known_from"].append("edhrec")
        rows = [(n, e) for n, e in entries.items() if e["deck_count"] >= min_decks]
        rows.sort(key=lambda t: (-t[1]["deck_count"], *_name_key(t[0])))
        stats = self.edhrec_commander_stats() if (include_edhrec and serve) else {}
        out = []
        for name, e in rows[offset:offset + limit]:
            info = self.cards.commander_info(name)
            item = {"key": self.cards.key_part(info["name"]), **info,
                    "deck_count": e["deck_count"], "known_from": e["known_from"]}
            if include_edhrec and serve:
                s = stats.get(name, {})
                item["edhrec"] = {"num_decks": s.get("num_decks"), "rank": s.get("rank"),
                                  "salt": s.get("salt")}
            out.append(item)
        resp = {
            "data_as_of": self.corpus_as_of(),
            "sources": " ".join([SRC_CORPUS, SRC_CARDS] + ([SRC_EDHREC] if serve else [])),
            "total": len(rows), "limit": limit, "offset": offset,
            "commanders": out,
        }
        if include_edhrec and not serve:
            resp["edhrec_note"] = EDHREC_OFF
        return resp

    # ---- per-commander cards ------------------------------------------------
    def _corpus_decks_for(self, ck: CommanderKey) -> tuple[int, dict[str, dict[str, int | None]]]:
        """(deck_count, {deck_id: {canonical card: qty|None}}) — commanders included."""
        if not self.has("corpus_decks") or not self.has("corpus_deck_cards"):
            return 0, {}
        where, params = self.deck_where(ck)
        deck_count = int(self.repo.one(
            f"SELECT COUNT(DISTINCT d.deck_id) FROM corpus_decks d WHERE {where}",
            tuple(params))[0])
        if deck_count == 0:
            return 0, {}
        qcol = self._qty_col()
        qsel = f", dc.{qcol}" if qcol else ""
        decks: dict[str, dict[str, int | None]] = {}
        canon_cache: dict[str, str] = {}
        for row in self.repo.rows(
                f"SELECT dc.deck_id, dc.card_name{qsel} FROM corpus_deck_cards dc "
                f"WHERE dc.deck_id IN (SELECT d.deck_id FROM corpus_decks d WHERE {where})",
                tuple(params)):
            raw = row[1]
            canon = canon_cache.get(raw)
            if canon is None:
                canon = canon_cache[raw] = self.cards.canon_name(raw)
            qty = int(row[2]) if qcol and row[2] is not None else None
            deck = decks.setdefault(row[0], {})
            if canon in deck:
                prev = deck[canon]
                deck[canon] = prev + qty if (prev is not None and qty is not None) else None
            else:
                deck[canon] = qty
        return deck_count, decks

    def _qty_col(self) -> str | None:
        return next((c for c in ("qty", "quantity") if c in self.cols("corpus_deck_cards")), None)

    def _edhrec_rows(self, canon: str) -> dict[str, dict]:
        cols = self.cols("edhrec_metrics")
        if not {"commander", "card_name"} <= cols:
            return {}
        raws = sorted(self.edhrec_commander_map().get(canon, set()))
        if not raws:
            return {}
        extra = [c for c in ("synergy", "inclusion") + EDHREC_METRIC_EXTRA if c in cols]
        out: dict[str, dict] = {}
        for row in self.repo.rows(
                f"SELECT commander, card_name, {', '.join(extra)} FROM edhrec_metrics "
                "WHERE commander = ANY(%s) ORDER BY commander, card_name", (raws,)):
            out.setdefault(self.cards.canon_name(row[1]),
                           {k: row[i + 2] for i, k in enumerate(extra)})
        return out

    def similar_for(self, ck: CommanderKey, limit: int) -> tuple[list[dict] | None, str | None]:
        if ck.is_pair:
            return None, "similarity is computed for single commanders only"
        sim = load_similarity()
        if sim is None:
            return None, "similarity index not built yet (weekly export job)"
        nb = sim["neighbours"].get(ck.names[0])
        if nb is None:
            return None, (f"similarity needs at least {sim.get('min_decks')} decks "
                          "(or the commander is newer than the index)")
        return nb[:limit], None

    def _commander_aggregate(self, ck: CommanderKey, want_edhrec: bool,
                             use_cache: bool = True) -> dict:
        """Everything for one commander key that does not depend on paging: deck_count,
        summary and the full sorted card list. Kept in a bounded LRU for this Context, so
        repeated (e.g. limit=1) requests for a big commander do not redo the scan."""
        min_decks = settings.synergy_min_decks()
        key = (ck.names, want_edhrec, min_decks)
        if use_cache:
            hit = self._lru_get("agg", key)
            if hit is not None:
                return hit
        deck_count, decks = self._corpus_decks_for(ck)
        edh: dict[str, dict] = {}
        if want_edhrec and not ck.is_pair:
            edh = self._edhrec_rows(ck.names[0])
        exclude = set(ck.names)
        counts: dict[str, int] = {}
        for deck in decks.values():
            for name in deck:
                if name not in exclude:
                    counts[name] = counts.get(name, 0) + 1
        summary = deck_summary(decks.values(), self.cards, deck_count, min_decks)
        decks = {}                                            # free per-deck detail early
        base_total, base = self.baseline()
        salt = self.salt_map() if want_edhrec else {}
        cards = []
        for name in set(counts) | (set(edh) - exclude):
            dwc = counts.get(name, 0)
            bw = base.get(name, 0)
            item = {
                **self.cards.ref(name),
                "decks_with_card": dwc,
                "corpus_inclusion_pct": round(100.0 * dwc / deck_count, 2) if deck_count else 0.0,
                "corpus_baseline_pct": round(100.0 * bw / base_total, 2) if base_total else None,
                "corpus_synergy": corpus_synergy(dwc, deck_count, bw, base_total, min_decks),
            }
            if want_edhrec:
                e, sv = edh.get(name, {}), salt.get(name, {})
                inc = e.get("inclusion")
                item["edhrec"] = {
                    "inclusion_pct": round(100.0 * inc, 2) if inc is not None else None,
                    "synergy": e.get("synergy"), "category": e.get("category"),
                    "lift": e.get("lift"), "num_decks": e.get("num_decks"),
                    "potential_decks": e.get("potential_decks"),
                    "trend_zscore": e.get("trend_zscore"), "salt": sv.get("salt"),
                }
            cards.append(item)
        cards.sort(key=lambda c: (-c["decks_with_card"],
                                  -((c.get("edhrec") or {}).get("inclusion_pct") or 0.0),
                                  *_name_key(c["name"])))
        agg = {"deck_count": deck_count, "summary": summary, "cards": cards,
               "has_edhrec": bool(edh), "min_decks": min_decks}
        if use_cache:
            self._lru_put("agg", key, agg, AGG_CACHE_SIZE)
        return agg

    def commander_cards(self, ck: CommanderKey, min_inclusion: float, limit: int | None,
                        offset: int, include_edhrec: bool, with_similar: bool = True,
                        use_cache: bool = True) -> dict:
        serve = settings.serve_edhrec()
        want_edhrec = include_edhrec and serve
        edh_note = None
        if want_edhrec and ck.is_pair:
            edh_note = "EDHREC data is not served for partner pairs."
        elif include_edhrec and not serve:
            edh_note = EDHREC_OFF
        agg = self._commander_aggregate(ck, want_edhrec, use_cache)
        deck_count, min_decks = agg["deck_count"], agg["min_decks"]
        if not (deck_count > 0 or agg["has_edhrec"] or self.commander_known(ck)):
            raise NotFound(f"no data for commander {ck.key!r}")
        cards = agg["cards"]
        if min_inclusion > 0:
            cards = [c for c in cards if c["corpus_inclusion_pct"] >= min_inclusion]
        total = len(cards)
        page = cards[offset:] if limit is None else cards[offset:offset + limit]
        reason = None
        if deck_count < min_decks:
            reason = (f"corpus_synergy needs at least {min_decks} decks; "
                      f"this commander has {deck_count}")
        resp = {
            "key": ck.key,
            "commanders": [self.cards.ref(n) for n in ck.names],
            "deck_count": deck_count,
            "data_as_of": self.corpus_as_of(),
            "sources": " ".join([SRC_CORPUS, SRC_CARDS] + ([SRC_EDHREC] if want_edhrec else [])),
            "corpus_synergy_min_decks": min_decks,
            "corpus_synergy_reason": reason,
            "summary": agg["summary"],
        }
        if with_similar:
            sim, sim_reason = self.similar_for(ck, SIMILAR_IN_PAYLOAD)
            resp["similar"] = sim
            resp["similar_reason"] = sim_reason
        resp.update({"total_cards": total, "limit": limit, "offset": offset, "cards": page})
        if edh_note:
            resp["edhrec_note"] = edh_note
        return resp

    def similar(self, ck: CommanderKey, limit: int) -> dict:
        sim = load_similarity()
        if sim is None:
            raise Unavailable("similarity index not built yet (weekly export job)")
        if not ck.is_pair and ck.names[0] not in sim["neighbours"] and not self.commander_known(ck):
            raise NotFound(f"no data for commander {ck.key!r}")
        items, reason = self.similar_for(ck, limit)
        return {
            "key": ck.key, "commanders": [self.cards.ref(n) for n in ck.names],
            "data_as_of": sim.get("data_as_of"),
            "sources": SRC_CORPUS + " Similarity index pre-built by the weekly export job.",
            "formula": sim.get("formula"), "min_decks": sim.get("min_decks"),
            "similar": items if items is not None else [], "similar_reason": reason,
        }

    # ---- popularity ---------------------------------------------------------
    def popularity(self, color_identity: str | None, limit: int, offset: int) -> dict:
        table = self.popularity_table()
        ci = parse_color_identity(color_identity) if color_identity is not None else None
        rows = table if ci is None else [r for r in table if r["_ci"] == ci]
        total_decks = self.baseline()[0]
        return {
            "data_as_of": self.corpus_as_of(),
            "sources": " ".join([SRC_CORPUS, SRC_CARDS]),
            "all_decks": total_decks,
            "color_identity": list(ci) if ci is not None else None,
            "total": len(rows), "limit": limit, "offset": offset,
            "cards": [{k: v for k, v in r.items() if k != "_ci"}
                      for r in rows[offset:offset + limit]],
        }

    # ---- decklists ----------------------------------------------------------
    def deck_select(self) -> tuple[str, list[str]]:
        dcols = self.cols("corpus_decks")
        extra = [c for c in ("deck_date", "deck_date_kind", "deck_fetched_at", "deck_companion")
                 if c in dcols]
        return ", ".join(["d.deck_id", "d.source", "d.commander"] + [f"d.{c}" for c in extra]), extra

    def build_deck(self, row: tuple, extra: list[str], card_rows: list[tuple],
                   qty_col: bool, pair: CommanderKey | None = None) -> dict:
        """One decklist object from a corpus_decks row + its (card_name[, qty]) rows."""
        meta = dict(zip(extra, row[3:]))
        cards: dict[str, dict] = {}
        for cr in card_rows:
            ref = self.cards.ref(cr[0])
            qty = int(cr[1]) if qty_col and cr[1] is not None else None
            if ref["name"] in cards:
                prev = cards[ref["name"]]["qty"]
                cards[ref["name"]]["qty"] = (prev + qty if prev is not None and qty is not None
                                             else None)
            else:
                cards[ref["name"]] = {**ref, "qty": qty}
        for c in cards.values():
            if c["qty"] is None:
                card = self.cards.resolve(c["name"])
                if card is not None and singleton_exact(card):
                    c["qty"] = 1
                else:
                    c["qty_reason"] = QTY_UNKNOWN
        ordered = sorted(cards.values(), key=lambda c: _name_key(c["name"]))
        complete = all(c["qty"] is not None for c in ordered) and (
            qty_col or not any(self._is_basic(c["name"]) for c in ordered))
        stored = self.cards.canon_name(row[2]) if row[2] else None
        commanders = list(pair.names) if pair else ([stored] if stored else [])
        candidates = []
        if stored and not pair:
            candidates = [self.cards.ref(c["name"]) for c in ordered
                          if self.cards.compatible_partner(stored, c["name"])]
        out = {
            "id": row[0], "source": row[1],
            "commanders": [self.cards.ref(n) for n in commanders],
            "partner_candidates": candidates,
        }
        if "deck_companion" in extra:
            comp = meta.get("deck_companion")
            out["companion"] = self.cards.ref(comp) if comp else None
        else:
            out["companion"] = None
            out["companion_reason"] = COMPANION_UNKNOWN
        out.update({
            "size": sum(c["qty"] for c in ordered) if complete else len(ordered),
            "size_kind": "cards" if complete else "distinct_names",
            "qty_complete": complete,
            "date": iso_date(meta.get("deck_date")),
            "date_kind": meta.get("deck_date_kind"),
            "fetched_at": meta.get("deck_fetched_at"),
            "cards": ordered,
        })
        return out

    def _is_basic(self, name: str) -> bool:
        card = self.cards.resolve(name)
        return card is not None and is_basic_land(card)

    def _decklist_rows(self, where: str, params: list, limit: int, offset: int,
                       pair: CommanderKey | None = None) -> list[dict]:
        sel, extra = self.deck_select()
        # DISTINCT ON: a duplicated deck_id row is served once; NULL ids never
        rows = self.repo.rows(
            f"SELECT DISTINCT ON (d.deck_id) {sel} FROM corpus_decks d "
            f"WHERE d.deck_id IS NOT NULL AND {where} "
            f"ORDER BY {sel} LIMIT %s OFFSET %s",
            tuple(params) + (limit, offset))
        if not rows:
            return []
        qcol = self._qty_col()
        qsel = f", {qcol}" if qcol else ""
        by_deck: dict[str, list[tuple]] = {}
        for r in self.repo.rows(
                f"SELECT deck_id, card_name{qsel} FROM corpus_deck_cards "
                "WHERE deck_id = ANY(%s)", ([r[0] for r in rows],)):
            by_deck.setdefault(r[0], []).append(r[1:])
        return [self.build_deck(r, extra, by_deck.get(r[0], []), bool(qcol), pair) for r in rows]

    def decklists(self, ck: CommanderKey | None, since: str | None, limit: int,
                  offset: int) -> dict:
        base = {"data_as_of": self.corpus_as_of(), "sources": " ".join([SRC_CORPUS, SRC_CARDS]),
                "limit": limit, "offset": offset}
        if not self.has("corpus_decks"):
            return {**base, "total": 0, "decklists": []}
        conds, params = [], []
        if ck is not None:
            if not ck.is_pair and not self.commander_known(ck):
                raise NotFound(f"no data for commander {ck.key!r}")
            if ck.is_pair and not all(self._known_name(n) for n in ck.names):
                raise NotFound(f"unknown commander in pair {ck.key!r}")
            w, p = self.deck_where(ck)
            conds.append(w)
            params += p
        if since is not None:
            if "deck_date" in self.cols("corpus_decks"):
                conds.append("d.deck_date >= %s")
                params.append(since)
            else:
                conds.append("FALSE")       # no dates recorded yet: nothing is 'since' anything
        where = " AND ".join(conds) or "TRUE"
        ckey = (where, tuple(tuple(x) if isinstance(x, list) else x for x in params))
        total = self._lru_get("count", ckey)
        if total is None:
            total = int(self.repo.one(
                "SELECT COUNT(DISTINCT d.deck_id) FROM corpus_decks d "
                f"WHERE d.deck_id IS NOT NULL AND {where}", tuple(params))[0])
            self._lru_put("count", ckey, total, COUNT_CACHE_SIZE)
        pair = ck if ck is not None and ck.is_pair else None
        items = self._decklist_rows(where, params, limit, offset, pair) if total > offset else []
        return {**base, "total": total, "decklists": items}

    def decklist(self, deck_id: str) -> dict:
        if not self.has("corpus_decks"):
            raise NotFound("decklist not found")
        items = self._decklist_rows("d.deck_id = %s", [deck_id], 1, 0)
        if not items:
            raise NotFound("decklist not found")
        return {"data_as_of": self.corpus_as_of(),
                "sources": " ".join([SRC_CORPUS, SRC_CARDS]), **items[0]}

    # ---- salt ---------------------------------------------------------------
    def salt(self, limit: int | None = None, offset: int = 0) -> dict:
        m = self.salt_map()
        items = [(n, v["salt"]) for n, v in sorted(m.items(), key=lambda kv: _name_key(kv[0]))
                 if v.get("salt") is not None]
        page = items[offset:] if limit is None else items[offset:offset + limit]
        resp = {"data_as_of": self.edhrec_salt_as_of(),
                "sources": SRC_EDHREC + " Salt is EDHREC's 0-4 community saltiness score.",
                "total": len(items), "limit": limit, "offset": offset,
                "count": len(page), "salt": dict(page)}
        if not self.has("edhrec_card_stats"):
            resp["note"] = "edhrec_card_stats is not loaded yet."
        return resp

    def card_salt(self, name: str) -> dict:
        ref = self.cards.ref(name.strip())
        v = self.salt_map().get(ref["name"])
        if not v or v.get("salt") is None:
            raise NotFound(f"no salt score for {name!r}")
        return {**ref, "salt": v["salt"], "salt_rank": v.get("salt_rank"),
                "data_as_of": self.edhrec_salt_as_of(),
                "sources": SRC_EDHREC + " Salt is EDHREC's 0-4 community saltiness score."}

    # ---- combos -------------------------------------------------------------
    def combos(self, card: str, limit: int, offset: int) -> dict:
        name = (card or "").strip()
        if not name or len(name) > 300:
            raise BadRequest("card must be 1-300 characters")
        resolved = self.cards.resolve(name)
        ref = self.cards.ref(resolved["name"] if resolved else name)
        base = {"card": ref, "data_as_of": None,
                "sources": SRC_SPELLBOOK + " No import date is recorded for this dataset.",
                "limit": limit, "offset": offset}
        if not (self.has("combos") and self.has("combo_cards")):
            if resolved is None:
                raise NotFound(f"unknown card {name!r}")
            return {**base, "total": 0, "combos": []}
        spell = self._spellings(ref["name"], include_commander_raw=False)
        total = int(self.repo.one(
            "SELECT COUNT(DISTINCT combo_id) FROM combo_cards WHERE card_name = ANY(%s)",
            (spell,))[0])
        if total == 0 and resolved is None:
            raise NotFound(f"unknown card {name!r}")
        rows = self.repo.rows(
            "SELECT c.combo_id, c.identity, c.popularity, c.bracket_tag, c.description, "
            "c.mana_needed, c.produces FROM combos c WHERE c.combo_id IN "
            "(SELECT combo_id FROM combo_cards WHERE card_name = ANY(%s)) "
            "ORDER BY c.popularity DESC NULLS LAST, c.combo_id LIMIT %s OFFSET %s",
            (spell, limit, offset)) if total > offset else []
        members: dict[str, list[dict]] = {}
        if rows:
            for cid, cname in self.repo.rows(
                    "SELECT combo_id, card_name FROM combo_cards WHERE combo_id = ANY(%s) "
                    "ORDER BY combo_id, card_name", ([r[0] for r in rows],)):
                members.setdefault(cid, []).append(self.cards.ref(cname))
        combos = [{
            "combo_id": r[0], "identity": r[1] or "", "popularity": r[2],
            "bracket_tag": r[3] or "", "description": r[4] or "",
            "mana_needed": r[5] or "", "produces": _json_list(r[6]),
            "cards": members.get(r[0], []),
        } for r in rows]
        return {**base, "total": total, "combos": combos}

    # ---- precons ------------------------------------------------------------
    def precons(self, limit: int, offset: int) -> dict:
        meta, decks = load_precons()
        items = []
        for d in decks[offset:offset + limit]:
            cards = []
            for c in d.get("cards") or []:
                ref = self.cards.ref(c)
                card = self.cards.resolve(c)
                if card is not None and singleton_exact(card):
                    cards.append({**ref, "qty": 1})
                else:
                    cards.append({**ref, "qty": None,
                                  "qty_reason": "precons.json lists distinct names only"})
            items.append({
                "id": d["id"], "name": d["name"], "set_code": d.get("set_code"),
                "release_date": iso_date(d.get("release_date")),
                "commanders": [self.cards.ref(c) for c in d.get("commanders") or []],
                "cards": cards,
            })
        return {
            "data_as_of": iso_date(meta.get("fetched")),
            "sources": ("Precon decklists: MTGJSON deck files transcribed from the WotC decklist "
                        "articles (data/precons/precons.json). cards = distinct mainboard names, "
                        "commanders excluded. " + SRC_CARDS),
            "total": len(decks), "limit": limit, "offset": offset, "precons": items,
        }


# ---- helpers / file-backed datasets -----------------------------------------------

_WUBRG = "WUBRG"


def _ci_key(colors: Iterable[str]) -> str:
    s = {c.upper() for c in colors}
    return "".join(c for c in _WUBRG if c in s)


def parse_color_identity(raw: str) -> str:
    """'C'/'colorless' -> '' ; otherwise letters from WUBRG in any order/case."""
    s = (raw or "").strip()
    if s.lower() in ("c", "colorless", "colourless"):
        return ""
    if not s or any(ch.upper() not in _WUBRG for ch in s) or len(set(s.upper())) != len(s):
        raise BadRequest("color_identity is letters from WUBRG (each at most once) or 'C'")
    return _ci_key(s)


_FILE_CACHE: dict[str, Any] = {}
_FILE_LOCK = threading.Lock()


def _cached_file(path: Path, parse: Callable[[Path], Any]) -> Any:
    try:
        st = path.stat()
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size)
    with _FILE_LOCK:
        hit = _FILE_CACHE.get(str(path))
        if hit and hit[0] == key:
            return hit[1]
        value = parse(path)
        _FILE_CACHE[str(path)] = (key, value)
        return value


def _parse_precons(path: Path) -> tuple[dict, list[dict]]:
    with path.open(encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        return {}, []
    meta = raw.get("_meta") or {}
    decks = [{**d, "name": name, "id": d.get("mtgjson_file") or name}
             for name, d in raw.items() if name != "_meta" and isinstance(d, dict)]
    decks.sort(key=lambda d: (str(d.get("release_date") or ""), d["name"]))
    return meta, decks


def load_precons() -> tuple[dict, list[dict]]:
    """(_meta, decks sorted by (release_date, name)); cached per (path, mtime)."""
    return _cached_file(settings.precons_path(), _parse_precons) or ({}, [])


def load_similarity() -> dict | None:
    def parse(p: Path) -> dict | None:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and isinstance(data.get("neighbours"), dict) else None
    return _cached_file(settings.export_dir() / SIMILAR_FILE, parse)


def card_update_as_of() -> str | None:
    """Date of the live card data, from the card-update state file if configured."""
    path = settings.card_update_state_path()
    if path is None:
        return None
    try:
        st = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(st, dict):
        return None
    return iso_date(st.get("scryfall_updated_at")) or iso_date(st.get("last_promoted_utc"))


def _json_list(v: Any) -> list:
    try:
        out = json.loads(v or "[]")
    except (TypeError, ValueError):
        return []
    return out if isinstance(out, list) else []


def _int_or_none(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def iter_commander_names(ctx: Context) -> list[str]:
    """Every commander the commanders endpoint lists (corpus + EDHREC when served),
    in name order — the export's line order."""
    names = set(ctx.commander_map())
    if settings.serve_edhrec():
        names |= set(ctx.edhrec_commander_map())
    return sorted(names, key=_name_key)
