"""The public site's ticket desk: the reporter's own door, its gate, and the two audiences it keeps apart.

WHAT THIS SUITE PINS, all through the REAL application (no route table, no hand-built model):

* the page is served only while the plugin is LOADED and the site's menu TICKS it — either half alone
  answers the site's not-found document and puts no entry in the bar;
* a signed-out visitor gets the page and its door, and a signed-out SUBMIT answers the door with a
  303 and writes NOTHING;
* a signed-in submit files a ticket in the SITE's queue and labels it with the site's own key;
* a reporter cannot read another reporter's ticket on the same site — the refusal is the site's
  not-found page, and it carries none of the other ticket's words. The two reporters share the site's
  ``managed_by`` scope, so this is the pin that would red if the page ever handed that scope to the
  seam (``policy.is_manager`` keys on "a restricted scope that matches a real ``managed_by``", which a
  site's ``group_role`` always does);
* a hidden staff note never reaches the reporter's thread, while the visible reply beside it does;
* a closed ticket renders the closure band and NO composer, with the frozen transcript below it;
* the list's row is ONE link (the id and the subject, stretched over the row) and an empty list draws
  exactly ONE "Open a ticket" control;
* the third state — ``accepted`` — renders in the list's state column and in the thread's head chip,
  in the plugin's own words, and the thread names who accepted it;
* an attachment is one row with a download that answers the stored bytes, and a wiped one keeps its
  name, loses its link, and is explained once under the thread;
* a form submitted with no file posts exactly what it posted before the field existed.
* ``open_ticket`` stores a KNOWN site key, refuses an unknown one as a typed refusal that writes no
  row, and never lets a foreign key move the ticket's queue.

The database is the ticket desk's own stateful double (imported from ``test_tickets_actions``): it
models the statements' semantics, so the page's flow is exercised without a PostgreSQL. The SQL text
itself, and the page's real render in a browser, are UNVERIFIED here.
"""
from __future__ import annotations

import importlib
import json
import logging
import re
import shutil
import subprocess
import types
from pathlib import Path

import pytest

from conftest import asgi_client, create_app, install_shell
from core.actions import ActionContext
from services.webservice import db_pool, i18n, mount, site_pages, sites
from services.webservice.auth import local as local_auth
from services.webservice.auth import routes as auth_routes
from services.webservice.pages import site_tickets
from plugins.tickets import files as ticket_files, policy, reads as ticket_reads, types as ticket_types
from plugins.tickets.compose import body_cap_for, compose_body
from test_tickets_actions import (TYPES_CONFIG, _Pool, _Store, _AuditBot, _Bus, _Node,
                                  make_ctx, open_one, reporter, staff)

PASSWORD = "correct horse battery staple"
SESSION_SECRET = "s" * 40
COOKIE_NAME = "dcssb_test_session"

#: one tagged server, so the group site's ``group_role`` is a live ``managed_by`` value.
SERVERS_YAML = """\
Root-1:
  port: 10308
Group-1:
  managed_by:
    - 5th Guards
"""

#: the sites the page is served on. ``tickets`` is OPT-IN (``sites.OPTIONAL_NAV_IDS``), so every site
#: that must serve the desk asks for it by name.
SITE_YAML = """\
sites:
  root:
    slug: ""
    branding:
      title: Root Site
    nav: [overview, leaderboard, players, servers, tickets]
  group1:
    slug: group1
    group_role: 5th Guards
    branding:
      title: 5th Guards
    nav: [overview, players, tickets]
"""

#: the same two sites with the desk NOT ticked — the gate's other half.
UNASKED_YAML = SITE_YAML.replace("[overview, leaderboard, players, servers, tickets]",
                                "[overview, leaderboard, players, servers]").replace(
    "nav: [overview, players, tickets]", "nav: [overview, players]")


def door_config(users=None) -> dict:
    """The site's config plus ONE enabled username/password door (no sign-in, no control at all)."""
    return {
        "session": {"secret": SESSION_SECRET, "cookie_name": COOKIE_NAME, "max_age": 600},
        "auth": {"public_base_url": "http://localhost:9876",
                 "local": {"enabled": True, "users": users or [
                     {"username": "visitor", "roles": [],
                      "password_hash": local_auth.hash_password(
                          PASSWORD, iterations=local_auth.MIN_ITERATIONS)}]}},
    }


@pytest.fixture
def config_dir(tmp_path):
    """The two sites' own configuration (``site.yaml`` is the catalogue's only source)."""
    (tmp_path / "servers.yaml").write_text(SERVERS_YAML, encoding="utf-8")
    (tmp_path / "site.yaml").write_text(SITE_YAML, encoding="utf-8")
    return tmp_path


@pytest.fixture(autouse=True)
def restore_process_state():
    """``set_loaded_plugins`` and ``mount``'s prefix are process state; neither may leak."""
    saved_plugins = site_pages._loaded_plugins
    saved_prefix = mount._PREFIX
    try:
        yield
    finally:
        site_pages._loaded_plugins = saved_plugins
        mount._PREFIX = saved_prefix


@pytest.fixture
def store() -> _Store:
    return _Store()


def _server(name: str, managed_by: str | None = None):
    """The slice of a live server the site catalogue reads for a site's membership."""
    return types.SimpleNamespace(name=name, players={}, status=None,
                                 locals={} if managed_by is None else {"managed_by": [managed_by]})


@pytest.fixture(autouse=True)
def fleet():
    """The live fleet the site catalogue reads: the two servers ``servers.yaml`` declares.

    A site's membership comes from the live registry (``sites.live_servers``), not from the yaml, so
    the form's server picker is only exercised when a fleet is installed.
    """
    from core.services.registry import ServiceRegistry
    from services.servicebus import ServiceBus

    previous = ServiceRegistry._singletons.get(ServiceBus)
    ServiceRegistry._singletons[ServiceBus] = types.SimpleNamespace(
        servers={server.name: server for server in (_server("Root-1"),
                                                    _server("Group-1", "5th Guards"))})
    try:
        yield
    finally:
        if previous is None:
            ServiceRegistry._singletons.pop(ServiceBus, None)
        else:
            ServiceRegistry._singletons[ServiceBus] = previous


@pytest.fixture
def installed(store, monkeypatch) -> _Store:
    """The desk's own wiring: the plugin's actions registered, the webservice's pool, the fleet.

    The suite's autouse registry fixture empties ``core.actions._ACTIONS`` and drops every plugin
    ``*.actions`` module before each test, so the import below is the real discovery a live install
    performs.
    """
    importlib.import_module("plugins.tickets.actions")
    db_pool._pool = _Pool(store)
    monkeypatch.setattr(ticket_types, "plugin_config", lambda: dict(TYPES_CONFIG))
    monkeypatch.setattr(policy, "known_scope_tokens", lambda: {"5th Guards"})
    stub = _AuditBot()
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: stub)
    yield store
    db_pool._pool = None


def build(config_dir, *, users=None):
    """The real shell, from the production factory, with the sites configured."""
    app = create_app()
    install_shell(app, node=types.SimpleNamespace(master=True, config_dir=str(config_dir)),
                  config=door_config(users=users))
    site_pages.set_loaded_plugins(["tickets"])
    return app


def _client(app):
    return asgi_client(app)


def _token(markup: str) -> str:
    """The CSRF token a rendered form carries."""
    found = re.search(r'name="_csrf_token" value="([^"]*)"', markup)
    assert found is not None, "the page carries no CSRF field"
    return found.group(1)


async def _sign_in(client, username: str = "visitor") -> None:
    page = await client.get(auth_routes.LOGIN_PATH)
    response = await client.post(auth_routes.LOGIN_PATH,
                                 data={"username": username, "password": PASSWORD,
                                       "_csrf_token": _token(page.text)})
    assert response.status_code == 303, "the visitor could not sign in"


async def _file_ticket(client, *, subject: str = "Kicked from the server", path: str = "/group1"):
    """The whole form flow: the page, its token, the submit — and the thread it lands on."""
    page = await client.get(f"{path}{site_tickets.NEW_PATH}")
    assert page.status_code == 200
    response = await client.post(f"{path}{site_tickets.NEW_PATH}",
                                 data={"_csrf_token": _token(page.text),
                                       "ticket_type": "bug", "subject": subject,
                                       "body": "It said I was teamkilling."})
    return response


# ------------------------------------------------------------------ the gate: loaded AND ticked

@pytest.mark.asyncio
async def test_the_page_is_not_found_when_the_plugin_is_not_loaded(installed, config_dir):
    """No plugin, no page — and no menu entry that would answer 404."""
    app = build(config_dir)
    site_pages.set_loaded_plugins(["mission"])
    async with _client(app) as client:
        page = await client.get(site_tickets.LIST_PATH)
    assert page.status_code == 404
    assert not site_pages.page_offered("tickets")
    entries = site_pages.nav_items(sites.sites_for(app).root, "")
    assert "tickets" not in [entry["page"] for entry in entries]


@pytest.mark.asyncio
async def test_the_page_is_not_found_when_the_menu_does_not_tick_it(installed, config_dir):
    """The plugin is loaded and the site never asked for the desk: the tick alone decides."""
    (config_dir / "site.yaml").write_text(UNASKED_YAML, encoding="utf-8")
    app = build(config_dir)
    async with _client(app) as client:
        page = await client.get(site_tickets.LIST_PATH)
    assert page.status_code == 404
    assert site_pages.page_offered("tickets"), "the gate must fail on the TICK, not the plugin"
    entries = site_pages.nav_items(sites.sites_for(app).root, "")
    assert "tickets" not in [entry["page"] for entry in entries]


@pytest.mark.asyncio
async def test_the_page_is_served_when_both_halves_hold(installed, config_dir):
    app = build(config_dir)
    async with _client(app) as client:
        page = await client.get(site_tickets.LIST_PATH)
    assert page.status_code == 200
    entries = site_pages.nav_items(sites.sites_for(app).root, "")
    assert "tickets" in [entry["page"] for entry in entries]
    assert site_pages.NAV_LABELS["tickets"] == "Support"


# ------------------------------------------------------------------------ the signed-out door

@pytest.mark.asyncio
async def test_a_signed_out_visitor_gets_the_page_and_its_door(installed, config_dir):
    """Signed out is a PAGE with one sign-in control, never a redirect."""
    app = build(config_dir)
    async with _client(app) as client:
        page = await client.get(site_tickets.LIST_PATH)
    assert page.status_code == 200
    assert 'class="btn btn-solid"' in page.text
    assert auth_routes.LOGIN_PATH in page.text or "/auth/discord" in page.text


@pytest.mark.asyncio
async def test_a_signed_out_visitor_gets_the_door_on_a_ticket_address(installed, config_dir):
    """A visitor with NO identity is owed the way in — not the record page's not-found sentence."""
    app = build(config_dir)
    async with _client(app) as client:
        page = await client.get("/group1/tickets/1")
    assert page.status_code == 200, "a page behind a sign-in is not a missing page"
    assert site_tickets.SIGNED_OUT in page.text
    assert auth_routes.LOGIN_PATH in page.text
    assert site_tickets.NOT_FOUND not in page.text, "the missing-ticket sentence is for a WRONG identity"


@pytest.mark.asyncio
async def test_a_signed_out_submit_answers_the_door_and_writes_nothing(installed, config_dir,
                                                                     monkeypatch):
    """A submit from a visitor whose identity has gone lands on the door: no row, no 403, no 500.

    The session (and its CSRF token) is the signed-in one — the identity is what was lost, which is
    the state a stale session is in. The token is not the subject of this pin; the WRITE is.
    """
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        page = await client.get(f"{site_tickets.NEW_PATH}")
        token = _token(page.text)
        monkeypatch.setattr(app.state.webui_auth, "authenticate", lambda request: None)
        response = await client.post(site_tickets.NEW_PATH,
                                     data={"_csrf_token": token, "ticket_type": "bug",
                                           "subject": "Nobody is signed in",
                                           "body": "This must not be stored."})
    assert response.status_code == 303
    assert response.headers["location"].startswith(auth_routes.LOGIN_PATH)
    assert installed.tickets == {}, "a signed-out submit wrote a ticket"


# --------------------------------------------------- the door, before the token

@pytest.mark.asyncio
async def test_a_visitor_with_no_session_at_all_answers_the_door(installed, config_dir):
    """A POST with no session and no token is the sign-in door's — never a 403 on a blank browser."""
    app = build(config_dir)
    async with _client(app) as client:
        response = await client.post("/group1/tickets/new",
                                     data={"ticket_type": "bug", "subject": "Nobody",
                                           "body": "This must not be stored."})
    assert response.status_code == 303, "an anonymous submit was refused instead of being sent to the door"
    assert response.headers["location"].startswith(auth_routes.LOGIN_PATH)
    assert installed.tickets == {}, "an anonymous submit wrote a ticket"


