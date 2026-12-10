"""The mission plugin's ``/api/v1`` rows, and the two fleet reads they name.

Every proof runs through the REAL discovery path — ``discover_actions(['mission'])`` fills the
registry, ``discover_endpoints(['mission'])`` imports ``plugins/mission/api.py`` and validates the
rows it declared. Nothing is mounted and no transport is involved: the rows and the two reads are
what this file is about.

The final two tests drive the new reads over a fake bus, through ``read_action`` — the same seam a
transport calls — and pin that neither of them goes near the MCP service's own inline builtins.
"""
from __future__ import annotations

import inspect
import sys
import types

import pytest

import core.actions as actions_module
from core import Side, Status
from core.action_results import ServerInfoResult
from core.action_surface import (
    READ,
    READ_CLASSES,
    WRITE,
    Risk,
    check_endpoints,
    discover_endpoints,
    endpoint_rows,
    reset_endpoints,
    validate_endpoints,
)
from core.actions import ActionContext, discover_actions, kind_of, read_action

#: The rows as the design declares them: (method, path, action, risk, in the MCP tool list).
EXPECTED_ROWS = (
    ("GET", "/servers", "list_servers", Risk.READ, True),
    ("GET", "/servers/{server_name}", "get_server_status", Risk.READ, True),
    ("GET", "/servers/{server_name}/extensions", "get_server_extensions", Risk.READ, True),
    ("GET", "/servers/{server_name}/players", "get_server_players", Risk.PERSONAL, False),
    ("GET", "/servers/{server_name}/mission", "get_mission_info", Risk.READ, True),
    ("GET", "/servers/{server_name}/weather", "read_live_weather", Risk.READ, True),
    ("GET", "/servers/{server_name}/missions", "get_mission_list", Risk.READ, True),
    ("GET", "/servers/{server_name}/mission/weather", "read_mission_weather", Risk.READ, False),
    ("GET", "/servers/{server_name}/mission/bullseyes", "list_mission_bullseyes", Risk.READ, True),
    ("GET", "/servers/{server_name}/mission/drawings", "get_mission_drawings", Risk.READ, True),
    ("GET", "/servers/{server_name}/mission/groups", "list_mission_groups", Risk.READ, True),
    ("GET", "/servers/{server_name}/mission/groups/{group}", "get_mission_group", Risk.READ, True),
    ("GET", "/servers/{server_name}/mission/groups/{group}/waypoints",
     "list_mission_group_waypoints", Risk.READ, True),
    ("GET", "/servers/{server_name}/mission/units/{unit}", "get_mission_unit", Risk.PERSONAL, False),
    ("GET", "/servers/{server_name}/airbases", "list_airbases", Risk.READ, True),
    ("GET", "/servers/{server_name}/airbases/{airbase_name}", "get_airbase", Risk.READ, True),
    ("GET", "/servers/{server_name}/airbases/{airbase_name}/atis", "get_airbase_atis",
     Risk.READ, True),
    ("GET", "/servers/{server_name}/airbases/{airbase_name}/warehouse", "get_airbase_warehouse",
     Risk.READ, True),
    ("POST", "/servers/{server_name}/start", "start_server", Risk.LIFECYCLE, True),
    ("POST", "/servers/{server_name}/startup", "startup_server", Risk.LIFECYCLE, True),
    ("POST", "/servers/{server_name}/stop", "stop_server", Risk.LIFECYCLE, True),
    ("POST", "/servers/{server_name}/shutdown", "shutdown_server", Risk.LIFECYCLE, True),
    ("POST", "/servers/{server_name}/restart", "restart_server", Risk.LIFECYCLE, True),
    ("POST", "/servers/{server_name}/mission/pause", "pause_mission", Risk.LIFECYCLE, False),
    ("POST", "/servers/{server_name}/mission/unpause", "unpause_mission", Risk.LIFECYCLE, False),
    ("POST", "/servers/{server_name}/mission/restart", "restart_mission", Risk.LIFECYCLE, False),
    ("POST", "/servers/{server_name}/mission/rotate", "rotate_mission", Risk.LIFECYCLE, False),
    ("POST", "/servers/{server_name}/mission/load", "load_mission", Risk.LIFECYCLE, False),
    ("PUT", "/servers/{server_name}/airbases/{airbase_name}/warehouse/{item}",
     "set_airbase_warehouse_item", Risk.LIFECYCLE, True),
    ("POST", "/servers/{server_name}/airbases/{airbase_name}/capture", "capture_airbase",
     Risk.LIFECYCLE, True),
    ("GET", "/utilities/coordinates", "convert_coordinates", Risk.READ, True),
)

