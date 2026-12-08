"""``/api/v1/servers/{server}/mission`` — the six DCS reads of the running mission, mounted.

Every case drives the REAL surface: ``RestAPI.register_routes`` mounts the discovery-built router
(``plugins/restapi/api_v1.install``), the guard runs as the route's own FastAPI dependency, and the
actions are the shipped mission ones over a server double whose DCS answers are recorded — so a 200
proves the read ran against the mission, and a refusal proves it did not.

Pinned:

* the six rows exist, with the class each one declares and no per-row floor;
* every path answers 200 with the keys the legacy route serves, and no ``code``;
* the credential floor is the CLASS's: the five READ rows answer a loopback caller anonymously, the
  ONE PERSONAL row (``/mission/units/{unit}``, whose payload carries the pilot's name) answers 401
  and 200 with a key;
* an unknown group or unit is a 404 carrying ``code=not_found`` and the mission's own sentence;
* a server that is not running is a 400 with the action's sentence, and no DCS call follows;
* a value outside the closed ``coalition`` / ``group_type`` vocabularies is a 400 naming it;
* parity: for one double server, every row's payload equals the legacy handler's answer for the
  same call;
* the mounted row count is ``endpoint_rows()``'s, never a literal.

The two ids this slice addresses are PATH segments, so a group or unit whose name carries a ``/``
(DCS unit names often do, e.g. ``F/A-18C``) cannot be spelled in the URL — the legacy route took the
name as a query parameter. That is the row's shape, not a behaviour of the action: the action itself
accepts any name, which the parity test drives with a plain one.
"""
from __future__ import annotations

import logging
import sys
import types
from typing import Any, cast

import pytest
from fastapi import FastAPI, HTTPException

import core.actions as actions_module
from conftest import asgi_client, permissions
from core import DEFAULT_TAG, Status
from core.action_results import NOT_FOUND
from core.action_surface import Risk, discover_endpoints, endpoint_rows, reset_endpoints
from core.actions import discover_actions
from plugins.restapi import api_v1 as surface
from plugins.restapi.api_v1 import FLOORS, TransportGuard
from plugins.restapi.commands import RestAPI
from services.webservice.api_auth import ApiAuthPolicy, ApiVerifier, Level

#: the static key the keyed cases present
API_KEY = "test-api-key"

#: The two ids this slice addresses in its PATH. Neither may contain a '/': the row's segment is one
#: path component, so a name carrying a separator is a different URL (see the module docstring).
GROUP_NAME = "Enfield 1"
UNIT_NAME = "Andersen AFB_F-18C Lot 20_0-1"

#: loopback left open: a plain READ is answerable without a credential, which is the class floor
OPEN_LOCAL = {"auth": {"api_key": API_KEY},
              "security": {"default": {"local": "none", "trusted": "api_key", "remote": "jwt"}}}

#: The six rows of this slice, as the design record declares them: (path, risk).
MISSION_READ_ROWS = (
    ("/servers/{server_name}/mission/bullseyes", Risk.READ),
    ("/servers/{server_name}/mission/drawings", Risk.READ),
    ("/servers/{server_name}/mission/groups", Risk.READ),
    ("/servers/{server_name}/mission/groups/{group}", Risk.READ),
    ("/servers/{server_name}/mission/groups/{group}/waypoints", Risk.READ),
    ("/servers/{server_name}/mission/units/{unit}", Risk.PERSONAL),
)

#: The keys the legacy response models document, per row — what a client of the old route reads.
LEGACY_KEYS = {
    "/servers/{server_name}/mission/bullseyes": {"bullseyes"},
    "/servers/{server_name}/mission/drawings": {"drawings"},
    "/servers/{server_name}/mission/groups": {"groups"},
    "/servers/{server_name}/mission/groups/{group}": {
        "name", "group_id", "coalition", "group_type", "country", "task", "hidden", "frequency",
        "modulation", "start_time", "uncontrolled", "unit_count", "units", "waypoints", "raw"},
    "/servers/{server_name}/mission/groups/{group}/waypoints": {
        "group_name", "group_type", "waypoints"},
    "/servers/{server_name}/mission/units/{unit}": {
        "type", "group_name", "unit_name", "current_location", "speed", "fuel_percentage", "life",
        "in_air", "player_name", "loadout", "tacan", "icls", "waypoints"},
}

#: The mission's own group table, complete: every field the legacy model declares.
FULL_GROUP = {
    "name": "Enfield 1",
    "group_id": 11,
    "coalition": "blue",
    "group_type": "plane",
    "country": "USA",
    "task": "CAP",
    "hidden": False,
    "frequency": 251.0,
    "modulation": 0,
    "start_time": 0.0,
    "uncontrolled": False,
    "unit_count": 2,
    "units": [{"name": "Enfield 1-1", "unit_id": 1, "type": "F-16C_50", "skill": "Client",
               "lat": 41.5, "lon": 41.25, "alt": 5000.0, "heading": 1.57, "speed": 220.0,
               "callsign": "Enfield 1-1", "onboard_num": "010", "livery_id": "16th FS",
               "x": 42430.0, "y": 5719.0}],
    "waypoints": [{"name": "WP 1", "lat": 41.5, "lon": 41.25, "alt": 5000.0, "speed": 220.0,
                   "action": "Turning Point", "type": "Turning Point", "eta": 0.0,
                   "x": 42430.0, "y": 5719.0}],
    "raw": {"name": "Enfield 1", "x": 42430.0, "y": 5719.0},
}

#: One drawing object as the mission's Lua emits it: EVERY field present, a nil as a null.
FULL_DRAWING = {
    "name": "Line 1", "primitiveType": "Line", "layerName": "Layer 1", "visible": True,
    "mapX": 42430, "mapY": 5719, "colorString": "0xff00ff00", "fillColorString": None,
    "style": {}, "thickness": None, "text": None,
    "location": {"lat": 41.5, "lng": 41.25}, "points": None, "lineMode": None, "closed": None,
    "polygonMode": None, "radius": None, "r1": None, "r2": None, "width": None, "height": None,
    "length": None, "angle": None, "font": None, "fontSize": None, "borderThickness": None,
    "file": None, "scale": None,
}

#: One unit's state, complete: every field the legacy model declares, the pilot's name included.
FULL_UNIT = {
    "type": "FA-18C_hornet",
    "group_name": "Andersen AFB Group",
    "unit_name": "Andersen AFB_F-18C Lot 20_0-1",
    "current_location": {"lat": 13.58402, "lon": 144.93082, "alt": 58.6},
    "speed": 0.0,
    "fuel_percentage": 0.85,
    "life": 100.0,
    "in_air": False,
    "player_name": "PilotNick",
    "loadout": {"AIM-120C": {"displayName": "AIM-120C AMRAAM", "count": 2}},
    "tacan": {"active": True, "channel": 67, "modeChannel": "X"},
    "icls": {"active": False, "channel": None, "modeChannel": None},
    "waypoints": [{"lat": 13.6, "lng": 145.0, "alt": 3000.0, "speed": 180.0}],
}

