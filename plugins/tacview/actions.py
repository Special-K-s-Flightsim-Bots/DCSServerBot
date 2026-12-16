"""The tacview plugin's reads: the replay index, its pilot search, one recording, and its file.

EVERY ROW CARRIES A PERSON. A recording's aircraft rows hold the pilot NAMES its ACMI wrote and the
UCID each name resolved to; the index is filtered by those names, the search answers them, and the
download hands over a file that carries them. All four paths are therefore ``Risk.PERSONAL``, which
supplies the api-key floor and the agent exclusion — no row states either.

THE READS ARE THE SITE'S OWN. The list, the pilot search and the detail call
``services.webservice.site_reads``' statements — the ones the website's replay page already makes —
so the API and the page cannot disagree about a recording, its figures or its aircraft. No module
here writes SQL of its own; the one statement this module adds is the fleet-scope probe over
``tacview_recordings``, which is the replay twin of the statistics reads' ``missions`` probe.

THE DOWNLOAD IS ONE TRANSFER. ``core.tacview.transfer`` prepares the answer — the whole file, a live
archive read as its text, or one aircraft's window trimmed out — and this module maps its refusals
to typed results: an unknown recording, a recording with no reachable file, and a flight the
recording does not carry are all ``not_found``, never a truncated body; a transfer the clip surface
could not start now is ``target_busy``, which the transport renders as a retry status.
"""
from __future__ import annotations

import logging
import types
from datetime import date
from typing import Any

from core.action_results import ActionResult, NOT_FOUND, TARGET_BUSY
from core.actions import action
from core.tacview.transfer import (FLIGHT_MARGIN, FlightUnavailable, TransferBusy,
                                   TransferUnavailable, checkpoint_seed, file_path, prepare)
from psycopg.errors import UndefinedTable
from services.webservice import site_reads

log = logging.getLogger(__name__)

#: The recordings one index page holds: the site's own page size, so a caller paging the API and a
#: visitor paging the page see the same rows per turn.
REPLAY_LIMIT = site_reads.REPLAY_PAGE_SIZE

#: The ceiling an over-large ``limit`` is clamped to, and the furthest an ``offset`` may start from —
#: a PAGE bound, not a data bound: without it an over-large start makes the database walk the whole
#: ordered set before ``LIMIT`` applies.
REPLAY_LIMIT_MAX = 200
REPLAY_OFFSET_MAX = 10_000

#: The pilot search is a SEARCH, never a directory: it needs at least this many characters (the site
#: box asks for two before it queries), answers its own page and has its own ceiling.
PILOT_QUERY_MIN = 2
PILOT_LIMIT = 25
PILOT_LIMIT_MAX = 50

REPLAYS_MESSAGE = "Replays, newest first."
PILOTS_MESSAGE = "Pilot names the recordings carry."
RECORDING_MESSAGE = "One replay recording."
DOWNLOAD_MESSAGE = "The recording's file."

DB_UNAVAILABLE = "The database is not available."
READ_FAILED = "The replays could not be read."
DATE_REFUSAL = "'{param}' must be an ISO date (YYYY-MM-DD), such as 2026-12-01."
RECORDING_NOT_FOUND = "No recording with id {recording_id}."
FLIGHT_NOT_FOUND = "Recording {recording_id} carries no aircraft {flight}."
FILE_UNAVAILABLE = "The recording's file is no longer available on the node that holds it."
NODE_UNAVAILABLE = "The node holding the recording cannot be reached."
TRANSFER_BUSY = "The download surface is busy right now; retry in a moment."


def _pool(ctx: Any) -> Any:
    """This caller's read pool, or ``None``."""
    return getattr(ctx, "read_pool", None)


def _text(value: Any) -> str:
    """*value* as a string; anything unreadable is ``''``."""
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _page(limit: Any, offset: Any) -> tuple[int, int]:
    """``(size, start)`` for one index page: 1..:data:`REPLAY_LIMIT_MAX`, 0..the offset ceiling."""
    try:
        size = int(limit)
    except (TypeError, ValueError):
        size = REPLAY_LIMIT
    try:
        start = int(offset)
    except (TypeError, ValueError):
        start = 0
    return max(1, min(size, REPLAY_LIMIT_MAX)), max(0, min(start, REPLAY_OFFSET_MAX))


