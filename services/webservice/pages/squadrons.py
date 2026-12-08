"""The Squadrons page: the squadron list and the one add/edit form behind it.

Two surfaces and one seam. ``/squads`` renders the list through the console's ONE table
component (``_table.html`` with its rows in ``_table_rows.html``), and ``/squads/new`` /
``/squads/<id>/edit`` render the SAME form template — the edit route prefills it, the new route
does not. Every read is a ``userstats`` action — ``list_squadrons`` for the table and
``list_squadron_members`` for the roster — and every write is one of the plugin's squadron actions,
called by name; the page holds no statement of its own.

THE ROSTER READ. The form needs the squadron's roster for its members list, its remove controls and
its two commander selects. :func:`read_roster` reads it through the ``list_squadron_members`` action,
so the read carries the same capability gate as every other squadron read. A failed read answers an
empty roster, so the form still renders and the commander selects still refuse a ucid that is not a
member.

NO CONTROL OF ITS OWN. The list's Add is the table card's ``card_action``, each row's Edit and
Delete are the shared glyph strip (``_strip.html``), and Delete goes through the console's
confirmation page (``confirm.html``) with the name typed. A roster row's remove control opens that
SAME confirmation page; a member holding a command post must be named there before the removal
runs. The form draws the console's field markup (``.cfg-field`` / ``.cfg-input``) and nothing else —
this page adds no stylesheet rule.

Two capabilities: ``squadrons.view`` opens the list and every form page, ``squadrons.write`` owns
the Add control and every row control. A caller holding only the view capability gets the table and
no control, so the controls are an EMPTY map and the component draws no column at all.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from core.actions import action_available, call_action, read_action

from .. import i18n, mount, permissions, readmodels, session
from ..auth import safe_avatar_url
from ..notices import store_notice
from ..readmodels import serverconfig as server_config
from ..registry import NavItem
from . import actions as actions_page
from . import dashboard as dashboard_page
from .player_detail import PLAYER_PATH

__all__ = [
    "OWNER", "SQUADRONS_PATH", "SQUADRONS_NEW_PATH", "SQUADRONS_SAVE_PATH", "SQUADRONS_EDIT_PATH",
    "SQUADRONS_UPDATE_PATH", "SQUADRONS_DELETE_PATH", "SQUADRONS_DELETE_RUN_PATH",
    "SQUADRONS_MEMBER_ADD_PATH", "SQUADRONS_MEMBER_REMOVE_PATH",
    "SQUADRONS_MEMBER_REMOVE_RUN_PATH",
    "SQUADRONS_TEMPLATE", "FORM_TEMPLATE", "CONFIRM_TEMPLATE", "TABLE",
    "CAPABILITY_VIEW", "CAPABILITY_WRITE", "VIEW_ROLES", "WRITE_ROLES",
    "LIST_ACTION", "LIST_MEMBERS_ACTION", "CREATE_ACTION", "UPDATE_ACTION", "DELETE_ACTION",
    "ADD_MEMBER_ACTION",
    "REMOVE_MEMBER_ACTION", "COMMANDER_ACTION", "CLEAR_ACTION", "ACTIONS",
    "NAV_LABEL", "TITLE", "LEAD", "SquadronRow", "squadron_rows", "row_controls", "read_roster",
    "declare", "capabilities", "nav_items", "add_routes", "page_context", "form_context",
]

#: the registrar owner of these paths
OWNER = "squadrons"

#: the table this page renders — the name the shared table component branches on and the key of the
#: page-only column set (``readmodels.views.PAGE_COLUMNS``)
TABLE = "squadrons"

#: The page's addresses. ``/squads`` and not ``/squadrons``: the legacy REST API
#: (``plugins/restapi``) registers ``GET /squadrons`` at its default root prefix, and a page route is
#: mounted LOW priority, so a peer's normal route wins a shared path. While the console sat at ``/``
#: — no public site enabled — ``/squadrons`` therefore reached the API's auth dependency and a
#: signed-in browser was refused with the console's own "Access denied" page. ``/squads`` is the same
#: word the public site's squadron list uses; the two never share a mount. The class is pinned by the
#: census in ``tests/test_webui_nav.py``.
SQUADRONS_PATH = "/squads"
SQUADRONS_NEW_PATH = "/squads/new"
SQUADRONS_SAVE_PATH = "/squads/save"
SQUADRONS_EDIT_PATH = "/squads/{squadron_id}/edit"
SQUADRONS_UPDATE_PATH = "/squads/{squadron_id}/save"
SQUADRONS_DELETE_PATH = "/squads/{squadron_id}/delete"
SQUADRONS_DELETE_RUN_PATH = "/squads/{squadron_id}/delete/run"
SQUADRONS_MEMBER_ADD_PATH = "/squads/{squadron_id}/members/add"
#: the roster row's remove control OPENS the confirmation here
SQUADRONS_MEMBER_REMOVE_PATH = "/squads/{squadron_id}/members/remove"
#: the confirmation's own button runs the removal here
SQUADRONS_MEMBER_REMOVE_RUN_PATH = "/squads/{squadron_id}/members/remove/run"

SQUADRONS_TEMPLATE = "squadrons.html"
FORM_TEMPLATE = "squadron_form.html"
CONFIRM_TEMPLATE = "confirm.html"

# ── the capabilities ──────────────────────────────────────────────────────
CAPABILITY_VIEW = "squadrons.view"
CAPABILITY_WRITE = "squadrons.write"

VIEW_ROLES: tuple[str, ...] = ("Admin", "DCS Admin")
WRITE_ROLES: tuple[str, ...] = ("Admin", "DCS Admin")

# ── the actions ───────────────────────────────────────────────────────────
LIST_ACTION = "list_squadrons"
LIST_MEMBERS_ACTION = "list_squadron_members"
CREATE_ACTION = "create_squadron"
UPDATE_ACTION = "update_squadron"
DELETE_ACTION = "delete_squadron"
ADD_MEMBER_ACTION = "add_squadron_member"
REMOVE_MEMBER_ACTION = "remove_squadron_member"
COMMANDER_ACTION = "assign_squadron_commander"
CLEAR_ACTION = "clear_squadron_post"

#: every action this page calls; the write controls are drawn only when all of them are registered
ACTIONS: tuple[str, ...] = (LIST_ACTION, LIST_MEMBERS_ACTION, CREATE_ACTION, UPDATE_ACTION,
                            DELETE_ACTION, ADD_MEMBER_ACTION, REMOVE_MEMBER_ACTION,
                            COMMANDER_ACTION, CLEAR_ACTION)

#: the form's own field names
NAME_FIELD = "name"
DESCRIPTION_FIELD = "description"
IMAGE_FIELD = "image_url"
ROLE_FIELD = "role_id"
CHANNEL_FIELD = "channel_id"
LOCKED_FIELD = "locked"
CO_FIELD = "co_ucid"
XO_FIELD = "xo_ucid"
MEMBER_FIELD = "ucid"
#: the picker's tick also names the player, so a refusal can be reported by name; one value per
#: ticked row, in the same order as the ``ucid`` values.
MEMBER_NAME_FIELD = "member_name"
ID_FIELD = "squadron_id"

RANK_CO = "CO"
RANK_XO = "XO"

# ── the copy ──────────────────────────────────────────────────────────────
NAV_LABEL = i18n._("Squadrons")
TITLE = i18n._("Squadrons")
LEAD = i18n._("Every squadron, its members and its two command posts.")

TABLE_HEADING = i18n._("Squadrons")
LOCKED_WORD = i18n._("locked")
OPEN_WORD = i18n._("open")

NEW_TITLE = i18n._("New squadron")
EDIT_TITLE = i18n._("Edit squadron")
FORM_LEAD = i18n._("The squadron's own details, its roster and its two command posts.")
ADD_LABEL = i18n._("Add squadron")
ADD_TITLE = i18n._("Create a squadron")
EDIT_LABEL = i18n._("Edit")
EDIT_CONTROL_TITLE = i18n._("Edit this squadron")
DELETE_LABEL = i18n._("Delete")
DELETE_TITLE = i18n._("Delete this squadron")

MEMBERS_HEADING = i18n._("Members")
MEMBERS_LEAD = i18n._("The roster, and the search box that adds players to it.")
NO_MEMBERS = i18n._("No player is on this squadron's roster yet.")
ADD_MEMBER_LABEL = i18n._("Add a member")
ADD_MEMBER_PLACEHOLDER = i18n._("name or UCID")
#: the picker's search box and its panel's one sentence; the roster filter's own accessible name.
SEARCH_LABEL = i18n._("Search players")
FILTER_LABEL = i18n._("Filter")
FILTER_HINT = ADD_MEMBER_PLACEHOLDER    # the roster's filter says what it filters on: name or UCID
NO_MATCH = i18n._("No player matches this search.")
REMOVE_MEMBER_LABEL = i18n._("Remove")
REMOVE_MEMBER_TITLE = i18n._("Remove this member from the roster")

NAME_LABEL = i18n._("Name")
DESCRIPTION_LABEL = i18n._("Description")
IMAGE_LABEL = i18n._("Image URL")
ROLE_LABEL = i18n._("Discord role")
CHANNEL_LABEL = i18n._("Discord channel")
LOCKED_LABEL = i18n._("Locked")
CO_LABEL = i18n._("CO")
XO_LABEL = i18n._("XO")
NO_COMMANDER = i18n._("none")
SAVE_LABEL = i18n._("Save")
CANCEL_LABEL = i18n._("Cancel")

DELETE_HEADING = i18n._("Delete squadron {name}?")
DELETE_DETAIL = i18n._("The squadron, its roster and its applications are removed, and the bot log "
                       "records the removal and your name.")
DELETE_GO = i18n._("Delete")
DELETE_GO_TITLE = i18n._("Delete the squadron")
CONFIRM_TAG = i18n._("confirm")
CONFIRM_NAME_LABEL = i18n._("Type the name to confirm")
CONFIRM_NAME_HELP = i18n._("The deletion is refused unless this matches the squadron's name exactly.")

MEMBER_REMOVE_HEADING = i18n._("Remove {name} from the squadron?")
MEMBER_REMOVE_DETAIL = i18n._("The player leaves the roster, and the bot log records the removal and "
                              "your name.")
MEMBER_REMOVE_POST_WARNING = i18n._("This member holds the {rank} post. The removal clears it, and "
                                    "the squadron has no {rank} until another is assigned.")
MEMBER_REMOVE_NAME_HELP = i18n._("The removal is refused unless this matches the player's name "
                                 "exactly.")
MEMBER_REMOVE_GO = i18n._("Remove")
MEMBER_REMOVE_GO_TITLE = i18n._("Remove this member from the roster")

#: the session key of the pending roster removals: one record per (squadron, ucid), written where the
#: confirmation is rendered and spent where its button runs. It carries what the ROSTER READ resolved
#: — the member's name and whether they hold a post — so the run route never trusts a posted value.
MEMBER_CONFIRM_KEY = "_squadron_member_confirms"

NO_SQUADRONS = i18n._("No squadron exists yet.")
READ_ONLY = i18n._("The squadron actions are not available in this process, so this page is "
                   "read-only.")
NAME_REQUIRED = i18n._("A squadron name is required.")
NOT_A_MEMBER = i18n._("Not done (that player is not on this squadron's roster).")
UNKNOWN_SQUADRON = i18n._("That squadron was not found.")


def _declare_capabilities() -> None:
    """Declare the page's two capabilities, idempotently."""
    permissions.declare_capability(CAPABILITY_VIEW, VIEW_ROLES)
    permissions.declare_capability(CAPABILITY_WRITE, WRITE_ROLES)