#: What the mission's Lua answers, keyed on the command — one complete answer per read.
DCS_ANSWERS: dict[str, dict] = {
    "getMissionBullseyes": {
        "command": "getMissionBullseyes",
        "bullseyes": [{"coalition": "blue", "lat": 41.5, "lng": 41.25},
                      {"coalition": "red", "lat": 42.5, "lng": 42.25}],
    },
    "getMissionDrawings": {
        "command": "getMissionDrawings",
        "drawings": {"Layer 1": [FULL_DRAWING], "Empty": {}},
    },
    "getMissionGroups": {
        "command": "getMissionGroups",
        "groups": [{"group_type": "plane", "name": "Enfield 1", "task": "CAP", "unit_count": 2},
                   {"group_type": "helicopter", "name": "Uzi 1", "task": "CAS", "unit_count": 1}],
    },
    "getMissionGroup": {"command": "getMissionGroup", "group": FULL_GROUP},
    "getGroupWaypoints": {
        "command": "getGroupWaypoints",
        "waypoints": {"wp1": {"lat": 41.5, "lon": 41.25},
                      "wp10": {"lat": 43.5, "lon": 43.25},
                      "wp2": {"lat": 42.5, "lon": 42.25}},
    },
    "getMissionUnit": dict(command="getMissionUnit", **FULL_UNIT),
}


# ------------------------------------------------------------------------------- test doubles

class ServerDouble:
    """A ``Server`` double shaped where the mission reads look, recording every DCS call.

    ``answers`` is consulted by command name; a command mapped to a value that is not a dict raises,
    so "the transport raised" is reachable without a second double.
    """

    def __init__(self, name: str = "SRS-1", status=Status.RUNNING,
                 answers: dict[str, Any] | None = None, mission: Any = None):
        self.name = name
        self.display_name = name
        self.status = status
        self.locals: dict = {}
        self.current_mission = mission
        self.calls: list[dict] = []
        self.answers = DCS_ANSWERS if answers is None else answers

    async def send_to_dcs_sync(self, command: dict, timeout: Any = None):
        self.calls.append(dict(command))
        answer = self.answers.get(command["command"])
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            answer = answer(command)
        return answer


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
    api.log = logging.getLogger("tests.mission.v1")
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
    api.bot = cast(Any, types.SimpleNamespace(servers={server.name: server for server in servers}))
    return api


def mounted(*, servers=()) -> FastAPI:
    """An app with the v1 surface mounted over the given server doubles."""
    app = FastAPI()
    api = plugin_for(app, config=OPEN_LOCAL, servers=servers)
    api.register_routes()
    return app


def v1_paths(app: FastAPI) -> list[str]:
    """Every path the app answers under ``/api/v1``, through the include wrappers."""
    return [route.path for route in permissions._walk_routes(app)
            if getattr(route, "path", "").startswith(surface.PREFIX)]


# ------------------------------------------------------------------- 1. the rows and their class


def test_every_row_of_the_slice_is_discovered_with_its_class(rows):
    declared = {(row.path, Risk(row.risk)) for row in rows}
    for path, risk in MISSION_READ_ROWS:
        assert (path, risk) in declared, f"{path} is not declared as {risk}"
        row = next(row for row in rows if row.path == path)
        assert row.min_auth == "", f"{path}: a class floor is not repeated per row"


def test_the_unit_row_is_the_personal_one_and_the_others_are_plain_reads(rows):
    """The pilot's name is what makes the unit row personal — the other five carry no person."""
    for path, risk in MISSION_READ_ROWS:
        row = next(row for row in rows if row.path == path)
        assert row.mcp is (risk is Risk.READ), (
            f"{path}: a {risk.value} row's MCP visibility is the class's, not the row's")


def test_the_mounted_row_count_is_the_registry_s(rows):
    """No literal count: the mount serves exactly the rows ``endpoint_rows()`` holds for this plugin."""
    app = mounted(servers=[ServerDouble()])

    served = set(v1_paths(app))
    owned = {f"{surface.PREFIX}{row.path}" for row in endpoint_rows() if row.owner == "mission"}
    assert served == owned, f"the mounted paths differ from the rows: {served ^ owned}"


# ---------------------------------------------------- 2. each path answers 200 with its keys

