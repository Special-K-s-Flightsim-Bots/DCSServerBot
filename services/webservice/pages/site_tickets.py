"""The public site's ticket desk — the REPORTER's own door: their list, the form, one thread.

WHAT THIS PAGE IS, AND WHAT IT IS NOT. A reporter files, reads and answers their own tickets
here; the console is the staff queue, and this surface has no view of it. Every list, thread and
transcript below is the caller's OWN — ``list_tickets(mine=True)`` and one ticket's id, whose access
is decided by ``plugins.tickets.policy.authorize``.

THE CONTEXT IS THE REPORTER'S, NOT THE SITE'S. The obvious sketch hands the site's own binding in
(``_scope=Scope.restricted((site.group_role,))``), and that answer is WRONG at this surface: a site's
``group_role`` is validated against the servers' ``managed_by`` values, so that scope makes
``policy.is_manager`` — and therefore ``policy.is_staff`` — true for every signed-in visitor of a
group site, and the whole queue of that site becomes readable with the hidden staff notes in it. The
context is therefore built from the IDENTITY alone (``_scope=None``, ``_roles`` empty) plus the
webservice's own pool: ``policy.authorize`` admits the reporter by ``identity_key`` match, ``staff``
is never true, ``transcript.audience`` drops hidden rows, and a foreign id earns the same
``TICKET_NOT_FOUND`` a missing one does. Scope decides who READS; this page reads nothing but the
caller's own rows.

WHERE THE WRITES GO. Every write is an action reached by qualname — never an import of
``plugins.tickets`` — so this page works whether or not the plugin's modules are importable here, and
an absent plugin answers a typed refusal instead of an ImportError. The page is SERVED only while the
plugin is loaded (``site_pages.page_offered``) AND the site's menu ticks it
(``Site.page_enabled``): the tick alone survives an unload, and would then render a page whose tables
do not exist.

ADDRESSES. ``/tickets`` (the list, and its own ``?filter=`` selection), ``/tickets/new`` (the form and
its submit), ``/tickets/<id>`` (one thread), ``/tickets/<id>/reply`` (its composer) and
``/tickets/<id>/files/<message_id>/<ordinal>`` (one attachment). ``/tickets/new`` is registered BEFORE
the id route, or the id segment would swallow it.

THE LIST IS ONE READ AND ONE SELECTION. The desk takes several statuses in one call, so the list asks
its read ONCE for the selection the visitor chose — open + accepted (the reporter's working list, and
the default), all three, or closed alone — and a value the page does not offer is the default, never a
404. The selection is a link on the list's own address, so a refresh and a back button keep it.

FILES. A download's address names a ROW — the message, and the file's place in that message's list —
never a path, so no client-supplied string reaches the filesystem. The route asks the transcript first
(the same identity gate the thread answers through) and requires the probed message id to be one that
transcript ANSWERED with, so a hidden staff note's serial id is the page's not-found before any file
row is named; only then does it read the ticket's file rows with the plugin's own reader, and the name
the browser saves comes from that row through the shared header sanitiser (``core.http_names``), never
from the request. Both forms are MULTIPART, so the files ride the same call as the text: a refused
upload refuses the whole write with the action's own sentence and the page re-renders, rather than
filing a ticket whose attachment was silently dropped. A body whose DECLARED length is above
:func:`body_cap` is refused before the multipart is parsed at all, so no part is spooled to disk.

THE FORM ASKS WHAT THE MODAL ASKS. In-game name, when, the server as a picker of this site's own
servers, and what happened — the four the Discord modal collects — and the opening message is built by
``plugins.tickets.compose.compose_body``, the SAME function the cog uses, so the two doors cannot word
or order the summary differently. The body field's bound is the desk's configured limit minus the room
that summary takes, so the form never accepts words the write would refuse.

THE THREAD IS LIVE, AND ITS LIVE PAYLOAD IS THE PAGE'S. A reporter sitting on a thread sees an answer
arrive without reloading: ``static/site-tickets-thread.js`` polls :data:`THREAD_PATH` — an address that
answers a JSON TARGET MAP in the console's own shape (``{"targets": {<element id>: <html>}, "state": …}``)
— and writes each target's markup into the element of that id. The fragment is rendered by the SAME
partials the page includes and from the SAME model (:func:`record_view`), so there is no second
serialisation of a thread to keep in step: a hidden staff note is absent from both because one filter
decided, and a change to the thread's markup changes both at once. It carries NO composer — the reply
form sits outside the refreshed region — so a refresh cannot touch a draft somebody is typing. A
CLOSED ticket's page states its state in the region and the script never asks at all: a settled record
that keeps polling is the operator's bandwidth spent on nothing. With no JavaScript the page is the
render it always was.

THE CLOSE IS THE ONE EVENT THAT MUST LAND LIVE, because it is the answer the reporter waited for. So a
closed answer carries two more targets beside the thread and its count: the closure band
(:data:`BAND_TARGET`, the same partial the page draws inside ``#tk-band``) and the slot the composer
occupies (:data:`COMPOSE_TARGET`, whose closed render is the notice that the ticket takes no replies
plus the way to file again). Both are rendered only for a settled record, so an open ticket's answer
is exactly what it was, and the script's own settle rule ends the polling as it paints them: the band
arrives with the closer, the time and the closing words — or the desk's sentence when they are
withheld — the form goes, and nothing is asked again.

THE MENU CARRIES THE COUNT, AND THE COUNT UPDATES ITSELF. :func:`nav_badges` is the shell's hook
(``site_pages.nav_badge``): it answers ``{"tickets": n}`` from the desk's OWN read of the caller's
unread answers, and the shell prints it beside ``Support``. :func:`unread_route` answers that same
figure alone (``<list>/unread``, ``{"count": n}``, ``no-store``) — the same :func:`support_badge`, so
the two can never disagree — and ``static/site-nav-count.js`` asks it on ``static/site-poll.js``'s
cadence, writing the figure into the entry in place and removing the badge when it reaches zero.
The figure in the DOCUMENT is still the server's, so a browser with no JavaScript keeps exactly what
this page rendered.
"""
from __future__ import annotations

import datetime
import logging
from dataclasses import replace
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.datastructures import UploadFile

from core.actions import ActionContext, call_action, read_action
from core.http_names import content_disposition

from .. import i18n, permissions, session, site_pages, sites
from ..site_pages import identity, render_site_page, resolve_site, sign_in_href, site_url
from . import actions as actions_page

__all__ = [
    "NAV_ID",
    "LIST_TEMPLATE",
    "RECORD_TEMPLATE",
    "LIST_PATH",
    "NEW_PATH",
    "RECORD_PATH",
    "REPLY_PATH",
    "FILES_PATH",
    "THREAD_PATH",
    "UNREAD_PATH",
    "LIVE_HEADERS",
    "THREAD_TARGET",
    "COUNT_TARGET",
    "BAND_TARGET",
    "COMPOSE_TARGET",
    "THREAD_TEMPLATE",
    "COUNT_TEMPLATE",
    "BAND_TEMPLATE",
    "COMPOSE_TEMPLATE",
    "LIST_LIMIT",
    "EMPTY",
    "FILTER_PARAM",
    "FILTERS",
    "FILTER_WORKING",
    "FILTER_ALL",
    "FILTER_CLOSED",
    "FILTER_STATUSES",
    "FILTER_LABELS",
    "FILTER_EMPTY",
    "CLOSED_WITHOUT",
    "chosen_filter",
    "filter_options",
    "SIGNED_OUT",
    "NOT_SERVED",
    "NOT_FOUND",
    "UNAVAILABLE",
    "TOO_LARGE",
    "body_cap",
    "STATE_OPEN",
    "STATE_ACCEPTED",
    "STATE_CLOSED",
    "FILE_FIELD",
    "NAME_LABEL",
    "WHEN_LABEL",
    "WHEN_DEFAULT",
    "SERVER_LABEL",
    "when",
    "site_scope",
    "capabilities",
    "list_view",
    "form_view",
    "record_view",
    "add_route",
    "new_route",
    "detail_route",
    "thread_route",
    "reply_route",
    "files_route",
    "support_badge",
    "nav_badges",
    "unread_route",
]

log = logging.getLogger(__name__)

#: this page's id in ``site_pages.NAV_PATHS`` — the menu's ``Support`` entry.
NAV_ID = "tickets"

LIST_TEMPLATE = "site_tickets.html"
RECORD_TEMPLATE = "site_tickets_record.html"

#: the thread's LIVE FRAGMENT — the partials the page itself includes, rendered as a target map.
THREAD_TEMPLATE = "_site_tickets_thread.html"
COUNT_TEMPLATE = "_site_tickets_count.html"
BAND_TEMPLATE = "_site_tickets_closure.html"
COMPOSE_TEMPLATE = "_site_tickets_compose.html"