#: The two DCS-level rows: a SHUTDOWN instance is booted by Startup and parked by Shutdown, and
#: neither had a transport before these rows existed.
DCS_LEVEL_ROWS = (
    ("POST", "/servers/{server_name}/startup", "startup_server"),
    ("POST", "/servers/{server_name}/shutdown", "shutdown_server"),
)

#: The sentence each lifecycle tool carries — the precondition AND the sibling tool that covers the
#: state it refuses. Both the ``/api/v1`` summary and the MCP description are these strings.
LIFECYCLE_SUMMARIES = {
    "start_server": "Start a STOPPED server. A RUNNING or PAUSED one takes restart_server; a SHUTDOWN one takes startup_server.",
    "startup_server": "Boot a SHUTDOWN server (the DCS-level Startup). A STOPPED one takes start_server.",
    "shutdown_server": "Shut a RUNNING or PAUSED server down to SHUTDOWN. Ending its process instead is stop_server.",
    "restart_server": "Restart a RUNNING, PAUSED or STOPPED server. A SHUTDOWN one takes startup_server.",
    "stop_server": "Stop a RUNNING or PAUSED server, ending its process. A DCS-level shutdown that keeps it registered is shutdown_server.",
}


# ------------------------------------------------------------------------------- the harness

# A strict pin on a defect in the PRODUCT, not a weaker assertion: the statements below are the
# ones the design calls for, so each is expected to fail until the product implements them, and
# each fails the suite again (XPASS) the moment the product does.
_XFAIL_MCP_TOOL_SET = pytest.mark.xfail(
    strict=True,
    reason=(
        "the rows' MCP flags disagree with the declared surface: this table marks the five "
        "mission-lifecycle rows (`pause_mission`, `unpause_mission`, `restart_mission`, "
        "`rotate_mission`, `load_mission`) `mcp=False`, while `plugins/mission/api.py` leaves them "
        "MCP-visible"
    ),
)


@pytest.fixture
def mission_surface():
    """The mission plugin discovered for real: actions registered, then its rows validated.

    Both halves are PROCESS state (the registry and the row list are filled by an IMPORT, which is a
    no-op the second time), so the fixture clears and restores them, and drops the two plugin modules
    from the cache — otherwise a later test would observe an earlier test's registration.
    """
    saved_registry = dict(actions_module.action_registry())
    saved_kinds = dict(actions_module._ACTION_KINDS)
    saved_rows = endpoint_rows()
    for name in ("plugins.mission.actions", "plugins.mission.api"):
        sys.modules.pop(name, None)
    actions_module._ACTIONS.clear()
    actions_module._ACTION_KINDS.clear()
    reset_endpoints()
    try:
        discover_actions(["mission"])
        rows = discover_endpoints(["mission"])
        yield rows, actions_module.action_registry()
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


class MissionDouble:
    """A current-mission double: the two facts the fleet reads report, plus the escaped name they
    must never show — the row carries the PLAIN one, read through the label helper."""

    def __init__(self, name: str, map_name: str):
        self.name = name
        self.display_name = f"\\{name}"   # the domain's escaped spelling, as ``Server`` carries it
        self.map = map_name


class ServerDouble:
    """A server double carrying exactly what the reads touch: name, status, mission, players."""

    def __init__(self, name: str, status=Status.RUNNING, mission=None, players: int = 0,
                 restart_time=None):
        self.name = name
        self.display_name = name
        self.status = status
        self.current_mission = mission
        self._players = [types.SimpleNamespace(active=True) for _ in range(players)]
        if restart_time is not None:
            self.restart_time = restart_time

    def get_active_players(self, **kwargs):
        return list(self._players)