@pytest.mark.asyncio
@pytest.mark.parametrize("path,risk", MISSION_READ_ROWS, ids=[p.rsplit("/", 1)[-1] for p, _ in MISSION_READ_ROWS])
async def test_every_path_answers_200_with_the_legacy_keys(rows, path, risk):
    """One 200 per row, the payload keys the legacy route documents, and no ``code``."""
    url = f"/api/v1{path}".replace("{server_name}", "SRS-1")
    url = url.replace("{group}", GROUP_NAME).replace("{unit}", UNIT_NAME)
    params = {}
    if path.endswith("/mission/groups") or "/groups/{" in path:
        params["coalition"] = "blue"
    if path.endswith("/waypoints"):
        params["group_type"] = "plane"
    server = ServerDouble("SRS-1", Status.RUNNING)
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await client.get(url, params=params,
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["status"] == "ok"
    assert "code" not in body, "an ordinary answer carries no outcome code"
    payload = {key: value for key, value in body.items() if key not in ("status", "message")}
    assert set(payload) == LEGACY_KEYS[path], (
        f"{path}: the answer's keys differ from the legacy model's: "
        f"{set(payload) ^ LEGACY_KEYS[path]}")
    assert [call["command"] for call in server.calls], "the read never reached the mission"


@pytest.mark.asyncio
async def test_the_waypoints_answer_is_ordered_by_the_mission_s_own_index(rows):
    """``wp2`` before ``wp10``: the mission names the points, the dictionary does not order them."""
    app = mounted(servers=[ServerDouble()])

    async with asgi_client(app) as client:
        response = await client.get(
            "/api/v1/servers/SRS-1/mission/groups/Enfield 1/waypoints",
            params={"group_type": "plane"}, headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.json()
    assert list(response.json()["waypoints"]) == ["wp1", "wp2", "wp10"]


@pytest.mark.asyncio
async def test_a_group_answers_the_mission_s_own_group_table(rows):
    """The group row is the mission's own table, flattened as the legacy route served it."""
    app = mounted(servers=[ServerDouble()])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/SRS-1/mission/groups/Enfield 1",
                                    params={"coalition": "blue"}, headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["name"] == FULL_GROUP["name"]
    assert body["unit_count"] == FULL_GROUP["unit_count"]
    assert body["raw"] == FULL_GROUP["raw"]


@pytest.mark.asyncio
async def test_a_drawing_layer_with_only_lua_nulls_is_kept_as_an_empty_layer(rows):
    """The Lua null placeholder is normalised, and an empty LAYER is a fact of the mission."""
    app = mounted(servers=[ServerDouble()])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/SRS-1/mission/drawings")

    assert response.status_code == 200, response.json()
    drawings = response.json()["drawings"]
    assert drawings["Empty"] == []
    assert drawings["Layer 1"][0]["style"] is None, (
        "the Lua null placeholder (an empty table) reached the wire as an object")


# ---------------------------------------------------- 3. the floor: the class, not the row

@pytest.mark.parametrize("path,risk", MISSION_READ_ROWS, ids=[p.rsplit("/", 1)[-1] for p, _ in MISSION_READ_ROWS])
def test_the_floor_is_the_class_s(rows, path, risk):
    """A READ row is anonymous on loopback; the PERSONAL row is not, and its key is an api key."""
    app = FastAPI()
    api = plugin_for(app, config=OPEN_LOCAL, servers=[ServerDouble()])
    row = next(row for row in rows if row.path == path)
    guard = TransportGuard(ApiVerifier(ApiAuthPolicy.from_plugin_config(api.get_config())), api)

    required = guard.required_level(row, "local")
    assert required is (Level.NONE if risk is Risk.READ else Level.API_KEY), (
        f"{path}: the effective floor on loopback is {required.wire}")
    assert FLOORS[risk] is required, "the floor is the class's, and the row states none"


@pytest.mark.asyncio
@pytest.mark.parametrize("path,risk", MISSION_READ_ROWS, ids=[p.rsplit("/", 1)[-1] for p, _ in MISSION_READ_ROWS])
async def test_an_anonymous_loopback_caller_is_served_exactly_where_the_class_allows(rows, path, risk):
    """Proves the floor on the wire: 200 for a READ, 401 for the PERSONAL row, 200 with its key."""
    url = f"/api/v1{path}".replace("{server_name}", "SRS-1")
    url = url.replace("{group}", GROUP_NAME).replace("{unit}", UNIT_NAME)
    params = {"coalition": "blue", "group_type": "plane"}
    app = mounted(servers=[ServerDouble()])

    async with asgi_client(app) as client:
        anonymous = await client.get(url, params=params)
        with_key = await client.get(url, params=params, headers={"X-API-Key": API_KEY})

    if risk is Risk.READ:
        assert anonymous.status_code == 200, anonymous.json()
    else:
        assert anonymous.status_code == 401, anonymous.json()
        assert anonymous.json() == {"detail": "Not authenticated"}
        assert anonymous.headers["www-authenticate"] == "Bearer"
    assert with_key.status_code == 200, with_key.json()


# ------------------------------------------------------------- 4. the refusals, and no DCS call

@pytest.mark.asyncio
async def test_a_stopped_server_is_400_with_the_action_s_sentence(rows):
    server = ServerDouble("SRS-1", Status.STOPPED)
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/SRS-1/mission/bullseyes")

    assert response.status_code == 400
    body = response.json()
    assert body["status"] == "error"
    assert body["message"] == "Server 'SRS-1' is not running or paused."
    assert "code" not in body, "a state refusal is not an existence refusal"
    assert server.calls == [], "a refusal reached DCS"


@pytest.mark.asyncio
async def test_an_unknown_group_is_404_with_the_code_and_the_mission_s_sentence(rows):
    sentence = "Group 'Ghost 9' was not found in coalition 'blue'."
    server = ServerDouble("SRS-1", Status.RUNNING,
                          answers=dict(DCS_ANSWERS, getMissionGroup={"command": "getMissionGroup",
                                                                     "error": sentence}))
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/SRS-1/mission/groups/Ghost 9",
                                    params={"coalition": "blue"})

    assert response.status_code == 404
    assert response.json() == {"status": "error", "message": sentence, "code": NOT_FOUND}
    assert [call["command"] for call in server.calls] == ["getMissionGroup"], (
        "the existence question is the mission's to answer")


@pytest.mark.asyncio
async def test_an_unknown_unit_is_404_with_the_code(rows):
    sentence = "Unit 'Ghost-1' not found."
    server = ServerDouble("SRS-1", Status.RUNNING,
                          answers=dict(DCS_ANSWERS,
                                       getMissionUnit={"command": "getMissionUnit",
                                                       "error": sentence}))
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/SRS-1/mission/units/Ghost-1",
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 404
    assert response.json() == {"status": "error", "message": sentence, "code": NOT_FOUND}


@pytest.mark.asyncio
async def test_an_unknown_group_waypoints_is_404_with_the_code(rows):
    sentence = "Group 'Ghost 9' was not found under the 'plane' category."
    server = ServerDouble("SRS-1", Status.RUNNING,
                          answers=dict(DCS_ANSWERS,
                                       getGroupWaypoints={"command": "getGroupWaypoints",
                                                          "error": sentence}))
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/SRS-1/mission/groups/Ghost 9/waypoints",
                                    params={"group_type": "plane"})

    assert response.status_code == 404
    assert response.json()["code"] == NOT_FOUND


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["purple", "BLUEE", ""], ids=["unknown", "misspelt", "empty"])
async def test_a_coalition_outside_the_closed_vocabulary_is_400_naming_it(rows, value):
    server = ServerDouble()
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/SRS-1/mission/groups",
                                    params={"coalition": value})

    assert response.status_code == 400
    body = response.json()
    assert f"'{value}'" in body["message"], body["message"]
    assert "blue" in body["message"] and "red" in body["message"]
    assert "code" not in body, "a parameter refusal is not an existence refusal"
    assert server.calls == [], "a refusal reached DCS"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["bomber", "PLANES"], ids=["unknown", "misspelt"])
async def test_a_group_type_outside_the_closed_vocabulary_is_400_naming_it(rows, value):
    app = mounted(servers=[ServerDouble()])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/SRS-1/mission/groups",
                                    params={"coalition": "blue", "group_type": value})

    assert response.status_code == 400
    message = response.json()["message"]
    assert f"'{value}'" in message, message
    for accepted in ("plane", "helicopter", "vehicle", "ship", "static"):
        assert accepted in message, f"the refusal does not name '{accepted}': {message}"


@pytest.mark.asyncio
async def test_an_empty_group_type_means_every_category_but_the_waypoints_read_needs_one(rows):
    """The two group reads search all five categories; the waypoint read picks one, so it refuses."""
    server = ServerDouble()
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        listed = await client.get("/api/v1/servers/SRS-1/mission/groups",
                                  params={"coalition": "blue"})
        waypoints = await client.get("/api/v1/servers/SRS-1/mission/groups/Enfield 1/waypoints")

    assert listed.status_code == 200, listed.json()
    assert "group_type" not in server.calls[0], (
        "an empty group_type means every category, and the legacy payload never carried it")
    assert waypoints.status_code == 400
    assert "Invalid group_type ''" in waypoints.json()["message"]
    assert [call["command"] for call in server.calls] == ["getMissionGroups"], (
        "the refused waypoint read reached DCS")


@pytest.mark.asyncio
async def test_a_running_mission_with_no_bullseyes_is_404(rows):
    """The mission's own "none are there" answers ``not_found`` — never a 200 with an empty list."""
    sentence = "No coalition bullseyes found in the loaded mission."
    server = ServerDouble("SRS-1", Status.RUNNING,
                          answers=dict(DCS_ANSWERS,
                                       getMissionBullseyes={"command": "getMissionBullseyes",
                                                            "bullseyes": [], "error": sentence}))
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/SRS-1/mission/bullseyes")

    assert response.status_code == 404
    assert response.json() == {"status": "error", "message": sentence, "code": NOT_FOUND}


