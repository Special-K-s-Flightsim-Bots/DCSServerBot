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
200 whose body never carries a byte.
"""
from __future__ import annotations

import asyncio
import logging
import os
import queue
import string
import struct
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Any, AsyncIterator
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from markupsafe import Markup, escape

from core.tacview import closed_archive, open_acmi_stream, trim_stream

from .. import i18n, site_reads
from ..readmodels.views import PAGE_PARAM, normalise_page
from ..site_pages import (NAV_PATHS, identity, node, page_offered, pool,
                          recording_download_url, recording_url, render_site_page, resolve_site,
                          site_url)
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
    "add_route",
    "detail_route",
    "download_route",
]

log = logging.getLogger(__name__)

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

#: the download route's optional flight selector: a Tacview object id, the aircraft row the clip is
#: cut for. Absent, the route hands over the whole recording.
FLIGHT_PARAM = "flight"

#: the seconds either side of a flight's own window that a clip keeps, so neither the first nor the
#: last frame of the sortie is cut off.
FLIGHT_MARGIN = 10.0

#: how much of the file one node read hands over. The primitive's own ceiling is 1 MiB, so this is
#: the largest window a single call may ask for and one chunk per call.
DOWNLOAD_CHUNK = 1024 * 1024

#: the media type of a recording: an ACMI is a text format, but it is handed over as a download and
#: the browser must never try to render it.
DOWNLOAD_MEDIA_TYPE = "application/octet-stream"

#: the media type of a live recording handed over as the text it reads: the bytes are ACMI text, and
#: the attachment header still keeps the browser from rendering them.
LIVE_MEDIA_TYPE = "text/plain"

#: the zip local file header's signature, which opens every member of an archive, the
#: end-of-central-directory record that closes an archive together with its fixed size, and the
#: central-directory entry that record points at with the length of its fixed prefix.
ZIP_MAGIC = b"PK\x03\x04"
ZIP_EOCD = b"PK\x05\x06"
ZIP_EOCD_SIZE = 22
ZIP_CD = b"PK\x01\x02"
ZIP_CD_ENTRY_SIZE = 46

#: the page's sentences: an index that holds no recording, a filter that matches none, a recording
#: this site does not carry, and a process with no database.
EMPTY = i18n._("No replay has been indexed here yet.")
NO_MATCH = i18n._("No recording matches that filter.")
NOT_FOUND = i18n._("That recording is not on this site.")
GONE = i18n._("The recording's file is no longer available on the node that holds it.")
UNAVAILABLE = i18n._("The statistics database is not available yet, so this page shows no figures.")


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


def record_view(answer: dict | None, resolved: Any) -> dict:
    """One recording's page model from the read's own answer, or the not-found state."""
    if not answer or not answer.get("recording"):
        return {"found": False, "unavailable": False, "sentence": NOT_FOUND, "aircraft": [],
                "back_href": site_url(resolved, REPLAYS_PATH)}
    entry = dict(answer.get("recording") or {})
    ident = entry.get("id")
    download = recording_download_url(resolved, ident)
    aircraft = []
    for track in answer.get("aircraft") or ():
        object_id = track.get("object_id")
        aircraft.append({
            "id": object_id,
            "pilot": track.get("pilot") or "",
            "type": track.get("type") or "",
            "name": track.get("name") or "",
            "group": track.get("group_name") or "",
            "joined": _offset_label(track.get("created_offset")),
            "left": _offset_label(track.get("deleted_offset")),
            "joined_utc": _utc_label(entry.get("recording_time"), track.get("created_offset")),
            "left_utc": _utc_label(entry.get("recording_time"), track.get("deleted_offset")),
            "download_href": f"{download}?{FLIGHT_PARAM}={object_id}" if download else "",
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
        "download_href": recording_download_url(resolved, ident),
        "back_href": site_url(resolved, REPLAYS_PATH),
    }


# --------------------------------------------------------------------------------- the download

def file_path(root: Any, path: Any) -> str | None:
    """The full path of a recording's file, or ``None`` when it leaves the recorded root.

    The stored ``path`` is relative to the exported directory the indexer scanned, '/'-separated.
    Anything absolute, anything carrying a drive letter and anything holding a ``..`` segment is
    refused here: a recording's row can only name a file below the root it was indexed from.
    """
    base = str(root or "").replace("\\", "/").rstrip("/")
    text = str(path or "").replace("\\", "/")
    if not base or not text or text.startswith("/"):
        return None
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    if ":" in parts[0]:
        return None
    return base + "/" + "/".join(parts)


async def _windows(holder: Any, path: str):
    """Yield the file's bytes one bounded window at a time, in order.

    A file that disappears mid-stream ends the body there: the status line has already gone out, so
    the only honest answers left are a short body and a warning — never an exception that aborts the
    response with a traceback.
    """
    offset = 0
    while True:
        try:
            chunk, total, _identity = await holder.read_file_window(path, length=DOWNLOAD_CHUNK,
                                                                   offset=offset)
        except OSError as exc:
            log.warning("Replays: the recording stopped being readable mid-stream (%s).", exc)
            return
        if not isinstance(chunk, (bytes, bytearray)):
            return
        payload = bytes(chunk)
        if not payload:
            return
        yield payload
        offset += len(payload)
        if isinstance(total, int) and offset >= total:
            return


def flight_name(path: Any, pilot: Any) -> str:
    """The download name of one flight: the recording's own name plus the pilot's.

    Anything that is not a plain file-name character is dropped, so an operator-supplied pilot name
    cannot add a path segment or a quote to the header.
    """
    base = os.path.splitext(os.path.basename(str(path or "")))[0] or "recording"
    allowed = set(string.ascii_letters + string.digits + "-_ ")
    who = "".join(char for char in str(pilot or "") if char in allowed).strip(" -_")
    return f"{base}-{who or 'flight'}.acmi"


def is_open_archive(head: Any, eocd: Any, entry: Any, total: Any) -> bool:
    """Whether a stored file is a zip archive that is NOT finished — hand over its text.

    True means "read the member and hand the recording over as text"; the verdict itself is
    :func:`core.tacview.acmi.closed_archive`'s, negated. A plain ``.txt.acmi``, a finished archive, an
    archive carrying several members and a file whose size is unknown are all False: those travel the
    byte path exactly as they are stored. An appended stream — an export DCS is still writing, which
    ends with the record of its last chunk — is NOT finished either, so it answers True.

    ``head`` is the file's first bytes, ``eocd`` its final :data:`ZIP_EOCD_SIZE` bytes, ``entry`` the
    :data:`ZIP_CD_ENTRY_SIZE` bytes of the central-directory entry the record points at (``None``
    when the record is missing or unreadable) and ``total`` the file's size. A file that does not
    open like a zip at all, and one shorter than the record, is False whatever its slices say: there
    is no member to read.
    """
    if not isinstance(total, int) or total < ZIP_EOCD_SIZE:
        return False
    if not bytes(head or b"").startswith(ZIP_MAGIC):
        return False
    return not closed_archive(bytes(head), bytes(eocd or b""),
                              None if entry is None else bytes(entry), total)


async def _archive_slices(holder: Any, path: str, head: bytes, total: Any) -> tuple[bytes, bytes | None]:
    """The end-of-central-directory record of *path* and the directory entry it points at.

    The three reads the verdict needs come off the node in bounded windows, the same way the file
    itself does: four bytes from the head (already read by the caller), the final record, then the
    entry that record names. A file that does not open like a zip is not asked for anything else.
    """
    if not (isinstance(total, int) and total >= ZIP_EOCD_SIZE and head.startswith(ZIP_MAGIC)):
        return b"", None
    eocd, _total, _identity = await holder.read_file_window(path, length=ZIP_EOCD_SIZE,
                                                           offset=total - ZIP_EOCD_SIZE)
    eocd = bytes(eocd) if isinstance(eocd, (bytes, bytearray)) else b""
    if len(eocd) != ZIP_EOCD_SIZE or not eocd.startswith(ZIP_EOCD):
        return eocd, None
    offset = struct.unpack("<I", eocd[16:20])[0]
    entry, _total, _identity = await holder.read_file_window(path, length=ZIP_CD_ENTRY_SIZE,
                                                             offset=offset)
    return eocd, bytes(entry) if isinstance(entry, (bytes, bytearray)) else None


def live_name(path: Any) -> str:
    """The download name of a live recording: its own name with the archive suffix dropped.

    ``…-DCS-Host-x.zip.acmi`` is handed over as the text it reads, so the name is the recording's,
    ending ``.acmi``. A stored name that is no ``.zip.acmi`` keeps its stem.
    """
    base = os.path.basename(str(path or "").replace("\\", "/")) or "recording.zip.acmi"
    if base.lower().endswith(".zip.acmi"):
        return base[: -len(".zip.acmi")] + ".acmi"
    return (os.path.splitext(base)[0] or "recording") + ".acmi"


async def _read_window(holder: Any, path: str, offset: int) -> tuple[bytes, bool]:
    """One node window from *offset*, with whether it already reaches the end of the file."""
    chunk, total, _identity = await holder.read_file_window(path, length=DOWNLOAD_CHUNK,
                                                           offset=offset)
    payload = bytes(chunk) if isinstance(chunk, (bytes, bytearray)) else b""
    if not payload:
        return b"", True
    return payload, isinstance(total, int) and offset + len(payload) >= total


class _NodeChunks:
    """A sync iterator over a node's file windows, for the thread that trims them.

    ``read_file_window`` is a coroutine, so each window is scheduled on the request's own loop and
    awaited here; the trim that consumes these windows is plain CPU work and runs beside it.
    """

    __slots__ = ("_holder", "_path", "_loop", "_offset", "_done")

    def __init__(self, holder: Any, path: str, loop: Any):
        self._holder = holder
        self._path = path
        self._loop = loop
        self._offset = 0
        self._done = False

    def __iter__(self) -> "_NodeChunks":
        return self

    def __next__(self) -> bytes:
        if self._done:
            raise StopIteration
        pending = asyncio.run_coroutine_threadsafe(
            _read_window(self._holder, self._path, self._offset), self._loop)
        payload, complete = pending.result()
        if not payload:
            self._done = True
            raise StopIteration
        self._offset += len(payload)
        self._done = complete
        return payload


class FlightUnavailable(Exception):
    """A flight clip that holds no bytes: its window starts past the file's last frame."""


