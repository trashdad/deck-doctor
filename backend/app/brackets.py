"""Commander bracket card limits and combo legality: the checks suggestions rest on.

Three things every feature that suggests, cuts or labels cards needs, in one place:

  * which cards are Game Changers and which of those are Permanent Fast Mana;
  * whether a Commander Spellbook combo is really live in a deck (every named card
    present, a must-be-commander card actually in the command zone, no unfilled
    template slot), and whether it is a TWO-CARD combo, which the brackets treat
    differently from longer ones;
  * the lowest bracket whose card limits a deck fits, and what adding one card does to it.

Card limits only. A bracket is also about speed and intent, which no list check can see,
so every number from this module is a FLOOR: "fits the card limits of Bracket N or
higher", never "is Bracket N". `DeckFacts.not_checked` names what was not tested, so a
caller can say so instead of implying the deck is clean.

The limits live in backend/data/bracket_rules.json with their source and date, not in
code. Game Changers come from the card file's `game_changer` flag (Scryfall maintains it;
scoring/prep_cards.py keeps it); the dated snapshot in the rules file is used only when
the card file predates the flag, and `gc_source` says which one was used.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

RULES_ENV = "DECKDOCTOR_BRACKET_RULES"
DEFAULT_RULES_PATH = Path(__file__).resolve().parents[1] / "data" / "bracket_rules.json"
BRACKETS = (1, 2, 3, 4, 5)


@lru_cache(maxsize=4)
def _load_rules(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    for b in BRACKETS:                       # fail at load, not on the first request
        row = data["brackets"][str(b)]
        for key in ("name", "game_changers", "fast_mana", "two_card_combos"):
            if key not in row:
                raise ValueError(f"bracket_rules.json: bracket {b} lacks {key}")
    return data


def rules() -> dict:
    """The bracket rules in force (path from DECKDOCTOR_BRACKET_RULES, else the tracked file)."""
    raw = os.environ.get(RULES_ENV, "").strip()
    return _load_rules(raw or str(DEFAULT_RULES_PATH))


def limits(bracket: int) -> dict:
    return rules()["brackets"][str(bracket)]


def _within(count: int, limit: int | None) -> bool:
    return limit is None or count <= limit


def floor_for(game_changers: int, fast_mana: int, two_card_combos: int) -> int:
    """Lowest bracket whose card limits allow these counts."""
    for b in BRACKETS:
        row = limits(b)
        if (_within(game_changers, row["game_changers"]) and _within(fast_mana, row["fast_mana"])
                and (row["two_card_combos"] or not two_card_combos)):
            return b
    return BRACKETS[-1]


# --------------------------------------------------------------------------- combos
def is_two_card(combo: dict) -> bool:
    """Exactly two named cards, one copy each, and no template slot. A template slot
    ("a permanent that can be cast using {C}") is a third piece."""
    return (len(set(combo["members"])) == 2 and not combo.get("templates")
            and not combo.get("extra_copies"))


def combo_status(combo: dict, deck_set, commander_ids=()) -> dict:
    """How a combo stands against a deck (`deck_set` includes the commanders).

    state:
      "complete"        every named card is present and nothing else is needed
      "needs_template"  every named card is present, but a template slot is unfilled or
                        cannot be checked: never call this complete
      "one_short"       exactly one named card is missing and it can be added to the 99
      "unavailable"     a card that must be the commander is not this deck's commander
      "far"             two or more named cards are missing
    `templates` lists the slots a caller still has to mention for "one_short".
    """
    commanders = set(commander_ids)
    members = combo["members"]
    missing = [m for m in members if m not in deck_set]
    templates = list(combo.get("templates") or [])
    if any(m not in commanders for m in combo.get("commander_only") or ()):
        state = "unavailable"
    elif len(missing) > 1 or (missing and combo.get("extra_copies")):
        state = "far"
    elif len(missing) == 1:
        state = "one_short"
    elif templates or combo.get("extra_copies"):
        state = "needs_template"
    else:
        state = "complete"
    return {"state": state, "missing": missing, "templates": templates}


# ----------------------------------------------------------------- asserted engines rows
# The `engines` table holds two kinds of row. Most are mined from card text
# (asserted_combo = 0, kind "chain" or "cycle"): not combos. The few with
# asserted_combo = 1 (kind "combo") are combos someone named, some imported from
# Commander Spellbook under the same id. They follow the combo rules, and when the
# Store's Spellbook data has the same combo, that record decides and the row adds nothing.
def engine_combo(engine: dict) -> dict:
    """An asserted engines row as a combo record this module can judge: its named cards
    only. Such rows carry no template slots or must-be-commander marks, so `templates`
    is empty because it is unknown, as on tables that predate template slots."""
    return {"combo_id": engine.get("engine_id"), "members": list(engine.get("members") or ()),
            "templates": [], "commander_only": [], "extra_copies": 0}


def in_spellbook(store, engine: dict) -> bool:
    """True when the Store's Commander Spellbook data has this engines row's combo: the
    same id, or the same named cards."""
    ids, member_sets = _spellbook_keys(store)
    return (engine.get("engine_id") in ids
            or frozenset(engine.get("members") or ()) in member_sets)


def _spellbook_keys(store) -> tuple[frozenset, frozenset]:
    """(combo ids, member sets) of the Store's Spellbook combos, kept until the Store
    loads a new combo list (keyed on the list itself, so a reload or a copy is safe)."""
    combos = getattr(store, "_spellbook", None) or []
    cached = getattr(store, "_spellbook_keys", None)
    if cached is not None and cached[0] is combos:
        return cached[1]
    keys = (frozenset(c["combo_id"] for c in combos),
            frozenset(frozenset(c["members"]) for c in combos))
    if combos:
        store._spellbook_keys = (combos, keys)                   # noqa: SLF001
    return keys


# --------------------------------------------------------------------------- index
@dataclass(frozen=True)
class Index:
    game_changers: frozenset
    fast_mana: frozenset
    gc_source: str
    pairs: dict                    # card id -> [(partner id, combo)] over two-card combos
    templates_known: bool


def _ids(store, names) -> frozenset:
    lookup = store._name_to_id                                   # noqa: SLF001
    return frozenset(cid for cid in (lookup.get(n.lower()) for n in names) if cid)


def _game_changers(store) -> tuple[frozenset, frozenset, str]:
    """(Game Changer ids, Permanent Fast Mana ids, where the Game Changers came from),
    from the card file and the rules file only, so Store.get can ask before the Store has
    loaded its combos. Built on first use, per Store."""
    cached = getattr(store, "_bracket_game_changers", None)
    if cached is not None:
        return cached
    data = rules()
    cards = store._cards                                         # noqa: SLF001
    fast = _ids(store, data["permanent_fast_mana"])
    if any("game_changer" in c for c in cards.values()):
        gc = frozenset(cid for cid, c in cards.items() if c.get("game_changer"))
        source = "card file"
        fast &= gc       # Permanent Fast Mana is a kind of Game Changer: both must hold
    else:
        snap = data["game_changers_snapshot"]
        gc = _ids(store, snap["names"])
        source = f"list saved {snap['as_of']}"
    store._bracket_game_changers = (gc, fast, source)            # noqa: SLF001
    return gc, fast, source


def index(store) -> Index:
    """Per-Store lookup tables, built on first use (a reloaded Store builds its own)."""
    cached = getattr(store, "_bracket_index", None)
    if cached is not None:
        return cached
    gc, fast, source = _game_changers(store)
    pairs: dict[str, list] = {}
    for combo in store._spellbook:                               # noqa: SLF001
        if is_two_card(combo):
            a, b = sorted(set(combo["members"]))
            pairs.setdefault(a, []).append((b, combo))
            pairs.setdefault(b, []).append((a, combo))
    built = Index(gc, fast, source, pairs,
                  bool(getattr(store, "spellbook_templates_known", False)))
    store._bracket_index = built                                 # noqa: SLF001
    return built


def is_game_changer(store, card_id: str) -> bool:
    return card_id in _game_changers(store)[0]


def is_fast_mana(store, card_id: str) -> bool:
    return card_id in _game_changers(store)[1]


# --------------------------------------------------------------------------- decks
@dataclass(frozen=True)
class DeckFacts:
    deck: frozenset
    commanders: frozenset
    game_changers: tuple
    fast_mana: tuple
    two_card_combos: tuple          # complete two-card combos (combo dicts)
    floor: int
    reasons: tuple
    not_checked: tuple
    gc_source: str
    rules_effective: str

    def as_dict(self, store) -> dict:
        def name(cid):
            return (store.get(cid) or {}).get("name", cid)
        data = rules()
        return {
            "floor": self.floor,
            "floor_name": limits(self.floor)["name"],
            "label": f"fits the card limits of Bracket {self.floor} or higher",
            "reasons": list(self.reasons),
            "game_changers": sorted(name(c) for c in self.game_changers),
            "fast_mana": sorted(name(c) for c in self.fast_mana),
            "two_card_combos": [{"combo_id": c["combo_id"],
                                 "cards": [name(m) for m in c["members"]],
                                 "produces": c.get("produces") or []}
                                for c in self.two_card_combos],
            "not_checked": list(self.not_checked),
            "game_changers_source": self.gc_source,
            "rules": {"effective": data["effective"], "source": data["source"],
                      "source_url": data.get("source_url", "")},
        }


def _reasons(n_gc: int, n_fast: int, n_pairs: int, floor: int) -> tuple:
    out = []
    if n_fast:
        out.append(f"{n_fast} Permanent Fast Mana card{'s' if n_fast != 1 else ''}")
    if n_gc:
        out.append(f"{n_gc} Game Changer{'s' if n_gc != 1 else ''}")
    if n_pairs:
        out.append(f"{n_pairs} two-card combo{'s' if n_pairs != 1 else ''}")
    if not out:
        out.append("no Game Changers and no two-card combos found")
    return tuple(out)


def _complete_pairs(idx: Index, deck_set, commanders, only=None) -> list:
    """Complete two-card combos in deck_set; `only` limits the search to that card's."""
    found: dict[str, dict] = {}
    for cid in ([only] if only is not None else deck_set):
        for partner, combo in idx.pairs.get(cid, ()):
            if partner in deck_set and combo["combo_id"] not in found:
                if combo_status(combo, deck_set, commanders)["state"] == "complete":
                    found[combo["combo_id"]] = combo
    return sorted(found.values(), key=lambda c: c["combo_id"])