@pytest.mark.asyncio
async def test_a_signed_in_submit_without_the_token_is_refused(installed, config_dir):
    """The token still guards a SIGNED-IN write: the door moved in front of it, nothing was dropped."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        response = await client.post("/group1/tickets/new",
                                     data={"ticket_type": "bug", "subject": "No token",
                                           "body": "This must not be stored."})
    assert response.status_code == 403
    assert installed.tickets == {}, "an unguarded submit wrote a ticket"


# ------------------------------------------------------------------- filing, in the SITE's queue

@pytest.mark.asyncio
async def test_a_signed_in_submit_files_a_ticket_in_the_sites_own_queue(installed, config_dir):
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        response = await _file_ticket(client)
        assert response.status_code == 303
        assert response.headers["location"] == "/group1/tickets/1"
        thread = await client.get("/group1/tickets/1")
    assert thread.status_code == 200
    assert "Kicked from the server" in thread.text
    ticket = installed.tickets[1]
    assert ticket["scope_token"] == "5th Guards", "the ticket landed in the wrong queue"
    assert ticket["site_key"] == "group1", "the ticket carries no provenance"
    assert ticket["reporter_key"].startswith("local:")


@pytest.mark.asyncio
async def test_the_form_field_names_the_server_the_ticket_is_about(installed, config_dir):
    """The site's server picker reaches the ROW: that is what the admin ping resolves against."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        page = await client.get(f"/group1{site_tickets.NEW_PATH}")
        response = await client.post("/group1/tickets/new",
                                     data={"_csrf_token": _token(page.text),
                                           "ticket_type": "bug", "subject": "Named server",
                                           "body": "It said I was teamkilling.",
                                           "server": "Group-1"})
    assert response.status_code == 303
    assert installed.tickets[1]["server_name"] == "Group-1"


@pytest.mark.asyncio
async def test_a_form_with_no_server_stores_null(installed, config_dir):
    """Nothing chosen is NULL, never an empty string: the row says 'no server' with one spelling."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
    assert installed.tickets[1]["server_name"] is None


@pytest.mark.asyncio
async def test_the_list_shows_only_the_callers_own_tickets(installed, config_dir):
    users = [{"username": name, "roles": [],
              "password_hash": local_auth.hash_password(PASSWORD,
                                                        iterations=local_auth.MIN_ITERATIONS)}
             for name in ("first", "second")]
    app = build(config_dir, users=users)
    async with _client(app) as client:
        await _sign_in(client, "first")
        assert (await _file_ticket(client, subject="Filed by the first")).status_code == 303
        await _sign_in(client, "second")
        assert (await _file_ticket(client, subject="Filed by the second")).status_code == 303
        page = await client.get("/group1/tickets")
    assert "Filed by the second" in page.text
    assert "Filed by the first" not in page.text, "the list reached another reporter's ticket"


# ------------------------------------------------- the four questions the modal also asks

def _control(markup: str, element_id: str) -> str:
    """The markup of ONE control, found by its id — the pin grades the control, never the sheet."""
    found = re.search(rf'<(input|select|textarea)\b[^>]*id="{element_id}"[^>]*>', markup)
    assert found is not None, f"the form carries no control #{element_id}"
    return found.group(0)


@pytest.mark.asyncio
async def test_the_form_asks_the_four_questions_the_modal_asks(installed, config_dir):
    """In-game name, when, and the server as a picker of THIS site's servers — and no other site's."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        group = await client.get("/group1/tickets/new")
        root = await client.get(f"{site_tickets.LIST_PATH}/new")
    assert group.status_code == 200 and root.status_code == 200

    name = _control(group.text, "tk-name")
    assert 'name="in_game_name"' in name and 'type="text"' in name, \
        "the in-game name is not a text field"
    happened = _control(group.text, "tk-when")
    assert 'name="when"' in happened and 'type="text"' in happened, \
        "the 'when' is not a text field"
    server = _control(group.text, "tk-server")
    assert server.startswith("<select"), "the server is free text, not a picker"
    assert 'name="server"' in server

    assert '<option value="Group-1"' in group.text, "the site's own server is not offered"
    assert 'value="Root-1"' not in group.text, "another site's server is offered"
    assert '<option value="Root-1"' in root.text
    assert 'value="Group-1"' not in root.text
    assert "Something is broken." in group.text, "the type's help no longer sits under the picker"


@pytest.mark.asyncio
async def test_a_submit_composes_the_body_the_cog_composes(installed, config_dir):
    """ONE composition: the stored body is the shared helper's, byte for byte."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        page = await client.get("/group1/tickets/new")
        response = await client.post("/group1/tickets/new",
                                     data={"_csrf_token": _token(page.text), "ticket_type": "bug",
                                           "subject": "Rubber banding",
                                           "body": "Bounced off the runway.",
                                           "in_game_name": "nash",
                                           "when": "yesterday around 20:40",
                                           "server": "Group-1"})
        assert response.status_code == 303
        thread = await client.get("/group1/tickets/1")
    assert installed.messages[0]["body"] == compose_body("Bounced off the runway.", "nash",
                                                        "yesterday around 20:40", "Group-1")
    assert "Server: Group-1" in thread.text, "the thread does not render the composed summary"


@pytest.mark.asyncio
async def test_an_omitted_in_game_name_still_files_the_ticket(installed, config_dir):
    """Forgiving input: a blank name is the signed-in identity's, never a refusal."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        page = await client.get("/group1/tickets/new")
        response = await client.post("/group1/tickets/new",
                                     data={"_csrf_token": _token(page.text), "ticket_type": "bug",
                                           "subject": "No name given",
                                           "body": "It said I was teamkilling.",
                                           "when": "yesterday"})
    assert response.status_code == 303, "an omitted in-game name refused the ticket"
    assert installed.messages[0]["body"] == compose_body("It said I was teamkilling.", "visitor",
                                                        "yesterday", "")


@pytest.mark.asyncio
async def test_an_omitted_when_still_files_the_ticket(installed, config_dir):
    """A vague "when" is the reporter's own wording; an omitted one gets the form's default."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        page = await client.get("/group1/tickets/new")
        vague = await client.post("/group1/tickets/new",
                                  data={"_csrf_token": _token(page.text), "ticket_type": "bug",
                                        "subject": "Vague", "body": "It broke.",
                                        "in_game_name": "nash", "when": "today around 20:00"})
        assert vague.status_code == 303
        await client.get("/group1/tickets/new")
        blank = await client.post("/group1/tickets/new",
                                  data={"_csrf_token": _token(page.text), "ticket_type": "bug",
                                        "subject": "Undated", "body": "It broke.",
                                        "in_game_name": "nash"})
    assert blank.status_code == 303, "an omitted 'when' refused the ticket"
    assert installed.messages[0]["body"] == compose_body("It broke.", "nash",
                                                        "today around 20:00", "")
    assert installed.messages[1]["body"] == compose_body("It broke.", "nash",
                                                        site_tickets.WHEN_DEFAULT, "")


@pytest.mark.asyncio
async def test_the_form_bounds_the_body_below_the_desks_own_limit(installed, config_dir):
    """The textarea's own maxlength reserves the summary's room, so it never accepts what is refused."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        page = await client.get("/group1/tickets/new")
    cap = int(re.search(r'id="tk-body" name="body" maxlength="(\d+)"', page.text).group(1))
    assert cap == body_cap_for(4000, ["Group-1"])
    assert cap < 4000, "the summary's room is not reserved"


# ---------------------------------------------------------- two reporters, one site, one queue

@pytest.mark.asyncio
async def test_a_reporter_cannot_read_another_reporters_ticket(installed, config_dir):
    """The refusal is the site's not-found page and it names none of the other ticket's words.

    Both reporters hold the SAME site binding, so a page that handed that binding to the seam would
    make each of them "staff in scope" on the other's ticket — the reason the context is built from
    the identity alone.
    """
    users = [{"username": name, "roles": [],
              "password_hash": local_auth.hash_password(PASSWORD,
                                                        iterations=local_auth.MIN_ITERATIONS)}
             for name in ("first", "second")]
    app = build(config_dir, users=users)
    async with _client(app) as client:
        await _sign_in(client, "first")
        assert (await _file_ticket(client, subject="Only the first may read this")).status_code == 303
        await _sign_in(client, "second")
        stolen = await client.get("/group1/tickets/1")
        missing = await client.get("/group1/tickets/999")
    assert stolen.status_code == 404
    assert "Only the first may read this" not in stolen.text
    # the refusal names nothing: the same sentence a missing id earns. (The two DOCUMENTS differ only
    # in the shell's own links, which carry the address that was asked for.)
    assert site_tickets.NOT_FOUND in stolen.text
    assert site_tickets.NOT_FOUND in missing.text


@pytest.mark.asyncio
async def test_a_hidden_staff_note_is_absent_from_the_reporters_thread(installed, config_dir):
    """One audience filter: the note is in the record, and never in this page."""
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        staffer = make_ctx(_Pool(installed), roles=("Admin",), subject="staffer")
        staffer._scope = _cluster_scope(("5th Guards",))
        note = await ticket_actions.post_ticket_reply(staffer, ticket_id=1,
                                                      body="internal note, never shown",
                                                      hidden=True)
        assert note.success, note.message
        reply = await ticket_actions.post_ticket_reply(staffer, ticket_id=1, body="a public answer")
        assert reply.success, reply.message
        thread = await client.get("/group1/tickets/1")
    assert thread.status_code == 200
    assert "a public answer" in thread.text, "the visible reply is missing"
    assert "internal note, never shown" not in thread.text, "the hidden note reached the reporter"


@pytest.mark.asyncio
async def test_a_closed_ticket_renders_the_band_and_no_composer(installed, config_dir):
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        staffer = make_ctx(_Pool(installed), roles=("Admin",), subject="staffer")
        staffer._scope = _cluster_scope(("5th Guards",))
        closed = await ticket_actions.close_ticket(staffer, ticket_id=1, resolution="Settled.")
        assert closed.success, closed.message
        thread = await client.get("/group1/tickets/1")
    assert thread.status_code == 200
    assert 'class="self"' in thread.text, "the closure band is missing"
    assert "Settled." in thread.text
    assert site_tickets.STATE_CLOSED in thread.text
    assert 'name="body"' not in thread.text, "a closed ticket drew a composer"
    assert "It said I was teamkilling." in thread.text, "the frozen transcript is missing"


def _cluster_scope(tokens):
    """A ``DCS Admin``'s scope, as the console resolves it (the plugin's own tests use the same)."""
    from services.webservice.scope import Scope

    return Scope.cluster(tokens)


# --------------------------------------------------------------- the action: the site_key gate

@pytest.mark.asyncio
async def test_open_ticket_stores_a_known_site_key(installed, config_dir):
    import plugins.tickets.actions as ticket_actions

    ctx = _caller(config_dir, installed)
    result = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject="s", body="b",
                                             site_key="group1")
    assert result.success, result.message
    assert result.data["site_key"] == "group1"
    assert installed.tickets[int(result.data["ticket_id"])]["site_key"] == "group1"


@pytest.mark.asyncio
async def test_an_unknown_site_key_is_a_typed_refusal_that_writes_no_row(installed, config_dir):
    import plugins.tickets.actions as ticket_actions

    ctx = _caller(config_dir, installed)
    result = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject="s", body="b",
                                             site_key="nowhere")
    assert result.success is False
    assert result.message == ticket_actions.UNKNOWN_SITE.format("nowhere")
    assert installed.tickets == {}, "a refused open wrote a row"


@pytest.mark.asyncio
async def test_a_foreign_site_key_never_moves_the_tickets_queue(installed, config_dir):
    """Provenance is a label: the queue is the ``scope_token`` and nothing else."""
    import plugins.tickets.actions as ticket_actions

    ctx = _caller(config_dir, installed)
    result = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject="s", body="b",
                                             scope_token="5th Guards", site_key="root")
    assert result.success, result.message
    ticket = installed.tickets[int(result.data["ticket_id"])]
    assert ticket["site_key"] == "root"
    assert ticket["scope_token"] == "5th Guards"


def _caller(config_dir, store) -> ActionContext:
    """A web caller whose node carries the config dir the site catalogue lives in."""
    ctx = make_ctx(_Pool(store), subject="specialk")
    ctx.node = types.SimpleNamespace(apool=None, config_dir=str(config_dir))
    return ctx


# ------------------------------------------------------ the row, the button, the third state