def ctx_for(*servers) -> ActionContext:
    """The seam's context over a stub cluster — duck-typed, exactly as a transport builds it."""
    bus = types.SimpleNamespace(servers={server.name: server for server in servers})
    return ActionContext(node=None, bus=bus)


# ------------------------------------------------------- 1. discovery accepts every declared row

@_XFAIL_MCP_TOOL_SET
def test_discovery_registers_the_declared_rows_and_nothing_else(mission_surface):
    """The real discovery path yields exactly §4.1/§4.2 plus the utilities row: reads and writes,
    owned by mission."""
    rows, _ = mission_surface

    assert len(rows) == 31
    assert [(row.method, row.path, row.action, Risk(row.risk), row.mcp) for row in rows] \
        == list(EXPECTED_ROWS)
    assert {row.owner for row in rows} == {"mission"}
    assert len([row for row in rows if Risk(row.risk) is Risk.READ]) == 17
    assert len([row for row in rows if Risk(row.risk) is Risk.PERSONAL]) == 2
    assert len([row for row in rows if Risk(row.risk) is Risk.LIFECYCLE]) == 12


def test_both_dcs_level_lifecycle_rows_are_discovered(mission_surface):
    """The startup/shutdown pair is a ROW, not merely an action: no transport means no way to boot."""
    rows, _ = mission_surface

    discovered = {(row.method, row.path, row.action) for row in rows}
    for method, path, action in DCS_LEVEL_ROWS:
        assert (method, path, action) in discovered
    for row in rows:
        if row.action in {"startup_server", "shutdown_server"}:
            assert Risk(row.risk) is Risk.LIFECYCLE
            assert row.mcp is True


def test_the_discovered_rows_pass_every_invariant(mission_surface):
    """No problem at all — not merely \"the good ones survived\"."""
    rows, registry = mission_surface

    assert check_endpoints(rows, registry=registry) == []


def test_the_validator_refuses_a_hand_made_duplicate(mission_surface):
    """A second row for a discovered ``(method, path)`` is V5-refused and dropped, the first kept.

    The twin is built with ``dataclasses.replace`` so it is valid on every other count: only the
    duplication can be what refuses it, and only the LATER row may be the one dropped.
    """
    import dataclasses

    rows, registry = mission_surface
    duplicate = dataclasses.replace(rows[0])

    problems = check_endpoints([*rows, duplicate], registry=registry)
    assert {problem.code for problem in problems} == {"V5", "V6"}, \
        "the twin shares the path AND the tool name; it is the only row refused"
    assert {problem.index for problem in problems} == {len(rows)}

    survivors = validate_endpoints([*rows, duplicate], registry=registry)
    assert survivors == rows


# ------------------------------------------------------- 2. rows are relative and consistent

def test_no_row_path_names_a_transport_prefix(mission_surface):
    """Rows are relative to the prefix: a row that names ``/api`` or ``/mcp`` would double it (V8)."""
    rows, _ = mission_surface

    for row in rows:
        assert row.path.startswith("/"), row.path
        assert ".." not in row.path, row.path
        assert not row.path.startswith("/api"), row.path
        assert row.path != "/mcp" and not row.path.startswith("/mcp/"), row.path


def test_every_path_parameter_is_a_required_parameter_of_its_action(mission_surface):
    """V3 over the REAL signatures: a ``{param}`` the action does not require is a 500 at runtime."""
    rows, registry = mission_surface

    seen = 0
    for row in rows:
        path_params = [piece.split("}", 1)[0]
                       for piece in row.path.split("{")[1:]]
        signature = inspect.signature(registry[row.action])
        for name in path_params:
            assert name in signature.parameters, f"{row.method} {row.path}: {name} not accepted"
            parameter = signature.parameters[name]
            assert parameter.default is inspect.Parameter.empty, \
                f"{row.method} {row.path}: {name} must be required"
            assert parameter.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                      inspect.Parameter.KEYWORD_ONLY), \
                f"{row.method} {row.path}: {name} is not a declarable parameter"
            seen += 1
    assert seen == 38, "every row but the fleet list carries at least the server_name segment"


