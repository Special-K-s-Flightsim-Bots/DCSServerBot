"""A plugin's web UI pages must survive a WebService restart.

``PluginManager`` registered plugin pages once, when ``load_plugins()`` ran, but ``WebService.stop()``
drops ``self.app``/``self.ui`` and ``start()`` builds a FRESH, empty registrar -- so a WebService that
starts after the plugin load or restarts serves no plugin page, silently. The fix is a module-level
contributor registry (``services.webservice.contributors``): ``PluginManager`` records the
contributors before it looks for a registrar, and ``install_shell()`` replays them onto whatever
registrar it just built. ``core.plugin_manager`` cannot be imported here; the registry/replay seam is
driven for real and the two call sites are pinned structurally.

THE SECOND HALF is the FIRST plugin that ships a page of its own (``plugins/tickets/webui.py``): the
loader finds its contribution, the nav entry carries its group and capability, the gate refuses a
caller without the read on BOTH routes while the sidebar offers nothing, a tokenless POST is refused,
a manager of another queue gets the console's 404 with the same body a missing id gets, and a closed
ticket renders without a composer. Its reads and writes are action doubles that reuse the plugin's
SHIPPED scope policy, so the refusal the page answers is the production one."""
from __future__ import annotations

import ast
import html
import logging
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from core import actions as actions_module
from core.action_results import ActionResult
from conftest import (asgi_client, contributors, create_app, install_shell, permissions,
                      simple_router, stub_identity)
from services.webservice import i18n
from services.webservice.pages import actions as actions_page
from plugins.tickets import policy as tickets_policy
from plugins.tickets import webui as tickets_page
from test_webui_write_pause import (  # noqa: F401 - fixtures are imported by name
    Cluster, build, clean_registry, client, config_dir, sign_in, token_of,
)

PLUGIN_MANAGER_PY = Path(__file__).resolve().parent.parent / "core" / "plugin_manager.py"


def a_plugin_page(registrar):
    """What `plugins/<name>/webui.py::register_pages(registrar)` does (one page, one nav item)."""
    registrar.register_pages("mission", simple_router("/mission/overview", "overview"),
                             nav=[], capabilities={"/mission/overview": permissions.PUBLIC})


@pytest.mark.asyncio
async def test_a_plugin_page_is_reachable_again_after_the_app_is_rebuilt():
    """The restart path: register while plugins are loaded, then `stop()`/`start()` (a fresh app +
    a fresh registrar), and the page must be reachable again."""
    first_app = create_app()
    first = install_shell(first_app, node=None, config={})
    contributors.set_contributors({"mission": a_plugin_page})
    contributors.replay(first)
    async with asgi_client(first_app) as client:
        assert (await client.get("/mission/overview")).status_code == 200

 # stop: self.app = None; start: a brand new application object
    second_app = create_app()
    install_shell(second_app, node=None, config={})
    async with asgi_client(second_app) as client:
        response = await client.get("/mission/overview")
    assert response.status_code == 200, \
        "the plugin page is silently missing after the WebService restarted"


@pytest.mark.asyncio
async def test_pages_registered_before_the_web_service_exists_appear_when_it_starts():
    """On a fresh install the service config (and therefore the WebService) can appear AFTER
    ``load_plugins()`` ran. The contributors are recorded without a registrar and replayed by the first
    shell installed."""
    contributors.set_contributors({"mission": a_plugin_page})   # no WebService yet
    app = create_app()
    install_shell(app, node=None, config={})
    async with asgi_client(app) as client:
        response = await client.get("/mission/overview")
    assert response.status_code == 200, \
        "a plugin page recorded while no WebService existed never became reachable"


@pytest.mark.asyncio
async def test_an_unloaded_plugin_is_not_replayed_back():
    """`unload_plugins()` removes the pages of the plugins it unloads; a later rebuild must not
    resurrect them from the registry."""
    contributors.set_contributors({"mission": a_plugin_page})
    install_shell(create_app(), node=None, config={})

    assert contributors.unregister_contributor("mission") is True    # unload_plugins()

    app = create_app()
    registrar = install_shell(app, node=None, config={})
    assert "mission" not in registrar.owners
    async with asgi_client(app) as client:
        assert (await client.get("/mission/overview")).status_code == 404


def test_replaying_twice_on_one_registrar_does_not_register_twice():
    """The replay is idempotent: an owner that is already registered is skipped, so reinstalling a
    shell (or replaying by hand) cannot hit the registrar's "already registered" refusal."""
    app = create_app()
    registrar = install_shell(app, node=None, config={})
    contributors.set_contributors({"mission": a_plugin_page})
    assert contributors.replay(registrar) == ["mission"]
    assert contributors.replay(registrar) == []
    assert registrar.owners.count("mission") == 1


def test_a_failing_contributor_does_not_stop_the_shell():
    """One broken plugin must not take the shell (and therefore the bot) down with it."""
    def broken(registrar):
        raise RuntimeError("broken plugin")

    app = create_app()
    contributors.set_contributors({"broken": broken, "mission": a_plugin_page})
    registrar = install_shell(app, node=None, config={})
    assert "mission" in registrar.owners
    assert "broken" not in registrar.owners


# structural pins for the registry/replay seam

