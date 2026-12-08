"""``GET /api/v1/utilities/coordinates`` — the coordinate transform, mounted as a v1 row.

Every case drives the REAL surface: ``RestAPI.register_routes`` mounts the discovery-built router,
the guard runs as the route's own FastAPI dependency, and the action is the shipped mission one over
a server double whose DCS answers are recorded — so a 200 proves the transform ran, and a refusal
proves it did not.

Pinned:

* the four input forms (and the DCS metres pair the legacy route also accepted) each answer 200 with
  every key the legacy response model carries, and no ``code``;
* the answer names the server whose DCS measured the metres;
* a blank value and a malformed value are typed 400 refusals that reach NO DCS;
* ``server`` empty uses the first RUNNING server; with none running the refusal says the transform
  needs one;
* a ``server`` nothing answers to returns the resolver's own sentence and reaches NO DCS;
* with an API key the ASGI mount answers 200 with the envelope and no ``code`` key.
"""
from __future__ import annotations

import logging
import sys
import types
from typing import Any, cast

import pytest
from fastapi import FastAPI

import core.actions as actions_module
from conftest import asgi_client
from core import DEFAULT_TAG, Status
from core.action_surface import Risk, endpoint_rows, reset_endpoints
from core.actions import discover_actions
from plugins.restapi.commands import RestAPI

#: the static key the keyed case presents
API_KEY = "test-api-key"

#: loopback left open: a READ row is answerable without a credential, which is the class floor
OPEN_LOCAL = {"auth": {"api_key": API_KEY},
              "security": {"default": {"local": "none", "trusted": "api_key", "remote": "jwt"}}}

#: the four forms the card names, each with the DCS command it must trigger
INPUT_FORMS = [
    ("decimal degrees", "53.12345, 10.12345", "convertLatLonToMeters"),
    ("DMS", 'N53°37\'38" E010°00\'10"', "convertLatLonToMeters"),
    ("DDM", "N53°37.633 E010°0.173", "convertLatLonToMeters"),
    ("MGRS", "33U VR 12345 67890", "convertLatLonToMeters"),
    ("MGRS without spaces", "33UVR1234567890", "convertLatLonToMeters"),
    ("DCS metres", "12345, 67890", "convertMetersToLatLon"),
]


# ------------------------------------------------------------------------------- test doubles

class ServerDouble:
    """A ``Server`` double shaped where the coordinate action looks, recording every DCS call."""

    def __init__(self, name: str = "SRS-1", status=Status.RUNNING):
        self.name = name
        self.display_name = name
        self.status = status
        self.locals: dict = {}
        self.calls: list[dict] = []

    async def send_to_dcs_sync(self, command: dict, timeout: Any = None):
        self.calls.append(command)
        if command["command"] == "convertMetersToLatLon":
            return {"lat": 41.5, "lon": 41.5}
        return {"x": 42430, "y": 5719}


# ---------------------------------------------------------------------------------- the harness


@pytest.fixture
def rows():
    """The mission plugin's rows through the REAL discovery path, with process state restored."""
    saved_registry = dict(actions_module.action_registry())
    saved_kinds = dict(actions_module._ACTION_KINDS)
    saved_rows = endpoint_rows()
    for name in ("plugins.mission.actions", "plugins.mission.api"):
        sys.modules.pop(name, None)
    actions_module._ACTIONS.clear()
    actions_module._ACTION_KINDS.clear()
    reset_endpoints()
    discover_actions(["mission"])
    from core.action_surface import discover_endpoints

    discovered = discover_endpoints(["mission"])
    try:
        yield discovered
    finally:
        reset_endpoints()
        if saved_rows:
            from core.action_surface import register_endpoint

            for row in saved_rows:
                register_endpoint(row)
        for name in ("plugins.mission.actions", "plugins.mission.api"):
            sys.modules.pop(name, None)
        actions_module._ACTIONS.clear()
        actions_module._ACTIONS.update(saved_registry)
        actions_module._ACTION_KINDS.clear()
        actions_module._ACTION_KINDS.update(saved_kinds)


def plugin_for(app: FastAPI, *, config: dict | None = None, servers=()) -> RestAPI:
    """The plugin's registration surface, without its bot-side constructor."""
    api = object.__new__(RestAPI)
    api.locals = {DEFAULT_TAG: config} if config is not None else {}
    api.log = logging.getLogger("tests.mission.coordinates")
    api.app = app
    api.router = None
    api._included = []
    api._included_v1 = []
    api._config = {}
    api.eventlistener = None
    api.__cog_name__ = "RestAPI"
    api.node = cast(Any, types.SimpleNamespace(plugins=["mission"]))
    api.bus = cast(Any, types.SimpleNamespace(servers={server.name: server for server in servers},
                                              node=types.SimpleNamespace(instances={})))
    api.bot = cast(Any, types.SimpleNamespace(servers={}))
    return api


def mounted(*, servers=()) -> FastAPI:
    """An app with both surfaces mounted, over the given server doubles."""
    app = FastAPI()
    api = plugin_for(app, config=OPEN_LOCAL, servers=servers)
    api.register_routes()
    return app


# ------------------------------------------------------------------ 1. the row and its keys

def test_the_discovery_yields_the_utility_row(rows):
    """The row the mount serves, and the class it declares."""
    coordinates = [row for row in rows if row.path == "/utilities/coordinates"]
    assert len(coordinates) == 1, [str(row) for row in rows]
    assert str(coordinates[0]) == "GET /utilities/coordinates -> convert_coordinates [Risk.READ]"
    assert coordinates[0].risk is Risk.READ
    assert coordinates[0].min_auth == "", "a payload with no player data states no floor"