def _only_server(site: Any) -> str:
    """The single server name a narrowed scope holds, or ``''`` for the fleet scope."""
    return next(iter(getattr(site, "servers", None) or ()), "")


def _pilot_page(limit: Any) -> int:
    """The size of one pilot-search answer: 1..:data:`PILOT_LIMIT_MAX`, defaulting to 25."""
    try:
        size = int(limit)
    except (TypeError, ValueError):
        size = PILOT_LIMIT
    return max(1, min(size, PILOT_LIMIT_MAX))


def _day(value: Any) -> date | None:
    """A ``YYYY-MM-DD`` value as a date, ``None`` when empty, ``ValueError`` when malformed."""
    text = _text(value).strip()
    if not text:
        return None
    return date.fromisoformat(text)


def _recording_id(value: Any) -> int | None:
    """The recording id *value* names, or ``None`` for anything that is not a whole number."""
    try:
        return int(_text(value).strip())
    except (TypeError, ValueError):
        return None


async def _replay_scope(ctx: Any, server_name: Any) -> tuple[Any, Any, ActionResult | None]:
    """The site scope and the pool a ``site_reads`` call runs against, or the refusal to answer.

    ``site_reads`` binds one array of server names into every replay statement, so the scope is
    built here, once, for all four paths:

    * ``server_name`` names ONE server, resolved through the caller's scope — a name nothing answers
      to is that resolution's own refusal and no read runs;
    * without it the scope is the fleet as the RECORDINGS name it (``SELECT DISTINCT server_name
      FROM tacview_recordings``), not the configured server list, so a renamed or retired server
      still counts. A database without the replay index answers an empty scope, and every read then
      reports its own no-index state.
    """
    pool = _pool(ctx)
    if pool is None:
        return None, None, ActionResult(success=False, message=DB_UNAVAILABLE)
    name = _text(server_name).strip()
    if name:
        resolution = await ctx.resolve_scoped_server(name)
        if not resolution.is_found:
            # NOT_PERMITTED carries no sentence of its own (the route words that one), so the
            # not-found wording is the fallback: a machine client is told the name, not the reason.
            message = resolution.message or f"Server '{name}' not found."
            return None, None, ActionResult(success=False, code=NOT_FOUND, message=message)
        resolved = _text(getattr(resolution.server, "name", "")) or name
        return types.SimpleNamespace(servers=frozenset({resolved})), pool, None
    try:
        async with pool.connection() as conn:
            cursor = await conn.execute("SELECT DISTINCT server_name FROM tacview_recordings")
            rows = await cursor.fetchall()
    except UndefinedTable:
        return types.SimpleNamespace(servers=frozenset()), pool, None
    names = {_text(row[0]).strip() for row in rows or ()
             if row and row[0] is not None and _text(row[0]).strip()}
    return types.SimpleNamespace(servers=frozenset(names)), pool, None


