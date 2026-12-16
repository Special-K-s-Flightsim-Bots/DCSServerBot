"""The LAUNCH dialog — the mission choice and the password row, on BOTH launches.

Startup (a SHUTDOWN server) and Start (a STOPPED one) are two presses that answer the same two
questions: which mission does this launch load, and what is the server's password. So they draw ONE
control each, from ONE builder, and the row is written by ONE action.

One section per acceptance criterion:

1. the MISSION BOX — a text field carrying a ``<datalist>`` (type to filter), holding the configured
   start mission, every name of the rotation in its list, form-associated to the dialog's own form;
2. the PASSWORD ROW — masked, holding the server's current value, with the Configuration tab's eye
   (``data-reveal``); absent when the config write is not available in this installation;
3. the WRITE ORDER — a picked mission moves the rotation pointer BEFORE the launch, and an unchanged
   default moves nothing at all;
4. the PASSWORD WRITE — the SAME ``set_server_config`` the Configuration tab calls, run once for a
   changed field, never for an unchanged one, and its refusal stops the whole press;
5. a mission the rotation does not carry starts NOTHING.
"""
from __future__ import annotations

import os
import pathlib
import re
import types

import pytest

from core import Status
from services.webservice.pages import actions as actions_page
from test_webui_startup_weather_picker import (  # noqa: F401 - fixtures imported on purpose
    PresetNode, node_fleet, open_dialog,
)
from test_webui_write_pause import (  # noqa: F401 - fixtures imported on purpose
    build, clean_registry, client, config_dir, recording_bot, sign_in, token_of,
)
from test_webui_write_server_actions import FakeServer, fleet

STARTUP = "/actions/server/startup"
START = "/actions/server/start"
CONFIRM = actions_page.CONFIRM_SUFFIX
MISSION_FIELD = actions_page.MISSION_FIELD
PASSWORD_FIELD = actions_page.LAUNCH_PASSWORD_FIELD

#: the password the double's settings file holds
CURRENT_PASSWORD = "letmein"


class Settings(dict):
    """The server's settings double: a mapping with the read the tab and this row share.

    ``SettingsDict`` is nested-aware (``advanced.resume_mode``); the password is a top-level key, so a
    plain mapping answers the same read for it.
    """

    mtime = 1.0


class LaunchServer(FakeServer):
    """A server double that also carries a settings file, which is where the password lives."""

    def __init__(self, name, status=Status.STOPPED, managed_by=None, players=0):
        super().__init__(name, status=status, managed_by=managed_by, players=players)
        self.settings = Settings(password=CURRENT_PASSWORD, maxPlayers=16)


#: THE INSTALLATION these dialogs are pinned in: the launch actions AND the config write, because the
#: password row exists only where ``set_server_config`` does (``config_write_available``).
PLUGINS = ("mission", "scheduler")


def launch_fleet(status=Status.STOPPED):
    a = LaunchServer("SRS-1", status=status, managed_by=["Host A"])
    b = LaunchServer("SRS-B", status=status, managed_by=["Host B"])
    node_a = types.SimpleNamespace(name="dcs-a-01", master=True,
                                   instances={"Host-A-Instance": _instance(a)})
    from test_webui_write_pause import Cluster
    return Cluster([a, b], nodes={"dcs-a-01": node_a}, node=node_a,
                   instances=[_instance(a), _instance(b)])


def _instance(server):
    from test_webui_write_pause import instance
    return instance("Host-A-Instance" if server.name == "SRS-1" else "Host-B-Instance", server)


async def dialog_of(http, path=START, server="SRS-1"):
    """Open one launch dialog and return its HTML."""
    page = await http.get("/fleet")
    assert page.status_code == 200
    reply = await http.post(path + CONFIRM,
                            data={"server": server, "_csrf_token": token_of(page.text),
                                  "_origin": "/fleet"})
    assert reply.status_code == 200, reply.text
    return reply.text


def field_block(html: str, field_id: str) -> str:
    """The rendered ``<p class="dlg-field …">`` block that holds *field_id*, or ``""``.

    The class list carries the shape markers a field needs (``dlg-secret`` puts a password and its eye
    on one line), so the pattern matches the class PREFIX rather than a bare attribute.
    """
    pattern = r'<p class="dlg-field[^"]*">(?:(?!</p>).)*' + re.escape(field_id) + r'.*?</p>'
    match = re.search(pattern, html, re.S)
    return match.group(0) if match else ""