def _allowed(request: Request, capability: str) -> bool:
    """Whether this request holds *capability* — the same predicate the gate reads."""
    return permissions.allows(capability, permissions.role_names_for(request),
                              manager=permissions.manages_console(request))


def _ready(qualname: str) -> bool:
    """Whether *qualname* is registered in this process."""
    return action_available(qualname)


def _text(value: Any) -> str:
    """A form value as text (``None`` -> ``\"\"``)."""
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _id(value: Any) -> int | None:
    """An integer identity, or ``None`` — a value that is not one is no value at all."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _sentence(msgid: str, **params: Any) -> dict:
    """A per-request sentence record the templates render through ``say``."""
    return {"msgid": msgid, "params": params}


def _path_id(request: Request) -> int | None:
    """The squadron id this request names in its path."""
    return _id(request.path_params.get("squadron_id"))


def _typed_name_matches(typed: str, canonical: str) -> bool:
    """Whether a typed confirmation names *canonical*: surrounding space stripped, case-folded."""
    return typed.strip().casefold() == canonical.strip().casefold()


def _member_confirms(request: Request) -> dict:
    """The pending roster confirmations of this session, as a plain dict. Never raises."""
    try:
        stored = request.session.get(MEMBER_CONFIRM_KEY)
    except (AssertionError, KeyError):       # no SessionMiddleware / no session on this request
        return {}
    return dict(stored) if isinstance(stored, dict) else {}


def _confirm_key(squadron_id: int, ucid: str) -> str:
    """The store key of ONE pending removal: the squadron and the member it acts on."""
    return f"{squadron_id}|{ucid}"


def _remember_member_confirm(request: Request, squadron_id: int, ucid: str, name: str,
                             post: bool) -> None:
    """Record what the roster read resolved for ONE member, for the confirmation's own POST.

    Bounded like the console's confirm tokens: the store rides the signed session cookie, so opening
    dialogs must never grow it without limit. A dropped record can only cause a refusal.
    """
    store = _member_confirms(request)
    store[_confirm_key(squadron_id, ucid)] = {"name": name, "post": bool(post)}
    if len(store) > actions_page.CONFIRM_MAX_PENDING:
        for stale in list(store)[:-actions_page.CONFIRM_MAX_PENDING]:
            store.pop(stale, None)
    try:
        request.session[MEMBER_CONFIRM_KEY] = store
    except (AssertionError, KeyError):       # pragma: no cover - guarded by the session's presence
        pass


def _take_member_confirm(request: Request, squadron_id: int, ucid: str) -> dict | None:
    """Spend the pending confirmation of ONE member, or ``None`` when its dialog was never opened."""
    store = _member_confirms(request)
    record = store.pop(_confirm_key(squadron_id, ucid), None)
    try:
        request.session[MEMBER_CONFIRM_KEY] = store
    except (AssertionError, KeyError):       # pragma: no cover - guarded by the session's presence
        pass
    return record if isinstance(record, dict) else None


@dataclass(frozen=True, slots=True)
class SquadronRow:
    """One squadron as the shared table renders it: the action's row, shaped and named."""
    id: int
    name: str
    description: str
    image_url: str
    locked: bool
    co_ucid: str
    xo_ucid: str
    role: int | None
    channel: int | None
    members: int
    first_joined: Any = None
    co_name: str = ""
    xo_name: str = ""
    co_href: str = ""
    xo_href: str = ""

    @property
    def state_word(self) -> str:
        """The lock state as the word the row renders."""
        return LOCKED_WORD if self.locked else OPEN_WORD

    @property
    def image(self) -> str:
        """The thumbnail's URL when it is an absolute http(s) one, else empty."""
        return safe_avatar_url(self.image_url)