#: the element ids the fragment answers for, and the contract between this module, the record
#: template and ``static/site-tickets-thread.js`` (the console's own targets are named the same way).
#: The last two are the SETTLED answer's: a close that lands while the page is open arrives with the
#: band and with the slot the composer occupied, which is how the band appears and the form goes.
THREAD_TARGET = "tk-thread"
COUNT_TARGET = "tk-count"
BAND_TARGET = "tk-band"
COMPOSE_TARGET = "tk-compose"

#: the page's own addresses, inside the site. The id route is registered LAST so ``new`` is never
#: read as a ticket id.
LIST_PATH: str = site_pages.NAV_PATHS[NAV_ID]
NEW_PATH: str = f"{LIST_PATH}/new"
RECORD_PATH: str = f"{LIST_PATH}/{{ticket_id}}"
REPLY_PATH: str = f"{LIST_PATH}/{{ticket_id}}/reply"
FILES_PATH: str = f"{LIST_PATH}/{{ticket_id}}/files/{{message_id}}/{{ordinal}}"
THREAD_PATH: str = f"{LIST_PATH}/{{ticket_id}}/thread"

#: the menu figure asked ALONE — the Support entry's own count, for the SIGNED-IN viewer. It sits
#: beside the list's address, and ``add_route`` registers it BEFORE the id route, or ``unread`` would
#: be read as a ticket id.
UNREAD_PATH: str = f"{LIST_PATH}/unread"

#: the headers every live figure answers with. ``no-store`` because the figure is the CALLER's own and
#: no cache may hand one visitor's answer to another; ``Vary: Cookie`` says the same to a shared one.
LIVE_HEADERS: dict[str, str] = {"Cache-Control": "no-store", "Vary": "Cookie"}

#: how many tickets of the CHOSEN SELECTION a reporter's list asks for. The read's own cap bounds it.
LIST_LIMIT = 50

#: the form field every attachment rides, on the new-ticket form and on the composer.
FILE_FIELD = "files"

EMPTY = i18n._("You have not filed a ticket yet.")
EMPTY_WORKING = i18n._("You have no open or accepted tickets.")
EMPTY_CLOSED = i18n._("You have no closed tickets.")
LIST_NOTE = i18n._("A ticket stays here after it is closed, with the whole conversation. The files "
                   "it carried are removed when it closes, so the record keeps their names and not "
                   "their contents.")
SIGNED_OUT = i18n._("Sign in to file and follow your tickets.")
SIGNED_OUT_NOTE = i18n._("A ticket is filed with the account you sign in with, and the answer "
                         "arrives here and in Discord.")
NOT_SERVED = i18n._("The ticket desk is not available on this site.")
NOT_FOUND = i18n._("That ticket was not found on this site.")
UNAVAILABLE = i18n._("The ticket desk is not available yet.")
STATE_OPEN = i18n._("Still open")
STATE_ACCEPTED = i18n._("Accepted")
STATE_CLOSED = i18n._("Closed")

#: THE LIST'S OWN SELECTION — one query parameter on the list's address, three values, the first the
#: default. ``open`` is the reporter's WORKING list and reads two statuses at once; the other two name
#: a wider and a narrower read. Any other value is the default, so a stale link is a page and not a 404.
FILTER_PARAM = "filter"
FILTER_WORKING = "open"
FILTER_ALL = "all"
FILTER_CLOSED = "closed"
FILTERS = (FILTER_WORKING, FILTER_ALL, FILTER_CLOSED)

#: the statuses each selection reads, and the words its chip and its empty state carry.
FILTER_STATUSES: dict[str, tuple[str, ...]] = {
    FILTER_WORKING: ("open", "accepted"),
    FILTER_ALL: ("open", "accepted", "closed"),
    FILTER_CLOSED: ("closed",),
}
FILTER_LABELS: dict[str, str] = {
    FILTER_WORKING: i18n._("Open + accepted"),
    FILTER_ALL: i18n._("All"),
    FILTER_CLOSED: STATE_CLOSED,
}
FILTER_EMPTY: dict[str, str] = {
    FILTER_WORKING: EMPTY_WORKING,
    FILTER_ALL: EMPTY,
    FILTER_CLOSED: EMPTY_CLOSED,
}

#: the chip row's own label, in the site's ``ctl-lbl`` idiom.
FILTER_LABEL = i18n._("Filter")

#: the refusal of a body that declares more than these two submits read: the same sentence the site's
#: form carries, so a caller reads one line whichever surface refused the upload.
TOO_LARGE = i18n._("The upload is larger than this page accepts.")

#: the door a message came through, as the thread prints it.
DOOR_WEB = i18n._("this website")
DOOR_CONSOLE = i18n._("the console")
DOOR_DISCORD = i18n._("Discord")

#: the composer's own words, declared here so the template and the model cannot disagree.
TYPE_LABEL = i18n._("What is this about?")
TYPE_HINT = i18n._("The type decides who is told.")
WHO_NOTE = i18n._("This is the account the ticket is filed with and answered as.")
SUBJECT_LABEL = i18n._("Subject")
BODY_LABEL = i18n._("What happened?")
NAME_LABEL = i18n._("Your in-game name")
NAME_PLACEHOLDER = i18n._("The name you fly under")
WHEN_LABEL = i18n._("When did it happen?")
WHEN_PLACEHOLDER = i18n._("For example: yesterday around 20:40")
WHEN_DEFAULT = i18n._("not stated")
SERVER_LABEL = i18n._("Which server?")
OPEN_NEW = i18n._("Open a ticket")
OPEN_NEW_AGAIN = i18n._("Open a new ticket")
SEND_TICKET = i18n._("Send the ticket")

#: the list's chrome.
LIST_TITLE = i18n._("My tickets")
LIST_LEAD = i18n._("Everything you filed on this site, newest first.")
STATE_LABEL = i18n._("State")
LAST_REPLY = i18n._("Last reply")
TICKET_LABEL = i18n._("Ticket")
ALL_TICKETS = i18n._("All my tickets")

#: one thread's chrome.
CONVERSATION = i18n._("Conversation")
FACTS_LABEL = i18n._("The ticket")
FILED_LABEL = i18n._("Filed")
REPLY_LABEL = i18n._("Reply")
ATTACH_LABEL = i18n._("Attach files")
DOWNLOAD = i18n._("Download")
WIPED_NOTE = i18n._("removed when the ticket was closed")
ACCEPTED_LABEL = i18n._("Accepted by")
CLOSED_NOTE = i18n._("This ticket is closed, so it takes no new replies. Open a new ticket if the "
                     "same thing happens again.")

#: the closed thread's own sentence about the files, printed ONCE beside the wiped rows.
ATTACH_NOTE = i18n._("The files this ticket carried were removed when it was closed. The record "
                     "keeps their names, not their contents.")

#: the aside: what happens next, and who reads it. Two sentences, not a numbered three-step list —
#: one sentence per fact, because every line here is a string nine catalogs must carry.
NEXT_WHAT = i18n._("Everyone who can answer a ticket on this site is told, and the answer appears "
                   "on this page.")
NEXT_WHO = i18n._("Only the staff of this site read the tickets filed here.")

#: the closure band's verb: "**Ada** closed this 2026-01-02 — done."
CLOSED_VERB = i18n._("closed this")

#: the closure band's OTHER state: the closing words are withheld from the reporter, so the band says
#: only what it can — that the desk closed the ticket — and never quotes an empty sentence.
CLOSED_WITHOUT = i18n._("The desk closed this ticket.")


# --------------------------------------------------------------------------------- formatting

def when(value: Any) -> str:
    """A timestamp as ``YYYY-MM-DD HH:MM`` (UTC), or ``''`` for a value that is not one.

    Live rows carry a ``datetime``; a frozen transcript carries the ISO-8601 TEXT the snapshot wrote
    (``transcript._jsonable``). One reader for both, so a closed ticket's thread prints the same
    shape as an open one's. The date form is numeric on purpose: a month NAME would be a string the
    nine catalogs would have to translate twelve times.
    """
    stamp = value
    if isinstance(stamp, str):
        text = stamp.strip().replace("Z", "+00:00")
        try:
            stamp = datetime.datetime.fromisoformat(text)
        except ValueError:
            return text[:16].replace("T", " ")
    if not isinstance(stamp, datetime.datetime):
        return ""
    return stamp.strftime("%Y-%m-%d %H:%M")