#: the sheet the site's pages link — the whole-row affordance lives there, not in the template
SITE_CSS = Path(__file__).resolve().parent.parent / "services" / "webservice" / "static" / "site.css"

#: the site's templates — the row markup the pins grade lives here, never in a sheet block
SITE_TEMPLATES = Path(__file__).resolve().parent.parent / "services" / "webservice" / "templates"


def _first_row(markup: str) -> str:
    """The markup of ONE list row — the pins grade the row, never the sheet's word for it."""
    found = re.search(r"<tr[^>]*>\s*<td>.*?</tr>", markup, re.S)
    assert found is not None, "the list drew no row"
    return found.group(0)


@pytest.mark.asyncio
async def test_the_row_is_one_link_carrying_the_id_and_the_subject(installed, config_dir):
    """The row reads as ONE target: both the ``#id`` and the subject are inside the one anchor."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client, subject="Rubber banding over Krymsk")).status_code == 303
        page = await client.get("/group1/tickets")
    assert page.status_code == 200
    row = _first_row(page.text)
    anchors = re.findall(r'<a class="nm" href="([^"]+)">(.*?)</a>', row, re.S)
    assert len(anchors) == 1, "the row's first cell draws more than one link"
    href, inner = anchors[0]
    assert href == "/group1/tickets/1"
    assert "#1" in inner, "the id left the anchor"
    assert "Rubber banding over Krymsk" in inner, "the subject is outside the anchor"

    sheet = SITE_CSS.read_text(encoding="utf-8")
    assert ".tbl tbody tr { position: relative; }" in sheet, "the row is not the link's box"
    assert "> a.nm { display: block; }" in sheet, "the anchor does not fill its cell"
    assert 'a.nm::after { content: ""; position: absolute; inset: 0; }' in sheet, \
        "the empty pseudo-element that stretches the link over the row is missing"


@pytest.mark.asyncio
async def test_the_empty_list_draws_exactly_one_open_a_ticket_control(installed, config_dir):
    """A COUNT, not a presence check: the head's action is absent while the panel is empty."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        empty = await client.get("/group1/tickets")
        assert (await _file_ticket(client)).status_code == 303
        filled = await client.get("/group1/tickets")
    control = f">{site_tickets.OPEN_NEW}<"
    assert empty.text.count(control) == 1, "the empty panel draws the act twice"
    assert filled.text.count(control) == 1, "the list draws the act twice"


@pytest.mark.asyncio
async def test_an_accepted_ticket_reads_accepted_in_the_list_and_the_thread(installed, config_dir):
    """The third state, in the plugin's own words — and the thread names who accepted it."""
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        staffer = make_ctx(_Pool(installed), roles=("Admin",), subject="staffer")
        staffer._scope = _cluster_scope(("5th Guards",))
        reply = await ticket_actions.post_ticket_reply(staffer, ticket_id=1, body="On it.")
        assert reply.success, reply.message
        listing = await client.get("/group1/tickets")
        thread = await client.get("/group1/tickets/1")
    assert site_tickets.STATE_ACCEPTED in listing.text, "the list does not name the accepted state"
    assert 'class="dot st-accepted"' in listing.text, "the accepted mark is missing"
    assert 'class="tag ok"' in thread.text, "the head chip does not wear the accepted variant"
    assert site_tickets.STATE_ACCEPTED in thread.text
    assert site_tickets.ACCEPTED_LABEL in thread.text, "the thread does not say who accepted it"
    assert "Special K" in thread.text, "the accepting person is not named"


# ---------------------------------------------------------------- the files a ticket carries

@pytest.fixture
def attachments(installed, monkeypatch, tmp_path) -> Path:
    """The action's config with a PER-TEST attachment store, so no file lands in the repository."""
    resolved = {**TYPES_CONFIG, "attachments": {"dir": str(tmp_path / "attachments")}}
    monkeypatch.setattr(ticket_types, "plugin_config", lambda: dict(resolved))
    return Path(resolved["attachments"]["dir"])


async def _file_ticket_with(client, name: str, data: bytes, *, subject: str = "ACMI attached",
                            path: str = "/group1", mime: str | None = None):
    """The form flow with ONE file: the page, its token, the multipart submit.

    *mime* is the part's declared content type — the fact a rendered row decides a picture on.
    """
    page = await client.get(f"{path}{site_tickets.NEW_PATH}")
    assert page.status_code == 200
    part = (name, data) if mime is None else (name, data, mime)
    return await client.post(f"{path}{site_tickets.NEW_PATH}",
                             data={"_csrf_token": _token(page.text), "ticket_type": "bug",
                                   "subject": subject, "body": "See the file."},
                             files={site_tickets.FILE_FIELD: part})


@pytest.mark.asyncio
async def test_an_empty_file_input_files_the_ticket_with_no_attachments(installed, config_dir,
                                                                       attachments):
    """A file input the reporter left empty is not a file.

    A browser submits the input's part anyway — ``filename=""`` with no bytes — and Starlette hands
    that to the route as an UploadFile. The desk must read it as "no file chosen" rather than
    refuse the whole ticket for a file nobody picked. The body is built BY HAND because the test
    client's ``files=`` drops an empty part, so it cannot model a browser.
    """
    boundary = "----ticket-empty-input"
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        page = await client.get(f"/group1{site_tickets.NEW_PATH}")
        assert page.status_code == 200
        token = _token(page.text)
        fields = [("_csrf_token", token), ("ticket_type", "bug"), ("subject", "No file"),
                  ("body", "Nothing attached.")]
        parts = [f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
                 f"{value}\r\n" for name, value in fields]
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                     f"name=\"{site_tickets.FILE_FIELD}\"; filename=\"\"\r\n"
                     f"Content-Type: application/octet-stream\r\n\r\n\r\n")
        body = ("".join(parts) + f"--{boundary}--\r\n").encode("utf-8")
        response = await client.post(f"/group1{site_tickets.NEW_PATH}", content=body,
                                     headers={"content-type":
                                              f"multipart/form-data; boundary={boundary}"})
    assert response.status_code == 303, "an empty file input refused the ticket"
    assert installed.tickets, "an empty file input filed nothing"
    assert not (attachments.exists() and list(attachments.iterdir())), \
        "an empty file input wrote a file"


@pytest.mark.asyncio
async def test_an_attachment_is_a_row_with_a_download(installed, config_dir, attachments):
    """One row per file: the original name, a human size, and a link that answers the bytes."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket_with(client, "track.acmi", b"acmi-bytes")).status_code == 303
        thread = await client.get("/group1/tickets/1")
        assert thread.status_code == 200
        downloads = re.findall(r'<a class="dl" href="([^"]+)"', thread.text)
        assert len(downloads) == 1, "the file row draws no download, or more than one"
        download = await client.get(downloads[0])
    assert "track.acmi" in thread.text, "the original name is not printed"
    assert f"{len(b'acmi-bytes')} B" in thread.text, "the human size is not printed"
    assert re.fullmatch(r"/group1/tickets/1/files/\d+/0", downloads[0]), downloads[0]
    assert download.status_code == 200
    assert download.content == b"acmi-bytes", "the route did not answer the stored bytes"
    assert 'filename="track.acmi"' in download.headers["content-disposition"]
    assert list(attachments.iterdir()), "the file never reached the configured store"


@pytest.mark.asyncio
async def test_an_image_attachment_is_a_picture_behind_its_own_route(installed, config_dir,
                                                                    attachments):
    """An image row draws the thumbnail over the SAME route the download names; a pdf row does not.

    Two files in one message, so the control sits in the same page: ordinal 0 is the picture, and
    ordinal 1 — ``application/pdf`` — keeps the row it always had, with no ``<img>``.
    """
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        page = await client.get(f"/group1{site_tickets.NEW_PATH}")
        assert page.status_code == 200
        filed = await client.post(
            f"/group1{site_tickets.NEW_PATH}",
            data={"_csrf_token": _token(page.text), "ticket_type": "bug",
                  "subject": "Two files", "body": "See the files."},
            files=[(site_tickets.FILE_FIELD, ("shot.png", b"\x89PNG-bytes", "image/png")),
                   (site_tickets.FILE_FIELD, ("track.acmi", b"acmi-bytes", "application/pdf"))])
        assert filed.status_code == 303, filed.text[:400]
        thread = await client.get("/group1/tickets/1")
    assert thread.status_code == 200
    images = re.findall(r'<img src="([^"]+)" alt="([^"]*)" loading="lazy">', thread.text)
    assert len(images) == 1, "the page drew no picture, or more than one"
    src, alt = images[0]
    assert alt == "shot.png", "the picture does not carry the original name"
    assert re.fullmatch(r"/group1/tickets/1/files/\d+/0", src), \
        f"the picture does not name the site's own attachment route: {src}"
    assert (f'<a class="file-thumb" href="{src}" target="_blank" rel="noopener">'
            f'<img src="{src}"') in thread.text, \
        "the picture is not wrapped in the anchor that opens its own route"
    assert not re.search(r'<img src="[^"]*/1"', thread.text), "the pdf row drew a picture"
    # both rows keep the download they had, and both names are still printed
    assert len(re.findall(r'<a class="dl" href="/group1/tickets/1/files/\d+/[01]"',
                          thread.text)) == 2, "a row lost its download"
    assert "shot.png" in thread.text and "track.acmi" in thread.text, "a filename left its row"


@pytest.mark.parametrize("mime, image", [
    ("image/png", True), ("image/jpeg", True), ("image/gif", True), ("image/webp", True),
    ("image/png; name=shot.png", True),
    ("application/pdf", False), ("text/plain", False), ("image", False), ("", False),
])
def test_the_mime_alone_decides_whether_a_row_is_a_picture(mime, image):
    """The one fact: ``image/<subtype>`` is a picture; a bare ``image`` (no subtype) is not."""
    assert site_tickets._is_image(mime) is image, mime


def test_the_site_sheet_carries_the_one_rule_that_caps_a_thumbnail():
    """The cap is the SHIPPED sheet's, and it is the ONLY new rule the pages added."""
    sheet = SITE_CSS.read_text(encoding="utf-8")
    rules = [match for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", sheet)
             if ".file-thumb" in match.group(1)]
    assert len(rules) == 1, f"the sheet carries {len(rules)} rules about the thumbnail"
    body = rules[0].group(2)
    assert re.search(r"max-width:\s*100%", body), "the thumbnail has no maximum width"
    assert re.search(r"max-height:\s*\d+(\.\d+)?(rem|px)", body), "no maximum height"
    assert "object-fit: contain" in body, "the picture is not fitted into its cap"
    assert re.search(r"border-radius:\s*var\(--radius\)", body), \
        "the thumbnail does not wear the sheet's own corner radius"
    for template in (SITE_TEMPLATES / "_site_tickets_thread.html",):
        assert not re.search(r"<style", template.read_text(encoding="utf-8")), \
            f"{template.name} carries a stylesheet block"


@pytest.mark.asyncio
async def test_a_wiped_attachment_keeps_its_name_and_loses_its_link(installed, config_dir,
                                                                   attachments):
    """A close removes the bytes: the row stays, the link goes, and the page says so ONCE."""
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket_with(client, "track.acmi", b"acmi-bytes")).status_code == 303
        open_thread = await client.get("/group1/tickets/1")
        href = re.search(r'<a class="dl" href="([^"]+)"', open_thread.text).group(1)
        staffer = make_ctx(_Pool(installed), roles=("Admin",), subject="staffer")
        staffer._scope = _cluster_scope(("5th Guards",))
        closed = await ticket_actions.close_ticket(staffer, ticket_id=1, resolution="Settled.")
        assert closed.success, closed.message
        thread = await client.get("/group1/tickets/1")
        gone = await client.get(href)
    assert "track.acmi" in thread.text, "the record lost the file's name"
    assert 'class="file-row gone"' in thread.text, "the row is not marked as wiped"
    assert 'class="dl"' not in thread.text, "a wiped file still draws a link"
    assert site_tickets.WIPED_NOTE in thread.text, "the row does not say why it is not a link"
    assert thread.text.count(site_tickets.ATTACH_NOTE) == 1, \
        "the closed thread states the fact more than once"
    assert gone.status_code == 404, "the route still serves a wiped file"
    assert 'class="self"' in thread.text, "the closure band is missing"


