"""The mission status embed's server-name link to the installation's public site.

Contract pinned here:

* one pure helper ``site_link(config_dir, server)`` computes the URL from the node's config
  directory: ``DEFAULT.auth.public_base_url``, ``DEFAULT.frontend`` true, and the FIRST enabled site
  whose own ``members`` rule carries the server (a hidden server belongs to no site);
* the target is the site's base URL: the site root (``https://host/``) for the root site, the
  site's own prefixed base (``https://host/<slug>/``) for a group site; the site's ``nav`` does not
  affect the answer and the URL never points at ``/fleet`` or ``/servers``;
* every failure (missing/unparseable webservice.yaml, no origin, frontend off, no sites block,
  broken YAML, hidden server) answers ``None``;
* rendering the embed links the author name only when the helper answers a URL; with no site
  configuration the author line is byte-identical to the unlinked form.

Config files are written the way the web service reads them: ``config/site.yaml`` and
``config/services/webservice.yaml`` (and ``servers.yaml`` where a group site validates its token).
"""
from __future__ import annotations

import asyncio
import types

import discord
import pytest

from core import Status
from core.report.env import ReportEnv
from plugins.mission import status

ORIGIN = "https://host"

ROOT_SERVERS = ("  root:\n"
                "    slug: ''\n"
                "    nav: [overview, servers]\n")

ROOT_OVERVIEW_ONLY = ("  root:\n"
                      "    slug: ''\n"
                      "    nav: [overview]\n")

GROUP_SERVERS = ("  guards:\n"
                 "    slug: guards\n"
                 "    group_role: 5th Guards\n"
                 "    nav: [overview, servers]\n")

GROUP_OVERVIEW_ONLY = ("  guards:\n"
                       "    slug: guards\n"
                       "    group_role: 5th Guards\n"
                       "    nav: [overview]\n")

SERVERS_YAML = "Five:\n  managed_by: [5th Guards]\n"


class _Server:
    """A server double carrying only what the site membership rule reads."""

    def __init__(self, name, *, managed_by=None, hidden=False):
        self.name = name
        self.locals = {}
        if managed_by:
            self.locals["managed_by"] = managed_by
        if hidden:
            self.locals["hidden"] = True
        self.node = None