def _door(source: Any) -> str:
    """The surface a message was written through, as the thread prints it."""
    return {"discord": DOOR_DISCORD, "console": DOOR_CONSOLE}.get(str(source or ""), DOOR_WEB)


def status_of(ticket: dict) -> str:
    """One ticket's state as ``open`` / ``accepted`` / ``closed`` — the plugin's own vocabulary.

    ``status`` is the column the desk stores; the two stamps are the fallback for a record frozen
    before that column existed (a closed ticket's snapshot always carries ``closed_at``).
    """
    stored = str(ticket.get("status") or "")
    if stored in ("accepted", "closed"):
        return stored
    return "closed" if ticket.get("closed_at") else "open"


def _state(ticket: dict) -> str:
    """One ticket's state WORD: the plugin's three states, in the visitor's language."""
    return {"accepted": STATE_ACCEPTED, "closed": STATE_CLOSED}.get(status_of(ticket), STATE_OPEN)


def _mark(ticket: dict) -> str:
    """The dot's class for one state: sage for open, brass for accepted, dim once closed."""
    return {"accepted": "st-accepted", "closed": "st-stopped"}.get(status_of(ticket), "")


def _size(value: Any) -> str:
    """One byte count as a human size: ``0 B``, ``812 B``, ``1.2 KB``, ``3.4 MB``."""
    try:
        size = max(0, int(value))
    except (TypeError, ValueError):
        size = 0
    if size < 1024:
        return f"{size} B"
    step = float(size)
    for unit in ("KB", "MB", "GB", "TB"):
        step /= 1024.0
        if step < 1024.0 or unit == "TB":
            return f"{step:.1f} {unit}"
    return f"{size} B"                                    # pragma: no cover - the loop answers


def _uploads(form: Any) -> list[Any]:
    """The file parts one submitted form carries, as an action's ``uploads``.

    A form with no file answers ``[]``, which is what the action already receives from every other
    door — so a plain submit posts exactly what it posted before the field existed.
    """
    from plugins.tickets import files as ticket_files

    return [part for _field, part in form.multi_items()
            if isinstance(part, UploadFile) and ticket_files.chosen([part])]


# ---------------------------------------------------------------------------------- the gate

def site_scope(configured: Any) -> str | None:
    """The ticket queue ONE site files into: its ``group_role`` token, or ``None`` for the untagged
    bucket.

    *configured* is the CATALOGUE's site entry, not the context a page renders from: ``group_role``
    is a structural field of that entry, and ``SiteContext`` states no such field. This value is what
    the page passes to ``open_ticket`` as ``scope_token`` — it says WHICH QUEUE a ticket lands in, and
    it is never handed to the action as a scope: the page's own context carries no scope at all (see
    the module docstring). A site with no ``group_role`` files into the untagged bucket, which is the
    root site's own.
    """
    token = str(getattr(configured, "group_role", "") or "").strip()
    return token or None


def capabilities(site: Any) -> dict[str, str]:
    """The capability every address this page puts on *site*'s router answers with: ``public``.

    The site has no console capability and no scope, so ``public`` is what the seam requires: each
    route proves the caller itself — the sign-in door in front of a write, the transcript's own gate
    in front of a thread and a file — and the identity, never a capability, is what decides. Declared
    beside the paths for the same reason the console's pages declare theirs: the write seam's
    structural pin (``tests/test_webui_write_route_pin.py``) reads a module's own declaration, and a
    write route that declares none ships ungated with nothing noticing.
    """
    return {site_url(site, LIST_PATH): permissions.PUBLIC,
            site_url(site, NEW_PATH): permissions.PUBLIC,
            site_url(site, RECORD_PATH): permissions.PUBLIC,
            site_url(site, THREAD_PATH): permissions.PUBLIC,
            site_url(site, UNREAD_PATH): permissions.PUBLIC,
            site_url(site, REPLY_PATH): permissions.PUBLIC,
            site_url(site, FILES_PATH): permissions.PUBLIC}


def _binding(request: Request, resolved: Any) -> tuple[str | None, str | None]:
    """``(queue token, site key)`` for the site THIS request is on, from the live catalogue.

    Read through the same catalogue :func:`resolve_site` used, so a block renamed or a token moved in
    ``site.yaml`` is what this request sees. A slug the catalogue cannot answer files into the
    untagged bucket with no provenance and says so in the log — it cannot happen for a request that
    reached a page, and refusing the write is the console's decision to make, not this page's.
    """
    try:
        configured = sites.live_catalog(request.app).catalog.site_for_slug(
            str(getattr(resolved, "slug", "") or ""))
    except Exception:  # noqa: BLE001 - an unreadable file keeps the installed entry serving
        configured = None
    if configured is None:
        log.warning("tickets: the site of this request ('%s') could not be read from the catalogue, "
                    "so the ticket files into the untagged queue", getattr(resolved, "slug", ""))
        return None, None
    return site_scope(configured), str(getattr(configured, "key", "") or "") or None


def _served(resolved: Any) -> bool:
    """Whether this site serves the ticket desk: the plugin is LOADED and the menu ticks the page.

    ``page_offered`` is required in addition to the menu tick, and in that order: ``page_enabled``
    reads the site's CONFIGURED ``nav`` list, which still names the id after the plugin is unloaded,
    so the tick alone would serve a page whose tables do not exist.
    """
    if not site_pages.page_offered(NAV_ID):
        return False
    getter = getattr(resolved, "page_enabled", None)
    return bool(getter(NAV_ID)) if callable(getter) else True


def _sign_in(resolved: Any, request: Request) -> str:
    """The site's sign-in door, answering back on the page the visitor asked for."""
    return sign_in_href(request, resolved, request.url.path) or "/"


async def _signed_in_token(request: Request) -> None:
    """The submit's CSRF guard, applied only once the visitor is SIGNED IN.

    ``session.csrf_protect`` alone answers 403 for a request that carries no session at all — but a
    visitor who is not signed in is owed the sign-in door on a submit, not a refusal, so the identity
    is asked FIRST and the token only then. The check itself is the shared function, never a second
    spelling of it.

    A body that DECLARES more than :func:`body_cap` is not parsed here: reading the token parses the
    multipart and spools a part to disk, so the size is answered by the route's own page BEFORE the
    token is read. Every body the page accepts still needs its token.
    """
    if identity(request) is None:
        return
    if _declares_too_much(request):
        return
    await session.csrf_protect(request)


def _compose_module() -> Any:
    """The ticket desk's body composition, imported on use.

    Imported per call rather than at module import so this page never carries a bot surface into a
    process that serves the site; it is only reached while the plugin is loaded.
    """
    from plugins.tickets import compose

    return compose


def _server_names(resolved: Any) -> list[str]:
    """This site's own servers, name-ordered — the options the form's server picker offers."""
    return sorted(str(name) for name in (getattr(resolved, "servers", ()) or ()) if str(name).strip())


def _body_limit() -> int:
    """The desk's configured bound on a ticket body, read through the plugin's own resolver."""
    from plugins.tickets import types as ticket_types

    return int(ticket_types.limits(ticket_types.plugin_config()).get("body") or 4000)


def body_cap() -> int:
    """The largest multipart body the two site submits read, in bytes, by its DECLARED length.

    Read from the desk's own settings and computed by the store's own function, so a raised
    ``max_file_mb`` cannot make a legitimate batch unreachable and the two surfaces cannot disagree
    about what one call may carry.
    """
    from plugins.tickets import files as ticket_files, types as ticket_types

    return ticket_files.body_cap(ticket_files.settings(ticket_types.plugin_config()))


def _declares_too_much(request: Request) -> bool:
    """Whether the body DECLARES more than :func:`body_cap` — asked before the form is parsed.

    A multipart part is spooled to disk as it is read, so the declared length is the only bound
    available before any of the body is parsed: this refuses on it, and the caller answers its page.
    A request that declares nothing (chunked) is not refused here — the store's per-file caps bound
    what it reads.
    """
    declared = request.headers.get("content-length")
    if declared is None:
        return False
    try:
        return int(declared) > body_cap()
    except ValueError:
        return True


def _reporter_name(ctx: ActionContext) -> str:
    """The name an unnamed ticket is filed under: the signed-in identity's own."""
    return str(getattr(ctx, "_audit_user", "") or getattr(ctx, "_audit_subject", "") or "")


