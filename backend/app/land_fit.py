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
  search for "a basic land card" names no type and is not judged here. One for basics
  "that share a land type" (Myriad Landscape) finds no pair in a colorless deck: Wastes has
  no land type.
* A land whose every colored mana may be spent on certain spells only (Secluded Courtyard,
  Sliver Hive) is for a deck built on those spells, which these tools cannot see. Never.
* A land that adds an "amount of mana of that color" is played for the amount. By devotion
  (Nykthos) it fits a one-color deck alone: 24% of them play it, 3% at two colors, 1%
  beyond. By the creatures of one type (Three Tree City) it is for a deck built on that
  type, like the lands above. Never.
* A land that becomes one basic land type (Multiversal Passage, Thran Portal) fits from two
  colors on: Wastes has no type to choose, and in a one-color deck a basic does the same job.
* Any other land that makes a color outside the deck's (its `produced_mana` in
  Store.land_meta: City of Brass makes all five, Urborg, Tomb of Yawgmoth black) fits only
  when it makes four or more of the deck's own: with fewer, lands without its drawback do the
  job. Two are enough for one that asks nothing in return, a color "an opponent controls
  could produce" (Exotic Orchard). Without that list the land is judged by its text alone.

Checked on 3,250 real decks with their lands hidden (2026-12-22): of the 29 nonbasics "Fill
in my lands" adds, two-color decks play 6.9, three-color 9.0, four-color 8.1. When it took
only lands of the deck's own colors: 6.7, 8.7, 7.7; with two own colors enough for any land:
6.2, 8.3, 8.1.

Only the front face counts (commanders.front_face). A card with no text fits.
"""

from __future__ import annotations

import re

from .commanders import WUBRG, front_face

ANY_COLOR_MIN = 4            # own colors a land that also makes others must make
OPPONENT_COLOR_MIN = 2       # the same for Exotic Orchard's kind
COMMANDER_COLORS_MANA = "one mana of any color in your commander's color identity"
# The search clause runs to ", put" ("..., put it onto the battlefield") or the sentence end.
_SEARCH = re.compile(r"search your library for (.*?)(?:, put\b|\.|$)", re.IGNORECASE | re.MULTILINE)
_BASIC_TYPE_COLOR = {"Plains": "W", "Island": "U", "Swamp": "B", "Mountain": "R", "Forest": "G"}
_COLORED_MANA = re.compile(r"\bAdd [^.]*(?:\bcolors?\b|\bany type\b|\{[WUBRG]\})")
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


def only_for_certain_spells(text: str) -> bool:
    """Does every ability that adds colored mana say what that mana may be spent on?"""
    adds = [line for line in text.split("\n") if _COLORED_MANA.search(line)]
    return bool(adds) and all("Spend this mana only" in line for line in adds)


def land_fits(card: dict | None, ci: set[str], meta: dict | None = None) -> bool:
    """May a land tool offer this land to a deck whose command zone has colors `ci`? The
    rules of the module docstring; `meta` is the land's entry in Store.land_meta. The
    caller checks color identity and price."""
    text = front_face(card)["oracle_text"]
    if COMMANDER_COLORS_MANA in text:
        return len(ci) >= 2                     # its list names all five; it makes only `ci`
    found = fetchable_colors(card)
    if (found and not found & ci) or (not ci and "share a land type" in text):
        return False
    if only_for_certain_spells(text):
        return False
    makes = {c for c in (meta or {}).get("produced_mana") or [] if c in WUBRG}
    if "amount of mana of that color" in text:
        return len(ci) == 1 and "devotion to that color" in text
    if "choose a basic land type" in text.lower():
        return len(ci) >= 2                     # its list of colors is empty
    if makes <= ci:
        return True
    opponents = "an opponent controls could produce" in text
    return len(makes & ci) >= (OPPONENT_COLOR_MIN if opponents else ANY_COLOR_MIN)