@pytest.mark.asyncio
async def test_a_refused_upload_keeps_the_form_with_the_actions_own_sentence(installed,
                                                                           config_dir,
                                                                           attachments):
    """Never a silent drop: the page comes back with the sentence and nothing written."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        response = await _file_ticket_with(client, "payload.exe", b"MZ")
    assert response.status_code == 200, "a refused upload answered a redirect or an error page"
    # the sentence arrives HTML-escaped (`'` -> `&#39;`), because it is rendered as text
    sentence = ticket_files.UNKNOWN_SUFFIX.format("payload.exe", ticket_files.SUFFIX_LIST)
    assert sentence.replace("'", "&#39;") in response.text, \
        "the refusal is not the action's own sentence"
    assert f'name="{site_tickets.FILE_FIELD}"' in response.text, "the file field was not redrawn"
    assert installed.tickets == {}, "a refused upload still filed a ticket"


@pytest.mark.asyncio
async def test_a_file_over_the_cap_is_the_actions_sentence_not_a_413(installed, config_dir,
                                                                    attachments, monkeypatch):
    """A file the store refuses is a READABLE refusal on the page — never a bare 413."""
    resolved = {**TYPES_CONFIG,
                "attachments": {"dir": str(attachments), "max_file_mb": 1}}
    monkeypatch.setattr(ticket_types, "plugin_config", lambda: dict(resolved))

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        response = await _file_ticket_with(client, "track.acmi", b"x" * (1024 * 1024 + 1))
    assert response.status_code == 200, "an oversize upload answered a status a visitor cannot read"
    sentence = ticket_files.TOO_BIG.format("track.acmi", 1)
    assert sentence.replace("'", "&#39;") in response.text, \
        "the page does not carry the action's own sentence about the cap"
    assert f'name="{site_tickets.FILE_FIELD}"' in response.text, "the file field was not redrawn"
    assert installed.tickets == {}, "an oversize upload still filed a ticket"
    assert installed.attachments == [], "an oversize upload reached the store"


@pytest.mark.asyncio
async def test_a_form_submitted_with_no_file_posts_exactly_as_today(installed, config_dir,
                                                                   attachments):
    """The control: the field's absence changes nothing about what the write stores."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        response = await _file_ticket(client, subject="No file at all")
    assert response.status_code == 303
    assert response.headers["location"] == "/group1/tickets/1"
    assert installed.attachments == [], "a form with no file stored one anyway"
    assert installed.messages[0]["body"] == compose_body("It said I was teamkilling.", "visitor",
                                                        site_tickets.WHEN_DEFAULT, "")


# ------------------------------------------- a hidden note's file is not the reporter's to fetch

def _hidden_message(store, ticket_id: int = 1) -> dict:
    """The ONE hidden staff note of a ticket, as the store holds it."""
    hidden = [row for row in store.messages if row["ticket_id"] == ticket_id and row["hidden"]]
    assert hidden, "the staff note was never written"
    return hidden[0]


@pytest.mark.asyncio
async def test_a_reporters_thread_shows_neither_a_hidden_note_nor_its_file(installed, config_dir,
                                                                          attachments):
    """The thread is the AUDIENCE's, and the download is the thread's — the note's file too.

    A reporter reads their own ticket and holds its message ids, so the note's id is the next one to
    try: the address names a row, and a row outside the audience the page was answered with is the
    page's not-found — never ``secret.log``'s bytes.
    """
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket_with(client, "track.acmi", b"acmi-bytes")).status_code == 303
        staffer = make_ctx(_Pool(installed), roles=("Admin",), subject="staffer")
        staffer._scope = _cluster_scope(("5th Guards",))
        note = await ticket_actions.post_ticket_reply(
            staffer, ticket_id=1, body="internal note about the ban", hidden=True,
            uploads=[ticket_files.Upload(filename="secret.log", data=b"top secret")])
        assert note.success, note.message
        thread = await client.get("/group1/tickets/1")
        mine = await client.get(f"/group1/tickets/1/files/{installed.messages[0]['id']}/0")
        probed = await client.get(
            f"/group1/tickets/1/files/{_hidden_message(installed)['id']}/0")
    assert thread.status_code == 200
    assert "internal note about the ban" not in thread.text, "the hidden note reached the reporter"
    assert "secret.log" not in thread.text, "the note's file name reached the reporter"
    # the positive control: the reporter's OWN file still serves, from the same route
    assert mine.status_code == 200, "the route stopped serving the reporter's own file"
    assert mine.content == b"acmi-bytes"
    # the probe: the not-found page, not the bytes and not a bare refusal
    assert probed.status_code == 404, f"a hidden note's file answered {probed.status_code}"
    assert site_tickets.NOT_FOUND in probed.text
    assert b"top secret" not in probed.content


# ------------------------------------------------------------ a wiped row whose bytes survived

@pytest.mark.asyncio
async def test_a_wiped_row_whose_file_survived_answers_the_not_found_page(installed, config_dir,
                                                                         attachments):
    """The row is what refuses the bytes: a close whose unlink failed leaves no readable file.

    The unlink normally removes the file first, so this pin states the row's own rule — ``wiped_at``
    set and the file still on disk is still not served.
    """
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket_with(client, "track.acmi", b"acmi-bytes")).status_code == 303
        open_thread = await client.get("/group1/tickets/1")
        href = re.search(r'<a class="dl" href="([^"]+)"', open_thread.text).group(1)
        row = installed.attachments[0]
        survived = attachments / "1" / row["stored_name"]
        assert survived.is_file()
        row["wiped_at"] = "2026-01-02T00:00:00"        # the close stamped the row, the unlink failed
        gone = await client.get(href)
    assert survived.is_file(), "the pin must keep the bytes on disk to be about the ROW"
    assert gone.status_code == 404, "a wiped row served its file"
    assert site_tickets.NOT_FOUND in gone.text


@pytest.mark.asyncio
async def test_a_closed_ticket_never_serves_a_row_the_wipe_did_not_stamp(
        installed, config_dir, attachments, caplog):
    """THE BELT: a CLOSED ticket's unstamped row answers not-found, and says so ONCE.

    The close stamps the rows and unlinks the bytes in one transaction, so the state below cannot be
    produced by it — it is the shape a reply racing a close used to leave. The row is refused on the
    TICKET's state and not on its own alone, and the operator hears it as one line per ticket, never
    one per request.
    """
    site_tickets._WARNED_UNSTAMPED.clear()
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket_with(client, "track.acmi", b"acmi-bytes")).status_code == 303
        open_thread = await client.get("/group1/tickets/1")
        href = re.search(r'<a class="dl" href="([^"]+)"', open_thread.text).group(1)
        row = installed.attachments[0]
        survived = attachments / "1" / row["stored_name"]
        assert survived.is_file()
        installed.tickets[1]["status"] = "closed"
        installed.tickets[1]["closed_at"] = "2026-01-02T00:00:00"   # closed; its row never stamped
        with caplog.at_level(logging.WARNING,
                             logger="services.webservice.pages.site_tickets"):
            first = await client.get(href)
            second = await client.get(href)
    assert survived.is_file(), "the pin must keep the bytes on disk to be about the TICKET's state"
    assert first.status_code == 404, "a closed ticket served a file its wipe never stamped"
    assert second.status_code == 404
    assert site_tickets.NOT_FOUND in first.text
    warnings = [record for record in caplog.records
                if record.name == "services.webservice.pages.site_tickets"
                and record.levelno == logging.WARNING]
    assert len(warnings) == 1, f"the belt logged {len(warnings)} warnings for one ticket"
    assert "ticket 1 " in warnings[0].getMessage(), warnings[0].getMessage()


# -------------------------------------------- a body refused on its DECLARED length, unparsed

def _oversized_post(client, url: str):
    """The raw request an oversized submit is: a declared length and a body nobody may parse."""
    return client.build_request(
        "POST", url, headers={"content-length": str(site_tickets.body_cap() + 4096),
                              "content-type": "multipart/form-data; boundary=xxxxxxxx"},
        content=b"--xxxxxxxx\r\nnot a part this page may read\r\n--xxxxxxxx--\r\n")


@pytest.mark.asyncio
async def test_an_oversized_ticket_body_is_refused_before_it_is_parsed(installed, config_dir,
                                                                      attachments):
    """A declared length above the cap is the page's own 413 with a sentence, and nothing is read.

    The body it sends is NOT a parseable form, so a route that parsed it would answer the framework's
    400 instead of this page — and the control beside it shows a normal upload still files.
    """
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        response = await client.send(_oversized_post(client, f"/group1{site_tickets.NEW_PATH}"))
        filed_by_the_refused_body = dict(installed.tickets)
        ok = await _file_ticket_with(client, "track.acmi", b"acmi-bytes", subject="Small enough")
    assert response.status_code == 413, f"an oversized body answered {response.status_code}"
    assert site_tickets.TOO_LARGE in response.text, "the refusal is not the page's own sentence"
    assert filed_by_the_refused_body == {}, "the refused body was parsed far enough to file a ticket"
    assert ok.status_code == 303, "a normal small upload was refused"
    assert len(installed.tickets) == 1


@pytest.mark.asyncio
async def test_an_oversized_reply_is_refused_before_it_is_parsed(installed, config_dir,
                                                                attachments):
    """The composer's route: the same 413, the same sentence, and the thread it was posted on."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        before = len(installed.messages)
        response = await client.send(_oversized_post(client, "/group1/tickets/1/reply"))
    assert response.status_code == 413, f"an oversized reply answered {response.status_code}"
    assert site_tickets.TOO_LARGE in response.text
    assert "Kicked from the server" in response.text, "the refusal did not render the thread"
    assert len(installed.messages) == before, "the refused body was parsed far enough to reply"


# ------------------------------------------- the list's SELECTION: three links, one read

def _staffer(store) -> ActionContext:
    """A staff caller in the site's own queue, as the console resolves one."""
    staffer = make_ctx(_Pool(store), roles=("Admin",), subject="staffer")
    staffer._scope = _cluster_scope(("5th Guards",))
    return staffer


def _subjects(markup: str) -> list[str]:
    """Every list row's subject, in the order the page prints the rows."""
    return re.findall(r'<a class="nm" href="[^"]+">#\d+ <span class="sub">([^<]*)</span>', markup)


def _seg_block(markup: str) -> str:
    """The markup of the chip row this page draws — the control under test, never the sheet's word."""
    found = re.search(r'<div class="seg">(.*?)</div>', markup, re.S)
    assert found is not None, "the page draws no chip row"
    return found.group(0)


async def _three_states(client, store) -> tuple[int, int, int]:
    """One open, one accepted and one closed ticket — and the three ids the desk assigned them.

    The double's sequence is shared by tickets AND messages, so a ticket's id is not its filing
    position; the ids are read back from the store rather than assumed.
    """
    import plugins.tickets.actions as ticket_actions

    for subject in ("Still open one", "Accepted one", "Closed one"):
        assert (await _file_ticket(client, subject=subject)).status_code == 303
    open_id, accepted_id, closed_id = list(store.tickets)[-3:]
    staffer = _staffer(store)
    accepted = await ticket_actions.post_ticket_reply(staffer, ticket_id=accepted_id, body="On it.")
    assert accepted.success, accepted.message
    closed = await ticket_actions.close_ticket(staffer, ticket_id=closed_id, resolution="Settled.")
    assert closed.success, closed.message
    return open_id, accepted_id, closed_id


@pytest.mark.asyncio
async def test_the_list_opens_on_the_working_tickets(installed, config_dir):
    """The default selection is open AND accepted together; a closed one is not in the list."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        await _three_states(client, installed)
        page = await client.get("/group1/tickets")
    assert page.status_code == 200
    assert _subjects(page.text) == ["Accepted one", "Still open one"], \
        "the working list is not open + accepted, newest activity first"


@pytest.mark.asyncio
async def test_the_closed_and_the_all_selections_narrow_and_widen_the_list(installed, config_dir):
    """``?filter=closed`` is the closed tickets alone; ``?filter=all`` is all three."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        await _three_states(client, installed)
        closed = await client.get("/group1/tickets?filter=closed")
        everything = await client.get("/group1/tickets?filter=all")
    assert closed.status_code == 200 and everything.status_code == 200
    assert _subjects(closed.text) == ["Closed one"], "the closed selection carries another state"
    assert _subjects(everything.text) == ["Closed one", "Accepted one", "Still open one"], \
        "the all selection does not carry the three states"


