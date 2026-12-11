"""The public site's replay library: the list, one recording, and the file itself.

EVERY FIGURE IS ``site_reads.replay_recordings``'S ANSWER. The page composes the rows, the page
window, the paging links and the filter controls; it never queries and it never re-reads a recording
it was not handed. The scope is the site's servers — the read's rule, not this module's — so a
recording of another community's server is not on this page and its detail address answers the
site's not-found document.

SEARCH FIRST. The page opens on the newest recordings and narrows by a pilot-name contains term, by
one of the site's servers, and by an inclusive UTC day range. All four are GET parameters on the
page's own address, so the list is linkable, works with JavaScript off and survives a page turn: the
paging links carry the filter in force.

"MY TACVIEWS" IS THE VIEWER'S OWN NAME LIST. Rendered only for a request that carries an identity,
and only when :func:`site_reads.replay_pilot_names` answers names — that read probes ``players`` and
``players_hist`` first, so an installation without the mission plugin renders the page with no
"mine" control at all rather than an error. The filter narrows on the exact lower-cased names the
viewer's UCIDs flew under, never on the viewer's UCID: an ACMI carries a pilot NAME, not a UCID.

THE FILE COMES OFF THE NODE THAT HOLDS IT, in bounded windows (``Node.read_file_window``): the read
is a ``seek`` on the master and one one-shot window per chunk from an agent, so a 200 MB recording
is never held in this process. The stored path is refused unless it stays inside the recorded root —
a path that climbs out of it names no file this site ever indexed.

A FLIGHT CLIP IS OPENED BEFORE IT IS ANSWERED. The trim's first piece is awaited while the route can
still choose its answer, so a window that starts past the file's last frame — an aircraft row left
behind by a file replaced without a re-index — answers the site's not-found document rather than a
200 whose body never carries a byte. A clip the surface cannot start now — every slot held, or the
waiting queue full — answers a plain-text ``503`` with ``Retry-After``, never that 404: a saturated
surface says nothing about the recording.

A CLIP IS OFFERED ONLY WHEN IT IS CHEAP. A clip trims from the recording's first frame unless a
stored checkpoint lets it resume there, so a recording's page draws the per-flight link only when
:func:`clip_offered` agrees: the recording carries a checkpoint, it is no longer than
:data:`CLIP_READY_SECONDS`, or the install holds no checkpoint row at all. The whole-file download is
always drawn.

A CLIP IS ASKED FOR BY A SIGNED-IN VISITOR, AND THE PAGE DOES NOT ADVERTISE IT. The clip queue is
filled by anonymous traffic — a browser proxied through an edge address asking three times in twelve
seconds, a link-preview fetcher enumerating one download per aircraft — and neither can be told from
a person by address. So a ``?flight=`` request from a visitor who is not signed in answers
:func:`clip_door`'s redirect instead of a byte, and the page draws NO per-flight link of any kind for
that visitor: the clip column keeps the flight's own label as plain text, and ONE sentence beside the
table names the sign-in the site's header already offers. A collected page therefore yields no door
per aircraft to follow. The whole-file download stays public on every row, and the OFFER gate above
is untouched: sign-in decides WHO may ask for a clip, never WHETHER one is offered. An installation
that enables no door at all keeps clips public — gating them there would make them permanently
unreachable — and says so in one DEBUG line per start.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import (HTMLResponse, JSONResponse, RedirectResponse, Response,
                               StreamingResponse)
from markupsafe import Markup, escape

from core.http_names import content_disposition
from core.tacview.transfer import (DOWNLOAD_CHUNK, DOWNLOAD_MEDIA_TYPE, FLIGHT_MARGIN,
                                   LIVE_MEDIA_TYPE, ZIP_CD, ZIP_CD_ENTRY_SIZE, ZIP_EOCD,
                                   ZIP_EOCD_SIZE, ZIP_MAGIC, FlightUnavailable, TransferBusy,
                                   TransferUnavailable, checkpoint_seed, file_path, flight_name,
                                   is_open_archive, live_name, prepare)

from .. import i18n, site_reads
from ..readmodels.views import PAGE_PARAM, normalise_page
from ..site_pages import (NAV_PATHS, identity, node, page_offered, pool,
                          recording_download_url, recording_url, render_site_page, requester,
                          resolve_site, sign_in_href, signed_in, site_url)
from . import site_leaderboard

__all__ = [
    "NAV_ID",
    "TEMPLATE",
    "RECORD_TEMPLATE",
    "PILOT_PARAM",
    "SERVER_PARAM",
    "SERVER_ALL",
    "FROM_PARAM",
    "TO_PARAM",
    "MINE_PARAM",
    "FLIGHT_PARAM",
    "CLIP_READY_SECONDS",
    "FLIGHT_MARGIN",
    "DOWNLOAD_CHUNK",
    "DOWNLOAD_MEDIA_TYPE",
    "LIVE_MEDIA_TYPE",
    "ZIP_MAGIC",
    "ZIP_EOCD",
    "ZIP_EOCD_SIZE",
    "ZIP_CD",
    "ZIP_CD_ENTRY_SIZE",
    "EMPTY",
    "NO_MATCH",
    "NOT_FOUND",
    "UNAVAILABLE",
    "BUSY",
    "FlightUnavailable",
    "count",
    "duration",
    "size",
    "day",
    "clock",
    "rows",
    "date_arg",
    "file_path",
    "flight_name",
    "is_open_archive",
    "live_name",
    "view",
    "record_view",
    "clip_offered",
    "clip_door",
    "clips_gated",
    "add_route",
    "detail_route",
    "download_route",
]

log = logging.getLogger(__name__)

#: Whether the "no door here, so clips stay public" line has been written — one per process, not one
#: per request: it is a property of the installation, and every clip already in circulation asks it.
_NO_DOOR_NOTED = False

#: this page's id in ``site_pages.NAV_PATHS`` — the menu's ``Replays`` entry, and an OPTIONAL id: a
#: site that does not name it in its ``nav`` list is not offered the page at all.
NAV_ID = "replays"

TEMPLATE = "site_replays.html"

RECORD_TEMPLATE = "site_replays_record.html"

#: the path (inside the site) of the library — the nav entry's own address, and the prefix one
#: recording's page and its file hang below.
REPLAYS_PATH = NAV_PATHS[NAV_ID]

#: the list's four controls and the value meaning "no server narrowing".
PILOT_PARAM = "q"
#: The filter box's suggestions, beside the library: ``<replays>/pilots.json``.
PILOT_JSON_PATH = f"{REPLAYS_PATH}/pilots.json"
SERVER_PARAM = site_leaderboard.SERVER_PARAM
SERVER_ALL = site_leaderboard.SERVER_ALL
FROM_PARAM = "from"
TO_PARAM = "to"

#: the "my tacviews" switch — one GET flag, so the narrowed list is a link and a bookmark.
MINE_PARAM = "mine"

#: The download route's optional flight selector: a Tacview object id, the aircraft row the clip is
#: cut for. Absent, the route hands over the whole recording.
FLIGHT_PARAM = "flight"

#: A recording whose frame span is no longer than this is trimmed whole quickly enough that its
#: per-flight clip is offered whether or not it carries a checkpoint. A clip costs a prefix scan of
#: the file's text at the measured ~42 MB/s, so 600 s of recording is roughly 25 MB — a couple of
#: seconds at worst, too cheap to hide.
CLIP_READY_SECONDS = 600.0

# The transfer itself — the file path guard, the node windows, the archive probe, the trim and the
# download names — lives in ``core.tacview.transfer``: this page and the machine route call the one
# copy, and the constants above are re-exported from it for this module's own pins.

#: the page's sentences: an index that holds no recording, a filter that matches none, a recording
#: this site does not carry, and a process with no database.
EMPTY = i18n._("No replay has been indexed here yet.")
NO_MATCH = i18n._("No recording matches that filter.")
NOT_FOUND = i18n._("That recording is not on this site.")
GONE = i18n._("The recording's file is no longer available on the node that holds it.")
UNAVAILABLE = i18n._("The statistics database is not available yet, so this page shows no figures.")

#: The busy sentence of the download route. PLAIN TEXT on the wire — no template and no ``i18n._``
#: msgid: it is a retry instruction a client (or a browser downloading a file) reads off a 503, not a
#: page, and the clip surface being saturated says nothing about the recording it asked for.
BUSY = "The download surface is busy right now; retry in a moment."


# --------------------------------------------------------------------------------- formatting

def count(value: Any) -> str:
    """A whole figure with thousands separators; anything unreadable is ``0``."""
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "0"


def duration(value: Any) -> str:
    """A recording's length as ``h:mm:ss``, or ``—`` when it carries none."""
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        return "—"
    if seconds < 0:
        return "—"
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}"


