"""Who may lead a Commander deck, read from the card file (plan F4).

Comprehensive Rules of 2026-11-06 (simmander/rules/MagicCompRules.txt):

* 903.3  — the commander is a legendary card that is (a) a creature card, (b) a Vehicle
           card, or (c) a Spacecraft card with one or more power/toughness boxes.
* 903.3a — some cards say they can be your commander ("Daretti, Scrap Savant can be
           your commander."); those may lead whatever their type.
* 702.124k — a legendary Background enchantment card is never a commander on its own,
           only beside a commander with "Choose a Background" (see partners, below).
           Owner ruling of 2026-12-22: a Background that is also a legendary creature
           card (Faceless One, the only such card in the card file of 2026-12-22, which
           has "Choose a Background" itself) is a creature card and may lead alone.
* 713.1b / 713.5a — the combined back face of a meld pair exists only as a melded
           permanent on the battlefield; it is never a card in a deck. The card file
           still keeps a standalone record for each of the seven meld results (713.2),
           see `is_meld_result`.

Only the front face counts: a double-faced card is the card its front face describes
before the game, so "Westvale Abbey // Ormendahl, Profane Prince" (a land) may not lead.
Card files built before `card_faces` was kept still carry "A // B" type lines; there the
part before " // " is the front face.

A commander whose text says "If <name> is your commander, choose a color before the game
begins. <name> is the chosen color." (Faceless One, The Prismatic Piper, Clara Oswald in
the card file of 2026-12-22) has whatever color its owner chose. The back end never knows
that choice, so by the owner ruling of 2026-12-22 such a card gives a command zone all
five colors (`commander_identity`), alone or beside its partner or Background.

Partners (702.124): two commanders are allowed only when both carry the same partner
ability (partner, the same "partner—[text]", or "partner with" each other's name), or
one has "Choose a Background" and the other is a legendary Background, or one has
"Doctor's companion" and the other is a Time Lord Doctor with no other creature type.
No ability ever allows more than two.
"""

from __future__ import annotations

import re

_DASH = "—"     # the em dash Scryfall puts between types and subtypes
_REMINDER = re.compile(r"\s*\([^)]*\)\s*$")
# Grist, the Hunger Tide: "As long as Grist isn't on the battlefield, it's a 1/1 Insect
# creature in addition to its other types." It is a creature card in the command zone.
_CREATURE_OFF_BATTLEFIELD = re.compile(r"isn't on the battlefield, it's an? [^.]*\bcreature\b")


def front_face(card: dict | None) -> dict:
    """{name, type_line, oracle_text, power, toughness} of the card's front face."""
    card = card or {}
    faces = card.get("card_faces") or []
    if faces:
        f = faces[0] or {}
        return {"name": f.get("name") or "", "type_line": f.get("type_line") or "",
                "oracle_text": f.get("oracle_text") or "",
                "power": f.get("power"), "toughness": f.get("toughness")}
    name = card.get("name") or ""
    type_line = card.get("type_line") or ""
    return {"name": name.split(" // ", 1)[0], "type_line": type_line.split(" // ", 1)[0],
            "oracle_text": card.get("oracle_text") or "",
            "power": card.get("power"), "toughness": card.get("toughness")}


def _types(type_line: str) -> tuple[set[str], str]:
    """({supertypes and card types}, subtype text) of one face's type line."""
    left, _, right = type_line.partition(_DASH)
    return set(left.split()), right.strip()


def _lines(text: str) -> list[str]:
    """Oracle lines with trailing reminder text removed."""
    return [_REMINDER.sub("", line).strip() for line in text.split("\n")]


def _says_it_can_lead(face: dict) -> bool:
    """903.3a, as the card file words it: "<name> can be your commander." The name is the
    face's full name or, on newer cards, the part before the first comma."""
    full = face["name"]
    names = {full, full.split(",", 1)[0]}
    return any(line in {f"{n} can be your commander." for n in names}
               for line in _lines(face["oracle_text"]))