@pytest.mark.asyncio
async def test_a_selection_the_page_does_not_offer_serves_the_default(installed, config_dir):
    """A stale link is the working list — never a 404 and never an empty page."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        await _three_states(client, installed)
        stale = await client.get("/group1/tickets?filter=junk")
        default = await client.get("/group1/tickets")
    assert stale.status_code == 200, "a stale filter answered a status a visitor cannot read"
    assert _subjects(stale.text) == _subjects(default.text) == ["Accepted one", "Still open one"]


@pytest.mark.asyncio
async def test_the_selection_is_three_links_and_the_read_is_asked_once(installed, config_dir,
                                                                     monkeypatch):
    """The chips are the site's own ``.seg`` LINKS, and the list asks its action ONCE with ``statuses``.

    The control carries no form and no button: a chip is a link on the list's own address, so the
    selection survives a refresh and a back button with no script.
    """
    asked: list[tuple[str, dict]] = []
    real = site_tickets.read_action

    async def counted(name, ctx, *args, **kwargs):
        asked.append((name, kwargs))
        return await real(name, ctx, *args, **kwargs)

    monkeypatch.setattr(site_tickets, "read_action", counted)
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        page = await client.get("/group1/tickets")

    seg = _seg_block(page.text)
    assert "<form" not in seg and 'type="submit"' not in seg, "a chip is a form control"
    for value in ("open", "all", "closed"):
        assert f'href="/group1/tickets?filter={value}"' in seg, f"the {value} chip is not a link"
    assert seg.count('class="on" aria-current="true"') == 1, \
        "exactly one chip is the selection in force"
    assert f'class="on" aria-current="true">{site_tickets.FILTER_LABELS["open"]}</a>' in seg, \
        "the default chip is not the marked one"

    lists = [(name, kwargs) for name, kwargs in asked if name == "list_tickets"]
    assert len(lists) == 1, f"the list asked its read {len(lists)} times"
    _name, kwargs = lists[0]
    assert kwargs.get("statuses") == ["open", "accepted"], kwargs
    assert "status" not in kwargs, "the list still asks the action once per status"
    assert kwargs.get("mine") is True


@pytest.mark.asyncio
async def test_the_empty_state_speaks_for_the_selection(installed, config_dir):
    """"No closed tickets" is not "no tickets": each selection answers its own sentence."""
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client, subject="Closed one")).status_code == 303
        closed = await ticket_actions.close_ticket(_staffer(installed), ticket_id=1,
                                                   resolution="Settled.")
        assert closed.success, closed.message
        working = await client.get("/group1/tickets")
        only_closed = await client.get("/group1/tickets?filter=closed")
    assert site_tickets.EMPTY_WORKING in working.text, "the working list states another empty case"
    assert "Closed one" not in working.text, "a closed ticket is in the working list"
    assert site_tickets.EMPTY_CLOSED not in only_closed.text, "a filled selection reads as empty"
    assert _subjects(only_closed.text) == ["Closed one"]


# --------------------------------------------- the closure band: the words arrive, or a sentence does

@pytest.mark.asyncio
async def test_a_visible_resolution_prints_the_closing_sentence_escaped(installed, config_dir):
    """The reporter receives the staff member's own closing words, as TEXT — never as markup."""
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        closed = await ticket_actions.close_ticket(_staffer(installed), ticket_id=1,
                                                   resolution="Settled: <b>see</b> the rules")
        assert closed.success, closed.message
        thread = await client.get("/group1/tickets/1")
    assert thread.status_code == 200
    assert "Settled: &lt;b&gt;see&lt;/b&gt; the rules" in thread.text, \
        "the closing words are missing, or are printed as markup"
    assert "Settled: <b>see</b> the rules" not in thread.text
    assert site_tickets.CLOSED_WITHOUT not in thread.text, \
        "a closure that carries its words still reads as one that does not"


@pytest.mark.asyncio
async def test_a_withheld_resolution_leaves_the_band_the_closer_and_no_quotation(installed,
                                                                               config_dir):
    """``resolution_hidden`` means NO resolution at all — not an empty quotation behind a dash.

    The band still says the ticket is closed, WHO closed it and WHEN, and the page states the fact in
    one sentence of its own.
    """
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        closed = await ticket_actions.close_ticket(_staffer(installed), ticket_id=1,
                                                   resolution="Settled.", resolution_hidden=True)
        assert closed.success, closed.message
        thread = await client.get("/group1/tickets/1")
    assert thread.status_code == 200
    assert thread.text.count('class="self"') == 1, "the closure band is missing, or is drawn twice"
    assert site_tickets.STATE_CLOSED in thread.text
    assert "Settled." not in thread.text, "the withheld closing words reached the reporter"
    assert site_tickets.CLOSED_WITHOUT in thread.text, "the page states no closure at all"
    assert "Special K" in thread.text, "the band does not name who closed the ticket"
    assert "2026-01-02 00:00" in thread.text, "the band does not say when it was closed"
    assert not re.search(r"—\s*</p>", thread.text), "an empty quotation is left behind the dash"


@pytest.mark.asyncio
async def test_the_chips_and_the_withheld_sentence_come_from_the_catalog(installed, config_dir):
    """Both new sentences are CHROME: a German reader gets German, never the English msgid."""
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        closed = await ticket_actions.close_ticket(_staffer(installed), ticket_id=1,
                                                   resolution="Settled.", resolution_hidden=True)
        assert closed.success, closed.message
        client.cookies.set(i18n.COOKIE_NAME, "de")
        thread = await client.get("/group1/tickets/1")
        listing = await client.get("/group1/tickets")
    assert "Die Ticket-Anlaufstelle hat dieses Ticket geschlossen." in thread.text
    assert site_tickets.CLOSED_WITHOUT not in thread.text, "the closure sentence is not translated"
    assert "Offen + angenommen" in listing.text, "the default chip is not translated"
    assert "Alle" in _seg_block(listing.text), "the all chip is not translated"


# ------------------------------------------------------------ the thread refreshes in place

#: the script the thread's live region loads — read here, because what it must NEVER touch is a fact
#: about the file, not about a render.
THREAD_SCRIPT = (Path(__file__).resolve().parent.parent / "services" / "webservice" / "static"
                 / "site-tickets-thread.js")


def _flat(markup: str) -> str:
    """*markup* with its whitespace collapsed, so two renders of one template compare by content."""
    return re.sub(r"\s+", " ", markup).strip()


def _thread_block(markup: str) -> str:
    """The ONE ``<ol class="thread">…</ol>`` block of a document — the region's own content."""
    found = re.search(r'<ol class="thread">.*?</ol>', markup, re.S)
    assert found is not None, "the document draws no thread"
    return _flat(found.group(0))


def _count_block(markup: str) -> str:
    """The message count the panel's head prints — the region's second target."""
    found = re.search(r'<span class="meta" id="tk-count">(.*?)</span>', markup, re.S)
    assert found is not None, "the document draws no message count"
    return _flat(found.group(1))


def _div_inner(markup: str, opener: str) -> str:
    """The content of the ONE element *opener* begins — ``<div id="tk-band">``, through its close.

    A counter rather than a regex: both slots nest divs, and the settled answer's markup has to be
    compared with exactly what the page draws between the element's own tags.
    """
    start = markup.find(opener)
    assert start != -1, f"the document draws no {opener}"
    body = start + len(opener)
    depth = 1
    for match in re.finditer(r"<div\b|</div>", markup[body:]):
        depth += 1 if match.group(0) != "</div>" else -1
        if depth == 0:
            return _flat(markup[body:body + match.start()])
    raise AssertionError(f"{opener} is never closed")


def _nav_block(markup: str) -> str:
    """The site's menu, as the document prints it — the badge is graded there, not in the sheet."""
    found = re.search(r'<nav class="nav"[^>]*>(.*?)</nav>', markup, re.S)
    assert found is not None, "the document draws no menu"
    return found.group(1)


@pytest.mark.asyncio
async def test_the_live_fragment_is_the_pages_own_thread(installed, config_dir):
    """ONE serialisation: the polled thread and the loaded one are the same markup, from one model."""
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        reply = await ticket_actions.post_ticket_reply(_staffer(installed), ticket_id=1,
                                                      body="a public answer")
        assert reply.success, reply.message
        page = await client.get("/group1/tickets/1")
        fragment = await client.get("/group1/tickets/1/thread")
    assert page.status_code == 200
    assert fragment.status_code == 200, fragment.text
    answer = fragment.json()
    assert set(answer["targets"]) == {site_tickets.THREAD_TARGET, site_tickets.COUNT_TARGET}
    assert answer["state"] == "accepted", answer["state"]
    assert _thread_block(answer["targets"][site_tickets.THREAD_TARGET]) == _thread_block(page.text), \
        "the polled thread is a second serialisation of the page's"
    assert _flat(answer["targets"][site_tickets.COUNT_TARGET]) == _count_block(page.text), \
        "the polled count disagrees with the page's"
    assert "a public answer" in answer["targets"][site_tickets.THREAD_TARGET]
    assert 'id="tk-thread" data-thread="/group1/tickets/1/thread" data-state="accepted"' in page.text, \
        "the region does not name its own address and state"


@pytest.mark.asyncio
async def test_the_live_fragment_never_carries_a_hidden_note(installed, config_dir):
    """The live path runs through the PAGE's audience filter: a hidden note is absent from every answer."""
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        note = await ticket_actions.post_ticket_reply(_staffer(installed), ticket_id=1,
                                                      body="internal note, never shown",
                                                      hidden=True)
        assert note.success, note.message
        reply = await ticket_actions.post_ticket_reply(_staffer(installed), ticket_id=1,
                                                       body="a public answer")
        assert reply.success, reply.message
        fragment = await client.get("/group1/tickets/1/thread")
        stranger = await client.get("/group1/tickets/999/thread")
    assert fragment.status_code == 200
    assert "a public answer" in fragment.text, "the visible reply is missing from the live payload"
    assert "internal note, never shown" not in fragment.text, \
        "the hidden note reached the live payload"
    assert str(_hidden_message(installed)["id"]) not in fragment.text, \
        "the hidden note's row id is in the live payload"
    assert stranger.status_code == 404, "another ticket's thread answered the live path"


@pytest.mark.asyncio
async def test_a_settled_ticket_is_never_polled(installed, config_dir):
    """A closed ticket states its state once and the region is not asked again."""
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        opened = await client.get("/group1/tickets/1")
        closed = await ticket_actions.close_ticket(_staffer(installed), ticket_id=1,
                                                   resolution="Settled.")
        assert closed.success, closed.message
        settled = await client.get("/group1/tickets/1")
        answer = await client.get("/group1/tickets/1/thread")
    assert 'data-state="open"' in opened.text
    assert 'data-state="closed"' in settled.text, "a closed thread's region does not state its state"
    assert answer.json()["state"] == "closed", "the fragment does not say the ticket is settled"
    # the CLIENT's half, read off the file: the settled guard runs BEFORE any timer exists, and an
    # answer that says "closed" settles the region and stops the one timer that is running.
    script = THREAD_SCRIPT.read_text(encoding="utf-8")
    guard = script.index('live.getAttribute("data-state") === "closed"')
    assert guard < script.index("window.sitePoll("), \
        "a settled ticket is polled before it is checked"
    assert 'if (answer.state !== "closed") return;' in script, \
        "an answer that reports no close is not told apart from one that does"
    settle = script.split('if (answer.state !== "closed") return;', 1)[1]
    assert 'live.setAttribute("data-state", "closed")' in settle, \
        "the region still says the ticket is open after a close landed"
    assert "poll.stop()" in settle, \
        "an answer that says the ticket closed does not stop the timer"
    assert "location.reload" not in script and "location.href" not in script, \
        "the region reloads the page instead of swapping the band in"


