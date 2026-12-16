"""``servers.yaml``'s ``hidden`` flag: a server the PUBLIC listings never name.

WHAT THIS SUITE PINS

* the flag is the shipped :attr:`Server.hidden` property, read off the MERGED ``servers.yaml`` block,
  so ``DEFAULT`` reaches a server that declares nothing and an absent key is ``false``;
* :meth:`Site.members` never answers a hidden server — the ONE place the public scope drops it — with
  a visible server of the same fixture kept, in both directions, and
  :func:`site_reads.server_list` (which consumes that membership and nothing else) follows;
* the CONSOLE's Site settings card still draws the hidden server: the shipped
  ``site_config._password_rows`` (driven over the same fixture) keeps its row while
  ``site.members`` without the switch still excludes it;
* the legacy REST ``/servers`` route drops a hidden server and keeps a visible one;
* both update announcements — DCS (``NodeImpl.dcs_update``) and DCS-SRS (``SRS.update``) — name only
  the visible servers in their Server field, and a visible one is still named;
* the shipped schema accepts ``hidden: true`` and refuses a non-boolean value.

Every builder is driven through its shipped body; no source text is compared.
"""
from __future__ import annotations

import logging
import types
from pathlib import Path
from typing import Any, cast

import jwt
import pytest

from conftest import REPO_ROOT
from core import utils
from core.data.impl import nodeimpl
from core.data.server import Server
from core.utils.helper import ThreadSafeDict
from dks_links_fixtures import BOT_WIDE_KEY, FakeJWKClient, fake_bot, fake_server
from extensions.srs.extension import SRS
from services.webservice import site_reads, sites
from test_restapi_scoped_links import _app, _bearer, _get

SCHEMA = str(REPO_ROOT / "schemas" / "servers_schema.yaml")


@pytest.fixture(autouse=True)
def offline_jwks(monkeypatch):
    """The REST pins mint real ES256 tokens; only the JWKS fetch is replaced (no network)."""
    monkeypatch.setattr(jwt, "PyJWKClient", FakeJWKClient)


# --------------------------------------------------------------------------- doubles

class _ServerDouble(types.SimpleNamespace):
    """A ``Server`` double carrying the SHIPPED ``hidden`` property, not a copy of its body."""

    hidden = Server.hidden


def _double(name: str, *, hidden: bool | None = None, managed_by: list[str] | None = None):
    """Enough of a ``Server`` for the site, the REST fleet and the two announcements.

    *hidden* is written into the server's merged config block (``None`` leaves the key out, which is
    the shipped default: not hidden).
    """
    base = fake_server(name, managed_by)
    base.locals = dict(base.locals or {})
    if managed_by:
        base.locals["managed_by"] = managed_by
    if hidden is not None:
        base.locals["hidden"] = hidden
    server = _ServerDouble(**vars(base))
    server.is_remote = False
    return server


def _registry(*servers) -> ThreadSafeDict:
    """The REAL container the resolver is handed (``ServiceBus.servers``)."""
    return ThreadSafeDict({server.name: server for server in servers})


class _Cursor:
    """A cursor that answers no rows; the pins read the site's membership, not the database."""

    async def execute(self, statement, params=None):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


class _Conn:
    def cursor(self, *args, **kwargs):
        return _Cursor()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Pool:
    """An async pool over :class:`_Conn`: every read answers no rows."""

    def connection(self):
        return _Conn()


# --------------------------------------------------------------------------- the schema

def test_the_schema_accepts_hidden_and_refuses_a_non_boolean(tmp_path):
    good = tmp_path / "servers.yaml"
    good.write_text("DEFAULT:\n  hidden: true\nS1:\n  serverSettings:\n    port: 10308\n"
                    "  hidden: false\n", encoding="utf-8")
    utils.validate(str(good), [SCHEMA], raise_exception=True)

    bad = tmp_path / "servers.yaml"
    bad.write_text("S1:\n  hidden: 'yes'\n", encoding="utf-8")
    with pytest.raises(Exception) as refusal:
        utils.validate(str(bad), [SCHEMA], raise_exception=True)
    assert "hidden" in str(refusal.value), str(refusal.value)


# --------------------------------------------------------------------------- the property

