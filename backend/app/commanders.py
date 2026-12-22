"""Who may lead a Commander deck, read from the card file (plan F4).

Comprehensive Rules of 2026-11-06 (simmander/rules/MagicCompRules.txt):

* 903.3  — the commander is a legendary card that is (a) a creature card, (b) a Vehicle
           card, or (c) a Spacecraft card with one or more power/toughness boxes.
* 903.3a — some cards say they can be your commander ("Daretti, Scrap Savant can be
           your commander."); those may lead whatever their type.
* 702.124k — a legendary Background enchantment card is never a commander on its own,
           only beside a commander with "Choose a Background" (see partners, below).

Only the front face counts: a double-faced card is the card its front face describes
before the game, so "Westvale Abbey // Ormendahl, Profane Prince" (a land) may not lead.
Card files built before `card_faces` was kept still carry "A // B" type lines; there the
part before " // " is the front face.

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


def is_commander(card: dict | None) -> bool:
    """Can this card be a deck's only commander? See the module docstring."""
    return bool(card) and _may_lead(card) and not is_background(card)