async def _linked_player(ctx: ActionContext) -> dict | None:
    """The roster player this caller's Discord account is linked to, or ``None``.

    ONE read (``reads.player_for_discord``) on the caller's own pool, keyed by the identity's subject
    — a local account's subject is not a snowflake, so it is nobody linked without asking. Best
    effort: no pool, and a roster that cannot be read, both answer ``None``, which is the UNLINKED
    form — the visitor is asked for the name exactly as before rather than losing the form.
    """
    from plugins.tickets import gate as ticket_gate, reads as ticket_reads

    discord_id = ticket_gate.snowflake(getattr(ctx, "_audit_subject", None))
    pool = getattr(ctx, "read_pool", None)
    if discord_id is None or pool is None:
        return None
    try:
        from psycopg.rows import dict_row

        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                return await ticket_reads.player_for_discord(cur, discord_id)
    except Exception:  # noqa: BLE001 - an unreadable roster is the unlinked form, never a refusal
        log.debug("tickets: the caller's linked player could not be read", exc_info=True)
        return None


def _context(request: Request) -> ActionContext | None:
    """The seam's context for this surface: the visitor's IDENTITY and the webservice's own pool.

    Nothing that says "staff": no scope, no roles. The node and the bus come from the console's own
    reader so the pool is the webservice's and a page never draws the bot's connections, but the two
    identity halves are what an action reads to recognise a reporter.

    A process with no node object (a standalone web service, a test shell) hands in
    :class:`_SiteNode` instead, because the ONE node field an action here reads is ``config_dir`` —
    it is what validates a ``site_key`` against the sites this installation configures.
    """
    who = identity(request)
    if who is None:
        return None
    base = actions_page.context_for(request)
    node = base.node
    if node is None:
        node = _SiteNode(getattr(getattr(request.app, "state", None), "webui_config_dir", None))
    ctx = ActionContext.from_web(who, node, base.bus)
    return replace(ctx, _scope=None, _roles=frozenset(), _db_pool=base._db_pool)


class _SiteNode:
    """The node stand-in a site page's context carries when the process holds no node object.

    It states the two fields anything here would read — the site catalogue's own ``config_dir`` and no
    ``apool`` — because the page sets the webservice's pool explicitly, and a fallback to a bot pool
    it does not own is the one thing this surface must never acquire.
    """

    apool = None

    def __init__(self, config_dir: Any) -> None:
        self.config_dir = config_dir


# --------------------------------------------------------------------------------- the models

def _type_labels(answer: Any) -> dict[str, str]:
    """``{type id: label}`` from the ``ticket_types`` answer — an unusable config answers ``{}``.

    The answer carries a COMPLETE ``labels`` map beside its FILTERED ``types`` list, and that map is
    the one to read: a type withheld from this caller's picker still has to render by name on a
    ticket they filed before it was withheld. A list-only answer (an older shape) falls back to the
    entries themselves.
    """
    data = getattr(answer, "data", None) or {}
    stated = data.get("labels")
    if isinstance(stated, dict):
        return {str(key): str(value or key) for key, value in stated.items() if key}
    labels: dict[str, str] = {}
    for entry in data.get("types") or ():
        if isinstance(entry, dict) and entry.get("id"):
            labels[str(entry["id"])] = str(entry.get("label") or entry["id"])
    return labels


def chosen_filter(value: Any) -> str:
    """The selection this request asked for: one of :data:`FILTERS`, or the default for anything else.

    A stale or hand-typed value is the default, never a refusal: a bookmarked ``?filter=junk`` is the
    working list, and nothing on this page can produce a 404 from a query string.
    """
    text = str(value or "").strip().lower()
    return text if text in FILTERS else FILTER_WORKING


def filter_options(resolved: Any, chosen: str) -> list[dict]:
    """One chip per selection, the chosen one marked — links on the list's own address."""
    base = site_url(resolved, LIST_PATH)
    return [{"value": value, "label": FILTER_LABELS[value], "on": value == chosen,
             "href": f"{base}?{urlencode({FILTER_PARAM: value})}"}
            for value in FILTERS]


def _row(ticket: dict, resolved: Any, labels: dict[str, str]) -> dict:
    """One list row: its id, its type's label, its state word and mark, when it last moved."""
    ticket_id = int(ticket.get("id") or 0)
    return {
        "id": ticket_id,
        "href": site_url(resolved, f"{LIST_PATH}/{ticket_id}"),
        "subject": str(ticket.get("subject") or ""),
        "type": labels.get(str(ticket.get("ticket_type") or ""),
                           str(ticket.get("ticket_type") or "")),
        "state": _state(ticket),
        "mark": _mark(ticket),
        "open": status_of(ticket) != "closed",
        "when": when(ticket.get("updated_at")),
    }


def list_view(resolved: Any, rows: list[dict], labels: dict[str, str], *, signed_in: bool,
              sign_in: str = "", refusal: str = "", blocked: bool = False,
              chosen: str = FILTER_WORKING) -> dict:
    """The list page's whole model — pure, so a test can pin it.

    *chosen* is the selection already normalised by :func:`chosen_filter`; the model answers the
    chips, and the empty state speaks for THAT selection — "no closed tickets" is not "no tickets".
    """
    rendered = [_row(ticket, resolved, labels) for ticket in rows if isinstance(ticket, dict)]
    return {
        "kind": "list",
        "blocked": bool(blocked),
        "signed_in": bool(signed_in),
        "sign_in_href": sign_in,
        "refusal": refusal,
        "rows": rendered,
        "empty": not rendered,
        "sentence": NOT_SERVED if blocked else FILTER_EMPTY[chosen],
        "signed_out_sentence": SIGNED_OUT,
        "signed_out_note": SIGNED_OUT_NOTE,
        "title": LIST_TITLE,
        "lead": LIST_LEAD,
        "note": LIST_NOTE,
        "filters": filter_options(resolved, chosen),
        "filter_label": FILTER_LABEL,
        "chosen": chosen,
        "open_href": site_url(resolved, NEW_PATH),
        "open_href_label": OPEN_NEW,
        "labels": {"ticket": TICKET_LABEL, "state": STATE_LABEL, "last": LAST_REPLY,
                   "type": i18n._("Type"), "subject": SUBJECT_LABEL},
    }


def form_view(resolved: Any, types: list[dict], *, signed_in: bool, sign_in: str = "",
              refusal: str = "", values: dict | None = None, blocked: bool = False,
              unavailable: bool = False, csrf_token: str = "", default_name: str = "",
              body_limit: int = 4000, withheld: list[dict] | tuple = (),
              linked_name: str = "") -> dict:
    """The new-ticket form's model: the type list with each type's help, and what was typed.

    The three extra fields are the ones the Discord modal asks — in-game name, when, and the server
    as a picker of THIS site's own servers — because both doors file one kind of ticket. The body's
    bound is the desk's own minus the room the composed summary takes, so what the form accepts is
    what the write stores.

    *linked_name* is the roster player's name when the viewer IS linked: the model then states the
    name as a FACT (``name_linked``) and the template draws no text input for it, while the value
    still travels to the write in a hidden field. Not linked, the field is the question it always
    was. A value already typed for this form wins over both, and ``default_name`` is the fallback.

    *withheld* is what the desk kept from this caller, and it is the reason the model carries TWO
    empties: ``no_types`` is an installation with nothing configured (a desk that is not set up),
    ``withheld_only`` is a desk whose only types are ones this visitor may not file (a table that is
    set up, for somebody else). One sentence cannot speak for both.
    """
    typed = values or {}
    linked = str(linked_name or "").strip()
    chosen = str(typed.get("ticket_type") or "")
    compose = _compose_module()
    servers = _server_names(resolved)
    chosen_server = str(typed.get("server") or "")
    entries = [{"id": str(entry.get("id") or ""), "label": str(entry.get("label") or ""),
                "help": str(entry.get("help") or ""),
                "on": str(entry.get("id") or "") == chosen}
               for entry in types if isinstance(entry, dict) and entry.get("id")]
    kept = [entry for entry in withheld or ()
            if isinstance(entry, dict) and entry.get("id")]
    if entries and not any(entry["on"] for entry in entries):
        # nothing chosen yet (the first render): the FIRST type is the checked one, so the browser
        # submits a type instead of an empty field
        entries[0]["on"] = True
    return {
        "kind": "form",
        "blocked": bool(blocked),
        "unavailable": bool(unavailable),
        "signed_in": bool(signed_in),
        "sign_in_href": sign_in,
        "refusal": refusal,
        "types": entries,
        "no_types": not entries and not kept,
        "withheld_only": not entries and bool(kept),
        "subject": str(typed.get("subject") or ""),
        "body": str(typed.get("body") or ""),
        "in_game_name": str(typed.get("in_game_name") or linked or default_name),
        "name_linked": bool(linked),
        "when": str(typed.get("when") or ""),
        "servers": [{"name": name, "on": name == chosen_server} for name in servers],
        "no_servers": not servers,
        "title": OPEN_NEW,
        "type_label": TYPE_LABEL,
        "type_hint": TYPE_HINT,
        "who_note": WHO_NOTE,
        "subject_label": SUBJECT_LABEL,
        "body_label": BODY_LABEL,
        "body_cap": compose.body_cap_for(body_limit, servers),
        "name_label": NAME_LABEL,
        "name_placeholder": NAME_PLACEHOLDER,
        "name_max": compose.NAME_MAX,
        "when_label": WHEN_LABEL,
        "when_placeholder": WHEN_PLACEHOLDER,
        "when_max": compose.WHEN_MAX,
        "server_label": SERVER_LABEL,
        "send_label": SEND_TICKET,
        "attach_label": ATTACH_LABEL,
        "file_field": FILE_FIELD,
        "next_what": NEXT_WHAT,
        "next_who": NEXT_WHO,
        "cancel_href": site_url(resolved, LIST_PATH),
        "all_label": ALL_TICKETS,
        "csrf_field": session.CSRF_FIELD,
        "csrf_token": csrf_token,
    }