def size(value: Any) -> str:
    """A file's size in the largest unit that keeps it readable, or ``—`` when unreadable."""
    try:
        bytes_ = int(value)
    except (TypeError, ValueError):
        return "—"
    if bytes_ < 0:
        return "—"
    for unit, scale in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if bytes_ >= scale:
            return f"{bytes_ / scale:.1f} {unit}"
    return f"{bytes_} B"


def day(value: Any) -> str:
    """The DATE of a stored timestamp, or ``—`` when it carries none."""
    text = str(value or "")
    return text.split("T", 1)[0] if text else "—"


def clock(value: Any) -> str:
    """The time of day of a stored timestamp, or ``''``."""
    text = str(value or "")
    return text.split("T", 1)[1][:5] if "T" in text else ""


def _recorded_at(entry: dict) -> Any:
    """When the recording was made: its wall clock, or its own time zero when it carries none.

    ``recording_time`` is when the file was written; ``reference_time`` is only the ACMI's time zero,
    which a mission that ships its own date sets to that mission's clock — not to the evening the
    sortie flew. Stored timestamps arrive as ``YYYY-MM-DDTHH:MM:SS`` strings and are printed as they
    came, so nothing is re-interpreted on the way out.
    """
    return entry.get("recording_time") or entry.get("reference_time")