def deck_facts(store, deck_ids, commander_ids=()) -> DeckFacts:
    """Game Changers, fast mana, complete two-card combos and the bracket floor."""
    idx = index(store)
    commanders = frozenset(commander_ids)
    deck_set = frozenset(deck_ids) | commanders
    gc = tuple(sorted(deck_set & idx.game_changers))
    fast = tuple(sorted(deck_set & idx.fast_mana))
    pairs = tuple(_complete_pairs(idx, deck_set, commanders))
    floor = floor_for(len(gc), len(fast), len(pairs))
    not_checked = list(rules().get("not_checked") or [])
    if not store._spellbook:                                     # noqa: SLF001
        not_checked.append("two-card combos (no combo data loaded)")
    elif not idx.templates_known:
        not_checked.append("combo template slots (combo data predates them, so a pair "
                           "counted here may need a third piece)")
    return DeckFacts(deck_set, commanders, gc, fast, pairs, floor,
                     _reasons(len(gc), len(fast), len(pairs), floor), tuple(not_checked),
                     idx.gc_source, rules()["effective"])


@dataclass(frozen=True)
class AddEffect:
    card_id: str
    game_changer: bool
    fast_mana: bool
    completes_two_card: tuple
    floor_after: int
    counts: dict = field(default_factory=dict)