WUBRG = ("W", "U", "B", "R", "G")


def chooses_its_color(card: dict | None) -> bool:
    """Does the front face say "If <name> is your commander, choose a color before the game
    begins. <name> is the chosen color."? The line may follow an ability word ("Impossible
    Girl — If Clara Oswald is ..."); the name is the face's full name or the part before
    its first comma, as for "can be your commander"."""
    face = front_face(card)
    full = face["name"]
    if not full:
        return False
    lines = _lines(face["oracle_text"])
    for n in {full, full.split(",", 1)[0]}:
        wording = (f"If {n} is your commander, choose a color before the game begins. "
                   f"{n} is the chosen color.")
        if any(wording in line for line in lines):
            return True
    return False


def commander_identity(card: dict | None) -> set[str]:
    """The colors this card gives a command zone it stands in: all five for a card that
    chooses its color (owner ruling of 2026-12-22), else its own color identity."""
    if chooses_its_color(card):
        return set(WUBRG)
    return set((card or {}).get("color_identity") or [])


def is_background(card: dict | None) -> bool:
    """A legendary Background enchantment card (702.124k), by its front face."""
    types, sub = _types(front_face(card)["type_line"])
    return {"Legendary", "Enchantment"} <= types and "Background" in sub.split()


def _may_lead(card: dict | None) -> bool:
    """903.3 / 903.3a on the front face, before the Background rule."""
    face = front_face(card)
    types, sub = _types(face["type_line"])
    if _says_it_can_lead(face):
        return True
    if "Legendary" not in types:
        return False
    if "Creature" in types:
        return True
    subtypes = sub.split()
    if "Vehicle" in subtypes:
        return True
    if "Spacecraft" in subtypes:
        return face["power"] is not None and face["toughness"] is not None
    return any(_CREATURE_OFF_BATTLEFIELD.search(line) for line in _lines(face["oracle_text"]))


def is_meld_result(card: dict | None) -> bool:
    """Is this the card file's standalone record of a meld result (Brisela, Voice of
    Nightmares and the rest of CR 713.2)? Scryfall lists them as Commander-legal, so the
    card file keeps them: an empty mana cost with a mana value above 0 (713.5c sums the
    halves; a card printed with no mana cost has mana value 0 by 202.3a), no card_faces,
    and a plain name. On the card file of 2026-12-22 that shape is exactly the seven
    results 713.2 names. The " // " test spares an old card file's double-faced records,
    which also have an empty top-level mana cost and their front face's mana value; a
    record with no mana_cost field at all is not judged."""
    if not card or "mana_cost" not in card or card.get("card_faces"):
        return False
    return (card["mana_cost"] or "") == "" and (card.get("cmc") or 0) > 0 \
        and " // " not in (card.get("name") or "")


def _creature_card(card: dict | None) -> bool:
    types, _ = _types(front_face(card)["type_line"])
    return "Creature" in types


def is_commander(card: dict | None) -> bool:
    """Can this card be a deck's only commander? See the module docstring: a Background
    leads alone only if it is also a creature card (owner ruling of 2026-12-22)."""
    return (bool(card) and _may_lead(card)
            and not (is_background(card) and not _creature_card(card))
            and not is_meld_result(card))


# ---- two commanders (702.124) -------------------------------------------------

COMMANDER_RULE = ("a commander is a legendary creature, a legendary Vehicle, a legendary "
                  "Spacecraft with power and toughness, or a card that says it can be your "
                  "commander")
PAIR_RULE = ("two commanders must share a partner ability (partner, the same "
             "\"partner—\" text, or \"partner with\" each other), or be a commander with "
             "\"Choose a Background\" and a Background, or a commander with "
             "\"Doctor's companion\" and a Time Lord Doctor")