def _merged_locals(config_dir: Path, name: str) -> dict:
    """The block ``Server.read_locals`` produces for *name* out of *config_dir*."""
    node = types.SimpleNamespace(config_dir=str(config_dir), config={})
    return Server.read_locals(types.SimpleNamespace(node=node, name=name))


def test_hidden_reads_the_merged_block_and_default_inherits_it(tmp_path, monkeypatch):
    monkeypatch.chdir(REPO_ROOT)          # read_locals validates against a repo-relative schema path
    (tmp_path / "servers.yaml").write_text(
        "DEFAULT:\n  hidden: true\nInherits The Default:\n  serverSettings:\n    port: 10308\n"
        "Opted Back In:\n  hidden: false\n", encoding="utf-8")

    def hidden(name: str) -> bool:
        return Server.hidden.fget(types.SimpleNamespace(locals=_merged_locals(tmp_path, name)))

    assert hidden("Inherits The Default") is True, "DEFAULT is merged into every server block"
    assert hidden("Opted Back In") is False, "a server block overrides the default"
    assert Server.hidden.fget(types.SimpleNamespace(locals={})) is False, "absent is not hidden"


# --------------------------------------------------------------------------- the public site

def _group_site():
    catalog = sites.parse_sites({"group1": {"group_role": "5th Guards"}}, known_roles=["5th Guards"])
    return catalog.site_for_slug("group1")


def test_a_hidden_server_is_no_site_member_and_the_visible_one_stays():
    site = _group_site()
    registry = _registry(
        _double("Visible Ops", managed_by=["5th Guards"]),
        _double("Secret Ops", hidden=True, managed_by=["5th Guards"]),
        _double("Untagged"),                              # another site's server, never a member here
        _double("Elsewhere", managed_by=["Hunters"]),
    )

    members = site.members(registry)

    assert "Secret Ops" not in members, "a hidden server belongs to no site"
    assert "Visible Ops" in members, "its visible sibling is untouched"
    assert members == frozenset({"Visible Ops"})


def test_the_root_site_also_refuses_a_hidden_untagged_server():
    catalog = sites.parse_sites({"root": {}}, known_roles=[])
    root = catalog.site_for_slug("")
    registry = _registry(_double("Public One"), _double("Hidden One", hidden=True))

    assert root.members(registry) == frozenset({"Public One"})
    # an object with no config block is read tolerantly: nothing raises, and nothing declares itself
    # hidden — the drop keys on the LIVE object's merged block, never on the name
    assert root.members([types.SimpleNamespace(name="Public One"),
                         types.SimpleNamespace(name="Hidden One")]) == frozenset(
        {"Public One", "Hidden One"})


def test_the_console_card_still_draws_a_hidden_server(monkeypatch):
    """The CONSOLE's card reads the same membership with the public drop switched off."""
    from services.webservice.pages import site_config as site_config_page

    catalog = sites.parse_sites({"group1": {"group_role": "5th Guards"}}, known_roles=["5th Guards"])
    site = catalog.site_for_slug("group1")
    assert site is not None
    registry = _registry(
        _double("Visible Ops", managed_by=["5th Guards"]),
        _double("Secret Ops", hidden=True, managed_by=["5th Guards"]),
    )
    monkeypatch.setattr(site_config_page.dashboard_page, "request_source",
                        lambda request: types.SimpleNamespace(servers=registry))

    rows = site_config_page._password_rows(cast(Any, types.SimpleNamespace()), site, catalog)

    assert [row["name"] for row in rows] == ["Secret Ops", "Visible Ops"], \
        "the console keeps a row for the hidden server and the visible one"
    assert all(row["other"] == "" for row in rows), "no second site draws either server"
    # the same fixture in the public scope, both directions, in the one case
    assert site.members(registry) == frozenset({"Visible Ops"})
    assert site.members(registry, include_hidden=True) == frozenset({"Secret Ops", "Visible Ops"})


@pytest.mark.asyncio
async def test_the_server_list_does_not_draw_a_hidden_server():
    site = _group_site()
    registry = _registry(
        _double("Visible Ops", managed_by=["5th Guards"]),
        _double("Secret Ops", hidden=True, managed_by=["5th Guards"]),
    )

    rows = await site_reads.server_list(site.context(registry), _Pool(), live=registry)

    assert [row["name"] for row in rows] == ["Visible Ops"]
    assert "Secret Ops" not in {row["name"] for row in rows}