def _is_image(mime: Any) -> bool:
    """Whether a stored mime is a picture — the ``<img>`` decision, taken on the mime ALONE.

    A parameter list is dropped first (``image/png; name=x``), so only the type and subtype decide,
    and a bare ``image`` with no subtype is not a picture: no browser renders it through ``<img>``.
    """
    return str(mime or "").split(";", 1)[0].strip().lower().startswith("image/")


def _attachment(entry: dict, resolved: Any, ticket_id: int, message_id: int,
                ordinal: int) -> dict:
    """One file of a message: its original name, a human size, and a download unless it is wiped.

    A wiped file keeps its NAME and its size and answers no href — there is nothing behind the link,
    and the sentence beside the row says why. The link names the ROW (this message, this place in its
    list), never a path.

    ``is_image`` is the only other fact the row carries: the same href, printed as a picture instead
    of a link, when the stored mime is an image.
    """
    wiped = bool(entry.get("wiped"))
    href = "" if wiped else site_url(resolved, FILES_PATH.format(
        ticket_id=ticket_id, message_id=message_id, ordinal=ordinal))
    return {
        "filename": str(entry.get("filename") or ""),
        "size": _size(entry.get("size_bytes")),
        "wiped": wiped,
        "wiped_note": WIPED_NOTE,
        "href": href,
        "is_image": _is_image(entry.get("mime")),
    }


def _message(row: dict, resolved: Any, ticket_id: int) -> dict:
    """One thread entry: its author, the door it came through, when, what it says, and its files."""
    message_id = int(row.get("id") or 0)
    files = [_attachment(entry, resolved, ticket_id, message_id, ordinal)
             for ordinal, entry in enumerate(row.get("attachments") or ())
             if isinstance(entry, dict)]
    return {
        "name": str(row.get("author_name") or ""),
        "staff": str(row.get("author_kind") or "") == "staff",
        "door": _door(row.get("source")),
        "when": when(row.get("created_at")),
        "body": str(row.get("body") or ""),
        "attachments": files,
    }


def record_view(resolved: Any, ticket: dict | None, messages: list[dict], labels: dict[str, str],
                *, frozen: bool = False, refusal: str = "", blocked: bool = False,
                unavailable: bool = False, csrf_token: str = "", signed_out: bool = False,
                sign_in: str = "") -> dict:
    """One ticket's page: its subject, its state, the thread, and the composer or the closure band.

    A reporter never receives a hidden row (``transcript.audience`` dropped them before this model was
    built), and the model filters again on its own: the difference between the two readers is
    structural, not a flag the template could get wrong.

    "Not found" has TWO shapes, and the difference is the visitor. A ticket this caller may not read
    keeps the not-found sentence. A visitor with NO identity is owed the sign-in door instead — the
    same ``signed_out_sentence`` + ``sign_in_href`` shape the list page answers for that case — because
    a page behind a sign-in is not a missing page.
    """
    if not ticket:
        return {
            "blocked": bool(blocked),
            "found": False,
            "draft": "",
            "subject": "",
            "unavailable": bool(unavailable),
            "refusal": refusal,
            "signed_out": bool(signed_out),
            "sign_in_href": sign_in,
            "signed_out_sentence": SIGNED_OUT,
            "signed_out_note": SIGNED_OUT_NOTE,
            "sentence": NOT_SERVED if blocked else (
                UNAVAILABLE if unavailable else NOT_FOUND),
            "list_href": site_url(resolved, LIST_PATH),
        }
    ticket_id = int(ticket.get("id") or 0)
    thread = [_message(row, resolved, ticket_id) for row in messages
              if isinstance(row, dict) and not row.get("hidden")]
    state = status_of(ticket)
    closed = state == "closed"
    wiped = sum(1 for message in thread for entry in message["attachments"] if entry["wiped"])
    # THE CLOSURE IS ONE OF TWO STATES, DECIDED HERE: the staff member's own sentence reaches the
    # reporter by DEFAULT, and a closure whose words were withheld carries the desk's sentence instead
    # (`resolution`, `note`). Exactly one of the two is non-empty, so no surface can print an empty
    # quotation, and the template never branches on a key that might be missing.
    resolution = "" if ticket.get("resolution_hidden") else str(ticket.get("resolution") or "")
    withheld = CLOSED_WITHOUT if closed and not resolution else ""
    return {
        "blocked": bool(blocked),
        "found": True,
        "draft": "",
        "unavailable": False,
        "frozen": bool(frozen),
        "refusal": refusal,
        "id": ticket_id,
        "subject": str(ticket.get("subject") or ""),
        "state": _state(ticket),
        "mark": _mark(ticket),
        "accepted": state == "accepted",
        "closed": closed,
        "open": not closed,
        # the head's chip is drawn while the ticket is NOT closed, and wears the accepted variant
        "chip": "tag ok" if state == "accepted" else "tag hot",
        "messages": thread,
        "count": len(thread),
        # the state in the PLUGIN's vocabulary, for the live region: the script compares this and
        # nothing else, so it must not be a translated word (`state` below is the one the reader sees)
        "state_of": state,
        "facts": {
            "type": labels.get(str(ticket.get("ticket_type") or ""),
                               str(ticket.get("ticket_type") or "")),
            "filed": when(ticket.get("opened_at")),
        },
        "acceptance": {
            "by": str(ticket.get("accepted_by") or ""),
            "when": when(ticket.get("accepted_at")),
            "label": ACCEPTED_LABEL,
        },
        "closure": {
            "by": str(ticket.get("closed_by") or ""),
            "verb": CLOSED_VERB,
            "when": when(ticket.get("closed_at")),
            "resolution": resolution,
            "note": withheld,
        },
        "files": {"wiped": wiped, "note": ATTACH_NOTE},
        "list_href": site_url(resolved, LIST_PATH),
        "new_href": site_url(resolved, NEW_PATH),
        "reply_href": site_url(resolved, f"{LIST_PATH}/{ticket_id}/reply"),
        # the live region's own address: the JSON target map that refreshes the thread in place
        "thread_href": site_url(resolved, THREAD_PATH.format(ticket_id=ticket_id)),
        "title": CONVERSATION,
        "facts_label": FACTS_LABEL,
        "filed_label": FILED_LABEL,
        "reply_label": REPLY_LABEL,
        "attach_label": ATTACH_LABEL,
        "download_label": DOWNLOAD,
        "file_field": FILE_FIELD,
        "closed_note": CLOSED_NOTE,
        "open_again_label": OPEN_NEW_AGAIN,
        "all_label": ALL_TICKETS,
        "csrf_field": session.CSRF_FIELD,
        "csrf_token": csrf_token,
    }


# --------------------------------------------------------------------------------- the reads

async def _labels(ctx: ActionContext) -> dict[str, str]:
    """The configured type labels, read through the action so no list is re-derived here."""
    return _type_labels(await read_action("ticket_types", ctx))


async def _types(ctx: ActionContext) -> list[dict]:
    """The type list this caller may FILE — each entry's id, label and help text — for the form."""
    return (await _offer(ctx))[0]


async def _offer(ctx: ActionContext) -> tuple[list[dict], list[dict]]:
    """The types this caller MAY file, and the ones the desk withheld from them.

    ONE read for both halves: the answer's ``types`` is the picker's list and its ``withheld`` is why
    that list can be empty on a desk that IS configured, so a form that read them separately could
    print "no ticket type is configured" over a table that holds one.
    """
    data = getattr(await read_action("ticket_types", ctx), "data", None) or {}
    offered = [entry for entry in data.get("types") or () if isinstance(entry, dict)]
    withheld = [entry for entry in data.get("withheld") or () if isinstance(entry, dict)]
    return offered, withheld