@pytest.mark.asyncio
async def test_the_live_fragment_carries_no_composer(installed, config_dir):
    """A refresh cannot eat a draft: the payload holds no composer, and the script touches no field."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        page = await client.get("/group1/tickets/1")
        fragment = await client.get("/group1/tickets/1/thread")
    assert '<textarea class="sq-msg" id="tk-reply" name="body">' in page.text, \
        "the page draws no composer to protect"
    targets = fragment.json()["targets"]
    for html in targets.values():
        assert "<textarea" not in html, "the live payload carries a text area"
        assert 'name="body"' not in html, "the live payload carries the composer's field"
        assert "tk-reply" not in html, "the live payload carries the composer's element"
        assert "_csrf_token" not in html, "the live payload carries a form token"
    script = THREAD_SCRIPT.read_text(encoding="utf-8")
    assert "tk-reply" not in script, "the script names the composer's field"
    assert "textarea" not in script, "the script reaches for a text area"
    assert ".value" not in script, "the script reads or writes a field value"


# -------------------------------------- the close lands on the reporter's page
#
# THE CLOSE IS THE ANSWER THE REPORTER WAITED FOR, so it is the one event that must not wait for a
# navigation. The pins below compare the SETTLED ANSWER's markup with the CLOSED PAGE's own render:
# both come from the partials the record template includes, so a drift between them fails here rather
# than reaching a reader. What a browser actually paints is UNVERIFIED at this level — these are the
# route's facts plus the script's own rules.

@pytest.mark.asyncio
async def test_a_ticket_closed_between_two_polls_renders_the_band_and_the_swap(installed, config_dir):
    """The settled answer carries the band and the composer's slot, rendered as the closed page is."""
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        opened = await client.get("/group1/tickets/1")
        closed = await ticket_actions.close_ticket(_staffer(installed), ticket_id=1,
                                                   resolution="Settled.")
        assert closed.success, closed.message
        answer = (await client.get("/group1/tickets/1/thread")).json()
        page = await client.get("/group1/tickets/1")
    targets = answer["targets"]
    assert answer["state"] == "closed", "the answer does not say the ticket is settled"
    assert set(targets) == {site_tickets.THREAD_TARGET, site_tickets.COUNT_TARGET,
                            site_tickets.BAND_TARGET, site_tickets.COMPOSE_TARGET}, \
        "the settled answer does not carry the band and the composer's slot"
    # ONE serialisation: what the close sends is what the closed page draws, whitespace aside
    assert _flat(targets[site_tickets.BAND_TARGET]) == _div_inner(page.text, '<div id="tk-band">'), \
        "the band the close sends is not the band the page draws"
    assert _flat(targets[site_tickets.COMPOSE_TARGET]) == \
        _div_inner(page.text, '<div id="tk-compose">'), \
        "the composer's replacement is not the one a fresh load draws"
    band = targets[site_tickets.BAND_TARGET]
    assert "Special K" in band, "the live band does not name who closed the ticket"
    assert "2026-01-02 00:00" in band, "the live band does not say when it closed"
    assert "Settled." in band, "the live band does not carry the closing words"
    assert site_tickets.CLOSED_WITHOUT not in band, \
        "a closure that carries its words still reads live as one that does not"
    # THE CHANGE THE ANSWER HAS TO MAKE: the page the reporter is looking at drew no band and did draw
    # the composer, and neither survives into the settled answer
    assert _div_inner(opened.text, '<div id="tk-band">') == "", "the open page already draws a band"
    assert 'id="tk-reply"' in _div_inner(opened.text, '<div id="tk-compose">'), \
        "the open page draws no composer for the close to take away"
    for html in targets.values():
        assert "<textarea" not in html, "the settled answer carries a text area"
        assert 'name="body"' not in html, "the settled answer carries the composer's field"
        assert "tk-reply" not in html, "the settled answer carries the composer's element"


@pytest.mark.asyncio
async def test_a_withheld_closure_lands_live_as_the_desks_own_sentence(installed, config_dir):
    """The withheld case renders as a fresh load does: the closer, the time, and no quotation."""
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        await client.get("/group1/tickets/1")
        closed = await ticket_actions.close_ticket(_staffer(installed), ticket_id=1,
                                                   resolution="Settled.", resolution_hidden=True)
        assert closed.success, closed.message
        answer = (await client.get("/group1/tickets/1/thread")).json()
        page = await client.get("/group1/tickets/1")
    band = answer["targets"][site_tickets.BAND_TARGET]
    assert _flat(band) == _div_inner(page.text, '<div id="tk-band">'), \
        "the withheld band the close sends is not the one the page draws"
    assert site_tickets.CLOSED_WITHOUT in band, "the withheld close sends no closure at all"
    assert "Settled." not in band, "the withheld closing words reached the live answer"
    assert "Special K" in band and "2026-01-02 00:00" in band, \
        "the withheld live band drops the closer or the time"
    assert not re.search(r"—\s*</p>", band), "an empty quotation is left behind the dash"


@pytest.mark.asyncio
async def test_an_open_ticket_keeps_the_settled_markup_out_of_its_answer(installed, config_dir):
    """A thread that is still moving is refreshed by exactly what it always was — two targets."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        answer = (await client.get("/group1/tickets/1/thread")).json()
    assert set(answer["targets"]) == {site_tickets.THREAD_TARGET, site_tickets.COUNT_TARGET}, \
        "an open ticket's answer carries settled markup"


@pytest.mark.asyncio
async def test_the_support_entry_carries_the_callers_own_unread_count(installed, config_dir):
    """The badge is the caller's, drawn server-side, and opening the ticket clears it."""
    import plugins.tickets.actions as ticket_actions

    users = [{"username": name, "roles": [],
              "password_hash": local_auth.hash_password(PASSWORD,
                                                        iterations=local_auth.MIN_ITERATIONS)}
             for name in ("first", "second")]
    app = build(config_dir, users=users)
    async with _client(app) as client:
        await _sign_in(client, "first")
        assert (await _file_ticket(client)).status_code == 303
        reply = await ticket_actions.post_ticket_reply(_staffer(installed), ticket_id=1,
                                                      body="a public answer")
        assert reply.success, reply.message
        counted = await client.get("/group1/tickets")
        await _sign_in(client, "second")
        foreign = await client.get("/group1/tickets")
        await _sign_in(client, "first")
        opened = await client.get("/group1/tickets/1")
        after = await client.get("/group1/tickets")
    assert '<span class="cnt">1</span>' in _nav_block(counted.text), \
        "the reporter's own unread answer is not on the Support entry"
    assert 'class="cnt"' not in _nav_block(foreign.text), \
        "another reporter's tickets reached the badge"
    assert 'class="cnt"' not in _nav_block(opened.text), \
        "the thread page still counts the answer it is showing"
    assert 'class="cnt"' not in _nav_block(after.text), \
        "opening the ticket did not clear the badge"


@pytest.mark.asyncio
async def test_a_signed_out_visitor_gets_no_badge(installed, config_dir):
    """Signed out is no figure at all — and the menu still renders."""
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        reply = await ticket_actions.post_ticket_reply(_staffer(installed), ticket_id=1,
                                                      body="a public answer")
        assert reply.success, reply.message
    async with _client(app) as anon:
        page = await anon.get("/group1/tickets")
    assert page.status_code == 200
    assert 'class="cnt"' not in _nav_block(page.text), "an anonymous visitor was given a figure"
    assert "Support" in _nav_block(page.text), "the menu entry disappeared with the figure"


@pytest.mark.asyncio
async def test_the_thread_and_the_menu_figure_are_server_rendered(installed, config_dir):
    """No JavaScript: the document a bare browser receives carries the thread AND the figure.

    Nothing here runs a script — the assertion is that both are in the bytes the server answered,
    which is what a browser without JavaScript (or with it disabled) renders.
    """
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client, subject="Kicked from the server")).status_code == 303
        reply = await ticket_actions.post_ticket_reply(_staffer(installed), ticket_id=1,
                                                      body="a public answer")
        assert reply.success, reply.message
        listing = await client.get("/group1/tickets")
        thread = await client.get("/group1/tickets/1")
    assert '<span class="cnt">1</span>' in _nav_block(listing.text)
    assert "Kicked from the server" in listing.text
    assert "a public answer" in _thread_block(thread.text), \
        "the thread is not in the document a browser is handed"
    assert "Kicked from the server" in thread.text


# ------------------------------------------------ the Support count updates itself
#
# THE FIGURE IS THE CALLER'S and the endpoint is the page's OWN read (`support_badge` ->
# `ticket_unread_mine`), both resolved by the request. The pins below stay at the HTTP/markup level:
# what the endpoint answers, what the document carries for the script to read, and which file owns
# the cadence. The rendered result after a tick is UNVERIFIED here (no browser).

COUNT_SCRIPT = (Path(__file__).resolve().parent.parent / "services" / "webservice" / "static"
                / "site-nav-count.js")
POLL_SCRIPT = (Path(__file__).resolve().parent.parent / "services" / "webservice" / "static"
               / "site-poll.js")


def _support_entry(markup: str) -> str:
    """The Support anchor alone — the element the count script hooks and updates."""
    found = re.search(r"<a\b[^>]*>[^<]*Support(?:<span class=\"cnt\">\d+</span>)?</a>", _nav_block(markup))
    assert found is not None, "the menu draws no Support entry"
    return found.group(0)


@pytest.mark.asyncio
async def test_the_count_endpoint_answers_the_signed_in_viewers_own_figure(installed, config_dir):
    """One figure, the caller's: another reporter and an anonymous visitor each answer nothing waiting."""
    import plugins.tickets.actions as ticket_actions

    users = [{"username": name, "roles": [],
              "password_hash": local_auth.hash_password(PASSWORD, iterations=local_auth.MIN_ITERATIONS)}
             for name in ("first", "second")]
    app = build(config_dir, users=users)
    async with _client(app) as client:
        await _sign_in(client, "first")
        assert (await _file_ticket(client)).status_code == 303
        reply = await ticket_actions.post_ticket_reply(_staffer(installed), ticket_id=1,
                                                      body="a public answer")
        assert reply.success, reply.message
        counted = await client.get(f"/group1{site_tickets.UNREAD_PATH}")
        await _sign_in(client, "second")
        foreign = await client.get(f"/group1{site_tickets.UNREAD_PATH}")
        await _sign_in(client, "first")
        await client.get("/group1/tickets/1")
        seen = await client.get(f"/group1{site_tickets.UNREAD_PATH}")
    async with _client(app) as anon:
        anonymous = await anon.get(f"/group1{site_tickets.UNREAD_PATH}")
    assert counted.status_code == 200, counted.text
    assert counted.json() == {"count": 1}, counted.text
    assert foreign.json() == {"count": 0}, "another reporter's tickets reached the figure"
    assert seen.json() == {"count": 0}, "the answer the thread page showed is still counted"
    assert anonymous.json() == {"count": 0}, "an anonymous visitor was given a figure"
    # NOT CACHEABLE: the figure is the caller's own, so no store and no shared cache may hand it on
    assert counted.headers["cache-control"] == "no-store", counted.headers
    assert "cookie" in counted.headers.get("vary", "").lower(), counted.headers


@pytest.mark.asyncio
async def test_the_endpoint_and_the_page_print_the_same_figure(installed, config_dir):
    """ONE notion of unread: the live figure and the document's badge are the same read."""
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        reply = await ticket_actions.post_ticket_reply(_staffer(installed), ticket_id=1,
                                                      body="a public answer")
        assert reply.success, reply.message
        page = await client.get("/group1/tickets")
        answer = await client.get(f"/group1{site_tickets.UNREAD_PATH}")
    assert '<span class="cnt">1</span>' in _support_entry(page.text)
    assert answer.json()["count"] == 1, "the live figure disagrees with the rendered badge"


@pytest.mark.asyncio
async def test_the_support_entry_carries_the_figure_the_script_reads(installed, config_dir):
    """The markup hooks the script reads: its own address, and the figure the endpoint answers."""
    import plugins.tickets.actions as ticket_actions

    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        reply = await ticket_actions.post_ticket_reply(_staffer(installed), ticket_id=1,
                                                      body="a public answer")
        assert reply.success, reply.message
        page = await client.get("/group1/tickets")
        answer = await client.get(f"/group1{site_tickets.UNREAD_PATH}")
    entry = _support_entry(page.text)
    # the hook's spelling comes from the PAGE MODULE, so a moved address reds here instead of shipping
    # a script that asks the wrong one
    assert f'data-count-url="/group1{site_tickets.UNREAD_PATH}"' in entry, entry
    assert f'data-count="{answer.json()["count"]}"' in entry, entry
    assert '<span class="cnt">1</span>' in entry, entry


@pytest.mark.asyncio
async def test_a_zero_figure_draws_no_badge_and_no_figure_attribute(installed, config_dir):
    """Zero is NO badge: no element and no ``data-count`` — but the address stays, so one can arrive."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        page = await client.get("/group1/tickets")
        answer = await client.get(f"/group1{site_tickets.UNREAD_PATH}")
    entry = _support_entry(page.text)
    assert answer.json() == {"count": 0}
    assert 'class="cnt"' not in entry, "a zero figure was drawn as a badge"
    assert "data-count=" not in entry, "a zero figure was carried on the entry"
    assert f'data-count-url="/group1{site_tickets.UNREAD_PATH}"' in entry, \
        "the entry cannot be asked again, so an arriving answer would stay invisible"


@pytest.mark.asyncio
async def test_every_site_page_ships_the_cadence_and_the_count_script(installed, config_dir):
    """The count follows a visitor on ANY page — and the shared helper is loaded before its users."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        elsewhere = await client.get("/group1/players")
        thread = await client.get("/group1/tickets/1")
    for page in (elsewhere, thread):
        assert "/static/site-poll.js" in page.text, "the shared cadence is not loaded on this page"
        assert "/static/site-nav-count.js" in page.text, "the count script is not loaded on this page"
        assert page.text.index("/static/site-poll.js") < page.text.index("/static/site-nav-count.js"), \
            "the count script is loaded before the cadence it uses"
    assert "/static/site-tickets-thread.js" not in elsewhere.text, \
        "the thread script is loaded on a page that draws no thread"
    assert thread.text.index("/static/site-poll.js") < thread.text.index("/static/site-tickets-thread.js"), \
        "the thread script is loaded before the cadence it uses"


