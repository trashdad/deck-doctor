"""FastAPI app for the Simmander deckbuilder.

Every read is an O(1) lookup against the in-memory card map or the indexed
SQLite synergy store — no live model inference, per Doc A.
"""

from __future__ import annotations

import logging

import psycopg2
import psycopg2.errors
import psycopg2.pool
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse

from typing import Literal

from . import config
from .analysis import analyze
from .diagnosis import diagnose
from .decks import get_userdecks
from .doctor import TEMPLATE as DOCTOR_TEMPLATE, complete_deck, suggest_cuts
from .cut_to_100 import cut_to_100, validate_template as validate_cut_template
from .manabase import fill_lands, land_room
from .graph import deck_graph
from .importer import parse_decklist, parse_decklist_rich
from .models import (Card, CompleteResponse, CutsResponse, DeckAnalysis, DeckCombos,
                     DeckDetail, DeckDiagnosis, DeckRequest, DeckSave, DeckSummary, EngineGroup,
                     GraphResponse, ImportRequest, ImportResult, PairScore,
                     ParseImportRequest, ParseImportResult,
                     RelationshipNeighbor, SpellbookCombo, SuggestionResponse,
                     TemplatesResponse, ThemeSuggestRequest, ThemeSuggestResponse,
                     UpgradeResponse, UpgradeSweepResponse)
from . import brackets, db
from .auth import current_user, require_local_or_admin, require_user
from .store import MissingTables, Store, get_store
from .commanders import COMMANDER_RULE, command_zone_problem, commander_identity
from .suggest import recommend
from . import suggest as suggest_module
from .upgrade import find_upgrades, upgrade_sweep
from .templates import TEMPLATES, THEMES, theme_suggest
from .export import ExportRow, to_archidekt_csv, to_manapool, to_moxfield_csv, to_text
from .ier import ier_breakdown
from .pivot import PivotResponse, find_pivots
from .v1_simmander.router import router as simmander_v1_router


def _command_zone(store, req: DeckRequest | ThemeSuggestRequest,
                  required: bool = True) -> list[str]:
    """The command zone as [commander_id, *partners]: `commander_id` plus every other card
    the body puts in the "Commanders" zone (a partner or a Background); ids the Store does
    not know are left out. 400 unless they may lead a deck together (app/commanders.py).
    Without a commander_id: 400 when `required`, else []."""
    if not req.commander_id:
        if required:
            raise HTTPException(400, f"commander_id is required; {COMMANDER_RULE}")
        return []
    ids = [req.commander_id] + [e.id for e in req.cards if e.zone == "Commanders"]
    zone = [cid for cid in dict.fromkeys(ids)
            if cid == req.commander_id or store.get(cid) is not None]
    cards = [store.get(cid) for cid in zone]
    if cards[0] is None:
        raise HTTPException(400, f"commander_id {req.commander_id!r} is not a known card")
    problem = command_zone_problem(cards)
    if problem:
        raise HTTPException(400, problem)
    return zone


def _template(req: DeckRequest) -> dict[str, int]:
    """The quotas asked for over the default ones; 422 on an unknown role or a negative
    number."""
    try:
        validate_cut_template(req.template)
    except ValueError as exc:
        raise HTTPException(422, f"template: {exc}") from exc
    return {**DOCTOR_TEMPLATE, **(req.template or {})}


def _copies(req: DeckRequest, zone: list[str]) -> list[str]:
    """The deck outside the command zone, one id per copy (`quantity` of each entry): the
    land tools count basics by quantity, so a finished deck holds exactly 100 cards."""
    return [e.id for e in req.cards if e.id not in zone for _ in range(e.quantity)]


def _deck_detail(store: Store, deck: dict) -> dict:
    """Resolve a stored deck's card ids to Card objects (drop unresolvable). The caller gets
    the Store before it writes: one that cannot be built must fail before a deck is saved."""
    cards = []
    for row in deck["cards"]:
        card = store.get(row["card_id"])
        if card is None:
            continue
        cards.append({"card": card, "zone": row["zone"], "quantity": row["quantity"]})
    return {
        "id": deck["id"], "name": deck["name"], "commander_id": deck["commander_id"],
        "created_at": deck["created_at"], "updated_at": deck["updated_at"],
        "cards": cards,
    }

_ROADMAP = "docs/superpowers/plans/2026-06-10-sp6-sp11-roadmap.md"


def _not_implemented(phase: str, section: str) -> HTTPException:
    return HTTPException(501, f"{phase} not implemented — see {_ROADMAP} {section}")