async def _list_rows(ctx: ActionContext, chosen: str) -> tuple[list[dict], bool]:
    """The reporter's own tickets of the CHOSEN SELECTION, newest activity first.

    ONE read for the whole selection: the desk takes several statuses at once, so the working list is
    a single call and no ticket can be dropped between two of them. A selection the model does not
    know never reaches here — :func:`chosen_filter` has already answered the default.
    """
    answer = await read_action("list_tickets", ctx, statuses=list(FILTER_STATUSES[chosen]),
                               mine=True, limit=LIST_LIMIT)
    if not getattr(answer, "success", False):
        return [], False
    rows = [row for row in (getattr(answer, "data", None) or {}).get("tickets") or ()
            if isinstance(row, dict)]
    rows.sort(key=lambda row: (str(row.get("updated_at") or ""), int(row.get("id") or 0)),
              reverse=True)
    return rows, True


async def _thread_read(ctx: ActionContext, ticket_id: int) -> dict | None:
    """ONE ticket's thread as THIS caller may read it — or ``None`` for a ticket they may not read.

    ONE CHAIN, for the page and for its live fragment. ``get_ticket`` is the read that admits the
    caller AND marks the ticket seen for them (``writes.mark_seen``: the marker the staff badge and
    the Support figure both read), so opening a thread clears the figure without a second writer. A
    CLOSED ticket then overlays its frozen snapshot through ``ticket_transcript`` — the read a settled
    thread renders from — exactly as the console's own page does it.

    Both reads filter through ``transcript.audience``, so a hidden staff note is absent from every
    answer this returns; the overlay only replaces the MESSAGES, never the filter.
    """
    answer = await read_action("get_ticket", ctx, ticket_id=ticket_id)
    data = getattr(answer, "data", None) or {}
    ticket = data.get("ticket") if getattr(answer, "success", False) else None
    if not isinstance(ticket, dict):
        return None
    messages = list(data.get("messages") or ())
    frozen = False
    if status_of(ticket) == "closed":
        archive = await read_action("ticket_transcript", ctx, ticket_id=ticket_id)
        archived = getattr(archive, "data", None) or {}
        if getattr(archive, "success", False) and archived.get("messages"):
            messages = list(archived.get("messages") or ())
            frozen = bool(archived.get("frozen"))
        if isinstance(archived.get("ticket"), dict):
            ticket = archived["ticket"]
    return {"ticket": ticket, "messages": messages, "frozen": frozen}


def _ticket_number(ticket_id: Any) -> int | None:
    """*ticket_id* as the desk's own integer, or ``None`` for a segment that is not one."""
    try:
        return int(ticket_id)
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------- the menu's own figure

async def support_badge(request: Request, site: Any) -> int:
    """How many of THIS caller's tickets hold an answer they have not read — the Support figure.

    ONE read (``ticket_unread_mine``), and the desk's own seen marker decides: the very marker the
    staff badge uses, so opening a ticket on any surface clears both. Nothing is computed here — no
    "seen" second opinion, no list to de-duplicate — because the read already answers one number over
    the reporter's own rows.

    ``0`` is every shape that is not a figure: no identity, a desk this site does not serve, no pool,
    an unavailable read. A menu number must never be the reason a page fails, and "nothing waiting"
    is what the shell draws for all of them (no badge at all).
    """
    resolved = resolve_site(request, site)
    if not _served(resolved) or site_pages.pool() is None:
        return 0
    ctx = _context(request)
    if ctx is None:
        return 0
    answer = await read_action("ticket_unread_mine", ctx)
    if not getattr(answer, "success", False):
        return 0
    try:
        return max(0, int((getattr(answer, "data", None) or {}).get("count") or 0))
    except (TypeError, ValueError):
        return 0


async def nav_badges(request: Request, site: Any) -> dict[str, int]:
    """The Support menu entry's figure for the shell's hook (``site_pages.nav_badge``).

    ``{}`` when nothing is waiting, so the entry renders exactly as it did before the figure existed:
    a ``0`` beside a menu entry is noise, not information.
    """
    count = await support_badge(request, site)
    return {NAV_ID: count} if count > 0 else {}


def unread_route(router: APIRouter, site: Any) -> str:
    """Serve the Support figure ALONE, at the list's path plus ``/unread`` — ``{"count": n}``.

    ONE READ, THE PAGE'S OWN: the answer is :func:`support_badge`, which is what :func:`nav_badges`
    and the record page's correction both use, so the live figure and the rendered badge cannot
    disagree about what "unread" means.

    AUTHORISATION IS THE PAGE'S: ``public`` on this router, and the caller proves itself — the figure
    is ``ticket_unread_mine`` over the identity's own rows, resolved by this request. A visitor with
    no identity (or a desk this site does not serve) answers ``0``, which is exactly the state the
    page renders for them: no badge at all.

    NOT CACHEABLE: :data:`LIVE_HEADERS` — ``Cache-Control: no-store`` and ``Vary: Cookie``, because
    the figure belongs to the caller and no cache may hand one visitor's answer to another.

    It is registered from :func:`add_route`, one step BEFORE the id route, or ``unread`` would be
    read as a ticket id and answer the not-found page.
    """
    path = site_url(site, UNREAD_PATH)

    async def site_ticket_unread(request: Request) -> Response:
        count = await support_badge(request, resolve_site(request, site))
        return JSONResponse({"count": count}, headers=dict(LIVE_HEADERS))

    router.add_api_route(path, site_ticket_unread, methods=["GET"],
                         name=f"site-ticket-unread-{site.key}")
    return path


# ---------------------------------------------------------------------------------- the routes

def add_route(router: APIRouter, site: Any) -> str:
    """Serve the reporter's own ticket list at *site*'s ``tickets`` address.

    The menu figure's own address is registered HERE, first: the id route answers
    ``/tickets/{ticket_id}``, so ``/tickets/unread`` must already own its path when that one lands.
    """
    path = site_url(site, LIST_PATH)

    async def site_tickets(request: Request) -> HTMLResponse:
        resolved = resolve_site(request, site)
        chosen = chosen_filter(request.query_params.get(FILTER_PARAM))
        if not _served(resolved):
            return render_site_page(request, site, LIST_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, status_code=404,
                                    model=list_view(resolved, [], {}, signed_in=False,
                                                    blocked=True, chosen=chosen))
        ctx = _context(request)
        if ctx is None:
            return render_site_page(request, site, LIST_TEMPLATE, active=NAV_ID,
                                    resolved=resolved,
                                    model=list_view(resolved, [], {}, signed_in=False,
                                                    sign_in=_sign_in(resolved, request),
                                                    chosen=chosen))
        rows, answered = await _list_rows(ctx, chosen)
        model = list_view(resolved, rows, await _labels(ctx), signed_in=True, chosen=chosen)
        if not answered:
            model["sentence"] = UNAVAILABLE
            model["empty"] = True
        return render_site_page(request, site, LIST_TEMPLATE, active=NAV_ID, resolved=resolved,
                                model=model)

    router.add_api_route(path, site_tickets, methods=["GET"], response_class=HTMLResponse,
                         name=f"site-tickets-{site.key}")
    unread_route(router, site)
    return path


