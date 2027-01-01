"""The ticket desk's console pages: the staff inbox and one ticket.

Two pages and two writes, every read and write reached through ``core.actions`` by QUALNAME — this
module imports no action body and holds no SQL statement of its own, so an installation where the
plugin's action modules are not importable answers a typed refusal instead of an ImportError. The
ONE file route (:func:`_attachment`) reads the ticket's file rows through the plugin's own reader
(``reads``, the same reads the actions use) and resolves them with ``files``; the path it serves is
always the row's stored name, never a string a client sent.

* ``/tickets`` — the inbox. The rows are ``list_tickets``' own, read ONCE for every status beside a
  COUNT of the desk (the chips' figures come from that count, so a page bounded at ``MAX_PAGE`` rows
  still states how many tickets exist); the opening view is the QUEUE (``open`` and ``accepted``
  together, newest activity first), and the
  status/type/site chips are GET LINKS that narrow the rows that read returned, so a filter works
  with JavaScript off and can be bookmarked. ONE search box above the rows asks ``list_tickets`` with
  ``query=`` over every status the viewer may see, so a name, a Discord id and a ucid all find a
  ticket; while it is active the status filter is not applied and the page says so in one line. The
  SITE chip is drawn only where the rows carry two or more distinct site labels (a filter with one
  option is noise), and a row's site is a label printed from the row when it has one.
* ``/tickets/<id>`` — one ticket: the thread, the composer with its staff-note switch, the forward
  control, the close form, and — once closed — the frozen transcript, whose composer is REPLACED
  rather than greyed.
* ``/tickets/<id>/attachments/<message_id>/<ordinal>`` — ONE stored file of a thread. The address
  names a ROW (the message and the file's place in that message's list), never a path and never the
  client's own name; the row is read through the plugin's own reader and its ``stored_name`` is what
  :func:`plugins.tickets.files.absolute` resolves.
* ``/api/tickets/rows`` and ``/api/tickets/stream`` — the inbox's rows, re-rendered on the console's
  own live idiom (the dashboard's Server-Sent Events, ``services.webservice.pages.live``), so a
  ticket that gains an answer shows its unread mark without a reload. The page loads
  ``/static/shell.js`` for them, which already carries the polling fallback.
* ``/api/tickets/<id>/thread`` and ``/api/tickets/<id>/stream`` — ONE ticket's live region, on that
  same transport and through the same partials the page includes. The tick carries the staff view
  (a hidden note is in it) and authorises exactly as the page does: the same capability and the same
  scope check, answering the page's 404 to a caller outside the queue. An OPEN ticket's tick
  re-renders the thread and the state chip ONLY — the composer's slot and the panel column are
  carried by a tick that finds the record SETTLED, which is how a close lands on a page somebody is
  reading. The page's own ``/static/tickets-thread.js`` drives it (``shell.js`` cannot stop), and it
  stops on the ``data-settled`` marker a settled frame carries: a closed record makes no further
  request.

The staff-note switch is a BUTTON, not a link (``/static/tickets-note.js``): pressing it enables the
form's hidden ``hidden`` field and rewrites the mode sentence and the button word in place, so the
draft already typed in the composer survives. A browser without scripting keeps the ``?note=1`` link
the page rendered in a ``<noscript>`` — that path still reloads, which is what it did before.

The unread mark is not colour: a filled square against a hollow one, the subject in bold, and a
"New" column head. An id outside the caller's scope answers the console's 404 with the SAME body a
missing id gets, so a manager cannot enumerate another queue by probing ids.

Nothing here writes outside a POST, and both POSTs declare the session's CSRF dependency and return
to the ticket they came from with a one-shot notice. Every browser-facing URL is built through
``mount.url(..., app=request.app)``: a public site at ``/`` moves the console to ``/console``, and a
bare path would ask the site.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, RedirectResponse,
                               StreamingResponse)
from psycopg.rows import dict_row
from starlette.datastructures import UploadFile

from core.actions import ActionContext, action_available, call_action, read_action
from services.webservice import i18n, mount, permissions, readmodels, session
from services.webservice.notices import build_notice, store_notice
from services.webservice.pages import actions as actions_page
from services.webservice.pages import dashboard as dashboard_page
from services.webservice.pages import live as live_page
from services.webservice.registry import NavItem

from . import files, reads
from . import types as tickets_types
from .const import MAX_PAGE, STAFF_ROLES

__all__ = [
    "OWNER", "INBOX_PATH", "TICKET_PATH", "REPLY_PATH", "CLOSE_PATH", "FORWARD_PATH", "ATTACH_PATH",
    "ROWS_PATH", "STREAM_PATH", "THREAD_PATH", "THREAD_STREAM_PATH",
    "TEMPLATE_DIR", "INBOX_TEMPLATE", "TICKET_TEMPLATE", "ROWS_TEMPLATE",
    "THREAD_TEMPLATE", "CHIP_TEMPLATE", "COMPOSE_TEMPLATE", "TOOLS_TEMPLATE",
    "THREAD_TARGET", "CHIP_TARGET", "COMPOSE_TARGET", "TOOLS_TARGET", "STATE_KEY",
    "CAPABILITY_VIEW", "CAPABILITY_CLOSE", "NAV_GROUP", "NAV_GLYPH",
    "STATUS_PARAM", "TYPE_PARAM", "SITE_PARAM", "NOTE_PARAM", "QUERY_PARAM",
    "BODY_FIELD", "HIDDEN_FIELD", "FILES_FIELD", "RESOLUTION_FIELD", "RESOLUTION_HIDDEN_FIELD",
    "STAFF_FIELD", "STATUSES", "QUEUE_STATUS", "ALL_STATUS", "PLAYER_PATH",
    "ROWS_TARGET", "LIST_ACTION", "GET_ACTION", "TRANSCRIPT_ACTION", "UNREAD_ACTION",
    "TYPES_ACTION", "STAFF_ACTION", "REPLY_ACTION", "CLOSE_ACTION", "FORWARD_ACTION",
    "ticket_rows", "inbox_context", "ticket_context", "thread_fragments", "declare",
    "capabilities", "nav_items", "add_routes", "register_pages",
]

log = logging.getLogger(__name__)

#: the registrar owner of these paths
OWNER = "tickets"
#: the plugin's own template namespace (registered under OWNER)
TEMPLATE_DIR = Path(__file__).parent / "templates"

INBOX_PATH = "/tickets"
TICKET_PATH = "/tickets/{ticket_id}"
REPLY_PATH = "/tickets/{ticket_id}/reply"
CLOSE_PATH = "/tickets/{ticket_id}/close"
#: hand the ticket to another staff member: the responsible member's stamp moves, nothing else
FORWARD_PATH = "/tickets/{ticket_id}/forward"
#: ONE stored file of a thread: the message it rides on and its place in that message's list. The
#: address names a ROW, so a client can never ask for a path — the path comes from the stored name.
ATTACH_PATH = "/tickets/{ticket_id}/attachments/{message_id}/{ordinal}"
#: the inbox's live rows, on the console's own transport (see ``services.webservice.pages.live``):
#: the fragment the polling fallback reads, and the stream an EventSource opens
ROWS_PATH = "/api/tickets/rows"
STREAM_PATH = "/api/tickets/stream"
#: ONE ticket's live region, on that same transport: the fragment (a target map plus the record's
#: own state word) and the stream an EventSource opens. Both answer the STAFF view and both
#: authorise exactly as the page does — the same capability and the same scope check.
THREAD_PATH = "/api/tickets/{ticket_id}/thread"
THREAD_STREAM_PATH = "/api/tickets/{ticket_id}/stream"
#: The DOM ids the ticket page's script swaps. An OPEN record's tick carries the thread and the
#: state chip ONLY: the composer's slot and the panel column sit outside the region, so a refresh
#: can never eat a draft or reset the switch. A tick that finds the record SETTLED carries those two
#: as well — that is what draws the closure band and takes the composer and the close panel away.
THREAD_TARGET = "ticket-thread"
CHIP_TARGET = "ticket-state"
COMPOSE_TARGET = "ticket-compose"
TOOLS_TARGET = "ticket-tools"
#: the attribute a settled composer-slot fragment carries: the script stops when it arrives
SETTLED_MARK = "data-settled"
#: the polling answer's key for the record's state (an SSE frame carries targets alone)
STATE_KEY = "state"
#: the DOM id ``/static/shell.js`` swaps: it carries the fragment and the target name in one word
ROWS_TARGET = "ticket-rows"
#: the reporter's console page — linked from the ucid the desk RESOLVES for the ticket (the row's own
#: snapshot when it carries one, the roster's link when it does not)
PLAYER_PATH = "/players/{ucid}"

INBOX_TEMPLATE = "tickets/inbox.html"
TICKET_TEMPLATE = "tickets/ticket.html"
ROWS_TEMPLATE = "tickets/_rows.html"
#: the ticket page's live region: the thread, the state chip, the composer's slot and the panels.
#: Each is ONE file the page includes and the tick renders, so the two cannot drift.
THREAD_TEMPLATE = "tickets/_thread.html"
CHIP_TEMPLATE = "tickets/_state_chip.html"
COMPOSE_TEMPLATE = "tickets/_compose.html"
TOOLS_TEMPLATE = "tickets/_tools.html"

#: The two capabilities, both scope-granted: a `managed_by` holder reaches the desk for their own
#: queue, and the read itself already filters the rows they may see.
CAPABILITY_VIEW = "tickets.view"
CAPABILITY_CLOSE = "tickets.close"
#: the sidebar heading and the sprite drawing
NAV_GROUP = "Control"
NAV_GLYPH = "note"

#: the page's own GET state — the filters and the staff-note switch, all server-rendered so they
#: work with JavaScript off
STATUS_PARAM = "status"
TYPE_PARAM = "type"
SITE_PARAM = "site"
NOTE_PARAM = "note"
#: the search box's own GET parameter, the same `q` the console's other list pages carry
QUERY_PARAM = "q"
STATUSES: tuple[str, ...] = ("open", "accepted", "closed")
#: THE DEFAULT VIEW — ``open`` and ``accepted`` together (the two WORKING states), so a ticket that
#: has been answered stays in front of the staffer who answered it. A value of its own, because an
#: ABSENT parameter is the opening view and could not name it
QUEUE_STATUS = "queue"
#: the chip that lifts the status filter — a value of its own, because an ABSENT parameter is the
#: opening view (``QUEUE_STATUS``) and could not express it
ALL_STATUS = "all"

#: the form field names this module posts and reads
BODY_FIELD = "body"
HIDDEN_FIELD = "hidden"
FILES_FIELD = "files"
RESOLUTION_FIELD = "resolution"
#: the close form's "keep the closing words from the reporter" tick, and the forward control's
#: chosen member (the identity ``ticket_staff`` listed it under)
RESOLUTION_HIDDEN_FIELD = "resolution_hidden"
STAFF_FIELD = "to_key"

#: the page's action names, by qualname
LIST_ACTION = "list_tickets"
GET_ACTION = "get_ticket"
TRANSCRIPT_ACTION = "ticket_transcript"
UNREAD_ACTION = "ticket_unread"
TYPES_ACTION = "ticket_types"
STAFF_ACTION = "ticket_staff"
REPLY_ACTION = "post_ticket_reply"
CLOSE_ACTION = "close_ticket"
FORWARD_ACTION = "forward_ticket"

# ── the copy ──────────────────────────────────────────────────────────────
NAV_LABEL = i18n._("Tickets")
TITLE = i18n._("Tickets")
LEAD = i18n._("Every ticket filed on this installation, whichever door it came through.")

HEADING = i18n._("Tickets")
STATUS_GROUP = i18n._("Status")
TYPE_GROUP = i18n._("Type")
SITE_GROUP = i18n._("Site")
ALL_LABEL = i18n._("All")
OPEN_WORD = i18n._("Open")
ACCEPTED_WORD = i18n._("Accepted")
CLOSED_WORD = i18n._("Closed")
NEW_HEAD = i18n._("New")
UNREAD_MARK = i18n._("Unread")
READ_MARK = i18n._("Read")
TICKET_HEAD = i18n._("Ticket")
SITE_HEAD = i18n._("Site")
REPORTER_HEAD = i18n._("Reporter")
STATE_HEAD = i18n._("State")
LAST_HEAD = i18n._("Last")
EMPTY_VIEW = i18n._("No ticket matches this view.")
EMPTY_DESK = i18n._("Nothing has been filed on this installation yet.")
#: what the page says when a read FAILED and reported no message of its own: it rides the notice band,
#: and the rows area repeats it instead of the empty-desk word, so a broken read never reads as empty
READ_FAILED = i18n._("The ticket desk could not be read.")
NEW_COUNT = i18n._("{count} new")
SHOWN_COUNT = i18n._("{shown} of {total} ticket(s) shown")
#: the search box above the rows: its label is the field's own, its button the submit
SEARCH_LABEL = i18n._("Search a name, a Discord id or a ucid")
SEARCH_GO = i18n._("Search tickets")
#: the line a search grounds the status chips with — the filter is NOT applied while one is active
QUERY_LINE = i18n._("Every status is shown while a search is active.")
CLEAR_SEARCH = i18n._("Back to the queue")

CONVERSATION = i18n._("Conversation")
FACTS = i18n._("This ticket")
ARCHIVE = i18n._("Transcript")
ARCHIVE_NOTE = i18n._("This is the frozen record, kept when the ticket was closed.")
MESSAGE_COUNT = i18n._("{count} message(s)")
CLOSED_BAND = i18n._("Closed by {who} on {when}")
RESOLUTION_LINE = i18n._("Resolution: {resolution}")
CLOSED_NOTE = i18n._("A closed ticket takes no new replies. Its record stays here.")
REPLY_LABEL = i18n._("Reply to the reporter")
NOTE_LABEL = i18n._("A note for the staff of this queue")
REPLY_SEND = i18n._("Send reply")
NOTE_SEND = i18n._("Add the note")
NOTE_SWITCH = i18n._("Staff note")
NOTE_ON = i18n._("On — the reporter never sees this. It stays with the ticket.")
NOTE_OFF = i18n._("Off — this reply is visible to the reporter.")
NOTE_TAG = i18n._("Staff note — the reporter never sees this")
KIND_STAFF = i18n._("staff")
KIND_REPORTER = i18n._("reporter")
KIND_SYSTEM = i18n._("system")
DOOR_WEB = i18n._("by the website")
DOOR_CONSOLE = i18n._("by the console")
DOOR_DISCORD = i18n._("by Discord")
TYPE_FACT = i18n._("Type")
SITE_FACT = i18n._("Site")
SERVER_FACT = i18n._("Server")
REPORTER_FACT = i18n._("Reporter")
FILED_FACT = i18n._("Filed")
MESSAGES_FACT = i18n._("Messages")
QUEUE_FACT = i18n._("Queue")
CLOSE_HEADING = i18n._("Close this ticket")
REASON_LABEL = i18n._("Reason (optional)")
REASON_HINT = i18n._("The reporter reads it with the closure. The transcript is kept either way.")
CLOSE_GO = i18n._("Close the ticket")
CLOSE_WARNING = i18n._("Closing deletes this ticket's attachments. The thread keeps their names, so "
                       "the record still says what arrived.")
#: the close form's ONE extra tick: the closing words stay with the staff
HIDE_RESOLUTION = i18n._("Hide this message from the reporter")
#: the forward control: its card, its select and its submit, plus what an empty roster draws instead
FORWARD_HEADING = i18n._("Forward this ticket")
FORWARD_LABEL = i18n._("Hand this ticket to")
FORWARD_GO = i18n._("Forward it")
NO_STAFF = i18n._("No other staff member is available to take this ticket.")
BACK_LABEL = i18n._("Back to the inbox")
ACCEPTED_FACT = i18n._("Accepted by")
FILES_LABEL = i18n._("Attach files")
CHOOSE_FILES = i18n._("Choose files…")
DOWNLOAD = i18n._("Download")
WIPED_NOTE = i18n._("removed when the ticket was closed")
UNKNOWN_TICKET = i18n._("Ticket not found.")
#: the refusal of a body that declares more than these two submits read — the same sentence the site's
#: form carries, so a caller reads one line whichever surface refused the upload.
TOO_LARGE = i18n._("The upload is larger than this page accepts.")

#: the word each ``author_kind`` of a message row renders as
KIND_WORDS: dict[str, str] = {
    "staff": KIND_STAFF,
    "reporter": KIND_REPORTER,
    "system": KIND_SYSTEM,
}

#: the word each stored ``source`` of a message row renders as; an unknown/absent value is the website
DOOR_WORDS: dict[str, str] = {
    "discord": DOOR_DISCORD,
    "console": DOOR_CONSOLE,
}


def _text(value: Any) -> str:
    """A form/row value as text (``None`` -> ``""``)."""
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _int(value: Any) -> int | None:
    """An integer identity, or ``None`` — a value that is not one is no value at all."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def body_cap() -> int:
    """The largest multipart body these two submits read, in bytes, by its DECLARED length."""
    return files.body_cap(files.settings(tickets_types.plugin_config()))