def _commander_href(app, ucid: str) -> str:
    """The player's own page for a command post's UCID — empty when the post is empty."""
    if not ucid:
        return ""
    return mount.url(PLAYER_PATH.format(ucid=ucid), app=app)


def squadron_rows(entries, app=None) -> tuple[SquadronRow, ...]:
    """The action's rows as :class:`SquadronRow` records, in the action's own order.

    Each command post carries the player's NAME beside the UCID, and the name's link to that
    player's page (the route the players directory links with) when there is a post at all.
    """
    rows = []
    for entry in entries or ():
        co_ucid = _text(entry.get("co_ucid"))
        xo_ucid = _text(entry.get("xo_ucid"))
        rows.append(SquadronRow(
            id=_id(entry.get("id")) or 0,
            name=_text(entry.get("name")),
            description=_text(entry.get("description")),
            image_url=_text(entry.get("image_url")),
            locked=bool(entry.get("locked")),
            co_ucid=co_ucid,
            xo_ucid=xo_ucid,
            role=_id(entry.get("role")),
            channel=_id(entry.get("channel")),
            members=_id(entry.get("members")) or 0,
            first_joined=entry.get("first_joined"),
            co_name=_text(entry.get("co_name")),
            xo_name=_text(entry.get("xo_name")),
            co_href=_commander_href(app, co_ucid),
            xo_href=_commander_href(app, xo_ucid),
        ))
    return tuple(rows)


async def _list_rows(request: Request) -> tuple[SquadronRow, ...]:
    """Every squadron, read through the ``list_squadrons`` action."""
    if not _ready(LIST_ACTION):
        return ()
    result = await read_action(LIST_ACTION, actions_page.context_for(request))
    if not getattr(result, "success", False):
        return ()
    data = getattr(result, "data", None) or {}
    return squadron_rows(data.get("squadrons") or (), app=request.app)


async def read_roster(request: Request, squadron_id: int | None) -> tuple[dict, ...]:
    """One squadron's roster, read through the ``list_squadron_members`` action.

    ``(ucid, name, rank)`` per member, in the action's own (name) order. An empty tuple for a
    squadron the read cannot name and for a failed read alike — the form still renders, and its
    commander selects then offer no ucid at all.
    """
    if not squadron_id:
        return ()
    result = await read_action(LIST_MEMBERS_ACTION, actions_page.context_for(request),
                               squadron_id=int(squadron_id))
    if not getattr(result, "success", False):
        return ()
    data = getattr(result, "data", None) or {}
    return tuple({"ucid": _text(member.get("ucid")), "name": _text(member.get("name")),
                  "rank": _text(member.get("rank"))}
                 for member in data.get("members") or () if isinstance(member, dict))


