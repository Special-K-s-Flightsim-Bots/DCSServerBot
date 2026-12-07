"""Every write form must post to the address the console is actually MOUNTED at.

While a public site owns ``/``, the console lives under ``/console``: its routes are registered with
the prefix (``registry.Registrar.register_pages``) and every address a page emits must carry it. A
write form that emits the bare path posts to ``/actions/...`` — a 404 — and the interceptor's answer
is a plain navigation back to the page it was on, so the operator sees an unchanged page and no
error: the "Save does nothing" report this pins.

Pins, in both mount modes: the Configuration tab's DCS-config and channels forms post to the mounted
action path, and NO form on that page posts outside the console's tree — the generic pin is what covers
the coalition card, which this fixture does not draw (its read action needs a live bot).
"""
from __future__ import annotations

import re
import types

import pytest

from conftest import asgi_client, create_app, install_shell
from core.actions import discover_actions
from services.webservice import mount
from services.webservice.pages import actions as actions_page
from test_webui_console_access import USERS, _config
from test_webui_dashboard import Status, _hash, _login, _source, node
from test_webui_server_config import BASE_SETTINGS, _namespace_server
from test_webui_write_pause import config_dir  # noqa: F401 - the fixture, imported on purpose

SITE_CONFIG = {"sites": {"root": {"slug": ""}}}
SERVER = "DCS Syria Campaign"


def app_with(config_dir, *, site: bool, roles=("Admin",)):
    """The real shell, in one of the two mount modes, with one server in the source."""
    app = create_app()
    config = dict(_config([{"username": "staff", "password_hash": _hash(),
                            "roles": list(roles)}]))
    if site:
        config.update(SITE_CONFIG)
    install_shell(app, node=types.SimpleNamespace(master=True, config_dir=str(config_dir),
                                                  plugins=["admin", "mission"]),
                  config=config)
    app.state.webui_source_provider = (
        lambda: _source(servers=[_namespace_server(settings=BASE_SETTINGS)],
                        node_obj=node(instances={})))
    # the coalition card is drawn only where its READ action is registered (the admin plugin)
    discover_actions(["admin"])
    return app


async def page(app, path):
    async with asgi_client(app) as client:
        await _login(client, "staff")
        response = await client.get(path)
    assert response.status_code == 200, (path, response.status_code, response.text[:200])
    return response.text


def form_action(html: str, form_id: str) -> str:
    match = re.search(rf'<form[^>]*\bid="{form_id}"[^>]*\baction="([^"]*)"', html)
    if not match:
        match = re.search(rf'<form[^>]*\baction="([^"]*)"[^>]*\bid="{form_id}"', html)
    assert match, f"no form with id '{form_id}' on the page"
    return match.group(1)


@pytest.mark.asyncio
async def test_the_configuration_forms_post_to_the_mounted_action_paths(config_dir):
    """A public site at ``/`` puts the console under ``/console`` — the forms must follow it."""
    app = app_with(config_dir, site=True)
    assert mount.console_prefix(app) == "/console", "the fixture did not produce a prefixed mount"
    html = await page(app, f"/console/fleet/{SERVER.replace(' ', '%20')}?tab=configuration")

    assert form_action(html, "cfg-form") == mount.url(actions_page.SERVER_CONFIG_PATH)
    assert form_action(html, "channels-form") == mount.url(actions_page.SERVER_CHANNELS_PATH)
    assert form_action(html, "cfg-form") == "/console" + actions_page.SERVER_CONFIG_PATH, \
        "the DCS config Save is posted WITHOUT the console prefix — a 404, and a dead Save"


@pytest.mark.asyncio
async def test_no_form_on_the_configuration_tab_posts_outside_the_console_tree(config_dir):
    """The whole page, not only the three known forms: every action address carries the prefix."""
    app = app_with(config_dir, site=True)
    html = await page(app, f"/console/fleet/{SERVER.replace(' ', '%20')}?tab=configuration")
    actions = re.findall(r'<form[^>]*\baction="([^"]*)"', html)
    assert actions, "the page rendered no form at all"
    # the installation's FIXED surface keeps its own addresses in both modes (login, logout)
    fixed = ("/auth/", "/login", "/logout", "/language", "/theme", "/i18n/")
    stray = [path for path in actions
             if not path.startswith("/console/") and not path.startswith(fixed)]
    assert stray == [], f"forms posting outside the console's tree: {stray}"


@pytest.mark.asyncio
async def test_the_same_forms_keep_their_bare_paths_when_the_console_owns_the_root(config_dir):
    """With no public site the prefix is empty and ``mount.url`` is a no-op — nothing moves."""
    app = app_with(config_dir, site=False)
    assert mount.console_prefix(app) == ""
    html = await page(app, f"/fleet/{SERVER.replace(' ', '%20')}?tab=configuration")
    assert form_action(html, "cfg-form") == actions_page.SERVER_CONFIG_PATH
    assert form_action(html, "channels-form") == actions_page.SERVER_CHANNELS_PATH