@pytest.mark.asyncio
async def test_a_dcs_that_raises_is_a_typed_failure_and_never_an_empty_object(rows):
    server = ServerDouble("SRS-1", Status.RUNNING,
                          answers=dict(DCS_ANSWERS, getMissionDrawings=TimeoutError()))
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/SRS-1/mission/drawings")

    assert response.status_code == 500
    body = response.json()
    assert body["status"] == "error"
    assert body["code"] == "action_failed"
    assert "did not answer the drawings read in time" in body["message"]


# ------------------------------------------------------------------ 5. parity with the legacy route

def legacy_plugin(server: ServerDouble) -> RestAPI:
    """The legacy plugin instance the ported handlers run against."""
    api = object.__new__(RestAPI)
    api.locals = {}
    api.log = logging.getLogger("tests.mission.legacy")
    api.app = None
    api.router = None
    api._included = []
    api._included_v1 = []
    api._config = {}
    api.eventlistener = None
    api.__cog_name__ = "RestAPI"
    api.node = cast(Any, types.SimpleNamespace(plugins=["mission"]))
    api.bus = cast(Any, types.SimpleNamespace(servers={server.name: server},
                                             node=types.SimpleNamespace(instances={})))
    api.bot = cast(Any, types.SimpleNamespace(servers={server.name: server}))
    return api


@pytest.mark.asyncio
async def test_every_row_s_payload_equals_the_legacy_handler_s_answer(rows):
    """One double server: the v1 payload and the legacy answer are the same dict, row for row."""
    server = ServerDouble("SRS-1", Status.RUNNING)
    legacy = legacy_plugin(server)
    app = mounted(servers=[server])

    cases = (
        ("/servers/SRS-1/mission/bullseyes", {},
         legacy.mission_bullseyes, {"server_name": "SRS-1"}),
        ("/servers/SRS-1/mission/drawings", {},
         legacy.mission_drawings, {"server_name": "SRS-1"}),
        ("/servers/SRS-1/mission/groups", {"coalition": "blue", "group_type": "plane"},
         legacy.mission_groups, {"server_name": "SRS-1", "coalition": "blue",
                                 "group_type": "plane"}),
        ("/servers/SRS-1/mission/groups/Enfield 1", {"coalition": "blue", "group_type": "plane"},
         legacy.mission_group, {"server_name": "SRS-1", "coalition": "blue",
                                "group_name": "Enfield 1", "group_type": "plane"}),
        ("/servers/SRS-1/mission/groups/Enfield 1/waypoints", {"group_type": "plane"},
         legacy.group_waypoints, {"server_name": "SRS-1", "group_name": "Enfield 1",
                                  "group_type": "plane"}),
        ("/servers/SRS-1/mission/units/Andersen AFB_F-18C Lot 20_0-1", {},
         legacy.mission_unit, {"server_name": "SRS-1",
                               "unit_name": "Andersen AFB_F-18C Lot 20_0-1"}),
    )

    async with asgi_client(app) as client:
        for url, params, handler, kwargs in cases:
            response = await client.get(f"/api/v1{url}", params=params,
                                        headers={"X-API-Key": API_KEY})
            assert response.status_code == 200, (url, response.json())
            body = response.json()
            payload = {key: value for key, value in body.items()
                       if key not in ("status", "message")}
            assert payload == (await handler(**kwargs)).model_dump(), (
                f"{url}: the v1 payload differs from the legacy handler's answer")


@pytest.mark.asyncio
async def test_the_stopped_server_sentence_matches_the_legacy_status_those_handlers_used(rows):
    """The legacy surface answered 409 for this state; v1 answers 400 with the same sentence."""
    server = ServerDouble("SRS-1", Status.STOPPED)
    legacy = legacy_plugin(server)

    with pytest.raises(HTTPException) as refused:
        await legacy.mission_bullseyes(server_name="SRS-1")

    app = mounted(servers=[server])
    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/SRS-1/mission/bullseyes")

    assert refused.value.status_code == 409
    assert response.status_code == 400
    assert response.json()["message"] == refused.value.detail


# ═══════════════════════════════════════════════════════════════════════════
# The airbases slice — the theatre, its ATIS and its warehouse
# ═══════════════════════════════════════════════════════════════════════════

import copy as _copy

#: Batumi carries a warehouse; ``Mineralnye Vody`` carries a SPACE in its name (the norm in DCS).
AIRBASE_TABLE: dict[str, dict] = {
    "Batumi": {
        "name": "Batumi", "lat": 41.6106, "lon": 41.5995, "coalition": 2,
        "position": {"x": -355000.0, "y": 617000.0, "z": 0.0},
        "runwayList": ["13", "31"],
        "warehouse": {"weapons.bombs.GBU_38": 10, "liquids.jet_fuel": 5000},
        "unlimited": {"weapons.bombs.GBU_38": False},
    },
    "Mineralnye Vody": {
        "name": "Mineralnye Vody", "lat": 44.2251, "lon": 43.0818, "coalition": 2,
        "position": {"x": 320000.0, "y": 930000.0, "z": 0.0},
        "runwayList": ["12", "30"],
        "warehouse": {"weapons.bombs.Mk_82": 25},
        "unlimited": {"weapons.bombs.Mk_82": True},
    },
}


def _answer_airbase(command: dict) -> Any:
    """One ``getAirbase`` answer: the airbase table's row, or the mission's "not found" sentence."""
    name = command["name"]
    row = AIRBASE_TABLE.get(name)
    if row is None:
        return {"command": "getAirbase", "error": f"Airbase '{name}' not found."}
    return {"command": "getAirbase", **_copy.deepcopy(row)}


AIRBASE_WEATHER = {
    "command": "getWeatherInfo", "temp": 15.5,
    "qfe": {"pressureHPA": 1013.25, "pressureMM": 760.0, "pressureIN": 29.92},
    "qnh": {"pressureHPA": 1013.25, "pressureMM": 760.0, "pressureIN": 29.92},
    "turbulence": 0.5, "wind": {"speed": 5.0, "dir": 270.0},
    "clouds": {"base": 1000.0, "thickness": 500.0, "density": 0, "preset": None},
    "weather": {"visibility": {"distance": 40000.0}},
}
AIRBASE_FOG = {"command": "getFog", "thickness": 0.0, "visibility": 0.0}

AIRBASE_ANSWERS: dict[str, Any] = {
    "getAirbase": _answer_airbase,
    "getWeatherInfo": AIRBASE_WEATHER,
    "getFog": AIRBASE_FOG,
    "setWarehouseItem": {"command": "setWarehouseItem", "result": True},
    "captureAirbase": {"command": "captureAirbase", "result": True},
}

#: The six rows of this slice, as the design records them: (path, risk).
AIRBASE_ROWS = (
    ("/servers/{server_name}/airbases", Risk.READ),
    ("/servers/{server_name}/airbases/{airbase_name}", Risk.READ),
    ("/servers/{server_name}/airbases/{airbase_name}/atis", Risk.READ),
    ("/servers/{server_name}/airbases/{airbase_name}/warehouse", Risk.READ),
    ("/servers/{server_name}/airbases/{airbase_name}/warehouse/{item}", Risk.LIFECYCLE),
    ("/servers/{server_name}/airbases/{airbase_name}/capture", Risk.LIFECYCLE),
)