def new_route(router: APIRouter, site: Any) -> str:
    """Serve the new-ticket form and its submit, at the list's path plus ``/new``.

    TWO routes on one address, and that is deliberate: the CSRF guard runs on the POST and must not run
    on the GET (a read carries no token, and a dependency declared on a route runs for every method it
    answers). The submit's guard is :func:`_signed_in_token` — the identity first, the token second —
    because a ticket is written in the reporter's name, where a squadron application only files one
    under the applicant's own name; a visitor who is not signed in is owed the door, not a 403.

    A signed-out visitor gets the PAGE and its door, never a redirect: the sentence and the aside
    stay, so it does not read as a refusal. A signed-out SUBMIT answers the door with a 303 and writes
    nothing.
    """
    path = site_url(site, NEW_PATH)

    async def site_ticket_new(request: Request) -> Response:
        resolved = resolve_site(request, site)
        if not _served(resolved):
            return render_site_page(request, site, LIST_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, status_code=404,
                                    model=list_view(resolved, [], {}, signed_in=False,
                                                    blocked=True))
        ctx = _context(request)
        if ctx is None:
            return render_site_page(request, site, LIST_TEMPLATE, active=NAV_ID,
                                    resolved=resolved,
                                    model=list_view(resolved, [], {}, signed_in=False,
                                                    sign_in=_sign_in(resolved, request)))
        offered, withheld = await _offer(ctx)
        linked = await _linked_player(ctx)
        return render_site_page(request, site, LIST_TEMPLATE, active=NAV_ID, resolved=resolved,
                                model=form_view(resolved, offered, withheld=withheld,
                                                signed_in=True,
                                                default_name=_reporter_name(ctx),
                                                linked_name=(linked or {}).get("name", ""),
                                                body_limit=_body_limit(),
                                                csrf_token=session.get_csrf_token(request)))

    async def site_ticket_create(request: Request,
                                 _: None = Depends(_signed_in_token)) -> Response:
        resolved = resolve_site(request, site)
        if not _served(resolved):
            return render_site_page(request, site, LIST_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, status_code=404,
                                    model=list_view(resolved, [], {}, signed_in=False,
                                                    blocked=True))
        ctx = _context(request)
        if ctx is None:
            # the door, and nothing written. 303, so the browser turns the submit into the GET the
            # door expects instead of re-posting to it.
            return RedirectResponse(_sign_in(resolved, request), status_code=303)
        if _declares_too_much(request):
            # refused on the DECLARED length, before a byte of the multipart is parsed or spooled
            offered, withheld = await _offer(ctx)
            linked = await _linked_player(ctx)
            return render_site_page(request, site, LIST_TEMPLATE, active=NAV_ID, resolved=resolved,
                                    status_code=413,
                                    model=form_view(resolved, offered, withheld=withheld,
                                                    signed_in=True,
                                                    refusal=i18n.translate(request, TOO_LARGE),
                                                    default_name=_reporter_name(ctx),
                                                    linked_name=(linked or {}).get("name", ""),
                                                    body_limit=_body_limit(),
                                                    csrf_token=session.get_csrf_token(request)))
        form = await request.form()
        uploads = _uploads(form)
        values = {"ticket_type": str(form.get("ticket_type") or ""),
                  "subject": str(form.get("subject") or ""),
                  "body": str(form.get("body") or ""),
                  "in_game_name": str(form.get("in_game_name") or ""),
                  "when": str(form.get("when") or ""),
                  "server": str(form.get("server") or "")}
        # a server this site does not carry is not an error: the summary simply names none
        servers = _server_names(resolved)
        server = values["server"] if values["server"] in servers else ""
        composed = _compose_module().compose_body(
            values["body"],
            values["in_game_name"].strip() or _reporter_name(ctx),
            values["when"].strip() or WHEN_DEFAULT,
            server)
        scope_token, site_key = _binding(request, resolved)
        result = await call_action("open_ticket", ctx, ticket_type=str(values["ticket_type"]),
                                   subject=str(values["subject"]), body=composed,
                                   scope_token=scope_token, site_key=site_key,
                                   server_name=server or None,
                                   uploads=uploads)
        data = getattr(result, "data", None) or {}
        if getattr(result, "success", False) and data.get("ticket_id"):
            return RedirectResponse(site_url(resolved, f"{LIST_PATH}/{int(data['ticket_id'])}"),
                                    status_code=303)
        log.warning("tickets: the new-ticket submit was not filed — success=%r code=%r message=%r "
                    "data=%r ticket_type=%r subject_len=%r body_len=%r uploads=%r",
                    getattr(result, "success", None), getattr(result, "code", None),
                    getattr(result, "message", None), getattr(result, "data", None),
                    values["ticket_type"], len(values["subject"]), len(values["body"]),
                    [getattr(upload, "filename", None) for upload in uploads])
        offered, withheld = await _offer(ctx)
        linked = await _linked_player(ctx)
        return render_site_page(request, site, LIST_TEMPLATE, active=NAV_ID, resolved=resolved,
                                model=form_view(resolved, offered, withheld=withheld,
                                                signed_in=True,
                                                refusal=str(getattr(result, "message", "") or ""),
                                                values=values, default_name=_reporter_name(ctx),
                                                linked_name=(linked or {}).get("name", ""),
                                                body_limit=_body_limit(),
                                                csrf_token=session.get_csrf_token(request)))

    router.add_api_route(path, site_ticket_new, methods=["GET"], response_class=HTMLResponse,
                         name=f"site-ticket-new-{site.key}")
    router.add_api_route(path, site_ticket_create, methods=["POST"],
                         response_class=HTMLResponse, name=f"site-ticket-create-{site.key}")
    return path


def detail_route(router: APIRouter, site: Any) -> str:
    """Serve one ticket's thread at the list's path plus its id.

    The segment is taken as TEXT and converted by the action: a typed integer parameter would make a
    non-numeric segment the framework's 422 instead of this page's not-found answer, and every address
    the site declares must answer as a page. A ticket that is not the caller's answers the same
    sentence a missing id does, so an id cannot be probed.
    """
    path = site_url(site, RECORD_PATH)

    async def site_ticket(request: Request, ticket_id: str) -> HTMLResponse:
        resolved = resolve_site(request, site)
        if not _served(resolved):
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, status_code=404,
                                    model=record_view(resolved, None, [], {}, blocked=True))
        ctx = _context(request)
        if ctx is None:
            # A VISITOR WITH NO IDENTITY IS OWED THE DOOR, not the not-found sentence: the page it
            # asked for is behind a sign-in, not missing. The identity is asked FIRST, so the
            # signed-in caller below keeps every answer it had — including the not-found one for a
            # ticket that is somebody else's.
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved,
                                    model=record_view(resolved, None, [], {},
                                                      signed_out=True,
                                                      sign_in=_sign_in(resolved, request)))
        if site_pages.pool() is None:
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved,
                                    model=record_view(resolved, None, [], {}, unavailable=True))
        key = _ticket_number(ticket_id)
        if key is None:
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, status_code=404,
                                    model=record_view(resolved, None, [], {}))
        thread = await _thread_read(ctx, key)
        if thread is None:
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, status_code=404,
                                    model=record_view(resolved, None, [], {}))
        # THE READ ABOVE IS WHAT MARKS THIS TICKET SEEN, so the menu's figure is corrected HERE: the
        # one the router computed on the way in still counts the answer this page is about to show.
        site_pages.set_nav_badge(request, NAV_ID, await support_badge(request, resolved))
        return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID, resolved=resolved,
                                model=record_view(resolved, thread["ticket"],
                                                  thread["messages"],
                                                  await _labels(ctx),
                                                  frozen=thread["frozen"],
                                                  csrf_token=session.get_csrf_token(request)))

    router.add_api_route(path, site_ticket, methods=["GET"], response_class=HTMLResponse,
                         name=f"site-ticket-{site.key}")
    return path


def thread_route(router: APIRouter, site: Any) -> str:
    """Serve ONE thread's live fragment, at the thread's path plus ``/thread``.

    THE WIRE IS THE CONSOLE'S. The answer is ``{"targets": {"<element id>": "<html>"}, "state": …}`` —
    the same target map the console's live refresh sends (``pages/live``) — so the client does what the
    console's pages already do: write each target's markup into the element of that id. What it is NOT
    is a second streaming mechanism: no socket, no event stream, no long-lived connection per visitor.

    THE MARKUP IS THE PAGE'S, not a copy of it. The thread and its count are the partials the record
    template includes (:data:`THREAD_TEMPLATE`, :data:`COUNT_TEMPLATE`), rendered from the SAME model
    builder (:func:`record_view`) over the SAME read chain the page uses (:func:`_thread_read`), whose
    audience filter is what hides a staff note. One filter, one serialisation: a note absent from the
    page is absent from every answer this route can give, and a change to the thread's markup reaches
    both at once.

    NO COMPOSER, EVER. The region is the messages and the count; the reply form is outside it, so a
    refresh cannot touch a draft somebody is typing — proven at the payload level, not by inspecting
    the script.

    A SETTLED ANSWER CARRIES THE CLOSED PAGE's MARKUP beside the thread: the closure band
    (:data:`BAND_TARGET`) and the slot the composer occupies (:data:`COMPOSE_TARGET`), from the same
    partials the record template includes. Nothing extra is sent for an open ticket, so a thread that
    is still moving is refreshed by exactly what it always was.

    ``state`` is the ticket's word in the plugin's own vocabulary, which is what lets the browser stop
    asking: a closed ticket answers ``"closed"``, and the page never starts asking about one that was
    already settled when it loaded (the template prints the state in the region).

    A caller with no identity, no desk on this site, a ticket that is not theirs and an id that is not
    a number each answer ``404`` with no targets — the site's own not-found shape, as a machine-facing
    body, because an ``EventSource``-less poll has no page to read.
    """
    path = site_url(site, THREAD_PATH)

    def _missing() -> Response:
        return JSONResponse({}, status_code=404, headers={"Cache-Control": "no-store"})

    async def site_ticket_thread(request: Request, ticket_id: str) -> Response:
        resolved = resolve_site(request, site)
        if not _served(resolved):
            return _missing()
        ctx = _context(request)
        if ctx is None:
            return _missing()
        key = _ticket_number(ticket_id)
        if key is None:
            return _missing()
        thread = await _thread_read(ctx, key)
        if thread is None:
            return _missing()
        model = record_view(resolved, thread["ticket"], thread["messages"],
                            await _labels(ctx), frozen=thread["frozen"])
        environment = site_pages.render_environment(request, resolved)
        targets = {
            THREAD_TARGET: environment.get_template(THREAD_TEMPLATE).render(model=model),
            COUNT_TARGET: environment.get_template(COUNT_TEMPLATE).render(model=model),
        }
        if model["closed"]:
            # THE SETTLED ANSWER IS THE CLOSED PAGE'S OWN MARKUP: the band the page would draw and the
            # slot the composer occupies, both from the partials those two elements are drawn from. A
            # close that landed since the last tick therefore arrives as band + swap, and the reply
            # form — which lives only in the slot's OPEN render — goes with it.
            targets[BAND_TARGET] = environment.get_template(BAND_TEMPLATE).render(model=model)
            targets[COMPOSE_TARGET] = environment.get_template(COMPOSE_TEMPLATE).render(model=model)
        return JSONResponse({"targets": targets, "state": model["state_of"]},
                            headers={"Cache-Control": "no-store"})

    router.add_api_route(path, site_ticket_thread, methods=["GET"],
                         name=f"site-ticket-thread-{site.key}")
    return path


