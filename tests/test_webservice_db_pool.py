"""The web frontend's OWN database pool.

The public site and the admin console read from a pool the webservice owns, never from the node's
(``ServiceBus.apool`` / ``ctx.node.apool``), so a page — however slow, however many visitors — cannot
take a connection the bot's own work needs. These pins are about that separation only: the pool is a
different object, the statement timeout reaches the connection, the site's seam answers it (and
``None``, never the bot's pool, when it is down), and every read action resolves ``ctx.read_pool`` so
a Discord caller keeps the node's pool exactly as before.
"""
from __future__ import annotations

import pytest

from core.actions import ActionContext, TRANSPORT_DISCORD, TRANSPORT_WEB
from services.webservice import db_pool, site_pages

#: A conninfo psycopg accepts as a string and cannot connect with: nothing here touches a database.
DUMMY_CONNINFO = "dummy"


class FakePool:
    """A stand-in for the node's async pool: the ``conninfo`` the webservice pool is built from."""

    def __init__(self, conninfo: str = DUMMY_CONNINFO):
        self.conninfo = conninfo
        self.closed = False


class FakeNode:
    """A node that carries a pool and nothing else the pool module reads."""

    def __init__(self, conninfo: str = DUMMY_CONNINFO):
        self.apool: FakePool | None = FakePool(conninfo)
        self.locals: dict = {}
        self.config: dict = {}

    def register_callback(self, *args, **kwargs) -> None:
        """A node hook registration: nothing to record here."""

    def unregister_callback(self, *args, **kwargs) -> None:
        """A node hook removal: nothing to record here."""


async def _started(node: FakeNode, config: dict | None = None) -> None:
    """Start the webservice pool against *node*, with no connection opened (``db_pool_min: 0``)."""
    await db_pool.start(node, {"db_pool_min": 0, **(config or {})})


# ------------------------------------------------------------------ a pool of its own, and its life

@pytest.mark.asyncio
async def test_the_webservice_pool_is_a_separate_object_from_the_node_pool():
    """The pool is built FROM the node's conninfo and is not the node's pool."""
    node = FakeNode()
    assert db_pool.pool() is None, "no pool before start()"

    await _started(node)
    try:
        live = db_pool.pool()
        assert live is not None
        assert live is not node.apool, "the webservice must not hand out the node's own pool"
        assert live is not node.apool
        assert live.conninfo == DUMMY_CONNINFO, "the conninfo is the node's, never rebuilt here"
        assert live.name == db_pool.POOL_NAME
    finally:
        await db_pool.close()

    assert db_pool.pool() is None, "no pool after close()"


@pytest.mark.asyncio
async def test_a_second_start_keeps_the_one_pool():
    """A service that starts twice (a master/agent switch) does not create a second pool."""
    node = FakeNode()
    await _started(node)
    try:
        first = db_pool.pool()
        await _started(node)
        assert db_pool.pool() is first
    finally:
        await db_pool.close()


@pytest.mark.asyncio
async def test_close_is_idempotent():
    """Closing twice, and closing before any start, is not an error."""
    await db_pool.close()
    node = FakeNode()
    await _started(node)
    await db_pool.close()
    await db_pool.close()
    assert db_pool.pool() is None


@pytest.mark.asyncio
async def test_a_node_without_a_pool_creates_nothing():
    """An early boot (no node pool yet) leaves the webservice with no pool, not with the node's."""
    node = FakeNode()
    node.apool = None
    await db_pool.start(node, {})
    assert db_pool.pool() is None


# ------------------------------------------------------------------------------- the two timeouts

@pytest.mark.asyncio
async def test_the_statement_timeout_reaches_the_connection():
    """``options`` carries the resolved statement timeout, so a runaway page query is cancelled."""
    node = FakeNode()
    await db_pool.start(node, {"db_pool_min": 0})
    try:
        live = db_pool.pool()
        assert "statement_timeout=15000" in live.kwargs["options"]
        assert live.kwargs["connect_timeout"] == 10
        assert live.timeout == 10.0, "the pool's own wait timeout is the configured one"
    finally:
        await db_pool.close()


@pytest.mark.asyncio
async def test_a_configured_statement_timeout_is_the_one_on_the_connection():
    """A configured value reaches the connection instead of the default."""
    node = FakeNode()
    await db_pool.start(node, {"db_pool_min": 0, "db_statement_timeout": 2500,
                               "db_pool_timeout": 3, "db_pool_max": 4})
    try:
        live = db_pool.pool()
        assert "statement_timeout=2500" in live.kwargs["options"]
        assert live.timeout == 3.0
        assert live.max_size == 4
    finally:
        await db_pool.close()


@pytest.mark.asyncio
async def test_a_recycled_connection_is_checked_before_a_page_gets_it():
    """The pool's ``check`` callback is psycopg_pool's own liveness probe, not ``None``.

    ``psycopg_pool`` stores the constructor's ``check`` in ``pool._check`` (``pool.check`` is the
    pool-wide check-all method). ``check_connection`` pings the connection and raises when it is
    dead, so the pool discards it and opens a fresh one instead of handing it to the next read.
    """
    from psycopg_pool import AsyncConnectionPool

    node = FakeNode()
    await _started(node)
    try:
        live = db_pool.pool()
        assert live._check is AsyncConnectionPool.check_connection
    finally:
        await db_pool.close()


