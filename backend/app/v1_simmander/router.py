"""/v1/simmander — read-only, versioned serving endpoints for the Simmander project.

Pure serving: every route is GET, reads Postgres through read-only transactions and
local files, and never triggers collection or a network fetch. Every route needs a
bearer token (auth.py). Every JSON body carries schema_version, data_as_of and a
`sources` note, and is capped at MAX_RESPONSE_BYTES while it is serialized (paginate
beyond that). The routes are excluded from the app's public /openapi.json, /docs and
/redoc (include_in_schema=False): the contract is README.md 'Simmander data API'.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import weakref
from typing import Literal

import psycopg2
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse

from ..store import get_store
from . import export as export_mod
from . import settings
from .auth import require_token
from .cardindex import CardIndex
from .repo import Repo
from .service import (SCHEMA_VERSION, BadRequest, Context, NotFound, Unavailable, EDHREC_OFF)

log = logging.getLogger("deckdoctor.v1_simmander")

PREFIX = "/v1/simmander"
MAX_RESPONSE_BYTES = 5_000_000
MAX_OFFSET = 1_000_000
DATE_RE = r"^\d{4}-\d{2}-\d{2}$"
# At most this many v1 requests do DB/compute work at once (the shared pool has 16
# connections); a request waiting longer than BUSY_WAIT_S gets 503 + Retry-After.
MAX_CONCURRENT = 6
BUSY_WAIT_S = 10.0
_WORK = threading.BoundedSemaphore(MAX_CONCURRENT)

router = APIRouter(prefix=PREFIX, tags=["simmander"], include_in_schema=False,
                   dependencies=[Depends(require_token)])

_CTX_LOCK = threading.Lock()
_CTX: dict = {"store": None, "ctx": None}


def get_context() -> Context:
    """The serving Context, rebuilt whenever the Store singleton is (POST /admin/reload
    clears it), so every per-process cache follows a corpus reload."""
    store = get_store()
    with _CTX_LOCK:
        ref = _CTX["store"]
        if _CTX["ctx"] is None or ref is None or ref() is not store:
            _CTX["ctx"] = Context(Repo(), CardIndex(store._cards.values()))
            _CTX["store"] = weakref.ref(store)
        return _CTX["ctx"]


class _TooLarge(Exception):
    pass


_ENCODER = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), default=str)


def _render(payload: dict) -> Response:
    """Serialize chunk by chunk, aborting as soon as the body passes the cap."""
    parts: list[bytes] = []
    size = 0
    try:
        for chunk in _ENCODER.iterencode({"schema_version": SCHEMA_VERSION, **payload}):
            b = chunk.encode("utf-8")
            size += len(b)
            if size > MAX_RESPONSE_BYTES:
                raise _TooLarge
            parts.append(b)
    except _TooLarge:
        raise HTTPException(413, f"response would exceed {MAX_RESPONSE_BYTES:,} bytes; "
                                 "use a smaller limit (or the bulk export)") from None
    return Response(b"".join(parts), media_type="application/json")


def _unavailable(detail: str, retry: int) -> HTTPException:
    return HTTPException(503, detail, headers={"Retry-After": str(retry)})


def _call(fn, *args, **kwargs) -> Response:
    if not _WORK.acquire(timeout=BUSY_WAIT_S):
        raise _unavailable("busy, retry shortly", 5)
    try:
        return _render(fn(*args, **kwargs))
    except NotFound as e:
        raise HTTPException(404, str(e)) from None
    except BadRequest as e:
        raise HTTPException(400, str(e)) from None
    except Unavailable as e:
        raise _unavailable(str(e), 3600) from None
    except psycopg2.Error as e:      # reload in progress, statement timeout, pool exhausted
        log.warning("v1_simmander database error: %s", type(e).__name__)
        raise _unavailable("database temporarily unavailable (data reload?)", 30) from None
    finally:
        _WORK.release()


def _require_edhrec() -> None:
    if not settings.serve_edhrec():
        raise HTTPException(404, EDHREC_OFF)


Include = Literal["edhrec"]
def _offset():
    return Query(0, ge=0, le=MAX_OFFSET)


@router.get("/freshness")
def freshness(ctx: Context = Depends(get_context)) -> Response:
    return _call(ctx.freshness)


@router.get("/commanders")
def commanders(min_decks: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=1000),
               offset: int = _offset(), include: Include | None = None,
               ctx: Context = Depends(get_context)) -> Response:
    return _call(ctx.commanders, min_decks, limit, offset, include == "edhrec")


@router.get("/commanders/{key:path}/cards")
def commander_cards(key: str, min_inclusion: float = Query(0.0, ge=0.0, le=100.0),
                    limit: int = Query(100, ge=1, le=2000), offset: int = _offset(),
                    include: Include | None = None,
                    ctx: Context = Depends(get_context)) -> Response:
    def run() -> dict:
        ck = ctx.resolve_commander(key)
        return ctx.commander_cards(ck, min_inclusion, limit, offset, include == "edhrec")
    return _call(run)


@router.get("/commanders/{key:path}/similar")
def commander_similar(key: str, limit: int = Query(10, ge=1, le=25),
                      ctx: Context = Depends(get_context)) -> Response:
    return _call(lambda: ctx.similar(ctx.resolve_commander(key), limit))


@router.get("/cards/popularity")
def card_popularity(color_identity: str | None = Query(None, max_length=10),
                    limit: int = Query(100, ge=1, le=2000), offset: int = _offset(),
                    ctx: Context = Depends(get_context)) -> Response:
    return _call(ctx.popularity, color_identity, limit, offset)


@router.get("/cards/{name:path}/salt")
def card_salt(name: str, ctx: Context = Depends(get_context)) -> Response:
    _require_edhrec()
    if not name.strip() or len(name) > 300:
        raise HTTPException(400, "card name must be 1-300 characters")
    return _call(ctx.card_salt, name)


@router.get("/salt")
def salt(limit: int = Query(50000, ge=1, le=50000), offset: int = _offset(),
         ctx: Context = Depends(get_context)) -> Response:
    _require_edhrec()
    return _call(ctx.salt, limit, offset)


@router.get("/decklists")
def decklists(commander: str | None = Query(None, max_length=300),
              since: str | None = Query(None, pattern=DATE_RE),
              limit: int = Query(20, ge=1, le=100), offset: int = _offset(),
              ctx: Context = Depends(get_context)) -> Response:
    def run() -> dict:
        if since is not None:
            import datetime as _dt
            try:
                _dt.date.fromisoformat(since)
            except ValueError:
                raise BadRequest("since must be a valid ISO date YYYY-MM-DD") from None
        ck = ctx.resolve_commander(commander) if commander is not None else None
        return ctx.decklists(ck, since, limit, offset)
    return _call(run)


@router.get("/decklists/{deck_id:path}")
def decklist(deck_id: str, ctx: Context = Depends(get_context)) -> Response:
    if not deck_id or len(deck_id) > 300:
        raise HTTPException(400, "deck id must be 1-300 characters")
    return _call(ctx.decklist, deck_id)


@router.get("/precons")
def precons(limit: int = Query(20, ge=1, le=100), offset: int = _offset(),
            ctx: Context = Depends(get_context)) -> Response:
    return _call(ctx.precons, limit, offset)


@router.get("/combos")
def combos(card: str = Query(..., min_length=1, max_length=300),
           limit: int = Query(20, ge=1, le=100), offset: int = _offset(),
           ctx: Context = Depends(get_context)) -> Response:
    return _call(ctx.combos, card, limit, offset)


# ---- bulk exports (pre-built files; this only serves them) -------------------------

def _serve_export(request: Request, name: str, media_type: str) -> Response:
    path = settings.export_dir() / name
    try:
        fh = open(path, "rb")
    except OSError:
        raise HTTPException(404, f"{name} has not been built yet (weekly export job)") from None
    try:
        # stat, header and body all from this one open file (an atomic replace by the
        # builder cannot mix two generations into one response)
        st = os.fstat(fh.fileno())
        header = export_mod.read_header(fh, name.endswith(".gz"))
        if header.get("edhrec_included") and not settings.serve_edhrec():
            raise HTTPException(404, f"{name} contains EDHREC-derived data; {EDHREC_OFF}")
        etag = export_mod.etag_for(st)
        headers = {"ETag": etag,
                   "Last-Modified": export_mod.email.utils.formatdate(st.st_mtime, usegmt=True),
                   "Cache-Control": "private, no-cache",
                   "Accept-Ranges": "bytes",
                   "X-Schema-Version": str(header.get("schema_version", SCHEMA_VERSION))}
        if header.get("data_as_of"):
            headers["X-Data-As-Of"] = str(header["data_as_of"])
        if export_mod.not_modified(request.headers, etag, st.st_mtime):
            fh.close()
            return Response(status_code=304, headers=headers)
        rng = export_mod.parse_range(request.headers, st.st_size, etag, st.st_mtime)
        if rng == "unsatisfiable":
            fh.close()
            return Response(status_code=416,
                            headers={**headers, "Content-Range": f"bytes */{st.st_size}"})
        start, end = (0, st.st_size - 1) if rng is None else rng
        fh.seek(start)
    except BaseException:
        fh.close()
        raise

    def chunks():
        remaining = end - start + 1
        try:
            while remaining > 0:
                b = fh.read(min(1 << 16, remaining))
                if not b:
                    break
                remaining -= len(b)
                yield b
        finally:
            fh.close()

    headers["Content-Length"] = str(max(0, end - start + 1))
    if request.method == "HEAD":  # same headers as the GET (a snapshot job may probe ETag with HEAD)
        fh.close()
        if rng is not None:
            headers["Content-Range"] = f"bytes {start}-{end}/{st.st_size}"
        return Response(status_code=200 if rng is None else 206, headers=headers, media_type=media_type)
    if rng is None:
        return StreamingResponse(chunks(), media_type=media_type, headers=headers)
    headers["Content-Range"] = f"bytes {start}-{end}/{st.st_size}"
    return StreamingResponse(chunks(), status_code=206, media_type=media_type, headers=headers)


@router.api_route("/export/commander-cards.jsonl", methods=["GET", "HEAD"])
def export_commander_cards(request: Request) -> Response:
    return _serve_export(request, export_mod.COMMANDER_CARDS, "application/x-ndjson")


@router.api_route("/export/commander-cards.jsonl.gz", methods=["GET", "HEAD"])
def export_commander_cards_gz(request: Request) -> Response:
    return _serve_export(request, export_mod.COMMANDER_CARDS_GZ, "application/gzip")


@router.api_route("/export/decklists.jsonl.gz", methods=["GET", "HEAD"])
def export_decklists_gz(request: Request) -> Response:
    return _serve_export(request, export_mod.DECKLISTS_GZ, "application/gzip")