def _offset_label(value: Any) -> str:
    """An aircraft's offset into the recording as ``m:ss`` (or ``h:mm:ss`` past the hour)."""
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        return ""
    hours, rest = divmod(max(seconds, 0), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _wall_clock(value: Any) -> datetime | None:
    """A stored timestamp as a naive UTC datetime, or ``None`` when it carries no readable value.

    The index stores ``RecordingTime`` without a zone — the ACMI's own stamps are UTC — so a value
    that arrives zone-aware is converted to UTC first and then made naive, which keeps the two
    spellings comparable.
    """
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def _utc_label(start: Any, offset: Any) -> str:
    """The UTC moment of an offset into a recording, or ``''`` when the file carries no wall clock.

    *start* is the ACMI's ``RecordingTime``, the moment the file was written; the aircraft offsets
    count seconds from that same file, so their sum is the real-world time of the join or the leave.
    The date is printed only when it differs from the recording's own day — a flight across midnight
    is the one case a bare clock would read wrong. A recording that carries no ``RecordingTime``
    answers nothing: its ``ReferenceTime`` is a mission clock, and printing that as UTC would name an
    hour the flight never flew at.
    """
    base = _wall_clock(start)
    if base is None:
        return ""
    try:
        seconds = float(offset)
    except (TypeError, ValueError):
        return ""
    moment = base + timedelta(seconds=seconds)
    if moment.date() != base.date():
        return moment.strftime("%Y-%m-%d %H:%M:%S UTC")
    return moment.strftime("%H:%M:%S UTC")


def date_arg(value: Any) -> date | None:
    """A ``YYYY-MM-DD`` query value as a date, or ``None`` — a malformed day narrows nothing."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


# --------------------------------------------------------------------------------- the rows

def rows(answer: dict, resolved: Any) -> list[dict]:
    """The read's rows with their detail link and the figures the table prints."""
    rendered: list[dict] = []
    for entry in (answer or {}).get("rows") or ():
        ident = entry.get("id")
        rendered.append({
            "id": ident,
            "href": recording_url(resolved, ident),
            "download_href": recording_download_url(resolved, ident),
            "title": entry.get("title") or str(entry.get("path") or "").rsplit("/", 1)[-1],
            "server": entry.get("server_name") or "",
            "date": day(_recorded_at(entry)),
            "time": clock(_recorded_at(entry)),
            "length": duration(entry.get("duration")),
            "size": size(entry.get("size")),
            "aircraft": count(entry.get("aircraft")),
            "recorder": entry.get("data_recorder") or "",
        })
    return rendered


def _href(resolved: Any, *, pilot: str = "", server: Any = None, date_from: Any = None,
          date_to: Any = None, mine: bool = False, page: int = 1) -> str:
    """This page's address for one combination of its controls (page 1 is left out)."""
    params: dict[str, Any] = {}
    if pilot:
        params[PILOT_PARAM] = pilot
    if server:
        params[SERVER_PARAM] = server
    if date_from:
        params[FROM_PARAM] = date_from.isoformat()
    if date_to:
        params[TO_PARAM] = date_to.isoformat()
    if mine:
        params[MINE_PARAM] = "1"
    if page > 1:
        params[PAGE_PARAM] = page
    address = site_url(resolved, NAV_PATHS[NAV_ID])
    return f"{address}?{urlencode(params)}" if params else address


def server_options(resolved: Any, chosen: str | None, *, pilot: str, date_from: Any,
                   date_to: Any, mine: bool) -> list[dict]:
    """``All servers`` first, then the site's own servers in name order, the chosen one marked."""
    entries = [{"key": SERVER_ALL, "label": i18n._("All servers"), "on": chosen is None,
                "href": _href(resolved, pilot=pilot, date_from=date_from, date_to=date_to,
                              mine=mine)}]
    for name in sorted(str(name) for name in (getattr(resolved, "servers", ()) or ())):
        entries.append({"key": name, "label": name, "on": chosen == name,
                        "href": _href(resolved, pilot=pilot, server=name, date_from=date_from,
                                      date_to=date_to, mine=mine)})
    return entries


# --------------------------------------------------------------------------------- the views

def view(resolved: Any, answer: dict | None, *, pilot: str = "", server: Any = None,
         date_from: Any = None, date_to: Any = None, mine: bool = False, page: int = 1,
         mine_available: bool = False, unavailable: bool = False) -> dict:
    """The list page's whole model from the read's own answer — pure, so a test can pin it.

    ``answer`` is ``None`` on an installation whose database carries no replay index: the page then
    prints :data:`EMPTY` and draws no table and no controls. ``total`` 0 with a filter in force is
    a different sentence (:data:`NO_MATCH`) — a filtered emptiness is not an unindexed site.
    """
    found = rows(answer or {}, resolved)
    offset = int((answer or {}).get("offset") or 0)
    total = int((answer or {}).get("total") or 0)
    size_ = int((answer or {}).get("limit") or site_reads.REPLAY_PAGE_SIZE)
    filtered = bool(pilot or server or date_from or date_to or mine)
    return {
        "available": answer is not None,
        "unavailable": bool(unavailable),
        "rows": found,
        "empty": not found,
        "indexed": answer is not None,
        "filtered": filtered,
        "sentence": NO_MATCH if filtered else EMPTY,
        "pilot": pilot,
        "server": server,
        "date_from": date_from.isoformat() if date_from else "",
        "date_to": date_to.isoformat() if date_to else "",
        "mine": bool(mine),
        "mine_available": bool(mine_available),
        "mine_href": _href(resolved, pilot=pilot, server=server, date_from=date_from,
                           date_to=date_to, mine=not mine),
        "all_href": _href(resolved, pilot=pilot, server=server, date_from=date_from,
                          date_to=date_to),
        "form_action": site_url(resolved, NAV_PATHS[NAV_ID]),
        "pilot_search_href": site_url(resolved, PILOT_JSON_PATH),
        "clear_href": _href(resolved),
        "total": count(total),
        "page": int(page),
        "size": size_,
        "first": offset + 1 if found else 0,
        "last": offset + len(found),
        "has_prev": page > 1,
        "prev_href": _href(resolved, pilot=pilot, server=server, date_from=date_from,
                           date_to=date_to, mine=mine, page=page - 1) if page > 1 else None,
        "next_href": _href(resolved, pilot=pilot, server=server, date_from=date_from,
                           date_to=date_to, mine=mine, page=page + 1)
        if found and offset + len(found) < total else None,
        "first_href": _href(resolved, pilot=pilot, server=server, date_from=date_from,
                            date_to=date_to, mine=mine),
        "past_end": not found and page > 1,
        # a recording names a server only when exactly one instance owns its export directory. A
        # SHARED directory (the common case) names none, and a filter that then hides every row is
        # worse than no filter: the row is shown instead, and the whole control is left out while
        # nothing in view carries a name.
        "server_filter": any(entry["server"] for entry in found),
        "server_options": server_options(resolved, server, pilot=pilot, date_from=date_from,
                                         date_to=date_to, mine=mine),
    }


def _title_html(title: str) -> Markup:
    """The recording's name with a line-break opportunity at every separator it carries.

    A Tacview mission name is one unbroken token (``SERVER_1_OPERATION_URBAN_THUNDER``), so the page
    heading has nowhere to wrap and runs out of its column onto the figure beside it. ``<wbr>`` after
    each ``_`` and ``/`` gives the heading a break at the separator instead of mid-word. The name is
    escaped first: it is a file name from another machine, never markup.
    """
    # escaped as a plain str first: Markup.replace() escapes the replacement, which would print the
    # <wbr> as text instead of breaking the line
    escaped = str(escape(title))
    return Markup(escaped.replace("_", "_<wbr>").replace("/", "/<wbr>"))


def _note_no_door() -> None:
    """Say once per process that this installation enables no door, so clips stay public."""
    global _NO_DOOR_NOTED
    if not _NO_DOOR_NOTED:
        _NO_DOOR_NOTED = True
        log.debug("Replays: this installation enables no sign-in door, so per-flight clips stay "
                  "public.")


def clip_door(request: Request, resolved: Any, target: str | None = None) -> str | None:
    """The sign-in address a per-flight clip stands behind, or ``None`` when one needs no door.

    ``None`` answers two different situations and the caller treats them the same: the visitor is
    already signed in, or this installation enables no door at all. Clips stay public in the second
    case — gating them where nobody can sign in would make every one of them permanently
    unreachable — and the first time that is read the module says so, once per process.

    *target* is where the door hands the visitor back; the request's own address (query string
    included) when the caller names none, so a ``?flight=`` request returns to the clip and not to
    the page above it. :func:`site_pages.safe_return` is the one rule that keeps that inside the
    site.
    """
    if signed_in(request):
        return None
    if target is None:
        path = str(request.url.path or "")
        query = str(request.url.query or "")
        target = f"{path}?{query}" if query else path
    door = sign_in_href(request, resolved, target)
    if door is None:
        _note_no_door()
    return door


def clips_gated(request: Request, resolved: Any) -> bool:
    """Whether this page's per-flight clips are held behind the site's sign-in door.

    ``False`` is a signed-in visitor or an installation that enables no door — the two cases in
    which a clip's link is the clip's own address, so the page model asks this once and draws the
    per-row links off the answer instead of authenticating per row. A gated page draws no
    per-flight link at all: the door is the header's, and a link that is not drawn is not followed.
    """
    if signed_in(request):
        return False
    if sign_in_href(request, resolved) is None:
        _note_no_door()
        return False
    return True


def clip_offered(entry: dict, checkpoints_indexed: bool) -> bool:
    """Whether one recording's per-flight clip is cheap enough to offer on its page.

    A clip trims from the recording's first frame unless it can resume at a stored checkpoint, so it
    is offered when the recording carries one (:data:`site_reads.replay_recording`'s
    ``has_checkpoint``), when the recording is short enough to be scanned whole quickly
    (:data:`CLIP_READY_SECONDS`), or when the checkpoint table holds no row at all — the feature is
    off or nothing is indexed yet, and the page then offers every clip exactly as before. A recording
    whose frame span was never measured (``NULL`` or ``0``) is not short: only a measured span
    decides.
    """
    if entry.get("has_checkpoint"):
        return True
    if not checkpoints_indexed:
        return True
    span = entry.get("duration")
    if span is None:
        return False
    try:
        seconds = float(span)
    except (TypeError, ValueError):
        return False
    return 0 < seconds <= CLIP_READY_SECONDS


def _flight_label(pilot: str, kind: str, joined: str, left: str) -> str:
    """The words a per-flight link would carry, as plain text: who flew it and when they were in.

    Every part is already on the row — the pilot's name (its type when the ACMI names no pilot) and
    the join/leave offsets the row prints — so a visitor who may not click loses the click only.
    """
    parts = [pilot or kind]
    if joined:
        parts.append(f"{joined}–{left}" if left else joined)
    return " · ".join(part for part in parts if part)


def record_view(answer: dict | None, resolved: Any, gated: bool = False) -> dict:
    """One recording's page model from the read's own answer, or the not-found state.

    ``gated`` is :func:`clips_gated`'s answer for the visitor asking: ``True`` when the per-flight
    clips stand behind this installation's sign-in door, so the page draws no per-flight link at all
    — each row keeps its own label as text and the page carries one sentence naming the sign-in. The
    OFFER gate still runs first — a recording whose clip is too expensive to trim advertises nothing
    per flight, signed in or not.
    """
    if not answer or not answer.get("recording"):
        return {"found": False, "unavailable": False, "sentence": NOT_FOUND, "aircraft": [],
                "offer_clip": True, "clips_gated": False,
                "back_href": site_url(resolved, REPLAYS_PATH)}
    entry = dict(answer.get("recording") or {})
    ident = entry.get("id")
    download = recording_download_url(resolved, ident)
    offer_clip = clip_offered(entry, bool(answer.get("checkpoints_indexed")))
    aircraft = []
    for track in answer.get("aircraft") or ():
        object_id = track.get("object_id")
        clip_href = f"{download}?{FLIGHT_PARAM}={object_id}" if download and offer_clip else ""
        joined = _offset_label(track.get("created_offset"))
        left = _offset_label(track.get("deleted_offset"))
        aircraft.append({
            "id": object_id,
            "pilot": track.get("pilot") or "",
            "type": track.get("type") or "",
            "name": track.get("name") or "",
            "group": track.get("group_name") or "",
            "joined": joined,
            "left": left,
            "joined_utc": _utc_label(entry.get("recording_time"), track.get("created_offset")),
            "left_utc": _utc_label(entry.get("recording_time"), track.get("deleted_offset")),
            # gated: no per-flight address of any kind — the row keeps its own label as text
            "download_href": "" if gated else clip_href,
            "label": _flight_label(track.get("pilot") or "", track.get("type") or "", joined, left),
        })
    return {
        "found": True,
        "unavailable": False,
        "id": ident,
        "title": entry.get("title") or str(entry.get("path") or "").rsplit("/", 1)[-1],
        "title_html": _title_html(entry.get("title")
                                  or str(entry.get("path") or "").rsplit("/", 1)[-1]),
        "server": entry.get("server_name") or "",
        "date": day(_recorded_at(entry)),
        "time": clock(_recorded_at(entry)),
        "reference": str(entry.get("reference_time") or "").replace("T", " ")[:16],
        "length": duration(entry.get("duration")),
        "size": size(entry.get("size")),
        "aircraft_total": count(len(aircraft)),
        "data_source": entry.get("data_source") or "",
        "recorder": entry.get("data_recorder") or "",
        "aircraft": aircraft,
        "pilot_options": sorted({track["pilot"] for track in aircraft if track["pilot"]}),
        "offer_clip": offer_clip,
        "clips_gated": bool(gated and offer_clip),
        "download_href": recording_download_url(resolved, ident),
        "back_href": site_url(resolved, REPLAYS_PATH),
    }


# --------------------------------------------------------------------------------- the download

# The file guard, the node windows, the archive probe, the trim and the download names are
# ``core.tacview.transfer``'s: this page prepares an answer through ``prepare`` and renders it.

# --------------------------------------------------------------------------------- the route

def _served(resolved: Any) -> bool:
    """Whether this site's menu links to the page — an OPTIONAL id is served only where it is named."""
    if not page_offered(NAV_ID):
        return False
    getter = getattr(resolved, "page_enabled", None)
    return bool(getter(NAV_ID)) if callable(getter) else False


def _not_served(request: Request, site: Any, resolved: Any) -> Response:
    """The site's own not-found answer for a page this site's menu does not link to."""
    return render_site_page(request, site, TEMPLATE, active=NAV_ID, resolved=resolved,
                            model=view(resolved, None), status_code=404)


def add_route(router: APIRouter, site: Any) -> str:
    """Serve the replay library at *site*'s ``replays`` address and return the registered path."""
    path = site_url(site, REPLAYS_PATH)

    async def site_replays(request: Request) -> Response:
        resolved = resolve_site(request, site)
        if not _served(resolved):
            return _not_served(request, site, resolved)
        query = request.query_params
        pilot = str(query.get(PILOT_PARAM) or "").strip()[:80]
        server = site_leaderboard._server(query.get(SERVER_PARAM), resolved)
        date_from = date_arg(query.get(FROM_PARAM))
        date_to = date_arg(query.get(TO_PARAM))
        if date_from and date_to and date_to < date_from:
            date_to = None
        page = normalise_page(query.get(PAGE_PARAM))
        mine = str(query.get(MINE_PARAM) or "").strip().lower() in {"1", "on", "true", "yes"}
        db = pool()
        who = identity(request) if db is not None else None
        names: list[str] = []
        ucids: list[str] = []
        if db is not None and who is not None:
            names = await site_reads.replay_pilot_names(resolved, db, getattr(who, "subject", ""))
            if names:
                # the names probe is also the "the players tables are here" probe
                ucids = await site_reads.my_ucids(resolved, db, getattr(who, "subject", ""))
        if not names:
            mine = False
        model_args = {"pilot": pilot, "server": server, "date_from": date_from,
                      "date_to": date_to, "mine": mine, "page": page,
                      "mine_available": bool(names)}
        if db is None:
            model = view(resolved, None, unavailable=True, **model_args)
            model["sentence"] = UNAVAILABLE
        else:
            answer = await site_reads.replay_recordings(
                resolved, db, pilot=pilot, server=server, date_from=date_from, date_to=date_to,
                pilots=names if mine else None, ucids=ucids if mine else None,
                offset=max(page - 1, 0) * site_reads.REPLAY_PAGE_SIZE)
            model = view(resolved, answer, **model_args)
        return render_site_page(request, site, TEMPLATE, active=NAV_ID, resolved=resolved,
                                model=model)

    router.add_api_route(path, site_replays, methods=["GET"], response_class=HTMLResponse,
                         name=f"site-replays-{site.key}")
    return path


def pilot_route(router: APIRouter, site: Any) -> str:
    """Serve the pilot filter's JSON suggestions at *site*'s :data:`PILOT_JSON_PATH`.

    The names come from the recordings themselves, so a name is offered only when the library holds a
    recording that carries it — the same rule the list's ``pilot`` term applies. A one-character query
    answers an empty list and runs NO statement: a lone letter names almost every pilot, and the
    shared suggestion script does not ask before the second character either. A site without a bus
    answers the same empty list, leaving the plain form to submit as it always did.
    """
    path = site_url(site, PILOT_JSON_PATH)

    async def site_replays_pilots(request: Request) -> JSONResponse:
        resolved = resolve_site(request, site)
        if not _served(resolved):
            return JSONResponse({"pilots": []})
        query = str(request.query_params.get(PILOT_PARAM) or "").strip()
        if len(query) < 2:
            return JSONResponse({"pilots": []})
        db = pool()
        if db is None:
            return JSONResponse({"pilots": []})
        return JSONResponse({"pilots": await site_reads.replay_pilots(resolved, db, query)})

    router.add_api_route(path, site_replays_pilots, methods=["GET"], response_class=JSONResponse,
                         name=f"site-replays-pilots-{site.key}")
    return path


def detail_route(router: APIRouter, site: Any) -> str:
    """Serve one recording's page at the library's path plus the recording's id."""
    path = site_url(site, f"{REPLAYS_PATH}/{{recording_id:int}}")

    async def site_replays_record(request: Request, recording_id: int) -> Response:
        resolved = resolve_site(request, site)
        if not _served(resolved):
            return _not_served(request, site, resolved)
        db = pool()
        if db is None:
            model = {**record_view(None, resolved), "unavailable": True, "sentence": UNAVAILABLE}
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, model=model)
        answer = await site_reads.replay_recording(resolved, db, recording_id)
        if not answer:
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, model=record_view(None, resolved),
                                    status_code=404)
        return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID, resolved=resolved,
                               model=record_view(answer, resolved,
                                                 gated=clips_gated(request, resolved)))

    router.add_api_route(path, site_replays_record, methods=["GET"], response_class=HTMLResponse,
                         name=f"site-replays-record-{site.key}")
    return path