def _functions(path: Path, class_name: str) -> dict[str, ast.AST]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {item.name: item
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef) and node.name == class_name
            for item in node.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _called_names(function: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            target = node.func
            if isinstance(target, ast.Attribute):
                names.add(target.attr)
            elif isinstance(target, ast.Name):
                names.add(target.id)
    return names


def test_plugin_manager_records_the_contributors_and_drops_them_on_unload():
    """`core/plugin_manager.py` cannot be imported in this environment (see the module docstring),
    so the two call sites that make the registry live are pinned structurally. If this fails,
    re-read `_load_webui_pages()`/`_unload_webui_pages()` by hand: the failure mode it guards is
    plugin pages that are registered into a live registrar only, and therefore lost on restart."""
    functions = _functions(PLUGIN_MANAGER_PY, "PluginManager")
    assert {"_load_webui_pages", "_unload_webui_pages"} <= set(functions), \
        "PluginManager no longer has the expected web UI methods - re-check by hand"
    assert "set_contributors" in _called_names(functions["_load_webui_pages"]), \
        "_load_webui_pages() must record the contributors (that is what a fresh registrar replays)"
    assert "unregister_contributor" in _called_names(functions["_unload_webui_pages"]), \
        "_unload_webui_pages() must drop them, or a rebuilt app resurrects an unloaded plugin"


# --------------------------------------------------------------------------
# the ticket desk's page — the first plugin that ships one
# --------------------------------------------------------------------------
OPEN_ID = 1285
CLOSED_ID = 1271
OTHER_ID = 1300

OPEN_TICKET = {
    "id": OPEN_ID, "ticket_type": "ban", "scope_token": "Host A", "site_key": "guards",
    "subject": "Kicked from Syria '82 for a taxiway collision", "reporter_key": "discord:42",
    "reporter_discord_id": 42, "reporter_name": "nash", "reporter_ucid": None, "status": "open",
    "opened_at": "2025-12-12T20:41:00", "updated_at": "2025-12-12T21:02:00", "closed_at": None,
    "closed_by": None, "resolution": None, "discord_channel_id": None, "discord_guild_id": None,
}

CLOSED_TICKET = {
    **OPEN_TICKET, "id": CLOSED_ID, "subject": "Ban after a runway collision", "status": "closed",
    "opened_at": "2025-12-09T18:02:00", "updated_at": "2025-12-09T18:35:00",
    "closed_at": "2025-12-09T18:35:00", "closed_by": "Kestrel",
    "resolution": "The ban is three days and the track explains it.",
}

OTHER_TICKET = {
    **OPEN_TICKET, "id": OTHER_ID, "scope_token": "Host B", "site_key": "nordic",
    "subject": "Cannot hear anyone on the radio",
}

OPEN_MESSAGES = [
    {"id": 1, "ticket_id": OPEN_ID, "author_key": "discord:42", "author_name": "nash",
     "author_kind": "reporter", "hidden": False, "body": "I was kicked while taxiing.",
     "source": "discord", "discord_message_id": 900, "created_at": "2025-12-12T20:41:00"},
    {"id": 2, "ticket_id": OPEN_ID, "author_key": "local:kestrel", "author_name": "Kestrel",
     "author_kind": "staff", "hidden": True,
     "body": "He cut the queue; keep an eye on the next one.",
     "source": "web", "discord_message_id": None, "created_at": "2025-12-12T21:02:00"},
    {"id": 3, "ticket_id": OPEN_ID, "author_key": "local:kestrel", "author_name": "Kestrel",
     "author_kind": "staff", "hidden": False, "body": "The ban is lifted.",
     "source": "web", "discord_message_id": None, "created_at": "2025-12-12T21:10:00"},
]


class _Stub:
    """The action seam's doubles, with the SHIPPED scope policy behind the get refusal."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.tickets: dict[int, dict] = {OPEN_ID: dict(OPEN_TICKET),
                                        CLOSED_ID: dict(CLOSED_TICKET),
                                        OTHER_ID: dict(OTHER_TICKET)}
        self.messages: dict[int, list[dict]] = {OPEN_ID: [dict(row) for row in OPEN_MESSAGES],
                                                CLOSED_ID: [], OTHER_ID: []}
        self.unread: set[int] = {OPEN_ID}
        self.refuse: dict[int, str] | None = None
        #: a read that FAILS: every ``list_tickets`` answer, or only the one carrying a search term
        self.fail_read: str | None = None
        self.fail_query: str | None = None
        #: the roster `ticket_staff` answers — the queue's own role members, by identity and name
        self.staff: list[dict] = [{"key": "discord:7", "name": "Kestrel"},
                                  {"key": "discord:8", "name": "Vale"}]

    async def list_tickets(self, ctx, **kwargs):
        self.calls.append(("list_tickets", kwargs))
        if self.fail_read:
            return ActionResult(success=False, message=self.fail_read)
        if self.fail_query and kwargs.get("query"):
            return ActionResult(success=False, message=self.fail_query)
        statuses = kwargs.get("statuses")
        status = kwargs.get("status", "open")
        if statuses is None:
            rows = [row for row in self.tickets.values() if row["status"] == status]
        else:
            rows = [row for row in self.tickets.values() if row["status"] in set(statuses)]
        #: the figures a real COUNT statement answers: every status, over the whole scoped desk
        desk = list(self.tickets.values())
        term = str(kwargs.get("query") or "").strip().lower()
        if term:
            rows = [row for row in rows
                    if term in str(row.get("reporter_name") or "").lower()
                    or term in str(row.get("reporter_ucid") or "").lower()
                    or term in str(row.get("reporter_discord_id") or "")]
        rows = sorted(rows, key=lambda row: (str(row.get("updated_at") or row.get("opened_at")),
                                             row["id"]), reverse=True)
        if not tickets_policy.scope_unrestricted(tickets_policy.scope_of(ctx)):
            allowed = tickets_policy.visible_tokens(
                tickets_policy.scope_of(ctx), [row["scope_token"] for row in self.tickets.values()])
            rows = [row for row in rows if row["scope_token"] in allowed]
            desk = [row for row in desk if row["scope_token"] in allowed]
        limit = kwargs.get("limit")
        if isinstance(limit, int) and not isinstance(limit, bool):
            rows = rows[:limit]
        data: dict = {"tickets": rows}
        if kwargs.get("counts"):
            counts = {name: 0 for name in ("open", "accepted", "closed")}
            for row in desk:
                counts[row["status"]] = counts.get(row["status"], 0) + 1
            counts["all"] = sum(counts[name] for name in ("open", "accepted", "closed"))
            data["counts"] = counts
        return ActionResult(success=True, data=data)

    async def get_ticket(self, ctx, **kwargs):
        self.calls.append(("get_ticket", kwargs))
        ticket = self.tickets.get(int(kwargs.get("ticket_id") or 0))
        if ticket is None or tickets_policy.authorize(ctx, ticket) is not None:
            return ActionResult(success=False, message=tickets_policy.TICKET_NOT_FOUND)
        return ActionResult(success=True, data={
            "ticket": ticket, "messages": self.messages.get(ticket["id"], []), "mine": False})

    async def ticket_transcript(self, ctx, **kwargs):
        self.calls.append(("ticket_transcript", kwargs))
        ticket = self.tickets.get(int(kwargs.get("ticket_id") or 0))
        if ticket is None or tickets_policy.authorize(ctx, ticket) is not None:
            return ActionResult(success=False, message=tickets_policy.TICKET_NOT_FOUND)
        return ActionResult(success=True, data={"ticket": ticket,
                                                "messages": self.messages.get(ticket["id"], []),
                                                "frozen": bool(ticket.get("closed_at"))})

    async def ticket_unread(self, ctx, **kwargs):
        self.calls.append(("ticket_unread", kwargs))
        return ActionResult(success=True, data={"tickets": [{"id": key} for key in self.unread],
                                                "viewer": "local:kestrel"})

    async def ticket_types(self, ctx, **kwargs):
        self.calls.append(("ticket_types", kwargs))
        return ActionResult(success=True, data={"types": [
            {"id": "ban", "label": "Ban appeal", "help": "Please attach the ban reason."},
            {"id": "bug", "label": "Bug report", "help": "Something is broken."}]})

    async def ticket_staff(self, ctx, **kwargs):
        self.calls.append(("ticket_staff", kwargs))
        ticket = self.tickets.get(int(kwargs.get("ticket_id") or 0))
        if ticket is None or tickets_policy.authorize(ctx, ticket) is not None:
            return ActionResult(success=False, message=tickets_policy.TICKET_NOT_FOUND)
        return ActionResult(success=True, data={"staff": [dict(row) for row in self.staff]})

    async def post_ticket_reply(self, ctx, **kwargs):
        self.calls.append(("post_ticket_reply", kwargs))
        if self.refuse:
            return ActionResult(success=False, message="That did not land.",
                                data={"audit": "recorded"})
        return ActionResult(success=True, message="Your reply was added to ticket #1285.",
                            data={"audit": "recorded"})

    async def close_ticket(self, ctx, **kwargs):
        self.calls.append(("close_ticket", kwargs))
        if self.refuse:
            return ActionResult(success=False, message="That did not land.",
                                data={"audit": "recorded"})
        return ActionResult(success=True, message="Ticket #1285 has been closed.",
                            data={"audit": "recorded"})

    async def forward_ticket(self, ctx, **kwargs):
        self.calls.append(("forward_ticket", kwargs))
        if self.refuse:
            return ActionResult(success=False, message="That did not land.",
                                data={"audit": "recorded"})
        return ActionResult(success=True,
                            message=f"Ticket #{kwargs.get('ticket_id')} is now held by "
                                    f"{kwargs.get('to_name')}.",
                            data={"audit": "recorded"})


READS = ("list_tickets", "get_ticket", "ticket_transcript", "ticket_unread", "ticket_types",
         "ticket_staff")
WRITES = ("post_ticket_reply", "close_ticket", "forward_ticket")


def _install(stub: _Stub) -> None:
    for name in READS:
        actions_module._ACTIONS[name] = getattr(stub, name)
        actions_module._ACTION_KINDS[name] = "read"
    for name in WRITES:
        actions_module._ACTIONS[name] = getattr(stub, name)
        actions_module._ACTION_KINDS[name] = "write"


@pytest.fixture(autouse=True)
def clean_contributors():
    """The contributor registry is process state: this file's page must not leak into another test."""
    contributors.set_contributors({})
    yield
    contributors.set_contributors({})


def _app(config_dir, stub: _Stub, *, registered: bool = True):
    """A real application with the ticket desk's contributor registered, as ``PluginManager`` does."""
    if registered:
        contributors.set_contributors({tickets_page.OWNER: tickets_page.register_pages})
    app = build(config_dir, Cluster([]))
    _install(stub)
    return app


# --------------------------------------------------- the loader, the nav and the declaration

def test_the_loader_finds_the_contribution_and_the_shell_registers_it(config_dir):
    """`PluginManager` records ``plugins/tickets/webui.py::register_pages``; the shell replays it."""
    contributors.set_contributors({tickets_page.OWNER: tickets_page.register_pages})
    app = build(config_dir, Cluster([]))
    registrar = app.state.webui_registrar
    assert tickets_page.OWNER in registrar.owners
    assert tickets_page.INBOX_PATH in registrar.page_paths


def test_the_nav_item_carries_the_control_group_and_its_capability(config_dir):
    contributors.set_contributors({tickets_page.OWNER: tickets_page.register_pages})
    app = build(config_dir, Cluster([]))
    items = [item for item in app.state.webui_registrar.nav
             if item.capability == tickets_page.CAPABILITY_VIEW]
    assert items, "the ticket desk contributed no nav item"
    assert items[0].group == "Control"
    assert items[0].url == tickets_page.INBOX_PATH
    assert items[0].label == tickets_page.NAV_LABEL


def test_both_capabilities_are_scope_granted_and_placed_in_the_access_matrix():
    declared = tickets_page.capabilities()
    assert set(declared.values()) == {tickets_page.CAPABILITY_VIEW, tickets_page.CAPABILITY_CLOSE}
    for name in (tickets_page.CAPABILITY_VIEW, tickets_page.CAPABILITY_CLOSE):
        assert permissions.roles_for_capability(name) == ("Admin", "DCS Admin"), name
        assert permissions.scope_grants(name) is True, name
    from services.webservice.pages import access as access_page

    grouped = {capability for _label, members in access_page.GROUPS for capability in members}
    for name in (tickets_page.CAPABILITY_VIEW, tickets_page.CAPABILITY_CLOSE):
        assert name in grouped, f"{name} is not placed in the access matrix"
        assert access_page.DESCRIPTIONS.get(name), f"{name} has no description"


@pytest.mark.asyncio
async def test_a_caller_without_the_capability_is_refused_on_both_routes_and_the_nav_hides_it(
        config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    stub_identity({"GameMaster"})
    async with client(app) as http:
        inbox = await http.get(tickets_page.INBOX_PATH)
        ticket = await http.get(tickets_page.TICKET_PATH.format(ticket_id=OPEN_ID))
    assert inbox.status_code == 403, "the inbox answered a caller without tickets.view"
    assert ticket.status_code == 403, "the ticket page answered a caller without tickets.view"
    offered = permissions.visible_nav(app.state.webui_registrar.nav, {"GameMaster"})
    assert tickets_page.INBOX_PATH not in [item.url for item in offered], \
        "the sidebar offered a door the gate refuses"
    allowed = permissions.visible_nav(app.state.webui_registrar.nav, {"Admin"})
    assert tickets_page.INBOX_PATH in [item.url for item in allowed]


@pytest.mark.asyncio
async def test_a_post_without_the_csrf_token_is_refused(config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        reply = await http.post(tickets_page.REPLY_PATH.format(ticket_id=OPEN_ID),
                                data={tickets_page.BODY_FIELD: "hello"})
        closed = await http.post(tickets_page.CLOSE_PATH.format(ticket_id=OPEN_ID),
                                 data={tickets_page.RESOLUTION_FIELD: "done"})
    assert reply.status_code == 403, "a tokenless reply reached the page"
    assert closed.status_code == 403, "a tokenless close reached the page"
    assert "post_ticket_reply" not in dict(stub.calls)
    assert "close_ticket" not in dict(stub.calls)


@pytest.mark.asyncio
async def test_an_oversized_reply_is_refused_before_the_form_is_parsed(config_dir, clean_registry):
    """The DECLARED length is refused first: the notice, and the action never reached.

    The body is deliberately unparseable, so a route that read the form would answer the framework's
    400 instead of this notice — and a spooled part is what the cap exists to prevent.
    """
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        oversized = http.build_request(
            "POST", tickets_page.REPLY_PATH.format(ticket_id=OPEN_ID),
            headers={"content-length": str(tickets_page.body_cap() + 4096),
                     "content-type": "multipart/form-data; boundary=xxxxxxxx"},
            content=b"--xxxxxxxx\r\nnot a part this page may read\r\n--xxxxxxxx--\r\n")
        response = await http.send(oversized)
        landed = await _ticket(http)
    assert response.status_code == 303, f"an oversized reply answered {response.status_code}"
    assert urlsplit(response.headers["location"]).path == tickets_page.TICKET_PATH.format(
        ticket_id=OPEN_ID), "the refusal did not return to its own ticket"
    assert tickets_page.TOO_LARGE in landed.text, "the notice does not carry the refusal sentence"
    assert "post_ticket_reply" not in dict(stub.calls), "an oversized body reached the action"


# --------------------------------------------------------------------------- the inbox

async def _inbox(http):
    reply = await http.get(tickets_page.INBOX_PATH)
    assert reply.status_code == 200, reply.text[:600]
    return reply.text


@pytest.mark.asyncio
async def test_the_inbox_renders_the_rows_the_read_returned(config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _inbox(http)
    assert OPEN_TICKET["subject"] in html.unescape(body)
    assert "Ban appeal" in body, "the configured type label is not drawn"
    assert f'href="/tickets/{OPEN_ID}"' in body, "the row does not link to its ticket"
    assert "nash" in body
    # a read-only page: the inbox offers no write at all
    assert "/reply" not in body and "/close" not in body
    read = [kwargs for name, kwargs in stub.calls if name == "list_tickets"]
    assert len(read) == 1, f"the inbox read its rows {len(read)} times"
    assert read[0]["statuses"] == list(tickets_page.STATUSES), \
        "the inbox did not read every status"
    # the rows sit in the live target, and the page hands the console's own script its two addresses
    assert f'id="{tickets_page.ROWS_TARGET}"' in body, "the rows are not inside the live swap target"
    assert "/static/shell.js" in body, "the inbox does not load the console's live script"
    assert tickets_page.STREAM_PATH in body, "the inbox handed the stream no address"
    assert tickets_page.ROWS_PATH in body, "the inbox handed the polling fallback no address"


@pytest.mark.asyncio
async def test_the_inbox_reads_its_rows_once_and_takes_the_figures_from_the_same_read(
        config_dir, clean_registry):
    """ONE read for the whole inbox; the four figures ride it as the read's own COUNT.

    A status read per chip was three statements for one page. The single read asks for every status
    at once (``statuses``) beside ``counts``, so one call answers one page of rows and one figure per
    status and one for everything — and the queue total is still open+accepted.
    """
    stub = _stub_with_accepted()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = html.unescape(await _inbox(http))
    asks = [kwargs for name, kwargs in stub.calls if name == "list_tickets"]
    assert len(asks) == 1, f"the inbox read its rows {len(asks)} times"
    assert asks[0]["statuses"] == list(tickets_page.STATUSES), asks[0]
    assert "status" not in asks[0], "one status was still asked for beside the several"
    assert asks[0]["counts"] is True, "the figures were not asked for beside the rows"
    # two open (OPEN_ID and OTHER_ID), one accepted, one closed: four in all
    for word, figure in ((tickets_page.OPEN_WORD, 2), (tickets_page.ACCEPTED_WORD, 1),
                         (tickets_page.CLOSED_WORD, 1), (tickets_page.ALL_LABEL, 4)):
        assert f"{word} <span>{figure}</span>" in body, f"the {word!r} figure is not {figure}"
    assert tickets_page.SHOWN_COUNT.format(shown=3, total=3) in body, \
        "the queue total is not open+accepted"


@pytest.mark.asyncio
async def test_the_chip_figures_survive_a_desk_larger_than_the_page_bound(config_dir,
                                                                        clean_registry):
    """250 open, 3 accepted, 1 closed: the chips state the DESK, the rows stay one page of 200."""
    stub = _Stub()
    stub.tickets.clear()
    stub.messages.clear()
    stub.unread.clear()
    _bulk(stub, status="open", count=250, first_id=5000)
    _bulk(stub, status="accepted", count=3, first_id=6000)
    _bulk(stub, status="closed", count=1, first_id=900)
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = html.unescape(await _inbox(http))
    for word, figure in ((tickets_page.OPEN_WORD, 250), (tickets_page.ACCEPTED_WORD, 3),
                         (tickets_page.CLOSED_WORD, 1), (tickets_page.ALL_LABEL, 254)):
        assert f"{word} <span>{figure}</span>" in body, f"the {word!r} figure is not {figure}"
    # the rows are one page: MAX_PAGE of them, and the sentence says how many of how many
    assert body.count('<td class="num mono">') == 2 * tickets_page.MAX_PAGE, \
        "the page did not draw exactly one page of rows"
    assert tickets_page.SHOWN_COUNT.format(
        shown=tickets_page.MAX_PAGE, total=250 + 3) in body, \
        "the queue total is the window instead of open+accepted"
    reads = [kwargs for name, kwargs in stub.calls if name == "list_tickets"]
    assert len(reads) == 1, f"the plain render made {len(reads)} list reads"
    assert reads[0]["counts"] is True, "the one read did not ask for the figures"


@pytest.mark.asyncio
async def test_a_viewer_with_no_tickets_gets_four_zeros_and_no_rows(config_dir, clean_registry):
    """An empty desk: every chip figure present and 0, the list empty, and the desk's own word."""
    stub = _Stub()
    stub.tickets.clear()
    stub.messages.clear()
    stub.unread.clear()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = html.unescape(await _inbox(http))
    for word in (tickets_page.OPEN_WORD, tickets_page.ACCEPTED_WORD, tickets_page.CLOSED_WORD,
                 tickets_page.ALL_LABEL):
        assert f"{word} <span>0</span>" in body, f"the {word!r} figure is not 0"
    assert tickets_page.EMPTY_DESK in body, "an empty desk did not say so"
    assert '<td class="num mono">' not in body, "an empty desk drew a row"


@pytest.mark.asyncio
async def test_a_failed_desk_read_says_so_instead_of_showing_an_empty_desk(config_dir,
                                                                         clean_registry):
    """A read that failed renders its OWN message: an empty desk would be a phantom.

    The operator chased a search that rendered as "no ticket found" for two rounds while the
    statement was being refused by the driver. The band above the rows carries the action's message,
    and the rows area says the desk was not read — never that nothing was filed.
    """
    stub = _Stub()
    stub.fail_read = "the ticket list could not be read: the statement was refused"
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = html.unescape(await _inbox(http))

    assert stub.fail_read in body, "the read's own message is not on the page"
    assert 'class="notice bad"' in body, "the failure did not land in the notice band"
    assert tickets_page.EMPTY_DESK not in body, "a failed read rendered as an empty desk"
    assert tickets_page.READ_FAILED in body, "the rows area did not state that the read failed"


@pytest.mark.asyncio
async def test_a_failed_search_read_says_so_and_never_reads_as_no_such_ticket(config_dir,
                                                                            clean_registry):
    """A search whose statement the driver refuses: its message, not "no ticket matches this view"."""
    stub = _Stub()
    stub.fail_query = "only '%s' are allowed as placeholders, got '%''"
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = html.unescape((await http.get(tickets_page.INBOX_PATH + "?q=nash")).text)

    assert "got '%''" in body, "the search's own refusal is not on the page"
    assert 'class="notice bad"' in body, "the refusal did not land in the notice band"
    assert tickets_page.EMPTY_VIEW not in body, "a failed search read as a view with no matches"
    assert tickets_page.EMPTY_DESK not in body, "a failed search read as an empty desk"


@pytest.mark.asyncio
async def test_a_search_render_still_shows_the_true_totals(config_dir, clean_registry):
    """A search narrows the ROWS; the figures beside them stay the desk's own, once."""
    stub = _Stub()
    stub.tickets.clear()
    stub.messages.clear()
    stub.unread.clear()
    _bulk(stub, status="open", count=250, first_id=5000)
    _bulk(stub, status="accepted", count=3, first_id=6000)
    _bulk(stub, status="closed", count=1, first_id=900)
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = html.unescape((await http.get(tickets_page.INBOX_PATH + "?q=Reporter 5010")).text)
    assert "seeded 5010" in body, "the search did not find its ticket"
    assert f"{tickets_page.ALL_LABEL} <span>254</span>" in body, \
        "the figures beside a search are the window, not the desk"
    reads = [kwargs for name, kwargs in stub.calls if name == "list_tickets"]
    assert len(reads) == 2, f"the search render made {len(reads)} list reads"
    assert [bool(kwargs.get("counts")) for kwargs in reads] == [True, False], \
        "the coverage count must ride the desk read only, never be taken twice in a render"


@pytest.mark.asyncio
async def test_the_unread_mark_is_a_shape_a_bold_subject_and_a_column_head(config_dir, clean_registry):
    """Colour alone would fail a grey-scale reader: the mark is filled against hollow, plus bold."""
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _inbox(http)
    assert ">New<" in body, "the unread column head is gone"
    assert "&#9632;" in body, "the unread mark (a filled square) is missing"
    assert f"<strong><a href=\"/tickets/{OPEN_ID}\">" in body, "the unread subject is not bold"
    # the counts sit in the chip row
    assert tickets_page.NEW_COUNT.format(count=1) in body, "the new count is not composed"


@pytest.mark.asyncio
async def test_the_status_and_type_chips_are_get_links_carrying_the_other_filters(
        config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _inbox(http)
        # one filter in force: the OTHER chips keep it, so switching one never drops the other
        narrowed = await http.get(tickets_page.INBOX_PATH + "?type=ban")
    assert narrowed.status_code == 200
    assert 'href="/tickets?status=open"' in body
    assert 'href="/tickets?status=closed"' in body
    assert 'href="/tickets?status=all"' in body, "there is no chip that lifts the status filter"
    # the OPENING view is the queue, and an absent `status` IS it — so a chip that keeps it writes
    # no status of its own, and a chip that narrows still carries the type in force
    assert 'href="/tickets?type=ban"' in body, "the type chips are not links"
    assert 'href="/tickets?status=closed&amp;type=ban"' in narrowed.text, \
        "the status chip dropped the type in force"
    assert 'href="/tickets?status=all&amp;type=ban"' in narrowed.text


@pytest.mark.asyncio
async def test_the_selected_type_narrows_the_rows_the_read_returned(config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        narrowed = await http.get(tickets_page.INBOX_PATH + "?type=bug")
    assert narrowed.status_code == 200
    assert OPEN_TICKET["subject"] not in html.unescape(narrowed.text), "a filtered-out row is still drawn"
    assert tickets_page.EMPTY_VIEW in narrowed.text


@pytest.mark.asyncio
async def test_the_site_filter_appears_only_for_two_distinct_labels(config_dir, clean_registry):
    """One option is noise, so the chip row appears from the SECOND distinct non-empty label."""
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        stub.tickets[OTHER_ID]["site_key"] = None
        one = await _inbox(http)
        stub.tickets[OTHER_ID]["site_key"] = "nordic"
        two = await _inbox(http)
    assert one.count(">Site<") == 1, "the site filter is drawn for a single label"
    assert "guards" in one, "the row's site label is not printed"
    assert two.count(">Site<") == 2, "the site filter is missing with two distinct labels"
    assert ">nordic<" in two, "the second site label is not offered"


@pytest.mark.asyncio
async def test_a_row_without_a_site_label_is_drawn_without_one_and_never_fails(
        config_dir, clean_registry):
    """A row may carry no site label at all: it then draws none, and the page still renders."""
    stub = _Stub()
    for ticket in stub.tickets.values():
        ticket["site_key"] = None
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _inbox(http)
    assert OPEN_TICKET["subject"] in html.unescape(body)
    assert tickets_page.SITE_GROUP not in body
    assert ">Site<" not in body, "the site column is drawn for rows that carry no label"


# ----------------------------------------------------------------------- the ticket page

async def _ticket(http, ticket_id=OPEN_ID, query=""):
    reply = await http.get(tickets_page.TICKET_PATH.format(ticket_id=ticket_id) + query)
    return reply


def _doors(page: str) -> dict[str, str]:
    """The door word printed beside each message body of a rendered ticket page, keyed by the body."""
    pairs = re.findall(r'<span class="tag">.*?</span>\s*<span class="sub">(.*?)</span>'  # the kind tag
                       r'.*?<p>(.*?)</p>', page, re.S)                                  # then the body
    return {body.strip(): door for door, body in pairs}


@pytest.mark.asyncio
async def test_the_page_shows_the_thread_the_facts_and_the_composer(config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        reply = await _ticket(http)
    assert reply.status_code == 200, reply.text[:600]
    body = html.unescape(reply.text)
    assert OPEN_TICKET["subject"] in body
    assert "I was kicked while taxiing." in body
    assert "by Discord" in body and "by the website" in body
    # the staff note is an enclosure with its own label, never a colour
    assert tickets_page.NOTE_TAG in body
    assert "He cut the queue" in body, "a staff note is missing on the console's own page"
    assert f'action="/tickets/{OPEN_ID}/reply"' in body
    assert f'action="/tickets/{OPEN_ID}/close"' in body
    assert "data-async" in body, "a write form lost its background submit"


@pytest.mark.asyncio
async def test_each_door_prints_its_own_word_and_an_unknown_one_is_the_website(
        config_dir, clean_registry):
    """The door a row stores is the word its thread prints; an unknown/absent one is the website."""
    stub = _Stub()
    stub.messages[OPEN_ID] = [
        {"id": 21, "ticket_id": OPEN_ID, "author_key": "discord:42", "author_name": "nash",
         "author_kind": "reporter", "hidden": False, "body": "Sent by Discord.",
         "source": "discord", "created_at": "2025-12-12T20:41:00"},
        {"id": 22, "ticket_id": OPEN_ID, "author_key": "local:kestrel", "author_name": "Kestrel",
         "author_kind": "staff", "hidden": False, "body": "Typed in the console.",
         "source": "console", "created_at": "2025-12-12T21:02:00"},
        {"id": 23, "ticket_id": OPEN_ID, "author_key": "local:kestrel", "author_name": "Kestrel",
         "author_kind": "staff", "hidden": False, "body": "Written on the site.",
         "source": "web", "created_at": "2025-12-12T21:10:00"},
        {"id": 24, "ticket_id": OPEN_ID, "author_key": "local:kestrel", "author_name": "Kestrel",
         "author_kind": "staff", "hidden": False, "body": "Door not recorded.",
         "source": "carrier-pigeon", "created_at": "2025-12-12T21:20:00"},
        {"id": 25, "ticket_id": OPEN_ID, "author_key": "local:kestrel", "author_name": "Kestrel",
         "author_kind": "staff", "hidden": False, "body": "No source at all.",
         "created_at": "2025-12-12T21:30:00"},
    ]
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        english = html.unescape((await _ticket(http)).text)
        http.cookies.set(i18n.COOKIE_NAME, "de")
        german = html.unescape((await _ticket(http)).text)
    assert _doors(english) == {
        "Sent by Discord.": "by Discord",
        "Typed in the console.": "by the console",
        "Written on the site.": "by the website",
        "Door not recorded.": "by the website",
        "No source at all.": "by the website",
    }
    assert _doors(german) == {
        "Sent by Discord.": "über Discord",
        "Typed in the console.": "über die Konsole",
        "Written on the site.": "über die Website",
        "Door not recorded.": "über die Website",
        "No source at all.": "über die Website",
    }, "the console's own word is not in the shipped catalogs"


@pytest.mark.asyncio
async def test_the_note_switch_turns_the_composer_into_the_note(config_dir, clean_registry):
    """The switch is a BUTTON inside the form: its state is a class and a disabled hidden field.

    A browser with scripting runs ``/static/tickets-note.js``, which flips exactly these three
    things; a browser without one keeps the ``?note=1`` link in the template's ``<noscript>``.
    """
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        plain = await _ticket(http)
        note = await _ticket(http, query="?note=1")
    assert tickets_page.NOTE_OFF in plain.text
    # the field is ALWAYS in the form: it is what the script enables, and a disabled field is not
    # submitted — so the plain composer still posts no flag
    assert 'name="hidden" value="1" data-note-flag disabled' in plain.text, \
        "the plain composer's hidden flag is not the disabled one the script enables"
    assert tickets_page.NOTE_ON in note.text
    assert 'name="hidden" value="1" data-note-flag>' in note.text, "the note mode posts a disabled flag"
    assert 'class="st-sw on"' in note.text, "the switch is not lit in note mode"
    assert tickets_page.NOTE_SEND in note.text
    assert "/static/tickets-note.js" in note.text, "the note switch ships no script"


def test_the_note_switch_is_a_button_and_carries_no_page_url():
    """A control that carries a URL re-requests the page — and the draft typed into it is gone.

    The composer moved into ``_compose.html`` (the slot the live tick redraws when a record settles),
    so the pin reads the file that now carries the markup — one partial, not a copy of the page.
    """
    template = (tickets_page.TEMPLATE_DIR / "_compose.html").read_text(encoding="utf-8")
    switch = re.search(r"<button[^>]*data-note-switch[^>]*>", template)
    assert switch, "the staff-note switch is not a button"
    assert "href" not in switch.group(0), "the note switch still carries a page URL"
    assert "?note=" not in switch.group(0)
    assert "aria-pressed" in switch.group(0), "the switch states no pressed state"
    assert "<noscript>" in template, "a scriptless browser lost the mode switch entirely"
    page = (tickets_page.TEMPLATE_DIR / "ticket.html").read_text(encoding="utf-8")
    assert '{% include "tickets/_compose.html" %}' in page, \
        "the page no longer draws the composer through the partial this pin reads"


@pytest.mark.asyncio
async def test_a_closed_ticket_replaces_the_composer_and_offers_the_archive(
        config_dir, clean_registry):
    """A closed ticket takes no reply: no composer, no textarea — the closure band instead."""
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        reply = await _ticket(http, CLOSED_ID)
    assert reply.status_code == 200, reply.text[:600]
    body = reply.text
    assert f'action="/tickets/{CLOSED_ID}/reply"' not in body, "the closed ticket has a composer"
    assert "<textarea" not in body, "the closed ticket still draws a reply box"
    assert f'action="/tickets/{CLOSED_ID}/close"' not in body, "the closed ticket offers Close again"
    assert tickets_page.CLOSED_NOTE in body
    assert "Kestrel" in body and CLOSED_TICKET["resolution"] in body
    assert tickets_page.ARCHIVE_NOTE in body, "the archive section is missing"
    transcript = [name for name, _kwargs in stub.calls if name == "ticket_transcript"]
    assert transcript == ["ticket_transcript"], "the closed page did not read the frozen record"


@pytest.mark.asyncio
async def test_a_manager_of_another_queue_gets_the_console_404_not_a_403(config_dir, clean_registry):
    """Not-yours and no-such-id answer the SAME body, so a queue cannot be enumerated."""
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        # specialk is Admin: make the caller a manager of Host A only
        stub_identity({"DCS Admin"}, scope=_restricted("Host A"))
        mine = await _ticket(http, OPEN_ID)
        other = await _ticket(http, OTHER_ID)
        missing = await _ticket(http, 999999)
        inbox = await _inbox(http)
    assert mine.status_code == 200, "a manager lost their own queue's ticket"
    assert other.status_code == 404, f"another queue answered {other.status_code}"
    assert missing.status_code == 404
    assert other.text == missing.text, "an out-of-scope id is distinguishable from a missing one"
    assert tickets_page.UNKNOWN_TICKET in other.text
    assert OTHER_TICKET["subject"] not in html.unescape(inbox), "the inbox lists another queue's ticket"


def _restricted(*tokens):
    from services.webservice.scope import Scope

    return Scope.restricted(set(tokens))


@pytest.mark.asyncio
async def test_a_reply_posts_through_the_action_and_returns_with_its_notice(
        config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        page = await _ticket(http)
        reply = await http.post(tickets_page.REPLY_PATH.format(ticket_id=OPEN_ID),
                                data={"_csrf_token": token_of(page.text),
                                      tickets_page.BODY_FIELD: "Thanks, on it."})
        landed = await _ticket(http)
    assert reply.status_code == 303
    assert urlsplit(reply.headers["location"]).path == tickets_page.TICKET_PATH.format(
        ticket_id=OPEN_ID), "the reply did not return to its own ticket"
    assert dict(stub.calls)["post_ticket_reply"] == {"ticket_id": OPEN_ID,
                                                     "body": "Thanks, on it.",
                                                     "hidden": False}
    assert "Your reply was added to ticket #1285." in landed.text


@pytest.mark.asyncio
async def test_the_note_mode_post_reaches_the_action_as_hidden(config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        page = await _ticket(http, query="?note=1")
        reply = await http.post(tickets_page.REPLY_PATH.format(ticket_id=OPEN_ID),
                                data={"_csrf_token": token_of(page.text),
                                      tickets_page.BODY_FIELD: "internal only",
                                      tickets_page.HIDDEN_FIELD: "1"})
    assert reply.status_code == 303
    assert dict(stub.calls)["post_ticket_reply"]["hidden"] is True


@pytest.mark.asyncio
async def test_the_close_control_posts_the_reason_and_returns_to_the_ticket(
        config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        page = await _ticket(http)
        reply = await http.post(tickets_page.CLOSE_PATH.format(ticket_id=OPEN_ID),
                                data={"_csrf_token": token_of(page.text),
                                      tickets_page.RESOLUTION_FIELD: "Lifted on the 16th."})
        landed = await _ticket(http)
    assert reply.status_code == 303
    assert urlsplit(reply.headers["location"]).path == tickets_page.TICKET_PATH.format(
        ticket_id=OPEN_ID)
    assert dict(stub.calls)["close_ticket"]["resolution"] == "Lifted on the 16th."
    assert "Ticket #1285 has been closed." in landed.text


# ---------------------------------------------------- the composer, the facts and the file rows

@pytest.mark.asyncio
async def test_the_composer_stacks_its_label_above_a_full_tall_field(config_dir, clean_registry):
    """The label is a BLOCK above the field, the field is ten rows, and the send sits under it."""
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = html.unescape((await _ticket(http)).text)
    label = body.index('class="compose-label" for="reply-body"')
    field = body.index('<textarea class="field" id="reply-body"')
    send = body.index('data-note-send')
    assert label < field < send, "the composer is not label, field, then send"
    assert 'rows="10"' in body, "the reply field is not the tall one"
    assert '<label class="compose-label" for="reply-body">' in body, \
        "the composer's label is not a label element above the field"
    # the close card's reason lines up with it: the same label class, a field of its own
    close_label = body.index('class="compose-label" for="close-reason"')
    assert close_label > send
    assert '<textarea class="field" id="close-reason"' in body, \
        "the close reason is not a field tall enough for a sentence"
    assert 'rows="3"' in body[close_label:], "the close reason is not two to three rows"
    assert tickets_page.CLOSE_WARNING in body, "the close card does not say the files are deleted"
    assert body.index(tickets_page.CLOSE_WARNING) < body.index(tickets_page.CLOSE_GO), \
        "the close warning is not stated before the press"


@pytest.mark.asyncio
async def test_the_thread_prints_one_row_per_file_with_a_download(config_dir, clean_registry):
    """A file that is still there: its original name, a human size and a link that names the ROW."""
    stub = _Stub()
    stub.messages[OPEN_ID][0]["attachments"] = [
        {"filename": "track.acmi", "size_bytes": 3_405_824, "wiped": False},
        {"filename": "dcs.log", "size_bytes": 900, "wiped": False},
    ]
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = html.unescape((await _ticket(http)).text)
    assert '<ul class="file-rows">' in body, "the attachment rows are not drawn"
    assert "track.acmi" in body and "3.2 MB" in body, "the name or the human size is missing"
    assert "dcs.log" in body and "900 B" in body
    assert f'href="/tickets/{OPEN_ID}/attachments/1/0"' in body, \
        "the file is not linked to its own row (message 1, file 0)"
    assert f'href="/tickets/{OPEN_ID}/attachments/1/1"' in body, \
        "the second file of one message is not its own row"
    assert tickets_page.DOWNLOAD in body


@pytest.mark.asyncio
async def test_an_image_file_is_a_picture_and_another_mime_stays_a_link(config_dir, clean_registry):
    """An image row draws the thumbnail behind the row's OWN route; a pdf row draws no ``<img>``."""
    stub = _Stub()
    stub.messages[OPEN_ID][0]["attachments"] = [
        {"filename": "shot.png", "size_bytes": 4096, "wiped": False, "mime": "image/png"},
        {"filename": "track.acmi", "size_bytes": 900, "wiped": False, "mime": "application/pdf"},
    ]
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = html.unescape((await _ticket(http)).text)
    picture = f"/tickets/{OPEN_ID}/attachments/1/0"
    control = f"/tickets/{OPEN_ID}/attachments/1/1"
    assert (f'<a class="file-thumb" href="{picture}" target="_blank" rel="noopener">'
            f'<img src="{picture}" alt="shot.png" loading="lazy"></a>') in body, \
        "the image attachment is not drawn as a picture behind its own route"
    assert f'<img src="{control}"' not in body, "the pdf row drew a picture"
    assert f'<a class="dl" href="{control}">' in body, "the control row lost its download"
    assert "shot.png" in body and "track.acmi" in body, "a filename left its row"


@pytest.mark.parametrize("mime, image", [
    ("image/png", True), ("image/jpeg", True), ("image/gif", True), ("image/webp", True),
    ("image/png; name=shot.png", True),
    ("application/pdf", False), ("text/plain", False), ("image", False), ("", False),
])
def test_the_mime_alone_decides_whether_a_console_row_is_a_picture(mime, image):
    """The one fact, on the console's own model: ``image/<subtype>`` is a picture."""
    rows = tickets_page._attachments(
        {"id": 7, "attachments": [{"filename": "shot.png", "size_bytes": 1, "mime": mime}]},
        ticket_id=OPEN_ID)
    assert rows[0]["is_image"] is image, mime
    assert rows[0]["href"] == f"/tickets/{OPEN_ID}/attachments/7/0", \
        "the row stopped naming its own route"


def test_the_sheet_carries_the_one_rule_that_caps_a_thumbnail():
    """The cap is the SHIPPED sheet's one new rule, and no ticket template carries a ``<style>``."""
    sheet = (Path(__file__).resolve().parent.parent
             / "services" / "webservice" / "static" / "shell.css").read_text(encoding="utf-8")
    rules = [match for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", sheet)
             if ".file-thumb" in match.group(1)]
    assert len(rules) == 1, f"the sheet carries {len(rules)} rules about the thumbnail"
    body = rules[0].group(2)
    assert re.search(r"max-width:\s*100%", body), "the thumbnail has no maximum width"
    assert re.search(r"max-height:\s*\d+(\.\d+)?(rem|px)", body), "no maximum height"
    assert "object-fit: contain" in body, "the picture is not fitted into its cap"
    assert re.search(r"border-radius:\s*var\(--radius\)", body), \
        "the thumbnail does not wear the sheet's own corner radius"
    for template in sorted(tickets_page.TEMPLATE_DIR.glob("*.html")):
        assert not re.search(r"<style", template.read_text(encoding="utf-8")), \
            f"{template.name} carries a stylesheet block"


@pytest.mark.asyncio
async def test_a_wiped_file_keeps_its_name_and_loses_its_link(config_dir, clean_registry):
    """The close removes the bytes: the thread keeps the name, the size and the sentence."""
    stub = _Stub()
    stub.messages[CLOSED_ID] = [
        {"id": 41, "ticket_id": CLOSED_ID, "author_key": "discord:42", "author_name": "nash",
         "author_kind": "reporter", "hidden": False, "body": "The track is attached.",
         "source": "discord", "created_at": "2025-12-09T18:02:00",
         "attachments": [{"filename": "track.acmi", "size_bytes": 2048, "wiped": True}]},
    ]
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = html.unescape((await _ticket(http, CLOSED_ID)).text)
    assert "track.acmi" in body, "a wiped file's name is gone from the record"
    assert "2.0 KB" in body, "a wiped file's size is gone from the record"
    assert tickets_page.WIPED_NOTE in body, "the wiped file does not say why it has no link"
    assert f'href="/tickets/{CLOSED_ID}/attachments/41/0"' not in body, \
        "a wiped file still offers a download"
    assert f'class="file-row"' in body


@pytest.mark.asyncio
async def test_a_live_file_is_never_drawn_with_the_wiped_sentence(config_dir, clean_registry):
    """The negative half: a file still on disk must not carry the close's sentence."""
    stub = _Stub()
    stub.messages[OPEN_ID][0]["attachments"] = [
        {"filename": "track.acmi", "size_bytes": 1024, "wiped": False}]
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = html.unescape((await _ticket(http)).text)
    assert "track.acmi" in body
    assert tickets_page.WIPED_NOTE not in body, "a file that is still there claims it was removed"


@pytest.mark.asyncio
async def test_a_closed_ticket_never_serves_a_row_the_wipe_did_not_stamp(
        config_dir, clean_registry, tmp_path, monkeypatch, caplog):
    """THE CONSOLE'S BELT: a CLOSED ticket's unstamped row is the console's 404, and one WARNING.

    The close stamps the rows and unlinks the bytes in one transaction, so a closed ticket holding an
    unstamped row cannot come from it — it is the shape a reply racing a close used to leave. The
    route refuses it on the TICKET's state, not on the row's alone, and says so once, not per request.
    The control beside it is the same row on an OPEN ticket: the bytes are served.
    """
    store_dir = tmp_path / "attachments"
    stored_name = "0123456789abcdef.png"
    (store_dir / str(OPEN_ID)).mkdir(parents=True)
    (store_dir / str(OPEN_ID) / stored_name).write_bytes(b"acmi-bytes")
    rows = [{"message_id": 1, "stored_name": stored_name, "filename": "track.acmi",
             "wiped_at": None}]

    async def fake_rows(ctx, ticket_id):
        return rows

    monkeypatch.setattr(tickets_page.tickets_types, "plugin_config",
                        lambda: {"attachments": {"dir": str(store_dir)}})
    monkeypatch.setattr(tickets_page, "_attachment_rows", fake_rows)
    monkeypatch.setattr(tickets_page, "_WARNED_UNSTAMPED", set())

    stub = _Stub()
    app = _app(config_dir, stub)
    url = tickets_page.ATTACH_PATH.format(ticket_id=OPEN_ID, message_id=1, ordinal=0)
    async with client(app) as http:
        await sign_in(http, "specialk")
        served = await http.get(url)
        stub.tickets[OPEN_ID]["status"] = "closed"
        stub.tickets[OPEN_ID]["closed_at"] = "2026-01-02T00:00:00"   # closed; its row never stamped
        with caplog.at_level(logging.WARNING, logger="plugins.tickets.webui"):
            first = await http.get(url)
            second = await http.get(url)
    assert served.status_code == 200, "the control: an open ticket's file is not served"
    assert served.content == b"acmi-bytes"
    assert first.status_code == 404, "a closed ticket served a file its wipe never stamped"
    assert second.status_code == 404
    assert tickets_page.UNKNOWN_TICKET in first.text
    warnings = [record for record in caplog.records
                if record.name == "plugins.tickets.webui" and record.levelno == logging.WARNING]
    assert len(warnings) == 1, f"the belt logged {len(warnings)} warnings for one ticket"
    assert f"ticket {OPEN_ID} " in warnings[0].getMessage(), warnings[0].getMessage()


@pytest.mark.asyncio
async def test_the_reporter_is_a_link_only_when_the_ticket_carries_a_ucid(config_dir,
                                                                        clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        plain = html.unescape((await _ticket(http)).text)
        stub.tickets[OPEN_ID]["reporter_ucid"] = "8f1c2d"
        linked = html.unescape((await _ticket(http)).text)
    assert f'href="/players/8f1c2d"' not in plain, "a reporter without a ucid is drawn as a link"
    assert '<a href="/players/8f1c2d">nash</a>' in linked, "the reporter's name is not a link"


@pytest.mark.asyncio
async def test_an_accepted_ticket_names_its_state_everywhere(config_dir, clean_registry):
    """`accepted` is a third state: the head pill, the facts and the inbox's own chip and row."""
    stub = _Stub()
    stub.tickets[OPEN_ID]["status"] = "accepted"
    stub.tickets[OPEN_ID]["accepted_at"] = "2025-12-12T20:55:00"
    stub.tickets[OPEN_ID]["accepted_by"] = "Kestrel"
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        page = html.unescape((await _ticket(http)).text)
        accepted = await http.get(tickets_page.INBOX_PATH + "?status=accepted")
        inbox = html.unescape(accepted.text)
    assert f'class="tag ok">{tickets_page.ACCEPTED_WORD}</span>' in page, \
        "the accepted pill is not the third state's own chip"
    assert tickets_page.ACCEPTED_FACT in page
    assert "2025-12-12 20:55" in page, "the facts do not say when it was accepted"
    assert 'href="/tickets?status=accepted"' in inbox, "the inbox has no accepted chip"
    assert 'status=accepted" aria-current="true">' + tickets_page.ACCEPTED_WORD + " <span>" in inbox, \
        "the accepted chip is not the one in force, labelled and counted"
    assert f"<td>{tickets_page.ACCEPTED_WORD}</td>" in inbox, \
        "the inbox row does not print the accepted word"


@pytest.mark.asyncio
async def test_the_live_rows_fragment_carries_the_same_rows_the_page_drew(config_dir, clean_registry):
    """The inbox's tick renders the ONE partial the page includes, so a mark cannot drift."""
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        fragment = await http.get(tickets_page.ROWS_PATH)
    assert fragment.status_code == 200, fragment.text[:300]
    payload = fragment.json()
    assert set(payload) == {tickets_page.ROWS_TARGET}, "the frame carries a target the page does not swap"
    html_body = html.unescape(payload[tickets_page.ROWS_TARGET])
    assert OPEN_TICKET["subject"] in html_body, "the fragment dropped the rows"
    assert "&#9632;" in payload[tickets_page.ROWS_TARGET], "the fragment dropped the unread mark"
    assert f'href="/tickets/{OPEN_ID}"' in html_body
    # a tick after a new answer moves the mark: the same read the page makes
    stub.unread = {OPEN_ID, OTHER_ID}
    async with client(app) as http:
        await sign_in(http, "specialk")
        again = await http.get(tickets_page.ROWS_PATH)
    assert again.json()[tickets_page.ROWS_TARGET].count("&#9632;") == 2, \
        "the tick does not carry a mark a ticket gained"


@pytest.mark.asyncio
async def test_the_live_routes_are_gated_like_the_page(config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    stub_identity({"GameMaster"})
    async with client(app) as http:
        rows = await http.get(tickets_page.ROWS_PATH)
        stream = await http.get(tickets_page.STREAM_PATH)
        attachment = await http.get(
            tickets_page.ATTACH_PATH.format(ticket_id=OPEN_ID, message_id=1, ordinal=0))
    assert rows.status_code == 403, "a caller without tickets.view read the live rows"
    assert stream.status_code == 403
    assert attachment.status_code == 403


# --------------------------------------------------------------------------- the render evidence

@pytest.mark.asyncio
async def test_both_templates_render_in_every_language_the_catalogs_carry(config_dir,
                                                                        clean_registry):
    """``i18n.render`` compiles both templates: English is the msgid, German is translated."""
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        english = (await _ticket(http)).text
        http.cookies.set(i18n.COOKIE_NAME, "de")
        german = (await _ticket(http)).text
        inbox_de = (await _inbox(http))
    assert tickets_page.CONVERSATION in english, "the conversation heading is missing"
    assert "Verlauf" in german, "the conversation heading is not translated"
    assert "Jedes Ticket dieser Installation" in inbox_de, "the inbox lead is not translated"
    assert "Tickets" in inbox_de


@pytest.mark.asyncio
async def test_every_url_the_pages_print_is_built_through_the_mount(config_dir, clean_registry):
    """A public site at ``/`` moves the console to ``/console``: a bare path asks the SITE."""
    from services.webservice import mount as mount_module
    from test_webui_console_mount import build as mount_build

    stub = _Stub()
    contributors.set_contributors({tickets_page.OWNER: tickets_page.register_pages})
    app, registrar = mount_build(config_dir, site=True)
    _install(stub)
    stub_identity({"Admin"})
    prefixed = mount_module.CONSOLE_PREFIX + tickets_page.INBOX_PATH
    async with client(app) as http:
        inbox = await http.get(prefixed)
        ticket = await http.get(mount_module.CONSOLE_PREFIX
                                + tickets_page.TICKET_PATH.format(ticket_id=OPEN_ID))
    assert inbox.status_code == 200, inbox.text[:400]
    assert ticket.status_code == 200
    # the nav entry moved with the console, and every link on the pages carries the prefix
    assert prefixed in [item.url for item in registrar.nav]
    # the page's OWN addresses are the prefixed ones; the shell's link to the public site (a bare
    # "/") is its own control and is not what this pin is about. The inbox's one GET form asks the
    # prefixed inbox itself, so it is asserted positively rather than excluded.
    assert f'<form class="search" method="get" action="{prefixed}" role="search">' in inbox.text, \
        "the search form does not ask the console's own inbox"
    assert f'action="{prefixed}"' not in ticket.text
    for body in (inbox.text, ticket.text):
        for bare in (f'href="{tickets_page.INBOX_PATH}"',
                     f'href="{tickets_page.INBOX_PATH}?status=closed"',
                     f'href="{tickets_page.INBOX_PATH}?status=open&amp;type=ban"',
                     f'href="{tickets_page.INBOX_PATH}?type=ban"',
                     f'action="{tickets_page.INBOX_PATH}"',
                     f'href="{tickets_page.TICKET_PATH.format(ticket_id=OPEN_ID)}"',
                     f'action="{tickets_page.REPLY_PATH.format(ticket_id=OPEN_ID)}"',
                     f'action="{tickets_page.CLOSE_PATH.format(ticket_id=OPEN_ID)}"'):
            assert bare not in body, f"a URL asks the site instead of the console: {bare}"
    assert f'action="{mount_module.CONSOLE_PREFIX}/tickets/{OPEN_ID}/reply"' in ticket.text
    assert f'href="{prefixed}?status=closed"' in inbox.text


def test_the_page_adds_no_rule_to_the_shipped_sheet():
    """The console's ONE stylesheet: a page that shipped its own classes would sit outside it."""
    sheet = (Path(__file__).resolve().parent.parent
             / "services" / "webservice" / "static" / "shell.css").read_text(encoding="utf-8")
    assert ".tickets-" not in sheet
    for template in (tickets_page.TEMPLATE_DIR / "inbox.html", tickets_page.TEMPLATE_DIR / "ticket.html"):
        text = template.read_text(encoding="utf-8")
        assert "block head" not in text, f"{template.name} links an extra stylesheet"
        assert not re.search(r"<style", text), f"{template.name} carries a stylesheet block"


# ----------------------------------------------- the queue, the forward control, submit-once

ACCEPTED_ID = 1290
ACCEPTED_SUBJECT = "Radio silence after the merge"


def _accepted(**overrides) -> dict:
    """A ticket somebody has ANSWERED: the third state, with a responsible member."""
    ticket = {**OPEN_TICKET, "id": ACCEPTED_ID, "subject": ACCEPTED_SUBJECT,
              "status": "accepted", "accepted_at": "2025-12-12T20:55:00",
              "accepted_by": "Kestrel", "updated_at": "2025-12-12T21:30:00",
              "reporter_ucid": "8f1c2d"}
    ticket.update(overrides)
    return ticket


def _bulk(stub: _Stub, *, status: str, count: int, first_id: int) -> None:
    """*count* tickets of ONE status straight into the stub, so a desk can outgrow one page."""
    for offset in range(count):
        ticket_id = first_id + offset
        stub.tickets[ticket_id] = {
            **OPEN_TICKET, "id": ticket_id, "subject": f"seeded {ticket_id}", "status": status,
            "reporter_name": f"Reporter {ticket_id}", "reporter_discord_id": ticket_id,
            "opened_at": "2025-12-01T00:00:00", "updated_at": "2025-12-01T00:00:00",
            "closed_at": "2025-12-02T00:00:00" if status == "closed" else None,
        }
        stub.messages[ticket_id] = []


def _stub_with_accepted() -> _Stub:
    stub = _Stub()
    stub.tickets[ACCEPTED_ID] = _accepted()
    stub.messages[ACCEPTED_ID] = []
    return stub


@pytest.mark.asyncio
async def test_the_opening_view_is_the_queue_and_a_closed_ticket_stays_out(config_dir,
                                                                          clean_registry):
    """The default page is open AND accepted together, newest activity first — closed stays out."""
    stub = _stub_with_accepted()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        plain = await _inbox(http)
    body = html.unescape(plain)
    assert OPEN_TICKET["subject"] in body, "an open ticket is not in the opening view"
    assert ACCEPTED_SUBJECT in body, \
        "an ACCEPTED ticket left the page a staffer watches"
    assert CLOSED_TICKET["subject"] not in body, "a closed ticket is in the queue"
    assert body.index(ACCEPTED_SUBJECT) < body.index(OPEN_TICKET["subject"]), \
        "the working states are not sorted newest activity first"
    # the per-status filters are still reachable, and the counts still mean one status each
    for href in ('href="/tickets?status=open"', 'href="/tickets?status=accepted"',
                 'href="/tickets?status=closed"', 'href="/tickets?status=all"'):
        assert href in plain, f"the status filter lost {href}"


@pytest.mark.asyncio
async def test_the_responsible_member_rides_the_row_and_is_empty_while_open(config_dir,
                                                                           clean_registry):
    """`accepted_by` names the row's responsible member; an open ticket's row names nobody."""
    stub = _stub_with_accepted()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = html.unescape(await _inbox(http))
    assert f' · {tickets_page.ACCEPTED_FACT} Kestrel</div>' in body, \
        "the row does not name its responsible member"
    open_row = body[body.index(OPEN_TICKET["subject"]):]
    assert f'{tickets_page.ACCEPTED_FACT}' not in open_row[:open_row.index("</tr>")], \
        "an open ticket's row names a responsible member"


@pytest.mark.asyncio
async def test_the_forward_control_draws_the_roster_only_where_there_is_one_to_move(
        config_dir, clean_registry):
    """Drawn for a responsible, still-worked ticket; not for an open one; a sentence for an empty
    roster — never an empty picker."""
    stub = _stub_with_accepted()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        drawn = html.unescape((await _ticket(http, ACCEPTED_ID)).text)
        open_page = html.unescape((await _ticket(http, OPEN_ID)).text)
        closed_page = html.unescape((await _ticket(http, CLOSED_ID)).text)
        stub.staff = []
        empty = html.unescape((await _ticket(http, ACCEPTED_ID)).text)
    assert f'action="/tickets/{ACCEPTED_ID}/forward"' in drawn, \
        "a ticket with a responsible member offers no forward control"
    assert 'name="to_key"' in drawn and "id=\"forward-to\"" in drawn
    for member in ("Kestrel", "Vale"):
        assert f'>{member}</option>' in drawn, f"the roster's {member} is not offered"
    assert tickets_page.FORWARD_HEADING in drawn
    assert "/forward" not in open_page, "an open ticket offers a picker with nothing to move"
    assert tickets_page.NO_STAFF not in open_page
    assert "/forward" not in closed_page, "a closed ticket offers a forward control"
    assert tickets_page.NO_STAFF in empty, "an empty roster did not draw its sentence"
    assert "<select" not in empty, "an empty roster drew an empty picker"
    assert "/forward" not in empty, "an empty roster still drew the form"


@pytest.mark.asyncio
async def test_the_forward_posts_the_roster_s_own_name_and_calls_the_action_once(
        config_dir, clean_registry):
    """The form carries the identity; the NAME the write snapshots comes from the roster, once."""
    stub = _stub_with_accepted()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        page = await _ticket(http, ACCEPTED_ID)
        reply = await http.post(tickets_page.FORWARD_PATH.format(ticket_id=ACCEPTED_ID),
                                data={"_csrf_token": token_of(page.text),
                                      tickets_page.STAFF_FIELD: "discord:8"})
        landed = await _ticket(http, ACCEPTED_ID)
    posts = [kwargs for name, kwargs in stub.calls if name == "forward_ticket"]
    assert len(posts) == 1, f"one submit reached the action {len(posts)} times"
    assert posts[0] == {"ticket_id": ACCEPTED_ID, "to_key": "discord:8", "to_name": "Vale"}, posts[0]
    assert reply.status_code == 303
    assert urlsplit(reply.headers["location"]).path == tickets_page.TICKET_PATH.format(
        ticket_id=ACCEPTED_ID), "the forward did not return to its own ticket"
    assert "is now held by Vale." in landed.text


@pytest.mark.asyncio
async def test_a_forward_a_key_the_roster_does_not_hold_is_refused_as_the_page_s_own_sentence(
        config_dir, clean_registry):
    """A key the roster no longer holds never reaches the write, and the sentence lands where a
    close's refusal does — the one-shot notice block above the thread."""
    stub = _stub_with_accepted()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        page = await _ticket(http, ACCEPTED_ID)
        reply = await http.post(tickets_page.FORWARD_PATH.format(ticket_id=ACCEPTED_ID),
                                data={"_csrf_token": token_of(page.text),
                                      tickets_page.STAFF_FIELD: "discord:404"})
        refused_page = await _ticket(http, ACCEPTED_ID)
        stub.refuse = True
        close_page = await _ticket(http, OPEN_ID)
        await http.post(tickets_page.CLOSE_PATH.format(ticket_id=OPEN_ID),
                        data={"_csrf_token": token_of(close_page.text),
                              tickets_page.RESOLUTION_FIELD: "done"})
        refused_close = await _ticket(http, OPEN_ID)
    assert reply.status_code == 303
    assert "forward_ticket" not in [name for name, _kwargs in stub.calls], \
        "a key the roster does not hold reached the write"
    assert tickets_page.NO_STAFF in refused_page.text, "the refusal is not the page's own sentence"
    assert 'class="notice bad"' in refused_page.text
    assert 'class="notice bad"' in refused_close.text, \
        "the two refusals do not arrive in the same place"


@pytest.mark.asyncio
async def test_the_row_and_the_ticket_page_both_link_the_players_page(config_dir, clean_registry):
    """`/players/<ucid>` on both, through the page's own URL helper — and neither without a ucid."""
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        plain_list = html.unescape(await _inbox(http))
        plain_page = html.unescape((await _ticket(http, OPEN_ID)).text)
        stub.tickets[OPEN_ID]["reporter_ucid"] = "8f1c2d"
        linked_list = html.unescape(await _inbox(http))
        linked_page = html.unescape((await _ticket(http, OPEN_ID)).text)
    assert "/players/" not in plain_list, "the list linked a reporter that carries no ucid"
    assert "/players/" not in plain_page, "the ticket page linked a reporter that carries no ucid"
    assert '<a href="/players/8f1c2d">nash</a>' in linked_list, \
        "the list row does not link the reporter's players page"
    assert '<a href="/players/8f1c2d">nash</a>' in linked_page, \
        "the ticket page does not link the reporter's players page"


@pytest.mark.asyncio
async def test_a_search_finds_the_ticket_by_name_by_id_and_by_ucid(config_dir, clean_registry):
    """One field, one bound term: a username, a Discord id and a ucid each find the ticket, over
    EVERY status — and the page says so while keeping the way back."""
    stub = _Stub()
    stub.tickets[OPEN_ID]["reporter_ucid"] = "8f1c2d"
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        found = {}
        for term in ("nash", "42", "8f1c2d"):
            found[term] = html.unescape((await _inbox(http) if not term else
                                         (await http.get(
                                             tickets_page.INBOX_PATH + f"?q={term}")).text))
    for term, page in found.items():
        assert OPEN_TICKET["subject"] in page, f"the search for {term!r} found nothing"
    page = found["nash"]
    assert tickets_page.QUERY_LINE in page, "the active-query line is missing"
    assert f'<a href="{tickets_page.INBOX_PATH}">{tickets_page.CLEAR_SEARCH}</a>' in page, \
        "the way back to the unfiltered queue is missing"
    assert 'href="/tickets?status=open"' not in page, \
        "the status filter is still drawn (and would change nothing) while a search is active"
    assert CLOSED_TICKET["subject"] in page, \
        "the search was narrowed by status instead of asking for every one"
    searches = [kwargs for name, kwargs in stub.calls if name == "list_tickets" and "query" in kwargs]
    assert searches, "the search never reached the read"
    for kwargs in searches:
        assert kwargs["statuses"] == list(tickets_page.STATUSES), kwargs
        assert "status" not in kwargs, "the search was narrowed to one status"


@pytest.mark.asyncio
async def test_an_empty_search_clears_the_query_and_the_status_filter_returns(config_dir,
                                                                              clean_registry):
    """`?q=` is no query: the queue with its status chips, and no read carries an empty term."""
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        page = await http.get(tickets_page.INBOX_PATH + "?q=")
    body = html.unescape(page.text)
    assert page.status_code == 200
    assert tickets_page.QUERY_LINE not in body, "an empty field still says a search is active"
    assert 'href="/tickets?status=open"' in page.text, "the status filter did not come back"
    assert not [kwargs for name, kwargs in stub.calls
                if name == "list_tickets" and kwargs.get("query")], \
        "an empty query was still posted to the read"


@pytest.mark.asyncio
async def test_the_close_form_carries_one_tick_and_posts_it_only_when_ticked(config_dir,
                                                                            clean_registry):
    """One tick beside the reason, off by default, `resolution_hidden=1` when ticked — and it is
    drawn nowhere else on the page."""
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        page = await _ticket(http, OPEN_ID)
        body = page.text
        assert body.count(f'name="{tickets_page.RESOLUTION_HIDDEN_FIELD}"') == 1, \
            "the close tick is drawn more than once (or not at all)"
        tick = re.search(r'<input[^>]*name="resolution_hidden"[^>]*>', body)
        assert tick, "the close form carries no tick"
        assert "checked" not in tick.group(0), "the tick is on by default"
        assert tickets_page.HIDE_RESOLUTION in html.unescape(body)
        unticked = await http.post(tickets_page.CLOSE_PATH.format(ticket_id=OPEN_ID),
                                   data={"_csrf_token": token_of(body),
                                         tickets_page.RESOLUTION_FIELD: "Lifted on the 16th."})
        ticked_page = await _ticket(http, OPEN_ID)
        ticked = await http.post(tickets_page.CLOSE_PATH.format(ticket_id=OPEN_ID),
                                 data={"_csrf_token": token_of(ticked_page.text),
                                       tickets_page.RESOLUTION_FIELD: "Lifted on the 16th.",
                                       tickets_page.RESOLUTION_HIDDEN_FIELD: "1"})
    assert unticked.status_code == 303 and ticked.status_code == 303
    closes = [kwargs for name, kwargs in stub.calls if name == "close_ticket"]
    assert len(closes) == 2
    assert closes[0]["resolution_hidden"] is False, \
        "an unticked close withheld the message from the reporter"
    assert closes[1]["resolution_hidden"] is True, "a ticked close kept the message from the staff"


def test_the_nine_new_sentences_are_in_every_shipped_catalog():
    """The controls' copy reaches the catalogs — all nine sentences in all nine languages."""
    repo = Path(__file__).resolve().parent.parent
    sentences = (tickets_page.SEARCH_LABEL, tickets_page.SEARCH_GO, tickets_page.QUERY_LINE,
                 tickets_page.CLEAR_SEARCH, tickets_page.HIDE_RESOLUTION,
                 tickets_page.FORWARD_HEADING, tickets_page.FORWARD_LABEL, tickets_page.FORWARD_GO,
                 tickets_page.NO_STAFF)
    assert len(set(sentences)) == 9
    catalogs = sorted(path.name for path in (repo / "locale").iterdir() if path.is_dir())
    assert len(catalogs) == 9, catalogs
    for language in catalogs:
        source = (repo / "locale" / language / "LC_MESSAGES" / "webui.po").read_text("utf-8")
        for sentence in sentences:
            assert f'msgid "{sentence}"' in source, f"{language} is missing '{sentence}'"


@pytest.mark.asyncio
async def test_the_new_controls_render_german_on_the_pages_themselves(config_dir, clean_registry):
    """The catalog is only half the proof: the sentences must come out TRANSLATED on both pages."""
    stub = _stub_with_accepted()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        http.cookies.set(i18n.COOKIE_NAME, "de")
        inbox = html.unescape((await _inbox(http)))
        searched = html.unescape((await http.get(tickets_page.INBOX_PATH + "?q=nash")).text)
        page = html.unescape((await _ticket(http, ACCEPTED_ID)).text)
    assert "Suche nach einem Namen, einer Discord-ID oder einer UCID" in inbox, \
        "the search label is not translated on the page"
    assert "Tickets suchen" in inbox
    assert "Solange eine Suche aktiv ist, werden alle Status angezeigt." in searched
    assert "Zurück zur Warteschlange" in searched
    assert "Dieses Ticket weitergeben" in page, "the forward card's heading is not translated"
    assert "Dieses Ticket übergeben an" in page
    assert "Weitergeben" in page
    assert "Diese Nachricht vor dem Melder verbergen" in page, \
        "the close tick's label is not translated"


@pytest.mark.asyncio
async def test_the_live_tick_carries_the_search_the_reader_typed(config_dir, clean_registry):
    """The stream and the polling fallback both carry `q`, so a tick re-renders the searched view —
    and the fragment route itself honours it, because it runs the same context."""
    stub = _Stub()
    stub.tickets[OPEN_ID]["reporter_ucid"] = "8f1c2d"
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        fragment = await http.get(tickets_page.ROWS_PATH + "?status=queue&q=8f1c2d")
        searched = await http.get(tickets_page.INBOX_PATH + "?q=8f1c2d")
    rows = html.unescape(fragment.json()[tickets_page.ROWS_TARGET])
    assert OPEN_TICKET["subject"] in rows, "the tick dropped the searched rows"
    assert tickets_page.QUERY_LINE in rows, "the tick dropped the active-query line"
    assert "q=8f1c2d" in searched.text, \
        "the live addresses the page hands the script carry no search"


def test_the_forward_pickers_rule_is_scoped_to_its_own_class():
    """The ONE new rule names the picker, so no other console `<select>` moves — and the template
    wears exactly that class."""
    sheet = (Path(__file__).resolve().parent.parent
             / "services" / "webservice" / "static" / "shell.css").read_text(encoding="utf-8")
    rule = re.search(r"body\.shell select\.fwd-pick\s*\{([^}]*)\}", sheet)
    assert rule, "the forward picker's rule is gone"
    assert "width: 100%" in rule.group(1), rule.group(1)
    assert not re.search(r"^select\s*\{", sheet, re.M), \
        "a bare `select` rule would restyle every field in the console"
    template = (tickets_page.TEMPLATE_DIR / "_tools.html").read_text(encoding="utf-8")
    assert 'class="field fwd-pick"' in template, "the picker does not wear the rule's own class"
    page = (tickets_page.TEMPLATE_DIR / "ticket.html").read_text(encoding="utf-8")
    assert '{% include "tickets/_tools.html" %}' in page, \
        "the page no longer draws the panels through the partial this pin reads"


# ---------------------------------------------------- the live thread and the live state

def _inner(page: str, element_id: str) -> str:
    """The INNER markup of the element carrying *element_id*, read out of a rendered page.

    The boundary pins are about what a swap can reach: the live region's own subtree. A regular
    expression cannot answer that (the region holds nested elements), so the page is parsed.
    """

    class _Region(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.open: str | None = None
            self.depth = 0
            self.out: list[str] = []
            self.found = False

        def handle_starttag(self, tag, attrs):
            if self.open is None:
                if dict(attrs).get("id") == element_id:
                    self.open, self.depth, self.found = tag, 1, True
                return
            if tag == self.open:
                self.depth += 1
            self.out.append(self.get_starttag_text() or f"<{tag}>")

        def handle_startendtag(self, tag, attrs):
            if self.open is not None:
                self.out.append(self.get_starttag_text() or f"<{tag}/>")

        def handle_endtag(self, tag):
            if self.open is None:
                return
            if tag == self.open:
                self.depth -= 1
                if self.depth == 0:
                    self.open = None
                    return
            self.out.append(f"</{tag}>")

        def handle_data(self, data):
            if self.open is not None:
                self.out.append(data)

    parser = _Region()
    parser.feed(page)
    parser.close()
    assert parser.found, f"the page carries no element with id '{element_id}'"
    return "".join(parser.out)


async def _thread_fragment(http, ticket_id=OPEN_ID):
    return await http.get(tickets_page.THREAD_PATH.format(ticket_id=ticket_id))


@pytest.mark.asyncio
async def test_the_thread_fragment_carries_a_reporter_s_reply_and_the_staff_note(
        config_dir, clean_registry):
    """A reporter's answer reaches the fragment, and a hidden note is IN the staff fragment.

    The staff view is the point: a note the reporter never sees still has to appear for the person
    reading the queue, so the fragment must not be the narrower audience's render.
    """
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        first = await _thread_fragment(http)
    assert first.status_code == 200, first.text[:400]
    payload = first.json()
    assert set(payload) == {"targets", "state"}, payload.keys()
    thread = html.unescape(payload["targets"][tickets_page.THREAD_TARGET])
    assert "I was kicked while taxiing." in thread, "the fragment lost the reporter's message"
    assert "He cut the queue" in thread, "a hidden staff note is missing from the staff fragment"
    assert tickets_page.NOTE_TAG in thread, "the note is not drawn as the note"
    assert payload["state"] == "open"

    # a reporter replies between two ticks
    stub.messages[OPEN_ID].append(
        {"id": 4, "ticket_id": OPEN_ID, "author_key": "discord:42", "author_name": "nash",
         "author_kind": "reporter", "hidden": False, "body": "Here is the track file.",
         "source": "discord", "discord_message_id": 901, "created_at": "2025-12-12T21:40:00"})
    async with client(app) as http:
        await sign_in(http, "specialk")
        again = await _thread_fragment(http)
    later = html.unescape(again.json()["targets"][tickets_page.THREAD_TARGET])
    assert "Here is the track file." in later, "the tick does not carry a reply that just landed"
    assert "He cut the queue" in later, "the tick re-rendered the thread without its staff notes"


@pytest.mark.asyncio
async def test_the_thread_fragment_answers_the_page_s_refusal_to_an_outsider_and_the_signed_out(
        config_dir, clean_registry):
    """The fragment authorises EXACTLY as the page does: same capability, same scope check.

    Quoted here in full, because the answer is the pin: an outsider gets the page's 404 (the same
    body a missing id gets, so no queue can be enumerated), a signed-out caller the page's refusal —
    and neither ever gets a fragment.
    """
    stub = _Stub()
    app = _app(config_dir, stub)
    # a caller who is signed out
    async with client(app) as http:
        page = await http.get(tickets_page.TICKET_PATH.format(ticket_id=OPEN_ID))
        fragment = await _thread_fragment(http)
        stream = await http.get(tickets_page.THREAD_STREAM_PATH.format(ticket_id=OPEN_ID))
    assert page.status_code == 403, page.text[:300]
    assert fragment.status_code == page.status_code == 403, fragment.text[:300]
    assert stream.status_code == 403, "the thread stream answered a signed-out caller"
    signed_out = fragment.json()
    assert "targets" not in signed_out, "a signed-out caller was handed a fragment"
    assert signed_out == page.json(), \
        f"the signed-out refusal is not the page's answer: {fragment.text!r} vs {page.text!r}"

    # a manager of ANOTHER queue
    async with client(app) as http:
        await sign_in(http, "specialk")
        stub_identity({"DCS Admin"}, scope=_restricted("Host A"))
        outside_page = await http.get(tickets_page.TICKET_PATH.format(ticket_id=OTHER_ID))
        outside_fragment = await _thread_fragment(http, OTHER_ID)
        missing_page = await http.get(tickets_page.TICKET_PATH.format(ticket_id=999999))
        missing_fragment = await _thread_fragment(http, 999999)
    assert outside_page.status_code == outside_fragment.status_code == 404
    assert outside_fragment.json() == outside_page.json(), \
        f"an out-of-scope id is distinguishable: {outside_fragment.text!r} vs {outside_page.text!r}"
    assert outside_fragment.json() == missing_fragment.json(), \
        "the fragment tells an out-of-scope id from a missing one"
    assert outside_fragment.json() == missing_page.json()
    assert "targets" not in outside_fragment.json(), "an outsider was handed the thread"


@pytest.mark.asyncio
async def test_the_live_region_holds_no_composer(config_dir, clean_registry):
    """The refreshed region is the THREAD only: a refresh can never eat a draft or reset the switch.

    Asserted on the rendered page, inside the region element itself — the textarea, the note switch,
    the attachments picker and the close form all sit outside it.
    """
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        page = html.unescape((await _ticket(http)).text)
    region = _inner(page, tickets_page.THREAD_TARGET)
    assert "I was kicked while taxiing." in region, "the region does not hold the thread"
    assert "<textarea" not in region, "the composer is inside the live region"
    assert "data-note-switch" not in region, "the note switch is inside the live region"
    assert "data-file-pick" not in region, "the attachments picker is inside the live region"
    assert f'action="/tickets/{OPEN_ID}/reply"' not in region
    assert f'action="/tickets/{OPEN_ID}/close"' not in region, "the close panel is inside the live region"
    # and the composer IS on the page, outside that region
    assert 'id="reply-body"' in page and "data-note-switch" in page
    assert f'action="/tickets/{OPEN_ID}/close"' in page


@pytest.mark.asyncio
async def test_the_live_tick_re_draws_the_thread_and_the_state_and_nothing_else(
        config_dir, clean_registry):
    """An OPEN ticket's tick carries the thread and the chip — never the composer's own slot.

    Sending the composer on every tick would replace nodes a draft is typed into, so the tick's
    targets are the whole safety property, not an implementation detail.
    """
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        payload = (await _thread_fragment(http)).json()
    assert set(payload["targets"]) == {tickets_page.THREAD_TARGET, tickets_page.CHIP_TARGET}, \
        f"an open tick re-renders more than the thread: {sorted(payload['targets'])}"
    chip = html.unescape(payload["targets"][tickets_page.CHIP_TARGET])
    assert tickets_page.OPEN_WORD in chip


@pytest.mark.asyncio
async def test_a_close_between_two_ticks_re_draws_the_settled_page(config_dir, clean_registry):
    """A staff member closing the ticket IS the event: the settled page is redrawn by the refresh.

    The closure band, the closer, the time and the resolution arrive exactly as a fresh load draws
    them, and the composer and the close panel are taken away by the same tick.
    """
    stub = _Stub()
    stub.tickets[OPEN_ID] = {
        **OPEN_TICKET, "status": "closed", "closed_at": "2025-12-12T22:00:00",
        "closed_by": "Kestrel", "resolution": "Handled: the ban is lifted.",
    }
    stub.messages[OPEN_ID] = list(OPEN_MESSAGES)
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        payload = (await _thread_fragment(http)).json()
    assert payload["state"] == "closed", "the fragment does not say the record is settled"
    assert set(payload["targets"]) == {
        tickets_page.THREAD_TARGET, tickets_page.CHIP_TARGET,
        tickets_page.COMPOSE_TARGET, tickets_page.TOOLS_TARGET}, sorted(payload["targets"])
    compose = html.unescape(payload["targets"][tickets_page.COMPOSE_TARGET])
    assert "Kestrel" in compose and "2025-12-12 22:00" in compose, \
        f"the closure band lost its closer or its time: {compose[:400]}"
    assert "Handled: the ban is lifted." in compose, "the resolution sentence is missing"
    assert tickets_page.CLOSED_NOTE in compose
    assert "<textarea" not in compose, "the settled tick still draws a composer"
    assert "data-settled" in compose, "the settled tick carries no marker for the script to stop on"
    tools = html.unescape(payload["targets"][tickets_page.TOOLS_TARGET])
    assert f'action="/tickets/{OPEN_ID}/close"' not in tools, "the close panel survived the close"
    assert f'action="/tickets/{OPEN_ID}/forward"' not in tools, "the forward panel survived the close"
    chip = html.unescape(payload["targets"][tickets_page.CHIP_TARGET])
    assert tickets_page.CLOSED_WORD in chip, "the state chip still reads open"


@pytest.mark.asyncio
async def test_a_settled_ticket_opens_no_stream_and_its_stream_ends(config_dir, clean_registry):
    """A settled record makes no further requests: the page opens no stream, and one that is asked
    for anyway answers its snapshot and closes.

    IMPLEMENTED: "never opened" for a page rendered closed, plus a one-frame stream (the generator
    returns after the snapshot). A close that lands on an OPEN page is stopped by the script when
    the settled marker arrives — see the script's own pin below.
    """
    stub = _Stub()
    stub.messages[CLOSED_ID] = list(OPEN_MESSAGES)
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        page = html.unescape((await _ticket(http, CLOSED_ID)).text)
        fragment = await _thread_fragment(http, CLOSED_ID)
    assert "/static/tickets-thread.js" not in page, "a settled page still loads the live script"
    assert "data-stream=" not in page, "a settled page still carries a stream address"
    assert fragment.status_code == 200
    payload = fragment.json()
    assert payload["state"] == "closed"
    assert "data-settled" in html.unescape(payload["targets"][tickets_page.COMPOSE_TARGET])

    async with client(app) as http:
        await sign_in(http, "specialk")
        async with http.stream("GET",
                               tickets_page.THREAD_STREAM_PATH.format(ticket_id=CLOSED_ID)) as reply:
            assert reply.status_code == 200
            body = b"".join([chunk async for chunk in reply.aiter_bytes()])
    frames = [frame for frame in body.decode().split("\n\n") if frame.strip()]
    assert len(frames) == 1, f"a settled record kept streaming: {frames}"
    assert frames[0].startswith("event: snapshot"), frames[0][:120]
    assert tickets_page.COMPOSE_TARGET in html.unescape(frames[0]), \
        "the one frame does not carry the settled page"


@pytest.mark.asyncio
async def test_the_stream_carries_the_close_between_two_ticks(config_dir, clean_registry):
    """An OPEN page learns of a close over the console's STREAM, not only over the poll.

    The first frame is the snapshot the page's own markup already holds; the second is the frame a
    close lands in — the settled targets, the closure band and the marker — which is what the script
    stops on.
    """
    from starlette.requests import Request
    from services.webservice.pages import live as live_page

    stub = _Stub()
    app = _app(config_dir, stub)
    stub_identity({"Admin"})
    scope = {"type": "http", "http_version": "1.1", "method": "GET", "scheme": "https",
             "path": tickets_page.THREAD_PATH.format(ticket_id=OPEN_ID),
             "raw_path": tickets_page.THREAD_PATH.format(ticket_id=OPEN_ID).encode(),
             "query_string": b"", "headers": [], "session": {},
             "path_params": {"ticket_id": str(OPEN_ID)}, "app": app,
             "client": ("127.0.0.1", 4000), "server": ("testserver", 443), "root_path": ""}
    request = Request(scope)

    class _Done(Exception):
        pass

    ticks: list[int] = []

    async def tick(_seconds):
        if ticks:
            raise _Done
        ticks.append(1)
        stub.tickets[OPEN_ID] = {**OPEN_TICKET, "status": "closed",
                                 "closed_at": "2025-12-12T22:00:00", "closed_by": "Kestrel",
                                 "resolution": "Handled: the ban is lifted."}

    frames = live_page.stream_frames(
        render=tickets_page.thread_render(request),
        config=live_page.LiveConfig(refresh_seconds=1, stream_clients=4),
        registry=live_page.LiveRegistry(4), sleep=tick)
    out: list[str] = []
    try:
        async for frame in frames:
            out.append(frame)
    except _Done:
        pass
    assert out[0].startswith("event: snapshot"), out[0][:120]
    assert tickets_page.COMPOSE_TARGET not in out[0], "the snapshot already redrew the composer"
    settled = [frame for frame in out[1:] if tickets_page.COMPOSE_TARGET in frame]
    assert settled, f"the close was never carried by the stream: {[f[:60] for f in out]}"
    assert "data-settled" in html.unescape(settled[0]), \
        "the streamed settled frame carries no marker for the script to stop on"
    assert tickets_page.CLOSED_NOTE in html.unescape(settled[0])


def test_the_thread_script_stops_on_the_settled_marker_and_polls_what_shell_js_polls():
    """The shipped script is the console's own transport: the same fragment, the same frame shape,
    the polling fallback — plus the ONE thing ``shell.js`` cannot do, stopping on a settled record."""
    script = (Path(__file__).resolve().parent.parent
              / "services" / "webservice" / "static" / "tickets-thread.js")
    assert script.is_file(), "the live thread ships no script"
    text = script.read_text(encoding="utf-8")
    assert "EventSource" in text, "the script does not use the console's stream"
    assert 'data-settled' in text, "the script never stops on a settled record"
    assert "setInterval" in text and "fetch(" in text, "the script carries no polling fallback"
    assert "targets" in text, "the script does not read the fragment's target map"
    template = (tickets_page.TEMPLATE_DIR / "ticket.html").read_text(encoding="utf-8")
    assert "/static/tickets-thread.js" in template, "the page never loads the script"


# ------------------------------------------- the close submit's class, the reporter's link

ROSTER_UCID = "8f1c2d"


def _form(page: str, action: str) -> str:
    """The markup of the ONE `<form>` on *page* whose action is *action*."""
    found = re.search(r'<form[^>]*action="' + re.escape(action) + r'"[^>]*>.*?</form>', page, re.S)
    assert found, f"the page draws no form posting to {action}"
    return found.group(0)


def _submit_classes(form: str) -> set[str]:
    """The classes of the form's SUBMIT button (not a switch: the composer carries one of those)."""
    button = re.search(r"<button([^>]*)type=\"submit\"", form)
    assert button, f"the form carries no submit: {form[:300]}"
    classes = re.search(r'class="([^"]*)"', button.group(1))
    assert classes, f"the form's submit carries no class: {button.group(0)}"
    return set(classes.group(1).split())


class _RosterCursor:
    """The cursor ``reads.ucid_for_discord`` runs against: one row per linked Discord id."""

    def __init__(self, pool: "_Roster"):
        self.pool = pool
        self.row: dict | None = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, statement, params=()):
        self.pool.asked.append((statement, tuple(params or ())))
        ucid = self.pool.links.get(int(params[0])) if params else None
        self.row = {"ucid": ucid} if ucid else None

    async def fetchone(self):
        return self.row


class _Roster:
    """The ``players`` roster double: ``discord_id -> ucid``, read as the plugin's reader reads it."""

    def __init__(self, links: dict[int, str] | None = None):
        self.links = dict(links or {})
        self.asked: list[tuple[str, tuple]] = []

    def connection(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def cursor(self, **_kwargs):
        return _RosterCursor(self)


def _reporter_anchors(page: str, ticket_id: int | None = None) -> set[str]:
    """Every `/players/<ucid>` href hung on the reporter's own name — in the inbox ROW of
    *ticket_id* when one is named, over the whole page otherwise."""
    if ticket_id is not None:
        rows = [chunk for chunk in page.split("<tr>") if f'href="/tickets/{ticket_id}"' in chunk]
        assert rows, f"the inbox draws no row for ticket {ticket_id}"
        page = rows[0]
    return set(re.findall(r'<a href="(/players/[^"]+)">nash</a>', page))


@pytest.mark.asyncio
async def test_the_close_submit_carries_the_sheets_danger_action(config_dir, clean_registry):
    """The close submit is `.btn danger` — the sheet's own red action — beside the composer's
    `.btn primary`: two different classes, and neither page-state invents a third."""
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = (await _ticket(http, OPEN_ID)).text
    sheet = (Path(__file__).resolve().parent.parent / "services" / "webservice" / "static"
             / "shell.css").read_text(encoding="utf-8")
    assert ".btn.danger" in sheet, "the sheet no longer owns the danger button variant"
    close_form = _form(body, f"/tickets/{OPEN_ID}/close")
    assert _submit_classes(close_form) == {"btn", "danger"}, \
        f"the close submit does not wear the sheet's danger variant: {close_form[:400]}"
    reply_form = _form(body, f"/tickets/{OPEN_ID}/reply")
    assert _submit_classes(reply_form) == {"btn", "primary"}, \
        f"the composer's submit lost its primary class: {reply_form[:400]}"


@pytest.mark.asyncio
async def test_a_reporter_known_only_by_discord_is_a_link_once_the_roster_answers(
        config_dir, clean_registry, monkeypatch):
    """The reported case: the row was filed BEFORE the reporter linked their account, so its
    `reporter_ucid` is NULL — and the roster now knows 42. Both surfaces link, and the row is not
    rewritten."""
    roster = _Roster({42: ROSTER_UCID})
    monkeypatch.setattr(actions_page, "web_pool", lambda: roster)
    stub = _Stub()
    assert stub.tickets[OPEN_ID]["reporter_ucid"] is None, "the control: the row carries no ucid"
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        inbox = html.unescape(await _inbox(http))
        page = html.unescape((await _ticket(http, OPEN_ID)).text)
    link = f'<a href="/players/{ROSTER_UCID}">nash</a>'
    assert link in inbox, "the inbox row left a reporter the roster knows as plain text"
    assert link in page, "the ticket page left a reporter the roster knows as plain text"
    assert stub.tickets[OPEN_ID]["reporter_ucid"] is None, \
        "the read wrote the resolved ucid back into the row snapshot"


@pytest.mark.asyncio
async def test_a_reporter_with_neither_a_ucid_nor_a_discord_id_stays_plain_text(
        config_dir, clean_registry, monkeypatch):
    """Nothing to resolve from: the name is text on both surfaces, and the roster is not asked."""
    roster = _Roster({42: ROSTER_UCID})
    monkeypatch.setattr(actions_page, "web_pool", lambda: roster)
    stub = _Stub()
    for row in stub.tickets.values():
        row["reporter_ucid"] = None
        row["reporter_discord_id"] = None
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        inbox = html.unescape(await _inbox(http))
        page = html.unescape((await _ticket(http, OPEN_ID)).text)
    assert "/players/" not in inbox, "the inbox linked a reporter it cannot resolve"
    assert "/players/" not in page, "the ticket page linked a reporter it cannot resolve"
    assert roster.asked == [], "the roster was asked about a ticket that names no Discord id"


@pytest.mark.asyncio
async def test_the_inbox_and_the_ticket_page_answer_the_same_reporter_href(
        config_dir, clean_registry, monkeypatch):
    """ONE resolver for both surfaces: the row and the facts answer the same href — from the
    snapshot's ucid, and from the roster when the snapshot has none."""
    roster = _Roster({42: ROSTER_UCID})
    monkeypatch.setattr(actions_page, "web_pool", lambda: roster)
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        resolved_row = _reporter_anchors(html.unescape(await _inbox(http)), OPEN_ID)
        resolved_facts = _reporter_anchors(html.unescape((await _ticket(http, OPEN_ID)).text))
        asked = len(roster.asked)
        stub.tickets[OPEN_ID]["reporter_ucid"] = "stored-u-1"
        stub.tickets[OTHER_ID]["reporter_ucid"] = "stored-u-2"
        stored_row = _reporter_anchors(html.unescape(await _inbox(http)), OPEN_ID)
        stored_facts = _reporter_anchors(html.unescape((await _ticket(http, OPEN_ID)).text))
    assert resolved_row == {f"/players/{ROSTER_UCID}"}, resolved_row
    assert resolved_row == resolved_facts, \
        f"the row and the facts disagree on the reporter's page: {resolved_row} / {resolved_facts}"
    assert stored_row == {"/players/stored-u-1"}, stored_row
    assert stored_row == stored_facts, \
        f"the row and the facts disagree on the reporter's page: {stored_row} / {stored_facts}"
    assert len(roster.asked) == asked, "a row that carries a ucid still asked the roster"