def post_start(http, page_text, **fields):
    data = {"server": "SRS-1", "_csrf_token": token_of(page_text)}
    data.update(fields)
    return http.post(START, data=data)


# ------------------------------------------------------------------------- 1. the mission box

@pytest.mark.asyncio
async def test_the_start_dialog_draws_the_mission_box_holding_the_start_mission(config_dir,
                                                                               clean_registry):
    """A STOPPED server's Start draws the mission box, the rotation in its list, the start one held."""
    app = build(config_dir, launch_fleet(Status.STOPPED), plugins=PLUGINS)
    async with client(app) as http:
        await sign_in(http, "specialk")
        html = await dialog_of(http)

    block = field_block(html, 'id="mission-dialog"')
    assert block, "the Start dialog drew no mission box"
    #: a TEXT FIELD, not a select: the operators asked to type into it and have the list narrow
    assert re.search(r'<input[^>]*type="text"[^>]*id="mission-dialog"', block), block
    assert 'data-combo="mission"' in block, "the box carries no enhancement hook"
    assert f'list="mission-dialog-list"' in block and 'id="mission-dialog-list"' in block
    assert 'value="Training.miz"' in block, "the box must hold the configured start mission"
    assert re.findall(r'<option value="([^"]*)"', block) == ["Training.miz", "Rotated.miz"]
    assert f'name="{MISSION_FIELD}"' in block and 'form="dlg-form"' in block


@pytest.mark.asyncio
async def test_the_startup_dialog_draws_the_same_box(config_dir, clean_registry):
    """One builder: Startup's mission box is byte-for-byte the shape Start draws."""
    app = build(config_dir, node_fleet(PresetNode(config_dir)), plugins=PLUGINS)
    async with client(app) as http:
        await sign_in(http, "specialk")
        dialog = await open_dialog(http)
        startup_block = field_block(dialog.text, 'id="mission-dialog"')

    assert 'data-combo="mission"' in startup_block, startup_block
    assert 'value="Training.miz"' in startup_block


# ------------------------------------------------------------------------ 2. the password row

@pytest.mark.asyncio
async def test_the_start_dialog_draws_the_password_row_with_the_current_value(config_dir,
                                                                              clean_registry):
    """Masked, holding what the server has, with the eye the Configuration tab uses."""
    app = build(config_dir, launch_fleet(Status.STOPPED), plugins=PLUGINS)
    async with client(app) as http:
        await sign_in(http, "specialk")
        html = await dialog_of(http)

    block = field_block(html, 'id="launch_password-dialog"')
    assert block, "the Start dialog drew no password row"
    assert 'type="password"' in block
    assert f'value="{CURRENT_PASSWORD}"' in block, "the row must show the server's own password"
    assert 'class="cfg-input"' in block, "the field must wear the Configuration tab's own class"
    assert f'data-reveal="launch_password-dialog"' in block, "the row has no eye"
    assert f'name="{PASSWORD_FIELD}"' in block and 'form="dlg-form"' in block


@pytest.mark.asyncio
async def test_the_startup_dialog_draws_the_same_password_row(config_dir, clean_registry):
    cluster = node_fleet(PresetNode(config_dir))
    #: the preset node's own doubles carry no settings file; the row reads the password from there,
    #: so the file is attached to the servers this dialog will resolve.
    for server in cluster.servers:
        server.settings = Settings(password=CURRENT_PASSWORD, maxPlayers=16)
    app = build(config_dir, cluster, plugins=PLUGINS)
    async with client(app) as http:
        await sign_in(http, "specialk")
        dialog = await open_dialog(http)

    block = field_block(dialog.text, 'id="launch_password-dialog"')
    assert block and 'type="password"' in block, "Startup drew no password row"
    assert f'value="{CURRENT_PASSWORD}"' in block


@pytest.mark.asyncio
async def test_no_password_row_when_the_config_write_is_not_installed(config_dir, clean_registry):
    """A control whose only answer would be \"not available in this installation\" is not drawn."""
    #: the DEFAULT plugins — no ``scheduler``, so no ``set_server_config`` in this installation
    app = build(config_dir, launch_fleet(Status.STOPPED))
    async with client(app) as http:
        await sign_in(http, "specialk")
        html = await dialog_of(http)
    assert 'id="mission-dialog"' in html, "the fixture lost its own dialog"
    assert 'id="launch_password-dialog"' not in html, \
        "the row was offered although no config write exists here"