def test_a_read_row_never_names_a_write_action(mission_surface):
    """V2 both ways, over the real kinds — a READ or PERSONAL row on a write action would skip both
    the level floor and the audit.
    """
    rows, _ = mission_surface

    kinds = {row.action: kind_of(row.action) for row in rows}
    assert {row.action for row in rows if Risk(row.risk) in READ_CLASSES} \
        == {name for name, kind in kinds.items() if kind == READ}
    assert {row.action for row in rows if Risk(row.risk) not in READ_CLASSES} \
        == {name for name, kind in kinds.items() if kind == WRITE}


# ------------------------------------------------- 3. the four lifecycle sentences, and the refusals

def test_every_lifecycle_summary_states_its_precondition_and_its_sibling(mission_surface):
    """The row summary IS the sentence the route and the tool carry, and it names the other tool.

    The row's ``summary`` is what ``/api/v1`` documents and what an MCP client reads as the tool
    description, so the precondition has to live there — an agent that only sees the tool list can
    pick the right one. It is also the action's own docstring first line: one sentence, one source,
    and the two cannot drift apart unnoticed.
    """
    rows, registry = mission_surface

    summaries = {row.action: row.summary for row in rows if row.action in LIFECYCLE_SUMMARIES}
    assert summaries == LIFECYCLE_SUMMARIES
    for action, sentence in LIFECYCLE_SUMMARIES.items():
        doc = inspect.getdoc(registry[action]) or ""
        assert doc.splitlines()[0].strip() == sentence, \
            f"{action}: the action's docstring first line is not the row summary"


@pytest.mark.asyncio
async def test_a_shutdown_state_start_names_startup_server(mission_surface):
    """A SHUTDOWN instance is refused by start_server/restart_server, and the refusal names the tool.

    This sentence is what a wrong call gets back on every transport — the MCP tool error, the REST
    body and the console notice — so it has to name the tool that would work rather than only state
    the state.
    """
    _, registry = mission_surface
    shutdown = ServerDouble("SRS-1", Status.SHUTDOWN)

    for action in ("start_server", "restart_server"):
        result = await registry[action](ctx_for(shutdown), server_name="SRS-1")
        assert result.success is False
        assert result.message == "Server 'SRS-1' is Shutdown - use startup_server.", result.message
        assert "startup_server" in result.message


@pytest.mark.asyncio
async def test_a_stopped_state_startup_names_start_server(mission_surface):
    """The mirror: a STOPPED instance is refused by startup_server, and it names start_server."""
    _, registry = mission_surface
    stopped = ServerDouble("SRS-1", Status.STOPPED)

    result = await registry["startup_server"](ctx_for(stopped), server_name="SRS-1")

    assert result.success is False
    assert result.message == "Server 'SRS-1' is Stopped - use start_server.", result.message


@pytest.mark.asyncio
async def test_every_other_state_refusal_keeps_its_sentence(mission_surface):
    """Only the SHUTDOWN/STOPPED crossings gain the hint: the remaining refusals are unchanged."""
    _, registry = mission_surface
    running = ServerDouble("SRS-1", Status.RUNNING)

    assert (await registry["start_server"](ctx_for(running), server_name="SRS-1")).message \
        == "Server 'SRS-1' is Running, not stopped."
    assert (await registry["startup_server"](ctx_for(running), server_name="SRS-1")).message \
        == "Server 'SRS-1' is Running, not shut down."
    assert (await registry["shutdown_server"](ctx_for(ServerDouble("SRS-1", Status.SHUTDOWN)),
                                              server_name="SRS-1")).message \
        == "Server 'SRS-1' is Shutdown, not running or paused."


# --------------------------------------------------------------- 4. the two fleet reads