def partner_abilities(card: dict | None) -> frozenset[tuple[str, str]]:
    """The front face's partner abilities as (kind, detail) pairs:
    ("partner", ""), ("partner_text", "Friends forever"), ("with", "<other card's name>"),
    ("choose_background", ""), ("doctors_companion", "")."""
    out: set[tuple[str, str]] = set()
    for line in _lines(front_face(card)["oracle_text"]):
        if line == "Partner":
            out.add(("partner", ""))
        elif line.startswith("Partner with "):
            out.add(("with", line[len("Partner with "):].strip().lower()))
        elif line.startswith("Partner" + _DASH):
            out.add(("partner_text", line[len("Partner" + _DASH):].strip().lower()))
        elif line == "Friends forever":
            # The wording before the errata (still the printed text of the Secret Lair
            # cards): the same ability as "Partner—Friends forever" (702.124i).
            out.add(("partner_text", "friends forever"))
        elif line == "Choose a Background":
            out.add(("choose_background", ""))
        elif line == "Doctor's companion":
            out.add(("doctors_companion", ""))
    return frozenset(out)


def _legendary_creature(card: dict | None) -> bool:
    types, _ = _types(front_face(card)["type_line"])
    return {"Legendary", "Creature"} <= types


def is_time_lord_doctor(card: dict | None) -> bool:
    """A legendary Time Lord Doctor creature card with no other creature types (702.124m)."""
    _, sub = _types(front_face(card)["type_line"])
    return _legendary_creature(card) and sub == "Time Lord Doctor"


def partner_tokens(card: dict | None) -> tuple[frozenset[str], frozenset[str]]:
    """(seeks, fills): what the card's partner ability asks of the other commander, and
    what the card itself answers to. Two different cards may be a deck's two commanders
    exactly when one's `seeks` shares a word with the other's `fills`: the whole of
    702.124 as two short lists. The API sends both on every card (Store.get, as
    `partner_seeks` and `partner_fills`), so the front end compares them and keeps no copy
    of the rule. "Partner with" names both cards, so it is only met when it is mutual."""
    seeks: set[str] = set()
    fills: set[str] = set()
    abilities = partner_abilities(card)
    leads = bool(abilities) and is_commander(card)
    for kind, detail in abilities:
        if kind == "choose_background":
            if _may_lead(card):
                seeks.add("background")
        elif kind == "doctors_companion":
            if _legendary_creature(card):
                seeks.add("time lord doctor")
        elif leads:
            token = {"partner": "partner", "partner_text": f"partner—{detail}",
                     "with": "partner with: " + " + ".join(
                         sorted((front_face(card)["name"].lower(), detail)))}[kind]
            seeks.add(token)
            fills.add(token)
    if is_background(card):
        fills.add("background")
    if is_time_lord_doctor(card):
        fills.add("time lord doctor")
    return frozenset(seeks), frozenset(fills)


def is_partner_pair(a: dict | None, b: dict | None) -> bool:
    """May these two cards be a deck's two commanders, in either order? (702.124)"""
    if not a or not b:
        return False
    if (a.get("id") or a.get("name")) == (b.get("id") or b.get("name")):
        return False
    (seeks_a, fills_a), (seeks_b, fills_b) = partner_tokens(a), partner_tokens(b)
    return bool(seeks_a & fills_b or seeks_b & fills_a)


def command_zone_problem(cards: list[dict]) -> str | None:
    """Why these cards can't be a deck's command zone, or None when they can."""
    names = [c.get("name") or c.get("id") or "?" for c in cards]
    if not cards:
        return f"no commander given; {COMMANDER_RULE}"
    if len(cards) == 1:
        if is_commander(cards[0]):
            return None
        if is_background(cards[0]):
            return (f"{names[0]} is a Background: it can only be the second commander, "
                    f"beside a commander with \"Choose a Background\"")
        return f"{names[0]} can't be a commander; {COMMANDER_RULE}"
    if len(cards) == 2:
        if is_partner_pair(cards[0], cards[1]):
            return None
        return f"{names[0]} and {names[1]} can't be commanders together; {PAIR_RULE}"
    return f"a deck has at most two commanders (got {len(cards)}: {', '.join(names)})"
