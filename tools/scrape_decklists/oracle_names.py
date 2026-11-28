"""Map names from scraped sources onto our oracle card names (data/cards.json).

Matching mirrors the backend's name index (backend/app/store.py _load_name_index:
lower-cased full name, plus the front face of an `A // B` card) with the corpus
accent fold (load_corpus._norm / scoring.cooccurrence.corpus.norm), so
'Fable of the Mirror-Breaker' (how EDHREC names transforming cards) resolves to
'Fable of the Mirror-Breaker // Reflection of Kiki-Jiki', 'Fire // Ice' resolves to
itself, and 'Lim-Dul's Vault' finds 'Lim-Dûl's Vault'.

An unmatched name is returned unchanged; callers keep it and count it.
"""

from __future__ import annotations

import json
import os
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def norm(name: str) -> str:
    """Accent/case-folded key (same fold as load_corpus._norm)."""
    nfkd = unicodedata.normalize("NFKD", name or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower().strip()


def default_cards_path() -> Path:
    """The live card file on prod ($SIMMANDER_CARDS), else the tracked seed."""
    env = os.environ.get("SIMMANDER_CARDS")
    return Path(env) if env else ROOT / "data" / "cards.json"


class OracleNames:
    def __init__(self, cards: list[dict]):
        self.full: dict[str, str] = {}      # norm(full name) -> oracle name
        self.front: dict[str, str] = {}     # norm(front face) -> oracle name
        self.released: dict[str, str] = {}  # oracle name -> first-printing date (falls back to the kept print's)
        self.type_line: dict[str, str] = {}
        for c in cards:
            name = c.get("name") if isinstance(c, dict) else None
            if not isinstance(name, str) or not name.strip():
                continue
            self.full.setdefault(norm(name), name)
            if " // " in name:
                self.front.setdefault(norm(name.split(" // ", 1)[0]), name)
            # Prefer the FIRST-printing date (prep_cards adds it); fall back to the kept
            # print's date for a cards.json built before that field existed.
            rel = c.get("first_released_at") or c.get("released_at")
            if isinstance(rel, str) and rel:
                self.released[name] = rel[:10]
            tl = c.get("type_line")
            if isinstance(tl, str):
                self.type_line[name] = tl

    @classmethod
    def from_file(cls, path: Path) -> "OracleNames":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data = list(data.values())
        if not isinstance(data, list):
            raise ValueError(f"{path}: expected a list of cards")
        return cls(data)

    def __len__(self) -> int:
        return len(self.full)

    def names(self) -> list[str]:
        return list(self.full.values())

    def match(self, name: str) -> str | None:
        """Oracle name for `name`, or None. Exact full name first, then front face."""
        if not isinstance(name, str) or not name.strip():
            return None
        key = norm(name)
        return self.full.get(key) or self.front.get(key)

    def canonical(self, name: str) -> tuple[str, bool]:
        """(oracle name or `name` unchanged, matched?)."""
        hit = self.match(name)
        return (hit, True) if hit else (name, False)


def load_or_none(path: Path | None) -> OracleNames | None:
    if path is None:
        return None
    try:
        return OracleNames.from_file(path)
    except (OSError, ValueError) as e:
        print(f"[names] cannot read cards file {path}: {e}", file=sys.stderr)
        return None