# --------------------------------------------------------------------------- the REST fleet

@pytest.mark.asyncio
async def test_the_rest_server_list_drops_a_hidden_server_and_keeps_a_visible_one():
    bot = fake_bot(servers={"Open Ops": _double("Open Ops"),
                            "Secret Ops": _double("Secret Ops", hidden=True)})

    response = await _get(_app(bot=bot), "/servers", _bearer(BOT_WIDE_KEY))

    assert response.status_code == 200, response.text
    assert [s["name"] for s in response.json()] == ["Open Ops"]


# --------------------------------------------------------------------------- the two announcements

class _Bus:
    """A ``ServiceBus`` double: the registry of servers and the RPC sink."""

    def __init__(self, servers: dict):
        self.servers = servers
        self.sent: list[dict] = []

    async def send_to_node(self, message: dict):
        self.sent.append(message)


class _UpdateNode:
    """The attributes ``NodeImpl.dcs_update`` reads, on a light double."""

    name = "node1"

    def __init__(self, bus: _Bus, announce: dict):
        self.locals = {"DCS": {"announce": announce}}
        self.log = logging.getLogger("tests.hidden.dcs_update")
        self.node = types.SimpleNamespace(name="node1")
        self.dcs_update_done = None

    def resource_of_installation(self) -> None:
        """No registered installation: the plain update path runs (the federation path is another card)."""
        return None

    async def update(self, **kwargs):
        return 0


@pytest.mark.asyncio
async def test_the_dcs_update_announcement_lists_only_visible_servers(monkeypatch):
    bus = _Bus({
        "Visible Ops": _double("Visible Ops"),
        "Secret Ops": _double("Secret Ops", hidden=True),
        # a server of another node is never in this node's list, hidden or not
        "Remote Ops": types.SimpleNamespace(display_name="Remote Ops", is_remote=True, hidden=False),
    })
    node = _UpdateNode(bus, {"channel": 4711})

    async def no_audit(*args, **kwargs):
        return None

    monkeypatch.setattr(nodeimpl, "send_audit", no_audit)
    monkeypatch.setattr(nodeimpl, "ServiceRegistry",
                        types.SimpleNamespace(get=lambda service=None: bus))

    rc = await nodeimpl.NodeImpl.dcs_update(node, version="2.9.9.1")

    assert rc == 0
    announces = [m for m in bus.sent if m.get("method") == "send_message"]
    assert len(announces) == 1
    field = announces[0]["params"]["embed"]["fields"][0]
    assert field["name"] == "Server"
    assert field["value"] == "- Visible Ops"


def _srs_instance(name: str, *, hidden: bool | None) -> types.SimpleNamespace:
    """A node instance whose SRS extension is installed and enabled."""
    return types.SimpleNamespace(
        locals={"extensions": {"SRS": {"enabled": True}}},
        server=_double(name, hidden=hidden))


@pytest.mark.asyncio
async def test_the_srs_update_announcement_skips_a_hidden_instance(monkeypatch):
    import core.extension as extension_module

    srs = object.__new__(SRS)
    sent: list[dict] = []

    async def do_update(version):
        return True

    async def audit(message):
        return None

    async def send_message(**kwargs):
        sent.append(kwargs)

    bot = types.SimpleNamespace(audit=audit, send_message=send_message)
    # ``bot`` and ``name`` are read-only properties on the base class: the bot comes from the service
    # registry, so the registry is what a test replaces; the name comes from ``_name``.
    monkeypatch.setattr(extension_module, "ServiceRegistry", types.SimpleNamespace(get=lambda _=None: bot))
    srs._name = "SRS"
    srs.log = logging.getLogger("tests.hidden.srs")
    srs.config = {"announce": {"channel": 4711}}
    srs.node = types.SimpleNamespace(name="node1", instances={
        "1": _srs_instance("Visible Ops", hidden=None),
        "2": _srs_instance("Secret Ops", hidden=True),
    })
    srs.do_update = do_update

    assert await SRS.update(srs, version="2.0.1") is True

    assert len(sent) == 1
    field = sent[0]["embed"]["fields"][0]
    assert field["name"] == "Server"
    assert field["value"] == "- Visible Ops"