@pytest.mark.asyncio
@pytest.mark.parametrize("form,value,command", INPUT_FORMS, ids=[form for form, _, _ in INPUT_FORMS])
async def test_every_input_form_answers_with_the_legacy_keys(rows, form, value, command):
    """Every accepted form answers one object whose keys are the legacy model's keys."""
    from plugins.restapi.models import ConvertCoordinates

    server = ServerDouble("SRS-1", Status.RUNNING)
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/utilities/coordinates",
                                    params={"value": value, "server": "SRS-1"})

    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["status"] == "ok"
    assert set(ConvertCoordinates.model_fields) <= set(body), \
        f"the v1 answer dropped a legacy key: {set(ConvertCoordinates.model_fields) - set(body)}"
    assert set(body) == {"status", "message", "latlon", "dms", "ddm", "mgrs", "meters", "server"}
    assert "code" not in body, "an ordinary answer carries no outcome code"
    expected_meters = ({"x": 42430, "y": 5719} if command == "convertLatLonToMeters"
                       else {"x": 12345, "y": 67890})
    assert body["meters"] == expected_meters
    assert body["server"] == "SRS-1"
    assert [call["command"] for call in server.calls] == [command]


@pytest.mark.asyncio
async def test_a_ddm_input_is_echoed_back_and_a_latlon_input_is_formatted(rows):
    """The legacy answer echoes a DDM spelling untouched and formats the other forms itself."""
    server = ServerDouble("SRS-1", Status.RUNNING)
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        echoed = await client.get("/api/v1/utilities/coordinates",
                                  params={"value": "N53°37.633 E010°0.173", "server": "SRS-1"})
        formatted = await client.get("/api/v1/utilities/coordinates",
                                     params={"value": "53.12345, 10.12345", "server": "SRS-1"})

    assert echoed.json()["ddm"] == "N53°37.633 E010°0.173"
    body = formatted.json()
    assert body["latlon"] == "53.12345, 10.12345"
    assert body["ddm"] == "N53°7.40700 E10°7.40700"
    assert body["dms"] == 'N 53°07\'24.420" E 010°07\'24.420"'
    assert body["mgrs"] == "32U ND 75178 86593"


# ------------------------------------------------------------- 2. the typed refusals, no DCS call

@pytest.mark.asyncio
async def test_a_blank_value_is_a_typed_refusal_that_reaches_no_dcs(rows):
    server = ServerDouble("SRS-1", Status.RUNNING)
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/utilities/coordinates",
                                    params={"value": "   ", "server": "SRS-1"})

    assert response.status_code == 400
    body = response.json()
    assert body["status"] == "error"
    assert body["message"].startswith("A coordinate is required.")
    assert "decimal degrees" in body["message"] and "MGRS" in body["message"]
    assert "code" not in body
    assert server.calls == [], "a refusal reached DCS"


@pytest.mark.asyncio
async def test_a_malformed_value_is_a_typed_refusal_naming_every_accepted_form(rows):
    server = ServerDouble("SRS-1", Status.RUNNING)
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/utilities/coordinates",
                                    params={"value": "north a bit", "server": "SRS-1"})

    assert response.status_code == 400
    message = response.json()["message"]
    assert "'north a bit' is not a coordinate this surface accepts." in message
    for form in ("decimal degrees", "DMS", "DDM", "MGRS", "DCS metres"):
        assert form in message, f"the refusal does not name '{form}': {message}"
    assert server.calls == [], "a refusal reached DCS"


# --------------------------------------------------------- 3. which server measures the metres

@pytest.mark.asyncio
async def test_an_empty_server_uses_the_first_running_one(rows):
    stopped = ServerDouble("A-STOPPED", Status.STOPPED)
    running = ServerDouble("B-RUNNING", Status.RUNNING)
    app = mounted(servers=[stopped, running])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/utilities/coordinates",
                                    params={"value": "53.12345, 10.12345"})

    assert response.status_code == 200, response.json()
    assert response.json()["server"] == "B-RUNNING"
    assert stopped.calls == [], "the stopped server was asked for metres"
    assert [call["command"] for call in running.calls] == ["convertLatLonToMeters"]


@pytest.mark.asyncio
async def test_an_empty_server_with_none_running_is_a_typed_refusal(rows):
    stopped = ServerDouble("A-STOPPED", Status.STOPPED)
    app = mounted(servers=[stopped])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/utilities/coordinates",
                                    params={"value": "53.12345, 10.12345"})

    assert response.status_code == 400
    message = response.json()["message"]
    assert "needs a running server" in message
    assert stopped.calls == []


@pytest.mark.asyncio
async def test_an_unknown_server_answers_the_resolver_and_reaches_no_dcs(rows):
    server = ServerDouble("SRS-1", Status.RUNNING)
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/utilities/coordinates",
                                    params={"value": "53.12345, 10.12345", "server": "GHOST-1"})

    assert response.status_code == 400
    assert response.json() == {"status": "error", "message": "Server 'GHOST-1' not found."}
    assert server.calls == [], "a name nothing answers to reached DCS"


# ---------------------------------------------------------------- 4. the mounted row, with a key

@pytest.mark.asyncio
async def test_the_mount_answers_200_with_an_api_key_and_no_code(rows):
    """The keyed call is the one a machine client makes: 200, the envelope, no ``code``."""
    app = mounted(servers=[ServerDouble("SRS-1", Status.RUNNING)])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/utilities/coordinates",
                                    params={"value": "53.12345, 10.12345", "server": "SRS-1"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["status"] == "ok"
    assert body["latlon"] == "53.12345, 10.12345"
    assert "code" not in body