def _declares_too_much(request: Request) -> bool:
    """Whether the body DECLARES more than :func:`body_cap` — asked before the form is parsed.

    A multipart part is spooled to disk as it is read, so the declared length is the only bound
    available before any of the body is parsed. A request that declares nothing (chunked) is not
    refused here — the store's per-file caps bound what it reads.
    """
    declared = request.headers.get("content-length")
    if declared is None:
        return False
    try:
        return int(declared) > body_cap()
    except ValueError:
        return True


def _stamp(value: Any) -> str:
    """One timestamp as ``YYYY-MM-DD HH:MM`` — a live row's datetime or a frozen ISO string."""
    if value is None:
        return ""
    text = value.strftime("%Y-%m-%d %H:%M") if hasattr(value, "strftime") else str(value)
    return text.replace("T", " ")[:16]


def _sentence(msgid: str, **params: Any) -> dict:
    """A per-request sentence record the templates render through ``say``."""
    return {"msgid": msgid, "params": params}


def _size(value: Any) -> str:
    """One byte count as a human size: ``0 B``, ``812 KB``, ``3.4 MB``."""
    try:
        size = max(0, int(value))
    except (TypeError, ValueError):
        size = 0
    if size < 1024:
        return f"{size} B"
    units = ("KB", "MB", "GB", "TB")
    step = float(size)
    for unit in units:
        step /= 1024.0
        if step < 1024.0 or unit == units[-1]:
            return f"{step:.1f} {unit}"
    return f"{size} B"                                    # pragma: no cover - the loop answers