@action(kind="read")
async def list_replay_recordings(ctx: Any, pilot: str = "", server_name: str = "",
                                 date_from: str = "", date_to: str = "",
                                 offset: int = 0, limit: int = REPLAY_LIMIT) -> ActionResult:
    """One page of the replay index, newest first, with the total of the filtered set.

    *pilot* is a contains match on an aircraft's pilot name — the same comparison the page's filter
    box makes. *server_name* narrows to one server; the recording's own server is the filter, so a
    shared export directory (a recording naming no server) is only in the unfiltered index.
    *date_from* / *date_to* are inclusive UTC days on the moment the recording was made.

    *limit* defaults to :data:`REPLAY_LIMIT` and is CLAMPED to :data:`REPLAY_LIMIT_MAX`; *offset* is
    clamped to 0..:data:`REPLAY_OFFSET_MAX`. Both reach the statement the site read carries, so one
    call is one bounded page.

    Returns ``{rows, total, offset, limit, indexed}``. An empty page is a success with ``rows: []``
    and ``total`` 0 — a state, not an absence; ``indexed`` is false on an installation whose
    database carries no replay index at all.
    """
    try:
        since = _day(date_from)
        until = _day(date_to)
    except ValueError:
        param = "date_from" if _text(date_from).strip() else "date_to"
        return ActionResult(success=False, message=DATE_REFUSAL.format(param=param))
    site, pool, refusal = await _replay_scope(ctx, server_name)
    if refusal is not None:
        return refusal
    size, start = _page(limit, offset)
    # the scope holds exactly the resolved name, so the read's own server term is that name; the
    # term (and not only the scope) is what keeps a shared-directory row out of a narrowed index
    chosen = _only_server(site) if _text(server_name).strip() else ""
    try:
        answer = await site_reads.replay_recordings(
            site, pool, pilot=_text(pilot).strip() or None, server=chosen or None,
            date_from=since, date_to=until, offset=start, limit=size)
    except Exception:
        log.exception("list_replay_recordings failed")
        return ActionResult(success=False, message=READ_FAILED)
    if answer is None:
        return ActionResult(success=True, message=REPLAYS_MESSAGE,
                            data={"rows": [], "total": 0, "offset": start, "limit": size,
                                  "indexed": False})
    return ActionResult(success=True, message=REPLAYS_MESSAGE, data={
        "rows": list(answer.get("rows") or ()),
        "total": int(answer.get("total") or 0),
        "offset": int(answer.get("offset") or 0),
        "limit": int(answer.get("limit") or size),
        "indexed": True,
    })


@action(kind="read")
async def find_replay_pilots(ctx: Any, query: str = "",
                             limit: int = PILOT_LIMIT) -> ActionResult:
    """The pilot names this installation's recordings carry that contain *query*.

    A SEARCH, never a directory: a query shorter than :data:`PILOT_QUERY_MIN` characters answers no
    name and runs no statement, because a lone letter names almost every pilot. *limit* defaults to
    :data:`PILOT_LIMIT` and is clamped to :data:`PILOT_LIMIT_MAX`.

    Returns ``{query, pilots: [{name, hits}], limit}``, most-flown first. A name is data from a
    recording, not a player row: a pilot who flew under a name the players table never saw is still
    offered, because the index would still find their flights.
    """
    term = _text(query).strip()
    size = _pilot_page(limit)
    if len(term) < PILOT_QUERY_MIN:
        return ActionResult(success=True, message=PILOTS_MESSAGE,
                            data={"query": term, "pilots": [], "limit": size})
    site, pool, refusal = await _replay_scope(ctx, "")
    if refusal is not None:
        return refusal
    try:
        pilots = await site_reads.replay_pilots(site, pool, term, limit=size)
    except Exception:
        log.exception("find_replay_pilots failed")
        return ActionResult(success=False, message=READ_FAILED)
    return ActionResult(success=True, message=PILOTS_MESSAGE,
                        data={"query": term, "pilots": list(pilots or ()), "limit": size})


@action(kind="read")
async def get_replay_recording(ctx: Any, recording_id: str) -> ActionResult:
    """One recording of this installation and its aircraft, by its own id.

    ``recording_id`` is a path segment and therefore required: an id that is not a whole number, and
    an id no recording carries, are both the surface's not-found answer (``code: not_found``),
    never an empty object.

    Returns ``{recording, aircraft}`` — the list's own columns plus the stored root, and one row per
    aircraft in the order the ACMI declares them.
    """
    wanted = _recording_id(recording_id)
    if wanted is None:
        return ActionResult(success=False, code=NOT_FOUND,
                            message=RECORDING_NOT_FOUND.format(recording_id=_text(recording_id)))
    site, pool, refusal = await _replay_scope(ctx, "")
    if refusal is not None:
        return refusal
    try:
        answer = await site_reads.replay_recording(site, pool, wanted)
    except Exception:
        log.exception("get_replay_recording failed")
        return ActionResult(success=False, message=READ_FAILED)
    if not answer:
        return ActionResult(success=False, code=NOT_FOUND,
                            message=RECORDING_NOT_FOUND.format(recording_id=wanted))
    return ActionResult(success=True, message=RECORDING_MESSAGE,
                        data={"recording": answer.get("recording") or {},
                              "aircraft": list(answer.get("aircraft") or ())})