def row_controls(request: Request, rows, *, can_write: bool) -> dict[str, dict]:
    """The per-row glyph strip: Edit and Delete, keyed by the squadron NAME.

    EMPTY for a caller without the write capability — the table component then renders no control
    column at all. Both controls are POST forms that OPEN a page; neither writes from the list, so
    neither carries ``data-async``.
    """
    if not can_write:
        return {}
    edit_path = mount.url(SQUADRONS_EDIT_PATH, app=request.app)
    delete_path = mount.url(SQUADRONS_DELETE_PATH, app=request.app)
    token = session.get_csrf_token(request)
    controls: dict[str, dict] = {}
    for row in rows:
        hidden = ((ID_FIELD, str(row.id)),)
        controls[row.name] = {"strip": (
            {"path": edit_path.format(squadron_id=row.id), "label": EDIT_LABEL,
             "icon": "pencil", "danger": False, "hidden": hidden,
             "csrf_field": session.CSRF_FIELD, "csrf_token": token,
             "title": _sentence(EDIT_CONTROL_TITLE), "aria": _sentence(EDIT_CONTROL_TITLE)},
            {"path": delete_path.format(squadron_id=row.id), "label": DELETE_LABEL,
             "icon": "delete", "danger": True, "hidden": hidden,
             "csrf_field": session.CSRF_FIELD, "csrf_token": token,
             "title": _sentence(DELETE_TITLE), "aria": _sentence(DELETE_TITLE)},
        ), "menu": (), "wide": False}
    return controls


def _identity(request: Request):
    """The signed-in identity of this request, or ``None``."""
    manager = getattr(request.app.state, "webui_auth", None)
    return manager.authenticate(request) if manager is not None else None


def _write_context(request: Request):
    """The seam's context for a WRITE: the request's identity and its resolved scope."""
    from dataclasses import replace

    from core.actions import ActionContext

    identity = _identity(request)
    if identity is None:
        raise HTTPException(status_code=403, detail=actions_page.REFUSAL_NO_IDENTITY)
    base = actions_page.context_for(request)
    ctx = ActionContext.from_web(identity, base.node, base.bus)
    return replace(ctx, _scope=base._scope, _roles=base._roles, _db_pool=base._db_pool)


def _audit(result) -> str:
    """The audit sentence an action reported, or empty when it reported none."""
    data = getattr(result, "data", None) or {}
    return readmodels.text(data.get("audit")) if isinstance(data, dict) else ""


def _store(request: Request, message: str, *, ok: bool, refusal: bool = False,
           audit: str = "") -> None:
    """Store the one-shot notice a write leaves for the page it returns to."""
    store_notice(request, message, ok=ok, refusal=refusal, audit=audit)


def _back(request: Request, message: str, *, ok: bool, refusal: bool = False,
          audit: str = "", where: str = SQUADRONS_PATH) -> RedirectResponse:
    """Leave a notice and return to *where* — the list unless a caller names the page it came from."""
    _store(request, message, ok=ok, refusal=refusal, audit=audit)
    return RedirectResponse(mount.url(where, app=request.app), status_code=303)


def _chrome(request: Request, *, title: str, lead: str, crumb: tuple, notice=None) -> dict:
    """The shell chrome every page of this module passes to ``base.html``."""
    registrar = getattr(request.app.state, "webui_registrar", None)
    state = readmodels.overview(dashboard_page.request_source(request),
                                level=dashboard_page.log_level(request))
    return {
        "title": title,
        "page_title": title,
        "lead": lead,
        "notice": notice,
        "crumb": crumb,
        "nav_groups": dashboard_page.nav_groups(
            registrar, permissions.role_names_for(request), current=SQUADRONS_PATH,
            manager=permissions.manages_console(request)),
        "user": dashboard_page.identity_summary(request),
        "env": dashboard_page.environment_marker(state),
        "pills": dashboard_page.status_pills(state),
    }


def _can_write(request: Request) -> bool:
    """Whether this caller may write, and every action the writes call is registered."""
    return _allowed(request, CAPABILITY_WRITE) and all(_ready(name) for name in ACTIONS)


def _add_control(request: Request, *, can_write: bool) -> dict | None:
    """The table card's page-level "Add squadron" control, a plain POST to the empty form page."""
    if not can_write:
        return None
    return {
        "path": mount.url(SQUADRONS_NEW_PATH, app=request.app),
        "label": ADD_LABEL,
        "title": _sentence(ADD_TITLE),
        "aria": _sentence(ADD_TITLE),
        "csrf_field": session.CSRF_FIELD,
        "csrf_token": session.get_csrf_token(request),
        "origin_field": actions_page.ORIGIN_FIELD,
        "origin": mount.url(SQUADRONS_PATH, app=request.app),
        "hidden": (),
    }


async def page_context(request: Request) -> dict[str, Any]:
    """Everything the LIST renders."""
    rows = await _list_rows(request)
    can_write = _can_write(request)
    actions_ready = all(_ready(name) for name in ACTIONS)
    page_path = mount.url(SQUADRONS_PATH, app=request.app)
    state = readmodels.overview(dashboard_page.request_source(request),
                                level=dashboard_page.log_level(request))
    params = readmodels.view_params(request.query_params)
    table = readmodels.table_view(page_path, TABLE, rows,
                                  sort=params.sort_for(TABLE), direction=params.direction,
                                  label=TABLE_HEADING)
    context = _chrome(request, title=TITLE, lead=LEAD,
                      crumb=dashboard_page.crumb(dashboard_page.CRUMB_GROUP, TITLE),
                      notice=actions_page.pop_notice(request))
    context.update({
        "table": table,
        "empty": {**dashboard_page.empty_messages(state), TABLE: NO_SQUADRONS},
        "row_controls": row_controls(request, rows, can_write=can_write),
        "card_action": _add_control(request, can_write=can_write),
        "search_action": page_path,
        "search_clear": page_path,
        "search_hidden": {},
        "can_write": can_write,
        "read_only": READ_ONLY if not actions_ready else "",
    })
    return context


# ── the add/edit form ─────────────────────────────────────────────────────