# ----------------------------------------------------------------------- 3. the write order

@pytest.mark.asyncio
async def test_a_picked_mission_moves_the_pointer_before_the_start(config_dir, clean_registry):
    app = build(config_dir, launch_fleet(Status.STOPPED), plugins=PLUGINS)
    async with client(app) as http:
        await sign_in(http, "mod1")
        page = await http.get("/fleet")
        reply = await post_start(http, page.text, mission="Rotated.miz")
    assert reply.status_code == 303, reply.text

    server = app.state.webui_source_provider().servers[0]
    assert server.calls == ["setStartIndex", "start"], server.calls
    assert server.call_args[0] == {"mission": 2}


@pytest.mark.asyncio
async def test_the_unchanged_start_mission_moves_nothing(config_dir, clean_registry):
    """The dialog posts the mission it shows; a press nobody changed writes no pointer."""
    app = build(config_dir, launch_fleet(Status.STOPPED), plugins=PLUGINS)
    async with client(app) as http:
        await sign_in(http, "mod1")
        page = await http.get("/fleet")
        reply = await post_start(http, page.text, mission="Training.miz")
    assert reply.status_code == 303, reply.text

    server = app.state.webui_source_provider().servers[0]
    assert server.calls == ["start"], server.calls


# --------------------------------------------------------------------- 4. the password write

@pytest.fixture
def config_writes(monkeypatch):
    """Record every ``set_server_config`` the launch route makes, and answer like the action."""
    calls: list[dict] = []
    real = actions_page.call_action

    async def fake_call_action(qualname, ctx, **kwargs):
        #: RECORD THE CONFIG WRITE ONLY, and let every other action run for real: the launch itself
        #: rides the same helper, and a double that swallowed it could not tell "the password was
        #: written" from "nothing but the password was written".
        if qualname != "set_server_config":
            return await real(qualname, ctx, **kwargs)
        calls.append(dict(qualname=qualname, **kwargs))
        return types.SimpleNamespace(success=True, message="", applied=kwargs.get("values") or {})

    monkeypatch.setattr(actions_page, "call_action", fake_call_action)
    return calls


@pytest.mark.asyncio
async def test_a_changed_password_is_written_through_the_config_action(config_dir, clean_registry,
                                                                     config_writes):
    app = build(config_dir, launch_fleet(Status.STOPPED), plugins=PLUGINS)
    async with client(app) as http:
        await sign_in(http, "mod1")
        page = await http.get("/fleet")
        reply = await post_start(http, page.text, mission="Training.miz",
                                 launch_password="letmeout")
    assert reply.status_code == 303, reply.text

    assert len(config_writes) == 1, config_writes
    assert config_writes[0]["qualname"] == "set_server_config"
    assert config_writes[0]["server_name"] == "SRS-1"
    assert config_writes[0]["values"] == {"password": "letmeout"}
    #: the launch still ran, AFTER the config write
    server = app.state.webui_source_provider().servers[0]
    assert server.calls == ["start"], server.calls


@pytest.mark.asyncio
async def test_an_unchanged_password_writes_nothing(config_dir, clean_registry, config_writes):
    """The row posts what it showed: an untouched password is not a config write."""
    app = build(config_dir, launch_fleet(Status.STOPPED), plugins=PLUGINS)
    async with client(app) as http:
        await sign_in(http, "mod1")
        page = await http.get("/fleet")
        reply = await post_start(http, page.text, launch_password=CURRENT_PASSWORD)
    assert reply.status_code == 303, reply.text
    assert config_writes == [], config_writes


@pytest.mark.asyncio
async def test_an_emptied_password_is_sent_as_the_explicit_clear(config_dir, clean_registry,
                                                               config_writes):
    """Emptying the field is the CONFIG TAB's own clear — the same write, not a second meaning."""
    app = build(config_dir, launch_fleet(Status.STOPPED), plugins=PLUGINS)
    async with client(app) as http:
        await sign_in(http, "mod1")
        page = await http.get("/fleet")
        reply = await post_start(http, page.text, launch_password="")
    assert reply.status_code == 303, reply.text
    assert config_writes and config_writes[0]["values"] == {"password": ""}, config_writes