def test_both_fleet_reads_are_registered_reads(mission_surface):
    """They are real actions of the mission plugin, and they declare READ."""
    _, registry = mission_surface

    assert {"list_servers", "get_server_status"} <= set(registry)
    assert kind_of("list_servers") == READ
    assert kind_of("get_server_status") == READ
    assert inspect.iscoroutinefunction(registry["list_servers"])
    assert inspect.iscoroutinefunction(registry["get_server_status"])


def _new_modules_since(before: set[str]) -> set[str]:
    """Module names imported since *before*.

    ``sys.modules`` is shared by every test in one worker, so "the MCP service is not loaded at all"
    is only true in a worker that never ran a test importing it. The claim these reads owe is
    narrower and order-independent: calling one imports nothing from the MCP service.
    """
    return {name for name in sys.modules if name not in before}


@pytest.mark.asyncio
async def test_list_servers_answers_from_the_bus(mission_surface):
    """Every server in the bus becomes one row — status, running mission, map, players."""
    srs = ServerDouble("SRS-1", Status.RUNNING, MissionDouble("Caucasus Dawn", "Caucasus"),
                       players=2)
    stopped = ServerDouble("TRAIN-1", Status.STOPPED)

    before = set(sys.modules)
    result = await read_action("list_servers", ctx_for(srs, stopped))

    assert result.success is True
    assert result.message == "2 servers."
    assert result.data["servers"] == [
        {"name": "SRS-1", "node": "", "status": Status.RUNNING.value,
         "mission": "Caucasus Dawn", "map": "Caucasus", "players_online": 2},
        {"name": "TRAIN-1", "node": "", "status": Status.STOPPED.value,
         "mission": None, "map": None, "players_online": 0},
    ]
    assert getattr(result, "servers", None) == result.data["servers"]
    assert result.to_dict()["status"] == "ok", "the envelope's status is the outcome, not the state"
    assert not [name for name in _new_modules_since(before)
                if name.startswith("services.mcpservice")], "the read reached the MCP service"


@pytest.mark.asyncio
async def test_get_server_status_answers_from_the_bus(mission_surface):
    """One server, the same row shape the fleet read uses, plus the typed fields."""
    srs = ServerDouble("SRS-1", Status.PAUSED, MissionDouble("Caucasus Dawn", "Caucasus"),
                       players=3)

    before = set(sys.modules)
    result = await read_action("get_server_status", ctx_for(srs), server_name="SRS-1")

    assert isinstance(result, ServerInfoResult)
    assert result.success is True
    assert result.data["server"] == {
        "name": "SRS-1", "node": "", "status": Status.PAUSED.value,
        "mission": "Caucasus Dawn", "map": "Caucasus", "players_online": 3}
    assert result.data["detail"] == {
        "description": "", "address": "", "max_players": 15,
        "require_pure_clients": True, "require_pure_models": True,
        "require_pure_scripts": False, "require_pure_textures": True, "restart_in": None}
    assert (result.server_name, result.status, result.mission_name, result.players_online) \
        == ("SRS-1", Status.PAUSED.value, "Caucasus Dawn", 3)
    assert result.message == f"Server 'SRS-1' is {Status.PAUSED.value}."
    assert result.to_dict()["status"] == "ok"
    assert not [name for name in _new_modules_since(before)
                if name.startswith("services.mcpservice")], "the read reached the MCP service"


@pytest.mark.asyncio
async def test_get_server_status_detail_answers_restart_in_for_every_branch(mission_surface):
    """``restart_in`` is a positive countdown, ``None`` when no restart is scheduled and ``None``
    when the moment has passed.

    The past case is the one that matters: ``0`` is what a client reads as "restart imminent", so a
    countdown that has run out must answer the SAME ``None`` as a server with no schedule.
    """
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)

    async def restart_in(restart_time):
        server = ServerDouble("SRS-1", Status.RUNNING, restart_time=restart_time)
        result = await read_action("get_server_status", ctx_for(server), server_name="SRS-1")
        return result.data["detail"]["restart_in"]

    assert await restart_in(None) is None, "no restart_time is not a countdown"

    future = await restart_in(now + timedelta(hours=1))
    assert isinstance(future, int) and not isinstance(future, bool), \
        f"a future restart_time answered {future!r}, not an integer"
    assert 0 < future <= 3600

    assert await restart_in(now - timedelta(minutes=5)) is None, \
        "a restart_time in the past answered a countdown"