def _airbase_mission():
    """A current-mission double carrying the airbase table the reads cache-hunt through."""
    return types.SimpleNamespace(airbases=[_copy.deepcopy(row) for row in AIRBASE_TABLE.values()])


def airbase_server(status=Status.RUNNING) -> ServerDouble:
    return ServerDouble("SRS-1", status, answers=AIRBASE_ANSWERS, mission=_airbase_mission())


def _airbase_url(path: str, airbase: str = "Batumi", item: str = "weapons.bombs.GBU_38") -> str:
    return (f"/api/v1{path}".replace("{server_name}", "SRS-1")
            .replace("{airbase_name}", airbase).replace("{item}", item))


def test_the_six_airbase_rows_are_discovered_with_their_class(rows):
    declared = {(row.path, Risk(row.risk)) for row in rows}
    for path, risk in AIRBASE_ROWS:
        assert (path, risk) in declared, f"{path} is not declared as {risk}"


@pytest.mark.parametrize("path,risk", AIRBASE_ROWS, ids=[p.rsplit("/", 1)[-1] for p, _ in AIRBASE_ROWS])
def test_the_airbase_floor_is_the_class_s(rows, path, risk):
    """A READ row is anonymous on loopback; a LIFECYCLE row needs a key, and its class says so."""
    app = FastAPI()
    api = plugin_for(app, config=OPEN_LOCAL, servers=[airbase_server()])
    row = next(row for row in rows if row.path == path)
    guard = TransportGuard(ApiVerifier(ApiAuthPolicy.from_plugin_config(api.get_config())), api)

    assert row.min_auth == "", f"{path}: a class floor is not repeated per row"
    required = guard.required_level(row, "local")
    expected = Level.NONE if risk is Risk.READ else Level.API_KEY
    assert required is expected, f"{path}: the effective floor on loopback is {required.wire}"
    assert FLOORS[risk] is required, "the floor is the class's, and the row states none"


@pytest.mark.asyncio
@pytest.mark.parametrize("path,risk", AIRBASE_ROWS, ids=[p.rsplit("/", 1)[-1] for p, _ in AIRBASE_ROWS])
async def test_every_airbase_path_answers_its_class(rows, path, risk):
    """Each path answers over the ASGI app: 200 to a keyed caller; a LIFECYCLE row is 401 anonymous."""
    app = mounted(servers=[airbase_server()])
    kwargs: dict[str, Any] = {}
    if path.endswith("/warehouse/{item}"):
        response_kwargs: dict[str, Any] = {"json": 7}
    elif path.endswith("/capture"):
        response_kwargs = {"json": 1}
    else:
        response_kwargs = {}
    url = _airbase_url(path)

    async with asgi_client(app) as client:
        anonymous = await getattr(client, _verb(path))(url, **response_kwargs)
        with_key = await getattr(client, _verb(path))(
            url, headers={"X-API-Key": API_KEY}, **response_kwargs)

    if risk is Risk.READ:
        assert anonymous.status_code == 200, anonymous.json()
    else:
        assert anonymous.status_code == 401, anonymous.json()
    assert with_key.status_code == 200, with_key.json()
    assert with_key.json()["status"] == "ok"
    assert "code" not in with_key.json()


def _verb(path: str) -> str:
    return "put" if path.endswith("/warehouse/{item}") else (
        "post" if path.endswith("/capture") else "get")


@pytest.mark.asyncio
async def test_the_airbases_list_answers_the_mission_s_own_table(rows):
    app = mounted(servers=[airbase_server()])

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/SRS-1/airbases")

    assert response.status_code == 200, response.json()
    assert [row["name"] for row in response.json()["airbases"]] == ["Batumi", "Mineralnye Vody"]


