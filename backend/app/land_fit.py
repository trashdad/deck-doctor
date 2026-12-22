"""Which nonbasic lands the land tools may offer a deck, by each card's own text in the card
file and the mana it makes (review item Q10 of 2026-12-22). One rule, land_fits, for "Fill
in my lands" (manabase.fill_lands) and the lands of "Complete my deck" (doctor._add_lands).

* A land that adds "one mana of any color in your commander's color identity" (Command
  Tower, Path of Ancestry, Opal Palace, Hidden Hideout in the card file of 2026-12-22)
  makes only the deck's own colors, so it fits any deck of two or more colors. Its
  produced-mana list names all five, which is why the price data alone refused it. In a
  one-color deck a basic does the same job, and a colorless deck gets no mana from it.
* A land whose "Search your library for ..." names basic land types (Flooded Strand: "a
  Plains or Island card") fits only a deck with a color one of those types makes. A
  search for "a basic land card" names no type and is not judged here.
* A land that makes a color outside the deck's (its `produced_mana` in Store.land_meta: City
  of Brass, Exotic Orchard make all five, Urborg, Tomb of Yawgmoth black) fits only when it
  makes two or more of the deck's own: that is what such a land is for. In a one-color deck
  a basic does its job. Without that list the land is judged by its text alone.

Only the front face counts (commanders.front_face). A card with no text fits.
"""

from __future__ import annotations

import re

from .commanders import WUBRG, front_face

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


def land_fits(card: dict | None, ci: set[str], meta: dict | None = None) -> bool:
    """May a land tool offer this land to a deck whose command zone has colors `ci`? The
    three rules of the module docstring; `meta` is the land's entry in Store.land_meta. The
    caller checks color identity and price."""
    if taps_for_commander_colors(card):
        return len(ci) >= 2                     # its list names all five; it makes only `ci`
    found = fetchable_colors(card)
    if found and not found & ci:
        return False
    makes = {c for c in (meta or {}).get("produced_mana") or [] if c in WUBRG}
    return makes <= ci or len(makes & ci) >= 2