@pytest.mark.asyncio
async def test_get_server_status_refuses_an_unknown_name(mission_surface):
    """An unresolvable name is a domain refusal, never an exception."""
    result = await read_action("get_server_status", ctx_for(), server_name="NOPE-1")

    assert result.success is False
    assert result.message == "Server 'NOPE-1' not found."
    assert result.to_dict() == {"status": "error", "message": "Server 'NOPE-1' not found."}


# ------------------------------------- 5. the two per-server sub-resource reads

class RosterDouble:
    """A server double carrying a roster, a mission's seat counts and a public extension render."""

    def __init__(self, status=Status.RUNNING, players=(), extensions=(), slots=(0, 0)):
        self.name = "SRS-1"
        self.display_name = "SRS-1"
        self.status = status
        self.players = {f"p{index}": player for index, player in enumerate(players)}
        self.current_mission = (types.SimpleNamespace(num_slots_blue=slots[0], num_slots_red=slots[1])
                                if any(slots) else None)
        self._extensions = list(extensions)
        self.render_calls: list[dict] = []

    def get_active_players(self, **kwargs):
        return list(self.players.values())

    async def render_extensions(self, *, public: bool = False):
        self.render_calls.append({"public": public})
        return list(self._extensions)


def _player(side, unit_type, callsign, name):
    return types.SimpleNamespace(active=True, name=name, side=side, unit_type=unit_type,
                                 unit_callsign=callsign)


@pytest.mark.asyncio
async def test_get_server_extensions_passes_the_public_render_through(mission_surface):
    """The row is the extension's own dict, rendered PUBLICLY — never ``render()``'s answer."""
    entries = [{"_class": "srs", "name": "SRS", "version": "2.1", "value": "11000 kHz",
                "withheld": 0, "extra": "kept"}]
    server = RosterDouble(extensions=entries)

    result = await read_action("get_server_extensions", ctx_for(server), server_name="SRS-1")

    assert result.success is True
    assert result.data["extensions"] == entries, "a key the extension did not return was invented"
    assert server.render_calls == [{"public": True}], "the render was not the public one"
    assert result.message == "1 extensions on server 'SRS-1'."


@pytest.mark.asyncio
async def test_get_server_extensions_answers_nothing_for_a_server_that_is_not_up(mission_surface):
    """A stopped server answers ``[]`` without asking it to render anything (the legacy rule)."""
    server = RosterDouble(status=Status.STOPPED, extensions=[{"name": "SRS"}])

    result = await read_action("get_server_extensions", ctx_for(server), server_name="SRS-1")

    assert result.success is True
    assert result.data["extensions"] == []
    assert server.render_calls == [], "a server that is down was asked to render"


@pytest.mark.asyncio
async def test_get_server_players_answers_the_roster_and_the_seat_counts(mission_surface):
    """The four legacy fields per player, the per-side counts, and the mission's own seat totals."""
    server = RosterDouble(players=[
        _player(Side.BLUE, "F-16C_50", "Hornet 1-1", "Pilot-1"),
        _player(Side.BLUE, "?", "", "Pilot-2"),
        _player(Side.RED, "Su-27", "Flanker 2-1", "Pilot-3"),
    ], slots=(12, 8))

    result = await read_action("get_server_players", ctx_for(server), server_name="SRS-1")

    assert result.success is True
    assert result.data == {
        "players": [
            {"nick": "Pilot-1", "side": "BLUE", "unit_type": "F-16C_50", "callsign": "Hornet 1-1"},
            {"nick": "Pilot-2", "side": "BLUE", "unit_type": "", "callsign": ""},
            {"nick": "Pilot-3", "side": "RED", "unit_type": "Su-27", "callsign": "Flanker 2-1"},
        ],
        "blue_used": 2, "red_used": 1, "blue_slots": 12, "red_slots": 8,
    }
    assert result.message == "3 players on server 'SRS-1'."


