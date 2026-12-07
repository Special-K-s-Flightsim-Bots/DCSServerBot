"""The Players page: the directory of every player this installation knows.

The page is a DATABASE read, one row per player: the Discord link groups a player's UCIDs into one
row, and the row carries the moderation state (ban, watch, VIP) beside the last-seen stamp and the
measured playtime. The live roster — everyone sitting in a slot right now — is one link away
(``?show=online``) and renders the dashboard's own table (``table="players"``) unchanged.

THE SHOW SWITCH IS A GET PARAMETER, never script: ``?show=all|online|new|banned|watched`` is a
closed vocabulary (anything else is ``all``), so the view is linkable, bookmarkable and works with
JavaScript off — the same shape the Bans page's DGSA option uses. ``online`` renders the in-memory
roster; the four directory views render this page's own table (``player_directory``), paged 50 rows
at a time by the read.

A NEW PLAYER IS ONE THE DATABASE FIRST SAW INSIDE THE CONFIGURED WINDOW (``players.new_days``). The
same window answers both questions the reader asks: the row wears the chip, and ``?show=new`` lists
only those players, newest first. There is no date column and no second column to keep in step — the
window is resolved once per request and travels to the read as the bound value it filters by.

A RESTRICTION VIEW IS FILTERED BEFORE THE PAGE IS CUT. ``banned`` and ``watched`` travel to the read
as the state it keeps rows by, so the rows, the total, the count sentence and the pager all describe
the filtered set — this page never drops a row after the read, which would make a player on an
earlier page of the directory unreachable from the view.

THE ROWS CARRY THE PLAYER STRIP, WHEREVER IT APPLIES. A row's controls key on the UCID, so the four
that need no live session — Ban / Lift ban and Watch / Unwatch — are offered on every row: the ban ADD
resolves no server and looks no player up, and the watch trio is the same shape. A row whose player
HOLDS A SLOT additionally carries the session strip the dashboard's Players tab draws — kick, ban,
chat, popup, mute — because the roster already tells this page who is flying and on which server
(``readmodels.players_online``, matched on the UCID). The Ban is ONE glyph either way: the live one
while online, the bare ban ADD while offline, the LIFT on a banned row. The controls are built from the
SAME scoped rows this page renders, so a player outside the caller's scope has no control and a
crafted POST naming one is refused like a UCID nothing answers to.

A LEADING STATUS COLUMN marks who is flying: the console's dot+word pair, matched on the UCID against
the in-memory roster (a database read cannot answer it). Grey ``dot stop`` for an offline player —
never the fault colour, because a player who is not in a slot is the normal case. The UCID is the
player's key, so a row shows exactly one: there is no per-row count of them.
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from core.actions import read_action

from .. import mount, i18n, readmodels
from ..readmodels import players as player_model
from ..readmodels.views import DIRECTION_PARAM, PAGE_PARAM, normalise_page, view_params
from . import lists as lists_page

__all__ = ["PLAYERS_PATH", "PLAYERS_CAPABILITY", "PLAYERS_ROLES", "PLAYERS_TABLE",
           "PLAYERS_ROSTER_TABLE", "PLAYERS_TITLE", "PLAYERS_LEAD", "PLAYERS_LEAD_NEW",
           "PLAYERS_DETAIL_PREFIX",
           "SHOW_PARAM", "SHOW_ALL", "SHOW_ONLINE", "SHOW_NEW", "SHOW_BANNED", "SHOW_WATCHED",
           "SHOW_VIEWS", "NEW_PLAYER_DAYS", "new_days", "players_config",
           "show_view", "DirectoryRowView", "PAGE", "capabilities", "nav_items", "players_context",
           "add_routes"]

PLAYERS_PATH = "/players"
PLAYERS_CAPABILITY = "players.view"
#: a member who may read the console may read the player directory (the dashboard's own role model,
#: and a MANAGER reaches it through the capability's ``scope_grants`` — the read is scoped)
PLAYERS_ROLES: tuple[str, ...] = lists_page.READ_ONLY_ROLES
#: this page's OWN table: one row per player of the database. Deliberately not ``players`` — that one
#: is the dashboard's live roster, rebuilt from the in-memory source on every live tick.
PLAYERS_TABLE = "player_directory"
#: the live roster's table name, rendered by ``?show=online`` — the dashboard's Players tab unchanged
PLAYERS_ROSTER_TABLE = "players"
PLAYERS_TITLE = i18n._("Players")
PLAYERS_LEAD = i18n._("Every player this installation knows, from the database — not only the ones "
                      "online now. A name opens that player's page.")
#: the prefix of a row's name link; the player's page appends its UCID
PLAYERS_DETAIL_PREFIX = PLAYERS_PATH + "/"

#: THE VIEW OPTION's own vocabulary — the closed set of ``?show=`` values
SHOW_PARAM = "show"
SHOW_ALL = "all"
SHOW_ONLINE = "online"
#: the players the database first saw inside the configured window, listed newest first
SHOW_NEW = "new"
SHOW_BANNED = "banned"
SHOW_WATCHED = "watched"
SHOW_VIEWS: tuple[str, ...] = (SHOW_ALL, SHOW_ONLINE, SHOW_NEW, SHOW_BANNED, SHOW_WATCHED)

#: the "new" window's default; the read model owns the number and the bounds it is held to, so the
#: page and the marker cannot disagree about either
NEW_PLAYER_DAYS = player_model.NEW_PLAYER_DAYS

#: the switch's heading and its five link words, marked here (the page owns its own copy) and
#: translated at render, like every other page string
SHOW_HEADING = i18n._("Show")
SHOW_LABELS: dict[str, str] = {
    SHOW_ALL: i18n._("All"),
    SHOW_ONLINE: i18n._("Online now"),
    SHOW_NEW: i18n._("New"),
    SHOW_BANNED: i18n._("Banned"),
    SHOW_WATCHED: i18n._("Watched"),
}

#: the empty-state copy this page owns (the table component reads ``empty[table.name]``)
PLAYERS_EMPTY = i18n._("No player is known to this installation yet.")
PLAYERS_EMPTY_MATCHED = i18n._("No player matches this search.")
PLAYERS_EMPTY_VIEW = i18n._("No player on this page matches this view.")
PLAYERS_EMPTY_NEW = i18n._("No player was first seen inside this window.")
#: the New view's lead: it states the order the view is in, which is the READ's own and therefore
#: not a column of the table (``first_seen`` is deliberately not drawn)
PLAYERS_LEAD_NEW = i18n._("The players this installation first saw inside the configured window, "
                          "newest player first.")


def new_days(config: dict | None) -> int:
    """The configured "new" window in days — the default when the key is absent or unusable.

    The block is hand-editable, so the value is never trusted: :func:`readmodels.players.
    new_player_days` answers the default for anything that is not a whole number inside the schema's
    range, which is what keeps a typo from widening the marker (and the view) to the whole database
    or raising on the page.
    """
    block = (config or {}).get("players") if isinstance(config, dict) else None
    return player_model.new_player_days((block or {}).get("new_days") if isinstance(block, dict)
                                        else None)


def players_config(app) -> int:
    """The effective window of an application, read from the config the shell stored on it."""
    return new_days(getattr(getattr(app, "state", None), "webui_config", None) or {})


PAGE = lists_page.ListPage(table=PLAYERS_TABLE, path=PLAYERS_PATH, capability=PLAYERS_CAPABILITY,
                           roles=PLAYERS_ROLES, title=PLAYERS_TITLE, lead=PLAYERS_LEAD,
                           nav_label=PLAYERS_TITLE, group="Control", glyph="users",
                           scope_grants=True, writes=True)


@dataclass(frozen=True, slots=True)
class DirectoryRowView:
    """ONE directory row plus the live marker, as the table renders it.

    The directory read is a DATABASE read, so it cannot answer who holds a slot; ``online`` is
    overlaid from the in-memory roster and matched on the UCID — never on a name, which changes.
    Every other field is the read's own record, delegated unchanged so the table's sort cells and
    the row's chips read one source.
    """

    record: player_model.DirectoryRow
    online: bool

    def __getattr__(self, name: str):
        if name == "record":
            raise AttributeError(name)
        return getattr(self.record, name)


def show_view(value) -> str:
    """The ``?show=`` value in force: a member of :data:`SHOW_VIEWS`, or :data:`SHOW_ALL`.

    A view name is a closed vocabulary like every other console parameter: an unknown value is not an
    error the page can show, it is a view nobody can serve, so the reader is handed the directory.
    """
    text = str(value or "").strip().lower()
    return text if text in SHOW_VIEWS else SHOW_ALL


def capabilities() -> dict[str, str]:
    """The capability declaration for the path this module registers."""
    PAGE.declare()
    return {PLAYERS_PATH: PLAYERS_CAPABILITY}


def nav_items():
    """The sidebar entry for this page — the capability's own name, never a second spelling."""
    return (PAGE.nav_item(),)