def _form_labels() -> dict:
    """The form's own words, all msgids so the template translates them at render."""
    return {
        "name": NAME_LABEL, "description": DESCRIPTION_LABEL, "image": IMAGE_LABEL,
        "role": ROLE_LABEL, "channel": CHANNEL_LABEL, "locked": LOCKED_LABEL,
        "co": CO_LABEL, "xo": XO_LABEL, "none": NO_COMMANDER,
        "members": MEMBERS_HEADING, "members_lead": MEMBERS_LEAD, "no_members": NO_MEMBERS,
        "add_member": ADD_MEMBER_LABEL, "placeholder": ADD_MEMBER_PLACEHOLDER,
        "search": SEARCH_LABEL, "filter": FILTER_LABEL, "filter_hint": FILTER_HINT,
        "no_match": NO_MATCH,
        "remove": REMOVE_MEMBER_LABEL, "save": SAVE_LABEL, "cancel": CANCEL_LABEL,
    }


def _commander_options(roster) -> list[dict]:
    """The CO/XO picker's entries: THIS squadron's roster and nothing else."""
    return [{"value": member["ucid"], "label": member["name"] or member["ucid"]}
            for member in roster if member["ucid"]]


def _option_values(groups) -> set[str]:
    """Every option VALUE in *groups* — what "the value is offered" means for a picker."""
    return {option.value for group in groups for option in group.options}


def _guild_pickers(squadron) -> dict:
    """The form's two guild pickers: the guild's roles and channels, and the current values.

    Both lists come off the running bot IN-PROCESS (``serverconfig.live_bot()``), the same
    resolution the Configuration tab's channels card uses; a process with no guild answers empty
    lists, so both controls render disabled with only the "not set" option. ``*_offered`` is False
    when a stored id is not among the guild's options (a deleted role/channel, or one from another
    guild): the template then renders it as its own selected option, so an untouched form still
    posts the truth instead of silently reading as "not set".
    """
    bot = server_config.live_bot()
    role_groups = server_config.guild_role_groups(bot)
    channel_groups = server_config.guild_channel_groups(bot)
    role_value = "" if squadron is None or squadron.role is None else str(squadron.role)
    channel_value = "" if squadron is None else server_config.channel_value_text(squadron.channel)
    return {
        "role_groups": role_groups,
        "channel_groups": channel_groups,
        "role_value": role_value,
        "channel_value": channel_value,
        "role_offered": (not role_value) or role_value in _option_values(role_groups),
        "channel_offered": (not channel_value) or channel_value in _option_values(channel_groups),
        "guild_readable": bool(role_groups or channel_groups),
        "channel_unset_value": server_config.CHANNEL_UNSET_VALUE,
    }


def _member_rows(request: Request, squadron_id: int, roster) -> list[dict]:
    """One roster row: the member's name, their ucid, their rank and their remove control.

    The control posts to the CONFIRMATION's path, never to the removal's own route: its answer is the
    dialog, so no removal is reachable without it.
    """
    remove_path = mount.url(SQUADRONS_MEMBER_REMOVE_PATH, app=request.app)
    token = session.get_csrf_token(request)
    rows = []
    for member in roster:
        control = {"path": remove_path.format(squadron_id=squadron_id),
                   "label": REMOVE_MEMBER_LABEL, "icon": "delete", "danger": True,
                   "hidden": ((MEMBER_FIELD, member["ucid"]),),
                   "csrf_field": session.CSRF_FIELD, "csrf_token": token,
                   "title": _sentence(REMOVE_MEMBER_TITLE), "aria": _sentence(REMOVE_MEMBER_TITLE)}
        rows.append({"name": member["name"] or "", "ucid": member["ucid"],
                     "rank": member["rank"] or "",
                     "strip": {"strip": (control,), "menu": (), "wide": False}})
    return rows


async def form_context(request: Request, squadron_id: int | None = None) -> dict[str, Any]:
    """Everything the ADD/EDIT form renders — one function for both routes.

    A squadron id prefills the form from ``list_squadrons`` and reads that squadron's roster; no id
    renders the same template empty. An id the list does not carry is the console's 404.
    """
    if not _can_write(request):
        raise HTTPException(status_code=403, detail=i18n.translate(
            request, READ_ONLY if not all(_ready(name) for name in ACTIONS)
            else actions_page.REFUSAL_OUT_OF_SCOPE))
    editing = squadron_id is not None
    squadron = None
    if editing:
        rows = await _list_rows(request)
        squadron = next((row for row in rows if row.id == squadron_id), None)
        if squadron is None:
            raise HTTPException(status_code=404, detail=i18n.translate(request, UNKNOWN_SQUADRON))
    roster = await read_roster(request, squadron_id) if editing else ()
    path = mount.url(SQUADRONS_UPDATE_PATH if editing else SQUADRONS_SAVE_PATH, app=request.app)
    context = _chrome(request,
                      title=EDIT_TITLE if editing else NEW_TITLE,
                      lead=FORM_LEAD,
                      crumb=dashboard_page.crumb(dashboard_page.CRUMB_GROUP, TITLE),
                      notice=actions_page.pop_notice(request))
    context.update({
        "editing": editing,
        "squadron": squadron,
        "save_path": path.format(squadron_id=squadron_id) if editing else path,
        "back": mount.url(SQUADRONS_PATH, app=request.app),
        "lookup_url": mount.url(actions_page.BAN_ADD_UCID_LOOKUP, app=request.app),
        "co_options": _commander_options(roster),
        "xo_options": _commander_options(roster),
        "members": _member_rows(request, squadron_id, roster) if editing else [],
        "roster_ucids": " ".join(member["ucid"] for member in roster if member["ucid"]),
        "member_add_path": (mount.url(SQUADRONS_MEMBER_ADD_PATH, app=request.app)
                            .format(squadron_id=squadron_id)) if editing else "",
        "labels": _form_labels(),
        "fields": {"name": NAME_FIELD, "description": DESCRIPTION_FIELD, "image": IMAGE_FIELD,
                   "role": ROLE_FIELD, "channel": CHANNEL_FIELD, "locked": LOCKED_FIELD,
                   "co": CO_FIELD, "xo": XO_FIELD, "member": MEMBER_FIELD, "id": ID_FIELD},
        "csrf_field": session.CSRF_FIELD,
        "csrf_token": session.get_csrf_token(request),
        **_guild_pickers(squadron),
    })
    return context