def test_the_cadence_lives_in_one_shared_helper():
    """ONE timer, one visibility rule: the thread script and the count script both use the helper."""
    poll = POLL_SCRIPT.read_text(encoding="utf-8")
    thread = THREAD_SCRIPT.read_text(encoding="utf-8")
    count = COUNT_SCRIPT.read_text(encoding="utf-8")
    assert "window.sitePoll" in poll and "setInterval(" in poll, "the helper owns no timer"
    assert "document.hidden" in poll, "a hidden tab is not paused"
    assert "visibilitychange" in poll, "a tab becoming visible again is not asked at once"
    assert "setInterval(" not in thread, "the thread script carries a second copy of the cadence"
    assert "setInterval(" not in count, "the count script carries a second copy of the cadence"
    assert "window.sitePoll(" in thread and "window.sitePoll(" in count, \
        "a script does not use the shared cadence"


def test_a_failed_attempt_changes_nothing_and_is_silent():
    """A 500 or an offline endpoint paints nothing and writes nothing to the console."""
    poll = POLL_SCRIPT.read_text(encoding="utf-8")
    count = COUNT_SCRIPT.read_text(encoding="utf-8")
    for script in (poll, count):
        assert "console." not in script, "a failed tick writes to the console"
    assert ".catch(" in poll, "a rejected fetch is not handled"
    # the answer is painted only when one ARRIVED: a refused request answers null (`reply.ok ? … : null`)
    assert "reply.ok ? reply.json() : null" in poll, poll
    assert "if (!answer) return;" in poll, "the paint runs on an empty answer"


def test_the_count_script_never_writes_a_zero_and_never_leaves_a_stale_figure():
    """1 -> 2 writes the figure; 1 -> none removes BOTH the badge and the attribute."""
    count = COUNT_SCRIPT.read_text(encoding="utf-8")
    assert "count > 0" in count, "a zero figure is not special-cased"
    assert count.index("count > 0") < count.index("textContent"), \
        "the figure is written before zero is ruled out"
    assert "removeChild" in count or ".remove()" in count, "a zero figure leaves the badge on screen"
    assert 'removeAttribute("data-count")' in count, "a zero figure leaves the attribute on screen"
    assert "createElement" in count, "an arriving answer cannot create the badge"


# ------------------------------------- the file field wears the site's own button
#
# THE CONTRACT IS THE CONSOLE'S, THE BUTTON IS THE SITE'S. A raw ``<input type="file">`` is painted by
# the BROWSER (its button, its language); both site forms therefore draw a control carrying
# ``data-file-pick``, ONE input clipped out of sight (never ``display:none``, never ``aria-hidden`` —
# either would drop it from the tab order and from a screen reader), a ``<label for=...>`` wearing the
# SITE's own ``.btn``, and a ``[data-file-name]`` span that ``/static/filepick.js`` fills. The words for
# several chosen files come from the PAGE (a ``{% trans %}`` attribute), never from the script.

FILEPICK_JS = (Path(__file__).resolve().parent.parent / "services" / "webservice" / "static"
               / "filepick.js")

#: the console's own file-control classes — none of them may appear on a site page.
CONSOLE_FILE_CLASSES = ("file-pick-control", "file-input-sr")


def _file_block(markup: str, element_id: str) -> str:
    """The markup of ONE file control: its ``data-file-pick`` holder, input, button and name span."""
    holder = markup.find("data-file-pick")
    assert holder != -1, "the page draws no data-file-pick control"
    start = markup.rfind("<span", 0, holder)
    end = markup.find("</span>", markup.find("data-file-name", holder))
    assert end != -1, "the control draws no data-file-name span"
    block = markup[start:end + len("</span>")]
    assert f'id="{element_id}"' in block, f"the control around #{element_id} is not the one drawn"
    return block


def _assert_site_file_control(block: str, element_id: str, *, multiple: bool) -> None:
    """The clipped input, the site's button label, the name span — one control, both forms."""
    tag = _control(block, element_id)
    assert 'type="file"' in tag, "the control is not a file input"
    assert f'name="{site_tickets.FILE_FIELD}"' in tag, \
        "the input carries no name, so a script-less submit posts nothing"
    assert re.search(r'class="[^"]*\bfilefield-input\b', tag), \
        "the input does not wear the clipped class"
    assert "aria-hidden" not in tag, "the input is hidden from a screen reader"
    assert "style=" not in tag, "the input is hidden inline instead of by the sheet"
    assert "aria-label=" in tag, "the input is drawn without an accessible name"
    if multiple:
        assert "multiple" in tag, "the picker cannot take several files"
    assert f'<label class="btn" for="{element_id}">' in block, \
        "the control wears no label with the site's own button class"
    assert "data-file-name" in block, "the control draws no span for the chosen names"
    assert 'aria-live="polite"' in block, "the chosen names are not announced"


def _sheet() -> str:
    """The site sheet, as bytes — the clip rule and the button are its facts, not the template's."""
    return SITE_CSS.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_the_new_ticket_form_puts_the_browser_picker_behind_the_sites_button(installed,
                                                                                  config_dir):
    """The form's file field is the site's: clipped input, ``.btn`` label, ``data-file-name`` span."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        page = await client.get(f"{site_tickets.NEW_PATH}")
    assert page.status_code == 200
    _assert_site_file_control(_file_block(page.text, "tk-files"), "tk-files", multiple=True)
    assert "/static/filepick.js" in page.text, "the form never loads the readout script"
    for console_class in CONSOLE_FILE_CLASSES:
        assert console_class not in page.text, f"the site page wears the console's {console_class}"
    assert 'class="file-pick"' not in page.text and 'class="file-name"' not in page.text, \
        "the site page wears a console class"
    # the clipped shape is the SHEET's, and the sheet styles the class the input wears
    sheet = _sheet()
    clipped = re.search(r"\.filefield-input\s*\{([^}]*)\}", sheet)
    assert clipped is not None, "the sheet carries no clip rule for the input's class"
    assert "clip:" in clipped.group(1) and "position: absolute" in clipped.group(1), \
        "the clipped class is not clipped out of sight"
    assert "display: none" not in clipped.group(1), "the input is hidden instead of clipped"
    assert ".filefield-input:focus-visible + label.btn" in sheet, \
        "the keyboard focus ring is missing from the clipped input"
    assert re.search(r"(^|\n)\.btn \{", sheet), "the sheet draws no .btn to wear"


@pytest.mark.asyncio
async def test_the_reply_composer_puts_the_browser_picker_behind_the_sites_button(installed,
                                                                                 config_dir):
    """The composer is the SECOND form, and it draws the same control with its own input id."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        assert (await _file_ticket(client)).status_code == 303
        page = await client.get("/group1/tickets/1")
        listing = await client.get(f"{site_tickets.NEW_PATH}")
    assert page.status_code == 200
    _assert_site_file_control(_file_block(page.text, "tk-reply-files"), "tk-reply-files",
                              multiple=True)
    assert "/static/filepick.js" in page.text, "the composer never loads the readout script"
    for console_class in CONSOLE_FILE_CLASSES:
        assert console_class not in page.text, f"the site page wears the console's {console_class}"
    # ONE holder per form: the composer's page draws the composer's alone, the form page its own
    assert page.text.count("data-file-pick") == 1, "the composer's page draws a second control"
    assert listing.text.count("data-file-pick") == 1, "the form's page draws a second control"


@pytest.mark.asyncio
async def test_the_chosen_count_words_come_from_the_page(installed, config_dir):
    """One file reads as its name; several read as the PAGE's sentence, in the page's language."""
    app = build(config_dir)
    async with _client(app) as client:
        await _sign_in(client)
        english = await client.get(f"{site_tickets.NEW_PATH}")
        client.cookies.set(i18n.COOKIE_NAME, "de")
        german = await client.get(f"{site_tickets.NEW_PATH}")
    assert 'data-files-chosen="{n} files chosen"' in english.text, \
        "the control carries no count sentence for several files"
    assert 'data-files-chosen="{n} Dateien gewählt"' in german.text, \
        "the count sentence is not translated for the reader"
    script = FILEPICK_JS.read_text(encoding="utf-8")
    assert "files chosen" not in script, "the count words are hard-coded in the script"
    assert "data-files-chosen" in script, "the script does not read the page's count sentence"


#: the shipped script driven against a minimal DOM — the count readout and the name readout.
_FILEPICK_HARNESS = r"""
"use strict";
const fs = require("fs");
const SOURCE = fs.readFileSync(process.argv[2], "utf8");

function boot(attributes) {
  const handlers = {};
  const input = {
    files: [],
    addEventListener(kind, fn) { (handlers[kind] = handlers[kind] || []).push(fn); },
    fire() { (handlers.change || []).forEach((fn) => fn({})); },
  };
  const name = { textContent: "", classList: { toggle() {} } };
  const control = {
    getAttribute(key) {
      return Object.prototype.hasOwnProperty.call(attributes, key) ? attributes[key] : null;
    },
    querySelector(selector) {
      if (selector === 'input[type="file"]') { return input; }
      if (selector === "[data-file-name]") { return name; }
      return null;
    },
  };
  new Function("document", "window", SOURCE)({
    readyState: "complete",
    addEventListener() {},
    querySelectorAll(selector) { return selector === "[data-file-pick]" ? [control] : []; },
  }, {});
  return { input, name };
}

const result = {};
const words = { "data-files-chosen": "{n} files chosen" };

let control = boot(words);
control.input.files = [{ name: "a.acmi", size: 1 }, { name: "b.acmi", size: 1 },
                       { name: "c.acmi", size: 1 }];
control.input.fire();
result.several = control.name.textContent;

control = boot(words);
control.input.files = [{ name: "only.acmi", size: 1 }];
control.input.fire();
result.one = control.name.textContent;

control = boot(words);
control.input.files = [];
control.input.fire();
result.none = control.name.textContent;

control = boot({});
control.input.files = [{ name: "x.acmi", size: 1 }, { name: "y.acmi", size: 1 }];
control.input.fire();
result.noWords = control.name.textContent;

process.stdout.write(JSON.stringify(result));
"""

requires_node = pytest.mark.skipif(shutil.which("node") is None,
                                   reason="node is not installed: the shipped script cannot be run")