def _state_word(status: str) -> str:
    """The word a stored status renders as on the inbox, the head chip and the page's own state."""
    return {"accepted": ACCEPTED_WORD, "closed": CLOSED_WORD}.get(status, OPEN_WORD)


def _state_tag(status: str) -> str:
    """The chip's class for one status: amber while open, ok while accepted, neutral once closed."""
    return {"accepted": "tag ok", "closed": "tag"}.get(status, "tag a")


def _plugin_config() -> dict:
    """The plugin's resolved configuration — the attachment store's directory and caps live in it."""
    return dict(tickets_types.plugin_config() or {})


def _allowed(request: Request, capability: str) -> bool:
    """Whether this request holds *capability* — the same predicate the gate reads."""
    return permissions.allows(capability, permissions.role_names_for(request),
                              manager=permissions.manages_console(request))


def _ready(qualname: str) -> bool:
    """Whether *qualname* is registered in this process."""
    return action_available(qualname)


def _identity(request: Request):
    """The signed-in identity of this request, or ``None``."""
    manager = getattr(request.app.state, "webui_auth", None)
    return manager.authenticate(request) if manager is not None else None


def _write_context(request: Request) -> ActionContext:
    """The seam's context for a WRITE: the request's identity and its resolved scope."""
    identity = _identity(request)
    if identity is None:
        raise HTTPException(status_code=403, detail=actions_page.REFUSAL_NO_IDENTITY)
    base = actions_page.context_for(request)
    ctx = ActionContext.from_web(identity, base.node, base.bus)
    return replace(ctx, _scope=base._scope, _roles=base._roles, _db_pool=base._db_pool)


def _store(request: Request, message: str, *, ok: bool, refusal: bool = False,
           audit: str = "") -> None:
    """Store the one-shot notice a write leaves for the page it returns to."""
    store_notice(request, message, ok=ok, refusal=refusal, audit=audit)


def _audit(result: Any) -> str:
    """The audit sentence an action reported, or empty when it reported none."""
    data = getattr(result, "data", None) or {}
    return readmodels.text(data.get("audit")) if isinstance(data, dict) else ""


def _http_404(request: Request) -> HTTPException:
    """The console's 404 for a ticket this caller may not read — the same answer a bad id gets."""
    return HTTPException(status_code=404, detail=i18n.translate(request, UNKNOWN_TICKET))


async def _csrf_guard(request: Request) -> None:
    """The reply's CSRF dependency with the body cap IN FRONT of it.

    Reading the token parses the multipart form, and a part is spooled to disk as it is read — so a
    body that declares more than :func:`body_cap` is left unparsed here and the route answers its own
    notice instead. Every body the page accepts runs the SAME check (``session.csrf_protect``),
    because the token is only skipped for a request that is refused anyway.
    """
    if _declares_too_much(request):
        return
    await session.csrf_protect(request)


# ── the inbox ─────────────────────────────────────────────────────────────

def _status_of(row: Any) -> str:
    """A ticket row's status word, read from ``closed_at`` when the column is absent."""
    status = _text((row or {}).get("status")) if isinstance(row, dict) else ""
    if status:
        return status
    return "closed" if isinstance(row, dict) and row.get("closed_at") else "open"


async def _configured_types(request: Request) -> dict[str, str]:
    """The configured type list as ``{id: label}``, read through the ``ticket_types`` action."""
    if not _ready(TYPES_ACTION):
        return {}
    result = await read_action(TYPES_ACTION, actions_page.context_for(request))
    data = getattr(result, "data", None) or {}
    labels: dict[str, str] = {}
    for entry in data.get("types") or ():
        if isinstance(entry, dict):
            identifier = _text(entry.get("id"))
            if identifier:
                labels[identifier] = _text(entry.get("label")) or identifier
    return labels


def _zero_counts() -> dict[str, int]:
    """The four chip figures of an empty desk — every key present, every figure 0."""
    return {**{name: 0 for name in STATUSES}, "all": 0}


def _read_failure(request: Request, result: Any) -> str:
    """The sentence a FAILED read leaves on the page: the action's own message, or the console's.

    A typed read that answers ``success=False`` carries the reason it failed, and that reason is the
    only thing that says why the desk in front of the reader is not the desk. An action that reported
    nothing is answered with :data:`READ_FAILED`, so the band is never blank — and empty is NOT
    returned, because an empty string is what "the read answered" means to every caller here.
    """
    message = readmodels.text(getattr(result, "message", ""))
    return message or i18n.translate(request, READ_FAILED)


async def _inbox_page(request: Request) -> tuple[list[dict], dict[str, int], str]:
    """Every row the viewer may see, the desk's own per-status totals, and a read's failure.

    The chips state how many tickets EXIST, and the rows are one page of at most ``MAX_PAGE``, so
    the figures are asked for beside the rows (``counts=True``): one action call answering two
    statements, a page of rows and a ``GROUP BY status`` under the same scope.

    The third answer is the failure a read leaves behind — the action's own message, or the
    console's sentence when the action gave none — and EMPTY on a read that answered. A read that
    failed is never reported as an empty desk: the caller renders the failure instead.
    """
    if not _ready(LIST_ACTION):
        return [], _zero_counts(), ""
    result = await read_action(LIST_ACTION, actions_page.context_for(request),
                               statuses=list(STATUSES), limit=MAX_PAGE, counts=True)
    if not getattr(result, "success", False):
        return [], _zero_counts(), _read_failure(request, result)
    data = getattr(result, "data", None) or {}
    rows = [dict(row) for row in data.get("tickets") or () if isinstance(row, dict)]
    raw = data.get("counts") or {}
    totals = {name: max(0, _int(raw.get(name)) or 0) for name in STATUSES}
    totals["all"] = max(0, _int(raw.get("all")) or 0)
    return rows, totals, ""


async def _query_rows(request: Request, query: str) -> tuple[list[dict], str]:
    """The rows ONE search term finds over EVERY status the viewer may see, and a failure.

    The status filter is deliberately not passed: a search that was narrowed to the working states
    would hide a closed ticket the reader is looking for by name, and the page states in one line that
    every status is shown while a query is active. The term is bound by the action, never escaped here.

    A search that failed answers no rows AND its own message: the page renders that message rather
    than the empty-desk sentence, so a refused statement cannot read as "no such ticket".
    """
    if not _ready(LIST_ACTION):
        return [], ""
    result = await read_action(LIST_ACTION, actions_page.context_for(request),
                               statuses=list(STATUSES), query=query, limit=MAX_PAGE)
    if not getattr(result, "success", False):
        return [], _read_failure(request, result)
    data = getattr(result, "data", None) or {}
    return [dict(row) for row in data.get("tickets") or () if isinstance(row, dict)], ""


def _newest_first(rows: list[dict]) -> list[dict]:
    """The rows sorted by newest activity first — what one page of two states must be merged into.

    Each read is already ordered newest first on its own; MERGING two of them is what needs the sort
    again, so the queue is not "every open ticket, then every accepted one".
    """
    def key(row: dict) -> tuple[str, int]:
        return (_stamp(row.get("updated_at") or row.get("opened_at")), _int(row.get("id")) or 0)

    return sorted(rows, key=key, reverse=True)