async def _render_form(request: Request, squadron_id: int | None) -> HTMLResponse:
    """Render the form page with the current roster (the member routes answer with it)."""
    return HTMLResponse(i18n.render(request, FORM_TEMPLATE,
                                    **await form_context(request, squadron_id)),
                        headers={"Cache-Control": "no-store"})


def _locked(form) -> bool:
    """The lock switch as a boolean: the checkbox posts ``1`` beside its ``0`` companion."""
    return "1" in [value for value in form.getlist(LOCKED_FIELD)]


def _picker_value(raw: str) -> str:
    """A picker's posted value as the action takes it: the "not set" sentinel means no value."""
    return "" if raw == server_config.CHANNEL_UNSET_VALUE else raw


def _form_values(form) -> dict:
    """The form's text fields, trimmed where a value is an identifier."""
    return {
        "name": _text(form.get(NAME_FIELD)).strip(),
        "description": _text(form.get(DESCRIPTION_FIELD)),
        "image_url": _text(form.get(IMAGE_FIELD)).strip(),
        "role_id": _picker_value(_text(form.get(ROLE_FIELD)).strip()),
        "channel_id": _picker_value(_text(form.get(CHANNEL_FIELD)).strip()),
        "locked": _locked(form),
    }


async def _save(request: Request, squadron_id: int | None) -> RedirectResponse:
    """Save the add/edit form: the squadron's own fields, then its two command posts."""
    form = await request.form()
    values = _form_values(form)
    if not values["name"]:
        return _back(request, i18n.translate(request, NAME_REQUIRED), ok=False, refusal=True)
    co = _text(form.get(CO_FIELD)).strip().lower()
    xo = _text(form.get(XO_FIELD)).strip().lower()
    roster: dict[str, str] = {}
    if squadron_id is not None:
        roster = {member["ucid"]: member["rank"]
                  for member in await read_roster(request, squadron_id)}
    for ucid in (co, xo):
        if ucid and ucid not in roster:
            return _back(request, i18n.translate(request, NOT_A_MEMBER), ok=False, refusal=True)
    if squadron_id is None:
        result = await call_action(CREATE_ACTION, _write_context(request),
                                   name=values["name"], description=values["description"],
                                   locked=values["locked"], role_id=values["role_id"],
                                   channel_id=values["channel_id"])
    else:
        result = await call_action(UPDATE_ACTION, _write_context(request),
                                   squadron_id=squadron_id, name=values["name"],
                                   description=values["description"],
                                   image_url=values["image_url"], role_id=values["role_id"],
                                   channel_id=values["channel_id"], locked=values["locked"])
    if not getattr(result, "success", False):
        return _back(request, _text(getattr(result, "message", "")), ok=False, audit=_audit(result))
    notice = result
    for rank, ucid in ((RANK_CO, co), (RANK_XO, xo)):
        if not ucid:
            # an emptied select only writes when the roster says that post WAS held: "— not set —"
            # on a post nobody holds would otherwise issue a write for a fact already true
            if squadron_id is not None and rank in roster.values():
                cleared = await call_action(CLEAR_ACTION, _write_context(request),
                                            squadron_id=squadron_id, rank=rank)
                if not getattr(cleared, "success", False):
                    return _back(request, _text(getattr(cleared, "message", "")), ok=False,
                                 audit=_audit(cleared))
                notice = cleared
            continue
        if squadron_id is not None and roster.get(ucid) == rank:
            continue
        assigned = await call_action(COMMANDER_ACTION, _write_context(request),
                                     squadron_id=squadron_id, ucid=ucid, rank=rank)
        if not getattr(assigned, "success", False):
            return _back(request, _text(getattr(assigned, "message", "")), ok=False,
                         audit=_audit(assigned))
        notice = assigned
    return _back(request, _text(getattr(notice, "message", "")), ok=True, audit=_audit(notice))


def _member_ticks(form) -> list[tuple[str, str]]:
    """The picker's ticks as ``(ucid, name)``, in tick order, one entry per distinct UCID.

    The form carries one ``ucid`` per tick and, in the same order, one ``member_name`` per tick; a
    short or absent name list leaves the label to the UCID, so a crafted post can only lose its
    display name, never its target.
    """
    ucids = [_text(value).strip().lower() for value in form.getlist(MEMBER_FIELD)]
    names = [_text(value).strip() for value in form.getlist(MEMBER_NAME_FIELD)]
    seen: set[str] = set()
    ticks = []
    for index, ucid in enumerate(ucids):
        if not ucid or ucid in seen:
            continue
        seen.add(ucid)
        ticks.append((ucid, names[index] if index < len(names) else ""))
    return ticks


def _member_notice(outcomes: list[tuple[str, bool, str, str]]) -> str:
    """ONE notice for the whole tick: each member's outcome sentence, under the name it was ticked by.

    The sentences are the ACTION's own (rendered verbatim everywhere else); this function adds the
    labels and the separator, which is what keeps the outcome readable across several members and a
    refusal identifiable by the player's name instead of a UCID.
    """
    parts = []
    for label, _ok, message, _audit in outcomes:
        parts.append(f"{label}: {message}" if message else label)
    return "; ".join(parts)


async def _member_add(request: Request) -> HTMLResponse:
    """Add the ticked roster members, one action call each, then answer the form page.

    Nothing ticked writes nothing. The outcomes are reported as ONE notice on the page the write
    leaves, and the roster it renders is the read the page always makes.
    """
    squadron_id = _path_id(request)
    if squadron_id is None:
        raise HTTPException(status_code=404)
    form = await request.form()
    outcomes: list[tuple[str, bool, str, str]] = []
    for ucid, name in _member_ticks(form):
        result = await call_action(ADD_MEMBER_ACTION, _write_context(request),
                                   squadron_id=squadron_id, ucid=ucid)
        outcomes.append((name or ucid, bool(getattr(result, "success", False)),
                         _text(getattr(result, "message", "")), _audit(result)))
    if outcomes:
        _store(request, _member_notice(outcomes),
               ok=all(ok for _label, ok, _message, _audit in outcomes),
               audit=next((audit for _label, _ok, _message, audit in outcomes if audit), ""))
    return await _render_form(request, squadron_id)


