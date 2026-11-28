"""Name -> card resolution for the serving API (oracle names + oracle ids).

Card names in the corpus, EDHREC tables, spellbook and precons are free text.
They resolve here the same way the Store does (lower-cased full name, then the
front face of `A // B`), plus an accent-folded fallback (the corpus loader's
fold). Unresolved names are served as given with oracle_id null and an
`oracle_id_reason`, never dropped.
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Iterable

UNKNOWN_ORACLE = "name not found in the Scryfall oracle card data (cards.json)"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_PARTNER_WITH = re.compile(r"Partner with ([^\n(]+?)\s*(?:\(|\n|$)")
# "A deck can have any number of cards named Relentless Rats." /
# "A deck can have up to seven cards named Seven Dwarves." / "... up to nine ... Nazgûl."
_MULTI_COPY = re.compile(r"a deck can have (?:any number of|up to [\w-]+) cards named", re.I)


def fold(name: str) -> str:
    nfkd = unicodedata.normalize("NFKD", name or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower().strip()


def is_uuid(s: str) -> bool:
    return bool(_UUID.match(s or ""))


def front_type(card: dict) -> str:
    return (card.get("type_line") or "").split(" // ", 1)[0]


def is_land(card: dict) -> bool:
    """Front face is a land (MDFC spell // land counts as a spell, as in deck stats)."""
    return "Land" in front_type(card)


def is_basic_land(card: dict) -> bool:
    t = front_type(card)
    return "Basic" in t and "Land" in t


def is_multi_copy(card: dict) -> bool:
    """Rules text lets a deck run more than one copy (any number / up to N)."""
    return bool(_MULTI_COPY.search(card.get("oracle_text") or ""))


def singleton_exact(card: dict) -> bool:
    """Commander's singleton rule fixes this card's quantity at 1 when present."""
    return not is_basic_land(card) and not is_multi_copy(card)


def partner_kind(card: dict | None) -> str | None:
    """null | partner | partner_with | friends_forever | background | doctors_companion."""
    if card is None:
        return None
    kws = set(card.get("keywords") or [])
    if "Partner with" in kws:
        return "partner_with"
    if "Partner" in kws:
        return "partner"
    if "Friends forever" in kws:
        return "friends_forever"
    if "Choose a Background" in kws or "Background" in front_type(card):
        return "background"
    if "Doctor's companion" in kws or "Doctor" in front_type(card).split(" — ", 1)[-1].split():
        return "doctors_companion"
    return None


class CardIndex:
    def __init__(self, cards: Iterable[dict]):
        self._by_key: dict[str, dict] = {}
        self._by_fold: dict[str, dict] = {}
        self._by_oracle: dict[str, dict] = {}
        cards = [c for c in cards if c.get("name")]
        for c in cards:                       # full names win over front faces
            self._by_key.setdefault(c["name"].lower(), c)
            self._by_fold.setdefault(fold(c["name"]), c)
            if c.get("oracle_id"):
                self._by_oracle.setdefault(c["oracle_id"].lower(), c)
        for c in cards:
            if " // " in c["name"]:
                front = c["name"].split(" // ", 1)[0]
                self._by_key.setdefault(front.lower(), c)
                self._by_fold.setdefault(fold(front), c)

    @classmethod
    def from_json(cls, path: Path) -> "CardIndex":
        if not Path(path).exists():
            return cls([])
        with Path(path).open(encoding="utf-8") as fh:
            data = json.load(fh)
        cards = data["data"] if isinstance(data, dict) and "data" in data else data
        return cls(cards)

    def __len__(self) -> int:
        return len(self._by_key)

    def resolve(self, name: str | None) -> dict | None:
        if not name:
            return None
        s = name.strip()
        if is_uuid(s):
            return self._by_oracle.get(s.lower())
        return self._by_key.get(s.lower()) or self._by_fold.get(fold(s))

    def canonical(self, name: str) -> tuple[str, str | None]:
        """(oracle name, oracle_id) — or (name as given, None) when unknown."""
        card = self.resolve(name)
        if card is None:
            return name, None
        return card["name"], card.get("oracle_id")

    def canon_name(self, name: str) -> str:
        card = self.resolve(name)
        return card["name"] if card else name

    def ref(self, name: str) -> dict:
        """{name, oracle_id} plus oracle_id_reason when the id is unknown."""
        n, oid = self.canonical(name)
        out = {"name": n, "oracle_id": oid}
        if oid is None:
            out["oracle_id_reason"] = UNKNOWN_ORACLE
        return out

    @staticmethod
    def variants(name: str) -> list[str]:
        """Spellings a stored row may use for this card: full name + front face."""
        out = [name]
        if " // " in name:
            out.append(name.split(" // ", 1)[0])
        return out

    def key_part(self, name: str) -> str:
        """A commander's key component: its oracle_id, or its name when unknown."""
        return self.canonical(name)[1] or name

    def commander_info(self, name: str) -> dict:
        card = self.resolve(name)
        info = self.ref(name)
        kind = partner_kind(card)
        pw = None
        if card is not None and kind == "partner_with":
            m = _PARTNER_WITH.search(card.get("oracle_text") or "")
            if m:
                pw = self.ref(m.group(1).strip())
        info.update({
            "color_identity": list(card.get("color_identity") or []) if card else None,
            "partner_kind": kind,
            "partner_with": pw,
            "partner_pair_key": ("+".join(sorted([self.key_part(info["name"]),
                                                  self.key_part(pw["name"])]))
                                 if pw else None),
        })
        return info

    def compatible_partner(self, commander: str, other: str) -> bool:
        """Could `other` legally share the command zone with `commander` (rules text
        only: partner / partner with / friends forever / background / doctor)?"""
        a, b = self.resolve(commander), self.resolve(other)
        if a is None or b is None or a["name"] == b["name"]:
            return False
        ka, kb = partner_kind(a), partner_kind(b)
        if ka is None or kb is None:
            return False
        if ka == "partner_with":
            m = _PARTNER_WITH.search(a.get("oracle_text") or "")
            return bool(m) and self.canon_name(m.group(1).strip()) == b["name"]
        if ka in ("partner", "friends_forever"):
            return kb == ka
        if ka == "background":
            a_bg, b_bg = "Background" in front_type(a), "Background" in front_type(b)
            return kb == "background" and a_bg != b_bg
        if ka == "doctors_companion":
            a_doc = "Doctor's companion" in (a.get("keywords") or [])
            b_doc = "Doctor's companion" in (b.get("keywords") or [])
            return kb == "doctors_companion" and a_doc != b_doc
        return False