def _link(carry: dict, show: str, page_number: int | None = None) -> str:
    """One view link: the validated carry, the view in force and (optionally) a page number."""
    query = dict(carry)
    if show != SHOW_ALL:
        query[SHOW_PARAM] = show
    if page_number is not None and page_number > 1:
        query[PAGE_PARAM] = str(page_number)
    root = mount.url(PLAYERS_PATH)
    return f"{root}?{urlencode(query)}" if query else root


def _view_options(carry: dict, show: str) -> dict:
    """The Show switch as data: its heading plus one record per view, with its link and whether it
    is the one in force. The component renders it and computes nothing."""
    return {"heading": SHOW_HEADING,
            "options": [{"label": SHOW_LABELS[name], "link": _link(carry, name), "active": name == show}
                        for name in SHOW_VIEWS]}


def _paging(carry: dict, show: str, view: player_model.DirectoryView) -> dict:
    """The pager as data: where in the range this page sits, and the two links that move it."""
    return {
        "page": view.page,
        "pages": max(int(view.pages or 1), 1),
        "prev": _link(carry, show, view.page - 1) if view.page > 1 else None,
        "next": _link(carry, show, view.page + 1) if view.page < max(view.pages or 1, 1) else None,
    }


async def _read(request: Request, *, page: int, sort: str, direction: str, query: str,
                state: str = SHOW_ALL, new_days_count: int = NEW_PLAYER_DAYS
                ) -> player_model.DirectoryView:
    """ONE page of the directory, through the console's own scoped action.

    *state* is the restriction view in force; the read keeps only that view's rows, so the page is
    cut from the filtered set and the total it answers is the filtered one. *new_days_count* is the
    window the ``new`` view (and the row marker) is measured over, already resolved and clamped — it
    travels on every read, so the served rows and the marker never disagree.

    The import is inside the function on purpose: ``pages.actions`` reaches this module for the
    page's own path, so a module-level import would be a cycle.
    """
    from . import actions as actions_page

    result = await read_action("list_player_directory", actions_page.context_for(request),
                               q=query, page=page, sort=sort, direction=direction, state=state,
                               new_days=new_days_count)
    data = getattr(result, "data", None) if getattr(result, "success", False) else None
    return player_model.directory_view(data or {}, new_days=new_days_count)