# ── the confirmation dialogs ──────────────────────────────────────────────

def _typed_name_field(field_id: str, label: str, help_text: str) -> dict:
    """The dialog's typed-name box: one required text field, as ``confirm.html`` renders it."""
    return {
        "type": "text", "name": actions_page.CONFIRM_NAME_FIELD, "id": field_id, "label": label,
        "max": 128, "required": True, "checked": False, "value": "", "help": help_text,
        "placeholder": "", "options": (), "rows": 0, "bounds": None, "width": "", "lookup": "",
        "groups": (),
    }


def _confirm_dialog(request: Request, squadron: SquadronRow) -> dict:
    """The console's confirmation page, worded for ONE squadron."""
    run_path = mount.url(SQUADRONS_DELETE_RUN_PATH, app=request.app).format(
        squadron_id=squadron.id)
    field = _typed_name_field(f"{actions_page.CONFIRM_NAME_FIELD}-dialog", CONFIRM_NAME_LABEL,
                              CONFIRM_NAME_HELP)
    return {
        "path": run_path,
        "heading": _sentence(DELETE_HEADING, name=squadron.name),
        "tag": CONFIRM_TAG,
        "detail": _sentence(DELETE_DETAIL),
        "detail_notes": (),
        "warning": None,
        "target": squadron.name,
        "irreversible": False,
        "danger": True,
        "go": _sentence(DELETE_GO),
        "go_title": _sentence(DELETE_GO_TITLE),
        "inputs": (field,),
        "hidden": ((ID_FIELD, str(squadron.id)),),
        "csrf_field": session.CSRF_FIELD,
        "csrf_token": session.get_csrf_token(request),
        "confirm_field": actions_page.CONFIRM_FIELD,
        "confirm_token": "",
    }


def _member_confirm_dialog(request: Request, squadron_id: int, ucid: str, name: str,
                           rank: str) -> dict:
    """The console's confirmation page, worded for ONE roster row.

    A member HOLDING a post is the destructive case: the warning block names the post the removal
    clears and the dialog asks for the player's NAME, which the run route checks before acting. An
    ordinary member's removal asks for nothing but the press.
    """
    run_path = mount.url(SQUADRONS_MEMBER_REMOVE_RUN_PATH, app=request.app).format(
        squadron_id=squadron_id)
    post = rank in (RANK_CO, RANK_XO)
    inputs = (_typed_name_field(f"{actions_page.CONFIRM_NAME_FIELD}-dialog", CONFIRM_NAME_LABEL,
                                MEMBER_REMOVE_NAME_HELP),) if post else ()
    return {
        "path": run_path,
        "heading": _sentence(MEMBER_REMOVE_HEADING, name=name),
        "tag": CONFIRM_TAG,
        "detail": _sentence(MEMBER_REMOVE_DETAIL),
        "detail_notes": (),
        "warning": _sentence(MEMBER_REMOVE_POST_WARNING, rank=rank) if post else None,
        "warning_note": None,
        "target": name,
        "irreversible": False,
        "danger": True,
        "go": _sentence(MEMBER_REMOVE_GO),
        "go_title": _sentence(MEMBER_REMOVE_GO_TITLE),
        "inputs": inputs,
        "hidden": ((ID_FIELD, str(squadron_id)), (MEMBER_FIELD, ucid)),
        "csrf_field": session.CSRF_FIELD,
        "csrf_token": session.get_csrf_token(request),
        "confirm_field": actions_page.CONFIRM_FIELD,
        "confirm_token": "",
        # the page this lands on shows the member count the write changed
        "await": True,
    }


async def _find(request: Request, squadron_id: int | None) -> SquadronRow:
    """The squadron this request names, or the console's 404."""
    if squadron_id is not None:
        for row in await _list_rows(request):
            if row.id == squadron_id:
                return row
    raise HTTPException(status_code=404, detail=i18n.translate(request, UNKNOWN_SQUADRON))


def capabilities() -> dict[str, str]:
    """The capability declaration for every path this module registers."""
    _declare_capabilities()
    return {
        SQUADRONS_PATH: CAPABILITY_VIEW,
        SQUADRONS_NEW_PATH: CAPABILITY_WRITE,
        SQUADRONS_SAVE_PATH: CAPABILITY_WRITE,
        SQUADRONS_EDIT_PATH: CAPABILITY_WRITE,
        SQUADRONS_UPDATE_PATH: CAPABILITY_WRITE,
        SQUADRONS_DELETE_PATH: CAPABILITY_WRITE,
        SQUADRONS_DELETE_RUN_PATH: CAPABILITY_WRITE,
        SQUADRONS_MEMBER_ADD_PATH: CAPABILITY_WRITE,
        SQUADRONS_MEMBER_REMOVE_PATH: CAPABILITY_WRITE,
        SQUADRONS_MEMBER_REMOVE_RUN_PATH: CAPABILITY_WRITE,
    }


def nav_items() -> tuple:
    """The sidebar entry: Control, beside Nodes / Servers / Players / Bans."""
    _declare_capabilities()
    return (NavItem(label=NAV_LABEL, url=SQUADRONS_PATH, capability=CAPABILITY_VIEW,
                    group="Control", glyph="squadron",
                    available=lambda: _ready(LIST_ACTION)),)


def declare() -> None:
    """Ensure both capabilities are declared (import-time, like every other page module)."""
    _declare_capabilities()