async def _unread_ids(request: Request) -> set[int]:
    """The ids of the tickets holding a message newer than this viewer's last look."""
    if not _ready(UNREAD_ACTION):
        return set()
    result = await read_action(UNREAD_ACTION, actions_page.context_for(request))
    if not getattr(result, "success", False):
        return set()
    data = getattr(result, "data", None) or {}
    return {key for key in (_int(row.get("id")) for row in data.get("tickets") or ()
                            if isinstance(row, dict)) if key is not None}


async def _staff(request: Request, ticket_id: int) -> list[dict] | None:
    """The members the forward picker offers, or ``None`` when the read could not be taken.

    The roster is ``ticket_staff``'s own answer — ``{"key", "name"}`` per member, read off the bot's
    object model — never a second lookup and never the page's own guess. An EMPTY list is a real
    answer (no bot, no role, nobody holding it): the page renders a sentence for it. ``None`` is no
    answer at all (the read is not registered, or it failed), and then the control is not drawn at
    all — a picker built from nothing would offer a member the write could not name.
    """
    if not _ready(STAFF_ACTION):
        return None
    result = await read_action(STAFF_ACTION, actions_page.context_for(request), ticket_id=ticket_id)
    if not getattr(result, "success", False):
        log.warning("tickets: the staff roster of ticket %s could not be read: %s", ticket_id,
                    _text(getattr(result, "message", "")))
        return None
    data = getattr(result, "data", None) or {}
    listed: list[dict] = []
    for entry in data.get("staff") or ():
        if not isinstance(entry, dict):
            continue
        key = _text(entry.get("key"))
        name = _text(entry.get("name"))
        if key and name:
            listed.append({"key": key, "name": name})
    return listed


def _reporter_href(ucid: str, app=None) -> str | None:
    """The reporter's console page for *ucid*, or ``None`` — a link without an identity would ask
    the players page for a row that does not exist."""
    return mount.url(PLAYER_PATH.format(ucid=quote(ucid)), app=app) if ucid else None


async def _roster_ucids(ctx: ActionContext, pending: dict[int, int]) -> dict[int, str]:
    """The roster's answer for a page of Discord ids: ONE connection, best effort, never a refusal.

    Keyed by whatever the caller keyed *pending* by, so a page of tickets costs one connection
    however many reporters it names. A process with no pool and a roster that cannot be read both
    answer nothing: the row keeps the ucid it carries, which is the empty one.
    """
    pool = getattr(ctx, "read_pool", None)
    if not pending or pool is None:
        return {}
    answer: dict[int, str] = {}
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                for key, discord_id in pending.items():
                    ucid = _text(await reads.ucid_for_discord(cur, discord_id))
                    if ucid:
                        answer[key] = ucid
    except Exception:
        log.warning("tickets: the reporters' linked players could not be read", exc_info=True)
        return {}
    return answer


async def _with_reporter_ucids(ctx: ActionContext, rows: list[dict]) -> list[dict]:
    """The rows with their reporter's ucid RESOLVED AT READ TIME — the ONE link decision.

    A reporter who filed BEFORE linking their account carries no ``reporter_ucid`` on the row: that
    snapshot is history and is never rewritten, so an empty one is asked of the roster by the row's
    ``reporter_discord_id``. The inbox row and the ticket page's facts both read THIS, so the two
    cannot answer different hrefs for the same ticket. The rows are copies: what the action answered
    stays as it was read.
    """
    shaped = [dict(row) for row in rows or () if isinstance(row, dict)]
    pending: dict[int, int] = {}
    for index, row in enumerate(shaped):
        if _text(row.get("reporter_ucid")):
            continue
        discord_id = _int(row.get("reporter_discord_id"))
        if discord_id is not None:
            pending[index] = discord_id
    for index, ucid in (await _roster_ucids(ctx, pending)).items():
        shaped[index]["reporter_ucid"] = ucid
    return shaped


def ticket_rows(rows: Any, *, types: dict[str, str], unread: set[int], app=None) -> list[dict]:
    """The action's ticket rows as the inbox renders them, in the action's own order.

    ``reporter_href`` is the console's own players page, built through ``mount.url`` from the ucid
    :func:`_with_reporter_ucids` resolved — and ``None`` while none is resolvable, because a link
    without an identity would ask the players page for a row that does not exist. ``responsible`` is
    the accepted stamp (empty while the ticket is open), drawn in the row's meta line beside the type.
    """
    shaped: list[dict] = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        key = _int(row.get("id"))
        if key is None:
            continue
        identifier = _text(row.get("ticket_type"))
        ucid = _text(row.get("reporter_ucid"))
        shaped.append({
            "id": key,
            "subject": _text(row.get("subject")),
            "type_id": identifier,
            "type_label": types.get(identifier, identifier),
            "site": _text(row.get("site_key")),
            "reporter": _text(row.get("reporter_name")) or _text(row.get("reporter_key")),
            "reporter_href": _reporter_href(ucid, app=app),
            "responsible": _text(row.get("accepted_by")),
            "state_word": _state_word(_status_of(row)),
            "status": _status_of(row),
            "unread": key in unread,
            "when": _stamp(row.get("updated_at") or row.get("opened_at")),
            "href": mount.url(TICKET_PATH.format(ticket_id=key), app=app),
        })
    return shaped


def _chip(label: str, *, href: str, active: bool, count: int | None = None,
          translate: bool = True) -> dict:
    """One filter chip: a GET link, its word and — where a figure is known — its count.

    ``translate`` is False for a label the operator wrote (a configured type, a site), which is
    printed verbatim: operator data is never looked up in a catalog.
    """
    return {"label": label, "href": href, "active": active, "count": count,
            "translate": translate}


def _inbox_href(*, status: str | None, ticket_type: str, site: str, query: str = "",
                app=None) -> str:
    """The inbox address for one filter combination; empty values are left out."""
    params: dict[str, str] = {}
    if status:
        params[STATUS_PARAM] = status
    if ticket_type:
        params[TYPE_PARAM] = ticket_type
    if site:
        params[SITE_PARAM] = site
    if query:
        params[QUERY_PARAM] = query
    base = mount.url(INBOX_PATH, app=app)
    return f"{base}?{urlencode(params)}" if params else base


def _filters(*, status: str, ticket_type: str, site: str, counts: dict[str, int],
             types: dict[str, str], type_counts: dict[str, int], sites: list[str],
             site_counts: dict[str, int], query: str = "", app=None) -> dict:
    """The three chip rows as data: every combination is a link, so switching one keeps the rest.

    The OPENING view's own value is left out of the address: an absent ``status`` IS the queue, so a
    chip that keeps it would write ``status=queue`` into a link it does not have to.
    """
    kept = None if status == QUEUE_STATUS else (status or None)
    status_chips = [
        _chip(OPEN_WORD, href=_inbox_href(status="open", ticket_type=ticket_type, site=site,
                                          query=query, app=app),
              active=status == "open", count=counts.get("open", 0)),
        _chip(ACCEPTED_WORD,
              href=_inbox_href(status="accepted", ticket_type=ticket_type, site=site, query=query,
                               app=app),
              active=status == "accepted", count=counts.get("accepted", 0)),
        _chip(CLOSED_WORD,
              href=_inbox_href(status="closed", ticket_type=ticket_type, site=site, query=query,
                               app=app),
              active=status == "closed", count=counts.get("closed", 0)),
        _chip(ALL_LABEL, href=_inbox_href(status=ALL_STATUS, ticket_type=ticket_type, site=site,
                                          query=query, app=app),
              active=status == ALL_STATUS, count=counts.get("all", 0)),
    ]
    type_chips = [
        _chip(ALL_LABEL, href=_inbox_href(status=kept, ticket_type="", site=site,
                                          query=query, app=app),
              active=not ticket_type, count=counts.get("all", 0)),
    ]
    for identifier, label in types.items():
        type_chips.append(_chip(
            label or identifier,
            href=_inbox_href(status=kept, ticket_type=identifier, site=site,
                             query=query, app=app),
            active=ticket_type == identifier, count=type_counts.get(identifier, 0),
            translate=not label))
    site_chips = [
        _chip(ALL_LABEL, href=_inbox_href(status=kept, ticket_type=ticket_type, site="",
                                          query=query, app=app),
              active=not site, count=counts.get("all", 0)),
    ]
    for label in sites:
        site_chips.append(_chip(
            label,
            href=_inbox_href(status=kept, ticket_type=ticket_type, site=label,
                             query=query, app=app),
            active=site == label, count=site_counts.get(label, 0), translate=False))
    return {"status": status_chips, "type": type_chips, "site": site_chips}