@pytest.mark.asyncio
async def test_a_refused_password_write_starts_nothing(config_dir, clean_registry, monkeypatch):
    """The launch is the whole press: a password the write will not take leaves the server down."""
    async def refused(qualname, ctx, **kwargs):
        return types.SimpleNamespace(success=False,
                                     message="Not done (a scoped manager may not write 'password').")

    monkeypatch.setattr(actions_page, "call_action", refused)
    app = build(config_dir, launch_fleet(Status.STOPPED), plugins=PLUGINS)
    async with client(app) as http:
        await sign_in(http, "mod1")
        page = await http.get("/fleet")
        reply = await post_start(http, page.text, launch_password="letmeout")

    assert reply.status_code == 400, reply.text
    assert "may not write 'password'" in reply.text
    server = app.state.webui_source_provider().servers[0]
    assert server.calls == [], f"the launch ran anyway: {server.calls}"


@pytest.mark.asyncio
async def test_an_emptied_mission_starts_the_one_the_server_already_has(config_dir, clean_registry):
    """The clear chip posts a blank mission: the pointer is not touched and the launch still runs.

    This is the statement the dialog makes when nobody chose anything, and it has to be true of a box
    that HELD a name and was then emptied — not only of one that was never filled.
    """
    app = build(config_dir, launch_fleet(Status.STOPPED), plugins=PLUGINS)
    async with client(app) as http:
        await sign_in(http, "mod1")
        page = await http.get("/fleet")
        reply = await post_start(http, page.text, mission="")
    assert reply.status_code == 303, reply.text

    server = app.state.webui_source_provider().servers[0]
    assert server.calls == ["start"], server.calls


@pytest.mark.asyncio
async def test_the_start_dialog_draws_the_clear_chip_beside_the_box(config_dir, clean_registry):
    """The chip ships HIDDEN — a script that cannot run must not leave a button that does nothing."""
    app = build(config_dir, launch_fleet(Status.STOPPED), plugins=PLUGINS)
    async with client(app) as http:
        await sign_in(http, "specialk")
        html = await dialog_of(http)

    block = field_block(html, 'id="mission-dialog"')
    assert 'data-clear="mission-dialog"' in block, "the box has no clear chip"
    assert re.search(r'<button[^>]*data-clear="mission-dialog"[^>]*hidden', block) \
        or re.search(r'<button[^>]*hidden[^>]*data-clear="mission-dialog"', block), \
        "the clear chip must ship hidden"
    #: and the chip the script unhides is the one combo.js wires by that exact attribute
    source = (pathlib.Path(actions_page.__file__).resolve().parent.parent
              / "static" / "combo.js").read_text(encoding="utf-8")
    assert "data-clear" in source and "clear.hidden = false" in source


# ------------------------------------------------------------------ 5. a mission that is gone

@pytest.mark.asyncio
async def test_a_mission_the_rotation_does_not_carry_starts_nothing(config_dir, clean_registry):
    """A typed name that names nothing is refused by the action — never a wrong-mission launch."""
    app = build(config_dir, launch_fleet(Status.STOPPED), plugins=PLUGINS)
    async with client(app) as http:
        await sign_in(http, "mod1")
        page = await http.get("/fleet")
        reply = await post_start(http, page.text, mission="NotThere.miz")

    assert reply.status_code == 303, reply.text
    server = app.state.webui_source_provider().servers[0]
    assert server.calls == [], f"the launch ran anyway: {server.calls}"


# ------------------------------------------------------------------------- 6. the shipped asset

def test_the_combo_asset_is_shipped_and_is_the_one_the_dialog_loads():
    """The drawn list is a real shipped asset, and the dialog is the page that opts into it."""
    asset = os.path.join(os.path.dirname(actions_page.__file__), "..", "static", "combo.js")
    asset = os.path.abspath(asset)
    assert os.path.exists(asset), asset
    with open(asset, encoding="utf-8") as handle:
        source = handle.read()
    #: the SAME classes the UCID suggestions wear, so the two lists cannot look like two controls
    assert "lk-list" in source and "lk-opt" in source
    #: and it never writes the value itself without telling the page
    assert "dispatchEvent(new Event(\"change\"" in source

    template = os.path.join(os.path.dirname(actions_page.__file__), "..", "templates",
                            "confirm.html")
    with open(os.path.abspath(template), encoding="utf-8") as handle:
        markup = handle.read()
    assert "/static/combo.js" in markup, "the dialog never loads the enhancement"
