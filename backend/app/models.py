"""Pydantic models — the data contract shared (in shape) with the frontend TS types.

Keep these in lockstep with frontend/src/lib/types.ts.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ImageUris(BaseModel):
    normal: str | None = None


class Card(BaseModel):
    id: str
    name: str
    cmc: float = 0
    type_line: str = ""
    oracle_text: str = ""
    colors: list[str] = []
    color_identity: list[str] = []
    power: str | None = None
    toughness: str | None = None
    keywords: list[str] = []
    image_uris: ImageUris | None = None
    # Enriched from the score store when available.
    ier: float | None = None
    mechanic_tags: list[str] = []
    # Fine-grained semantic tags (e:gain_life, k:lifelink, …) — the SAME vocabulary
    # the template themes are defined in, so the Engine Board can match a card to a
    # theme/engine. Distinct from mechanic_tags (coarse zone classes).
    semantic_tags: list[str] = []
    # True if this card can reasonably end the game on its own (a win condition).
    wincon: bool = False
    # Commander popularity = number of corpus decks led by this card (commanders only).
    deck_count: int | None = None
    # A Game Changer under the bracket rules (app/brackets.py): the card file's Scryfall
    # flag, or the rules file's dated list when the card file predates the flag.
    game_changer: bool = False
    # May lead a deck on its own (app/commanders.is_commander). The front end reads this
    # instead of keeping its own copy of the rule.
    is_commander: bool = False
    # The colors this card gives a command zone it stands in, WUBRG order
    # (app/commanders.commander_identity): all five for a card that chooses its color,
    # such as Faceless One; else its color identity. None on card objects built without
    # the Store; the front end then falls back to color_identity.
    commander_identity: list[str] | None = None
    # What the card pairs by as one of two commanders (app/commanders.partner_tokens): two
    # different cards may lead a deck together when one's partner_seeks shares a word with
    # the other's partner_fills. Both empty: it never has a partner. None on card objects
    # built without the Store.
    partner_seeks: list[str] | None = None
    partner_fills: list[str] | None = None


class PairScore(BaseModel):
    a: str
    b: str
    ier_a: float
    ier_b: float
    css: float
    der: float
    lift: bool
    relationship: dict | None = None
    cooccurrence: dict | None = None


class SynergyEdge(BaseModel):
    card_a: str
    card_b: str
    css: float
    der: float
    lift: bool


class Reason(BaseModel):
    signal: str
    detail: str
    value: float


class Suggestion(BaseModel):
    card: Card
    score: float
    reasons: list[Reason] = []
    # Set when adding the card would raise the deck's bracket floor (app/brackets.py):
    # the new floor and why, e.g. "Game Changer: the deck would then fit Bracket 3 or
    # higher". None otherwise, and from a back end that predates the note.
    raises_floor_to: int | None = None
    floor_reason: str | None = None


class SuggestionResponse(BaseModel):
    tier: str  # "edhrec" | "cooccurrence" | "color_staple"
    suggestions: list[Suggestion]
    # Two lists, each scored for its own job (plan F7), and lands apart. Defaults keep
    # a response built without them (an older recommend) valid.
    core: list[Suggestion] = []      # what most decks of this commander play: inclusion
    # "edhrec"; without a page "similar_decks" (what the decks most like this one play),
    # "commander_decks" (nothing chosen yet: what the commander's own decks play) or, when
    # there are none, "color_staple" (generic fallback)
    core_source: str | None = None
    fits: list[Suggestion] = []      # what goes with this deck; never repeats core
    lands: list[Suggestion] = []     # non-basic lands, by the front face


# ---- Card Upgrade Finder (replace-this-card-with-a-better-one) ----
class UpgradeOption(BaseModel):
    card: Card
    score: float
    efficiency_gain: float | None  # candidate IER - target IER; None if either is unknown
    similarity: float          # 0..1 functional similarity to the target
    reasons: list[Reason] = []


class UpgradeResponse(BaseModel):
    target: Card | None
    options: list[UpgradeOption]


class SweepSwap(BaseModel):
    target: Card
    weakness: float                # cut contribution score (lower = weaker)
    weakness_reasons: list[Reason] = []
    options: list[UpgradeOption] = []


class UpgradeSweepResponse(BaseModel):
    swaps: list[SweepSwap]


class RelationshipNeighbor(BaseModel):
    card: Card
    metric: float


class EngineGroup(BaseModel):
    engine_id: str
    kind: str
    asserted: bool
    candidate: bool
    members: list[Card]


class DeckEntry(BaseModel):
    id: str
    zone: str = "Unsorted"
    # 1..99 copies: 0 / negative were silently treated as 1 copy, and an unbounded
    # value let one entry expand into thousands of cards (review 2026-11-24 M4).
    quantity: int = Field(1, ge=1, le=99)


class DeckRequest(BaseModel):
    commander_id: str | None = None
    # Far above any deck or pile: several endpoints read the database once per line.
    cards: list[DeckEntry] = Field(max_length=1000)
    # Optional composition quotas (doctor keys: land/ramp/card_draw/removal/board_wipe)
    # set by the active template; /deck/complete fills toward these when present.
    template: dict[str, int] | None = None


# ---- Template system + dual-theme composite ----
class TemplateInfo(BaseModel):
    id: str
    name: str
    source: str
    counts: dict[str, int]
    notes: str = ""


class ThemeInfo(BaseModel):
    id: str
    label: str
    tags: list[str]


class TemplatesResponse(BaseModel):
    templates: list[TemplateInfo]
    themes: list[ThemeInfo]


class ThemeSuggestRequest(BaseModel):
    commander_id: str
    themes: list[str] = []
    free_text: str = ""
    # Optional, as on DeckRequest: entries in the "Commanders" zone join commander_id in
    # the command zone (a partner or a Background); other entries are ignored. Bodies
    # without it are one commander, as before.
    cards: list[DeckEntry] = []


class ThemeSuggestion(BaseModel):
    card: Card
    score: float
    themes_matched: int


class ThemeSuggestResponse(BaseModel):
    cards: list[ThemeSuggestion]
    total: int
    has_more: bool


# ---- SP6: deck persistence ----
class DeckSummary(BaseModel):
    id: str
    name: str
    commander_id: str | None = None
    card_count: int
    updated_at: str


class DeckSave(BaseModel):
    name: str
    commander_id: str | None = None
    cards: list[DeckEntry] = []


class DeckCardOut(BaseModel):
    card: Card
    zone: str = "Utility"
    quantity: int = 1


class DeckDetail(BaseModel):
    id: str
    name: str
    commander_id: str | None = None
    created_at: str
    updated_at: str
    cards: list[DeckCardOut]


class ImportRequest(BaseModel):
    text: str
    name: str = "Imported deck"


class ImportResult(BaseModel):
    deck: DeckDetail
    unresolved: list[str] = []


# ---- parse-import (working-deck importer) -----------------------------------

class ParseImportRequest(BaseModel):
    text: str


class ParseImportUnresolved(BaseModel):
    line: str
    name: str
    quantity: int
    suggestions: list[Card] = []


class ParseImportResolved(BaseModel):
    card: Card
    zone: str
    quantity: int


class ParseImportResult(BaseModel):
    resolved: list[ParseImportResolved] = []
    unresolved: list[ParseImportUnresolved] = []
    commander_id: str | None = None


# ---- SP7: Commander Spellbook ----
class SpellbookCombo(BaseModel):
    combo_id: str
    identity: str = ""
    popularity: int | None = None
    description: str = ""
    produces: list[str] = []
    mana_needed: str = ""
    members: list[Card]
    # Plan F2: template slots still to fill besides the named cards ("Creature with
    # haste"), named copies beyond one, and whether this is a two-card combo (two named
    # cards and nothing else), which the brackets allow only from Bracket 4.
    templates: list[str] = []
    extra_copies: int = 0
    two_card: bool = False


class NearCombo(BaseModel):
    combo: SpellbookCombo      # combo.templates: what it needs besides `missing`
    missing: Card


class DeckCombos(BaseModel):
    complete: list[SpellbookCombo]
    near: list[NearCombo]
    # every named card is in the deck, but a template slot or a further copy is not
    needs_template: list[SpellbookCombo] = []
    # False: the combo tables predate template slots, so none are listed and any combo
    # here may still need another piece
    templates_known: bool = True


# ---- SP8: deck doctor ----
class CompletionAdd(BaseModel):
    card: Card
    zone: str
    quantity: int = 1
    reason: str = ""


class CompleteResponse(BaseModel):
    added: list[CompletionAdd]
    final_size: int
    # What the deck already had too many of: lands beyond the template's (/deck/complete only,
    # None from /deck/lands), and other cards beyond those that fit beside the template's
    # lands. Neither tool fills past 100, so they come out of what it adds.
    lands_over: int | None = None
    nonlands_over: int | None = None


class Cut(BaseModel):
    card: Card
    contribution: float
    reasons: list[Reason] = []
    # Why the card is weak in this deck, as a sentence; the to_100 mode adds the role and
    # the curve. None from an older back end's default mode.
    reason: str | None = None
    # Set only by /deck/cuts?to_100=true (cut_to_100.py); None in the default mode.
    role: str | None = None
    role_before: int | None = None
    quota_after: int | None = None
    quota: int | None = None
    curve_bin: int | None = None
    curve_before: int | None = None
    curve_after: int | None = None
    curve_ideal: float | None = None
    breaks_quota: bool | None = None


class CutsResponse(BaseModel):
    cuts: list[Cut]
    # to_100 mode only: cards over 100, cuts requested, cuts that could not be found.
    over_by: int | None = None
    target: int | None = None
    shortfall: int | None = None
    # to_100 mode only: request ids the card store does not know (not counted toward 100).
    unknown_ids: list[str] | None = None


# ---- SP9: synergy graph ----
class GraphNode(BaseModel):
    id: str
    name: str
    ier: float | None = None
    category: str
    image: str | None = None


class GraphEdge(BaseModel):
    a: str
    b: str
    kind: str  # "combo" | "synergy" | "cooccurrence"
    weight: float


class GraphResponse(BaseModel):
    nodes: list[GraphNode]
    edges: list[GraphEdge]


class CurveBucket(BaseModel):
    cmc: int
    count: int


class Vital(BaseModel):
    label: str
    score: int  # 0–100


class DeckDiagnosis(BaseModel):
    score: int          # 0–100 overall Diagnosis
    verdict: str        # CRITICAL | UNSTABLE | FAIR | STABLE | OPTIMAL | "—"
    vitals: list[Vital]


class BracketCombo(BaseModel):
    combo_id: str
    cards: list[str]
    produces: list[str] = []


class BracketRulesSource(BaseModel):
    effective: str
    source: str
    source_url: str = ""


class BracketFloor(BaseModel):
    """brackets.DeckFacts.as_dict: the lowest bracket whose card limits the deck fits.
    A floor, never a verdict: speed and intent are not checked, nor is anything in
    `not_checked`."""
    floor: int
    floor_name: str
    label: str                 # "fits the card limits of Bracket N or higher"
    reasons: list[str]
    game_changers: list[str]
    fast_mana: list[str]
    two_card_combos: list[BracketCombo]
    not_checked: list[str]
    game_changers_source: str  # "card file" | "list saved <date>"
    rules: BracketRulesSource


class BracketHandCheck(BaseModel):
    """Cards whose wording matches something the floor does not count. Not part of the
    floor and never moves it."""
    topic: str                 # "extra turns" | "mass land denial"
    cards: list[str]
    note: str


class DeckAnalysis(BaseModel):
    card_count: int
    mana_curve: list[CurveBucket]
    color_pips: dict[str, int]
    type_counts: dict[str, int]
    # DeckCheck-style gauges.
    efficiency: float          # 0–10 (mean IER scaled)
    impact: float              # 0–10 (top-end synergy density)
    average_playability: float  # 0–100 %
    score: int                 # 0–1000
    # Kept for old clients: bracket_floor.floor and bracket_floor.reasons.
    bracket: int               # 1–5, a floor: "fits the card limits of Bracket N or higher"
    bracket_reasons: list[str]
    bracket_floor: BracketFloor | None = None
    bracket_check_by_hand: list[BracketHandCheck] = []
    top_synergies: list[SynergyEdge]
    # Deckstats-style probability that you draw >=1 of a key category by a turn.
    keepable_hand_pct: float