def reply_route(router: APIRouter, site: Any) -> str:
    """Append one reply to the caller's own ticket, at the thread's path plus ``/reply``.

    The composer is never drawn on a closed ticket, and the action refuses one anyway (a ticket that
    closed between the render and the submit is a typed refusal, not a write). ``hidden`` is not a
    field of this form: a staff note is a console act, and a channel has no half-audience to hide it
    from — nothing typed on this surface can ever become one.
    """
    path = site_url(site, REPLY_PATH)

    async def site_ticket_reply(request: Request, ticket_id: str,
                                _: None = Depends(_signed_in_token)) -> Response:
        resolved = resolve_site(request, site)
        if not _served(resolved):
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, status_code=404,
                                    model=record_view(resolved, None, [], {}, blocked=True))
        ctx = _context(request)
        if ctx is None:
            return RedirectResponse(_sign_in(resolved, request), status_code=303)
        try:
            key = int(ticket_id)
        except (TypeError, ValueError):
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, status_code=404,
                                    model=record_view(resolved, None, [], {}))
        if _declares_too_much(request):
            # the DECLARED length is refused before the multipart is parsed; the thread is re-read so
            # the page the visitor lands on is the one they replied on
            thread = await _thread_read(ctx, key) or {"ticket": None, "messages": [], "frozen": False}
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, status_code=413,
                                    model=record_view(resolved, thread["ticket"],
                                                      thread["messages"],
                                                      await _labels(ctx),
                                                      frozen=thread["frozen"],
                                                      refusal=i18n.translate(request, TOO_LARGE),
                                                      csrf_token=session.get_csrf_token(request)))
        form = await request.form()
        body = str(form.get("body") or "")
        uploads = _uploads(form)
        result = await call_action("post_ticket_reply", ctx, ticket_id=key, body=body,
                                   uploads=uploads)
        if getattr(result, "success", False):
            return RedirectResponse(site_url(resolved, f"{LIST_PATH}/{key}"), status_code=303)
        # the refusal is the page's own answer: the thread is re-read and the composer keeps what was
        # typed, so a body that was too long is not silently thrown away
        thread = await _thread_read(ctx, key) or {"ticket": None, "messages": [], "frozen": False}
        model = record_view(resolved, thread["ticket"], thread["messages"],
                            await _labels(ctx), frozen=thread["frozen"],
                            refusal=str(getattr(result, "message", "") or ""),
                            csrf_token=session.get_csrf_token(request))
        if model.get("found"):
            model["draft"] = body
        return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID, resolved=resolved,
                                model=model)

    router.add_api_route(path, site_ticket_reply, methods=["POST"], response_class=HTMLResponse,
                         name=f"site-ticket-reply-{site.key}")
    return path


def _message_ids(messages: Any) -> set[int]:
    """The ids of the transcript rows a caller was ANSWERED with — the audience the page may name."""
    found: set[int] = set()
    for row in messages or ():
        if isinstance(row, dict):
            try:
                found.add(int(row.get("id") or 0))
            except (TypeError, ValueError):
                continue
    return found


async def _file_rows(ctx: ActionContext, ticket_id: int) -> list[dict]:
    """A ticket's file rows — through the plugin's own reader, the download's only path source."""
    from psycopg.rows import dict_row

    from plugins.tickets import reads as ticket_reads

    pool = getattr(ctx, "read_pool", None)
    if pool is None:
        return []
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            return [dict(row) for row in await ticket_reads.attachments(cur, ticket_id)]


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


def _ticket_file(ticket: Any, ticket_id: int, message_id: int, ordinal: int,
                 *, closed: bool = False) -> tuple[Any, Any]:
    """``(path, filename)`` of ONE stored file, or ``(None, None)`` when there is nothing to serve.

    The stored name comes from the ticket's own row and :func:`plugins.tickets.files.absolute` is what
    refuses one that could leave the store, so no request value reaches the filesystem.

    A CLOSED ticket's row that carries no ``wiped_at`` is refused like a wiped one: the close's
    promise is that its files are gone, and a row the wipe never reached must not be served on the
    strength of the row alone.
    """
    from plugins.tickets import files as ticket_files
    from plugins.tickets import types as ticket_types

    config = ticket_types.plugin_config()
    rows = [row for row in ticket
            if int(row.get("message_id") or 0) == message_id]
    if ordinal >= len(rows):
        return None, None
    row = rows[ordinal]
    if row.get("wiped_at"):
        return None, None
    if closed:
        _warn_unstamped(ticket_id)
        return None, None
    path = ticket_files.absolute(ticket_files.root(config), ticket_id, row.get("stored_name"))
    if path is None or not path.is_file():
        return None, None
    return path, row.get("filename")


def files_route(router: APIRouter, site: Any) -> str:
    """Serve ONE stored file of a thread, at ``/tickets/<id>/files/<message_id>/<ordinal>``.

    The address names a ROW — the message and the file's place in that message's list — so the route
    reads the ticket through the SAME transcript every other surface reads (the reporter's own gate,
    and the same answer a missing id earns), and only then the ticket's file rows. The name the
    browser saves is the ORIGINAL one, taken from the row through the shared sanitiser: it is never
    interpolated into the header. A wiped file answers the site's not-found page, because there are no
    bytes behind it — and so does a file of a CLOSED ticket whose row was never stamped, which is a
    state the close path cannot produce and is logged once when it appears.
    """
    path = site_url(site, FILES_PATH)

    async def site_ticket_file(request: Request, ticket_id: str, message_id: str,
                               ordinal: str) -> Response:
        resolved = resolve_site(request, site)
        if not _served(resolved):
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, status_code=404,
                                    model=record_view(resolved, None, [], {}, blocked=True))

        def _missing() -> Response:
            return render_site_page(request, site, RECORD_TEMPLATE, active=NAV_ID,
                                    resolved=resolved, status_code=404,
                                    model=record_view(resolved, None, [], {}))

        ctx = _context(request)
        if ctx is None:
            return _missing()
        try:
            key, message, place = int(ticket_id), int(message_id), int(ordinal)
        except (TypeError, ValueError):
            return _missing()
        if place < 0:
            return _missing()
        answer = await read_action("ticket_transcript", ctx, ticket_id=key)
        if not getattr(answer, "success", False):
            return _missing()
        # THE ADDRESS NAMES A ROW OF THE CALLER'S OWN AUDIENCE: the id must be one the plugin
        # answered with, so a hidden staff note's message (an id a reporter can probe) is the page's
        # not-found — decided HERE, before any file row is named or any path is resolved.
        audience = getattr(answer, "data", None) or {}
        if message not in _message_ids(audience.get("messages")):
            return _missing()
        stored, filename = _ticket_file(await _file_rows(ctx, key), key, message, place,
                                        closed=bool(audience.get("frozen")))
        if stored is None:
            return _missing()
        return FileResponse(stored, media_type="application/octet-stream",
                            headers={"Content-Disposition": content_disposition(filename)})

    router.add_api_route(path, site_ticket_file, methods=["GET"],
                         name=f"site-ticket-file-{site.key}")
    return path