def add_effect(store, facts: DeckFacts, card_id: str) -> AddEffect:
    """What adding one card to the 99 does to the deck's card-limit counts."""
    idx = index(store)
    is_gc = card_id in idx.game_changers and card_id not in facts.deck
    is_fast = card_id in idx.fast_mana and card_id not in facts.deck
    new_pairs: tuple = ()
    if card_id not in facts.deck and card_id in idx.pairs:
        have = {c["combo_id"] for c in facts.two_card_combos}
        new_pairs = tuple(c for c in _complete_pairs(idx, facts.deck | {card_id},
                                                     facts.commanders, only=card_id)
                          if c["combo_id"] not in have)
    counts = {"game_changers": len(facts.game_changers) + is_gc,
              "fast_mana": len(facts.fast_mana) + is_fast,
              "two_card_combos": len(facts.two_card_combos) + len(new_pairs)}
    return AddEffect(card_id, is_gc, is_fast, new_pairs,
                     floor_for(counts["game_changers"], counts["fast_mana"],
                               counts["two_card_combos"]), counts)


def violations(effect: AddEffect, target: int) -> list[str]:
    """Why adding this card breaks the card limits of the bracket the owner is aiming
    for. Empty when it does not. Only limits the card itself pushes on are reported, so a
    deck already over a limit is not blamed on an unrelated card."""
    row = limits(target)
    out: list[str] = []
    if effect.fast_mana and not _within(effect.counts["fast_mana"], row["fast_mana"]):
        out.append("Permanent Fast Mana: Bracket %d allows %s" % (
            target, row["fast_mana"] or "none"))
    if effect.game_changer and not _within(effect.counts["game_changers"], row["game_changers"]):
        out.append("Game Changer %d: Bracket %d allows %s" % (
            effect.counts["game_changers"], target, row["game_changers"] or "none"))
    if effect.completes_two_card and not row["two_card_combos"]:
        out.append(f"completes a two-card combo, which Bracket {target} does not allow")
    return out


def raise_note(store, facts: DeckFacts, effect: AddEffect) -> str | None:
    """Why adding this card raises the deck's bracket floor, in a few words (for a
    suggestion's label), or None when it does not. Names only the limits of the deck's
    current floor that the card itself pushes past, as violations() does."""
    if effect.floor_after <= facts.floor:
        return None
    row = limits(facts.floor)
    why = []
    if effect.fast_mana and not _within(effect.counts["fast_mana"], row["fast_mana"]):
        why.append("Permanent Fast Mana")
    if effect.game_changer and not _within(effect.counts["game_changers"],
                                           row["game_changers"]):
        why.append("Game Changer")
    if effect.completes_two_card and not row["two_card_combos"]:
        others = sorted({(store.get(m) or {}).get("name", m)
                         for combo in effect.completes_two_card for m in combo["members"]
                         if m != effect.card_id})
        names = " and ".join(filter(None, [", ".join(others[:-1]), others[-1]]))
        why.append(("completes a two-card combo with " if len(others) == 1
                    else "completes two-card combos with ") + names)
    head = f"{', '.join(why)}: the deck" if why else "The deck"
    return f"{head} would then fit Bracket {effect.floor_after} or higher"
