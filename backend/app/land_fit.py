"""Which nonbasic lands the land tools may offer a deck, by each card's own text in the card
file (review item Q10 of 2026-12-22). Used by "Fill in my lands" (manabase.fill_lands) and
the lands of "Complete my deck" (doctor._add_lands).

* A land that adds "one mana of any color in your commander's color identity" (Command
  Tower, Path of Ancestry, Opal Palace, Hidden Hideout in the card file of 2026-12-22)
  makes only the deck's own colors, so it fits any deck of two or more colors. Its
  produced-mana list names all five, which is why the price data alone refused it. In a
  one-color deck a basic does the same job, and a colorless deck gets no mana from it.
* A land whose "Search your library for ..." names basic land types (Flooded Strand: "a
  Plains or Island card") fits only a deck with a color one of those types makes. A
  search for "a basic land card" names no type and is not judged here.

Only the front face counts (commanders.front_face). A card with no text fits.
"""

from __future__ import annotations

import re

from .commanders import front_face

COMMANDER_COLORS_MANA = "one mana of any color in your commander's color identity"
# The search clause runs to ", put" ("..., put it onto the battlefield") or the sentence end.
_SEARCH = re.compile(r"search your library for (.*?)(?:, put\b|\.|$)", re.IGNORECASE | re.MULTILINE)
_BASIC_TYPE_COLOR = {"Plains": "W", "Island": "U", "Swamp": "B", "Mountain": "R", "Forest": "G"}
_BASIC_TYPE = re.compile(r"\b(" + "|".join(_BASIC_TYPE_COLOR) + r")\b")


def taps_for_commander_colors(card: dict | None) -> bool:
    """Does it add "one mana of any color in your commander's color identity"?"""
    return COMMANDER_COLORS_MANA in front_face(card)["oracle_text"]


def fetchable_colors(card: dict | None) -> set[str]:
    """Colors of the basic land types its searches name; empty when they name none."""
    out: set[str] = set()
    for clause in _SEARCH.findall(front_face(card)["oracle_text"]):
        out |= {_BASIC_TYPE_COLOR[t] for t in _BASIC_TYPE.findall(clause)}
    return out


def land_fits(card: dict | None, ci: set[str]) -> bool:
    """May a land tool offer this land to a deck whose command zone has colors `ci`?
    Only the two text rules of the module docstring; the caller keeps its own checks
    (color identity, price, produced mana)."""
    if taps_for_commander_colors(card):
        return len(ci) >= 2
    found = fetchable_colors(card)
    return not found or bool(found & ci)