@requires_node
def test_the_script_counts_the_files_in_the_pages_own_words(tmp_path):
    """Driven by the SHIPPED script: 3 files read as the page's sentence, 1 as its name, 0 as nothing."""
    harness = tmp_path / "filepick_count.js"
    harness.write_text(_FILEPICK_HARNESS, encoding="utf-8")
    done = subprocess.run(["node", str(harness), str(FILEPICK_JS)],
                          capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stderr
    answer = json.loads(done.stdout)
    assert answer["several"] == "3 files chosen", answer
    assert answer["one"] == "only.acmi", "one file's NAME is what the reader wants, not a count"
    assert answer["none"] == "", "the browser's own wording was left behind"
    assert answer["noWords"] == "x.acmi", \
        "a control with no count sentence stopped reading the first file's name"



# ---------------------------------------------- the picker's two empties, and the labels that stay
#
# A type may declare that it is only for a caller the desk can TELL is banned (``banned_only``), so
# the form's own list can be empty on a desk that IS configured — "no ticket type is configured" is
# then a lie about a table that holds one, offered to somebody else. The page owes a second sentence
# for that cause, and the label map has to survive the filtering: a ticket filed before the type was
# withheld still renders by NAME in the reporter's own list and thread, never as its raw id.

#: The desk an installation has when the ban appeal is the ONLY type it configures.
APPEAL_ONLY = {"types": [{"id": "unban", "label": "Unban request",
                          "help": "Ask us to lift a ban.", "banned_only": True}]}

#: The two sentences the compose page can print over an empty picker.
NOT_CONFIGURED = "No ticket type is configured, so a ticket cannot be filed."
APPEAL_NOT_FOR_YOU = ("The ban appeal is the only ticket type here, and it is offered to banned "
                      "players.")

def _ban_state(monkeypatch, *, banned: bool | None) -> None:
    """Stand in for the mission plugin's ``player_bans`` read, on the module the registry HOLDS.

    The suite's registry fixture re-imports the plugin's modules, so the desk's module object is not
    the one this test file imported: the stand-in goes on the LIVE module, or it patches a stale copy
    and the desk goes on reading the real seam (which has no mission plugin, and so answers "cannot
    tell").
    """
    from core.actions import ActionResult

    desk = importlib.import_module("plugins.tickets.actions")

    async def fake(qualname, ctx, **params):
        return ActionResult(success=True, message="", data={"banned": banned, "bans": []})

    monkeypatch.setattr(desk, "read_action", fake)


def _discord_visitor(app, *, subject: str = "4711") -> None:
    """Make this shell's identity a DISCORD one — the only link the roster can be read off.

    A local username is not a snowflake, so the desk cannot resolve a linked player for it and every
    method of the ban read answers "cannot tell"; this is what puts a signed-in visitor on the
    roster's own footing.
    """
    from services.webservice.auth import Identity
    from services.webservice.scope import Scope

    who = Identity(subject=subject, backend="discord", roles=frozenset(), display_name="Pilot",
                   scope=Scope.restricted(()))
    app.state.webui_auth.authenticate = lambda request: who


@pytest.mark.asyncio
async def test_the_compose_page_says_the_appeal_is_for_banned_players(installed, config_dir,
                                                                      monkeypatch):
    """A linked, unbanned visitor on an appeal-only desk: a type IS configured, just not for them."""
    monkeypatch.setattr(ticket_types, "plugin_config", lambda: dict(APPEAL_ONLY))
    installed.players[4711] = "a" * 32
    _ban_state(monkeypatch, banned=False)
    app = build(config_dir)
    _discord_visitor(app)

    async with _client(app) as client:
        page = await client.get(site_tickets.NEW_PATH)

    assert page.status_code == 200
    assert APPEAL_NOT_FOR_YOU in page.text
    assert NOT_CONFIGURED not in page.text, \
        "a configured desk must not read as an unconfigured one"
    assert 'name="ticket_type"' not in page.text, "no type is offered, so there is nothing to pick"


@pytest.mark.asyncio
async def test_a_banned_reporter_still_gets_the_appeal_form(installed, config_dir, monkeypatch):
    """The same desk, the same visitor, one active ban: the form is drawn and neither sentence is."""
    monkeypatch.setattr(ticket_types, "plugin_config", lambda: dict(APPEAL_ONLY))
    installed.players[4711] = "a" * 32
    _ban_state(monkeypatch, banned=True)
    app = build(config_dir)
    _discord_visitor(app)

    async with _client(app) as client:
        page = await client.get(site_tickets.NEW_PATH)

    assert page.status_code == 200
    assert 'name="ticket_type" value="unban"' in page.text
    assert APPEAL_NOT_FOR_YOU not in page.text
    assert NOT_CONFIGURED not in page.text


@pytest.mark.asyncio
async def test_a_desk_with_no_type_at_all_still_says_so(installed, config_dir, monkeypatch):
    """The other emptiness keeps its own sentence: nothing is configured, so nothing is withheld."""
    monkeypatch.setattr(ticket_types, "plugin_config", lambda: {"types": []})
    app = build(config_dir)
    _discord_visitor(app)

    async with _client(app) as client:
        page = await client.get(site_tickets.NEW_PATH)

    assert NOT_CONFIGURED in page.text
    assert APPEAL_NOT_FOR_YOU not in page.text


@pytest.mark.asyncio
async def test_a_ticket_filed_as_the_appeal_keeps_its_label_once_it_is_withheld(
        installed, config_dir, monkeypatch):
    """The list row AND the thread fact name the type while the picker no longer offers it."""
    monkeypatch.setattr(ticket_types, "plugin_config", lambda: dict(APPEAL_ONLY))
    installed.players[4711] = "a" * 32
    _ban_state(monkeypatch, banned=True)          # filed while the appeal is still offered
    app = build(config_dir)
    _discord_visitor(app)
    async with _client(app) as client:
        page = await client.get(site_tickets.NEW_PATH)
        created = await client.post(site_tickets.NEW_PATH,
                                    data={"_csrf_token": _token(page.text),
                                          "ticket_type": "unban",
                                          "subject": "Please lift it",
                                          "body": "It was a year ago and I have not done it "
                                                  "again."})
        assert created.status_code == 303, created.text
        thread_href = created.headers["location"]

        _ban_state(monkeypatch, banned=False)      # unbanned: the desk withholds the kind now
        listing = await client.get(site_tickets.LIST_PATH)
        assert listing.status_code == 200
        assert "Unban request" in listing.text
        assert ">unban<" not in listing.text, "the raw id is never the reader's label"

        thread = await client.get(thread_href)
        assert thread.status_code == 200
        assert "Unban request" in thread.text



# ---------------------------------------------------- the name a LINKED reporter is not asked for

class _LinkCursor:
    """The cursor ``reads.player_for_discord`` runs against: the ``players`` rows of one Discord id.

    The statement's own ordering rule (``manual DESC LIMIT 1``) is modelled here, so a pin can say
    WHICH of two rows the read answers. The SQL itself is PostgreSQL's and is unverified without one.
    """

    def __init__(self, rows: dict[int, list[dict]] | None = None):
        self.rows = {int(key): [dict(row) for row in value]
                     for key, value in (rows or {}).items()}
        self.asked: list[tuple[str, tuple]] = []
        self.row: dict | None = None

    async def execute(self, statement, params=()):
        self.asked.append((" ".join(str(statement).split()), tuple(params or ())))
        rows = self.rows.get(int(params[0])) if params else []
        ordered = sorted(rows or [], key=lambda row: bool(row.get("manual")), reverse=True)
        self.row = ordered[0] if ordered else None

    async def fetchone(self):
        return self.row


@pytest.mark.asyncio
async def test_the_linked_player_read_is_one_statement_carrying_both_columns():
    """One statement, one row: the ucid AND the plain name, the manual link ordered first."""
    cur = _LinkCursor({4711: [{"ucid": "abc123", "name": "Nash", "manual": False}]})

    player = await ticket_reads.player_for_discord(cur, 4711)

    assert player == {"ucid": "abc123", "name": "Nash"}
    assert len(cur.asked) == 1, "the read issued more than one statement"
    statement, params = cur.asked[0]
    assert statement == ("SELECT p.ucid, p.name FROM players p WHERE p.discord_id = %s "
                         "ORDER BY p.manual DESC LIMIT 1"), statement
    assert params == (4711,)


@pytest.mark.asyncio
async def test_a_manual_link_wins_over_an_automatic_one():
    """Two rows for one snowflake: the roster's manual link is the player the read answers."""
    cur = _LinkCursor({4711: [{"ucid": "auto", "name": "Auto", "manual": False},
                              {"ucid": "manual", "name": "Manual", "manual": True}]})

    player = await ticket_reads.player_for_discord(cur, 4711)

    assert player == {"ucid": "manual", "name": "Manual"}


@pytest.mark.asyncio
async def test_a_discord_id_nobody_is_linked_to_answers_none():
    """Unknown id: no row, so no player — and a row carrying no ucid is nobody linked too."""
    cur = _LinkCursor({4711: [{"ucid": None, "name": "Ghost", "manual": True}]})

    assert await ticket_reads.player_for_discord(cur, 9999) is None
    assert await ticket_reads.player_for_discord(_LinkCursor(), 4711) is None


@pytest.mark.asyncio
async def test_the_page_reads_the_roster_for_a_discord_identity_only(installed, monkeypatch):
    """The visitor's OWN snowflake is the key; a local subject asks nobody."""
    from test_tickets_actions import site as site_ctx

    asked: list[int] = []

    async def fake(cur, discord_id):
        asked.append(int(discord_id))
        return {"ucid": "abc123", "name": "Nash"}

    monkeypatch.setattr(ticket_reads, "player_for_discord", fake)
    pool = _Pool(installed)

    linked = await site_tickets._linked_player(site_ctx(pool, subject="4711"))
    assert linked == {"ucid": "abc123", "name": "Nash"}
    assert asked == [4711], "the page asked the roster for somebody else's id"

    assert await site_tickets._linked_player(site_ctx(pool, subject="visitor")) is None
    assert asked == [4711], "a local account's username was sent to the roster"


@pytest.mark.asyncio
async def test_a_roster_that_cannot_be_read_is_the_unlinked_form(installed, monkeypatch):
    """A failed read is no refusal: the visitor is asked for the name as before."""
    from test_tickets_actions import site as site_ctx

    async def broken(cur, discord_id):
        raise RuntimeError("the roster is gone")

    monkeypatch.setattr(ticket_reads, "player_for_discord", broken)

    assert await site_tickets._linked_player(site_ctx(_Pool(installed), subject="4711")) is None


def _hidden_name(markup: str) -> str:
    """The value the form's HIDDEN in-game name field carries."""
    found = re.search(r'<input type="hidden" name="in_game_name" value="([^"]*)"', markup)
    assert found is not None, "the linked form carries no hidden in_game_name field"
    return found.group(1)


@pytest.mark.asyncio
async def test_a_linked_reporter_is_shown_their_name_and_never_asked_for_it(
        installed, config_dir, monkeypatch):
    """The field is a fact: the label, the player's name, and the value in a hidden input."""
    async def fake(cur, discord_id):
        return {"ucid": "abc123", "name": "Nash"}

    monkeypatch.setattr(ticket_reads, "player_for_discord", fake)
    app = build(config_dir)
    _discord_visitor(app)

    async with _client(app) as client:
        page = await client.get(site_tickets.NEW_PATH)

    assert page.status_code == 200
    assert 'id="tk-name"' not in page.text, "a linked reporter is still offered a text field"
    assert 'name="in_game_name"' in page.text, "the linked form no longer submits the name"
    assert _hidden_name(page.text) == "Nash", "the hidden field does not carry the player's name"
    assert "Nash" in re.sub(r'<input[^>]*>', "", page.text), \
        "the player's name is not rendered as a fact"


@pytest.mark.asyncio
async def test_an_unlinked_reporter_is_still_asked_and_the_field_keeps_the_username(
        installed, config_dir, monkeypatch):
    """The control: nobody linked, the editable field is there with the signed-in name in it."""
    async def nobody(cur, discord_id):
        return None

    monkeypatch.setattr(ticket_reads, "player_for_discord", nobody)
    app = build(config_dir)

    async with _client(app) as client:
        await _sign_in(client)
        page = await client.get("/group1/tickets/new")

    name = _control(page.text, "tk-name")
    assert 'type="text"' in name and 'name="in_game_name"' in name, \
        "an unlinked reporter lost the editable field"
    assert 'value="visitor"' in name, "the field left the signed-in name out"
    assert 'id="tk-name-fact"' not in page.text, "the unlinked form states a fact it does not have"


@pytest.mark.asyncio
async def test_the_hidden_name_files_the_ticket_the_linked_reporter_was_not_asked_for(
        installed, config_dir, monkeypatch):
    """No typing at all: the value the page rendered is what the write files under."""
    async def fake(cur, discord_id):
        return {"ucid": "abc123", "name": "Nash"}

    monkeypatch.setattr(ticket_reads, "player_for_discord", fake)
    app = build(config_dir)
    _discord_visitor(app)

    async with _client(app) as client:
        page = await client.get(site_tickets.NEW_PATH)
        created = await client.post(site_tickets.NEW_PATH,
                                    data={"_csrf_token": _token(page.text), "ticket_type": "bug",
                                          "subject": "Filed without typing a name",
                                          "body": "It broke.",
                                          "in_game_name": _hidden_name(page.text),
                                          "when": "yesterday"})

    assert created.status_code == 303, created.text
    assert installed.messages[0]["body"] == compose_body("It broke.", "Nash", "yesterday", "")


@pytest.mark.asyncio
async def test_a_submitted_name_that_disagrees_with_the_roster_is_used_as_sent(
        installed, config_dir, monkeypatch):
    """The server-side value wins: a name typed into the hidden field is filed verbatim."""
    async def fake(cur, discord_id):
        return {"ucid": "abc123", "name": "Nash"}

    monkeypatch.setattr(ticket_reads, "player_for_discord", fake)
    app = build(config_dir)
    _discord_visitor(app)

    async with _client(app) as client:
        page = await client.get(site_tickets.NEW_PATH)
        created = await client.post(site_tickets.NEW_PATH,
                                    data={"_csrf_token": _token(page.text), "ticket_type": "bug",
                                          "subject": "Typed a different name",
                                          "body": "It broke.",
                                          "in_game_name": "Someone Else",
                                          "when": "yesterday"})

    assert created.status_code == 303, created.text
    assert installed.messages[0]["body"] == compose_body("It broke.", "Someone Else",
                                                        "yesterday", "")