def _online_ucids(request: Request) -> set[str]:
    """Every UCID sitting in a slot right now, read off the in-memory roster.

    THE SAME SOURCE the dashboard's Players tab renders (the bot's servers → their active players),
    resolved through the console's one scoped provider. The database cannot answer this: a directory
    row is a player the installation knows, not a player currently flying.
    """
    from . import dashboard as dashboard_page

    views = readmodels.players_online(dashboard_page.request_source(request))
    return {readmodels.text(view.ucid) for view in views if readmodels.text(view.ucid)}


async def players_context(request: Request) -> dict:
    """Everything the Players page's template reads, in one value.

    Two sources behind one page. ``?show=online`` renders the Overview's live roster table — the same
    table, in the same order, the dashboard's Players tab draws — while the four directory views
    await the console's own ``list_player_directory`` action, so the SQL and the scope rule live in
    ONE place. A page number past the last one is answered with the last page (the read's own closed
    range answers it with the first), so a typed number never lands the reader on an empty table.
    """
    show = show_view(request.query_params.get(SHOW_PARAM))
    params = view_params(request.query_params)
    # the order travels AS STATED: an empty ``sort`` is the caller stating none, which is what lets
    # the read answer the NEW view with its own default (the newest player first). The page's own
    # sort layer validates an absent one against this table's columns for the header state only.
    sort = params.sort
    direction = request.query_params.get(DIRECTION_PARAM, "")
    window = players_config(request.app)
    if show == SHOW_ONLINE:
        context = lists_page.page_context(request, PAGE, rows=())
        # THE TABLE'S OWN SORT LINKS CARRY THE VIEW. The shared layer preserves the sort, the
        # direction and the search; the view is this page's parameter, so the page adds it to the
        # parameters a header click keeps — otherwise a click drops "Online now" and hands the
        # whole directory instead. The value is the validated word, never the raw query string.
        context["table"] = readmodels.table_view(
            mount.url(PLAYERS_PATH), PLAYERS_ROSTER_TABLE,
            context["view"].tables[PLAYERS_ROSTER_TABLE].rows,
            sort=params.sort_for(PLAYERS_ROSTER_TABLE), direction=params.direction,
            params=dict(context["view"].params, **{SHOW_PARAM: SHOW_ONLINE}))
        # THE CONTROLS ARE ASKED FOR BY THE TABLE ACTUALLY RENDERED. The roster view renders the
        # dashboard's ``players`` table, not this page's directory table — and ``controls_for`` keys
        # on the table name, so asking for the page's own table here handed the table a map keyed by
        # UCID while every row looks its strip up by ``(server, ucid)``: the column arrived and every
        # cell stayed empty. It is the SAME call the dashboard's Players tab makes.
        from . import actions as actions_page

        context["row_controls"] = actions_page.controls_for(request, PLAYERS_ROSTER_TABLE,
                                                            mount.url(PLAYERS_PATH))
        context["directory"] = None
        # the switch stays on this view too: "Online now" is one link away from the directory, and
        # without it here the reader could not come back.
        context["view_options"] = _view_options(params.carry(table=PLAYERS_ROSTER_TABLE), show)
        # the search form is the component's own: it carries the view in force, so a search typed
        # inside "Online now" stays inside it instead of falling back to the directory.
        context["search_hidden"] = {SHOW_PARAM: SHOW_ONLINE}
        context["search_clear"] = _link({}, SHOW_ONLINE)
        return context

    requested = normalise_page(request.query_params.get(PAGE_PARAM))
    view = await _read(request, page=requested, sort=sort, direction=direction, query=params.query,
                       state=show, new_days_count=window)
    if requested > 1 and requested > max(view.pages or 1, 1):
        view = await _read(request, page=max(view.pages or 1, 1), sort=sort, direction=direction,
                           query=params.query, state=show, new_days_count=window)
    # the restriction views are filtered by the READ, before its LIMIT: this page renders the rows
    # it was served, and every figure below (total, count sentence, pager) is the filtered one.
    roster = _online_ucids(request)
    rows = tuple(DirectoryRowView(row, row.ucid in roster) for row in view.rows)
    carry = params.carry(table=PLAYERS_TABLE)
    # the control builder reads the SAME scoped rows the table renders, so a control exists for a
    # player of this page and for no other (``controls_for`` asks for them by table).
    request.state.player_directory_rows = rows
    context = lists_page.page_context(request, PAGE, rows=rows)
    context["empty"] = dict(context["empty"], **{PLAYERS_TABLE: PLAYERS_EMPTY})
    # a search typed inside a filtered view stays inside it (the form carries the view), and the
    # Clear link returns to the view rather than to the whole directory.
    context["search_hidden"] = {} if show == SHOW_ALL else {SHOW_PARAM: show}
    context["search_clear"] = _link({}, show)
    context["view_options"] = _view_options(carry, show)
    # the columns' own links keep the view in force: the shared layer preserves the sort, the
    # direction and the search, so the page adds its own parameter to them (see the roster branch).
    # ``all`` is left out, so a link back to the whole directory stays bare.
    link_params = dict(context["view"].params,
                       **({SHOW_PARAM: show} if show != SHOW_ALL else {}))
    if show == SHOW_NEW and not sort:
        # THE NEW VIEW LEADS WITH THE NEWEST PLAYER, and that order is the READ's: the rows are
        # served in the order ``first_seen`` DESC cut them, so the table is built with no sort key —
        # no header is active and no column is named, because ``first_seen`` is deliberately not a
        # column (the directory draws no creation column). A second, different order applied here
        # would also reorder one page of a set another order paginated.
        context["lead"] = PLAYERS_LEAD_NEW
        context["table"] = readmodels.table_view(mount.url(PLAYERS_PATH), PLAYERS_TABLE, rows,
                                                 sort=None, params=link_params, label=PAGE.title)
    else:
        context["table"] = readmodels.table_view(
            mount.url(PLAYERS_PATH), PLAYERS_TABLE, rows,
            sort=params.sort_for(PLAYERS_TABLE), direction=params.direction,
            params=link_params, label=PAGE.title)
    context["directory"] = {
        "query": view.query,
        "total": view.total,
        "shown": len(rows),
        "filtered": show != SHOW_ALL,
        "detail_prefix": mount.url(PLAYERS_DETAIL_PREFIX),
        "paging": _paging(carry, show, view),
        "empty_matched": PLAYERS_EMPTY_MATCHED,
        # the New view answers an empty window in its own words: "no player matches this view"
        # would read as a search or a restriction, and this view is neither.
        "empty_view": PLAYERS_EMPTY_NEW if show == SHOW_NEW else PLAYERS_EMPTY_VIEW,
    }
    return context


def add_routes(router: APIRouter) -> APIRouter:
    """Add the Players route to the shell's own router and return it."""
    PAGE.declare()

    @router.get(PLAYERS_PATH, response_class=HTMLResponse, name=f"page-{PLAYERS_TABLE}")
    async def _players_page(request: Request):
        # no-store: the directory is a database read and the roster is live state, so the browser
        # must not serve a stale render when the reader comes back to the page.
        return HTMLResponse(i18n.render(request, "players.html", **await players_context(request)),
                            headers={"Cache-Control": "no-store"})

    return router