def add_routes(router: APIRouter) -> APIRouter:
    """Add the list, the two form pages, the two saves, the delete pair and the member trio."""
    _declare_capabilities()

    @router.get(SQUADRONS_PATH, response_class=HTMLResponse, name="page-squadrons")
    async def _squadrons_page(request: Request):
        return HTMLResponse(i18n.render(request, SQUADRONS_TEMPLATE, **await page_context(request)),
                            headers={"Cache-Control": "no-store"})

    @router.post(SQUADRONS_NEW_PATH, response_class=HTMLResponse,
                 dependencies=[Depends(session.csrf_protect)], name="squadrons-new")
    async def _new_form(request: Request):
        return await _render_form(request, None)

    @router.post(SQUADRONS_EDIT_PATH, response_class=HTMLResponse,
                 dependencies=[Depends(session.csrf_protect)], name="squadrons-edit")
    async def _edit_form(request: Request):
        return await _render_form(request, _path_id(request))

    @router.post(SQUADRONS_SAVE_PATH, dependencies=[Depends(session.csrf_protect)],
                 name="squadrons-save")
    async def _create(request: Request):
        return await _save(request, None)

    @router.post(SQUADRONS_UPDATE_PATH, dependencies=[Depends(session.csrf_protect)],
                 name="squadrons-update")
    async def _update(request: Request):
        return await _save(request, _path_id(request))

    @router.post(SQUADRONS_MEMBER_ADD_PATH, response_class=HTMLResponse,
                 dependencies=[Depends(session.csrf_protect)], name="squadrons-member-add")
    async def _add(request: Request):
        return await _member_add(request)

    @router.post(SQUADRONS_MEMBER_REMOVE_PATH, response_class=HTMLResponse,
                 dependencies=[Depends(session.csrf_protect)],
                 name="squadrons-member-remove-confirm")
    async def _confirm_remove(request: Request):
        squadron_id = _path_id(request)
        form = await request.form()
        ucid = _text(form.get(MEMBER_FIELD)).strip().lower()
        squadron = await _find(request, squadron_id)
        roster = await read_roster(request, squadron.id)
        member = next((entry for entry in roster if entry["ucid"] == ucid), None)
        if member is None:
            return _back(request, i18n.translate(request, NOT_A_MEMBER), ok=False, refusal=True)
        name = member["name"] or member["ucid"]
        _remember_member_confirm(request, squadron.id, member["ucid"], name,
                                 member["rank"] in (RANK_CO, RANK_XO))
        context = _chrome(request, title=MEMBER_REMOVE_HEADING.format(name=name), lead=TITLE,
                          crumb=dashboard_page.crumb(dashboard_page.CRUMB_GROUP, TITLE))
        context["page_title"] = _sentence(MEMBER_REMOVE_HEADING, name=name)
        return HTMLResponse(i18n.render(request, CONFIRM_TEMPLATE, **context,
                                        back=mount.url(
                                            SQUADRONS_EDIT_PATH.format(squadron_id=squadron.id),
                                            app=request.app),
                                        dialog=_member_confirm_dialog(request, squadron.id,
                                                                      member["ucid"], name,
                                                                      member["rank"])),
                            headers={"Cache-Control": "no-store"})

    @router.post(SQUADRONS_MEMBER_REMOVE_RUN_PATH, dependencies=[Depends(session.csrf_protect)],
                 name="squadrons-member-remove-run")
    async def _run_remove(request: Request):
        squadron_id = _path_id(request)
        if squadron_id is None:
            raise HTTPException(status_code=404)
        # the roster's own page: the write answers where it was posted from, like the add route
        back_to = SQUADRONS_EDIT_PATH.format(squadron_id=squadron_id)
        form = await request.form()
        ucid = _text(form.get(MEMBER_FIELD)).strip().lower()
        pending = _take_member_confirm(request, squadron_id, ucid)
        if pending is None:
            # the removal is only reachable through its dialog: no pending confirmation, no write
            return _back(request, i18n.translate(request, actions_page.REFUSAL_CONFIRM_REQUIRED),
                         ok=False, refusal=True, where=back_to)
        if pending["post"]:
            typed = _text(form.get(actions_page.CONFIRM_NAME_FIELD))
            if not _typed_name_matches(typed, _text(pending.get("name"))):
                return _back(request, i18n.translate(request, actions_page.REFUSAL_NAME_MISMATCH),
                             ok=False, refusal=True, where=back_to)
        result = await call_action(REMOVE_MEMBER_ACTION, _write_context(request),
                                   squadron_id=squadron_id, ucid=ucid)
        return _back(request, _text(getattr(result, "message", "")),
                     ok=bool(getattr(result, "success", False)), audit=_audit(result),
                     where=back_to)

    @router.post(SQUADRONS_DELETE_PATH, response_class=HTMLResponse,
                 dependencies=[Depends(session.csrf_protect)], name="squadrons-delete")
    async def _confirm(request: Request):
        squadron = await _find(request, _path_id(request))
        context = _chrome(request, title=DELETE_HEADING.format(name=squadron.name),
                          lead=TITLE,
                          crumb=dashboard_page.crumb(dashboard_page.CRUMB_GROUP, TITLE))
        context["page_title"] = _sentence(DELETE_HEADING, name=squadron.name)
        return HTMLResponse(i18n.render(request, CONFIRM_TEMPLATE, **context,
                                        back=mount.url(SQUADRONS_PATH, app=request.app),
                                        dialog=_confirm_dialog(request, squadron)),
                            headers={"Cache-Control": "no-store"})

    @router.post(SQUADRONS_DELETE_RUN_PATH, dependencies=[Depends(session.csrf_protect)],
                 name="squadrons-delete-run")
    async def _delete(request: Request):
        squadron = await _find(request, _path_id(request))
        form = await request.form()
        typed = _text(form.get(actions_page.CONFIRM_NAME_FIELD)).strip()
        if not _typed_name_matches(typed, squadron.name):
            return _back(request, i18n.translate(request, actions_page.REFUSAL_NAME_MISMATCH),
                         ok=False, refusal=True)
        result = await call_action(DELETE_ACTION, _write_context(request),
                                   squadron_id=squadron.id)
        return _back(request, _text(getattr(result, "message", "")),
                     ok=bool(getattr(result, "success", False)), audit=_audit(result))

    return router