def _inbox_live(request: Request, *, status: str, ticket_type: str, site: str,
                query: str = "") -> dict | None:
    """The inbox's live transport — the console's own stream and fragment addresses, or ``None``.

    The filters ride on BOTH addresses (they are what the rows are shaped by), so a tick re-renders
    the view the reader chose instead of the default one, exactly as the dashboard's page hands its
    own view to the stream. ``None`` while live updates are switched off: the page then draws no
    script and stays a static render, which is the same fallback every console page takes.
    """
    if not live_page.dashboard_config(request.app).enabled:
        return None
    params = {STATUS_PARAM: status}
    if ticket_type:
        params[TYPE_PARAM] = ticket_type
    if site:
        params[SITE_PARAM] = site
    if query:
        params[QUERY_PARAM] = query
    query_string = urlencode(params)
    return {"stream": mount.url(f"{STREAM_PATH}?{query_string}", app=request.app),
            "fragments": mount.url(f"{ROWS_PATH}?{query_string}", app=request.app),
            "target": ROWS_TARGET}


def rows_render(request: Request):
    """One connection's rows fragment, read on the console's own tick.

    Every read is repeated per tick: the rows, the counts, the unread marks and the configured type
    labels are what a tick renders, and a shared pass is not taken — the inbox's rows carry the
    viewer's scope, so two connections must not share one render.
    """
    async def render() -> dict[str, str]:
        return {ROWS_TARGET: i18n.render_fragment(request, ROWS_TEMPLATE,
                                                  **await inbox_context(request))}
    return render


async def inbox_context(request: Request) -> dict[str, Any]:
    """Everything the inbox renders: the rows, the search, the chips and the counts.

    The opening view is the QUEUE — ``open`` and ``accepted`` together, newest activity first — because
    a ticket that has been answered is still work. ONE read answers the page of rows beside the desk's
    own per-status figures (``counts``), so the chips state how many tickets exist and the rows stay a
    page: a desk past ``MAX_PAGE`` tickets does not report its window as its size. The queue total is
    open+accepted. A search is the one case where the status filter is not applied, and the page then
    draws the search's own line instead of the status chips.
    """
    params = request.query_params
    status = _text(params.get(STATUS_PARAM)).strip().lower()
    if status not in STATUSES and status not in (ALL_STATUS, QUEUE_STATUS):
        status = QUEUE_STATUS
    ticket_type = _text(params.get(TYPE_PARAM)).strip()
    site = _text(params.get(SITE_PARAM)).strip()
    query = _text(params.get(QUERY_PARAM)).strip()

    visible, counts, failure = await _inbox_page(request)
    open_rows = [row for row in visible if _status_of(row) == "open"]
    accepted_rows = [row for row in visible if _status_of(row) == "accepted"]
    closed_rows = [row for row in visible if _status_of(row) == "closed"]
    everything = open_rows + accepted_rows + closed_rows
    found: list[dict] = []
    if query:
        found, search_failure = await _query_rows(request, query)
        failure = failure or search_failure
    types = await _configured_types(request)
    unread = await _unread_ids(request)

    type_counts: dict[str, int] = {}
    site_counts: dict[str, int] = {}
    for row in everything:
        identifier = _text(row.get("ticket_type"))
        if identifier:
            type_counts[identifier] = type_counts.get(identifier, 0) + 1
        label = _text(row.get("site_key"))
        if label:
            site_counts[label] = site_counts.get(label, 0) + 1
    # THE SITE FILTER only where a filter can narrow something: two distinct, non-empty labels.
    sites = sorted(site_counts) if len(site_counts) > 1 else []

    if query:
        selected = _newest_first(found)
        total = len(selected)
    elif status == QUEUE_STATUS:
        selected = _newest_first(open_rows + accepted_rows)
        total = counts["open"] + counts["accepted"]
    else:
        selected = _newest_first({"open": open_rows, "accepted": accepted_rows,
                                  "closed": closed_rows}.get(status, everything))
        total = counts[status] if status in STATUSES else counts["all"]
    if ticket_type:
        selected = [row for row in selected if _text(row.get("ticket_type")) == ticket_type]
    if site:
        selected = [row for row in selected if _text(row.get("site_key")) == site]
    rows = ticket_rows(await _with_reporter_ucids(actions_page.context_for(request), selected),
                       types=types, unread=unread, app=request.app)

    state = readmodels.overview(dashboard_page.request_source(request),
                                level=dashboard_page.log_level(request))
    registrar = getattr(request.app.state, "webui_registrar", None)
    # THE READ'S FAILURE RIDES THE NOTICE BAND. A failed read answers no rows, and an empty page
    # would say "this desk is empty" — the phantom the operator chased. The band carries the action's
    # own message instead, and it WINS over a write's one-shot notice: the page in front of the
    # reader is not the desk, which is the fact that must not be dropped. The popped notice is
    # consumed either way (a notice left in the session would surface on a later page) and logged,
    # so the write's own message is not lost silently.
    popped = actions_page.pop_notice(request)
    notice = popped
    if failure:
        if popped:
            log.warning("tickets: the write's notice %r is not shown beside the read's failure: %s",
                        popped.get("message"), failure)
        notice = build_notice(failure, ok=False)
    context = {
        "title": TITLE,
        "page_title": TITLE,
        "lead": LEAD,
        "crumb": dashboard_page.crumb(dashboard_page.CRUMB_GROUP, TITLE),
        "nav_groups": dashboard_page.nav_groups(
            registrar, permissions.role_names_for(request), current=INBOX_PATH,
            manager=permissions.manages_console(request)),
        "user": dashboard_page.identity_summary(request),
        "env": dashboard_page.environment_marker(state),
        "pills": dashboard_page.status_pills(state),
        "notice": notice,
        "rows": rows,
        "filters": _filters(status=status, ticket_type=ticket_type, site=site, counts=counts,
                            types=types, type_counts=type_counts, sites=sites,
                            site_counts=site_counts, query=query, app=request.app),
        "has_sites": bool(site_counts),
        "show_site_filter": bool(sites),
        "shown": _sentence(SHOWN_COUNT, shown=len(rows), total=total),
        "new_count": _sentence(NEW_COUNT, count=len(unread)),
        "anything": bool(everything) or bool(query),
        # the rows area states a FAILED read instead of the empty-desk word: the band above carries
        # the action's own message, and this flag keeps the area from claiming the desk is empty
        "read_failed": bool(failure),
        "search": {"action": mount.url(INBOX_PATH, app=request.app), "field": QUERY_PARAM,
                   "query": query, "line": _sentence(QUERY_LINE),
                   "back": mount.url(INBOX_PATH, app=request.app),
                   "keep": {key: value for key, value in ((TYPE_PARAM, ticket_type),
                                                          (SITE_PARAM, site)) if value}},
        "live": _inbox_live(request, status=status, ticket_type=ticket_type, site=site,
                            query=query),
        "rows_target": ROWS_TARGET,
        "text": {"heading": HEADING, "status": STATUS_GROUP, "type": TYPE_GROUP, "site": SITE_GROUP,
                 "new": NEW_HEAD, "unread": UNREAD_MARK, "read": READ_MARK, "ticket": TICKET_HEAD,
                 "site_head": SITE_HEAD, "reporter": REPORTER_HEAD, "state": STATE_HEAD,
                 "last": LAST_HEAD, "empty_view": EMPTY_VIEW, "empty_desk": EMPTY_DESK,
                 "empty_failed": READ_FAILED,
                 "accepted": ACCEPTED_FACT, "search_label": SEARCH_LABEL, "search_go": SEARCH_GO,
                 "clear_search": CLEAR_SEARCH},
    }
    return context


# ── one ticket ────────────────────────────────────────────────────────────

def _is_image(mime: Any) -> bool:
    """Whether a stored mime is a picture — the ``<img>`` decision, taken on the mime ALONE.

    A parameter list is dropped first (``image/png; name=x``), so only the type and subtype decide,
    and a bare ``image`` with no subtype is not a picture: no browser renders it through ``<img>``.
    """
    return str(mime or "").split(";", 1)[0].strip().lower().startswith("image/")


def _attachments(row: Any, *, ticket_id: int, app=None) -> list[dict]:
    """ONE message's files as the thread renders them: the original name, a human size, a download.

    A wiped file keeps its name and its size and has no link — the sentence beside it says why. The
    link names the row (this message, and the file's place in this message's list), never a path.

    ``is_image`` is the only other fact the row carries: the same href, printed as a picture instead
    of a link, when the stored mime is an image.
    """
    listed: list[dict] = []
    message_id = _int((row or {}).get("id")) or 0
    for ordinal, entry in enumerate((row or {}).get("attachments") or ()):
        if not isinstance(entry, dict):
            continue
        wiped = bool(entry.get("wiped"))
        listed.append({
            "filename": _text(entry.get("filename")),
            "size": _size(entry.get("size_bytes")),
            "wiped": wiped,
            "href": None if wiped else mount.url(
                ATTACH_PATH.format(ticket_id=ticket_id, message_id=message_id, ordinal=ordinal),
                app=app),
            "is_image": _is_image(entry.get("mime")),
        })
    return listed