def test_the_resolved_defaults_need_no_config_entry():
    """An installation that writes none of the four keys gets exactly the documented numbers."""
    assert db_pool.resolved(None) == {"min_size": 2, "max_size": 8, "timeout": 10.0,
                                      "statement_timeout": 15000}
    assert db_pool.resolved({}) == db_pool.resolved(None)


def test_a_max_below_the_min_is_raised_to_the_min():
    """A typo cannot make the pool unable to serve one connection."""
    settings = db_pool.resolved({"db_pool_min": 6, "db_pool_max": 2})
    assert settings["max_size"] == 6


# ------------------------------------------------------------------------- the public site's seam

@pytest.mark.asyncio
async def test_the_site_reads_the_webservice_pool_and_never_the_bot_pool():
    """``site_pages.pool()`` answers the webservice pool while it is up, and ``None`` when it is not."""
    node = FakeNode()
    assert site_pages.pool() is None, "a site with no webservice pool renders its empty state"

    await _started(node)
    try:
        assert site_pages.pool() is db_pool.pool()
        assert site_pages.pool() is not node.apool
    finally:
        await db_pool.close()

    assert site_pages.pool() is None, "after close() the site must not fall back to the bot's pool"


@pytest.mark.asyncio
async def test_the_site_answers_none_and_never_a_bus_pool_when_its_own_is_down(monkeypatch):
    """With a ``ServiceBus`` in the registry, a closed webservice pool still answers ``None``.

    The pin above passes whether or not ``site_pages.pool()`` falls back, because this process
    registers no bus: a ``db_pool.pool() or bus.apool`` reads ``None`` there too. Here the bus
    carries a sentinel, so a fallback hands that sentinel to a public page — a connection the bot's
    own work needs — and this assertion is what catches it.
    """
    from types import SimpleNamespace

    from core.services.registry import ServiceRegistry
    from services.servicebus import ServiceBus

    sentinel = _Sentinel()
    monkeypatch.setitem(ServiceRegistry._singletons, ServiceBus,
                        SimpleNamespace(apool=sentinel, node=FakeNode(), servers={}))

    assert site_pages.pool() is None, "a site with no webservice pool must not read the bus's"

    await _started(FakeNode())
    try:
        assert site_pages.pool() is db_pool.pool()
        assert site_pages.pool() is not sentinel
    finally:
        await db_pool.close()

    assert site_pages.pool() is None, "after close() the site must not fall back to the bus's pool"


def test_the_removed_share_is_gone():
    """The slot counter and the bounded view are deleted, not merely unused."""
    for name in ("SITE_POOL_SHARE", "_SharedPool", "_site_slot", "_slots", "_site_slots", "_held"):
        assert not hasattr(site_pages, name), f"site_pages still carries '{name}'"


# --------------------------------------------------------------------- the console's read pool

class _Sentinel:
    """A distinguishable pool object."""


def test_read_pool_is_the_webservice_pool_for_a_console_context():
    """A console context reads from the pool the webservice handed it."""
    node = FakeNode()
    pool = _Sentinel()
    ctx = ActionContext(node=node, bus=None)
    ctx._transport = TRANSPORT_WEB
    ctx._db_pool = pool
    assert ctx.read_pool is pool


def test_read_pool_is_the_node_pool_for_a_discord_context():
    """The control case: the bot's path is unchanged — a Discord context reads the node's pool."""
    node = FakeNode()
    ctx = ActionContext(node=node, bus=None)
    ctx._transport = TRANSPORT_DISCORD
    assert ctx._db_pool is None, "a non-web transport carries no pool of its own"
    assert ctx.read_pool is node.apool


def test_read_pool_is_none_for_a_node_without_a_pool():
    """A hand-built context over a node with no pool answers ``None``, as it always did."""
    node = FakeNode()
    node.apool = None
    assert ActionContext(node=node, bus=None).read_pool is None


def test_the_raw_web_builder_leaves_the_pool_unset():
    """``from_web`` does not pick a pool: the console's own builders set it, so a write context
    built from it keeps the node's pool for its writes."""
    node = FakeNode()
    identity = type("Identity", (), {"roles": (), "scope": None, "shown_name": "x",
                                     "backend": "local", "subject": "x"})()
    ctx = ActionContext.from_web(identity, node, None)
    assert ctx._db_pool is None
    assert ctx.read_pool is node.apool


# ------------------------------------------------- the console's own builders, through the request

def _bare_request(state=None):
    """A request carrying only its application state: no session, no headers, no identity."""
    from types import SimpleNamespace

    from starlette.requests import Request

    app = SimpleNamespace(state=state if state is not None else SimpleNamespace())
    return Request({"type": "http", "http_version": "1.1", "method": "GET", "scheme": "https",
                    "path": "/", "raw_path": b"/", "query_string": b"", "root_path": "",
                    "app": app, "headers": []})