@pytest.mark.asyncio
async def test_get_server_players_omits_the_seat_totals_a_mission_does_not_report(mission_surface):
    """No ``num_slots_*`` on the mission means no key at all — never a synthesised ``0``."""
    server = RosterDouble(players=[_player(Side.RED, "Su-27", "Flanker 1-1", "Pilot-1")])

    result = await read_action("get_server_players", ctx_for(server), server_name="SRS-1")

    assert result.data == {
        "players": [{"nick": "Pilot-1", "side": "RED", "unit_type": "Su-27",
                     "callsign": "Flanker 1-1"}],
        "blue_used": 0, "red_used": 1,
    }
    assert "blue_slots" not in result.data and "red_slots" not in result.data


@pytest.mark.asyncio
async def test_get_server_players_refuses_an_unknown_name(mission_surface):
    """Both new reads answer a domain refusal for a name that is not in the caller's cluster."""
    for action in ("get_server_players", "get_server_extensions"):
        result = await read_action(action, ctx_for(), server_name="NOPE-1")
        assert result.success is False
        assert result.message == "Server 'NOPE-1' not found."


# ------------------------------------- 6. the RUNNING mission's live weather read

#: The mission's own weather block: a DYNAMIC-weather shape with every figure stated.
MISSION_WEATHER = {
    "season": {"temperature": 15.5},
    "qnh": 760,
    "visibility": {"distance": 10000},
    "wind": {"atGround": {"dir": 180, "speed": 5},
             "at2000": {"dir": 200, "speed": 8},
             "at8000": {"dir": 240, "speed": 20}},
}

MISSION_CLOUDS = {"preset": {"readableName": "Presets/Broken 5"}, "base": 2500,
                  "density": 3, "thickness": 200}


class LiveWeatherDouble:
    """A server double carrying a mission's weather block and the two bounded RPC answers.

    ``send_to_dcs_sync`` records every command it is given and answers ``fog`` for ``getFog`` and
    ``answer`` for ``getWeatherInfo``; ``raises`` makes BOTH RPCs fail, which is the unreachable node.
    """

    def __init__(self, *, weather=None, clouds=None, running_mission: bool = True,
                 fog=None, answer=None, raises: BaseException | None = None):
        self.name = "SRS-1"
        self.display_name = "SRS-1"
        self.status = Status.RUNNING
        self.current_mission = (types.SimpleNamespace(name="Caucasus Dawn", weather=weather,
                                                      clouds=clouds) if running_mission else None)
        self._fog, self._answer, self._raises = fog, answer, raises
        self.calls: list[str] = []

    async def send_to_dcs_sync(self, message, timeout=None):
        self.calls.append(message["command"])
        if self._raises is not None:
            raise self._raises
        return self._fog if message["command"] == "getFog" else self._answer


@pytest.mark.asyncio
async def test_a_server_with_no_running_mission_answers_its_own_sentence(mission_surface):
    """``None`` weather is a STATE: the row answers a sentence, never an error and never a null block."""
    server = LiveWeatherDouble(running_mission=False)

    result = await read_action("read_live_weather", ctx_for(server), server_name="SRS-1")

    assert result.success is True
    assert result.message == "Server 'SRS-1' has no running mission, so it has no live weather."
    assert result.data == {"weather": None}
    assert server.calls == [], "a server with no mission was asked for weather over RPC"


@pytest.mark.asyncio
async def test_the_mission_object_answers_the_figures_and_only_the_fog_is_asked(mission_surface):
    """The figures come from the mission in memory; the live ``getFog`` reading is the visibility."""
    server = LiveWeatherDouble(weather=MISSION_WEATHER, clouds=MISSION_CLOUDS,
                               fog={"visibility": 4200})

    result = await read_action("read_live_weather", ctx_for(server), server_name="SRS-1")

    assert result.success is True
    assert result.data["weather"] == {
        "temperature": 15.5,
        "qnh_mmhg": 760.0,
        "visibility": 4200.0,
        "live_visibility": True,
        "clouds": {"preset": "Broken 5", "base": 2500.0, "density": 3, "thickness": 200.0},
        "wind": {"ground": {"dir": 180.0, "speed": 5.0},
                 "low": {"dir": 200.0, "speed": 8.0},
                 "high": {"dir": 240.0, "speed": 20.0}},
    }
    assert server.calls == ["getFog"], "a block the mission already carries was asked for over RPC"
    assert result.message == "Live weather of mission 'Caucasus Dawn' on server 'SRS-1'."