def _messages(rows: Any, *, ticket_id: int = 0, app=None) -> list[dict]:
    """The thread as the page renders it: the author, the door, the time, the body and the note."""
    shaped: list[dict] = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        source = _text(row.get("source"))
        kind = _text(row.get("author_kind"))
        shaped.append({
            "author": _text(row.get("author_name")) or _text(row.get("author_key")),
            "kind_word": KIND_WORDS.get(kind, KIND_WORDS["reporter"]),
            "door": DOOR_WORDS.get(source, DOOR_WEB),
            "when": _stamp(row.get("created_at")),
            "body": _text(row.get("body")),
            "hidden": bool(row.get("hidden")),
            "attachments": _attachments(row, ticket_id=ticket_id, app=app),
        })
    return shaped


def _note_toggle(request: Request, ticket_id: int, *, note: bool) -> dict:
    """The staff-note switch: its two states, its words, and the link a scriptless browser keeps.

    ``href`` is NOT what the switch presses — it is the ``<noscript>`` fallback, which still asks the
    page for the other mode (and still loses the draft, as it always did). The switch itself is a
    button whose state ``/static/tickets-note.js`` flips inside the page.
    """
    href = mount.url(TICKET_PATH.format(ticket_id=ticket_id), app=request.app)
    href = f"{href}?{urlencode({NOTE_PARAM: '0' if note else '1'})}"
    return {"href": href, "on": note, "sentence": NOTE_ON if note else NOTE_OFF,
            "sentence_on": NOTE_ON, "sentence_off": NOTE_OFF,
            "send": NOTE_SEND if note else REPLY_SEND,
            "send_on": NOTE_SEND, "send_off": REPLY_SEND,
            "placeholder": NOTE_LABEL if note else REPLY_LABEL}


async def _record(request: Request, ticket_id: int) -> tuple[dict, list[dict], bool, bool]:
    """The ticket this request names, its messages, whether it is settled and whether they are frozen.

    THE ONE READ the page and its live region both take, so the page a reader loaded and the frame
    that replaces part of it are rendered from the same answer: the ticket, and — once it is closed —
    the frozen transcript the archive keeps in place of the live thread. A ticket this caller may not
    read answers the console's 404 with the SAME body a missing id gets, so a queue cannot be
    enumerated by probing ids.
    """
    if not _ready(GET_ACTION):
        raise _http_404(request)
    ctx = actions_page.context_for(request)
    result = await read_action(GET_ACTION, ctx, ticket_id=ticket_id)
    data = getattr(result, "data", None) or {}
    ticket = data.get("ticket") if getattr(result, "success", False) else None
    if not isinstance(ticket, dict):
        raise _http_404(request)
    key = _int(ticket.get("id")) or ticket_id
    closed = bool(ticket.get("closed_at")) or _status_of(ticket) == "closed"
    messages = list(data.get("messages") or ())
    frozen = False
    if closed and _ready(TRANSCRIPT_ACTION):
        archive = await read_action(TRANSCRIPT_ACTION, ctx, ticket_id=key)
        archive_data = getattr(archive, "data", None) or {}
        if getattr(archive, "success", False) and archive_data.get("messages"):
            messages = list(archive_data.get("messages") or ())
            frozen = bool(archive_data.get("frozen"))
    return ticket, messages, closed, frozen


def _state_of(ticket: dict, closed: bool) -> str:
    """The state a ticket's own stamps express: ``closed``, ``accepted`` or ``open``.

    The ONE predicate the page's heading, the live chip and the fragment's ``state`` read, so the
    word a reader sees and the word the script acts on cannot disagree.
    """
    if closed:
        return "closed"
    return "accepted" if ticket.get("accepted_at") else "open"


def _thread_text() -> dict:
    """The static copy the ticket's partials read — one map, so no template carries a literal."""
    return {"conversation": CONVERSATION, "facts": FACTS, "archive": ARCHIVE,
            "archive_note": ARCHIVE_NOTE, "closed_note": CLOSED_NOTE,
            "note_tag": NOTE_TAG, "reply_label": REPLY_LABEL, "note_label": NOTE_LABEL,
            "note_switch": NOTE_SWITCH, "type": TYPE_FACT, "site": SITE_FACT,
            "server": SERVER_FACT,
            "reporter": REPORTER_FACT, "filed": FILED_FACT, "messages": MESSAGES_FACT,
            "queue": QUEUE_FACT, "close_heading": CLOSE_HEADING,
            "reason_label": REASON_LABEL, "reason_hint": REASON_HINT, "close_go": CLOSE_GO,
            "accepted": ACCEPTED_FACT, "choose_files": CHOOSE_FILES, "attach": FILES_LABEL,
            "download": DOWNLOAD, "wiped": WIPED_NOTE, "close_warning": CLOSE_WARNING,
            "back": BACK_LABEL, "hide_resolution": HIDE_RESOLUTION,
            "forward_heading": FORWARD_HEADING, "forward_label": FORWARD_LABEL,
            "forward_go": FORWARD_GO, "no_staff": NO_STAFF}


async def _thread_view(request: Request, ticket: dict, messages: list[dict], closed: bool,
                       frozen: bool) -> dict[str, Any]:
    """Everything the ticket page's own partials render: the thread, the composer slot and the panels.

    The page and the settled tick read THIS, so the closure band, the closer, the time and the
    resolution sentence a close lands with are the ones a fresh load draws — not a second rendering
    of the same facts. The staff roster is read only for a ticket somebody holds and that is still
    worked, and the forward control only for a caller who may write to it.
    """
    note = _text(request.query_params.get(NOTE_PARAM)) in ("1", "true", "on")
    key = _int(ticket.get("id")) or 0
    identifier = _text(ticket.get("ticket_type"))
    types = await _configured_types(request)
    thread = _messages(messages, ticket_id=key, app=request.app)
    resolution = _text(ticket.get("resolution"))
    status = _state_of(ticket, closed)
    accepted = status == "accepted"
    responsible = _text(ticket.get("accepted_by"))
    staff = await _staff(request, key) if (not closed and responsible) else None
    can_forward = (not closed and bool(responsible) and staff is not None
                   and _ready(FORWARD_ACTION) and _allowed(request, CAPABILITY_CLOSE))
    # THE REPORTER'S LINK is taken here, where the facts are built, so the panel and the inbox row
    # read the same resolution (``_with_reporter_ucids``) and cannot answer different hrefs.
    resolved = await _with_reporter_ucids(actions_page.context_for(request), [ticket])
    reporter_ucid = _text(resolved[0].get("reporter_ucid")) if resolved else ""
    return {
        "ticket_id": key,
        "closed": closed,
        "accepted": accepted,
        "frozen": frozen,
        "state_word": _state_word(status),
        "state_tag": _state_tag(status),
        "messages": thread,
        "closed_line": _sentence(CLOSED_BAND, who=_text(ticket.get("closed_by")) or "—",
                                 when=_stamp(ticket.get("closed_at"))),
        "resolution_line": _sentence(RESOLUTION_LINE, resolution=resolution) if resolution else None,
        "message_count": _sentence(MESSAGE_COUNT, count=len(thread)),
        "can_close": not closed and _allowed(request, CAPABILITY_CLOSE) and _ready(CLOSE_ACTION),
        "can_reply": not closed and _ready(REPLY_ACTION),
        "responsible": responsible,
        "can_forward": can_forward,
        "forward_staff": staff or [],
        "note": _note_toggle(request, key, note=note),
        "reply_path": mount.url(REPLY_PATH.format(ticket_id=key), app=request.app),
        "close_path": mount.url(CLOSE_PATH.format(ticket_id=key), app=request.app),
        "forward_path": mount.url(FORWARD_PATH.format(ticket_id=key), app=request.app),
        "can_attach": not closed and _ready(REPLY_ACTION),
        "files_field": FILES_FIELD,
        "csrf_field": session.CSRF_FIELD,
        "csrf_token": session.get_csrf_token(request),
        "body_field": BODY_FIELD,
        "hidden_field": HIDDEN_FIELD,
        "resolution_field": RESOLUTION_FIELD,
        "resolution_hidden_field": RESOLUTION_HIDDEN_FIELD,
        "staff_field": STAFF_FIELD,
        "text": _thread_text(),
        # the facts panel is the page's own column; the settled tick does not redraw it
        "facts": {"type": types.get(identifier, identifier),
                  "site": _text(ticket.get("site_key")),
                  "server": _text(ticket.get("server_name")),
                  "reporter": _text(ticket.get("reporter_name")) or _text(ticket.get("reporter_key")),
                  "reporter_href": _reporter_href(reporter_ucid, app=request.app),
                  "accepted_who": _text(ticket.get("accepted_by")),
                  "accepted_when": _stamp(ticket.get("accepted_at")),
                  "filed": _stamp(ticket.get("opened_at")),
                  "queue": _text(ticket.get("scope_token"))},
    }