@pytest.mark.asyncio
async def test_an_airbase_name_with_a_space_works_over_the_asgi_app(rows):
    app = mounted(servers=[airbase_server()])

    async with asgi_client(app) as client:
        response = await client.get(_airbase_url(
            "/servers/{server_name}/airbases/{airbase_name}", airbase="Mineralnye Vody"),
            headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.json()
    assert response.json()["airbase"]["name"] == "Mineralnye Vody"


@pytest.mark.asyncio
async def test_the_warehouse_read_answers_stock_and_unlimited_flags(rows):
    app = mounted(servers=[airbase_server()])

    async with asgi_client(app) as client:
        response = await client.get(_airbase_url(
            "/servers/{server_name}/airbases/{airbase_name}/warehouse"))

    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["warehouse"]["weapons.bombs.GBU_38"] == 10
    assert body["unlimited"]["weapons.bombs.GBU_38"] is False


@pytest.mark.asyncio
async def test_the_atis_read_answers_the_legacy_figure_set(rows):
    app = mounted(servers=[airbase_server()])

    async with asgi_client(app) as client:
        response = await client.get(_airbase_url(
            "/servers/{server_name}/airbases/{airbase_name}/atis"))

    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["temp"] == 15.5
    assert body["active_runways"] == ["13"]
    assert body["clouds"]["thickenss"] == 1640, "the legacy layout keeps its historical spelling"


def _without_axes(row: dict, drop: tuple[str, ...]) -> dict:
    """*row* with its ``position`` table gone (empty *drop*) or missing the named axes."""
    if not drop:
        row.pop("position", None)
    else:
        row["position"] = {axis: value for axis, value in row["position"].items()
                           if axis not in drop}
    return row


def _positionless_server(drop: tuple[str, ...]) -> ServerDouble:
    """A server whose ``getAirbase`` answer — and cached mission row — lack the dumped axes."""

    def answer(command: dict) -> Any:
        return {"command": "getAirbase",
                **_without_axes(_copy.deepcopy(AIRBASE_TABLE[command["name"]]), drop)}

    mission = types.SimpleNamespace(
        airbases=[_without_axes(_copy.deepcopy(AIRBASE_TABLE["Batumi"]), drop)])
    return ServerDouble("SRS-1", Status.RUNNING, answers={**AIRBASE_ANSWERS, "getAirbase": answer},
                        mission=mission)


@pytest.mark.asyncio
@pytest.mark.parametrize("drop,missing", [((), "x, y, z"), (("z",), "z")],
                         ids=["no-position-table", "partial-position"])
async def test_an_airbase_answer_without_a_position_answers_a_sentence(rows, drop, missing):
    """A faulty DCS answer about the airbase's position is the action's sentence, never a 500."""
    server = _positionless_server(drop)
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await client.get(_airbase_url(
            "/servers/{server_name}/airbases/{airbase_name}/atis"))

    assert response.status_code == 400, response.json()
    body = response.json()
    assert "code" not in body, body
    assert missing in body["message"], body
    assert server.calls == [], "no DCS read follows a faulty answer"


@pytest.mark.asyncio
async def test_a_stopped_server_is_400_with_the_shared_sentence_and_no_dcs_call(rows):
    server = airbase_server(Status.STOPPED)
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        responses = [
            await client.get(_airbase_url("/servers/{server_name}/airbases")),
            await client.get(_airbase_url("/servers/{server_name}/airbases/{airbase_name}")),
            await client.get(_airbase_url("/servers/{server_name}/airbases/{airbase_name}/atis")),
            await client.get(_airbase_url(
                "/servers/{server_name}/airbases/{airbase_name}/warehouse")),
            await client.put(_airbase_url(
                "/servers/{server_name}/airbases/{airbase_name}/warehouse/{item}"),
                json=7, headers={"X-API-Key": API_KEY}),
            await client.post(_airbase_url(
                "/servers/{server_name}/airbases/{airbase_name}/capture"),
                json=1, headers={"X-API-Key": API_KEY}),
        ]

    for response in responses:
        assert response.status_code == 400, response.json()
        assert response.json()["message"] == "Server 'SRS-1' is not running or paused."
    assert server.calls == [], "a refusal reached DCS"


@pytest.mark.asyncio
async def test_an_unknown_airbase_is_404_with_the_code(rows):
    sentence = "Airbase 'Ghost' not found."
    app = mounted(servers=[airbase_server()])

    async with asgi_client(app) as client:
        response = await client.get(_airbase_url(
            "/servers/{server_name}/airbases/{airbase_name}", airbase="Ghost"))

    assert response.status_code == 404, response.json()
    assert response.json()["code"] == NOT_FOUND
    assert sentence in response.json()["message"]


@pytest.mark.asyncio
async def test_capturing_for_no_valid_coalition_is_400_naming_the_values(rows):
    server = airbase_server()
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await client.post(_airbase_url(
            "/servers/{server_name}/airbases/{airbase_name}/capture"),
            json=7, headers={"X-API-Key": API_KEY})

    assert response.status_code == 400, response.json()
    message = response.json()["message"]
    assert "'7'" in message
    for value in ("0", "1", "2", "neutral", "red", "blue"):
        assert value in message, f"the refusal does not name '{value}': {message}"
    assert server.calls == [], "a refused capture reached DCS"


@pytest.mark.asyncio
async def test_capturing_an_unknown_airbase_is_404(rows):
    app = mounted(servers=[airbase_server()])

    async with asgi_client(app) as client:
        response = await client.post(_airbase_url(
            "/servers/{server_name}/airbases/{airbase_name}/capture", airbase="Ghost"),
            json=1, headers={"X-API-Key": API_KEY})

    assert response.status_code == 404, response.json()
    assert response.json()["code"] == NOT_FOUND


@pytest.mark.asyncio
async def test_each_write_answers_with_its_audit_marker(rows):
    app = mounted(servers=[airbase_server()])

    async with asgi_client(app) as client:
        warehouse = await client.put(_airbase_url(
            "/servers/{server_name}/airbases/{airbase_name}/warehouse/{item}"),
            json=7, headers={"X-API-Key": API_KEY})
        capture = await client.post(_airbase_url(
            "/servers/{server_name}/airbases/{airbase_name}/capture"),
            json=1, headers={"X-API-Key": API_KEY})

    for response in (warehouse, capture):
        assert response.status_code == 200, response.json()
        assert "audit" in response.json(), "a write must carry the seam's audit marker"


@pytest.mark.asyncio
async def test_each_airbase_row_s_payload_equals_the_legacy_handler_s_answer(rows):
    """One double server: the v1 payload and the legacy answer are the same document, row for row."""
    server = airbase_server()
    legacy = legacy_plugin(server)
    app = mounted(servers=[server])

    cases = (
        ("/servers/SRS-1/airbases", {}, "get", legacy.airbases,
         {"server_name": "SRS-1"}),
        ("/servers/SRS-1/airbases/Batumi", {}, "get", legacy.airbase_info,
         {"server_name": "SRS-1", "airbase_name": "Batumi"}),
        ("/servers/SRS-1/airbases/Batumi/atis", {}, "get", legacy.airbase_atis,
         {"server_name": "SRS-1", "airbase_name": "Batumi"}),
        ("/servers/SRS-1/airbases/Batumi/warehouse", {}, "get", legacy.airbase_warehouse,
         {"server_name": "SRS-1", "airbase_name": "Batumi"}),
        ("/servers/SRS-1/airbases/Batumi/warehouse/weapons.bombs.GBU_38",
         {"json": 7}, "put", legacy.set_warehouse_item,
         {"server_name": "SRS-1", "airbase_name": "Batumi",
          "item": "weapons.bombs.GBU_38", "value": 7}),
        ("/servers/SRS-1/airbases/Batumi/capture", {"json": 1}, "post",
         legacy.capture_airbase,
         {"server_name": "SRS-1", "airbase_name": "Batumi", "coalition": 1}),
    )

    async with asgi_client(app) as client:
        for url, request_kwargs, verb, handler, kwargs in cases:
            response = await getattr(client, verb)(
                f"/api/v1{url}", headers={"X-API-Key": API_KEY}, **request_kwargs)
            assert response.status_code == 200, (url, response.json())
            payload = {key: value for key, value in response.json().items()
                       if key not in ("status", "message", "audit")}
            answer = await handler(**kwargs)
            expected = answer.model_dump() if hasattr(answer, "model_dump") else answer
            assert payload == expected, (
                f"{url}: the v1 payload differs from the legacy handler's answer")


# ═══════════════════════════════════════════════════════════════════════════
# The mission upload — the one hand-written route on this tree
# ═══════════════════════════════════════════════════════════════════════════

import os

from core.action_results import MissionUploadResult
from core.actions import AUDIT_RECORDED

#: The posted mission, as bytes: the route's body is the file itself.
MISSION_BYTES = b"PK\x03\x04 a mission archive, in the shape a .miz arrives"


def api_module():
    """The mission plugin's ``api.py`` — imported on demand, so its row registration is the fixture's."""
    from plugins.mission import api as module

    return module


def upload_url(server_name: str = "SRS-1") -> str:
    return f"{surface.PREFIX}/servers/{server_name}/missions"


async def post_mission(client, url: str, *, leaf: str = "mission.miz", data: bytes = MISSION_BYTES,
                       form: dict | None = None, keyed: bool = True):
    """One multipart upload: the ``file`` part is the mission, the rest is the form beside it."""
    headers = {"X-API-Key": API_KEY} if keyed else {}
    return await client.post(url, files={"file": (leaf, data, "application/octet-stream")},
                             data=form or {}, headers=headers)


class UploadServerDouble:
    """A server double shaped where the upload route looks: the missions dir and the load call."""

    def __init__(self, name: str = "SRS-1", status=Status.RUNNING, missions_dir: str = "/missions"):
        self.name = name
        self.display_name = name
        self.status = status
        self.locals: dict = {}
        self.missions_dir = missions_dir
        self.loads: list[tuple] = []

    async def get_missions_dir(self):
        return self.missions_dir

    async def loadMission(self, mission, modify_mission=True, **kwargs):
        self.loads.append((mission, modify_mission))
        return True


class UploadActionDouble:
    """The ``upload_mission`` action as a recorder: it counts, and answers what a real upload would.

    ``filename`` is what the ACTION says it WROTE — deliberately allowed to differ from the posted
    leaf, which is what makes "load what was written" checkable rather than assumed.
    """

    def __init__(self, *, success: bool = True,
                 message: str = "Mission 'mission.miz' uploaded to server 'SRS-1'.",
                 filename: str = "mission.miz"):
        self.success = success
        self.message = message
        self.filename = filename
        self.calls: list[dict] = []

    async def __call__(self, ctx, **kwargs):
        self.calls.append(dict(kwargs))
        result = MissionUploadResult(success=self.success, message=self.message,
                                     server_name=str(kwargs.get("server_name", "")),
                                     mission_name=self.filename, filename=self.filename,
                                     upload_status="OK" if self.success else "FILE_IN_USE")
        # the marker the action's own ``_audited_upload`` writes, so the seam's audit check passes
        result.data = {"audit": AUDIT_RECORDED}
        return result


def seam_server(name: str = "SRS-1"):
    """The mission-file suite's own ``Server`` double: a node with a ``files`` table, and a writer."""
    from test_mission_seam import ServerDouble as SeamServerDouble

    return SeamServerDouble(name)


# ------------------------------------------------- 1. the declaration, and the mount

def test_the_upload_is_a_declared_route_beside_the_rows(rows):
    """A multipart body is not a row: the declaration exists for the guard, and is not registered."""
    mission_api = api_module()

    assert mission_api.UPLOAD_ROW.method == "POST"
    assert mission_api.UPLOAD_ROW.path == "/servers/{server_name}/missions"
    assert Risk(mission_api.UPLOAD_ROW.risk) is Risk.LIFECYCLE
    assert mission_api.UPLOAD_ROW.action == "upload_mission", "the ONE implementation"
    assert mission_api.UPLOAD_ROW.min_auth == "", "the class floor is not repeated per route"
    assert not [row for row in rows
                if (row.method, row.path) == ("POST", mission_api.UPLOAD_ROW.path)], \
        "the upload declaration reached the row registry"
    assert all(row is not mission_api.UPLOAD_ROW for row in endpoint_rows())
    assert callable(mission_api.v1_routers)


def test_the_upload_route_is_mounted_through_the_install_hook(rows):
    """``api_v1.install`` calls ``v1_routers`` for a SECOND plugin module, and the route appears."""
    mission_api = api_module()
    app = mounted(servers=[UploadServerDouble()])
    path = f"{surface.PREFIX}{mission_api.UPLOAD_PATH}"

    posting = [route for route in permissions._walk_routes(app)
               if getattr(route, "path", "") == path and "POST" in (route.methods or ())]
    assert len(posting) == 1, f"the hook's route is not mounted: {v1_paths(app)}"
    assert posting[0].name == "v1_upload_mission"
    assert path in v1_paths(app)


def test_the_upload_floor_is_the_lifecycle_class_s(rows):
    mission_api = api_module()
    app = FastAPI()
    api = plugin_for(app, config=OPEN_LOCAL, servers=[UploadServerDouble()])
    guard = TransportGuard(ApiVerifier(ApiAuthPolicy.from_plugin_config(api.get_config())), api)

    required = guard.required_level(mission_api.UPLOAD_ROW, "local")
    assert required is Level.API_KEY, f"the upload's floor on loopback is {required.wire}"
    assert FLOORS[Risk.LIFECYCLE] is required


# ------------------------------------------------------ 2. the credential floor on the wire

@pytest.mark.asyncio
async def test_an_anonymous_upload_is_401_and_a_keyed_one_is_served(rows, monkeypatch):
    double = UploadActionDouble()
    monkeypatch.setitem(actions_module._ACTIONS, "upload_mission", double)
    app = mounted(servers=[UploadServerDouble()])

    async with asgi_client(app) as client:
        anonymous = await post_mission(client, upload_url(), keyed=False)
        keyed = await post_mission(client, upload_url())

    assert anonymous.status_code == 401, anonymous.json()
    assert anonymous.json() == {"detail": "Not authenticated"}
    assert anonymous.headers["www-authenticate"] == "Bearer"
    assert keyed.status_code == 200, keyed.json()
    assert len(double.calls) == 1, "the anonymous request reached the action"


# ------------------------------------------------------- 3. the body: form, size, and name

@pytest.mark.asyncio
async def test_a_body_that_is_not_multipart_is_400_and_the_action_never_runs(rows, monkeypatch):
    double = UploadActionDouble()
    monkeypatch.setitem(actions_module._ACTIONS, "upload_mission", double)
    app = mounted(servers=[UploadServerDouble()])

    async with asgi_client(app) as client:
        response = await client.post(upload_url(), json={"file": "mission.miz"},
                                     headers={"X-API-Key": API_KEY})

    assert response.status_code == 400, response.json()
    assert response.json() == {"status": "error", "message": api_module().NOT_MULTIPART}
    assert double.calls == [], "a body that is not a mission upload reached the action"


@pytest.mark.asyncio
async def test_a_body_that_cannot_be_read_is_400_with_a_sentence(rows, monkeypatch):
    """A transport-level failure is a bad request, never a 500."""
    from starlette.datastructures import UploadFile

    async def broken_read(self, size: int = -1):
        raise OSError("the connection dropped mid-body")

    monkeypatch.setattr(UploadFile, "read", broken_read)
    double = UploadActionDouble()
    monkeypatch.setitem(actions_module._ACTIONS, "upload_mission", double)
    app = mounted(servers=[UploadServerDouble()])

    async with asgi_client(app) as client:
        response = await post_mission(client, upload_url())

    assert response.status_code == 400, response.json()
    assert response.json()["message"].startswith("The uploaded mission file could not be read:")
    assert "the connection dropped mid-body" in response.json()["message"]
    assert double.calls == []


@pytest.mark.asyncio
async def test_a_txt_upload_is_400_with_the_action_s_refusal_and_nothing_written(rows):
    """The name gate is the ACTION's: the route carries its sentence, and no writer is reached."""
    server = seam_server()
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await post_mission(client, upload_url(), leaf="notes.txt")

    assert response.status_code == 400, response.json()
    assert response.json()["message"] == "'notes.txt' is not a .miz file."
    assert server.uploads == [], "a refused name reached the writer"
    assert server.node.table.count == 0, "a refused name staged bytes"


@pytest.mark.asyncio
async def test_an_oversized_body_is_400_naming_the_cap_and_the_action_never_runs(rows, monkeypatch):
    import plugins.mission.actions as mission_actions

    monkeypatch.setattr(mission_actions, "MAX_MISSION_UPLOAD_BYTES", 1024)
    double = UploadActionDouble()
    monkeypatch.setitem(actions_module._ACTIONS, "upload_mission", double)
    app = mounted(servers=[UploadServerDouble()])
    mission_api = api_module()

    async with asgi_client(app) as client:
        response = await post_mission(client, upload_url(), data=b"x" * 4096)

    assert response.status_code == 400, response.json()
    assert response.json()["message"] == mission_api._over_cap_message(mission_api.upload_cap())
    assert "1 KiB" in response.json()["message"], "the refusal does not name the cap"
    assert double.calls == [], "an oversized body reached the action"


@pytest.mark.asyncio
async def test_the_capped_read_stops_one_piece_past_the_cap(rows):
    """The copy STOPS at the cap: the rest of an oversized body is never read into memory."""
    mission_api = api_module()

    class _Counting:
        def __init__(self, total: int, piece: int = 256):
            self.total = total
            self.piece = piece
            self.handed = 0

        async def read(self, size: int = -1):
            if self.handed >= self.total:
                return b""
            limit = self.piece if not size or size < 0 else min(self.piece, size)
            taken = min(limit, self.total - self.handed)
            self.handed += taken
            return b"x" * taken

    body = _Counting(10 * mission_api.UPLOAD_CHUNK)
    with pytest.raises(mission_api._BodyTooLarge):
        await mission_api._read_capped(body, 1024)

    assert body.handed <= 1024 + mission_api.UPLOAD_CHUNK, "more than one piece past the cap"
    assert body.handed < body.total, "the rest of the body was read anyway"


# ----------------------------------------------------------- 4. the write, and what it wrote

@pytest.mark.asyncio
async def test_a_successful_upload_reaches_the_action_once_with_force(rows, monkeypatch):
    double = UploadActionDouble()
    monkeypatch.setitem(actions_module._ACTIONS, "upload_mission", double)
    server = UploadServerDouble()
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await post_mission(client, upload_url(), leaf="mission.miz",
                                      form={"filename": "Caucasus Dawn.miz"})

    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["status"] == "ok"
    assert "code" not in body
    assert body.get("audit"), "a write must carry the seam's audit marker"
    assert len(double.calls) == 1, f"the action ran {len(double.calls)} times"
    call = double.calls[0]
    assert call["force"] is True, "force=True is the legacy route's replace behaviour"
    assert call["name"] == "Caucasus Dawn.miz"
    assert call["source"] == MISSION_BYTES, "the action did not receive the posted bytes"
    assert call["server_name"] == "SRS-1"
    assert server.loads == [], "a plain upload loaded the mission"


@pytest.mark.asyncio
async def test_the_posted_part_s_name_is_the_default_filename(rows, monkeypatch):
    double = UploadActionDouble()
    monkeypatch.setitem(actions_module._ACTIONS, "upload_mission", double)
    app = mounted(servers=[UploadServerDouble()])

    async with asgi_client(app) as client:
        response = await post_mission(client, upload_url(), leaf="Tbilisi.miz")

    assert response.status_code == 200, response.json()
    assert double.calls[0]["name"] == "Tbilisi.miz", "an omitted filename must default to the part"


@pytest.mark.asyncio
async def test_load_after_targets_the_filename_the_action_returned(rows, monkeypatch):
    """The action's validated name, never the raw form leaf — the two differ in this double."""
    double = UploadActionDouble(filename="cleaned-name.miz")
    monkeypatch.setitem(actions_module._ACTIONS, "upload_mission", double)
    server = UploadServerDouble()
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await post_mission(client, upload_url(), leaf="Raw Name.miz",
                                      form={"load_after": "true"})

    assert response.status_code == 200, response.json()
    assert double.calls[0]["name"] == "Raw Name.miz", "the posted leaf is what the action validates"
    assert server.loads == [(os.path.join(server.missions_dir, "cleaned-name.miz"), False)], \
        f"the load did not target the action's filename: {server.loads}"
    assert response.json()["message"].endswith("Mission loaded.")


# ------------------------------------------------------------- 5. the refusals of the route

@pytest.mark.asyncio
async def test_an_unknown_server_is_404_with_the_code_and_the_action_never_runs(rows, monkeypatch):
    double = UploadActionDouble()
    monkeypatch.setitem(actions_module._ACTIONS, "upload_mission", double)
    app = mounted(servers=[UploadServerDouble()])

    async with asgi_client(app) as client:
        response = await post_mission(client, upload_url("GHOST-1"))

    assert response.status_code == 404, response.json()
    assert response.json() == {"status": "error", "message": "Server 'GHOST-1' not found.",
                               "code": NOT_FOUND}
    assert double.calls == [], "a refused name reached the action"


@pytest.mark.asyncio
async def test_a_refused_action_is_400_with_its_own_sentence(rows, monkeypatch):
    sentence = ("Mission 'mission.miz' is currently in use on server 'SRS-1' and was not "
                "replaced.")
    double = UploadActionDouble(success=False, message=sentence)
    monkeypatch.setitem(actions_module._ACTIONS, "upload_mission", double)
    app = mounted(servers=[UploadServerDouble()])

    async with asgi_client(app) as client:
        response = await post_mission(client, upload_url())

    assert response.status_code == 400, response.json()
    assert response.json()["status"] == "error"
    assert response.json()["message"] == sentence


@pytest.mark.asyncio
async def test_a_server_that_cannot_take_an_upload_answers_the_action_s_refusal(rows):
    """A LOADING server is the ACTION's refusal, not a status the route invents."""
    from plugins.mission.actions import MISSION_LIST_BUSY_REFUSAL

    server = seam_server()
    server.status = Status.LOADING
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await post_mission(client, upload_url())

    assert response.status_code == 400, response.json()
    assert response.json()["message"] == MISSION_LIST_BUSY_REFUSAL
    assert server.uploads == [] and server.node.table.count == 0


# ------------------------------------------- 6. the real action, end to end through the route

@pytest.mark.asyncio
async def test_the_route_writes_through_the_shipped_action(rows):
    """No double on the action: the route reaches ``upload_mission`` and the writer behind it."""
    server = seam_server()
    app = mounted(servers=[server])

    async with asgi_client(app) as client:
        response = await post_mission(client, upload_url(), leaf="Caucasus Dawn.miz")

    assert response.status_code == 200, response.json()
    assert server.uploads == [("Caucasus Dawn.miz", 1, True)], \
        f"the writer was not reached once, with force: {server.uploads}"
    assert server.node.staged and server.node.staged[0][1] == "Caucasus Dawn.miz", \
        "the bytes were not staged under the validated name"
    assert server.node.table.count == 0, "the staged row was left behind"
    assert response.json().get("audit"), "the action's own marker is what the seam reads"
    assert server.loads == []


# ------------------------------------------------------- 7. the reload, and the config gate

def test_the_route_disappears_with_the_rows_on_exclude_router(rows):
    """``register_routes`` again is a reload: the disabled route and its row both go."""
    mission_api = api_module()
    app = FastAPI()
    api = plugin_for(app, config=OPEN_LOCAL, servers=[UploadServerDouble()])
    api.register_routes()
    path = f"{surface.PREFIX}{mission_api.UPLOAD_PATH}"
    assert path in v1_paths(app)

    api.locals[DEFAULT_TAG] = dict(
        OPEN_LOCAL, endpoints={"v1/servers/{server_name}/missions": {"enabled": False}})
    api.register_routes()

    assert path not in v1_paths(app), "the disabled upload route survived the reload"