class _Streamed:
    """A worker thread's byte pieces, drained by the response that streams them.

    The worker hands its pieces back through a two-slot queue, so a slow reader slows the node reads
    instead of growing a buffer; a closed response sets the stop event and the worker unwinds at its
    next put. :meth:`open` waits for the first piece, so a producer that ends without one
    (:class:`FlightUnavailable`) is known before a status line is sent; :meth:`pieces` alone is the
    whole answer for a producer that has nothing to refuse.
    """

    __slots__ = ("_pieces", "_stop", "_done", "_first", "_failure", "_task")

    #: what the warning calls this stream when it stops before its end
    failure_note = "a stream"

    def __init__(self) -> None:
        self._pieces: queue.Queue = queue.Queue(maxsize=2)
        self._stop = threading.Event()
        self._done = object()
        self._first: bytes | None = None
        self._failure: BaseException | None = None
        self._task: asyncio.Task | None = None

    def produce(self) -> None:
        """Feed the worker's pieces to :meth:`offer`, returning when the source ends."""
        raise NotImplementedError

    def offer(self, piece: Any) -> bool:
        while not self._stop.is_set():
            try:
                self._pieces.put(piece, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def _work(self) -> None:
        try:
            self.produce()
        except Exception as exc:  # a refused source: nothing more arrives
            self._failure = exc
        finally:
            self.offer(self._done)

    async def open(self) -> None:
        """Start the worker and wait for its first piece; a stream that ends first is refused."""
        self._task = asyncio.create_task(asyncio.to_thread(self._work))
        while True:
            try:
                piece = await asyncio.to_thread(self._pieces.get, timeout=0.5)
            except queue.Empty:
                continue
            if piece is not self._done:
                self._first = piece
                return
            break
        failure, self._failure = self._failure, None
        await self.close()
        raise FlightUnavailable(str(failure) if failure else "the stream ended before its first piece")

    async def pieces(self) -> AsyncIterator[bytes]:
        """Yield the pieces: the one :meth:`open` took, then the worker's, to the sentinel."""
        try:
            if self._first is not None:
                yield self._first
                self._first = None
            while True:
                try:
                    piece = await asyncio.to_thread(self._pieces.get, timeout=0.5)
                except queue.Empty:
                    if self._stop.is_set():
                        return
                    continue
                if piece is self._done:
                    return
                yield piece
        finally:
            if self._failure is not None:
                log.warning("Replays: %s stopped before its end (%s).", self.failure_note,
                            self._failure)
            await self.close()

    async def start(self) -> "_Streamed":
        """Start the worker without waiting for a piece: the status line is already the answer."""
        self._task = asyncio.create_task(asyncio.to_thread(self._work))
        return self

    async def close(self) -> None:
        """Stop the worker at its next put and wait for it to unwind."""
        self._stop.set()
        if self._task is not None:
            await self._task

    def __del__(self) -> None:
        # a response whose body never started: the worker still stops at its next put
        self._stop.set()


class _Clip(_Streamed):
    """One aircraft's trim in progress: the node's windows cut to the flight's own window."""

    __slots__ = ("_holder", "_path", "_loop", "_start", "_end")

    failure_note = "a flight clip"

    def __init__(self, holder: Any, path: str, start: float, end: float):
        super().__init__()
        self._holder = holder
        self._path = path
        self._loop = asyncio.get_running_loop()
        self._start = start
        self._end = end

    def produce(self) -> None:
        trim_stream(_NodeChunks(self._holder, self._path, self._loop),
                    lambda text: self.offer(text.encode("utf-8")), self._start, self._end)


class _LiveRecording(_Streamed):
    """A live archive in progress: the node's windows read as the recording they already hold.

    The archive's directory is written last, so the file is not an archive yet while its member is
    on disk. The reader walks the member's local header, and what leaves here is the ACMI text —
    never the unfinished zip.
    """

    __slots__ = ("_holder", "_path", "_loop")

    failure_note = "a live recording"

    def __init__(self, holder: Any, path: str):
        super().__init__()
        self._holder = holder
        self._path = path
        self._loop = asyncio.get_running_loop()

    def produce(self) -> None:
        for chunk in open_acmi_stream(_NodeChunks(self._holder, self._path, self._loop)):
            piece = chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
            if piece and not self.offer(piece):
                return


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
                               model=record_view(answer, resolved))

    router.add_api_route(path, site_replays_record, methods=["GET"], response_class=HTMLResponse,
                         name=f"site-replays-record-{site.key}")
    return path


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
    the flag the whole file is handed over exactly as before.

    A clip whose trim produces nothing — an aircraft row whose window starts past the file's last
    frame, i.e. an index row a replaced file has outlived — answers that same not-found document.
    The trim's first piece is awaited before the response is built, so the refusal is a status line
    rather than a 200 whose body never carries a byte.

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
        flight = str(request.query_params.get(FLIGHT_PARAM) or "").strip()
        if flight:
            track = await site_reads.replay_aircraft(resolved, db, recording_id, flight)
            if not track:
                log.info("Replays: recording %s carries no flight %s for this site.",
                         recording_id, flight)
                return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                        resolved=resolved, model=record_view(None, resolved),
                                        status_code=404)
            start = max(float(track.get("created_offset") or 0.0) - FLIGHT_MARGIN, 0.0)
            end = float(track.get("deleted_offset") or 0.0) + FLIGHT_MARGIN
            name = flight_name(full, track.get("pilot"))
            clip = _Clip(holder, full, start, end)
            try:
                await clip.open()
            except FlightUnavailable as exc:
                log.warning("Replays: recording %s flight %s holds no clip (%s).",
                            recording_id, flight, exc)
                return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                        resolved=resolved, model=record_view(None, resolved),
                                        status_code=404)
            return StreamingResponse(clip.pieces(), media_type=DOWNLOAD_MEDIA_TYPE,
                                     headers={"Content-Disposition":
                                              f'attachment; filename="{name}"'})
        # The first window is this route's own proof that the file is still there. A row can outlive
        # its file — the exporter rotates the directory or somebody deletes the recording after the
        # index wrote the row — and the node's read raises for it (FileNotFoundError,
        # PermissionError, or a TimeoutError while the node is unreachable). Any of those is a report
        # about the file, not a failure of this page, so the route answers the not-found document
        # naming that reason instead of letting it reach the ASGI handler as a 500.
        try:
            head, total, _identity = await holder.read_file_window(full, length=len(ZIP_MAGIC),
                                                                  offset=0)
        except OSError as exc:
            log.warning("Replays: recording %s names a file the node cannot hand over (%s).",
                        recording_id, exc)
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved,
                                    model={**record_view(None, resolved), "sentence": GONE},
                                    status_code=404)
        head = bytes(head or b"")
        opened = False
        try:
            eocd, entry = await _archive_slices(holder, full, head, total)
            opened = is_open_archive(head, eocd, entry, total)
        except Exception as exc:      # a probe that cannot complete hands the file over as stored
            log.warning("Replays: recording %s could not be probed as an archive (%s); handed "
                        "over as stored.", recording_id, exc)
        if opened:
            live = await _LiveRecording(holder, full).start()
            return StreamingResponse(live.pieces(), media_type=LIVE_MEDIA_TYPE,
                                     headers={"Content-Disposition":
                                              f'attachment; filename="{live_name(full)}"'})
        name = os.path.basename(full) or "recording.acmi"
        return StreamingResponse(_windows(holder, full), media_type=DOWNLOAD_MEDIA_TYPE,
                                 headers={"Content-Disposition":
                                          f'attachment; filename="{name}"'})

    router.add_api_route(path, site_replays_download, methods=["GET"], response_class=Response,
                         name=f"site-replays-download-{site.key}")
    return path