def _thread_live(request: Request, ticket_id: int, *, status: str) -> dict | None:
    """The region's live addresses, or ``None`` for a record that can no longer change.

    A settled ticket opens NOTHING: the page carries no address and loads no script, which is the
    strongest form of "it stops" — no stream to close and no poll to stop. ``None`` while the
    console has live updates switched off too, so an installation running static renders gets one.
    """
    if status == "closed" or not live_page.dashboard_config(request.app).enabled:
        return None
    return {"thread": mount.url(THREAD_PATH.format(ticket_id=ticket_id), app=request.app),
            "stream": mount.url(THREAD_STREAM_PATH.format(ticket_id=ticket_id), app=request.app),
            "state": status}


async def ticket_context(request: Request) -> dict[str, Any]:
    """Everything the ticket page renders. A ticket the caller may not read is the console's 404."""
    ticket_id = _int(request.path_params.get("ticket_id"))
    if ticket_id is None:
        raise _http_404(request)
    ticket, messages, closed, frozen = await _record(request, ticket_id)
    key = _int(ticket.get("id")) or ticket_id
    view = await _thread_view(request, ticket, messages, closed, frozen)
    state = readmodels.overview(dashboard_page.request_source(request),
                                level=dashboard_page.log_level(request))
    registrar = getattr(request.app.state, "webui_registrar", None)
    facts = view.pop("facts")
    return {
        "title": TITLE,
        "page_title": _text(ticket.get("subject")) or TITLE,
        "lead": TITLE,
        "crumb": dashboard_page.crumb(dashboard_page.CRUMB_GROUP, TITLE,
                                      target=f"#{key}"),
        "nav_groups": dashboard_page.nav_groups(
            registrar, permissions.role_names_for(request), current=INBOX_PATH,
            manager=permissions.manages_console(request)),
        "user": dashboard_page.identity_summary(request),
        "env": dashboard_page.environment_marker(state),
        "pills": dashboard_page.status_pills(state),
        "notice": actions_page.pop_notice(request),
        "subject": _text(ticket.get("subject")),
        "facts": facts,
        "back_path": mount.url(INBOX_PATH, app=request.app),
        # the live region: its four ids and the addresses, or nothing at all for a settled record
        "thread_target": THREAD_TARGET,
        "chip_target": CHIP_TARGET,
        "compose_target": COMPOSE_TARGET,
        "tools_target": TOOLS_TARGET,
        "thread_live": _thread_live(request, key, status=_state_of(ticket, closed)),
        **view,
    }


async def thread_fragments(request: Request) -> tuple[dict[str, str], str]:
    """One tick of a ticket's live region: the target map the script swaps, and the record's state.

    THE OPEN TICK CARRIES THE THREAD AND THE STATE CHIP ONLY. The composer's slot and the panel
    column are outside the refreshed region on purpose — a tick that replaced them would eat the
    draft a staff member is typing and reset the note switch — so a message landing can never touch
    them. THE SETTLED TICK CARRIES ALL FOUR: that is how a close made in another window reaches a
    page somebody is reading, with the closure band, the closer, the time and the resolution
    sentence a fresh load draws, the composer and the close panel taken away, and the ``data-settled``
    marker the script stops on.

    The read is the page's own (:func:`_record`), so the audience is the page's audience: an id
    outside the caller's scope raises the console's 404 here, exactly as it does on the page.
    """
    key = _ticket_id(request)
    ticket, messages, closed, frozen = await _record(request, key)
    thread = _messages(messages, ticket_id=key, app=request.app)
    status = _state_of(ticket, closed)
    targets = {
        THREAD_TARGET: i18n.render_fragment(request, THREAD_TEMPLATE, messages=thread,
                                            text=_thread_text()),
        CHIP_TARGET: i18n.render_fragment(request, CHIP_TEMPLATE,
                                          state_word=_state_word(status),
                                          state_tag=_state_tag(status)),
    }
    if closed:
        view = await _thread_view(request, ticket, messages, closed, frozen)
        view.pop("facts", None)
        targets[COMPOSE_TARGET] = i18n.render_fragment(request, COMPOSE_TEMPLATE, **view)
        targets[TOOLS_TARGET] = i18n.render_fragment(request, TOOLS_TEMPLATE, **view)
    return targets, status


def thread_render(request: Request):
    """The fragment renderer for one ticket connection — an async callable, read per tick.

    The stream's own render: it answers the same target map the polling route does, re-reading the
    ticket on every tick so a close (or a revocation of the caller's scope) is decided by the same
    predicate the page reads.
    """
    async def render() -> dict[str, str]:
        targets, _state = await thread_fragments(request)
        return targets
    return render



# ── the writes ────────────────────────────────────────────────────────────

def _ticket_id(request: Request) -> int:
    """The ticket id this request names, or the console's 404."""
    key = _int(request.path_params.get("ticket_id"))
    if key is None:
        raise _http_404(request)
    return key


def _back(request: Request, ticket_id: int, message: str, *, ok: bool,
          refusal: bool = False, audit: str = "") -> RedirectResponse:
    """Leave the write's notice and return to the ticket page it was posted from."""
    _store(request, message, ok=ok, refusal=refusal, audit=audit)
    return RedirectResponse(mount.url(TICKET_PATH.format(ticket_id=ticket_id), app=request.app),
                            status_code=303)


async def _attachment_rows(ctx: ActionContext, ticket_id: int) -> list[dict]:
    """A ticket's file rows, through the plugin's own reader — the download's only path source."""
    pool = getattr(ctx, "read_pool", None)
    if pool is None:
        return []
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            return [dict(row) for row in await reads.attachments(cur, ticket_id)]


#: The tickets the download's belt has already named — one WARNING per ticket, never one per request.
_WARNED_UNSTAMPED: set[int] = set()


def _warn_unstamped(ticket_id: int) -> None:
    """Name a CLOSED ticket whose file row the wipe never stamped — once per ticket, per process.

    The close stamps the rows and unlinks the bytes in one transaction, so this state has no
    producing path left; it is worth a line to the operator when it appears, and not one per
    request. The set only ever grows by a ticket that is already broken.
    """
    if ticket_id in _WARNED_UNSTAMPED:
        return
    _WARNED_UNSTAMPED.add(ticket_id)
    log.warning("tickets: ticket %s is closed but holds a file row that was never stamped as wiped; "
                "its download is refused", ticket_id)


async def _attachment(request: Request) -> FileResponse:
    """Serve ONE stored file of a thread, or the console's 404.

    The address names a ROW — the message and the file's place in that message's list — so no
    client-supplied string ever reaches the filesystem: the stored name comes from the ticket's own
    row, and :func:`plugins.tickets.files.absolute` is what refuses one that could leave the store.
    The capability gate has already refused a caller without the page; the transcript read is what
    refuses a ticket outside the caller's scope, and it answers the SAME body a missing id does.

    A CLOSED ticket's row that carries no ``wiped_at`` is refused like a wiped one: the close's
    promise is that its files are gone, and a row the wipe never reached must not be served on the
    strength of the row alone.
    """
    key = _ticket_id(request)
    message_id = _int(request.path_params.get("message_id")) or 0
    ordinal = _int(request.path_params.get("ordinal"))
    if ordinal is None or ordinal < 0 or not _ready(TRANSCRIPT_ACTION):
        raise _http_404(request)
    ctx = actions_page.context_for(request)
    answer = await read_action(TRANSCRIPT_ACTION, ctx, ticket_id=key)
    if not getattr(answer, "success", False):
        raise _http_404(request)
    closed = bool((getattr(answer, "data", None) or {}).get("frozen"))
    held = [row for row in await _attachment_rows(ctx, key)
            if _int(row.get("message_id")) == message_id]
    if ordinal >= len(held):
        raise _http_404(request)
    row = held[ordinal]
    if row.get("wiped_at"):
        raise _http_404(request)
    if closed:
        _warn_unstamped(key)
        raise _http_404(request)
    path = files.absolute(files.root(_plugin_config()), key, row.get("stored_name"))
    if path is None or not path.is_file():
        raise _http_404(request)
    return FileResponse(path, media_type="application/octet-stream",
                        headers={"Content-Disposition": files.header(row.get("filename"))})