async def _checkpoint(resolved: Any, db: Any, recording_id: Any, start: float) -> dict | None:
    """This site's nearest stored checkpoint for a clip's window, or ``None``.

    The read is an accelerator and nothing else, so a database that refuses it leaves the clip to its
    from-zero pass: a checkpoint may make a download faster and can never make it fail.
    """
    try:
        return await site_reads.replay_checkpoint(resolved, db, recording_id, start)
    except Exception as exc:
        log.warning("Replays: recording %s has no readable checkpoint (%s); the clip is read from "
                    "its first frame.", recording_id, exc)
        return None


def download_route(router: APIRouter, site: Any) -> str:
    """Serve one recording's file, streamed window by window from the node that holds it.

    The row is read first and it is the site-scoped one: a recording of another site's servers
    reaches no row and answers the not-found document, so the route never confirms that an id is
    real. The stored path is then checked against its recorded root — an escaping path is refused
    the same way — and only then is a node asked for a window. No whole-file read happens here.

    An optional ``flight=<object_id>`` cuts one aircraft's window out of the recording: typed into
    ``core.tacview.trim_stream`` straight from the node's windows, so the clip is never collected
    in memory either. The flight row is read through the same site scope; an object id the
    recording does not carry (or another site's recording) answers the not-found document. Without
    the flag the whole file is handed over exactly as before — it stays public, because it is the
    recording, and only the per-flight trim is asked for by a signed-in visitor: a ``?flight=``
    request from a visitor who is not signed in answers a 307 to :func:`clip_door`'s address (the
    SAME address, query string included) and never a byte of the clip. On an installation that
    enables no door the clip answers exactly as it did before the gate.

    A clip whose trim produces nothing — an aircraft row whose window starts past the file's last
    frame, i.e. an index row a replaced file has outlived — answers that same not-found document.
    The recording's own catalogue row carries its frame span (``duration``), on the axis the trim's
    window starts on: a window that starts past that span is refused here in ONE comparison, before
    the node is asked for a byte — the only cheap verdict for a wrapped recording, whose compressed
    tail is not frames. A span the index never measured (NULL, or the column's own 0) decides
    nothing and keeps the older doors: for a plain recording the verdict is read from the file's
    TAIL (one bounded window plus one from the end), and the probe is handed to the scan as its
    first window, so a stale row costs two reads instead of the prefix pass; a wrapped recording
    without a span keeps the scan's own verdict, within ``core.tacview.transfer.STATUS_GRACE``.
    Past that grace the status line and the headers go out while the trim finishes — the scan
    replays every frame before the window to know the state there, minutes on a multi-GB export —
    instead of leaving the client on a silent connection.

    A LIVE RECORDING IS HANDED OVER AS ITS TEXT. With compression on, DCS writes the running export
    as a ``.zip.acmi`` whose directory is not written until the recording closes, and Tacview and
    7-zip both refuse such a file. Three small reads of the stored file — its head, its final
    end-of-central-directory record and the directory entry that record names — decide it through
    :func:`core.tacview.acmi.closed_archive`, because a stream DCS has appended chunk after chunk to
    also ENDS with a valid record while the bytes before it belong to earlier archives. An open one
    is streamed through the ACMI reader as ``text/plain`` and named as the recording — the member's
    own text, never the unfinished archive. A closed archive, a plain ``.txt.acmi``, a plain
    ``.acmi``, a file shorter than the directory record and a file that is no zip all travel the
    byte path exactly as before, and so does a file whose slices cannot be read at all.
    """
    path = site_url(site, f"{REPLAYS_PATH}/{{recording_id:int}}/download")

    async def site_replays_download(request: Request, recording_id: int) -> Response:
        resolved = resolve_site(request, site)
        if not _served(resolved):
            return _not_served(request, site, resolved)
        # the per-flight clip is asked for by a signed-in visitor: answered with the door BEFORE the
        # row is read, so a stranger's request costs no statement and hands over no byte
        flight = str(request.query_params.get(FLIGHT_PARAM) or "").strip()
        if flight:
            door = clip_door(request, resolved)
            if door is not None:
                return RedirectResponse(door, status_code=307)
        db = pool()
        if db is None:
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved,
                                    model={**record_view(None, resolved), "unavailable": True,
                                           "sentence": UNAVAILABLE})
        answer = await site_reads.replay_recording(resolved, db, recording_id)
        if not answer:
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, model=record_view(None, resolved),
                                    status_code=404)
        entry = answer.get("recording") or {}
        full = file_path(entry.get("root"), entry.get("path"))
        holder = node(entry.get("node_name")) if full else None
        if not full or holder is None:
            log.warning("Replays: recording %s cannot be handed over (path refused or node "
                        "unreachable).", recording_id)
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, model=record_view(None, resolved),
                                    status_code=404)
        track = None
        seed = None
        if flight:
            track = await site_reads.replay_aircraft(resolved, db, recording_id, flight)
            if not track:
                log.info("Replays: recording %s carries no flight %s for this site.",
                         recording_id, flight)
                return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                        resolved=resolved, model=record_view(None, resolved),
                                        status_code=404)
            # the recording's own frame span is the axis the trim's start is on: a window that
            # starts past it holds no frame, refused in one comparison before a single read. Only
            # a measured span decides — the column defaults to 0, and a NULL or 0 is a catalogue
            # figure the index never wrote, never a reason to refuse the download.
            start = max(float(track.get("created_offset") or 0.0) - FLIGHT_MARGIN, 0.0)
            span = entry.get("duration")
            try:
                span = float(span) if span is not None else None
            except (TypeError, ValueError):
                span = None
            if span is not None and span > 0:
                if start > span:
                    log.info("Replays: recording %s flight %s starts at %g, past the recording's "
                             "frame span (%g).", recording_id, flight, start, span)
                    return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                            resolved=resolved, model=record_view(None, resolved),
                                            status_code=404)
            # the nearest stored checkpoint at or before the window: the trim resumes there instead
            # of replaying the recording from its first frame. ONE indexed SELECT, and it never
            # decides the answer — a read that fails or answers no row leaves the clip to its
            # from-zero pass.
            seed = checkpoint_seed(await _checkpoint(resolved, db, recording_id, start))
        try:
            prepared = await prepare(holder, full, flight=track, chunk=DOWNLOAD_CHUNK, seed=seed)
        except TransferBusy as exc:
            log.warning("Replays: recording %s cannot be handed over yet (%s); asked by %s.",
                        recording_id, exc, requester(request))
            return Response(status_code=503, content=BUSY,
                            media_type="text/plain; charset=utf-8",
                            headers={"Retry-After": "30"})
        except FlightUnavailable as exc:
            log.warning("Replays: recording %s flight %s holds no clip (%s).",
                        recording_id, flight, exc)
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, model=record_view(None, resolved),
                                    status_code=404)
        except TransferUnavailable as exc:
            log.warning("Replays: recording %s names a file the node cannot hand over (%s).",
                        recording_id, exc)
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved,
                                    model={**record_view(None, resolved), "sentence": GONE},
                                    status_code=404)
        return StreamingResponse(prepared.pieces, media_type=prepared.media_type,
                                 headers={"Content-Disposition":
                                          content_disposition(prepared.filename,
                                                              "recording.acmi")})

    router.add_api_route(path, site_replays_download, methods=["GET"], response_class=Response,
                         name=f"site-replays-download-{site.key}")
    return path