app = FastAPI(title="Deck Doctor API", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(simmander_v1_router)

log = logging.getLogger("deckdoctor")
DATABASE_UNAVAILABLE = ("The database could not be reached just now, so nothing was loaded "
                        "or saved. Please try again in a minute.")


# The database errors that mean "could not read it now": no connection or a dropped one,
# a statement timeout, an exhausted pool, a table or column missing (a reload in
# progress, or a required table absent). Others (a unique key broken by a deck save,
# bad data) are not cured by trying again and stay what they were: a 500.
DATABASE_UNAVAILABLE_ERRORS = (psycopg2.OperationalError, psycopg2.InterfaceError,
                               psycopg2.pool.PoolError, psycopg2.errors.UndefinedTable,
                               psycopg2.errors.UndefinedColumn)


async def database_unavailable(_request: Request, exc: Exception) -> JSONResponse:
    """A database error is an error, not an empty answer: db.query raises, and a request
    that meets one of DATABASE_UNAVAILABLE_ERRORS (a busy or broken database, a reload in
    progress, the Store failing to build) answers 503 with a plain sentence. Only the
    error's type is logged: the driver's message can carry connection details."""
    log.warning("database unavailable: %s", type(exc).__name__)
    return JSONResponse(status_code=503, content={"detail": DATABASE_UNAVAILABLE},
                        headers={"Retry-After": "30"})


for _error in DATABASE_UNAVAILABLE_ERRORS:
    app.add_exception_handler(_error, database_unavailable)


@app.get("/health")
def health():
    """"ok" with the Store's counts. 503 when the Store cannot be built; when that is
    because required tables are absent, `missing_tables` names them. `similar_decks` is
    optional: whatever its status, the answer stays "ok" (Store.similar_status)."""
    try:
        store = get_store()
    except MissingTables as exc:
        log.warning("health: %s", exc)            # table names only (store.REQUIRED_TABLES)
        return JSONResponse(status_code=503, headers={"Retry-After": "30"},
                            content={"status": "unavailable", "detail": DATABASE_UNAVAILABLE,
                                     "missing_tables": exc.tables})
    return {
        "status": "ok",
        "scores_loaded": store.scores_loaded,
        "cards": len(store._cards),
        "edhrec_commanders": len(store._edhrec),
        "spellbook_combos": len(store._spellbook),
        "engines": len(store._engines),
        "similar_decks": store.similar_status(),
    }


@app.post("/admin/reload", dependencies=[Depends(require_local_or_admin)])
def admin_reload() -> dict:
    """Hot-reload the in-memory Store from disk (no restart).

    The offline pipeline (scrape → load_corpus → build_relationships →
    build_cooccurrence → import_spellbook) rewrites the sqlite stores; calling this
    drops the cached singleton so the next request rebuilds it. This is how newly
    scraped decks become visible to live recommendations — see deploy/refresh_corpus.sh.
    """
    get_store.cache_clear()
    db.reset_pool()       # reconnect so a fresh load_to_postgres run is picked up
    store = get_store()
    return {
        "status": "reloaded",
        "cards": len(store._cards),
        "edhrec_commanders": len(store._edhrec),
        "spellbook_combos": len(store._spellbook),
        "engines": len(store._engines),
        "similar_decks": store.similar_status(),
    }


@app.get("/auth/me")
def auth_me(request: Request) -> dict:
    """Current user from the shared session cookie, or null (anonymous). 200 always."""
    return {"user": current_user(request)}


@app.get("/cards", response_model=list[Card])
def search_cards(
    q: str = "",
    colors: str = "",
    type: str = "",
    oracle: str = "",
    max_cmc: float | None = None,
    commander_id: str | None = None,
    limit: int = Query(60, le=200),
) -> list[dict]:
    """Card search, most-popular first. `q` = name substring, `oracle` = oracle-text
    substring (Scryfall-style); both compose with `colors`. Pass `commander_id` to
    rank by that commander's EDHREC inclusion (empty query = top cards for them)."""
    return get_store().search(
        q=q, colors=colors, type_q=type, oracle=oracle, max_cmc=max_cmc,
        commander_id=commander_id, limit=limit)


@app.get("/cards/commanders", response_model=list[Card])
def commanders(
    q: str = "",
    colors: str = "",
    sort: Literal["popularity", "name", "ier"] = "popularity",
    limit: int = Query(0, le=2000),
    partner_for: str = "",
) -> list[dict]:
    """Cards that may lead a deck (app/commanders.is_commander), with `deck_count`; with
    `partner_for` = a commander's card id, the cards that may be its second commander.

    Defaults to most-played-first (corpus deck count). `q` = name substring,
    `colors` = WUBRG color-identity subset filter, `sort` = popularity|name|ier.
    """
    return get_store().commanders(q=q, colors=colors, sort=sort, limit=limit,
                                  partner_for=partner_for)


@app.get("/cards/oracle", response_model=list[Card])
def oracle_search(
    pattern: str,
    limit: int = Query(50, le=200),
) -> list[dict]:
    if len(pattern.strip()) < 4:
        raise HTTPException(400, "pattern must be at least 4 characters")
    return get_store().oracle_search(pattern=pattern.strip(), limit=limit)


@app.get("/cards/{card_id}/semantics")
def card_semantics(card_id: str) -> dict:
    """Return {flat_tags, ability_tags} for a card."""
    store = get_store()
    if not store.get(card_id):
        raise HTTPException(404, "card not found")
    return store.card_semantics(card_id)


@app.get("/cards/by-semantics", response_model=list[Card])
def cards_by_semantics(
    linked_tags: str = Query("", description="Tags that must co-appear on same ability"),
    flat_tags: str = Query("", description="Tags that must appear anywhere on card"),
    limit: int = Query(50, le=200),
) -> list[dict]:
    lt = [t.strip() for t in linked_tags.split(",") if t.strip()]
    ft = [t.strip() for t in flat_tags.split(",") if t.strip()]
    if not lt and not ft:
        raise HTTPException(400, "linked_tags or flat_tags required")
    return get_store().search_by_semantics_mixed(lt, ft, limit=limit)


@app.get("/cards/{card_id}/similar", response_model=list[Card])
def similar_cards(card_id: str, limit: int = Query(20, le=60)) -> list[dict]:
    """Cards most semantically similar (TF-IDF cosine on tag vectors)."""
    store = get_store()
    if not store.get(card_id):
        raise HTTPException(404, "card not found")
    return store.similar_cards(card_id, limit=limit)


@app.get("/cards/{card_id}/combos", response_model=list[Card])
def combo_cards(card_id: str, limit: int = Query(20, le=60)) -> list[dict]:
    """Cards that best complement this one (semantic complement pairs)."""
    store = get_store()
    if not store.get(card_id):
        raise HTTPException(404, "card not found")
    return store.combo_cards(card_id, limit=limit)


@app.get("/cards/{card_id}/ier")
def card_ier(card_id: str, request: Request) -> dict:
    """IER factor breakdown for a single card.

    Tier gate: admins are "Mythic" and receive the full factor breakdown.
    Free/anonymous users get only {locked: true, ier: <val>} — factors are
    never sent to non-Mythic users.
    """
    store = get_store()
    card = store.get(card_id)
    if not card:
        raise HTTPException(404, "card not found")
    ier_val = card.get("ier")
    if ier_val is None:
        raise HTTPException(404, "no IER score for this card")
    user = current_user(request)
    is_mythic = user is not None and bool(user.get("is_admin"))
    if not is_mythic:
        return {"locked": True, "ier": ier_val}
    breakdown = ier_breakdown(card)
    return {"locked": False, "ier": ier_val, "factors": breakdown["factors"]}


@app.get("/cards/{card_id}", response_model=Card)
def get_card(card_id: str) -> dict:
    card = get_store().get(card_id)
    if not card:
        raise HTTPException(404, "card not found")
    return card


@app.get("/score/card/{card_id}")
def score_card(card_id: str) -> dict:
    store = get_store()
    ier = store.ier(card_id)
    if ier is None:
        raise HTTPException(404, "no score for card (build the store?)")
    return {"id": card_id, "ier": ier, "neighbours": store.neighbours(card_id)}


@app.get("/score/pair", response_model=PairScore)
def score_pair(a: str, b: str) -> dict:
    store = get_store()
    edge = store.pair(a, b)
    ier_a, ier_b = store.ier(a), store.ier(b)
    if ier_a is None or ier_b is None:
        raise HTTPException(404, "unknown card(s)")
    css = edge["css"] if edge else 0.0
    der = edge["der"] if edge else round(ier_a + ier_b, 2)
    result = {"a": a, "b": b, "ier_a": ier_a, "ier_b": ier_b,
              "css": css, "der": der, "lift": bool(edge and edge["lift"])}
    result["relationship"] = store.relationship(a, b)
    result["cooccurrence"] = store.cooccurrence(a, b)
    return result


_EXPORT_FORMATS = {"text", "moxfield", "archidekt", "manapool"}


def _resolve_rows(req: DeckRequest) -> list[ExportRow]:
    """Resolve card ids in a DeckRequest to ExportRow dicts via the store."""
    store = get_store()
    rows: list[ExportRow] = []
    for entry in req.cards:
        card = store.get(entry.id)
        if card is None:
            continue
        rows.append({
            "name": card["name"],
            "zone": entry.zone,
            "quantity": entry.quantity,
            "commander": entry.id == req.commander_id,
        })
    return rows


@app.post("/deck/export", response_class=PlainTextResponse)
def deck_export(req: DeckRequest, format: str = Query("text")) -> str:
    """Export the current working deck in the requested format.

    Accepts the same ``DeckRequest`` body as /deck/analyze (commander_id +
    cards list).  Resolves card ids → names via the store.  No auth required —
    formats client-supplied card ids only.

    Supported formats: ``text`` (default), ``moxfield``, ``archidekt``,
    ``manapool``.  Unknown format → 400.
    """
    if format not in _EXPORT_FORMATS:
        raise HTTPException(400, f"Unknown format {format!r}. "
                            f"Accepted: {', '.join(sorted(_EXPORT_FORMATS))}")
    rows = _resolve_rows(req)
    if format == "text":
        return to_text(rows)
    if format == "moxfield":
        return to_moxfield_csv(rows)
    if format == "archidekt":
        return to_archidekt_csv(rows)
    # manapool
    return to_manapool(rows)


@app.post("/deck/parse-import", response_model=ParseImportResult)
def deck_parse_import(req: ParseImportRequest) -> dict:
    """Parse a decklist text and return resolved cards + fuzzy suggestions for misses.

    No auth required — analogous to /deck/complete (working-deck operations).
    Empty text returns an empty result (not an error).
    """
    store = get_store()
    raw = parse_decklist_rich(store, req.text)

    # Expand resolved card_id rows -> {card, zone, quantity}
    resolved = []
    for row in raw["resolved"]:
        card = store.get(row["card_id"])
        if card is None:
            continue
        resolved.append({"card": card, "zone": row["zone"], "quantity": row["quantity"]})

    # Expand unresolved rows -> {line, name, quantity, suggestions: [Card, ...]}
    unresolved = []
    for entry in raw["unresolved"]:
        suggestions = [store.get(sid) for sid in entry["suggestion_ids"]]
        suggestions = [c for c in suggestions if c is not None]
        unresolved.append({
            "line": entry["line"],
            "name": entry["name"],
            "quantity": entry["quantity"],
            "suggestions": suggestions,
        })

    return {
        "resolved": resolved,
        "unresolved": unresolved,
        "commander_id": raw["commander_id"],
    }


@app.post("/deck/engines")
def deck_engines(req: DeckRequest) -> dict:
    """Return engines and combos from the prebuilt engines table that are fully present in
    the deck. An asserted row whose combo Commander Spellbook has is left out: that
    record decides (it may need a template slot or a commander), as on /deck/combos."""
    store = get_store()
    ids = [e.id for e in req.cards]
    res = store.deck_engines(ids)
    return {"engines": res["engines"],
            "combos": [c for c in res["combos"] if not brackets.in_spellbook(store, c)]}


@app.post("/deck/analyze", response_model=DeckAnalysis)
def deck_analyze(req: DeckRequest) -> dict:
    """Stats and the bracket floor. The floor judges must-be-commander combos by the
    command zone; a zone the other endpoints refuse (400) still gets its stats, judged by
    commander_id alone."""
    store = get_store()
    try:
        zone = _command_zone(store, req, required=False)
    except HTTPException:
        zone = [req.commander_id] if store.get(req.commander_id or "") else []
    return analyze(store, [e.model_dump() for e in req.cards], zone)


@app.post("/deck/diagnose", response_model=DeckDiagnosis)
def deck_diagnose(req: DeckRequest) -> dict:
    """Deck Doctor Diagnosis — 0–100 score + verdict + 5 vitals. Same body as
    /deck/analyze. Empty deck → score 0, verdict "—", all vitals 0."""
    store = get_store()
    return diagnose(store, [e.model_dump() for e in req.cards], req.commander_id)


@app.post("/deck/recommend", response_model=SuggestionResponse)
def deck_recommend(req: DeckRequest, limit: int = Query(12, le=60),
                   explain: bool = False) -> dict:
    """SP5 commander-scoped suggestions: EDHREC synergy + co-occurrence lift +
    structural synergy + engine completion, with tiered cold-start. At most
    MAX_DECK_CARDS different cards, the commander included: one query reads every partner
    of every card id sent, once however many copies the deck has."""
    different = len({e.id for e in req.cards} | ({req.commander_id} if req.commander_id else set()))
    if different > MAX_DECK_CARDS:
        raise HTTPException(400, f"deck has {different} different cards; "
                                 f"at most {MAX_DECK_CARDS} allowed")
    if len(req.cards) > MAX_DECK_CARDS:
        raise HTTPException(400, f"deck list has {len(req.cards)} lines; "
                                 f"at most {MAX_DECK_CARDS} allowed")
    store = get_store()
    zone = _command_zone(store, req)
    deck_ids = [e.id for e in req.cards]
    return recommend(store, zone[0], deck_ids, limit=limit, explain=explain,
                     partner_ids=zone[1:])


@app.post("/deck/card-upgrade", response_model=UpgradeResponse)
def deck_card_upgrade(
    req: DeckRequest,
    target_id: str = Query(..., description="card in the deck to find a replacement for"),
    efficiency: float = Query(0.5, ge=0.0, le=1.0,
                              description="0 = closest functional match, 1 = max efficiency"),
    favor_synergy: bool = False,
    favor_flexibility: bool = False,
    limit: int = Query(12, le=40),
) -> dict:
    """Find in-identity replacements that do the same job as `target_id` but better.

    The `efficiency` slider trades functional similarity against raw efficiency
    (IER); `favor_synergy` weights commander EDHREC synergy; `favor_flexibility`
    weights multimodal upgrades (cards that do the same thing plus more)."""
    store = get_store()
    if store.get(target_id) is None:
        raise HTTPException(404, "card not found")
    zone = _command_zone(store, req, required=False)
    deck_ids = [e.id for e in req.cards]
    return find_upgrades(
        store, target_id, req.commander_id, deck_ids,
        efficiency=efficiency, favor_synergy=favor_synergy,
        favor_flexibility=favor_flexibility, limit=limit, partner_ids=zone[1:],
    )


@app.post("/deck/upgrade-sweep", response_model=UpgradeSweepResponse)
def deck_upgrade_sweep(
    req: DeckRequest,
    weak: int = Query(12, le=40, description="how many of the weakest cards to scan"),
    per_card: int = Query(3, le=10, description="replacement options per weak card"),
    max_swaps: int = Query(10, le=20),
    efficiency: float = Query(0.4, ge=0.0, le=1.0),
    favor_synergy: bool = True,
    favor_flexibility: bool = False,
) -> dict:
    """Deck-wide tune-up: the weakest cards (e.g. precon filler that gets cut) each
    paired with similar-but-better replacements in the commander's colors."""
    store = get_store()
    zone = _command_zone(store, req)
    deck_ids = [e.id for e in req.cards]
    return upgrade_sweep(
        store, req.commander_id, deck_ids,
        weak=weak, per_card=per_card, max_swaps=max_swaps,
        efficiency=efficiency, favor_synergy=favor_synergy,
        favor_flexibility=favor_flexibility, partner_ids=zone[1:],
    )


@app.get("/cards/{card_id}/relationships", response_model=list[RelationshipNeighbor])
def card_relationships(
    card_id: str,
    axis: Literal["similar", "synergy", "cooccurrence"] = "synergy",
    limit: int = Query(30, le=100),
) -> list[dict]:
    """SP4: typed relationship neighbors for one card on one axis."""
    store = get_store()
    if not store.get(card_id):
        raise HTTPException(404, "card not found")
    if axis == "similar":
        pairs = store.similarity_neighbors(card_id, limit)
    elif axis == "synergy":
        pairs = store.synergy_neighbors(card_id, limit)
    else:
        pairs = [(other, lift) for other, lift, _j in
                 store.cooccurrence_neighbors(card_id, limit)]
    out = []
    for other, metric in pairs:
        card = store.get(other)
        if card:
            out.append({"card": card, "metric": round(metric, 4)})
    return out


# ---- Template system + dual-theme composite --------------------------------

@app.get("/templates", response_model=TemplatesResponse)
def templates() -> dict:
    """Composition presets (Doctor quotas) + the theme catalog (Card-free, static)."""
    return {"templates": TEMPLATES, "themes": THEMES}


@app.post("/deck/theme-suggest", response_model=ThemeSuggestResponse)
def theme_suggest_endpoint(
    req: ThemeSuggestRequest,
    limit: int = Query(10, le=60),
    offset: int = Query(0, ge=0),
) -> dict:
    """Ranked cards for the selected themes (+ free text), in the command zone's colors.
    The command zone is commander_id plus the body's "Commanders"-zone cards, if any."""
    store = get_store()
    zone = _command_zone(store, req)
    try:
        return theme_suggest(store, zone[0], req.themes, req.free_text,
                             limit=limit, offset=offset, partner_ids=zone[1:])
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---- SP6: deck persistence (scaffold — roadmap §6.2) -----------------------
# NOTE: /decks/import is declared before /decks/{deck_id} so "import" never
# binds as a deck_id (FastAPI matches in declaration order).

@app.get("/decks", response_model=list[DeckSummary])
def decks_list(user: dict = Depends(require_user)) -> list[dict]:
    return get_userdecks().list_decks(user["id"])


@app.post("/decks", response_model=DeckDetail, status_code=201)
def decks_create(req: DeckSave, user: dict = Depends(require_user)) -> dict:
    store = get_store()
    cards = [e.model_dump() for e in req.cards]
    return _deck_detail(store, get_userdecks().create(user["id"], req.name, req.commander_id, cards))


@app.post("/decks/import", response_model=ImportResult)
def decks_import(req: ImportRequest, user: dict = Depends(require_user)) -> dict:
    store = get_store()
    cards, unresolved, commander_id = parse_decklist(store, req.text)
    deck = get_userdecks().create(user["id"], req.name, commander_id, cards)
    return {"deck": _deck_detail(store, deck), "unresolved": unresolved}


@app.get("/decks/{deck_id}", response_model=DeckDetail)
def decks_get(deck_id: str, user: dict = Depends(require_user)) -> dict:
    deck = get_userdecks().get(deck_id, user["id"])
    if deck is None:
        raise HTTPException(404, "deck not found")
    return _deck_detail(get_store(), deck)


@app.put("/decks/{deck_id}", response_model=DeckDetail)
def decks_update(deck_id: str, req: DeckSave, user: dict = Depends(require_user)) -> dict:
    store = get_store()
    cards = [e.model_dump() for e in req.cards]
    deck = get_userdecks().update(deck_id, user["id"], req.name, req.commander_id, cards)
    if deck is None:
        raise HTTPException(404, "deck not found")
    return _deck_detail(store, deck)


@app.delete("/decks/{deck_id}", status_code=204)
def decks_delete(deck_id: str, user: dict = Depends(require_user)) -> None:
    if not get_userdecks().delete(deck_id, user["id"]):
        raise HTTPException(404, "deck not found")


@app.get("/decks/{deck_id}/export", response_class=PlainTextResponse)
def decks_export(deck_id: str, user: dict = Depends(require_user)) -> str:
    """Export a saved deck as text.  Delegates to export.to_text (DRY)."""
    deck = get_userdecks().get(deck_id, user["id"])
    if deck is None:
        raise HTTPException(404, "deck not found")
    store = get_store()
    commander_id = deck.get("commander_id")
    rows: list[ExportRow] = []
    for row in deck["cards"]:
        card = store.get(row["card_id"])
        if card is None:
            continue
        rows.append({
            "name": card["name"],
            "zone": row["zone"],
            "quantity": row["quantity"],
            "commander": row["card_id"] == commander_id,
        })
    return to_text(rows)


# ---- SP7: Commander Spellbook (scaffold — roadmap §7.5) --------------------

def _spellbook_combo(store, combo: dict) -> dict | None:
    """Resolve a stored combo's member ids to Card objects; None if any unresolvable."""
    members = [store.get(m) for m in combo["members"]]
    if any(m is None for m in members):
        return None
    return {
        "combo_id": combo["combo_id"], "identity": combo["identity"],
        "popularity": combo["popularity"], "description": combo["description"],
        "produces": combo["produces"], "mana_needed": combo["mana_needed"],
        "members": members,
        "templates": list(combo.get("templates") or []),
        "extra_copies": int(combo.get("extra_copies") or 0),
        "two_card": brackets.is_two_card(combo),
    }


@app.post("/deck/combos", response_model=DeckCombos)
def deck_combos(req: DeckRequest) -> dict:
    """Spellbook combos for the deck, judged by app/brackets.combo_status: complete,
    one card away, and all named cards in but a template slot still open
    (Store.deck_spellbook). The command zone counts as in the deck."""
    store = get_store()
    ids = [e.id for e in req.cards]
    if req.commander_id:
        ids.append(req.commander_id)
    # "One card away" is only useful if that card can legally join THIS deck:
    # inside the command zone's colour identity and not banned. The identity is the
    # UNION over commander_id and every "Commanders"-zone card (partners,
    # backgrounds), whatever their type (Shorikai is a Vehicle); an empty union is a
    # colourless commander and still restricts. No commander at all -> unrestricted.
    cmd_ids = ({req.commander_id} if req.commander_id else set()) | {
        e.id for e in req.cards if e.zone == "Commanders"}
    cmd_cards = [c for c in (store.get(i) for i in cmd_ids) if c is not None]
    ci = (set().union(*(commander_identity(c) for c in cmd_cards))
          if cmd_cards else None)

    def near_ok(missing_id: str) -> bool:
        card = store.get(missing_id)
        if card is None or card["name"] in suggest_module.BANLIST:
            return False
        return ci is None or set(card.get("color_identity") or []) <= ci

    # No commander at all: the must-be-commander check is skipped, like the identity.
    raw = store.deck_spellbook(ids, near_ok=near_ok, commander_ids=cmd_ids or None)
    complete = [c for c in (_spellbook_combo(store, x) for x in raw["complete"]) if c]
    near = []
    for entry in raw["near"]:
        combo = _spellbook_combo(store, entry["combo"])
        missing = store.get(entry["missing"])
        if combo and missing:
            near.append({"combo": combo, "missing": missing})
    needs = [c for c in (_spellbook_combo(store, x) for x in raw["needs_template"]) if c]
    return {"complete": complete, "near": near, "needs_template": needs,
            "templates_known": raw["templates_known"]}


@app.get("/cards/{card_id}/spellbook-combos", response_model=list[SpellbookCombo])
def card_spellbook_combos(card_id: str, limit: int = Query(20, le=60)) -> list[dict]:
    """Spellbook combos containing this card, popularity DESC. 404 unknown card."""
    store = get_store()
    if not store.get(card_id):
        raise HTTPException(404, "card not found")
    out = []
    for combo in store.spellbook_with(card_id)[:limit]:
        resolved = _spellbook_combo(store, combo)
        if resolved:
            out.append(resolved)
    return out


# ---- SP8: deck doctor (scaffold — roadmap §8.4) ----------------------------

@app.post("/deck/complete", response_model=CompleteResponse)
def deck_complete(req: DeckRequest, explain: bool = False) -> dict:
    """Complete the deck to 100, never past it (doctor.complete_deck); 400 on a missing or
    illegal commander. Every copy counts: 30 Mountains sent once with quantity 30 are 30
    cards and 30 lands, and the basics returned are copies to add to what the deck holds.
    `lands_over` and `nonlands_over` say what the deck already had too many of."""
    _check_deck_size(req)
    template = _template(req)
    store = get_store()
    zone = _command_zone(store, req)
    deck_ids = _copies(req, zone)
    result = complete_deck(store, req.commander_id, deck_ids, template=template,
                           partner_ids=zone[1:])
    added = []
    for a in result["added"]:
        card = store.get(a["card_id"])
        if card is None:
            continue
        added.append({"card": card, "zone": a["zone"], "quantity": a["quantity"],
                      "reason": a["reason"]})
    return {**result, "added": added}


@app.post("/deck/lands", response_model=CompleteResponse)
def deck_lands(req: DeckRequest, max_price: float = Query(0.0, ge=0)) -> dict:
    """Fill the deck's manabase to the template's land quota, never past 100 cards:
    `nonlands_over` says how many other cards leave too little room for it.

    Only adds lands (nonbasic fixers + basics); never removes existing lands.
    Returns the same CompleteResponse shape as /deck/complete.

    max_price=0 or omitted → no price cap.
    max_price=10 → skip lands with USD price > $10 (null-priced lands always pass).
    Every copy counts, as for /deck/complete: a basic sent with quantity N is N lands.
    """
    _check_deck_size(req)
    template = _template(req)
    store = get_store()
    zone = _command_zone(store, req)
    deck_ids = _copies(req, zone)
    result = fill_lands(store, req.commander_id, deck_ids, template=template,
                        max_price=max_price, partner_ids=zone[1:])
    added = []
    for a in result:
        card = store.get(a["card_id"])
        if card is None:
            continue
        added.append({"card": card, "zone": a["zone"], "quantity": a["quantity"],
                      "reason": a["reason"]})
    final_size = len(zone) + len(deck_ids) + sum(a["quantity"] for a in result)
    return {"added": added, "final_size": final_size,
            "nonlands_over": land_room(store, zone, deck_ids, template)[2]}


@app.post("/deck/cuts", response_model=CutsResponse)
def deck_cuts(req: DeckRequest, limit: int = Query(10, le=30),
              to_100: bool = Query(False),
              target: int | None = Query(None, ge=1, le=30)) -> dict:
    """Lowest-contribution cards (doctor.suggest_cuts); 400 on missing/illegal commander.

    `to_100=true` switches to the role/curve-aware ranking (cut_to_100.py): exactly
    `target` cuts (default: cards over 100) against `req.template`'s quotas; `limit`
    is ignored in that mode. In both modes `reason` says why the card is weak here."""
    store = get_store()
    zone = _command_zone(store, req)
    _check_deck_size(req)
    # Every other Commanders-zone card (partner, background) is a commander too:
    # it counts toward 100 but is never a cut. cut_to_100 also lists unknown ids.
    partners = [e.id for e in req.cards
                if e.zone == "Commanders" and e.id != req.commander_id]
    if to_100:
        template = _template(req)
        expanded = [e.id for e in req.cards if e.zone != "Commanders"
                    for _ in range(e.quantity)]
        res = cut_to_100(store, req.commander_id, expanded,
                         template=template, target=target,
                         partner_ids=partners)
        cuts = []
        for c in res["cuts"]:
            card = store.get(c["card_id"])
            if card is not None:
                cuts.append({**{k: v for k, v in c.items() if k != "card_id"}, "card": card})
        return {"cuts": cuts, "over_by": res["over_by"], "target": res["target"],
                "shortfall": res["shortfall"], "unknown_ids": res["unknown_ids"]}
    deck_ids = [e.id for e in req.cards for _ in range(e.quantity)]
    cuts = []
    for c in suggest_cuts(store, req.commander_id, deck_ids, limit=limit,
                          partner_ids=zone[1:]):
        card = store.get(c["card_id"])
        if card is None or c["card_id"] in partners:
            continue
        why = c["reason"]
        cuts.append({"card": card, "contribution": c["contribution"], "reasons": c["reasons"],
                     "reason": why[:1].upper() + why[1:] + "."})
    return {"cuts": cuts[:limit]}


# What one request may send: total copies for the endpoints that go through every copy
# (/deck/cuts, /deck/pivot, /deck/complete, /deck/lands); different cards for
# /deck/recommend. DeckRequest caps the lines of all the others.
MAX_DECK_CARDS = 300


def _check_deck_size(req: DeckRequest) -> None:
    total = sum(e.quantity for e in req.cards)
    if total > MAX_DECK_CARDS:
        raise HTTPException(400, f"deck has {total} cards; at most {MAX_DECK_CARDS} allowed")


@app.post("/deck/pivot", response_model=PivotResponse)
def deck_pivot(
    req: DeckRequest,
    limit: int = Query(10, ge=1, le=50),
    max_off_color: int = Query(8, ge=0, description="skip commanders forcing more cuts than this"),
    include_all: bool = Query(False, description="also return candidates no better than the current commander"),
) -> dict:
    """Commander pivot finder: alternative commanders whose EDHREC page this deck's
    cards match better (pivot.find_pivots). commander_id is optional; 400 if given
    but not a legal commander (same rule as /deck/cuts). Commanders-zone cards are
    not scored; `quantity` copies are. No EDHREC page → candidate omitted."""
    store = get_store()
    zone = _command_zone(store, req, required=False)
    _check_deck_size(req)
    deck_ids = [e.id for e in req.cards if e.zone != "Commanders"
                for _ in range(e.quantity)]
    return find_pivots(store, req.commander_id, deck_ids, limit=limit,
                       max_off_color=max_off_color, include_all=include_all,
                       partner_ids=zone[1:])


# ---- SP9: synergy graph (scaffold — roadmap §9.1) --------------------------

@app.post("/deck/graph", response_model=GraphResponse)
def deck_graph_endpoint(req: DeckRequest) -> dict:
    """Nodes + typed weighted edges among deck cards (graph.deck_graph). Cards in the
    "Commanders" zone count as commanders for combos, as in /deck/combos."""
    store = get_store()
    deck_ids = [e.id for e in req.cards]
    partners = [e.id for e in req.cards if e.zone == "Commanders"]
    return deck_graph(store, req.commander_id, deck_ids, partner_ids=partners)


@app.get("/cards/{card_id}/combos-engines", response_model=list[EngineGroup])
def card_combos_engines(card_id: str, limit: int = Query(30, le=100)) -> list[dict]:
    """SP4: engines/combos containing this card, members resolved to Cards."""
    store = get_store()
    if not store.get(card_id):
        raise HTTPException(404, "card not found")
    out = []
    for eng in store.engines_with(card_id):
        # Spellbook's own record (shown above this list, with any template slot) decides
        # for an asserted row it has; a row of fewer than two cards is no combo or engine.
        if len(set(eng["members"])) < 2 or (eng["asserted"]
                                             and brackets.in_spellbook(store, eng)):
            continue
        if len(out) >= limit:
            break
        members = [store.get(m) for m in eng["members"]]
        out.append({
            "engine_id": eng["engine_id"], "kind": eng["kind"],
            "asserted": eng["asserted"], "candidate": eng["candidate"],
            "members": [m for m in members if m],
        })
    return out