@action(kind="read")
async def get_replay_download(ctx: Any, recording_id: str, flight: str = "") -> ActionResult:
    """The recording's file as bytes, or one aircraft's window trimmed out of it.

    The recording is read through the same fleet scope the detail row uses, so an id nothing carries
    is ``not_found``. Its stored path is checked against the recorded root and the node that holds
    it is resolved; a recording whose file cannot be reached is ``not_found`` too — the route never
    confirms that an id is real.

    ``flight`` names one ``tacview_aircraft.object_id``. An id the recording does not carry, and a
    clip whose window starts past the file's last frame, are ``not_found`` — never a truncated file.
    The clip's first piece is awaited here, so the refusal is decided before a status line.

    Returns ``{media_type, filename, stream}``: the async iterator of the body, the content type it
    is served as and the file name for the attachment header. Nothing is buffered: the body is the
    node's windows, typed into the trim for a clip.
    """
    wanted = _recording_id(recording_id)
    if wanted is None:
        return ActionResult(success=False, code=NOT_FOUND,
                            message=RECORDING_NOT_FOUND.format(recording_id=_text(recording_id)))
    site, pool, refusal = await _replay_scope(ctx, "")
    if refusal is not None:
        return refusal
    try:
        answer = await site_reads.replay_recording(site, pool, wanted)
    except Exception:
        log.exception("get_replay_download failed")
        return ActionResult(success=False, message=READ_FAILED)
    if not answer:
        return ActionResult(success=False, code=NOT_FOUND,
                            message=RECORDING_NOT_FOUND.format(recording_id=wanted))
    entry = answer.get("recording") or {}
    full = file_path(entry.get("root"), entry.get("path"))
    holder = ctx.resolve_node(_text(entry.get("node_name"))) if full else None
    if not full or holder is None:
        log.warning("Replays: recording %s cannot be handed over (path refused or node "
                    "unreachable).", wanted)
        return ActionResult(success=False, code=NOT_FOUND,
                            message=FILE_UNAVAILABLE if not full else NODE_UNAVAILABLE)
    track = None
    seed = None
    selector = _text(flight).strip()
    if selector:
        aircraft = _recording_id(selector)
        if aircraft is not None:
            try:
                track = await site_reads.replay_aircraft(site, pool, wanted, aircraft)
            except Exception:
                log.exception("get_replay_download: the flight read failed")
                return ActionResult(success=False, message=READ_FAILED)
        if not track:
            return ActionResult(success=False, code=NOT_FOUND,
                                message=FLIGHT_NOT_FOUND.format(recording_id=wanted,
                                                                flight=selector))
        # the nearest stored checkpoint at or before the window: the trim resumes there instead of
        # replaying the recording from its first frame. ONE indexed SELECT, and it never decides the
        # answer — a read that fails or answers no row leaves the clip to its from-zero pass.
        start = max(float(track.get("created_offset") or 0.0) - FLIGHT_MARGIN, 0.0)
        try:
            seed = checkpoint_seed(await site_reads.replay_checkpoint(site, pool, wanted, start))
        except Exception:
            log.exception("get_replay_download: the checkpoint read failed")
    try:
        prepared = await prepare(holder, full, flight=track, seed=seed)
    except TransferBusy as exc:
        # the file is there and the request is welcome later: a busy outcome, never not_found. The
        # transport renders ``TARGET_BUSY`` as a retry status with a Retry-After header.
        log.warning("Replays: recording %s cannot be handed over yet (%s).", wanted, exc)
        return ActionResult(success=False, code=TARGET_BUSY, message=TRANSFER_BUSY)
    except FlightUnavailable as exc:
        log.warning("Replays: recording %s flight %s holds no clip (%s).", wanted, selector, exc)
        return ActionResult(success=False, code=NOT_FOUND,
                            message=FLIGHT_NOT_FOUND.format(recording_id=wanted, flight=selector))
    except TransferUnavailable as exc:
        log.warning("Replays: recording %s names a file the node cannot hand over (%s).",
                    wanted, exc)
        return ActionResult(success=False, code=NOT_FOUND, message=FILE_UNAVAILABLE)
    return ActionResult(success=True, message=DOWNLOAD_MESSAGE, data={
        "media_type": prepared.media_type,
        "filename": prepared.filename,
        "stream": prepared.pieces,
    })