async def _reply(request: Request) -> RedirectResponse:
    """Append a reply — or, with the switch on, a staff note — and return to the ticket.

    The form is MULTIPART, so any file part it carries rides the same call as the text: the action
    validates and stores the batch on the message's own transaction, which is why a refused file
    refuses the whole reply instead of landing a message its attachment never reached.

    A body whose DECLARED length is above the desk's own worst case is refused BEFORE the multipart
    is parsed, so no part is spooled to disk: the ticket id is in the path, so the refusal is the
    console's own notice — the page says the same sentence the site's form does, and nothing was read.
    """
    key = _ticket_id(request)
    if _declares_too_much(request):
        return _back(request, key, i18n.translate(request, TOO_LARGE), ok=False, refusal=True)
    form = await request.form()
    body = _text(form.get(BODY_FIELD))
    hidden = _text(form.get(HIDDEN_FIELD)) not in ("", "0", "false", "off")
    uploads = files.chosen(part for _name, part in form.multi_items() if isinstance(part, UploadFile))
    params: dict[str, Any] = {"ticket_id": key, "body": body, "hidden": hidden}
    if uploads:
        params["uploads"] = uploads
    result = await call_action(REPLY_ACTION, _write_context(request), **params)
    return _back(request, key, _text(getattr(result, "message", "")),
                 ok=bool(getattr(result, "success", False)), audit=_audit(result))


async def _close(request: Request) -> RedirectResponse:
    """Close the ticket with an optional reason, then return to it (now the frozen record).

    The form's ONE tick travels as ``resolution_hidden``: ticked, the closing words stay with the
    staff and never reach the reporter's thread; unticked they land where they always did.
    """
    key = _ticket_id(request)
    form = await request.form()
    hide = _text(form.get(RESOLUTION_HIDDEN_FIELD)) not in ("", "0", "false", "off")
    result = await call_action(CLOSE_ACTION, _write_context(request), ticket_id=key,
                               resolution=_text(form.get(RESOLUTION_FIELD)),
                               resolution_hidden=hide)
    return _back(request, key, _text(getattr(result, "message", "")),
                 ok=bool(getattr(result, "success", False)), audit=_audit(result))


async def _forward(request: Request) -> RedirectResponse:
    """Move the ticket's responsible member, then return to the ticket with the write's notice.

    The form carries the member's IDENTITY only; the NAME the write snapshots is read back out of the
    roster this request just took, so a page can never post a name into the record. A key the roster
    no longer holds (the member left the queue, the ticket moved) is refused with the empty-roster
    sentence, in the place the close's own refusal arrives — and the action is called ONCE per
    submit: the console's in-flight guard refuses a double press before it reaches here.
    """
    key = _ticket_id(request)
    form = await request.form()
    to_key = _text(form.get(STAFF_FIELD)).strip()
    staff = await _staff(request, key) or []
    names = {member["key"]: member["name"] for member in staff}
    target = names.get(to_key, "")
    if not target:
        return _back(request, key, i18n.translate(request, NO_STAFF), ok=False, refusal=True)
    result = await call_action(FORWARD_ACTION, _write_context(request), ticket_id=key,
                               to_key=to_key, to_name=target)
    return _back(request, key, _text(getattr(result, "message", "")),
                 ok=bool(getattr(result, "success", False)), audit=_audit(result))


# ── the registration ──────────────────────────────────────────────────────

def declare() -> None:
    """Declare each capability not yet declared; an installed override is left untouched."""
    for capability in (CAPABILITY_VIEW, CAPABILITY_CLOSE):
        if permissions.base_declaration(capability) is None:
            permissions.declare_capability(capability, STAFF_ROLES, scope_grants=True)


def capabilities() -> dict[str, str]:
    """The capability declaration for every path this module registers."""
    declare()
    return {INBOX_PATH: CAPABILITY_VIEW, TICKET_PATH: CAPABILITY_VIEW,
            REPLY_PATH: CAPABILITY_VIEW, CLOSE_PATH: CAPABILITY_CLOSE,
            FORWARD_PATH: CAPABILITY_CLOSE, ATTACH_PATH: CAPABILITY_VIEW,
            ROWS_PATH: CAPABILITY_VIEW, STREAM_PATH: CAPABILITY_VIEW,
            THREAD_PATH: CAPABILITY_VIEW, THREAD_STREAM_PATH: CAPABILITY_VIEW}


def nav_items() -> tuple:
    """The sidebar entry: the ticket desk, offered only while its read is registered."""
    declare()
    return (NavItem(label=NAV_LABEL, url=INBOX_PATH, capability=CAPABILITY_VIEW,
                    group=NAV_GROUP, glyph=NAV_GLYPH,
                    available=lambda: action_available(LIST_ACTION)),)


def add_routes(router: APIRouter) -> APIRouter:
    """Add the inbox, the ticket page and the two writes to *router*."""
    declare()

    @router.get(INBOX_PATH, response_class=HTMLResponse, name="page-tickets")
    async def _inbox(request: Request):
        # no-store: a reply returns here, and the browser must not serve the pre-reply page
        return HTMLResponse(i18n.render(request, INBOX_TEMPLATE, **await inbox_context(request)),
                            headers={"Cache-Control": "no-store"})

    @router.get(TICKET_PATH, response_class=HTMLResponse, name="page-ticket")
    async def _ticket(request: Request):
        return HTMLResponse(i18n.render(request, TICKET_TEMPLATE, **await ticket_context(request)),
                            headers={"Cache-Control": "no-store"})

    @router.post(REPLY_PATH, dependencies=[Depends(_csrf_guard)], name="tickets-reply")
    async def _post_reply(request: Request):
        return await _reply(request)

    @router.post(CLOSE_PATH, dependencies=[Depends(session.csrf_protect)], name="tickets-close")
    async def _close_ticket(request: Request):
        return await _close(request)

    @router.post(FORWARD_PATH, dependencies=[Depends(session.csrf_protect)], name="tickets-forward")
    async def _forward_ticket(request: Request):
        return await _forward(request)

    @router.get(ATTACH_PATH, name="tickets-attachment")
    async def _ticket_attachment(request: Request):
        return await _attachment(request)

    @router.get(ROWS_PATH, name="tickets-rows")
    async def _ticket_rows(request: Request):
        render = rows_render(request)
        return JSONResponse(await render())

    @router.get(STREAM_PATH, response_class=StreamingResponse, name="tickets-stream")
    async def _ticket_stream(request: Request):
        config = live_page.dashboard_config(request.app)
        return StreamingResponse(
            live_page.stream_frames(render=rows_render(request), config=config,
                                    registry=live_page.get_registry(request.app, config)),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @router.get(THREAD_PATH, name="tickets-thread")
    async def _ticket_thread(request: Request):
        # no-store: a tick is the CURRENT record, never the one the browser last saw
        targets, state = await thread_fragments(request)
        return JSONResponse({"targets": targets, STATE_KEY: state},
                            headers={"Cache-Control": "no-store"})

    @router.get(THREAD_STREAM_PATH, response_class=StreamingResponse, name="tickets-thread-stream")
    async def _ticket_thread_stream(request: Request):
        # THE AUTHORISATION IS THE PAGE'S, taken BEFORE the generator exists: a ticket this caller may
        # not read is the console's 404 — not a refusal inside a stream, which an EventSource would
        # retry forever (and which the client cannot even read).
        config = live_page.dashboard_config(request.app)
        _ticket, _rows, closed, _frozen = await _record(request, _ticket_id(request))
        if closed:
            # a settled record takes no further ticks: the snapshot, then the end of the stream
            config = replace(config, enabled=False)
        return StreamingResponse(
            live_page.stream_frames(render=thread_render(request), config=config,
                                    registry=live_page.get_registry(request.app, config)),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return router


def _router() -> APIRouter:
    """A fresh router carrying this page's four routes."""
    return add_routes(APIRouter())


def register_pages(ui) -> None:
    """The contributor entry point: hand the console this plugin's pages (`plugins/tickets/webui.py`)."""
    declare()
    ui.register_pages(OWNER, _router(), nav=nav_items(), capabilities=capabilities(),
                      templates=TEMPLATE_DIR)


# DECLARED AT IMPORT, like every console page module: a capability exists from the moment this
# module is imported, which is what `PluginManager._import_webui` does before it looks for a
# registrar — so the access matrix can place the pair before the first page is ever served.
declare()