def write_config(config_dir, *, sites=None, origin=ORIGIN, frontend="true",
                 servers_yaml=None):
    """Write ``site.yaml``, the web service's origin/frontend and optional ``servers.yaml``."""
    site_file = config_dir / "site.yaml"
    if sites is None:
        if site_file.exists():
            site_file.unlink()
    else:
        site_file.write_text("sites:\n" + sites, encoding="utf-8")
    if servers_yaml is not None:
        (config_dir / "servers.yaml").write_text(servers_yaml, encoding="utf-8")
    services = config_dir / "services"
    services.mkdir(exist_ok=True)
    path = services / "webservice.yaml"
    lines = ["DEFAULT:"]
    if origin is not None:
        lines += ["  auth:", f"    public_base_url: {origin}/"]
    if frontend is not None:
        lines += [f"  frontend: {frontend}"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------- the helper: linked cases

def test_root_site_links_the_site_root_with_servers_nav(tmp_path):
    write_config(tmp_path, sites=ROOT_SERVERS)
    server = _Server("My Server #1")
    url = status.site_link(tmp_path, server)
    assert url == "https://host/", \
        "a root site links the site root, not the servers list page"
    assert "/fleet" not in url and "/servers" not in url


def test_root_site_links_the_site_root_without_servers_nav(tmp_path):
    write_config(tmp_path, sites=ROOT_OVERVIEW_ONLY)
    url = status.site_link(tmp_path, _Server("Alpha"))
    assert url == "https://host/", \
        "the site root is linked whether or not the nav serves the servers page"
    assert "/fleet" not in url and "/servers" not in url


def test_group_site_links_its_base_with_servers_nav(tmp_path):
    write_config(tmp_path, sites=GROUP_SERVERS, servers_yaml=SERVERS_YAML)
    server = _Server("A-10", managed_by="5th Guards")
    url = status.site_link(tmp_path, server)
    assert url == "https://host/guards/", \
        "a server naming the site's managed_by token links that site's own base"
    assert "/fleet" not in url and "/servers" not in url


def test_group_site_links_its_base_without_servers_nav(tmp_path):
    write_config(tmp_path, sites=GROUP_OVERVIEW_ONLY, servers_yaml=SERVERS_YAML)
    server = _Server("A-10", managed_by="5th Guards")
    url = status.site_link(tmp_path, server)
    assert url == "https://host/guards/", \
        "a group site links its own prefixed base whether or not the nav serves servers"
    assert "/fleet" not in url and "/servers" not in url


def test_first_enabled_site_carrying_the_server_wins(tmp_path):
    sites = ("  first:\n"
             "    slug: one\n"
             "    group_role: 5th Guards\n"
             "    enabled: false\n"
             "    nav: [overview, servers]\n"
             "  second:\n"
             "    slug: two\n"
             "    group_role: 5th Guards\n"
             "    nav: [overview, servers]\n")
    write_config(tmp_path, sites=sites, servers_yaml=SERVERS_YAML)
    server = _Server("A-10", managed_by="5th Guards")
    assert status.site_link(tmp_path, server) == "https://host/two/", \
        "a disabled site is skipped; the first enabled site carrying the server links"


# --------------------------------------------------------------- the helper: no-link cases

def test_hidden_server_gets_no_link(tmp_path):
    write_config(tmp_path, sites=ROOT_SERVERS)
    assert status.site_link(tmp_path, _Server("Secret", hidden=True)) is None, \
        "a hidden server belongs to no site, so it gets no link"


def test_missing_public_base_url_gets_no_link(tmp_path):
    write_config(tmp_path, sites=ROOT_SERVERS, origin=None)
    assert status.site_link(tmp_path, _Server("Alpha")) is None


def test_non_absolute_public_base_url_gets_no_link(tmp_path):
    write_config(tmp_path, sites=ROOT_SERVERS, origin="host-without-scheme")
    assert status.site_link(tmp_path, _Server("Alpha")) is None


def test_frontend_off_gets_no_link(tmp_path):
    write_config(tmp_path, sites=ROOT_SERVERS, frontend="false")
    assert status.site_link(tmp_path, _Server("Alpha")) is None, \
        "frontend: false serves no site, so there is nothing to link"


def test_missing_webservice_yaml_gets_no_link(tmp_path):
    write_config(tmp_path)
    (tmp_path / "services" / "webservice.yaml").unlink()
    assert status.site_link(tmp_path, _Server("Alpha")) is None


def test_no_sites_block_gets_no_link(tmp_path):
    write_config(tmp_path, sites=None)
    assert status.site_link(tmp_path, _Server("Alpha")) is None


def test_broken_yaml_gets_no_link(tmp_path):
    write_config(tmp_path, sites=ROOT_SERVERS)
    (tmp_path / "services" / "webservice.yaml").write_text(
        "DEFAULT: [not: a: map\n", encoding="utf-8")
    assert status.site_link(tmp_path, _Server("Alpha")) is None


# --------------------------------------------------------------- the embed render

class _RenderServer:
    """A stopped server double sufficient for ``Init.render``."""

    def __init__(self, name, *, managed_by=None, hidden=False):
        self.name = name
        self.locals = {}
        if managed_by:
            self.locals["managed_by"] = managed_by
        if hidden:
            self.locals["hidden"] = True
        self.status = Status.STOPPED
        self.current_mission = None
        self.settings = {}

    def get_active_players(self):
        return []

    async def get_current_mission_file(self):
        return None


def render_init(config_dir, server):
    """Render ``Init`` into a real discord.Embed and return it."""
    bot = types.SimpleNamespace(
        node=types.SimpleNamespace(config_dir=str(config_dir)),
        log=types.SimpleNamespace(warning=lambda *a, **k: None),
        pool=None, apool=None)
    embed = discord.Embed()
    env = ReportEnv(bot=bot, embed=embed)
    asyncio.run(status.Init(env).render(server))
    return embed


def test_control_render_without_site_configuration_keeps_the_author_line(tmp_path):
    embed = render_init(tmp_path, _RenderServer("Alpha"))
    assert embed.author.name == "Alpha [0/15]", \
        "the author name is unchanged without a site configuration"
    assert embed.author.icon_url == status.STATUS_IMG[Status.STOPPED], \
        "the status icon is unchanged"
    assert not embed.author.url, "no site configuration leaves the author URL empty"


def test_render_links_the_site_root_when_enabled(tmp_path):
    write_config(tmp_path, sites=ROOT_SERVERS)
    embed = render_init(tmp_path, _RenderServer("My Server #1"))
    assert embed.author.url == "https://host/"


def test_render_links_the_group_site_base_when_enabled(tmp_path):
    write_config(tmp_path, sites=GROUP_SERVERS, servers_yaml=SERVERS_YAML)
    embed = render_init(tmp_path, _RenderServer("A-10", managed_by="5th Guards"))
    assert embed.author.url == "https://host/guards/"


def test_render_has_no_author_url_when_disabled(tmp_path):
    write_config(tmp_path, sites=ROOT_SERVERS, frontend="false")
    embed = render_init(tmp_path, _RenderServer("Alpha"))
    assert not embed.author.url
    assert embed.author.name == "Alpha [0/15]"