def test_a_context_for_a_read_page_carries_the_webservice_pool(monkeypatch):
    """``context_for`` — the builder every read page uses — sets the webservice pool.

    The sentinel is installed as the SERVICE's pool and the context is built through the builder, so
    a builder that stops setting ``_db_pool`` is caught: its reads fall back to the node's pool,
    which is the sharing this separation exists to remove. Setting ``_db_pool`` by hand (the pin
    above) proves the property, never the builder.
    """
    from services.webservice.pages import actions as actions_page

    sentinel = _Sentinel()
    monkeypatch.setattr(db_pool, "pool", lambda: sentinel)

    ctx = actions_page.context_for(_bare_request())
    assert ctx.transport == TRANSPORT_WEB
    assert ctx._db_pool is sentinel
    assert ctx.read_pool is sentinel, "a read page must draw the webservice pool, not the node's"


@pytest.mark.parametrize("module_name", ["services.webservice.pages.mods",
                                         "services.webservice.pages.music",
                                         "services.webservice.pages.squadrons"])
def test_a_page_write_builder_keeps_the_webservice_pool(monkeypatch, module_name):
    """Each page's ``replace(...)`` write builder inherits the pool from ``context_for``.

    The three builders graft the actor onto a ``context_for`` base, so the pool travels beside the
    scope and the roles: a builder that drops ``_db_pool`` sends THAT page's reads back to the
    node's pool while every other page stays correct.
    """
    import importlib
    from types import SimpleNamespace

    sentinel = _Sentinel()
    monkeypatch.setattr(db_pool, "pool", lambda: sentinel)
    identity = SimpleNamespace(roles=(), scope=None, shown_name="x", backend="local", subject="x")
    state = SimpleNamespace(webui_auth=SimpleNamespace(authenticate=lambda request: identity))

    builder = importlib.import_module(module_name)._write_context
    ctx = builder(_bare_request(state))
    assert ctx._db_pool is sentinel
    assert ctx.read_pool is sentinel


# ------------------------------------------------------------- the five read actions' pool helper

PLUGIN_HELPERS = [
    ("plugins.mission.actions", "_player_pool"),
    ("plugins.monitoring.actions", "_pool"),
    ("plugins.punishment.actions", "_pool"),
    ("plugins.tacview.actions", "_pool"),
    ("plugins.userstats.actions", "_pool"),
]


@pytest.mark.parametrize("module_name,helper_name", PLUGIN_HELPERS)
def test_a_read_action_resolves_the_contexts_read_pool(module_name, helper_name):
    """Every read helper answers ``ctx.read_pool`` — the web pool for a console caller, the node's
    pool for a Discord one — and never reaches for ``ctx.node.apool`` itself."""
    import importlib

    helper = getattr(importlib.import_module(module_name), helper_name)
    node = FakeNode()
    web_pool = _Sentinel()

    web = ActionContext(node=node, bus=None)
    web._transport = TRANSPORT_WEB
    web._db_pool = web_pool
    assert helper(web) is web_pool

    discord = ActionContext(node=node, bus=None)
    discord._transport = TRANSPORT_DISCORD
    assert helper(discord) is node.apool


# ------------------------------------------------------------------------- the service's lifecycle

@pytest.mark.asyncio
async def test_the_service_starts_the_pool_before_serving_and_closes_it_on_stop(monkeypatch):
    """``WebService.start()`` creates the pool, ``stop()`` closes it — the wiring, not the module.

    The service is built by hand (no registry cascade, no uvicorn) so the two calls are the only
    thing under test: a pool created but never closed would leak its connections on every restart.
    """
    import logging
    import types

    from services.webservice.service import WebService

    started: list = []
    closed: list = []

    async def fake_start(node, config):
        started.append((node, config))

    async def fake_close():
        closed.append(True)

    monkeypatch.setattr(db_pool, "start", fake_start)
    monkeypatch.setattr(db_pool, "close", fake_close)

    node = FakeNode()
    service = object.__new__(WebService)
    service.node = node
    service.name = "WebService"
    service.log = logging.getLogger("test.webservice")
    service.running = False
    service._in_registry_cascade = True          # no registry cascade: this pin is the wiring only
    async def serve() -> None:
        """A uvicorn server that returns at once: this pin is the pool wiring, not the listener."""

    service.server = types.SimpleNamespace(serve=serve, should_exit=False, started=False)
    service.app = object()
    service.config = types.SimpleNamespace(app=None)
    service.task = None
    service.ui = None
    service.upgrade_task = service.dcs_task = service.warm_task = service.scope_task = None
    service.dcs_tasks = set()
    service.get_config = lambda server=None, **kwargs: {"frontend": False}

    await WebService.start(service)
    try:
        assert started == [(node, {"frontend": False})], "the pool is created before the app serves"
    finally:
        await WebService.stop(service)
    assert closed == [True], "the pool is closed with the service"