@pytest.mark.asyncio
async def test_a_mission_without_a_weather_block_is_asked_of_the_game_server(mission_surface):
    """A process holding a COPY of the mission has no weather: one ``getWeatherInfo`` fills it."""
    server = LiveWeatherDouble(fog={"visibility": 8000}, answer={"weather": MISSION_WEATHER,
                                                                 "clouds": MISSION_CLOUDS})

    result = await read_action("read_live_weather", ctx_for(server), server_name="SRS-1")

    assert server.calls == ["getFog", "getWeatherInfo"]
    assert result.data["weather"]["temperature"] == 15.5
    assert result.data["weather"]["visibility"] == 8000.0
    assert result.data["weather"]["clouds"]["preset"] == "Broken 5"


@pytest.mark.asyncio
async def test_a_silent_node_answers_what_the_mission_states(mission_surface):
    """Every RPC is bounded: an unreachable node costs the bound and the figures still answer."""
    server = LiveWeatherDouble(weather=MISSION_WEATHER, clouds=MISSION_CLOUDS,
                               raises=TimeoutError("node silent"))

    result = await read_action("read_live_weather", ctx_for(server), server_name="SRS-1")

    assert result.success is True
    assert result.data["weather"]["temperature"] == 15.5
    assert result.data["weather"]["visibility"] == 10000.0
    assert result.data["weather"]["live_visibility"] is False


@pytest.mark.asyncio
async def test_a_mission_that_states_no_weather_answers_its_own_sentence(mission_surface):
    """Neither the mission nor the game server states weather: a sentence, not an error."""
    server = LiveWeatherDouble()

    result = await read_action("read_live_weather", ctx_for(server), server_name="SRS-1")

    assert result.success is True
    assert result.message == ("Mission 'Caucasus Dawn' on server 'SRS-1' reports no weather, and the "
                              "game server answered none.")
    assert result.data == {"weather": None}


@pytest.mark.asyncio
async def test_a_partial_weather_block_answers_nulls_for_what_it_does_not_state(mission_surface):
    """A clouds-only mission answers a figures block with the weather figures ``None``."""
    server = LiveWeatherDouble(clouds={"base": 1000, "density": 0})

    result = await read_action("read_live_weather", ctx_for(server), server_name="SRS-1")

    payload = result.data["weather"]
    assert payload["temperature"] is None and payload["qnh_mmhg"] is None
    assert payload["visibility"] is None and payload["live_visibility"] is False
    assert payload["clouds"] == {"preset": "", "base": 1000.0, "density": 0, "thickness": None}
    assert payload["wind"] == {"ground": None, "low": None, "high": None}


@pytest.mark.asyncio
async def test_the_live_weather_read_refuses_an_unknown_name(mission_surface):
    """The read is keyed by the cluster's own server name like every other per-server row."""
    result = await read_action("read_live_weather", ctx_for(), server_name="NOPE-1")

    assert result.success is False
    assert result.message == "Server 'NOPE-1' not found."


def test_the_two_weather_rows_state_what_each_of_them_reads(mission_surface):
    """The FILE-preset row names the live read, and each row's summary IS its action's first line."""
    rows, registry = mission_surface

    summaries = {row.action: row.summary for row in rows
                 if row.action in {"read_mission_weather", "read_live_weather"}}
    assert "/servers/{server_name}/weather" in summaries["read_mission_weather"]
    assert "not live weather" in summaries["read_mission_weather"]
    for action, sentence in summaries.items():
        doc = inspect.getdoc(registry[action]) or ""
        assert doc.splitlines()[0].strip() == sentence, \
            f"{action}: the action's docstring first line is not the row summary"
